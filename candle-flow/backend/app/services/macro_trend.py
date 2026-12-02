"""股债收益差 ERP 与 A股巴菲特指标的**历史序列**（纯展示层）。

给资产配置页的两张宏观卡片提供走势图数据，口径与当日快照严格对齐：

ERP 历史
    沪深300 滚动市盈率（乐咕 ``stock_index_pe_lg``，月度）+ 10 年期国债收益率
    （``bond_zh_us_rate``，日度）→ 按月对齐后算 ``100/PE - 国债``。
    末端用当日快照值做**整体平移**（上限 ±1pct），保证图线终点与卡片数字一致；
    平移超过上限说明两个 PE 源口径差太多，此时不平移、只如实展示，
    避免为了"看起来一致"而扭曲整条曲线。

巴菲特指标历史
    乐咕 ``stock_buffett_index_lg`` 有 2005 年起的日度「总市值 / GDP」序列，
    但其绝对水平与本站口径（沪深交易所概览 + 北交所汇总）差约 30%，
    直接画会和卡片上的 61.64% 打架。因此按**等比锚定**：
    ``history = raw × (当日官方比值 / raw 末值)``——
    历史形状取自第三方序列，绝对水平对齐当日官方口径。
    锚定系数随当日总市值实时变化，所以只缓存 raw 序列，锚定在请求时算。

口径纪律
- 分档一律按**绝对水平**（ERP 4pct、巴菲特 80/120），不用历史分位，
  与卡片上的信号判定同源，避免"图说便宜、卡片说贵"。
- 纯展示：不参与 composite_score、不写 SCORING_VERSION、不产生调仓信号。
- 抓取失败降级到 DB 里的旧 raw 序列并标记 ``stale``，不猜值。
"""

import json
import logging
import time
from datetime import date, datetime, timedelta
from typing import Any

logger = logging.getLogger(__name__)

TTL_SEC = 6 * 3600
MAX_POINTS = 420

# 区间键 → 自然日天数（None = 全部）
RANGES: dict[str, int | None] = {
    "3m": 90,
    "6m": 182,
    "1y": 365,
    "3y": 1095,
    "5y": 1825,
    "10y": 3650,
    "all": None,
}
DEFAULT_RANGE = "10y"
RANGE_LABELS: dict[str, str] = {
    "3m": "近3月",
    "6m": "近6月",
    "1y": "近1年",
    "3y": "近3年",
    "5y": "近5年",
    "10y": "近10年",
    "all": "全部",
}

# ERP 绝对水平分带（pct）。绿色 = 股票便宜 = 机会，红色 = 股票贵 = 风险。
ERP_BANDS: list[dict[str, Any]] = [
    {"from": 6.0, "to": None, "label": "极高 · 股票极便宜", "color": "#e9f8e5", "line": "#52c41a"},
    {"from": 4.0, "to": 6.0, "label": "高 · 股票便宜", "color": "#f4fcf1", "line": "#95de64"},
    {"from": 2.0, "to": 4.0, "label": "适中", "color": "#fafafa", "line": "#d9d9d9"},
    {"from": 0.0, "to": 2.0, "label": "低 · 股票偏贵", "color": "#fff8e6", "line": "#ffc53d"},
    {"from": None, "to": 0.0, "label": "极低 · 股票很贵", "color": "#fff1f0", "line": "#ff7875"},
]

# 巴菲特指标分带（%），阈值与 macro_buffett.LOW_CUTOFF/HIGH_CUTOFF 同源。
BUFFETT_BANDS: list[dict[str, Any]] = [
    {"from": None, "to": 80.0, "label": "高仓位 / 满仓", "color": "#e9f8e5", "line": "#52c41a"},
    {"from": 80.0, "to": 120.0, "label": "中性仓位", "color": "#fafafa", "line": "#d9d9d9"},
    {"from": 120.0, "to": None, "label": "降仓 / 止盈", "color": "#fff1f0", "line": "#ff7875"},
]

NOTE_ERP = (
    "ERP 历史 = 沪深300 盈利收益率(1/PE) − 10年期国债收益率，日度序列；"
    "PE 以官方月度估值为锚、按沪深300 日线涨跌推算，月末锚点与官方值一致。"
    "末端已与当日快照对齐。分带按绝对值（≥6 极高 / 4~6 高 / 2~4 适中 / <2 偏低），"
    "与卡片信号同源，非历史分位。"
)
NOTE_BUFFETT = (
    "历史曲线取自第三方总市值序列，并按当日官方「沪深北总市值 / GDP」比值等比锚定，"
    "故历史绝对值为参考估算、形状可信；末端与卡片当日比值一致。"
    "阈值 80% / 120% 为经验值。"
)

