"""M1-M2 剪刀差（月度宏观择时指标）。

数据：akshare ``macro_china_money_supply``（央行月度口径），全量历史落库。
剪刀差 = M1 同比 - M2 同比（百分点）；正值代表资金活化、负值代表资金沉淀。

口径铁律：
- 央行自统计 **2025-01** 起启用修订后的 M1（纳入个人活期存款、非银支付机构
  客户备付金）；akshare 历史数据未回溯，2024 及之前的 M1 是旧口径。
- 因此 ``caliber`` 以 2025-01 为界，前端画图必须显式标注断点，
  **不得跨口径直接做趋势外推或金叉死叉判定**。
- 纯展示层：不参与 ``composite_score``，不写 ``SCORING_VERSION``。

任何抓取/解析异常都返回 DB 里已有的历史数据（可能滞后一期），不猜值、不造假。
"""

import logging
import re
import time
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

TTL_SEC = 6 * 3600
MEM_TTL_SEC = 600
# 央行自统计 2025-01 起启用新 M1 口径（公告 2024-12 发布）
CALIBER_CUTOFF = "2025-01"
NOTE_CALIBER = (
    "央行自 2025-01 起启用修订后的 M1 口径（纳入个人活期存款、非银支付机构客户备付金）；"
    "数据源未回溯历史，2025-01 前后的 M1 同比与剪刀差不可直接比较。"
)
NOTE_NO_DATA = "货币供应量数据暂缺"

_month_re = re.compile(r"(\d{4})年(\d{1,2})月")

_cache: tuple[float, list[dict[str, Any]]] | None = None


def _month_key(label: str) -> str:
    m = _month_re.search(str(label or ""))
    if not m:
        return ""
    return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}"


def _num(value: Any) -> float | None:
    if value in (None, "", "-", "--"):
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if v == v else None  # 过滤 NaN


def _fetch() -> list[dict[str, Any]]:
    """从 akshare 抓全量历史并规范化；失败抛异常由上层降级。"""
    import akshare as ak

    df = ak.macro_china_money_supply()
    if df is None or getattr(df, "empty", True):
        return []

    def col(keyword: str) -> str | None:
        for c in df.columns:
            if keyword in str(c):
                return c
        return None

    c_map = {
        "m0": col("M0)-数量"),
        "m1": col("M1)-数量"),
        "m2": col("M2)-数量"),
        "m0_yoy": col("M0)-同比增长"),
        "m1_yoy": col("M1)-同比增长"),
        "m2_yoy": col("M2)-同比增长"),
    }
    if not c_map["m1_yoy"] or not c_map["m2_yoy"]:
        raise ValueError("货币供应量字段缺失（M1/M2 同比）")

    out: list[dict[str, Any]] = []
    for _, row in df.iterrows():
        month = _month_key(row.get("月份"))
        if not month:
            continue
        m1_yoy = _num(row.get(c_map["m1_yoy"]))
        m2_yoy = _num(row.get(c_map["m2_yoy"]))
        scissors = None
        if m1_yoy is not None and m2_yoy is not None:
            scissors = round(m1_yoy - m2_yoy, 4)
        out.append(
            {
                "month": month,
                "m0": _num(row.get(c_map["m0"])) if c_map["m0"] else None,
                "m1": _num(row.get(c_map["m1"])) if c_map["m1"] else None,
                "m2": _num(row.get(c_map["m2"])) if c_map["m2"] else None,
                "m0_yoy": _num(row.get(c_map["m0_yoy"])) if c_map["m0_yoy"] else None,
                "m1_yoy": m1_yoy,
                "m2_yoy": m2_yoy,
                "scissors": scissors,
                "caliber": "new" if month >= CALIBER_CUTOFF else "old",
            }
        )
    out.sort(key=lambda x: x["month"])
    return out


