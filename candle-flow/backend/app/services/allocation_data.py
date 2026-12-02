"""资产配置的归类规则、持仓导入解析、行情取价。"""

from __future__ import annotations

import csv
import io
import logging
import re
import unicodedata
from datetime import datetime, timedelta
from typing import Any

from app.services.akshare_client import akshare_client
from app.services.fund_nav import fetch_fund_nav, is_fund_code
from app.utils.symbol import is_etf_symbol, normalize_symbol

logger = logging.getLogger(__name__)

# 四类资产。target = (min + max) / 2，四类 target 合计 100。
CLASSES: dict[str, dict[str, Any]] = {
    "bond": {"label": "债券", "min": 15.0, "max": 20.0, "color": "#8c8c8c"},
    "core": {"label": "核心底仓", "min": 45.0, "max": 50.0, "color": "#1890ff"},
    "satellite": {"label": "卫星进攻", "min": 20.0, "max": 25.0, "color": "#722ed1"},
    "gold": {"label": "黄金", "min": 5.0, "max": 10.0, "color": "#faad14"},
}
CLASS_KEYS = list(CLASSES)

INSTRUMENTS: dict[str, str] = {
    "stock_a": "A股股票",
    "stock_b": "B股股票",
    "etf": "场内ETF",
    "fund_otc": "场外基金",
    "gold": "黄金 / 贵金属",
    "bond": "债券 / 债基",
}

DEFAULT_PROXIES: dict[str, str] = {
    "bond": "511010.SH",
    "core": "510300.SH",
    "satellite": "159915.SZ",
    "gold": "518880.SH",
}

_TYPE_ALIASES = {
    "股票": "stock_a", "a股": "stock_a", "沪深a股": "stock_a", "a": "stock_a", "stock": "stock_a",
    "b股": "stock_b", "沪b": "stock_b", "深b": "stock_b", "b": "stock_b",
    "etf": "etf", "场内基金": "etf", "场内etf": "etf", "lof": "etf",
    "场外基金": "fund_otc", "基金": "fund_otc", "开放式基金": "fund_otc", "otc": "fund_otc",
    "黄金": "gold", "贵金属": "gold", "gold": "gold",
    "债券": "bond", "国债": "bond", "债基": "bond", "bond": "bond",
}
_CLASS_ALIASES = {
    "核心": "core", "核心底仓": "core", "底仓": "core", "core": "core",
    "卫星": "satellite", "卫星进攻": "satellite", "进攻": "satellite", "satellite": "satellite",
    "债券": "bond", "固收": "bond", "bond": "bond",
    "黄金": "gold", "gold": "gold",
}
_HEADER_ALIASES = {
    "代码": "symbol", "证券代码": "symbol", "股票代码": "symbol", "基金代码": "symbol",
    "标的代码": "symbol", "code": "symbol", "symbol": "symbol",
    "名称": "name", "证券名称": "name", "股票名称": "name", "基金名称": "name",
    "简称": "name", "name": "name",
    "数量": "quantity", "份额": "quantity", "持股数量": "quantity", "持仓数量": "quantity",
    "股数": "quantity", "qty": "quantity", "quantity": "quantity",
    "成本": "cost_price", "成本价": "cost_price", "成本单价": "cost_price",
    "买入价": "cost_price", "cost": "cost_price",
    "现价": "current_price", "最新价": "current_price", "当前价": "current_price",
    "净值": "current_price", "price": "current_price",
    "市值": "manual_market_value", "市场价值": "manual_market_value",
    "持仓市值": "manual_market_value", "marketvalue": "manual_market_value",
    "类型": "instrument_type", "品种": "instrument_type", "资产类型": "instrument_type",
    "instrument": "instrument_type", "type": "instrument_type",
    "大类": "asset_class", "类别": "asset_class", "资产大类": "asset_class",
    "分类": "asset_class", "class": "asset_class",
    "备注": "note", "note": "note",
}
_SATELLITE_WORDS = (
    "科技", "半导体", "芯片", "新能源", "医药", "生物", "创新药", "军工", "机器人",
    "人工智能", "光伏", "锂电", "软件", "游戏", "传媒", "券商", "证券", "通信", "电子",
    "计算机", "电池", "智能", "成长", "创业板", "科创",
)
_CORE_WORDS = (
    "沪深300", "中证500", "上证50", "创业板", "科创50", "红利", "价值", "宽基",
    "沪深", "中证", "指数", "联接", "蓝筹", "龙头",
)
_GOLD_WORDS = ("黄金", "沪金", "金ETF", "贵金属", "gold")
_BOND_WORDS = ("债券", "国债", "债基", "信用债", "利率债", "城投债", "可转债")