_cache: tuple[float, dict[str, Any]] | None = None


def _num(value: Any) -> float | None:
    if value in (None, "", "-", "--"):
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if v == v else None  # NaN 过滤


# --------------------------------------------------------------------------- 抓取


def _fetch_erp_raw() -> list[list[Any]]:
    """沪深300 日度 ERP → [[date, erp], ...]。

    乐咕只给**月度** PE（月末交易日快照），直接画会让「近3月」只有 3 个点。
    这里用月度 PE 作锚、按沪深300 日线涨跌把 PE 加密到日度：
    ``PE_t = PE_m × close_t / close_m``——假设月内 TTM 盈利不变（事实上财报按季发布，
    月内确实不变），因此月末锚点与官方月度值**严格相等**，中间点只反映价格波动。
    """
    import akshare as ak
    import pandas as pd

    pe_df = ak.stock_index_pe_lg(symbol="沪深300")
    if pe_df is None or getattr(pe_df, "empty", True):
        raise ValueError("沪深300 市盈率历史为空")
    col = "滚动市盈率"
    if col not in pe_df.columns or "指数" not in pe_df.columns:
        raise ValueError("市盈率历史字段缺失")

    anchors = pe_df[["日期", "指数", col]].copy()
    anchors[col] = pd.to_numeric(anchors[col], errors="coerce")
    anchors["指数"] = pd.to_numeric(anchors["指数"], errors="coerce")
    anchors = anchors.dropna(subset=[col, "指数"])
    anchors = anchors[(anchors[col] > 0) & (anchors["指数"] > 0)]
    if anchors.empty:
        raise ValueError("市盈率历史无有效值")
    anchors["日期"] = pd.to_datetime(anchors["日期"])
    anchors = anchors.rename(columns={"日期": "date", col: "pe_m", "指数": "idx_m"})
    anchors = anchors.sort_values("date")

    day_df = ak.stock_zh_index_daily(symbol="sh000300")
    if day_df is None or getattr(day_df, "empty", True):
        raise ValueError("沪深300 日线为空")
    days = day_df[["date", "close"]].copy()
    days["date"] = pd.to_datetime(days["date"])
    days["close"] = pd.to_numeric(days["close"], errors="coerce")
    days = days.dropna(subset=["close"]).sort_values("date")

    merged = pd.merge_asof(days, anchors, on="date", direction="backward")
    merged = merged.dropna(subset=["pe_m", "idx_m"])
    if merged.empty:
        raise ValueError("PE 锚点与日线无法对齐")
    merged["pe"] = merged["pe_m"] * merged["close"] / merged["idx_m"]

    bond_df = ak.bond_zh_us_rate(start_date="20050101")
    if bond_df is None or getattr(bond_df, "empty", True):
        raise ValueError("国债收益率历史为空")
    bcol = "中国国债收益率10年"
    if bcol not in bond_df.columns:
        raise ValueError("国债收益率字段缺失")
    bond = bond_df[["日期", bcol]].copy()
    bond[bcol] = pd.to_numeric(bond[bcol], errors="coerce")
    bond = bond.dropna(subset=[bcol])
    if bond.empty:
        raise ValueError("国债收益率历史无有效值")
    bond["日期"] = pd.to_datetime(bond["日期"])
    bond = bond.rename(columns={"日期": "date", bcol: "bond"}).sort_values("date")

    merged = pd.merge_asof(merged, bond, on="date", direction="backward")
    merged = merged.dropna(subset=["bond", "pe"])
    if merged.empty:
        raise ValueError("PE 与国债序列无法对齐")

    merged["erp"] = 100.0 / merged["pe"] - merged["bond"]
    return [
        [row["date"].strftime("%Y-%m-%d"), round(float(row["erp"]), 4)]
        for _, row in merged.iterrows()
    ]


def _fetch_buffett_raw() -> list[list[Any]]:
    """乐咕巴菲特指标日度序列 → [[date, ratio%], ...]（原始口径，未锚定）。"""
    import akshare as ak
    import pandas as pd

    df = ak.stock_buffett_index_lg()
    if df is None or getattr(df, "empty", True):
        raise ValueError("巴菲特指标历史为空")
    need = {"日期", "总市值", "GDP"}
    if not need.issubset(set(df.columns)):
        raise ValueError(f"巴菲特指标历史字段缺失：{sorted(set(df.columns))}")

    out: list[list[Any]] = []
    for _, row in df.iterrows():
        mv = _num(row["总市值"])
        gdp = _num(row["GDP"])
        if mv is None or gdp is None or mv <= 0 or gdp <= 0:
            continue
        d = str(row["日期"])[:10]
        out.append([d, round(mv / gdp * 100, 4)])
    if not out:
        raise ValueError("巴菲特指标历史无有效值")
    out.sort(key=lambda x: x[0])
    return out


