"""美林投资时钟（Merrill Lynch Investment Clock）——PMI × CPI 四象限定位（纯展示层）。

判定口径（与用户给的极简矩阵一致，不做扩展）
- 增长（横轴）：官方制造业 PMI。``PMI ≥ 50`` 为扩张（增长↑），``< 50`` 为收缩（增长↓）。
- 通胀（纵轴）：CPI 同比。**上行/下行用「近 3 月均值 vs 前 3 月均值」判断**，
  不用「本月 − 上月」——单月 CPI 同比受基数与食品项影响，0.1pp 的抖动就会
  把象限从复苏翻到过热，那是噪声不是拐点。规则调整只在本文件生效。

四象限与最优资产
    复苏（增长↑ 通胀↓）→ 股票
    过热（增长↑ 通胀↑）→ 大宗商品
    滞胀（增长↓ 通胀↑）→ 现金 / 短债
    衰退（增长↓ 通胀↓）→ 债券

口径纪律
- 两条序列**各自取最新月份**再判定：PMI 月末公布、CPI 次月上旬公布，
  强行对齐到同一月份会白扔掉最新一期的 PMI。
- 纯展示：不参与 composite_score、不写 SCORING_VERSION、不产生调仓指令。
- 抓取失败降级到 DB 旧序列并标记 ``stale``；无缓存可降级时返回 ``available=False``，
  绝不猜值、也不让首页因为一个第三方接口挂掉而 500。
"""

import json
import logging
import re
import time
from datetime import datetime
from typing import Any

logger = logging.getLogger(__name__)

TTL_SEC = 6 * 3600
TRAIL_MONTHS = 12
PMI_EXPANSION = 50.0
MOM_WINDOW = 3
# CPI 动能绝对值小于该阈值视为「走平」，按回落处理（见 _direction 注释）。
MOM_EPS = 0.02

NOTE = (
    "美林投资时钟：横轴 = 官方制造业 PMI（≥50 扩张），"
    "纵轴 = CPI 同比动能（近3月均值 − 前3月均值，>0 上行）。"
    "PMI 月末公布、CPI 次月上旬公布，两条序列各自取最新月份。"
    "纯展示指标，不参与个股评分与自动调仓。"
)

QUADRANTS: list[dict[str, Any]] = [
    {
        "key": "recovery",
        "name": "复苏期",
        "growth": "up",
        "inflation": "down",
        "condition": "PMI ≥ 50 且 CPI 回落",
        "assets": ["股票"],
        "action": "股票最优 · 成长与顺周期",
        "detail": "经济扩张而通胀未起，盈利修复、利率仍低，权益资产胜率最高。",
        "tone": "cold",
    },
    {
        "key": "overheating",
        "name": "过热期",
        "growth": "up",
        "inflation": "up",
        "condition": "PMI ≥ 50 且 CPI 上行",
        "assets": ["大宗商品"],
        "action": "大宗商品最优 · 降温配置",
        "detail": "增长与通胀同步走高，商品与资源股最受益，权益估值开始承压。",
        "tone": "hot",
    },
    {
        "key": "stagflation",
        "name": "滞胀期",
        "growth": "down",
        "inflation": "up",
        "condition": "PMI < 50 且 CPI 上行",
        "assets": ["现金", "短债"],
        "action": "现金 / 短债最优 · 降低风险敞口",
        "detail": "经济收缩而通胀黏性仍在，盈利与估值双杀，现金为王。",
        "tone": "warn",
    },
    {
        "key": "recession",
        "name": "衰退期",
        "growth": "down",
        "inflation": "down",
        "condition": "PMI < 50 且 CPI 回落",
        "assets": ["债券"],
        "action": "债券最优 · 等待复苏信号",
        "detail": "需求收缩、通胀回落，利率下行利好长久期债券，股票等待右侧。",
        "tone": "calm",
    },
]

_QUAD_BY_KEY = {q["key"]: q for q in QUADRANTS}
_QUAD_BY_STATE = {(q["growth"], q["inflation"]): q for q in QUADRANTS}

_cache: tuple[float, dict[str, Any]] | None = None

_MONTH_RE = re.compile(r"(\d{4})\D+(\d{1,2})")