def _alias(value: str, mapping: dict[str, str], default: str | None = None) -> str | None:
    key = (value or "").strip().lower().replace(" ", "")
    if not key:
        return default
    if key in mapping:
        return mapping[key]
    for k, v in mapping.items():
        if k in key:
            return v
    return default


def guess_holding(
    symbol: str,
    name: str = "",
    instrument_type: str | None = None,
    asset_class: str | None = None,
) -> dict[str, Any]:
    """自动猜标的类别与资产大类。任何一项传了合法值就以传入值为准。"""
    code_raw = (symbol or "").strip().upper()
    digits = re.sub(r"\D", "", code_raw)[:6]
    title = (name or "").strip()

    itype = _alias(instrument_type or "", _TYPE_ALIASES)
    if itype is None:
        if code_raw.endswith(".FUT"):
            itype = "gold" if code_raw.startswith("AU") else "bond" if code_raw.startswith("T") else "stock_a"
        elif digits.startswith(("900", "200")):
            itype = "stock_b"
        elif digits.startswith(("51", "56", "58", "15")):
            itype = "etf"
        elif any(w.lower() in title.lower() for w in _GOLD_WORDS):
            itype = "gold"
        elif any(w in title for w in _BOND_WORDS) and is_fund_code(digits):
            itype = "fund_otc"
        else:
            itype = "stock_a"

    # 沪市B股（900xxx）以美元计价；深市B股（200xxx）以港币计价，暂按美元源折算
    currency = "CNY"
    if itype == "stock_b":
        currency = "USD"

    aclass = _alias(asset_class or "", _CLASS_ALIASES)
    if aclass is None:
        if itype == "gold" or any(w.lower() in title.lower() for w in _GOLD_WORDS):
            aclass = "gold"
        elif itype == "bond" or any(w in title for w in _BOND_WORDS):
            aclass = "bond"
        elif itype == "etf" or is_etf_symbol(code_raw):
            if any(w in title for w in _CORE_WORDS):
                aclass = "core"
            else:
                aclass = "satellite"
        elif itype == "stock_b":
            aclass = "core"
        elif itype == "fund_otc":
            if any(w in title for w in _CORE_WORDS):
                aclass = "core"
            else:
                aclass = "satellite"
        elif digits.startswith(("300", "301", "688", "689")) or any(
            w in title for w in _SATELLITE_WORDS
        ):
            aclass = "satellite"
        else:
            aclass = "core"

    # 代码规范化：场外基金/期货保留原码，其余交给项目统一函数
    try:
        if itype == "fund_otc" or code_raw.endswith(".FUT"):
            normalized = code_raw or digits
        else:
            normalized = normalize_symbol(code_raw or digits)
    except Exception:  # noqa: BLE001
        normalized = code_raw or digits

    return {
        "symbol": normalized,
        "name": title,
        "instrument_type": itype,
        "asset_class": aclass,
        "currency": currency,
    }


def _to_float(value: Any) -> float | None:
    if value is None:
        return None
    text = str(value).strip().replace(",", "").replace("¥", "").replace("元", "")
    if text in ("", "-", "--"):
        return None
    try:
        return float(text)
    except ValueError:
        return None


