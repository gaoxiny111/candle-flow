"""A股巴菲特指标（沪深北交易所总市值 / 名义GDP TTM）与仓位信号（纯展示层）。

巴菲特指标 = 沪深北交易所上市公司总市值 / 名义GDP(TTM) × 100，衡量市场整体估值水位。

数据源：
- 上交所总市值：akshare ``stock_sse_summary()`` 的「总市值 / 股票」列（亿元）
- 深交所总市值：akshare ``stock_szse_summary()`` 的「股票 / 总市值」（元，÷1e8 转亿元）
- 北交所总市值：北交所官方股票清单 + 腾讯行情逐券总市值汇总；东财接口仅作备用
- GDP：akshare ``macro_china_gdp()`` 季度累计值，拆成单季后取最近 4 季 TTM（亿元）

口径说明（必须随展示透出，避免误读）：
- 总市值必须覆盖沪、深、北三家；缺任何一家都不发布完整比值，避免把沪深两市冒充全市场。
- 交易所概览口径含其上市股份（可能含 B 股），不含中国香港及境外上市部分。
- 总市值为实时截面、GDP 为季度数据，二者日期天然不同，前端须分别标注。
- 阈值按用户经验值：<80% 高仓位/满仓；80%~120%（含端点）中性；>120% 降仓/止盈。
- 纯展示：不参与 composite_score、不自动执行调仓、不写 SCORING_VERSION。

akshare 的 ``stock_buffett_index_lg`` 已失效、``macro_china_stock_market_cap``
数据停在 2008 年，故改为上述底层接口自行计算。任何抓取异常都降级到 DB
最近一次成功快照，不猜值、不造假。
"""

import json
import logging
import re
import time
from datetime import datetime, timedelta
from typing import Any

logger = logging.getLogger(__name__)

LOW_CUTOFF = 80.0
HIGH_CUTOFF = 120.0
# 市值盘中变化，DB 快照 30 分钟、进程内缓存 5 分钟；既避免每次打开都打外部接口，
# 也不会让页面在半天后仍展示上午的截面。
TTL_SEC = 30 * 60
MEM_TTL_SEC = 5 * 60
SOURCE = "沪深交易所总市值概览 + 北交所官方清单与腾讯行情汇总 + 国家统计局季度GDP"
MARKET_SCOPE = "沪深北交易所上市公司股份总市值（含交易所口径内B股，不含中国香港及境外上市部分）"

NOTE = (
    "巴菲特指标 = 沪深北交易所总市值 / 名义GDP(TTM)："
    f"<{LOW_CUTOFF:.0f}% 高仓位/满仓、{LOW_CUTOFF:.0f}%~{HIGH_CUTOFF:.0f}% 中性、"
    f">{HIGH_CUTOFF:.0f}% 降仓/止盈。"
    "80%/120% 为国内经验阈值，非巴菲特原文，也非历史分位；"
    "总市值为盘中截面、GDP 为季度值，二者日期不同。"
    f"来源：{SOURCE}。仅供研究参考，不构成投资建议。"
)

SIGNALS: dict[str, dict[str, str]] = {
    "heavy": {
        "key": "heavy",
        "name": "高仓位 / 满仓",
        "action": "积极配置",
        "detail": "市场整体估值偏低，风险补偿充足。可提高权益仓位至高位，积极配置宽基与低估资产。",
        "tone": "hot",
    },
    "neutral": {
        "key": "neutral",
        "name": "中性仓位",
        "action": "红利收息 + 结构性机会",
        "detail": "指标处于常态区间，估值中性。维持中性仓位，以红利收息打底，兼顾结构性机会。",
        "tone": "calm",
    },
    "reduce": {
        "key": "reduce",
        "name": "降仓 / 止盈",
        "action": "逐步兑现利润",
        "detail": "市场整体估值偏高，风险积聚。逐步降低权益仓位，兑现利润并提高现金/固收比例。",
        "tone": "warn",
    },
    "unknown": {
        "key": "unknown",
        "name": "信号暂缺",
        "action": "维持现有仓位",
        "detail": "总市值或 GDP 数据不全，无法给出仓位建议；不得用猜测值代替缺失指标。",
        "tone": "muted",
    },
}

