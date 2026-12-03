"""A 股财务指标 TOP 榜统一服务（按报告期）。

五个视角共用一套报告期与展示口径，纯展示榜，不参与 composite_score，
不需要 bump SCORING_VERSION：

- profit       归母净利润（看业绩弹性与周期）—— 东财业绩报表「净利润-净利润」，元 → 亿元
- roe          净资产收益率（看护城河与收息基础）—— 业绩报表「净资产收益率」，%
- ocf          每股经营现金流（看盈利质量与分红能力）—— 业绩报表「每股经营现金流量」，元/股
- gross_margin 销售毛利率（看产品竞争力与定价权）—— 业绩报表「销售毛利率」，%
- debt_ratio   资产负债率最低（看安全边际与风险）—— 东财资产负债表，%，升序

遵循「不改写真实披露值」：只做排序、换算与缺失值剔除，不平滑、不做行业归一。
资产负债率榜按升序（负债率越低越靠前），并在 note 中说明金融行业天然高负债、
极端低值可能是类现金壳公司，需结合行业判断。

`rank_boards_all()` 一次抓取、五个榜单共享同一份财报数据，避免前端并发请求
重复拉取 yjbb / 资产负债表。
"""

from __future__ import annotations

import logging
from typing import Any

import pandas as pd

from app.services import dividend_store
from app.services.fundamental_screen import _fetch_debt_map, _fetch_yjbb, _to_symbol
from app.services.profit_top import report_label, report_options, resolve_report_date
from app.services.roe_quality import filter_roe_candidates
from app.services.valuation import get_valuations

logger = logging.getLogger(__name__)

YI = 100_000_000.0
CODE_COL = "股票代码"
NAME_COL = "股票简称"
INDUSTRY_COL = "所处行业"

METRICS: dict[str, dict[str, Any]] = {
    "profit": {
        "label": "归母净利润",
        "title": "归母净利润榜",
        "perspective": "看业绩弹性与周期",
        "unit": "亿元",
        "value_label": "归母净利润（报告期累计）",
        "column": "净利润-净利润",
        "scale": YI,
        "digits": 2,
        "ascending": False,
        "source": "yjbb",
        "note": "数据来自东财业绩报表，按「净利润-净利润」降序；单位亿元（原值 ÷ 1亿）。",
    },
    "roe": {
        "label": "净资产收益率（ROE）",
        "title": "净资产收益率榜",
        "perspective": "看护城河与收息基础",
        "unit": "%",
        "value_label": "净资产收益率",
        "column": "净资产收益率",
        "scale": 1.0,
        "digits": 2,
        "ascending": False,
        "source": "yjbb",
        "note": (
            "数据来自东财业绩报表「净资产收益率」（报告期累计，%）。已启用「伪股王」质量过滤："
            "扣非净利>0且占净利>80%、连续3年年报加权ROE>15%、经营现金流净额/净利>0.8、"
            "剔除ST且资产负债率<60%（金融豁免）；未披露/不满足者剔除。"
        ),
    },
    "ocf": {
        "label": "每股经营现金流",
        "title": "经营活动现金流榜",
        "perspective": "看盈利质量与分红能力",
        "unit": "元/股",
        "value_label": "每股经营现金流量",
        "column": "每股经营现金流量",
        "scale": 1.0,
        "digits": 2,
        "ascending": False,
        "source": "yjbb",
        "note": "数据来自东财业绩报表「每股经营现金流量」（报告期累计，元/股）。每股口径便于跨股本规模比较，负值代表经营现金净流出。",
    },
    "gross_margin": {
        "label": "销售毛利率",
        "title": "毛利率榜",
        "perspective": "看产品竞争力与定价权",
        "unit": "%",
        "value_label": "销售毛利率",
        "column": "销售毛利率",
        "scale": 1.0,
        "digits": 2,
        "ascending": False,
        "source": "yjbb",
        "note": "数据来自东财业绩报表「销售毛利率」（%）。不同行业商业模式差异大，跨行业比较请谨慎。",
    },
    "debt_ratio": {
        "label": "资产负债率（最低）",
        "title": "资产负债率榜",
        "perspective": "看安全边际与风险",
        "unit": "%",
        "value_label": "资产负债率",
        "column": "",
        "scale": 1.0,
        "digits": 2,
        "ascending": True,
        "source": "zcfz",
        "note": "数据来自东财资产负债表，按资产负债率升序（越低越靠前）。银行/保险等金融企业负债以存款、准备金为主，天然 90% 以上，不适用此视角；极低值可能是类现金壳公司，需结合行业与有息负债判断。",
    },
}

