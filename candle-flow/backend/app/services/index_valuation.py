"""ETF 跟踪指数估值 → 定投档位（「我的关注」ETF 标签页的「指数估值」列）。

为什么不复用 ``valuation.py``：ETF 本身是基金，东财 ulist 与腾讯行情对基金都
不返回 f115(PE TTM)，``pe_ttm`` 恒为 None，自然算不出 PE 分位。ETF 的「估值」
只能是它**跟踪指数**的估值，所以这里单独取指数口径。

来源：蛋卷估值中心 ``/djapi/index_eva/detail/{code}``，无需登录，返回
``pe / pb / pe_percentile(0~1) / eva_type``。蛋卷只覆盖它维护估值的主流指数，
未覆盖的指数返回 None（前端显示「—」），不做兜底猜测。

分档用「PE 百分位」四档（用户口径）：
    <30%    低估 → 加倍定投（基准 1.5~2 倍）
    30~70%  合理 → 基准金额
    70~85%  偏高 → 减半 / 暂停新增
    >85%    高估 → 暂停定投 + 分批止盈

纯展示层：不参与 ``composite_score``，不写 ``SCORING_VERSION``。
"""

import logging
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any, Iterable, Optional

logger = logging.getLogger(__name__)

DETAIL_URL = "https://danjuanfunds.com/djapi/index_eva/detail/{code}"
_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Referer": "https://danjuanfunds.com/djmodule/value-center",
}

TTL_SEC = 8 * 3600
MEM_TTL_SEC = 600
COMMODITY_TAG = "__COMMODITY__"

# 蛋卷无对应估值的指数代码统一记为「不适用」的原因
NOTE_NO_INDEX = "未匹配到跟踪指数，暂无法估值"
NOTE_COMMODITY = "商品类标的无 PE 口径，不按市盈率分位判断"
NOTE_FETCH_FAILED = "指数估值数据暂缺"

# ---- ETF 代码 → 蛋卷指数代码（显式表优先，名称匹配只作兜底） ----
ETF_INDEX: dict[str, str] = {
    # 沪深300
    "510300": "SH000300",
    "510330": "SH000300",
    "510310": "SH000300",
    "159919": "SH000300",
    "515130": "SH000300",
    # 中证500
    "510500": "SH000905",
    "510510": "SH000905",
    "159922": "SH000905",
    "512500": "SH000905",
    # 中证1000 / 上证50 / 科创50 / 创业板
    "512100": "SH000852",
    "159845": "SH000852",
    "510050": "SH000016",
    "588000": "SH000688",
    "588080": "SH000688",
    "159915": "SZ399006",
    "159949": "SZ399006",
    # 红利
    "510880": "SH000922",
    "515080": "SH000922",
    # 恒生系
    "513010": "HKHSTECH",
    "513130": "HKHSTECH",
    "513180": "HKHSTECH",
    "159742": "HKHSTECH",
    "510900": "HKHSI",
    "159920": "HKHSI",
    # 美股
    "513300": "NDX",
    "513100": "NDX",
    "159941": "NDX",
    "159632": "NDX",
    "513500": "SP500",
    "159612": "SP500",
}

# 名称关键词兜底：**长词优先**，命中即止（避免「恒生科技」被「恒生」截胡）
NAME_RULES: tuple[tuple[str, str], ...] = (
    ("恒生科技", "HKHSTECH"),
    ("纳斯达克100", "NDX"),
    ("纳斯达克", "NDX"),
    ("纳指", "NDX"),
    ("标普500", "SP500"),
    ("标普", "SP500"),
    ("中证1000", "SH000852"),
    ("中证500", "SH000905"),
    ("沪深300", "SH000300"),
    ("中证红利", "SH000922"),
    ("上证50", "SH000016"),
    ("科创50", "SH000688"),
    ("创业板", "SZ399006"),
    ("恒生", "HKHSI"),
)

# 商品类：无 PE 口径（不是「缺数据」，是口径不存在）
COMMODITY_KEYWORDS: tuple[str, ...] = (
    "黄金",
    "白银",
    "豆粕",
    "原油",
    "能源化工",
    "能化",
    "商品",
)

# (上限不含, 档位, 前端色系, 定投建议)
INDEX_PE_BANDS: tuple[tuple[float, str, str, str], ...] = (
    (30.0, "低估", "low", "加倍定投（基准金额 1.5~2 倍）"),
    (70.0, "合理", "mid", "按基准金额正常定投"),
    (85.0, "偏高", "high", "减半定投，或暂停新增"),
    (float("inf"), "高估", "over", "暂停定投，考虑分批止盈"),
)