_cache: tuple[float, dict[str, Any]] | None = None


def _num(value: Any) -> float | None:
    if value in (None, "", "-", "--"):
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if v == v else None


def _market_date() -> str:
    """市值截面日期：按 Asia/Shanghai 取最近工作日（周末回退周五）。

    交易所概览接口本身不返回日期字段，因此这里明确使用 A 股时区，避免服务器
    处于 UTC 时把日期写错；法定节假日仍以交易所概览的实际数据为准。
    """
    from app.services.akshare_client import is_cn_weekday, trading_today

    day = trading_today()
    while not is_cn_weekday(day):
        day -= timedelta(days=1)
    return day.isoformat()


def _bse_codes() -> list[str]:
    """北交所官方股票清单，返回标准化 6 位代码。

    直接调用北交所官方接口并显式禁用本机代理，避免 akshare 封装没有超时、
    在云端代理环境偶发挂起的问题。
    """
    import requests

    session = requests.Session()
    session.trust_env = False
    url = "https://www.bse.cn/nqxxController/nqxxCnzq.do"
    headers = {"User-Agent": "Mozilla/5.0"}
    payload = {
        "page": "0", "typejb": "T", "xxfcbj[]": "2", "xxzqdm": "",
        "sortfield": "xxzqdm", "sorttype": "asc",
    }
    codes: list[str] = []
    seen: set[str] = set()
    try:
        resp = session.post(url, data=payload, headers=headers, timeout=15)
        resp.raise_for_status()
        text = resp.text
        try:
            first = json.loads(text[text.find("["):-1])
            total_pages = int(first[0]["totalPages"])
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise ValueError("北交所股票清单解析失败") from exc
        for page in range(total_pages):
            payload["page"] = str(page)
            resp = session.post(url, data=payload, headers=headers, timeout=15)
            resp.raise_for_status()
            text = resp.text
            try:
                rows = json.loads(text[text.find("["):-1])[0]["content"]
            except (ValueError, KeyError, IndexError, TypeError) as exc:
                raise ValueError("北交所股票清单分页解析失败") from exc
            for row in rows:
                code = str(row.get("xxzqdm") or "").strip().zfill(6)
                # 北交所股票代码段：43/83/87/88/89 以及 2024 年后的 92 段。
                if re.fullmatch(r"(?:43|83|87|88|89|92)\d{4}", code) and code not in seen:
                    seen.add(code)
                    codes.append(code)
    finally:
        session.close()
    if not codes:
        raise ValueError("北交所股票清单无有效代码")
    return sorted(codes)


def _parse_tencent_bse_quotes(text: str) -> dict[str, float]:
    """解析腾讯北交所行情，字段 45 为总市值（亿元）。"""
    values: dict[str, float] = {}
    for line in text.split(";"):
        if not line or "=" not in line:
            continue
        key, payload = line.split("=", 1)
        code = key.strip().replace("v_bj", "")
        fields = payload.strip().strip('"').split("~")
        value = _num(fields[45]) if len(fields) > 45 else None
        if value is not None and value > 0:
            values[code] = value
    return values