METRIC_ORDER = ["profit", "roe", "ocf", "gross_margin", "debt_ratio"]


def metric_options() -> list[dict[str, str]]:
    return [
        {
            "value": key,
            "label": METRICS[key]["label"],
            "perspective": METRICS[key]["perspective"],
        }
        for key in METRIC_ORDER
    ]


def _clean_industry(value: Any) -> str | None:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None
    text = str(value).strip()
    return text or None


def _bar_ratio(values: pd.Series, ascending: bool) -> pd.Series:
    """把原始值映射到 0~1 的条形长度；升序榜让低负债率显示更长条。"""
    hi = float(values.max())
    if ascending:
        lo = float(values.min())
        span = hi - lo
        return values.map(lambda v: (hi - float(v)) / span if span > 0 else 1.0)
    return values.map(lambda v: float(v) / hi if hi > 0 else 0.0)


def _base_meta(key: str, rd: str, top_n: int) -> dict[str, Any]:
    cfg = METRICS[key]
    return {
        "metric": key,
        "metric_label": cfg["label"],
        "perspective": cfg["perspective"],
        "title": cfg["title"],
        "unit": cfg["unit"],
        "value_label": cfg["value_label"],
        "report_date": rd,
        "report_label": report_label(rd),
        "limit": top_n,
        "report_options": report_options(),
        "metric_options": metric_options(),
        "note": cfg["note"],
    }


def _empty_board(key: str, rd: str, top_n: int, reason: str) -> dict[str, Any]:
    base = _base_meta(key, rd, top_n)
    return {
        **base,
        "items": [],
        "total_count": 0,
        "note": base["note"] + reason,
    }


_ROE_CANDIDATE_MULTIPLIER = 10  # ROE 榜候选池远大于 top_n，过滤按批取数、凑够即停
_ROE_CANDIDATE_MIN = 200


def _compute_board(
    key: str,
    rd: str,
    top_n: int,
    df: pd.DataFrame,
    debt_map: dict[str, float] | None = None,
    candidate_n: int | None = None,
) -> dict[str, Any]:
    """纯计算：从已加载的财报帧构造单个榜单。"""
    cfg = METRICS[key]
    base = _base_meta(key, rd, top_n)
    missing_cols = [c for c in (CODE_COL, NAME_COL) if c not in df.columns]
    if missing_cols:
        raise RuntimeError(f"业绩报表缺少字段：{'、'.join(missing_cols)}")

    frame = pd.DataFrame(
        {
            "code": df[CODE_COL].astype(str).str.strip(),
            "name": df[NAME_COL].astype(str).str.strip(),
            "industry": (
                df[INDUSTRY_COL].map(_clean_industry)
                if INDUSTRY_COL in df.columns
                else None
            ),
        }
    )
    frame = frame[frame["code"] != ""]
    frame["symbol"] = frame["code"].map(_to_symbol)

    if cfg["source"] == "zcfz":
        if not debt_map:
            return _empty_board(key, rd, top_n, " 该报告期资产负债表暂不可用，请稍后重试。")
        frame["value"] = frame["symbol"].map(debt_map)
    else:
        column = cfg["column"]
        if column not in df.columns:
            raise RuntimeError(f"业绩报表缺少字段：{column}")
        frame["value"] = pd.to_numeric(df[column], errors="coerce")

    frame = frame[frame["value"].notna()]
    if frame.empty:
        return {**base, "items": [], "total_count": int(len(df))}

    take = candidate_n if candidate_n is not None else top_n
    frame = frame.sort_values("value", ascending=cfg["ascending"], kind="stable").head(take)

    # ROE 榜在候选阶段做质量过滤，过滤后重新计算条形比例与名次
    filter_summary: dict[str, Any] | None = None
    if key == "roe":
        prelim: list[dict[str, Any]] = []
        for idx, row in frame.iterrows():
            code = str(row["code"]).zfill(6) if str(row["code"]).isdigit() else str(row["code"])
            prelim.append(
                {
                    "_idx": idx,
                    "code": code,
                    "symbol": str(row.get("symbol") or code),
                    "name": str(row["name"]),
                    "industry": _clean_industry(row.get("industry")),
                    "value": round(float(row["value"]) / cfg["scale"], cfg["digits"]),
                    "raw_value": round(float(row["value"]), 4),
                    "report_date": rd,
                }
            )
        kept, filter_summary = filter_roe_candidates(prelim, rd, top_n, debt_map=debt_map)
        values = pd.Series([float(it["raw_value"]) for it in kept]) if kept else pd.Series(dtype=float)
        ratios = _bar_ratio(values, bool(cfg["ascending"])) if not values.empty else pd.Series(dtype=float)
        items: list[dict[str, Any]] = []
        for pos, it in enumerate(kept):
            item = {k: v for k, v in it.items() if k != "_idx"}
            item["rank"] = pos + 1
            item["bar_ratio"] = round(float(ratios.iloc[pos]), 4) if not ratios.empty else 0.0
            items.append(item)
        note = base["note"]
        if filter_summary:
            note += (
                f" 本次从 {filter_summary['candidate_count']} 只候选中保留 "
                f"{filter_summary['kept_count']} 只、剔除 {filter_summary['excluded_count']} 只。"
            )
        return {**base, "items": items, "total_count": int(len(df)), "filter_summary": filter_summary, "note": note}

    ratios = _bar_ratio(frame["value"], bool(cfg["ascending"]))

    items: list[dict[str, Any]] = []
    for rank, (idx, row) in enumerate(frame.iterrows(), start=1):
        code = str(row["code"]).zfill(6) if str(row["code"]).isdigit() else str(row["code"])
        raw = float(row["value"])
        symbol = row.get("symbol")
        items.append(
            {
                "rank": rank,
                "code": code,
                "symbol": str(symbol) if symbol else code,
                "name": str(row["name"]),
                "industry": _clean_industry(row.get("industry")),
                "value": round(raw / cfg["scale"], cfg["digits"]),
                "raw_value": round(raw, 4),
                "bar_ratio": round(float(ratios.loc[idx]), 4),
                "report_date": rd,
            }
        )
    return {**base, "items": items, "total_count": int(len(df))}


