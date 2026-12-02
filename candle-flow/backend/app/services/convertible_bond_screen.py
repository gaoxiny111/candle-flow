"""可转债「双低」量化筛选引擎（纯展示/研究，不参与综合评分与调仓）。

规则来源：用户指定口径 —— 基础过滤剔除风险与流动性陷阱，核心排序按双低值升序，
取前 N 只等权配置，并对伪双低与卖出条件做显式提示。

所有阈值参数化，三档预设：
  standard —— 价格<130 / 溢价<30% / 规模≥0.3亿 / 期限≥1年 / 评级≥AA- / 双低<130
  strict   —— 价格<120 / 溢价<20% / 规模≥1.5亿 / 期限≥1年 / 评级≥AA- / 双低<120
  loose    —— 价格<130 / 溢价<40% / 规模≥0.3亿 / 期限≥120天 / 评级≥AA- / 双低<140
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import date
from typing import Any

from sqlalchemy.orm import Session

from app.services.convertible_bond_data import (
    load_snapshot,
    rating_rank,
    refresh_snapshot,
)


@dataclass(frozen=True)
class ScreenThresholds:
    max_price: float = 130.0
    max_premium: float = 30.0
    min_scale_yi: float = 0.3          # 0.3 亿 = 3000 万
    min_years: float = 1.0
    min_rating: str = "AA-"
    max_double_low: float = 130.0
    pool_size: int = 14
    take_profit_price: float = 135.0
    exclude_st: bool = True
    exclude_redeem: bool = True


PROFILES: dict[str, ScreenThresholds] = {
    "standard": ScreenThresholds(),
    "strict": ScreenThresholds(
        max_price=120.0, max_premium=20.0, min_scale_yi=1.5,
        min_years=1.0, max_double_low=120.0, pool_size=10,
        take_profit_price=130.0,
    ),
    "loose": ScreenThresholds(
        max_premium=40.0, min_years=120.0 / 365.25,
        max_double_low=140.0, pool_size=20,
    ),
}


_ST_RE = re.compile(r"(^\*?ST|退市|\bST\b)", re.IGNORECASE)


def is_st(name: str | None) -> bool:
    return bool(name and _ST_RE.search(str(name)))


def _latest_report_date() -> str:
    """推断最近一个应已披露的报告期（按季报披露节奏取上一自然季度末）。

    Q1 05-01 后 / Q2 08-01 后 / Q3 11-01 后 / 年报 01-01 后，
    只在「正股基本面二次确认」里用作取数键；取不到当期字段时按缺失放行。
    """
    today = date.today()
    if today.month >= 11:
        return f"{today.year}-09-30"
    if today.month >= 8:
        return f"{today.year}-06-30"
    if today.month >= 5:
        return f"{today.year}-03-31"
    return f"{today.year - 1}-12-31"


def check_stock_fundamentals(row: dict[str, Any],
                             report_date: str | None = None) -> dict[str, Any]:
    """正股基本面二次确认：排除「伪双低」（低价低溢价源于基本面恶化）。

    复用 `roe_quality.fetch_quality_metrics`（东财三接口，带 24h 磁盘缓存）。
    判据刻意**不采用**「伪股王」的 ROE>15% 标准——那会误杀银行（入选券多为
    银行，ROE 普遍 9%~14%）。只判「亏损 / 连续亏损」：

      1. 最近一期归母净利润 ≤ 0  -> 当期亏损
      2. 扣非归母净利润 ≤ 0      -> 主业亏损
      3. 最近两个年报 ROE 均 < 0 -> 连续亏损

    字段缺失一律**放行**并标记 `unverified=True`，不把「取不到数」误判成「不达标」。
    返回 `{"ok", "reasons", "unverified", "metrics", "report_date"}`。
    """
    out: dict[str, Any] = {
        "ok": True,
        "reasons": [],
        "unverified": False,
        "metrics": {},
        "report_date": report_date or _latest_report_date(),
    }
    code = str(row.get("stock_code") or "").strip()
    if not code:
        out["unverified"] = True
        out["reasons"].append("正股代码缺失，未做基本面确认")
        return out
    try:
        from app.services import roe_quality
        metrics = roe_quality.fetch_quality_metrics(code, out["report_date"])
    except Exception as exc:  # noqa: BLE001 - 数据不可用时不误杀
        out["unverified"] = True
        out["reasons"].append(f"正股财务数据获取失败：{exc}")
        return out

    net_profit = metrics.get("net_profit")
    deduct = metrics.get("deduct_profit")
    roe_recent = metrics.get("roe_recent") or []
    out["metrics"] = {
        "net_profit_yi": round(net_profit / 1e8, 2) if net_profit is not None else None,
        "deduct_yi": round(deduct / 1e8, 2) if deduct is not None else None,
        "roe_recent": roe_recent,
    }
    if net_profit is not None and net_profit <= 0:
        out["ok"] = False
        out["reasons"].append("正股当期净利润≤0")
    if deduct is not None and deduct <= 0:
        out["ok"] = False
        out["reasons"].append("正股扣非净利润≤0")
    last_two = [v for _, v in roe_recent[-2:]]
    if len(last_two) >= 2 and all(v < 0 for v in last_two):
        out["ok"] = False
        out["reasons"].append("正股连续两年年报ROE<0")
    if net_profit is None and deduct is None and not roe_recent:
        out["unverified"] = True
        out["reasons"].append("正股财务数据缺失，未做基本面确认")
    return out


def apply_fundamental_filter(rows: list[dict[str, Any]],
                             report_date: str | None = None
                             ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """对已过硬门槛的候选做正股基本面二次过滤，就地挂 `_stock_quality`。"""
    kept: list[dict[str, Any]] = []
    reason_counts: Counter[str] = Counter()
    unverified = 0
    for row in rows:
        quality = check_stock_fundamentals(row, report_date)
        row["_stock_quality"] = quality
        if quality["unverified"]:
            unverified += 1
        if quality["ok"]:
            kept.append(row)
        else:
            # 只记一条主因，避免同一券多命中导致淘汰分布重复计数
            hard = [r for r in quality["reasons"] if "未做基本面确认" not in r]
            reason_counts[hard[0] if hard else "正股基本面恶化"] += 1
    stat = {
        "checked": len(rows),
        "excluded": len(rows) - len(kept),
        "unverified": unverified,
        "reason_counts": dict(reason_counts.most_common()),
    }
    return kept, stat


def _reject_reason(row: dict[str, Any], th: ScreenThresholds) -> str | None:
    """逐条硬门槛；字段缺失一律淘汰，不用估计值冒充真实数据。"""
    if th.exclude_st and is_st(row.get("stock_name")):
        return "正股ST/退市"
    if th.exclude_redeem and row.get("redeem_status") in (
        "已公告强赎", "已满足强赎条件", "疑似强赎", "已强赎", "已公告"
    ):
        return "已公告强赎"

    price = row.get("price")
    if price is None:
        return "价格缺失"
    if float(price) > th.max_price:
        return "价格超上限"

    premium = row.get("premium_rt")
    if premium is None:
        return "溢价率缺失"
    if float(premium) > th.max_premium:
        return "溢价率超上限"

    double_low = row.get("double_low")
    if double_low is None:
        return "双低值缺失"
    if float(double_low) > th.max_double_low:
        return "双低值超上限"

    scale = row.get("scale_yi")
    if scale is None:
        return "规模缺失"
    if float(scale) < th.min_scale_yi:
        return "剩余规模过小"

    years = row.get("years_left")
    if years is None:
        return "剩余期限缺失"
    if float(years) < th.min_years:
        return "剩余期限过短"

    rk = rating_rank(row.get("rating"))
    floor = rating_rank(th.min_rating)
    if rk is None:
        return "评级缺失"
    if floor is not None and rk < floor:
        return "评级低于下限"
    return None


def _risk_flags(row: dict[str, Any], th: ScreenThresholds) -> list[str]:
    flags: list[str] = []
    if row.get("redeem_status") not in (None, "正常"):
        flags.append(str(row["redeem_status"]))
    years = row.get("years_left")
    if years is not None and float(years) < 0.5:
        flags.append("临期券·期权价值压缩")
    ytm = row.get("ytm")
    if ytm is not None and float(ytm) < -20:
        flags.append("深度负YTM·债底保护弱")
    scale = row.get("scale_yi")
    if scale is not None and float(scale) < 1.0:
        flags.append("小规模·流动性偏弱")
    if row.get("ytm_estimated"):
        flags.append("YTM为估算值")
    if row.get("scale_source") and "代理" in str(row.get("scale_source")):
        flags.append("规模为发行规模代理")
    return flags


def _sell_checks(row: dict[str, Any], th: ScreenThresholds) -> list[str]:
    checks: list[str] = []
    price = row.get("price")
    if price is not None and float(price) >= th.take_profit_price:
        checks.append(f"已触及止盈线 {th.take_profit_price:g} 元，防强赎")
    status = row.get("redeem_status")
    if status in ("已公告强赎", "已满足强赎条件", "疑似强赎", "已强赎", "已公告"):
        checks.append("已公告强赎，必须卖出或转股")
    if is_st(row.get("stock_name")):
        checks.append("正股 ST，信用风险")
    return checks


def _shape_stock_quality(row: dict[str, Any]) -> dict[str, Any] | None:
    """把正股基本面确认结果压成前端可展示的精简结构。"""
    q = row.get("_stock_quality")
    if not q:
        return None
    return {
        "ok": bool(q.get("ok")),
        "unverified": bool(q.get("unverified")),
        "reasons": list(q.get("reasons") or []),
        "metrics": dict(q.get("metrics") or {}),
    }


def _shape_item(row: dict[str, Any], th: ScreenThresholds, rank: int,
                weight: float) -> dict[str, Any]:
    return {
        "rank": rank,
        "code": row.get("code"),
        "name": row.get("name"),
        "stock_code": row.get("stock_code"),
        "stock_name": row.get("stock_name"),
        "price": row.get("price"),
        "premium_rt": row.get("premium_rt"),
        "double_low": row.get("double_low"),
        "pure_bond_value": row.get("pure_bond_value"),
        "rating": row.get("rating"),
        "scale_yi": row.get("scale_yi"),
        "scale_source": row.get("scale_source"),
        "years_left": row.get("years_left"),
        "ytm": row.get("ytm"),
        "ytm_estimated": bool(row.get("ytm_estimated")),
        "redeem_status": row.get("redeem_status"),
        "weight_pct": round(weight, 2),
        "risk_flags": _risk_flags(row, th),
        "sell_checks": _sell_checks(row, th),
        "stock_quality": _shape_stock_quality(row),
    }


def screen(db: Session, profile: str = "standard",
           overrides: dict[str, Any] | None = None,
           force_refresh: bool = False,
           fundamental_check: bool = True) -> dict[str, Any]:
    """执行双低筛选，返回可直接给前端的报告结构。

    `fundamental_check=True`（默认）时对硬门槛通过的候选做正股基本面二次确认，
    剔除「低价低溢价源于连续亏损」的伪双低；离线单测可传 False 隔离网络。
    """
    base = PROFILES.get(profile)
    if base is None:
        raise ValueError(f"未知策略档位: {profile}")
    data = asdict(base)
    if overrides:
        for key, value in overrides.items():
            if key in data and value is not None:
                data[key] = value
    th = ScreenThresholds(**data)

    rows, refreshed = refresh_snapshot(force=force_refresh)
    if not rows:
        db_rows, stale = load_snapshot(db)
        if db_rows:
            rows, refreshed = db_rows, False
        else:
            stale = True
    else:
        # refreshed=False 有两种情况：命中 30min 内存缓存（数据仍新鲜）或抓取失败
        # 回退 DB。不能用 not refreshed 判断 stale，否则缓存命中会误报「历史快照」。
        # 一律按快照日期判定：只有非当日截面才是真 stale。
        snap_date = rows[0].get("snapshot_date") if rows else None
        if isinstance(snap_date, str):
            snap_date = date.fromisoformat(snap_date[:10])
        stale = snap_date != date.today() if snap_date else True

    total = len(rows)
    rejected: Counter[str] = Counter()
    passed: list[dict[str, Any]] = []
    for row in rows:
        reason = _reject_reason(row, th)
        if reason:
            rejected[reason] += 1
        else:
            passed.append(row)

    # 正股基本面二次确认（防「伪双低」）：字段缺失放行，不误杀、不造假。
    fundamental_stat: dict[str, Any] = {
        "checked": 0, "excluded": 0, "unverified": 0, "reason_counts": {},
    }
    if fundamental_check:
        passed, fundamental_stat = apply_fundamental_filter(passed)
        for reason, cnt in fundamental_stat["reason_counts"].items():
            rejected[reason] += cnt

    passed.sort(key=lambda r: (r.get("double_low") is None,
                               float(r.get("double_low") or 0)))
    picked = passed[:th.pool_size]
    weight = round(100.0 / len(picked), 2) if picked else 0.0
    items = [_shape_item(r, th, i + 1, weight) for i, r in enumerate(picked)]

    sell_rules = [
        {"rule": "止盈防强赎", "detail": f"价格 ≥ {th.take_profit_price:g} 元时卖出"},
        {"rule": "公告强赎", "detail": "必须离场（卖出或转股），不博弈最后交易日"},
        {"rule": "正股信用风险", "detail": "正股 ST/退市、评级下调、连续亏损时剔除"},
        {"rule": "伪双低排查", "detail": "已自动剔除正股当期/扣非净利润≤0、连续两年年报ROE<0；数据缺失则放行并标记待确认"},
    ]

    as_of = rows[0].get("snapshot_date") if rows else date.today()
    return {
        "profile": profile,
        "as_of": str(as_of) if as_of else None,
        "stale": bool(stale),
        "refreshed": bool(refreshed),
        "thresholds": asdict(th),
        "stats": {
            "total": total,
            "passed": len(passed),
            "picked": len(picked),
            "rejected": dict(rejected.most_common()),
            "fundamental": fundamental_stat,
        },
        "items": items,
        "portfolio": {
            "size": len(picked),
            "weight_pct": weight,
            "method": "等权",
            "names": [r.get("name") for r in picked],
        },
        "sell_rules": sell_rules,
        "note": (
            "双低值 = 转债价格 + 转股溢价率（百分数），越低越便宜。"
            "已自动排查正股连续亏损（伪双低），字段缺失会标记待确认。"
            "本页为量化研究与展示，不参与综合评分、不构成投资建议；"
            "价格/溢价为截面数据，下单前需核对交易所公告。"
        ),
        "source": "东方财富可转债比价表 + 数据中心明细；集思录可选增强",
    }