def _num(value: Any) -> float | None:
    if value in (None, "", "-", "--"):
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if v == v else None  # NaN 过滤


def _month_key(raw: Any) -> str | None:
    """把「2026年11月份」「2026-11-30」统一成 ``2026-11``。"""
    m = _MONTH_RE.search(str(raw))
    if not m:
        return None
    year, month = int(m.group(1)), int(m.group(2))
    if not (1990 <= year <= 2100) or not (1 <= month <= 12):
        return None
    return f"{year:04d}-{month:02d}"


# --------------------------------------------------------------------------- 抓取


def _fetch_pmi_raw() -> list[list[Any]]:
    """官方制造业 PMI（统计局，月度，2008-01 起）→ [[YYYY-MM, pmi], ...]。"""
    import akshare as ak

    df = ak.macro_china_pmi()
    if df is None or getattr(df, "empty", True):
        raise ValueError("官方制造业 PMI 为空")
    col = "制造业-指数"
    if col not in df.columns or "月份" not in df.columns:
        raise ValueError(f"PMI 字段缺失：{sorted(set(df.columns))}")

    out: dict[str, float] = {}
    for _, row in df.iterrows():
        key = _month_key(row["月份"])
        val = _num(row[col])
        if key and val is not None and 0 < val < 100:
            out[key] = round(val, 2)
    if not out:
        raise ValueError("PMI 无有效值")
    return [[k, out[k]] for k in sorted(out)]


def _fetch_cpi_raw() -> list[list[Any]]:
    """CPI 同比（统计局，月度，2008-01 起）→ [[YYYY-MM, cpi_yoy], ...]。"""
    import akshare as ak

    df = ak.macro_china_cpi()
    if df is None or getattr(df, "empty", True):
        raise ValueError("CPI 为空")
    col = "全国-同比增长"
    if col not in df.columns or "月份" not in df.columns:
        raise ValueError(f"CPI 字段缺失：{sorted(set(df.columns))}")

    out: dict[str, float] = {}
    for _, row in df.iterrows():
        key = _month_key(row["月份"])
        val = _num(row[col])
        if key and val is not None and -20 < val < 40:
            out[key] = round(val, 2)
    if not out:
        raise ValueError("CPI 无有效值")
    return [[k, out[k]] for k in sorted(out)]


def _fetch_all_raw() -> dict[str, Any]:
    return {
        "pmi": _fetch_pmi_raw(),
        "cpi": _fetch_cpi_raw(),
        "updated_at": datetime.now().isoformat(timespec="seconds"),
    }


# ------------------------------------------------------------------------- 持久化


def _load_db(db: Any) -> dict[str, Any] | None:
    """读缓存；表缺失/损坏一律当作没有缓存，不影响主流程。"""
    from app.models.macro_clock import MacroClock

    try:
        row = db.get(MacroClock, 1)
    except Exception as e:  # noqa: BLE001 - 升级瞬间表可能还不存在
        logger.warning("macro_clock cache read failed: %s", e)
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
    from app.models.macro_clock import MacroClock

    try:
        row = db.get(MacroClock, 1)
        if row is None:
            row = MacroClock(id=1)
            db.add(row)
        row.payload = json.dumps(payload, ensure_ascii=False)
        row.updated_at = datetime.now()
        db.commit()
    except Exception as e:  # noqa: BLE001 - 缓存写失败不该让接口 500
        logger.warning("macro_clock cache write failed: %s", e)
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
            return stored, False

        try:
            fetched = _fetch_all_raw()
            if session is not None:
                _save_db(session, fetched)
            _cache = (ts, fetched)
            return fetched, False
        except Exception as e:  # noqa: BLE001 - 外部接口异常一律降级
            logger.warning("macro clock fetch failed, fallback to db: %s", e)
            if stored:
                _cache = (ts, stored)
                return stored, True
            raise
    finally:
        if own_db is not None:
            own_db.close()


# --------------------------------------------------------------------------- 判定


def _mean(values: list[float]) -> float | None:
    vals = [v for v in values if v is not None]
    return sum(vals) / len(vals) if vals else None


def _as_map(points: list[list[Any]]) -> dict[str, float]:
    out: dict[str, float] = {}
    for item in points or []:
        if not isinstance(item, (list, tuple)) or len(item) < 2:
            continue
        key = _month_key(item[0])
        val = _num(item[1])
        if key and val is not None:
            out[key] = val
    return dict(sorted(out.items()))