def _normalize_limit(limit: int) -> int:
    try:
        return max(1, min(int(limit), 100))
    except (TypeError, ValueError):
        return 20


def _validate_metric(metric: str) -> str:
    key = str(metric or "profit").strip().lower()
    if key not in METRICS:
        raise ValueError(f"未知榜单指标：{metric}；可选 {', '.join(METRIC_ORDER)}")
    return key


def rank_board(
    metric: str = "profit",
    report_date: str | None = None,
    limit: int = 20,
    db: Any = None,
) -> dict[str, Any]:
    """单榜单：兼容旧接口，返回结构与 profit_top 对齐并补充统一字段。"""
    key = _validate_metric(metric)
    top_n = _normalize_limit(limit)
    rd = resolve_report_date(report_date)
    df = _fetch_yjbb(rd)
    if df is None or df.empty:
        return _empty_board(key, rd, top_n, " 该报告期暂无披露数据或抓取失败，请切换其他报告期。")
    # ROE 榜质量过滤也需要负债率（判据 4b）；zcfz 榜自身按负债率排序；
    # profit 榜需回填资产负债率列（纯展示，不参与评分）
    debt_map = (
        _fetch_debt_map(rd)
        if METRICS[key]["source"] in {"zcfz"} or key in {"roe", "profit"}
        else None
    )
    candidate_n = max(top_n * _ROE_CANDIDATE_MULTIPLIER, _ROE_CANDIDATE_MIN) if key == "roe" else None
    board = _compute_board(key, rd, top_n, df, debt_map, candidate_n=candidate_n)
    if key == "profit":
        _enrich_profit_metrics(board.get("items", []), df, debt_map)
    _enrich_quotes({key: board}, db=db)
    return board