def _load_db(db: Session) -> list[dict[str, Any]]:
    from app.models.macro_money_supply import MacroMoneySupply

    rows = db.scalars(select(MacroMoneySupply).order_by(MacroMoneySupply.month)).all()
    return [
        {
            "month": r.month,
            "m0": r.m0,
            "m1": r.m1,
            "m2": r.m2,
            "m0_yoy": r.m0_yoy,
            "m1_yoy": r.m1_yoy,
            "m2_yoy": r.m2_yoy,
            "scissors": r.scissors,
            "caliber": r.caliber,
        }
        for r in rows
    ]


def _upsert(db: Session, rows: list[dict[str, Any]]) -> None:
    from app.models.macro_money_supply import MacroMoneySupply

    existing = {r.month: r for r in db.scalars(select(MacroMoneySupply)).all()}
    for item in rows:
        obj = existing.get(item["month"])
        if obj is None:
            obj = MacroMoneySupply(month=item["month"])
            db.add(obj)
        for k in ("m0", "m1", "m2", "m0_yoy", "m1_yoy", "m2_yoy", "scissors", "caliber"):
            setattr(obj, k, item[k])
        obj.updated_at = datetime.now()
    db.commit()


def get_money_supply(*, db: Session | None = None, now: float | None = None) -> dict[str, Any]:
    """返回全量月度货币供应量与剪刀差，附口径断点提示。

    优先内存缓存 → DB 缓存（TTL 内）→ akshare 抓取并 upsert → 失败降级 DB 旧数据。
    """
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
        stored = _load_db(session)
        fresh = bool(stored) and ts - _latest_updated_ts(session) < TTL_SEC
        if fresh:
            _cache = (ts, stored)
            return _package(stored)

        try:
            fetched = _fetch()
            if not fetched:
                raise ValueError("抓取结果为空")
            _upsert(session, fetched)
            _cache = (ts, fetched)
            return _package(fetched)
        except Exception as e:  # noqa: BLE001 - 外部接口异常一律降级到 DB 历史
            logger.warning("money supply fetch failed, fallback to db: %s", e)
            if stored:
                _cache = (ts, stored)
                return _package(stored)
            return _package([])
    finally:
        if own_db is not None:
            own_db.close()


def _latest_updated_ts(session: Session) -> float:
    """用最新月份的 updated_at 判断 DB 缓存新鲜度；无时间戳视为过期。"""
    from app.models.macro_money_supply import MacroMoneySupply

    try:
        row = session.scalars(
            select(MacroMoneySupply.updated_at).order_by(MacroMoneySupply.month.desc())
        ).first()
        if isinstance(row, datetime):
            return row.replace(tzinfo=None).timestamp()
    except Exception as e:  # noqa: BLE001
        logger.warning("read money supply updated_at failed: %s", e)
    return 0.0


def _package(rows: list[dict[str, Any]]) -> dict[str, Any]:
    latest = rows[-1] if rows else None
    prev = rows[-2] if len(rows) > 1 else None
    scissors = latest.get("scissors") if latest else None
    prev_scissors = prev.get("scissors") if prev else None
    delta = None
    if scissors is not None and prev_scissors is not None:
        delta = round(scissors - prev_scissors, 4)

    if latest is None:
        level, tone, advice = "数据暂缺", "muted", NOTE_NO_DATA
    elif scissors is None:
        level, tone, advice = "数据暂缺", "muted", NOTE_NO_DATA
    elif scissors > 0:
        level, tone = "资金活化", "up"
        advice = "M1 同比高于 M2，资金活化度改善，宏观流动性偏积极。"
    else:
        level, tone = "资金沉淀", "down"
        advice = "M1 同比低于 M2，资金更多以定期/储蓄形式沉淀，宏观动能偏弱。"

    return {
        "rows": rows,
        "latest": latest,
        "previous": prev,
        "scissors": scissors,
        "scissors_delta": delta,
        "level": level,
        "tone": tone,
        "advice": advice,
        "caliber_cutoff": CALIBER_CUTOFF,
        "caliber_note": NOTE_CALIBER,
        "data_note": NOTE_NO_DATA if not rows else NOTE_CALIBER,
    }


def clear_cache() -> None:
    global _cache
    _cache = None
