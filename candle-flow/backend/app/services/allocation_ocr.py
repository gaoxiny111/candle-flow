"""持仓截图 OCR：图片 → 结构化持仓候选行 → 复用现有导入预览。

设计原则：
- RapidOCR 懒加载单例：缺依赖或服务未上传图片时不影响主程序启动。
- 以证券代码为锚点切分持仓块，按标签 + 坐标就近取值；识别结果一律标
  ``guessed_*``，必须由用户在预览表核对后才会写库。
- 同时输出 ``raw_text``（按坐标重组的文本），供用户对照原图手工修正。
"""

from __future__ import annotations

import io
import re
import unicodedata
from typing import Any

from .allocation_data import guess_holding

_CODE_RE = re.compile(r"(?<!\d)(\d{6})(?:\.(SH|SZ|BJ))?(?!\d)", re.I)
_NUM_RE = re.compile(r"-?[\d,]+(?:\.\d+)?")

# 字段标签：按优先级从长到短，避免「成本价」被「成本」截断
_LABELS: dict[str, tuple[str, ...]] = {
    "quantity": (
        "持仓数量", "持有数量", "持仓股数", "持有股数", "持有份额", "可用份额",
        "份额", "股数", "数量", "持仓", "持有",
    ),
    "cost_price": (
        "摊薄成本价", "摊薄成本", "持仓成本价", "持仓成本", "平均成本", "成本价", "成本",
    ),
    "current_price": (
        "最新价", "现价", "市价", "单位净值", "最新净值", "净值", "现价", "最新",
    ),
    "manual_market_value": ("参考市值", "持仓市值", "市值金额", "市值"),
}

# 名称候选要排除的界面噪声词
_NOISE_WORDS = (
    "持仓", "成本", "现价", "净值", "市值", "数量", "份额", "股数", "收益", "盈亏",
    "昨收", "涨跌", "涨幅", "参考", "可用", "冻结", "资产", "总计", "合计", "更多",
    "详情", "卖出", "买入", "交易", "自选", "返回", "全部", "基金", "股票", "理财",
)

_ocr: Any | None = None
_ocr_error: str = ""


def _get_ocr() -> Any:
    """懒加载 RapidOCR；返回 None 时由调用方给出可读错误。"""
    global _ocr, _ocr_error
    if _ocr is not None:
        return _ocr
    if _ocr_error:
        return None
    try:
        from rapidocr_onnxruntime import RapidOCR  # type: ignore

        _ocr = RapidOCR()
        return _ocr
    except Exception as exc:  # pragma: no cover - 依赖缺失分支
        _ocr_error = f"OCR 引擎不可用：{exc}"
        return None