def _enrich_quotes(boards: dict[str, dict[str, Any]], db: Any = None) -> None:
    """批量回填最新价、PE 历史百分位（0~100）与静态股息率。

    股息率按「最近完整财年每股分红 ÷ 最新价」现算（静态口径，与静态市盈率
    同类）；不用东财行情的 TTM 股息率。分红档案按财年归集，见 dividend_store。
    缺失留 None 不造假、不回退 TTM。
    """
    symbols: list[str] = []
    seen: set[str] = set()
    for board in boards.values():
        for item in board.get("items", []):
            symbol = str(item.get("symbol") or "")
            if symbol and symbol not in seen:
                seen.add(symbol)
                symbols.append(symbol)
    if not symbols:
        return
    try:
        rows = get_valuations(symbols, db=db, max_symbols=max(len(symbols), 50))
    except Exception as e:
        logger.warning("rank board quote enrich failed: %s", e)
        rows = []
    quotes = {
        str(row.get("symbol")): row
        for row in rows
        if isinstance(row, dict) and row.get("symbol")
    }
    # 静态股息率的数据底座：分红档案按东财财年归集（不是按除权日自然年）。
    # 传 db 读真实库、不走进程缓存，榜单请求量小，避免全局缓存跨库串味。
    try:
        profiles = dividend_store.load_all(db)
    except Exception as e:  # noqa: BLE001 - 展示字段取不到就留空，不回退 TTM
        logger.warning("rank board dividend profile load failed: %s", e)
        profiles = {}
    for board in boards.values():
        for item in board.get("items", []):
            symbol = str(item.get("symbol") or "")
            row = quotes.get(symbol, {})
            price = row.get("price")
            pe_pct = row.get("pe_percentile")
            pb = row.get("pb")
            item["price"] = round(float(price), 2) if price is not None else None
            item["pe_percentile"] = round(float(pe_pct), 1) if pe_pct is not None else None
            item["pb"] = round(float(pb), 2) if pb is not None else None

            prof = profiles.get(symbol, {}) if isinstance(profiles, dict) else {}
            dps = prof.get("dps_latest_fy")
            item["div_fy"] = prof.get("latest_fy")
            if dps is not None and price is not None and float(price) > 0:
                item["dividend_yield"] = round(float(dps) / float(price) * 100, 2)
            else:
                item["dividend_yield"] = None


# 归母净利润榜额外展示的财报字段：全部沿用业绩报表同报告期的原始披露值，
# 不平滑、不归一、不用年报回退，避免与其他榜单口径混用。
_EXTRA_COLUMNS = {
    "roe": "净资产收益率",              # %
    "ocf_per_share": "每股经营现金流量",  # 元/股
    "gross_margin": "销售毛利率",        # %
}


def _enrich_profit_metrics(
    items: list[dict[str, Any]],
    df: pd.DataFrame | None,
    debt_map: dict[str, float] | None,
) -> None:
    """给归母净利润榜每行补齐 ROE / 每股经营现金流 / 毛利率 / 资产负债率。

    股息率由 `_enrich_quotes` 从行情批量回填；这里只处理财报字段。
    缺失一律留 None（前端显示「—」），不插值、不造值。
    """
    lookup: dict[str, dict[str, float | None]] = {}
    if df is not None and not df.empty and CODE_COL in df.columns:
        available = {key: col for key, col in _EXTRA_COLUMNS.items() if col in df.columns}
        for _, raw in df.iterrows():
            code = str(raw.get(CODE_COL) or "").strip()
            if not code or code.lower() == "nan":
                continue
            code = code.zfill(6) if code.isdigit() else code
            vals: dict[str, float | None] = {}
            for key, col in available.items():
                num = pd.to_numeric(raw.get(col), errors="coerce")
                vals[key] = None if num is None or pd.isna(num) else round(float(num), 2)
            lookup[code] = vals

    for item in items:
        code = str(item.get("code") or "").strip()
        code = code.zfill(6) if code.isdigit() else code
        vals = lookup.get(code, {})
        for key in _EXTRA_COLUMNS:
            item[key] = vals.get(key)
        ratio = (debt_map or {}).get(str(item.get("symbol") or ""))
        item["debt_ratio"] = round(float(ratio), 2) if ratio is not None else None


def rank_boards_all(
    report_date: str | None = None,
    limit: int = 20,
    db: Any = None,
) -> dict[str, Any]:
    """一次抓取，同时返回五个榜单，供前端同屏展示。"""
    top_n = _normalize_limit(limit)
    rd = resolve_report_date(report_date)
    df = _fetch_yjbb(rd)
    debt_map: dict[str, float] = {}
    if df is None or df.empty:
        boards = {
            key: _empty_board(key, rd, top_n, " 该报告期暂无披露数据或抓取失败，请切换其他报告期。")
            for key in METRIC_ORDER
        }
    else:
        debt_map = _fetch_debt_map(rd)
        roe_candidates = max(top_n * _ROE_CANDIDATE_MULTIPLIER, _ROE_CANDIDATE_MIN)
        boards = {
            key: _compute_board(
                key, rd, top_n, df, debt_map,
                candidate_n=roe_candidates if key == "roe" else None,
            )
            for key in METRIC_ORDER
        }
    _enrich_profit_metrics(boards.get("profit", {}).get("items", []), df, debt_map)
    _enrich_quotes(boards, db=db)
    return {
        "report_date": rd,
        "report_label": report_label(rd),
        "limit": top_n,
        "report_options": report_options(),
        "metric_options": metric_options(),
        "boards": boards,
    }
