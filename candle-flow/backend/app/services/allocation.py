"""动态平衡核心计算：占比 -> 偏离判定 -> 调仓金额与具体标的建议。

口径：
- 目标中枢 = 区间上下限的中点（默认 17.5 / 47.5 / 22.5 / 7.5，合计 100）。
- 偏离 = 实际占比 - 目标中枢，单位为**百分点**；abs(偏离) > 阈值才触发信号。
- 在区间内但未触发 = ok；越界但未触发 = watch；触发 = alert。
- 建议金额 = |偏离| / 100 * 总资产，即回到中枢所需的买卖金额。
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.allocation import (
    AllocationSignal,
    AllocationSnapshot,
    AssetAllocationConfig,
    AssetHolding,
)
from app.services.allocation_data import (
    CLASSES,
    CLASS_KEYS,
    DEFAULT_PROXIES,
    INSTRUMENTS,
    resolve_quote,
)
from app.services.fx_rate import fetch_usd_cny

logger = logging.getLogger(__name__)
GUEST_USER_ID = "guest"


def _f(value: Any, default: float = 0.0) -> float:
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def effective_user_id(user: Any) -> str:
    return getattr(user, "user_id", None) or GUEST_USER_ID


# ---------------------------------------------------------------- config


def get_config(db: Session, user_id: str) -> AssetAllocationConfig:
    cfg = db.scalar(select(AssetAllocationConfig).where(AssetAllocationConfig.user_id == user_id))
    if cfg:
        return cfg
    cfg = AssetAllocationConfig(user_id=user_id)
    for key in CLASS_KEYS:
        setattr(cfg, f"{key}_min", CLASSES[key]["min"])
        setattr(cfg, f"{key}_max", CLASSES[key]["max"])
    cfg.deviation_threshold = 5.0
    cfg.proxy_symbols = json.dumps(DEFAULT_PROXIES, ensure_ascii=False)
    db.add(cfg)
    db.commit()
    db.refresh(cfg)
    return cfg


def config_out(cfg: AssetAllocationConfig) -> dict[str, Any]:
    try:
        proxies = json.loads(cfg.proxy_symbols or "{}")
    except (ValueError, TypeError):
        proxies = {}
    return {
        "id": cfg.id,
        "user_id": cfg.user_id,
        "ranges": {
            key: {
                "label": CLASSES[key]["label"],
                "min": _f(getattr(cfg, f"{key}_min")),
                "max": _f(getattr(cfg, f"{key}_max")),
                "target": (_f(getattr(cfg, f"{key}_min")) + _f(getattr(cfg, f"{key}_max"))) / 2,
            }
            for key in CLASS_KEYS
        },
        "deviation_threshold": _f(cfg.deviation_threshold, 5.0),
        "proxy_symbols": {**DEFAULT_PROXIES, **proxies},
        "updated_at": cfg.updated_at.isoformat() if cfg.updated_at else None,
    }


def update_config(db: Session, user_id: str, body: dict[str, Any]) -> dict[str, Any]:
    cfg = get_config(db, user_id)
    for key in CLASS_KEYS:
        lo, hi = body.get(f"{key}_min"), body.get(f"{key}_max")
        if lo is not None:
            cfg.__setattr__(f"{key}_min", float(lo))
        if hi is not None:
            cfg.__setattr__(f"{key}_max", float(hi))
        if _f(getattr(cfg, f"{key}_min")) >= _f(getattr(cfg, f"{key}_max")):
            raise ValueError(f"{CLASSES[key]['label']}下限必须小于上限")
    if body.get("deviation_threshold") is not None:
        threshold = float(body["deviation_threshold"])
        if not 0 < threshold <= 50:
            raise ValueError("偏离阈值需在 (0, 50] 百分点之间")
        cfg.deviation_threshold = threshold
    if body.get("proxy_symbols") is not None:
        proxies = dict(DEFAULT_PROXIES)
        if isinstance(body["proxy_symbols"], dict):
            proxies.update({k: str(v) for k, v in body["proxy_symbols"].items() if k in CLASS_KEYS})
        cfg.proxy_symbols = json.dumps(proxies, ensure_ascii=False)
    db.commit()
    db.refresh(cfg)
    return config_out(cfg)


# -------------------------------------------------------------- holdings


def _fx(h: dict[str, Any]) -> float:
    """外币持仓折人民币系数；CNY 或缺失汇率为 1。"""
    if (h.get("currency") or "CNY").upper() == "CNY":
        return 1.0
    return _f(h.get("fx_rate"), 1.0) or 1.0


def holding_value(h: dict[str, Any]) -> float:
    manual = _f(h.get("manual_market_value"))
    if manual > 0:
        # 手填市值按用户输入口径，视为已折人民币
        return manual
    return _f(h.get("quantity")) * _f(h.get("current_price")) * _fx(h)


def _today() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def _data_age(date_str: Any) -> int | None:
    """行情/净值日期距今的自然日数；无日期或格式异常返回 None。

    只用于提示数据陈旧，不参与任何盈亏计算；周末/节假日会照实计天数，
    由前端决定怎么提示（例如 >0 天标「非今日」而不是硬说「过期」）。
    """
    if not date_str:
        return None
    try:
        d = datetime.strptime(str(date_str)[:10], "%Y-%m-%d")
    except (ValueError, TypeError):
        return None
    return max(0, (datetime.now() - d).days)


def _fund_estimate(h: dict[str, Any]) -> float | None:
    """场外基金当日盘中估值（gsz），仅当「估值是今天的、且当日净值尚未披露」时返回。

    估值不参与市值与调仓信号；当天净值披露后（price_date == 今天）自动失效，
    当日盈亏切回真实净值之差。
    """
    if h.get("instrument_type") != "fund_otc":
        return None
    est = _f(h.get("estimate_price"))
    est_date = str(h.get("estimate_date") or "")
    if est <= 0 or est_date != _today():
        return None
    if str(h.get("price_date") or "") == _today():
        return None
    return est


def daily_parts(h: dict[str, Any]) -> dict[str, Any] | None:
    """当日盈亏四要素：pnl（人民币）、pct、base（分母市值）、basis（口径说明）。

    - 股票/ETF/B股：现价 - 上一交易日收盘价。
    - 场外基金当日净值已披露：当日净值 - 上一期净值。
    - 场外基金当日净值未披露：盘中估值 - 最新披露净值（与养基宝等 App 口径一致）。
    要素缺失返回 None，不猜值。
    """
    qty = _f(h.get("quantity"))
    cur = _f(h.get("current_price"))
    if qty <= 0:
        return None
    est = _fund_estimate(h)
    if est is not None and cur > 0:
        base = cur * qty * _fx(h)
        data_date = str(h.get("estimate_date") or "")
        return {
            "pnl": (est - cur) * qty * _fx(h),
            "pct": (est - cur) / cur * 100,
            "base": base,
            "basis": f"{data_date} 盘中估值",
            "data_date": data_date or None,
            "data_age": _data_age(data_date),
        }
    prev = _f(h.get("prev_price"))
    if prev <= 0 or cur <= 0:
        return None
    date = str(h.get("prev_price_date") or "")
    kind = "净值" if h.get("instrument_type") == "fund_otc" else "收盘"
    # data_date 取「现价所属日」而不是基准价日：用户关心的是这笔盈亏算到哪一天。
    # 净值路径 price_date=最新披露净值日，股票路径=最新收盘日。
    data_date = str(h.get("price_date") or "") or date
    return {
        "pnl": (cur - prev) * qty * _fx(h),
        "pct": (cur - prev) / prev * 100,
        "base": prev * qty * _fx(h),
        "basis": f"{date} {kind}" if date else f"上一交易日{kind}",
        "data_date": data_date or None,
        "data_age": _data_age(data_date),
    }


def holding_daily_pnl(h: dict[str, Any]) -> float | None:
    """当日盈亏（人民币）；要素缺失返回 None。"""
    parts = daily_parts(h)
    return parts["pnl"] if parts else None


def daily_basis(h: dict[str, Any]) -> str:
    parts = daily_parts(h)
    if parts is None:
        return "无基准价（手填市值/取价失败/锁价）"
    return parts["basis"]


def daily_summary(holdings: list[dict[str, Any]]) -> dict[str, Any]:
    """按四类汇总当日盈亏；只覆盖有基准价的持仓，覆盖度明确返回。"""
    by_class: dict[str, dict[str, float]] = {
        key: {"pnl": 0.0, "base": 0.0, "covered": 0, "count": 0} for key in CLASS_KEYS
    }
    total_pnl, total_base, covered, count = 0.0, 0.0, 0, 0
    data_dates: list[str] = []
    stale_count = 0
    for h in holdings:
        key = h.get("asset_class")
        if key not in by_class:
            continue
        bucket = by_class[key]
        bucket["count"] += 1
        count += 1
        pnl = holding_daily_pnl(h)
        if pnl is None:
            continue
        parts = daily_parts(h)
        bucket["pnl"] += pnl
        bucket["base"] += parts["base"] if parts else 0.0
        bucket["covered"] += 1
        total_pnl += pnl
        total_base += parts["base"] if parts else 0.0
        covered += 1
        if parts and parts.get("data_date"):
            data_dates.append(parts["data_date"])
        if parts and (parts.get("data_age") or 0) > 0:
            stale_count += 1
    classes = {
        key: {
            "daily_pnl": round(v["pnl"], 2),
            "daily_pct": round(v["pnl"] / v["base"] * 100, 4) if v["base"] > 0 else None,
            "daily_covered": int(v["covered"]),
            "daily_count": int(v["count"]),
        }
        for key, v in by_class.items()
    }
    return {
        "total_daily_pnl": round(total_pnl, 2),
        "total_daily_pct": round(total_pnl / total_base * 100, 4) if total_base > 0 else None,
        "daily_base_value": round(total_base, 2),
        "daily_covered": covered,
        "daily_count": count,
        "daily_by_class": classes,
        # 数据新鲜度：全部参与计算的持仓里，最新/最旧的行情日期与非今日的条数。
        "daily_newest_date": max(data_dates) if data_dates else None,
        "daily_oldest_date": min(data_dates) if data_dates else None,
        "daily_stale_count": stale_count,
        "daily_note": (
            "股票/ETF/B股 基准为上一交易日收盘价；场外基金当日净值已披露时用净值之差，"
            "未披露时用跟踪 ETF 当日涨跌估算（估值不参与市值与调仓信号）；"
            "手填市值、锁价或取价失败的持仓不参与当日盈亏。"
            "每笔盈亏下方标注的是「算到哪一天」，非今日表示行情尚未刷新到当天，"
            "点「刷新行情」后再看。"
        ),
    }


def holding_out(h: AssetHolding) -> dict[str, Any]:
    row = {
        "id": h.id,
        "symbol": h.symbol,
        "name": h.name or "",
        "instrument_type": h.instrument_type,
        "instrument_label": INSTRUMENTS.get(h.instrument_type, h.instrument_type),
        "asset_class": h.asset_class,
        "class_label": CLASSES.get(h.asset_class, {}).get("label", h.asset_class),
        "quantity": _f(h.quantity),
        "currency": (h.currency or "CNY").upper(),
        "fx_rate": _f(h.fx_rate, 1.0),
        "fx_rate_date": h.fx_rate_date,
        "cost_price": _f(h.cost_price),
        "current_price": _f(h.current_price),
        "prev_price": _f(h.prev_price),
        "prev_price_date": h.prev_price_date,
        "estimate_price": _f(h.estimate_price) or None,
        "estimate_date": h.estimate_date,
        "manual_market_value": _f(h.manual_market_value) or None,
        "market_value": 0.0,
        "daily_pnl": None,
        "daily_pct": None,
        "daily_basis": "",
        "pnl": None,
        "pnl_pct": None,
        "price_source": h.price_source or "manual",
        "price_date": h.price_date,
        "lock_price": bool(h.lock_price),
        "note": h.note or "",
        "enabled": bool(h.enabled),
        "sort_order": h.sort_order or 0,
    }
    row["market_value"] = holding_value(row)
    row["daily_basis"] = daily_basis(row)
    parts = daily_parts(row)
    if parts is not None:
        row["daily_pnl"] = round(parts["pnl"], 2)
        row["daily_pct"] = round(parts["pct"], 4)
        row["daily_data_date"] = parts.get("data_date")
        row["daily_data_age"] = parts.get("data_age")
    else:
        row["daily_data_date"] = None
        row["daily_data_age"] = None
    # 持有收益（累计）：市值 - 成本市值，外币两边同汇率折算后再相减。
    # 成本价或现价/手填市值缺失时不猜值，返回 None 让前端显示「—」。
    cost_total = row["quantity"] * row["cost_price"] * _fx(row)
    priced = row["current_price"] > 0 or (row["manual_market_value"] or 0) > 0
    if cost_total > 0 and priced:
        pnl = row["market_value"] - cost_total
        row["pnl"] = round(pnl, 2)
        row["pnl_pct"] = round(pnl / cost_total * 100, 4)
    elif row["current_price"] > 0 and row["cost_price"] > 0:
        row["pnl_pct"] = (row["current_price"] - row["cost_price"]) / row["cost_price"] * 100
    return row


def list_holdings(db: Session, user_id: str, include_disabled: bool = False) -> list[dict[str, Any]]:
    stmt = select(AssetHolding).where(AssetHolding.user_id == user_id)
    if not include_disabled:
        stmt = stmt.where(AssetHolding.enabled.is_(True))
    stmt = stmt.order_by(AssetHolding.sort_order, AssetHolding.id)
    return [holding_out(h) for h in db.scalars(stmt).all()]


def attach_valuations(holdings: list[dict[str, Any]], db: Session) -> list[dict[str, Any]]:
    """给持仓行挂 PE 百分位（纯展示字段，不落库、不参与评分/调仓）。

    - 股票（stock_a/stock_b）：个股自身 PE 历史分位，来自 valuation 服务。
    - ETF/场外基金/黄金/债券：取所跟踪指数的 PE 分位，来自 index_valuation 服务。
      这里用持仓行自带的 name 匹配指数——场外基金名称不在股票池里，只传代码会匹配不到。
    - 无 PE 口径（黄金/债券等）：pe_percentile=None，pe_note 写明原因。
    外部接口失败一律降级为「暂无数据」，不影响持仓本身。
    """
    if not holdings:
        return holdings

    from app.services.index_valuation import classify_pe_percentile, get_index_valuations
    from app.services.valuation import get_valuations

    stocks = list(dict.fromkeys(
        h["symbol"] for h in holdings
        if h.get("symbol") and h.get("instrument_type") in ("stock_a", "stock_b")
    ))
    fund_pairs = list(dict.fromkeys(
        (h["symbol"], h.get("name") or "") for h in holdings
        if h.get("symbol") and h.get("instrument_type") not in ("stock_a", "stock_b")
    ))

    quotes: dict[str, dict[str, Any]] = {}
    if stocks:
        try:
            quotes = {q["symbol"]: q for q in get_valuations(stocks, db=db, include_history=True)}
        except Exception as e:  # noqa: BLE001 - 展示字段，取不到就留空
            logger.warning("holding valuation fetch failed: %s", e)

    index_map: dict[str, dict[str, Any]] = {}
    if fund_pairs:
        try:
            index_map = get_index_valuations(fund_pairs, db=db)
        except Exception as e:  # noqa: BLE001 - 同上
            logger.warning("holding index valuation fetch failed: %s", e)

    for h in holdings:
        sym = h.get("symbol")
        iv = index_map.get(sym, {}) if sym else {}
        q = quotes.get(sym, {}) if sym else {}
        pct = iv.get("index_pe_percentile")
        source: str | None = None
        if pct is not None:
            band = classify_pe_percentile(pct)
            level, tone = (band[0], band[1]) if band else (None, None)
            source = "跟踪指数"
            note = iv.get("index_note")
        else:
            pct = q.get("pe_percentile")
            band = classify_pe_percentile(pct) if pct is not None else None
            level, tone = (band[0], band[1]) if band else (None, None)
            if pct is not None:
                source = "个股"
            note = q.get("pe_note") or iv.get("index_note")
            if note is None and h.get("instrument_type") not in ("stock_a", "stock_b"):
                note = "暂无 PE 分位数据"

        h["pe_percentile"] = round(float(pct), 1) if pct is not None else None
        h["pe_level"] = level
        h["pe_tone"] = tone or "na"
        h["pe_source"] = source
        h["pe_note"] = note
    return holdings


def _apply_holding(h: AssetHolding, data: dict[str, Any]) -> None:
    for field in (
        "symbol", "name", "instrument_type", "asset_class", "quantity", "cost_price",
        "current_price", "prev_price", "prev_price_date", "manual_market_value",
        "currency", "fx_rate", "fx_rate_date", "price_source", "price_date", "note", "sort_order",
        "estimate_price", "estimate_date",
    ):
        if field in data and data[field] is not None:
            setattr(h, field, data[field])
    if "lock_price" in data:
        h.lock_price = bool(data["lock_price"])
    if "enabled" in data:
        h.enabled = bool(data["enabled"])
    if h.asset_class not in CLASS_KEYS:
        raise ValueError(f"未知资产大类: {h.asset_class}")
    if h.instrument_type not in INSTRUMENTS:
        raise ValueError(f"未知标的类别: {h.instrument_type}")


def create_holding(db: Session, user_id: str, data: dict[str, Any]) -> dict[str, Any]:
    if not (data.get("symbol") or "").strip():
        raise ValueError("代码不能为空")
    h = AssetHolding(user_id=user_id)
    _apply_holding(h, data)
    db.add(h)
    db.commit()
    db.refresh(h)
    return holding_out(h)


def update_holding(db: Session, user_id: str, holding_id: int, data: dict[str, Any]) -> dict[str, Any]:
    h = db.scalar(
        select(AssetHolding).where(AssetHolding.id == holding_id, AssetHolding.user_id == user_id)
    )
    if not h:
        raise LookupError("持仓不存在")
    _apply_holding(h, data)
    db.commit()
    db.refresh(h)
    return holding_out(h)


def delete_holding(db: Session, user_id: str, holding_id: int) -> None:
    h = db.scalar(
        select(AssetHolding).where(AssetHolding.id == holding_id, AssetHolding.user_id == user_id)
    )
    if not h:
        raise LookupError("持仓不存在")
    db.delete(h)
    db.commit()


def bulk_replace(db: Session, user_id: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """保存用户在导入预览里核对过的持仓（整表替换）。"""
    if not isinstance(rows, list) or not rows:
        raise ValueError("持仓列表不能为空")
    old = db.scalars(select(AssetHolding).where(AssetHolding.user_id == user_id)).all()
    for h in old:
        db.delete(h)
    db.flush()
    for i, data in enumerate(rows):
        h = AssetHolding(user_id=user_id, sort_order=i)
        _apply_holding(h, data)
        db.add(h)
    db.commit()
    return list_holdings(db, user_id)


def refresh_prices(db: Session, user_id: str) -> dict[str, Any]:
    rows = db.scalars(
        select(AssetHolding).where(AssetHolding.user_id == user_id, AssetHolding.enabled.is_(True))
    ).all()
    ok, failed, skipped = 0, [], 0
    # 外币持仓统一抓一次 USD/CNY，失败时保留上次落库汇率，不猜值
    fx = None
    if any((h.currency or "CNY").upper() != "CNY" for h in rows):
        fx = fetch_usd_cny()
    for h in rows:
        if h.lock_price:
            skipped += 1
            continue
        quote = None
        try:
            quote = resolve_quote(h.symbol, h.instrument_type, h.name or "")
        except Exception as e:  # noqa: BLE001
            logger.warning("refresh quote failed %s: %s", h.symbol, e)
        if quote:
            h.current_price = float(quote["price"])
            # 基准价只在本次真的取到时覆盖；取价源没给就保留上次基准，避免当日盈亏凭空归零
            if _f(quote.get("prev_price")) > 0:
                h.prev_price = float(quote["prev_price"])
                h.prev_price_date = quote.get("prev_price_date") or None
            # 盘中估值：取到就落库（带日期），没取到保留旧值——当日盈亏按估值日期是否为今天判定
            est_price = _f(quote.get("estimate_price"))
            if est_price > 0:
                h.estimate_price = est_price
                h.estimate_date = quote.get("estimate_date") or None
            h.price_source = quote.get("price_source") or "auto"
            h.price_date = quote.get("price_date") or None
            if (h.currency or "CNY").upper() != "CNY":
                if fx:
                    h.fx_rate = fx["rate"]
                    h.fx_rate_date = fx.get("date") or None
                elif _f(h.fx_rate, 1.0) <= 1.0:
                    # 外币但没有有效汇率：标记失败，避免按 1:1 错算成人民币
                    failed.append({"symbol": h.symbol, "name": h.name, "reason": "汇率抓取失败"})
                    continue
            if not h.name and quote.get("name"):
                h.name = quote["name"]
            ok += 1
        else:
            failed.append({"symbol": h.symbol, "name": h.name})
    db.commit()
    return {
        "refreshed": ok,
        "failed": failed,
        "skipped_locked": skipped,
        "fallback_note": "取价失败的持仓保留上次价格/手工市值，请检查代码或手工填写市值。",
    }


# ------------------------------------------------------------- rebalance


def _suggestions(
    holdings: list[dict[str, Any]], action: str, amount: float, proxy: str
) -> list[dict[str, Any]]:
    if amount <= 0.01:
        return []
    out: list[dict[str, Any]] = []
    if action == "sell":
        ordered = sorted(
            [h for h in holdings if h["market_value"] > 0],
            key=lambda h: (-(h["pnl_pct"] if h["pnl_pct"] is not None else -999), -h["market_value"]),
        )
        remaining = amount
        for h in ordered:
            if remaining <= 0.01:
                break
            take = min(h["market_value"], remaining)
            qty = take / h["current_price"] if h["current_price"] > 0 else 0.0
            reason = (
                f"浮盈 {h['pnl_pct']:+.1f}%，优先止盈减仓"
                if h["pnl_pct"] is not None and h["pnl_pct"] > 0
                else "该类市值较大，优先减仓"
            )
            out.append(
                {
                    "symbol": h["symbol"], "name": h["name"], "action": "reduce",
                    "amount": round(take, 2), "quantity": round(qty, 2),
                    "current_price": h["current_price"], "reason": reason,
                }
            )
            remaining -= take
        if remaining > 0.01:
            out.append(
                {
                    "symbol": None, "name": None, "action": "reduce",
                    "amount": round(remaining, 2), "quantity": 0.0,
                    "reason": "该类持仓市值不足，需手工确认减仓来源",
                }
            )
        return out

    # buy：按类内现有市值权重分配；无持仓时用配置的参考标的
    with_value = [h for h in holdings if h["market_value"] > 0]
    if not with_value:
        if proxy:
            return [
                {
                    "symbol": proxy, "name": "", "action": "add",
                    "amount": round(amount, 2), "quantity": 0.0, "current_price": 0.0,
                    "reason": "该类无持仓，参考标的（可在配置中修改，买入前请自行确认）",
                }
            ]
        return [
            {
                "symbol": None, "name": None, "action": "add",
                "amount": round(amount, 2), "quantity": 0.0,
                "reason": "该类无持仓且未设置参考标的，请手工选择标的",
            }
        ]
    base = sum(h["market_value"] for h in with_value)
    for h in with_value:
        alloc = amount * h["market_value"] / base
        qty = alloc / h["current_price"] if h["current_price"] > 0 else 0.0
        out.append(
            {
                "symbol": h["symbol"], "name": h["name"], "action": "add",
                "amount": round(alloc, 2), "quantity": round(qty, 2),
                "current_price": h["current_price"],
                "reason": "按类内市值权重加仓，维持内部结构",
            }
        )
    return out


def calculate(
    db: Session, user_id: str, do_refresh: bool = False, persist: bool = True
) -> dict[str, Any]:
    cfg = get_config(db, user_id)
    if do_refresh:
        refresh_prices(db, user_id)
    holdings = list_holdings(db, user_id)
    by_class: dict[str, list[dict[str, Any]]] = {k: [] for k in CLASS_KEYS}
    for h in holdings:
        if h["asset_class"] in by_class:
            by_class[h["asset_class"]].append(h)

    total = sum(holding_value(h) for h in holdings)
    daily = daily_summary(holdings)
    threshold = _f(cfg.deviation_threshold, 5.0)
    ranges = config_out(cfg)["ranges"]
    classes: list[dict[str, Any]] = []
    triggered: list[dict[str, Any]] = []

    for key in CLASS_KEYS:
        r = ranges[key]
        target = r["target"]
        value = sum(holding_value(h) for h in by_class[key])
        pct = value / total * 100 if total > 0 else 0.0
        dev = pct - target
        if abs(dev) > threshold:
            status = "alert"
        elif pct < r["min"] or pct > r["max"]:
            status = "watch"
        else:
            status = "ok"
        delta = target / 100 * total - value
        action = "buy" if delta > 0.01 else "sell" if delta < -0.01 else "hold"
        amount = abs(delta)
        suggestions: list[dict[str, Any]] = []
        if status == "alert":
            suggestions = _suggestions(by_class[key], action, amount, config_out(cfg)["proxy_symbols"][key])
            triggered.append(
                {
                    "asset_class": key,
                    "class_label": r["label"],
                    "direction": action,
                    "current_pct": round(pct, 4),
                    "target_pct": round(target, 4),
                    "deviation_pp": round(dev, 4),
                    "amount": round(amount, 2),
                    "suggestions": suggestions,
                }
            )
        classes.append(
            {
                "asset_class": key,
                "class_label": r["label"],
                "value": round(value, 2),
                "pct": round(pct, 4),
                "target": round(target, 4),
                "range_min": r["min"],
                "range_max": r["max"],
                "deviation_pp": round(dev, 4),
                "status": status,
                "action": action,
                "amount": round(amount, 2),
                "suggestions": suggestions,
                "holding_count": len(by_class[key]),
                **daily["daily_by_class"][key],
            }
        )

    target_sum = sum(c["target"] for c in classes)
    result: dict[str, Any] = {
        "calculated_at": datetime.now().isoformat(timespec="seconds"),
        "total_value": round(total, 2),
        "threshold": threshold,
        "classes": classes,
        "triggered": triggered,
        "triggered_count": len(triggered),
        "target_sum": round(target_sum, 4),
        **daily,
        "note": (
            "偏离单位为百分点；abs(实际占比 - 目标中枢) > 阈值才触发。"
            "金额为使该类回到中枢所需的买卖金额。"
        ),
    }
    if abs(target_sum - 100) > 0.01:
        result["note"] += " 注意：当前目标中枢合计不等于 100%，调仓金额不再天然对冲。"

    if persist:
        snapshot = AllocationSnapshot(
            user_id=user_id,
            total_value=total,
            triggered_count=len(triggered),
            payload=json.dumps(result, ensure_ascii=False),
        )
        db.add(snapshot)
        db.flush()

        open_rows = db.scalars(
            select(AllocationSignal).where(
                AllocationSignal.user_id == user_id, AllocationSignal.status == "open"
            )
        ).all()
        triggered_classes = {t["asset_class"] for t in triggered}
        for old in open_rows:
            t = next((x for x in triggered if x["asset_class"] == old.asset_class), None)
            if t is None or t["direction"] != old.direction:
                old.status = "resolved" if t is None else "closed"
            else:
                old.snapshot_id = snapshot.id
                old.current_pct = t["current_pct"]
                old.target_pct = t["target_pct"]
                old.deviation_pp = t["deviation_pp"]
                old.amount = t["amount"]
                old.suggestions = json.dumps(t["suggestions"], ensure_ascii=False)

        existing = {(r.asset_class, r.direction): r for r in open_rows}
        for t in triggered:
            key = (t["asset_class"], t["direction"])
            sig = existing.get(key)
            if sig is None:
                sig = AllocationSignal(user_id=user_id, asset_class=t["asset_class"], direction=t["direction"])
                db.add(sig)
            sig.snapshot_id = snapshot.id
            sig.current_pct = t["current_pct"]
            sig.target_pct = t["target_pct"]
            sig.deviation_pp = t["deviation_pp"]
            sig.amount = t["amount"]
            sig.suggestions = json.dumps(t["suggestions"], ensure_ascii=False)
            sig.status = "open"
        db.commit()
        result["snapshot_id"] = snapshot.id
    return result


def get_latest(db: Session, user_id: str) -> dict[str, Any]:
    snap = db.scalar(
        select(AllocationSnapshot)
        .where(AllocationSnapshot.user_id == user_id)
        .order_by(AllocationSnapshot.id.desc())
    )
    if not snap:
        result = calculate(db, user_id, do_refresh=False, persist=False)
        result["snapshot_id"] = None
        result["from_snapshot"] = False
        return result
    result = json.loads(snap.payload or "{}")
    # 老快照（当日盈亏功能上线前生成）没有这些字段，用当前持仓补算，避免前端空白
    if "total_daily_pnl" not in result:
        result.update(daily_summary(list_holdings(db, user_id)))
        for c in result.get("classes", []):
            c.update(result["daily_by_class"].get(c.get("asset_class"), {}))
    result["snapshot_id"] = snap.id
    result["from_snapshot"] = True
    return result


def signal_out(s: AllocationSignal) -> dict[str, Any]:
    try:
        suggestions = json.loads(s.suggestions or "[]")
    except (ValueError, TypeError):
        suggestions = []
    return {
        "id": s.id,
        "snapshot_id": s.snapshot_id,
        "asset_class": s.asset_class,
        "class_label": CLASSES.get(s.asset_class, {}).get("label", s.asset_class),
        "direction": s.direction,
        "current_pct": _f(s.current_pct),
        "target_pct": _f(s.target_pct),
        "deviation_pp": _f(s.deviation_pp),
        "amount": _f(s.amount),
        "suggestions": suggestions,
        "status": s.status,
        "created_at": s.created_at.isoformat() if s.created_at else None,
        "updated_at": s.updated_at.isoformat() if s.updated_at else None,
    }


def list_signals(
    db: Session, user_id: str, limit: int = 50, status: str | None = None
) -> list[dict[str, Any]]:
    stmt = select(AllocationSignal).where(AllocationSignal.user_id == user_id)
    if status:
        stmt = stmt.where(AllocationSignal.status == status)
    stmt = stmt.order_by(AllocationSignal.id.desc()).limit(max(1, min(int(limit), 200)))
    return [signal_out(s) for s in db.scalars(stmt).all()]


def set_signal_status(db: Session, user_id: str, signal_id: int, status: str) -> dict[str, Any]:
    if status not in ("open", "acknowledged", "dismissed", "resolved", "closed"):
        raise ValueError("未知信号状态")
    s = db.scalar(
        select(AllocationSignal).where(AllocationSignal.id == signal_id, AllocationSignal.user_id == user_id)
    )
    if not s:
        raise LookupError("信号不存在")
    s.status = status
    db.commit()
    db.refresh(s)
    return signal_out(s)