def cpi_momentum(values: list[float], idx: int, window: int = MOM_WINDOW) -> float | None:
    """第 idx 月的通胀动能 = 近 ``window`` 月均值 − 前 ``window`` 月均值（pp）。

    用均值作差而不是本月减上月：单月 CPI 同比的 0.1pp 抖动不该翻转象限。
    历史不足 ``window+1`` 个点时返回 None（宁可不判，也不拿半个窗口硬凑）。
    """
    if idx < window:
        return None
    cur = _mean(values[idx - window + 1 : idx + 1])
    # 序列头部凑不满一个完整窗口时只用已有月份（从第 4 个点起才算得出来），
    # 注意此处必须 max(0, ...)：负下标会被 Python 当成"从末尾倒数"，静默取空切片。
    prev = _mean(values[max(0, idx - 2 * window + 1) : idx - window + 1])
    if cur is None or prev is None:
        return None
    return round(cur - prev, 4)


def _direction(momentum: float | None, eps: float = MOM_EPS) -> str:
    """通胀方向。走平（|动能| < eps）按回落处理——四象限只有上下两态，
    与其新造一个"持平象限"，不如按"通胀压力未加大"归到回落。"""
    if momentum is None:
        return "down"
    if momentum > eps:
        return "up"
    return "down"


def quadrant_key(growth_dir: str, inflation_dir: str) -> str:
    state = ("up" if growth_dir == "up" else "down", "up" if inflation_dir == "up" else "down")
    return _QUAD_BY_STATE[state]["key"]


def build_rows(
    pmi: dict[str, float], cpi: dict[str, float], *, trail: int = TRAIL_MONTHS
) -> list[dict[str, Any]]:
    """按月份对齐 pmi / cpi，逐月判定四象限 → 最近 ``trail`` 个月（升序）。"""
    cpi_keys = sorted(cpi)
    cpi_vals = [cpi[k] for k in cpi_keys]
    cpi_idx = {k: i for i, k in enumerate(cpi_keys)}

    rows: list[dict[str, Any]] = []
    for month in sorted(set(pmi) & set(cpi)):
        mom = cpi_momentum(cpi_vals, cpi_idx[month])
        if mom is None:
            continue
        growth_dir = "up" if pmi[month] >= PMI_EXPANSION else "down"
        infl_dir = _direction(mom)
        key = quadrant_key(growth_dir, infl_dir)
        rows.append(
            {
                "month": month,
                "pmi": round(pmi[month], 2),
                "cpi": round(cpi[month], 2),
                "growth": round(pmi[month] - PMI_EXPANSION, 2),
                "inflation": mom,
                "growth_direction": growth_dir,
                "inflation_direction": infl_dir,
                "quadrant": key,
            }
        )
    return rows[-trail:] if trail else rows


def _quadrant_payload(key: str, current: str | None) -> dict[str, Any]:
    q = _QUAD_BY_KEY.get(key) or _QUAD_BY_KEY["recession"]
    out = dict(q)
    out["is_current"] = q["key"] == current
    return out


def _empty_payload(reason: str) -> dict[str, Any]:
    return {
        "available": False,
        "stale": True,
        "as_of": None,
        "updated_at": None,
        "pmi": None,
        "cpi": None,
        "quadrant": None,
        "quadrants": [_quadrant_payload(q["key"], None) for q in QUADRANTS],
        "history": [],
        "note": NOTE,
        "error": reason,
    }