_cache: dict[str, tuple[float, dict[str, Any]]] = {}
_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="index-val")


def classify_pe_percentile(pct: Optional[float]) -> Optional[tuple[str, str, str]]:
    """PE 百分位（0~100）→ (档位, 色系, 建议)。

    区间：<30 低估 / [30,70) 合理 / [70,85] 偏高 / >85 高估。
    边界 70 判偏高、85 判偏高（高估只收 >85），与用户口径表一致。
    """
    if pct is None:
        return None
    if pct < 30:
        band = INDEX_PE_BANDS[0]
    elif pct < 70:
        band = INDEX_PE_BANDS[1]
    elif pct <= 85:
        band = INDEX_PE_BANDS[2]
    else:
        band = INDEX_PE_BANDS[3]
    return band[1], band[2], band[3]


def _num(value: Any, scale: float = 1.0) -> Optional[float]:
    try:
        n = float(value)
    except (TypeError, ValueError):
        return None
    if n != n:
        return None
    return n * scale


def resolve_index_code(symbol: str, name: str = "") -> Optional[str]:
    """ETF symbol/简称 → 蛋卷指数代码；商品类返回 COMMODITY_TAG；未匹配返回 None。"""
    code = (symbol or "").split(".")[0].strip()
    mapped = ETF_INDEX.get(code)
    if mapped:
        return mapped
    text = (name or "").strip()
    if any(k in text for k in COMMODITY_KEYWORDS):
        return COMMODITY_TAG
    for keyword, idx in NAME_RULES:
        if keyword in text:
            return idx
    return None


def _fetch_detail(code: str) -> Optional[dict[str, Any]]:
    import requests

    try:
        r = requests.get(DETAIL_URL.format(code=code), headers=_HEADERS, timeout=8)
        payload = r.json() or {}
    except Exception as e:  # noqa: BLE001 - 外部接口，失败即降级
        logger.warning("index valuation fetch failed for %s: %s", code, e)
        return None
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        return None
    pe_pct = _num(data.get("pe_percentile"), scale=100.0)
    pb_pct = _num(data.get("pb_percentile"), scale=100.0)
    return {
        "index_code": code,
        "name": str(data.get("name") or ""),
        "pe": _num(data.get("pe")),
        "pb": _num(data.get("pb")),
        "pe_percentile": round(pe_pct, 1) if pe_pct is not None else None,
        "pb_percentile": round(pb_pct, 1) if pb_pct is not None else None,
        "eva_type": str(data.get("eva_type") or ""),
        "trade_date": str(data.get("date") or ""),
    }


def _load_from_db(db: Any, codes: Iterable[str]) -> dict[str, tuple[datetime, dict[str, Any]]]:
    from app.models.index_valuation import IndexValuation

    codes = [c for c in codes if c]
    if not codes:
        return {}
    rows = db.query(IndexValuation).filter(IndexValuation.index_code.in_(codes)).all()
    out: dict[str, tuple[datetime, dict[str, Any]]] = {}
    for row in rows:
        out[row.index_code] = (
            row.updated_at or datetime.utcnow(),
            {
                "index_code": row.index_code,
                "name": row.name or "",
                "pe": row.pe,
                "pb": row.pb,
                "pe_percentile": row.pe_percentile,
                "pb_percentile": row.pb_percentile,
                "eva_type": row.eva_type or "",
                "trade_date": row.trade_date or "",
            },
        )
    return out


def _upsert(db: Any, item: dict[str, Any]) -> None:
    from app.models.index_valuation import IndexValuation

    row = db.get(IndexValuation, item["index_code"])
    if row is None:
        row = IndexValuation(index_code=item["index_code"])
        db.add(row)
    row.name = item.get("name") or ""
    row.pe = item.get("pe")
    row.pb = item.get("pb")
    row.pe_percentile = item.get("pe_percentile")
    row.pb_percentile = item.get("pb_percentile")
    row.eva_type = item.get("eva_type") or ""
    row.trade_date = item.get("trade_date") or ""
    row.updated_at = datetime.utcnow()
    db.commit()


def _refresh(code: str, db: Any) -> Optional[dict[str, Any]]:
    item = _fetch_detail(code)
    if not item:
        return None
    if db is not None:
        try:
            _upsert(db, item)
        except Exception as e:  # noqa: BLE001
            logger.warning("index valuation persist failed for %s: %s", code, e)
    _cache[code] = (time.time(), item)
    return item