def _fetch_all_raw() -> dict[str, Any]:
    """独立抓取两条序列，避免一个源失败把另一条也拖成空图。

    单源失败时保留错误台账并返回另一源的完整数据；调用方仍会结合 DB
    旧缓存补齐失败项。这里绝不用部分股票/部分日期冒充完整历史。
    """
    out: dict[str, Any] = {"updated_at": datetime.now().isoformat(timespec="seconds")}
    errors: dict[str, str] = {}
    for key, fetcher in (("erp", _fetch_erp_raw), ("buffett", _fetch_buffett_raw)):
        try:
            out[key] = fetcher()
        except Exception as e:  # noqa: BLE001 - 两源必须隔离故障
            logger.warning("macro trend %s fetch failed: %s", key, e)
            errors[key] = str(e)
    if errors:
        out["source_errors"] = errors
    return out


# ------------------------------------------------------------------------- 持久化


def _load_db(db: Any) -> dict[str, Any] | None:
    """读缓存；表缺失/损坏一律当作没有缓存，不影响主流程。"""
    from app.models.macro_trend import MacroTrend

    try:
        row = db.get(MacroTrend, 1)
    except Exception as e:  # noqa: BLE001 - 升级瞬间表可能还不存在
        logger.warning("macro_trend cache read failed: %s", e)
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass
        return None
    if row is None or not row.payload:
        return None
    try:
        payload = json.loads(row.payload)
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    payload["_saved_at"] = row.updated_at.isoformat() if row.updated_at else None
    return payload


def _save_db(db: Any, payload: dict[str, Any]) -> None:
    from app.models.macro_trend import MacroTrend

    try:
        row = db.get(MacroTrend, 1)
        if row is None:
            row = MacroTrend(id=1)
            db.add(row)
        row.payload = json.dumps(payload, ensure_ascii=False)
        row.updated_at = datetime.now()
        db.commit()
    except Exception as e:  # noqa: BLE001 - 缓存写失败不该让接口 500
        logger.warning("macro_trend cache write failed: %s", e)
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass


def _raw(db: Any, *, now: float | None = None, force: bool = False) -> tuple[dict[str, Any], bool]:
    """返回 (raw 序列, stale)。stale=True 表示本次抓取失败、用的是旧缓存。"""
    global _cache
    ts = time.time() if now is None else now
    if not force and _cache and ts - _cache[0] < TTL_SEC:
        return _cache[1], False

    own_db = None
    session = db
    if session is None:
        from app.database import SessionLocal

        own_db = SessionLocal()
        session = own_db
    try:
        stored = _load_db(session) if session is not None else None
        fresh = False
        if stored and stored.get("_saved_at"):
            try:
                fresh = ts - datetime.fromisoformat(stored["_saved_at"]).timestamp() < TTL_SEC
            except ValueError:
                fresh = False
        if fresh:
            _cache = (ts, stored)
            return stored, bool(stored.get("stale"))

        try:
            fetched = _fetch_all_raw()
            # 本次失败的序列用旧缓存补齐；缓存缺该键时保持空，不伪造。
            partial = False
            for key in ("erp", "buffett"):
                if fetched.get(key):
                    continue
                partial = True
                if stored and stored.get(key):
                    fetched[key] = stored[key]
            if partial:
                fetched["stale"] = True
                fetched.setdefault("source_errors", {})["cache"] = "部分序列使用上次成功缓存"
            if session is not None:
                _save_db(session, fetched)
            _cache = (ts, fetched)
            return fetched, partial
        except Exception as e:  # noqa: BLE001 - 外部接口异常一律降级
            logger.warning("macro trend fetch failed, fallback to db: %s", e)
            if stored:
                _cache = (ts, stored)
                return stored, True
            # 冷缓存 + 双源故障也返回完整空壳，由前端显示「暂无数据」，
            # 不能把整个接口变成 500（axios 失败后连区间按钮/错误原因都丢失）。
            return {"updated_at": None, "stale": True, "source_errors": {"all": str(e)}}, True
    finally:
        if own_db is not None:
            own_db.close()


# --------------------------------------------------------------------------- 变换


def _clip_range(points: list[list[Any]], days: int | None) -> list[list[Any]]:
    if not days or not points:
        return points
    last = date.fromisoformat(str(points[-1][0])[:10])
    cutoff = (last - timedelta(days=days)).isoformat()
    return [p for p in points if str(p[0])[:10] >= cutoff]