def _center(box: list[list[float]]) -> tuple[float, float, float]:
    xs = [p[0] for p in box]
    ys = [p[1] for p in box]
    return (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2, max(ys) - min(ys)


def _tokenize(result: list[Any], min_score: float = 0.5) -> list[dict[str, Any]]:
    tokens: list[dict[str, Any]] = []
    for item in result or []:
        if not isinstance(item, (list, tuple)) or len(item) < 3:
            continue
        box, text, score = item[0], str(item[1] or "").strip(), float(item[2] or 0)
        if not text or score < min_score or not isinstance(box, (list, tuple)):
            continue
        try:
            cx, cy, height = _center(box)
        except Exception:
            continue
        text = unicodedata.normalize("NFKC", text).strip()
        tokens.append({"text": text, "x": cx, "y": cy, "h": height, "score": score})
    return tokens


def _lines(tokens: list[dict[str, Any]], tol: float = 9.0) -> list[list[dict[str, Any]]]:
    """按 y 中心聚类成行，行内按 x 排序。"""
    buckets: list[dict[str, Any]] = []
    for tok in sorted(tokens, key=lambda t: t["y"]):
        hit = None
        for b in buckets:
            if abs(b["y"] - tok["y"]) <= max(tol, b["h"] * 0.55):
                hit = b
                break
        if hit is None:
            hit = {"y": tok["y"], "h": tok["h"], "items": []}
            buckets.append(hit)
        hit["items"].append(tok)
    buckets.sort(key=lambda b: b["y"])
    for b in buckets:
        b["items"].sort(key=lambda t: t["x"])
    return [b["items"] for b in buckets]


def _num(text: str) -> float | None:
    text = text.replace(",", "").replace("¥", "").replace("￥", "").replace("元", "")
    match = _NUM_RE.search(text)
    if not match:
        return None
    try:
        return float(match.group(0).replace(",", ""))
    except ValueError:
        return None


def _find_code(tokens: list[dict[str, Any]]) -> tuple[str, dict[str, Any]] | None:
    """在 token 列表中找证券代码（含被空格拆开的 6 位代码）。"""
    # 先找独立 6 位代码
    for tok in tokens:
        m = _CODE_RE.search(tok["text"])
        if m:
            suffix = (m.group(2) or "").upper()
            return (m.group(1) + ("." + suffix if suffix else ""), tok)
    # 再尝试相邻 token 拼接（OCR 常把 601088 拆成 601 088）
    for i, tok in enumerate(tokens[:-1]):
        joined = tok["text"] + tokens[i + 1]["text"]
        m = _CODE_RE.search(joined)
        if m and abs(tok["y"] - tokens[i + 1]["y"]) < 8:
            suffix = (m.group(2) or "").upper()
            return (m.group(1) + ("." + suffix if suffix else ""), tok)
    return None


def _field_from_label(
    tokens: list[dict[str, Any]], labels: tuple[str, ...]
) -> dict[str, Any] | None:
    """找标签 token，再就近取其右侧（或紧邻下方）的数值 token。"""
    for label in labels:
        for i, tok in enumerate(tokens):
            if label not in tok["text"]:
                continue
            # 同行右侧：跳过其它标签，取第一个数值
            for nxt in tokens[i + 1:]:
                if nxt["y"] - tok["y"] > 6:
                    break
                if any(lb in nxt["text"] for group in _LABELS.values() for lb in group):
                    continue
                val = _num(nxt["text"])
                if val is not None:
                    return {"value": val, "token": nxt}
            # 下一行同列附近（券商 App 常见竖排）
            for nxt in tokens[i + 1:]:
                if nxt["y"] - tok["y"] < 10:
                    continue
                if any(lb in nxt["text"] for group in _LABELS.values() for lb in group):
                    continue
                if abs(nxt["x"] - tok["x"]) > 160:
                    continue
                val = _num(nxt["text"])
                if val is not None:
                    return {"value": val, "token": nxt}
    return None


def _name_near(
    tokens: list[dict[str, Any]], code_tok: dict[str, Any]
) -> str:
    """代码附近最像证券名称的中文 token。"""
    best = ""
    for tok in tokens:
        if tok is code_tok or abs(tok["y"] - code_tok["y"]) > 46:
            continue
        if abs(tok["x"] - code_tok["x"]) > 460:
            continue
        text = tok["text"].strip()
        if not re.search(r"[\u4e00-\u9fff]", text):
            continue
        if any(w in text for w in _NOISE_WORDS):
            continue
        if any(lb in text for group in _LABELS.values() for lb in group):
            continue
        # 优先更长的中文名（基金联接 A 之类）
        if len(text) > len(best):
            best = text
    return best.strip()


_HEADER_FIELD: dict[str, str] = {
    "代码": "symbol", "证券代码": "symbol", "股票代码": "symbol",
    "名称": "name", "证券名称": "name", "股票名称": "name",
    "标的类别": "instrument_type", "类型": "instrument_type", "类别": "instrument_type",
    "资产大类": "asset_class", "大类": "asset_class",
    "数量/份额": "quantity", "数量": "quantity", "份额": "quantity", "持有数量": "quantity",
    "成本价": "cost_price", "成本": "cost_price",
    "现价": "current_price", "最新价": "current_price", "单位净值": "current_price",
    "市值": "manual_market_value", "参考市值": "manual_market_value",
}


def _parse_table_groups(groups: list[list[dict[str, Any]]]) -> list[dict[str, Any]] | None:
    """表格式截图：按表头列的 x 坐标映射数据行。无表头返回 None。"""
    for idx, line in enumerate(groups):
        texts = [t["text"] for t in line]
        if "代码" not in texts or "名称" not in texts:
            continue
        if not any(any(k in t for k in ("数量", "成本", "份额")) for t in texts):
            continue
        cols: dict[str, float] = {}
        for tok in line:
            for key, field in _HEADER_FIELD.items():
                if tok["text"] == key or (key in tok["text"] and len(tok["text"]) <= 8):
                    cols.setdefault(field, tok["x"])
        if "symbol" not in cols:
            continue

        rows: list[dict[str, Any]] = []
        for data_line in groups[idx + 1:]:
            joined = " | ".join(t["text"] for t in data_line)
            if "信号历史" in joined or ("时间" in joined and "方向" in joined):
                break
            found = None
            for tok in data_line:
                found = _find_code([tok])
                if found:
                    break
            if not found:
                continue
            symbol, code_tok = found
            raw: dict[str, str] = {}
            for tok in data_line:
                if tok is code_tok:
                    continue
                field, cx = min(cols.items(), key=lambda kv: abs(kv[1] - tok["x"]))
                if abs(tok["x"] - cx) > 110 or field in raw:
                    continue
                raw[field] = tok["text"]

            name = str(raw.get("name") or "").strip()
            hint_type = str(raw.get("instrument_type") or "").strip()
            hint_class = str(raw.get("asset_class") or "").strip()
            guessed = guess_holding(symbol, name, hint_type, hint_class)
            qty = _num(raw.get("quantity") or "") or 0.0
            rows.append({
                "row": len(rows) + 1,
                "symbol": guessed["symbol"],
                "raw_symbol": symbol,
                "name": name,
                "quantity": qty,
                "cost_price": _num(raw.get("cost_price") or "") or 0.0,
                "current_price": _num(raw.get("current_price") or "") or 0.0,
                "manual_market_value": _num(raw.get("manual_market_value") or "") or 0.0,
                "instrument_type": guessed["instrument_type"],
                "asset_class": guessed["asset_class"],
                "currency": guessed["currency"],
                "note": "图片识别，请逐项核对",
                "guessed_type": not bool(hint_type),
                "guessed_class": not bool(hint_class),
            })
        return rows
    return None


def parse_ocr_tokens(result: list[Any]) -> dict[str, Any]:
    """把 RapidOCR 原始结果解析成导入预览行。不依赖模型，便于单测。"""
    tokens = _tokenize(result)
    if not tokens:
        return {"rows": [], "raw_text": "", "warnings": ["图片中没有识别到文字"]}

    groups = _lines(tokens)
    raw_text = "\n".join("\t".join(t["text"] for t in line) for line in groups)

    table_rows = _parse_table_groups(groups)
    if table_rows:
        return {
            "rows": table_rows,
            "raw_text": raw_text,
            "warnings": ["图片识别仅供录入，请逐项核对数量 / 成本价 / 类别后确认导入"],
        }

    # 每条持仓的 token 窗口：代码上一行（券商 App 常把名称放上面）到下一处代码之前
    code_lines: list[tuple[int, str, dict[str, Any]]] = []
    for idx, line in enumerate(groups):
        found = None
        for tok in line:
            found = _find_code([tok])
            if found:
                break
        if found:
            code_sym, code_tok = found
            code_lines.append((idx, code_sym, code_tok))

    if not code_lines:
        return {
            "rows": [],
            "raw_text": raw_text,
            "warnings": ["没有识别到 6 位证券代码，请把识别文本复制到「导入持仓」手工整理"],
        }

    warnings: list[str] = []
    rows: list[dict[str, Any]] = []
    for pos, (line_idx, symbol, code_tok) in enumerate(code_lines):
        next_idx = code_lines[pos + 1][0] if pos + 1 < len(code_lines) else len(groups)
        window: list[dict[str, Any]] = []
        for li in range(max(0, line_idx - 1), min(next_idx, line_idx + 5)):
            window.extend(groups[li])

        name = _name_near(window, code_tok)
        qty = _field_from_label(window, _LABELS["quantity"])
        cost = _field_from_label(window, _LABELS["cost_price"])
        price = _field_from_label(window, _LABELS["current_price"])
        mv = _field_from_label(window, _LABELS["manual_market_value"])

        # 没有标签时：同行数字兜底，按数量 > 成本 > 现价 的顺序猜测
        plain = [t for t in groups[line_idx] if t is not code_tok and _num(t["text"]) is not None]
        if qty is None and plain:
            qty = {"value": _num(plain[0]["text"]), "token": plain[0]}
        if cost is None and len(plain) > 1:
            cost = {"value": _num(plain[1]["text"]), "token": plain[1]}
        if price is None and len(plain) > 2:
            price = {"value": _num(plain[2]["text"]), "token": plain[2]}

        quantity = qty["value"] if qty and qty["value"] and qty["value"] > 0 else 0.0
        if quantity <= 0:
            warnings.append(f"{symbol} 未识别到数量，请在预览表补填")
        guessed = guess_holding(symbol, name, "", "")

        rows.append({
            "row": len(rows) + 1,
            "symbol": guessed["symbol"],
            "raw_symbol": symbol,
            "name": name,
            "quantity": quantity,
            "cost_price": (cost or {}).get("value") or 0.0,
            "current_price": (price or {}).get("value") or 0.0,
            "manual_market_value": (mv or {}).get("value") or 0.0,
            "instrument_type": guessed["instrument_type"],
            "asset_class": guessed["asset_class"],
            "currency": guessed["currency"],
            "note": "图片识别，请逐项核对",
            "guessed_type": True,
            "guessed_class": True,
        })

    warnings.insert(0, "图片识别仅供录入，请逐项核对数量 / 成本价 / 类别后确认导入")
    return {"rows": rows, "raw_text": raw_text, "warnings": warnings}


def recognize_image(data: bytes) -> dict[str, Any]:
    """上传图片字节 → 识别结果。OCR 不可用时返回可读错误。"""
    engine = _get_ocr()
    if engine is None:
        return {"rows": [], "raw_text": "", "warnings": [_ocr_error or "OCR 引擎未就绪"]}
    try:
        from PIL import Image  # noqa: F401  # 提前触发解码器检查

        with Image.open(io.BytesIO(data)) as img:
            img.verify()
        result, _ = engine(data)
    except Exception as exc:
        return {"rows": [], "raw_text": "", "warnings": [f"图片识别失败：{exc}"]}
    return parse_ocr_tokens(result)