def _blank(symbol: str) -> dict[str, Any]:
    return {
        "symbol": symbol,
        "index_code": None,
        "index_name": None,
        "index_pe": None,
        "index_pe_percentile": None,
        "index_pb": None,
        "index_pb_percentile": None,
        "index_level": None,
        "index_level_tone": None,
        "index_advice": None,
        "index_date": None,
        "index_note": None,
        "index_valuation_pending": False,
    }


def _decorate(symbol: str, base: dict[str, Any], item: dict[str, Any], note: str = "") -> dict[str, Any]:
    out = dict(base)
    out.update(
        {
            "index_code": item.get("index_code"),
            "index_name": item.get("name") or None,
            "index_pe": item.get("pe"),
            "index_pe_percentile": item.get("pe_percentile"),
            "index_pb": item.get("pb"),
            "index_pb_percentile": item.get("pb_percentile"),
            "index_date": item.get("trade_date") or None,
            "index_note": note or None,
        }
    )
    band = classify_pe_percentile(item.get("pe_percentile"))
    if band:
        out["index_level"], out["index_level_tone"], out["index_advice"] = band
    return out


def get_index_valuations(
    pairs: Iterable[tuple[str, str]],
    *,
    db: Any = None,
    now: Optional[float] = None,
    max_workers: int = 4,
) -> dict[str, dict[str, Any]]:
    """批量取 ETF 的指数估值。``pairs`` 为 (symbol, name)。

    返回 ``{symbol: fields}``，字段前缀统一 ``index_``，直接挂到
    ``/symbols/valuations`` 的 item 上。命中缓存不请求外部接口。
    """
    ts = time.time() if now is None else now
    out: dict[str, dict[str, Any]] = {}
    wanted: dict[str, list[str]] = {}  # index_code -> [symbol]
    commodities: list[str] = []
    unresolved: list[str] = []

    for symbol, name in pairs:
        code = resolve_index_code(symbol, name)
        if code == COMMODITY_TAG:
            commodities.append(symbol)
        elif code:
            wanted.setdefault(code, []).append(symbol)
        else:
            unresolved.append(symbol)

    for symbol in commodities:
        item = _blank(symbol)  # 商品类连 index_code 都不给，避免前端误读
        item["index_note"] = NOTE_COMMODITY
        out[symbol] = item
    for symbol in unresolved:
        item = _blank(symbol)
        item["index_note"] = NOTE_NO_INDEX
        out[symbol] = item

    if not wanted:
        return out

    # 1) 内存缓存
    fetched: dict[str, dict[str, Any]] = {}
    stale: list[str] = []
    for code in wanted:
        cached = _cache.get(code)
        if cached and ts - cached[0] < MEM_TTL_SEC:
            fetched[code] = cached[1]
        else:
            stale.append(code)

    # 2) DB 缓存，TTL 内直接用
    session = db
    own_db = None
    if stale:
        if session is None:
            from app.database import SessionLocal

            own_db = SessionLocal()
            session = own_db
        try:
            stored = _load_from_db(session, stale) if session is not None else {}
        finally:
            if own_db is not None:
                own_db.close()
        still: list[str] = []
        for code in stale:
            row = stored.get(code)
            if row and ts - row[0].replace(tzinfo=None).timestamp() < TTL_SEC:
                fetched[code] = row[1]
                _cache[code] = (ts, row[1])
            else:
                still.append(code)
        stale = still

    # 3) 抓取缺失的（并发；每线程独立 session，SQLite 连接不可跨线程共用）
    if stale:

        def _job(code: str) -> tuple[str, Optional[dict[str, Any]]]:
            from app.database import SessionLocal

            db_local = None
            try:
                db_local = SessionLocal()
            except Exception:  # noqa: BLE001 - 落库失败不影响本次取值
                db_local = None
            try:
                return code, _refresh(code, db_local)
            finally:
                if db_local is not None:
                    db_local.close()

        for code, item in _pool.map(_job, stale):
            if item:
                fetched[code] = item

    for code, symbols in wanted.items():
        item = fetched.get(code)
        for symbol in symbols:
            if item is None:
                blank = _blank(symbol)
                blank["index_code"] = code
                blank["index_note"] = NOTE_FETCH_FAILED
                blank["index_valuation_pending"] = True
                out[symbol] = blank
            else:
                out[symbol] = _decorate(symbol, _blank(symbol), item)
    return out


def clear_cache() -> None:
    _cache.clear()