def _fetch_bse_market_cap() -> tuple[float, str]:
    """返回 (北交所总市值 亿元, 来源说明)。

    主通道用腾讯全市场行情逐券汇总：东财 push2 在服务器上不稳定，不作为唯一来源。
    腾讯返回的总市值字段单位为亿元；任何一只股票缺值都视为口径不完整并整体失败，
    随后尝试东财全量快照兜底。两家都失败时抛错，绝不拿部分股票冒充北交所全口径。
    """
    import requests

    codes = _bse_codes()
    session = requests.Session()
    session.trust_env = False
    values: dict[str, float] = {}
    try:
        for start in range(0, len(codes), 80):
            batch = codes[start:start + 80]
            resp = session.get(
                "https://qt.gtimg.cn/q=" + ",".join(f"bj{code}" for code in batch),
                headers={"User-Agent": "Mozilla/5.0", "Referer": "https://finance.qq.com/"},
                timeout=10,
            )
            resp.raise_for_status()
            text = resp.content.decode("gbk", errors="replace")
            # 腾讯字段 45 = 总市值（亿元）；43/44 为市盈率/流通市值，不能错位。
            values.update(_parse_tencent_bse_quotes(text))
    finally:
        session.close()

    missing = [code for code in codes if code not in values]
    if not missing:
        return round(sum(values[code] for code in codes), 1), "北交所官方清单 + 腾讯行情逐券汇总"
    logger.warning("tencent BSE market cap incomplete: %s/%s", len(values), len(codes))

    # 备用通道：东财京 A 股实时行情。其总市值单位是元。
    import akshare as ak

    df = ak.stock_bj_a_spot_em()
    if df is None or getattr(df, "empty", True) or "总市值" not in df.columns:
        raise ValueError("北交所总市值取数不完整")
    if "代码" in df.columns:
        quoted = {str(v or "").strip().split(".")[0].zfill(6) for v in df["代码"].tolist()}
        if any(code not in quoted for code in codes):
            raise ValueError("北交所备用行情覆盖不完整")
    total = sum(v for v in (_num(x) for x in df["总市值"].tolist()) if v is not None and v > 0)
    if total <= 0:
        raise ValueError("北交所总市值无效")
    return round(total / 1e8, 1), "东方财富北交所实时行情汇总"


def _fetch_market_cap() -> dict[str, Any]:
    """返回沪深北三家合计及分交易所明细（亿元）。

    深交所 ``stock_szse_summary`` 的默认日期硬编码为 2024-08-30，
    必须显式传入本次市值截面日；否则沪深北虽然都「有值」，深市仍会
    静默使用两年前的旧快照， completeness 检查无法发现这种陈旧数据。
    """
    import akshare as ak

    market_date = _market_date()
    sse = ak.stock_sse_summary()
    if sse is None or getattr(sse, "empty", True):
        raise ValueError("上交所概览数据为空")
    sse_rows = sse.loc[sse["项目"] == "总市值", "股票"]
    if sse_rows.empty:
        raise ValueError("上交所总市值字段缺失")
    sse_cap = _num(sse_rows.iloc[0])
    if sse_cap is None or sse_cap <= 0:
        raise ValueError("上交所总市值无效")

    szse = ak.stock_szse_summary(date=market_date.replace("-", ""))
    if szse is None or getattr(szse, "empty", True):
        raise ValueError("深交所概览数据为空")
    szse_rows = szse.loc[szse["证券类别"] == "股票", "总市值"]
    if szse_rows.empty:
        raise ValueError("深交所股票总市值字段缺失")
    szse_cap_yuan = _num(szse_rows.iloc[0])
    if szse_cap_yuan is None or szse_cap_yuan <= 0:
        raise ValueError("深交所总市值无效")
    szse_cap = szse_cap_yuan / 1e8

    bse_cap, bse_source = _fetch_bse_market_cap()
    breakdown = {"sh": round(sse_cap, 1), "sz": round(szse_cap, 1), "bj": round(bse_cap, 1)}
    # 用已展示的三家明细求和，保证 API 中「合计 == 沪 + 深 + 北」严格成立。
    total = sum(breakdown.values())
    return {
        "market_cap_yi": round(total, 1),
        "market_breakdown_yi": breakdown,
        "market_cap_sources": {"sh": "上交所概览", "sz": "深交所概览", "bj": bse_source},
        "market_date": market_date,
    }