def parse_import_text(text: str) -> dict[str, Any]:
    """解析粘贴的持仓文本/CSV。返回待确认行，不写库。"""
    rows: list[dict[str, Any]] = []
    normalized = unicodedata.normalize("NFKC", text or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = [ln.strip() for ln in normalized.split("\n") if ln.strip()]
    lines = [ln for ln in lines if not ln.startswith(("#", "//"))]
    if not lines:
        return {"rows": [], "warnings": ["没有可解析的内容"]}

    # 探测表头（按第一行的分隔符）
    first = lines[0]
    delimiter = "\t" if "\t" in first else "|" if "|" in first else "," if "," in first else None
    if delimiter:
        head_cells = [c.strip() for c in next(csv.reader(io.StringIO(first), delimiter=delimiter))]
    else:
        head_cells = re.split(r"\s{2,}", first)
    has_header = any(_alias(c, _HEADER_ALIASES) for c in head_cells)
    col_map: dict[int, str] = {}
    if has_header:
        for i, cell in enumerate(head_cells):
            field = _alias(cell, _HEADER_ALIASES)
            if field:
                col_map[i] = field
        lines = lines[1:]

    warnings: list[str] = []
    for line_no, line in enumerate(lines, start=2 if has_header else 1):
        if delimiter:
            cells = [c.strip() for c in next(csv.reader(io.StringIO(line), delimiter=delimiter))]
        else:
            cells = [c for c in re.split(r"\s+", line) if c]
            # 无表头时 name 可能含空格：多出来的 token 全部并回名称列
            if len(cells) > 7:
                cells = [cells[0], " ".join(cells[1 : len(cells) - 5]), *cells[-5:]]
        if not cells or not any(cells):
            continue
        raw: dict[str, Any] = {}
        if has_header:
            for i, cell in enumerate(cells):
                field = col_map.get(i)
                if field:
                    raw[field] = cell
        else:
            for i, cell in enumerate(cells[:7]):
                raw[["symbol", "name", "quantity", "cost_price", "instrument_type", "asset_class", "current_price"][i]] = cell

        symbol = str(raw.get("symbol") or "").strip()
        if not symbol:
            warnings.append(f"第 {line_no} 行缺少代码，已跳过")
            continue
        name = str(raw.get("name") or "").strip()
        hint_type = str(raw.get("instrument_type") or "").strip()
        hint_class = str(raw.get("asset_class") or "").strip()
        guessed = guess_holding(symbol, name, hint_type, hint_class)

        quantity = _to_float(raw.get("quantity"))
        if quantity is None or quantity <= 0:
            warnings.append(f"第 {line_no} 行 {symbol} 数量无效，按 0 导入（请手工修正）")
            quantity = 0.0
        cost = _to_float(raw.get("cost_price")) or 0.0
        price = _to_float(raw.get("current_price")) or 0.0
        market_value = _to_float(raw.get("manual_market_value")) or 0.0

        rows.append(
            {
                "row": line_no,
                "symbol": guessed["symbol"],
                "raw_symbol": symbol,
                "name": name,
                "quantity": quantity,
                "cost_price": cost,
                "current_price": price,
                "manual_market_value": market_value,
                "instrument_type": guessed["instrument_type"],
                "asset_class": guessed["asset_class"],
                "currency": guessed["currency"],
                "note": str(raw.get("note") or "").strip() or None,
                "guessed_type": not bool(_alias(hint_type, _TYPE_ALIASES)),
                "guessed_class": not bool(_alias(hint_class, _CLASS_ALIASES)),
            }
        )

    return {"rows": rows, "warnings": warnings}


def _quote_from_spot(symbol: str) -> dict | None:
    spot = akshare_client.fetch_spot(symbol)
    if not spot:
        return None
    price = _to_float(spot.get("close"))
    if not price:
        return None
    date = spot.get("date")
    prev = _to_float(spot.get("prev_close"))
    return {
        "price": price,
        "price_source": spot.get("source") or "spot",
        "price_date": date.isoformat() if hasattr(date, "isoformat") else str(date or ""),
        "prev_price": prev or 0.0,
        "prev_price_date": "",
        "volume": _to_float(spot.get("volume")) or 0.0,
        "name": "",
    }


# 场外基金盘中估值：天天基金已下架官方估值（GSZ 全为 null），与主流基金 App 一致，
# 用基金跟踪的场内 ETF 涨跌幅自行估算（估值只用于当日盈亏展示，不参与市值与调仓信号）。
# 关键词 → 跟踪 ETF；美股 QDII（纳指）用 A股场内纳指 ETF（513100）估算，
# 实时源无成交时回退最近交易日日线涨跌；标普/道琼斯无对应 ETF、债基跳过。
_FUND_TRACKING_ETF: list[tuple[str, str]] = [
    ("纳斯达克100", "513100.SH"),
    ("纳指100", "513100.SH"),
    ("纳斯达克", "513100.SH"),
    ("纳指", "513100.SH"),
    ("沪深300", "510300.SH"),
    ("中证500", "510500.SH"),
    ("恒生科技", "513130.SH"),
    ("科创50", "588000.SH"),
    ("创业板", "159915.SZ"),
    ("中证1000", "159845.SZ"),
    ("红利", "510880.SH"),
    ("黄金", "518880.SH"),
]
_FUND_NO_ESTIMATE_WORDS = ("标普", "道琼斯", "国开债", "债券")


def _etf_last_close_pct(symbol: str) -> float | None:
    """场内 ETF 最近两个交易日收盘涨跌幅；取不到返回 None。

    QDII 场内 ETF（如 513100）盘中常出现实时源无成交（volume=0、现价=昨收），
    此时用日线最近两日收盘算涨跌，避免用静态昨收伪造一个恒等于净值的假估值。
    """
    try:
        q = _quote_from_daily(symbol)
    except Exception as e:  # noqa: BLE001
        logger.warning("tracking etf daily fallback failed %s: %s", symbol, e)
        return None
    if q and q.get("prev_price"):
        return (q["price"] - q["prev_price"]) / q["prev_price"]
    return None


def _tracking_etf_pct(name: str) -> float | None:
    """基金名映射到跟踪 ETF，返回该 ETF 涨跌幅（小数）；不适用返回 None。

    实时源有成交时用当日涨跌；无成交（QDII ETF 常见）回退最近交易日日线涨跌。
    """
    title = (name or "").strip()
    if not title or any(w in title for w in _FUND_NO_ESTIMATE_WORDS):
        return None
    for kw, etf in _FUND_TRACKING_ETF:
        if kw in title:
            try:
                q = _quote_from_spot(etf)
            except Exception as e:  # noqa: BLE001
                logger.warning("tracking etf quote failed %s: %s", etf, e)
                q = None
            if q and q.get("prev_price"):
                vol = _to_float(q.get("volume")) or 0.0
                if vol > 0 and q["price"] != q["prev_price"]:
                    return (q["price"] - q["prev_price"]) / q["prev_price"]
                return _etf_last_close_pct(etf)
            return None
    return None


def _today_str() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def _quote_from_daily(symbol: str) -> dict | None:
    end = datetime.now().date()
    start = end - timedelta(days=45)
    df = akshare_client.fetch_daily(symbol, start.strftime("%Y%m%d"), end.strftime("%Y%m%d"))
    if df is None or df.empty:
        return None
    last = df.iloc[-1]
    price = _to_float(last.get("close"))
    if not price:
        return None
    date = last.get("date")
    prev_price, prev_date = 0.0, ""
    if len(df) >= 2:
        earlier = df.iloc[-2]
        prev_price = _to_float(earlier.get("close")) or 0.0
        prev_date = earlier.get("date")
        prev_date = prev_date.isoformat() if hasattr(prev_date, "isoformat") else str(prev_date or "")
    return {
        "price": price,
        "price_source": "daily_close",
        "price_date": date.isoformat() if hasattr(date, "isoformat") else str(date or ""),
        "prev_price": prev_price,
        "prev_price_date": prev_date,
        "name": "",
    }


def resolve_quote(symbol: str, instrument_type: str, name: str = "") -> dict | None:
    """按标的类别取最新价。返回 None 表示需要手工兜底。"""
    raw = (symbol or "").strip().upper()
    digits = re.sub(r"\D", "", raw)[:6]

    if instrument_type == "fund_otc" and is_fund_code(digits):
        result = fetch_fund_nav(digits)
        if result:
            est_price, est_date = 0.0, None
            # 当日净值未披露时，用跟踪 ETF 的当日涨跌幅估算当日盈亏（不参与市值）
            if (result.get("nav_date") or "") != _today_str():
                pct = _tracking_etf_pct(name or str(result.get("name") or ""))
                if pct is not None and result["nav"] > 0:
                    est_price = result["nav"] * (1 + pct)
                    est_date = _today_str()
            return {
                "price": result["nav"],
                "price_source": result["source"],
                "price_date": result.get("nav_date") or "",
                "prev_price": result.get("prev_nav") or 0.0,
                "prev_price_date": result.get("prev_nav_date") or "",
                "name": result.get("name") or "",
                "estimate_price": est_price,
                "estimate_date": est_date,
            }
        return None

    if raw.endswith(".FUT") or instrument_type in ("gold", "bond"):
        # 黄金/债券标的可能是期货、场内 ETF 或场外基金，逐一尝试
        if raw.endswith(".FUT"):
            for fn in (_quote_from_daily, _quote_from_spot):
                try:
                    q = fn(raw)
                    if q:
                        return q
                except Exception as e:  # noqa: BLE001
                    logger.warning("futures quote failed %s: %s", raw, e)
            return None
        if digits.startswith(("51", "56", "58", "15")):
            for fn in (_quote_from_spot, _quote_from_daily):
                try:
                    q = fn(raw)
                    if q:
                        return q
                except Exception as e:  # noqa: BLE001
                    logger.warning("etf quote failed %s: %s", raw, e)
            return None
        if is_fund_code(digits):
            result = fetch_fund_nav(digits)
            if result:
                est_price, est_date = 0.0, None
                if (result.get("nav_date") or "") != _today_str():
                    pct = _tracking_etf_pct(name or str(result.get("name") or ""))
                    if pct is not None and result["nav"] > 0:
                        est_price = result["nav"] * (1 + pct)
                        est_date = _today_str()
                return {
                    "price": result["nav"],
                    "price_source": result["source"],
                    "price_date": result.get("nav_date") or "",
                    "prev_price": result.get("prev_nav") or 0.0,
                    "prev_price_date": result.get("prev_nav_date") or "",
                    "name": result.get("name") or "",
                    "estimate_price": est_price,
                    "estimate_date": est_date,
                }
        return None

    # 股票 / B股 / 场内 ETF
    for fn in (_quote_from_spot, _quote_from_daily):
        try:
            q = fn(raw)
            if q:
                return q
        except Exception as e:  # noqa: BLE001
            logger.warning("quote failed %s: %s", raw, e)
    return None