def get_clock(db: Any = None, *, force: bool = False) -> dict[str, Any]:
    """返回美林投资时钟的当前象限 + 近 12 月轨迹。"""
    try:
        raw, stale = _raw(db, force=force)
    except Exception as e:  # noqa: BLE001 - 首页面板不能因为第三方接口挂掉而 500
        logger.warning("macro clock unavailable: %s", e)
        return _empty_payload(str(e))

    pmi = _as_map(raw.get("pmi") or [])
    cpi = _as_map(raw.get("cpi") or [])
    if not pmi or not cpi:
        return _empty_payload("PMI / CPI 序列为空")

    pmi_keys = sorted(pmi)
    cpi_keys = sorted(cpi)
    pmi_period, cpi_period = pmi_keys[-1], cpi_keys[-1]
    cpi_vals = [cpi[k] for k in cpi_keys]

    latest_pmi = pmi[pmi_period]
    latest_mom = cpi_momentum(cpi_vals, len(cpi_vals) - 1)
    growth_dir = "up" if latest_pmi >= PMI_EXPANSION else "down"
    infl_dir = _direction(latest_mom)
    current_key = quadrant_key(growth_dir, infl_dir)

    rows = build_rows(pmi, cpi, trail=TRAIL_MONTHS)
    # 两条序列发布节奏不同（PMI 早一期），把最新一期单独补成末点，
    # 否则图上的"当前点"会落后于徽标的判定，出现图说衰退、标签说过热。
    as_of_month = max(pmi_period, cpi_period)
    if rows and rows[-1]["month"] == as_of_month and latest_mom is not None:
        rows[-1].update(
            {
                "pmi": round(latest_pmi, 2),
                "cpi": round(cpi[cpi_period], 2),
                "growth": round(latest_pmi - PMI_EXPANSION, 2),
                "inflation": latest_mom,
                "growth_direction": growth_dir,
                "inflation_direction": infl_dir,
                "quadrant": current_key,
            }
        )
    elif latest_mom is not None:
        rows = (rows + [
            {
                "month": as_of_month,
                "pmi": round(latest_pmi, 2),
                "cpi": round(cpi[cpi_period], 2),
                "growth": round(latest_pmi - PMI_EXPANSION, 2),
                "inflation": latest_mom,
                "growth_direction": growth_dir,
                "inflation_direction": infl_dir,
                "quadrant": current_key,
            }
        ])[-TRAIL_MONTHS:]

    ma3 = _mean(cpi_vals[-MOM_WINDOW:])
    ma3_prev = _mean(cpi_vals[-2 * MOM_WINDOW : -MOM_WINDOW])
    pmi_prev = pmi[pmi_keys[-2]] if len(pmi_keys) > 1 else None
    cpi_prev = cpi[cpi_keys[-2]] if len(cpi_keys) > 1 else None

    current = _QUAD_BY_KEY[current_key]
    flat = latest_mom is not None and abs(latest_mom) < MOM_EPS

    return {
        "available": True,
        "stale": stale,
        "as_of": as_of_month,
        "updated_at": raw.get("updated_at"),
        "pmi": {
            "period": pmi_period,
            "value": round(latest_pmi, 2),
            "prev": None if pmi_prev is None else round(pmi_prev, 2),
            "delta": None if pmi_prev is None else round(latest_pmi - pmi_prev, 2),
            "ma3": None if (m := _mean([pmi[k] for k in pmi_keys[-MOM_WINDOW:]])) is None else round(m, 2),
            "line": PMI_EXPANSION,
            "state": "扩张" if growth_dir == "up" else "收缩",
            "direction": growth_dir,
        },
        "cpi": {
            "period": cpi_period,
            "yoy": round(cpi[cpi_period], 2),
            "prev": None if cpi_prev is None else round(cpi_prev, 2),
            "delta": None if cpi_prev is None else round(cpi[cpi_period] - cpi_prev, 2),
            "ma3": None if ma3 is None else round(ma3, 2),
            "ma3_prev": None if ma3_prev is None else round(ma3_prev, 2),
            "momentum": latest_mom,
            "state": "上行" if infl_dir == "up" else ("走平" if flat else "回落"),
            "direction": infl_dir,
            "window": MOM_WINDOW,
        },
        "growth_momentum": round(latest_pmi - PMI_EXPANSION, 2),
        "inflation_momentum": latest_mom,
        "quadrant": {
            "key": current["key"],
            "name": current["name"],
            "growth": current["growth"],
            "inflation": current["inflation"],
            "condition": current["condition"],
            "assets": list(current["assets"]),
            "action": current["action"],
            "detail": current["detail"],
            "tone": current["tone"],
        },
        "quadrants": [_quadrant_payload(q["key"], current_key) for q in QUADRANTS],
        "history": rows,
        "note": NOTE,
        "error": None,
    }


def clear_cache() -> None:
    global _cache
    _cache = None