def _fetch_gdp_ttm() -> tuple[float | None, str]:
    """返回 (名义GDP TTM 亿元, 区间标签如 2025Q4~2026Q3)。"""
    import akshare as ak

    df = ak.macro_china_gdp()
    if df is None or getattr(df, "empty", True):
        raise ValueError("GDP 数据为空")
    if "国内生产总值-绝对值" not in df.columns:
        raise ValueError("GDP 绝对值字段缺失")

    # 季度累计值 → 单季值：Qn = 累计(Q1..Qn) - 累计(Q1..Q(n-1))
    cumulative: dict[tuple[int, int], float] = {}
    for _, row in df.iterrows():
        label = str(row.get("季度") or "")
        m = re.match(r"(\d{4})年第1(?:-(\d))?季度", label)
        if not m:
            continue
        value = _num(row.get("国内生产总值-绝对值"))
        if value is None:
            continue
        cumulative[(int(m.group(1)), int(m.group(2) or 1))] = value

    single: dict[tuple[int, int], float] = {}
    for (year, q), value in cumulative.items():
        base = cumulative.get((year, q - 1), 0.0) if q > 1 else 0.0
        if value > base:
            single[(year, q)] = value - base

    quarters = sorted(single.keys(), reverse=True)[:4]
    if len(quarters) < 4:
        raise ValueError("GDP 不足最近 4 个季度，无法计算 TTM")
    ttm = sum(single[q] for q in quarters)
    if ttm <= 0:
        raise ValueError("GDP TTM 无效")
    oldest, newest = quarters[-1], quarters[0]
    return ttm, f"{oldest[0]}Q{oldest[1]}~{newest[0]}Q{newest[1]}"


def _fetch() -> dict[str, Any]:
    market = _fetch_market_cap()
    cap = market["market_cap_yi"]
    gdp, period = _fetch_gdp_ttm()
    if cap is None or cap <= 0 or gdp is None or gdp <= 0:
        raise ValueError("总市值或 GDP TTM 无效")
    return {
        **market,
        "gdp_ttm_yi": round(gdp, 1),
        "ratio_pct": round(cap / gdp * 100, 2),
        "gdp_period": period,
        "updated_at": datetime.now().isoformat(timespec="seconds"),
    }


def _market_coverage(breakdown: dict[str, Any] | None) -> dict[str, Any]:
    """三大交易所覆盖台账；任一缺失即不完整。"""
    values = breakdown if isinstance(breakdown, dict) else {}
    names = {"sh": "上交所", "sz": "深交所", "bj": "北交所"}
    covered = [key for key in names if (_num(values.get(key)) or 0) > 0]
    missing = [names[key] for key in names if key not in covered]
    return {
        "expected": 3,
        "fetched": len(covered),
        "complete": len(covered) == 3,
        "covered": [names[key] for key in covered],
        "missing": missing,
    }


def _load_db(db: Any) -> dict[str, Any] | None:
    from app.models.macro_buffett import MacroBuffett

    row = db.get(MacroBuffett, 1)
    if row is None:
        return None
    try:
        breakdown = json.loads(row.market_breakdown_json or "{}")
    except (TypeError, ValueError, json.JSONDecodeError):
        breakdown = {}
    return {
        "market_cap_yi": row.market_cap_yi,
        "market_breakdown_yi": breakdown,
        "gdp_ttm_yi": row.gdp_ttm_yi,
        "ratio_pct": row.ratio_pct,
        "market_date": row.market_date or "",
        "gdp_period": row.gdp_period or "",
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
        "_coverage_complete": _market_coverage(breakdown)["complete"],
    }