def _sample(points: list[list[Any]], max_points: int = MAX_POINTS) -> list[list[Any]]:
    """等距抽样，保留首尾点；点数超限时不影响趋势形态。"""
    n = len(points)
    if n <= max_points or max_points < 3:
        return points
    step = (n - 1) / (max_points - 1)
    idx = sorted({int(round(i * step)) for i in range(max_points)} | {0, n - 1})
    return [points[i] for i in idx]


def _anchor_buffett(points: list[list[Any]], current: float | None) -> list[list[Any]]:
    """等比锚定到当日官方比值；缺当前值则原样返回。"""
    if not points or current is None:
        return points
    last = _num(points[-1][1])
    if not last or last <= 0:
        return points
    k = current / last
    return [[d, round(v * k, 2)] for d, v in points]


def _align_erp(points: list[list[Any]], current: float | None) -> list[list[Any]]:
    """整体平移到当日快照值；位移超过 1pct 视为口径差异过大，不平移。"""
    if not points or current is None:
        return points
    last = _num(points[-1][1])
    if last is None:
        return points
    offset = current - last
    if abs(offset) > 1.0:
        logger.info("erp history offset %.2f exceeds cap, keep raw series", offset)
        return points
    return [[d, round(v + offset, 2)] for d, v in points]


def _band_payload(bands: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [dict(b) for b in bands]


def _current_snapshot(db: Any) -> dict[str, Any]:
    """取当日快照值用于锚定；失败返回空 dict（锚定自动跳过）。"""
    out: dict[str, Any] = {}
    try:
        from app.services.macro_buffett import get_buffett

        b = get_buffett(db)
        out["buffett_ratio"] = _num(b.get("ratio_pct"))
        out["buffett_date"] = b.get("market_date") or ""
    except Exception as e:  # noqa: BLE001
        logger.warning("buffett snapshot unavailable for anchoring: %s", e)
    try:
        from app.services.macro_erp import get_erp

        e_item = get_erp(db)
        out["erp"] = _num(e_item.get("erp"))
        out["erp_date"] = e_item.get("pe_date") or ""
        out["bond_yield"] = _num(e_item.get("bond_yield_10y"))
        out["pe"] = _num(e_item.get("pe"))
    except Exception as e:  # noqa: BLE001
        logger.warning("erp snapshot unavailable for anchoring: %s", e)
    return out


def get_trend(db: Any = None, range_key: str = DEFAULT_RANGE) -> dict[str, Any]:
    """返回指定区间的 ERP / 巴菲特指标历史序列。"""
    key = range_key if range_key in RANGES else DEFAULT_RANGE
    days = RANGES[key]
    raw, stale = _raw(db)
    snap = _current_snapshot(db)

    erp_pts = _sample(_clip_range(_align_erp(raw.get("erp") or [], snap.get("erp")), days))
    buf_pts = _sample(
        _clip_range(_anchor_buffett(raw.get("buffett") or [], snap.get("buffett_ratio")), days)
    )

    def _stat(points: list[list[Any]]) -> dict[str, Any]:
        vals = [v for _, v in points if v is not None]
        return {
            "first": points[0][0] if points else None,
            "last": points[-1][0] if points else None,
            "min": round(min(vals), 2) if vals else None,
            "max": round(max(vals), 2) if vals else None,
            "latest": round(vals[-1], 2) if vals else None,
        }

    return {
        "range": key,
        "range_label": RANGE_LABELS[key],
        "ranges": [{"key": k, "label": v} for k, v in RANGE_LABELS.items()],
        "as_of": raw.get("updated_at"),
        "stale": stale,
        "source_errors": raw.get("source_errors") or {},
        "snapshot": snap,
        "erp": {
            "unit": "pct",
            "points": erp_pts,
            "bands": _band_payload(ERP_BANDS),
            # 阈值线只在这里定义一处，前端不得另写一套，避免图与卡片判定打架。
            "ref_lines": [
                {"value": 4.0, "label": "高位 4.0", "color": "#52c41a"},
                {"value": 2.0, "label": "偏低 2.0", "color": "#faad14"},
            ],
            "cutoff_high": 4.0,
            "stat": _stat(erp_pts),
            "note": NOTE_ERP,
        },
        "buffett": {
            "unit": "%",
            "points": buf_pts,
            "bands": _band_payload(BUFFETT_BANDS),
            "ref_lines": [
                {"value": 80.0, "label": "低估 80%", "color": "#52c41a"},
                {"value": 120.0, "label": "高估 120%", "color": "#ff7875"},
            ],
            "cutoff_low": 80.0,
            "cutoff_high": 120.0,
            "stat": _stat(buf_pts),
            "note": NOTE_BUFFETT,
        },
    }


def clear_cache() -> None:
    global _cache
    _cache = None