def _upsert(db: Any, item: dict[str, Any]) -> None:
    from app.models.macro_buffett import MacroBuffett

    row = db.get(MacroBuffett, 1)
    if row is None:
        row = MacroBuffett(id=1)
        db.add(row)
    row.market_cap_yi = item["market_cap_yi"]
    row.market_breakdown_json = json.dumps(item.get("market_breakdown_yi") or {}, ensure_ascii=False)
    row.gdp_ttm_yi = item["gdp_ttm_yi"]
    row.ratio_pct = item["ratio_pct"]
    row.market_date = item["market_date"]
    row.gdp_period = item["gdp_period"]
    row.updated_at = datetime.now()
    db.commit()


def get_buffett(db: Any = None, *, now: float | None = None) -> dict[str, Any]:
    """返回巴菲特指标快照 + 仓位信号；抓取失败降级到 DB。"""
    global _cache
    ts = time.time() if now is None else now
    if _cache and ts - _cache[0] < MEM_TTL_SEC:
        return _package(_cache[1])

    own_db = None
    session = db
    if session is None:
        from app.database import SessionLocal

        own_db = SessionLocal()
        session = own_db

    try:
        stored = _load_db(session) if session is not None else None
        fresh = False
        if stored and stored.get("updated_at"):
            try:
                fresh = (
                    stored.get("_coverage_complete") is True
                    and ts - datetime.fromisoformat(stored["updated_at"]).timestamp() < TTL_SEC
                )
            except ValueError:
                fresh = False
        if fresh:
            _cache = (ts, stored)
            return _package(stored)

        try:
            fetched = _fetch()
            if session is not None:
                _upsert(session, fetched)
            _cache = (ts, fetched)
            return _package(fetched)
        except Exception as e:  # noqa: BLE001 - 外部接口异常一律降级
            logger.warning("buffett indicator fetch failed, fallback to db: %s", e)
            if stored:
                _cache = (ts, stored)
                return _package(stored)
            return _package({})
    finally:
        if own_db is not None:
            own_db.close()


def _package(item: dict[str, Any]) -> dict[str, Any]:
    """按经验阈值分档并给出仓位信号；三大交易所缺一不可。"""
    breakdown = item.get("market_breakdown_yi")
    if not isinstance(breakdown, dict):
        breakdown = {}
    breakdown = {key: breakdown.get(key) for key in ("sh", "sz", "bj")}
    coverage = _market_coverage(breakdown)
    ratio = item.get("ratio_pct")
    # 有总市值却没有三大交易所明细（例如旧版 DB 快照）时，禁止继续展示完整比值。
    if item.get("market_cap_yi") is not None and not coverage["complete"]:
        ratio = None
    if ratio is None:
        level, signal = "数据暂缺", SIGNALS["unknown"]
    elif ratio < LOW_CUTOFF:
        level, signal = "低估", SIGNALS["heavy"]
    elif ratio <= HIGH_CUTOFF:
        level, signal = "中性", SIGNALS["neutral"]
    else:
        level, signal = "高估", SIGNALS["reduce"]
    clean_item = {k: v for k, v in item.items() if not k.startswith("_")}
    return {
        **clean_item,
        # 空数据也必须保留完整键位，避免前端把 undefined 当数字调用 toFixed。
        "market_cap_yi": item.get("market_cap_yi"),
        "market_breakdown_yi": breakdown,
        "market_coverage": coverage,
        "market_scope": MARKET_SCOPE,
        "gdp_ttm_yi": item.get("gdp_ttm_yi"),
        "ratio_pct": ratio,
        "market_date": item.get("market_date") or "",
        "gdp_period": item.get("gdp_period") or "",
        "updated_at": item.get("updated_at"),
        "source": SOURCE,
        "level": level,
        "signal": signal,
        "low_cutoff": LOW_CUTOFF,
        "high_cutoff": HIGH_CUTOFF,
        "note": NOTE,
        "data_note": (
            f"总市值 {item.get('market_date') or '—'}（沪深北 {coverage['fetched']}/3 家） · "
            f"GDP {item.get('gdp_period') or '—'}（季度 TTM，日期不同）"
        ),
    }


def clear_cache() -> None:
    global _cache
    _cache = None
