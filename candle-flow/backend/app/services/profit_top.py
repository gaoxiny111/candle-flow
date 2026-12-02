"""A股归母净利润 TOP 榜（按报告期）。

数据源复用东财业绩报表 `stock_yjbb_em`（`fundamental_screen._fetch_yjbb` 已有内存 +
磁盘缓存），取列「净利润-净利润」（单位：元，报告期累计值），展示时换算为亿元。
纯展示榜，不参与 composite_score，不需要 bump SCORING_VERSION。
"""

from __future__ import annotations

import logging
from datetime import date
from typing import Any

import pandas as pd

from app.services.fundamental_screen import _fetch_yjbb, _to_symbol, recent_quarter_ends

logger = logging.getLogger(__name__)

PROFIT_COL = "净利润-净利润"
CODE_COL = "股票代码"
NAME_COL = "股票简称"
INDUSTRY_COL = "所处行业"
YI = 100_000_000.0


def report_options(n: int = 8, today: date | None = None) -> list[dict[str, str]]:
    """最近 n 个季度末，带中文报告期标签。"""
    out: list[dict[str, str]] = []
    for value in recent_quarter_ends(n, today=today)[:n]:
        year, month = value[:4], value[4:6]
        label = {
            "03": f"{year}一季报",
            "06": f"{year}中报",
            "09": f"{year}三季报",
            "12": f"{year}年报",
        }.get(month, value)
        out.append({"value": value, "label": label})
    return out


def report_label(report_date: str) -> str:
    for opt in report_options(12):
        if opt["value"] == report_date:
            return opt["label"]
    return report_date


def resolve_report_date(report_date: str | None, today: date | None = None) -> str:
    s = str(report_date or "").strip().replace("-", "").replace("/", "")
    if not s:
        opts = report_options(1, today=today)
        return opts[0]["value"] if opts else recent_quarter_ends(1, today=today)[0]
    if len(s) != 8 or not s.isdigit():
        raise ValueError("报告期格式应为 YYYYMMDD，例如 20260930")
    if s not in {o["value"] for o in report_options(12, today=today)}:
        raise ValueError("报告期不在最近三年的可选范围内")
    return s


def profit_top(report_date: str | None = None, limit: int = 20) -> dict[str, Any]:
    """按归母净利润降序取 TOP N；单位亿元，保留原始元值便于复核。"""
    try:
        top_n = max(1, min(int(limit), 100))
    except (TypeError, ValueError):
        top_n = 20
    rd = resolve_report_date(report_date)
    label = report_label(rd)
    df = _fetch_yjbb(rd)
    base: dict[str, Any] = {
        "report_date": rd,
        "report_label": label,
        "unit": "亿元",
        "metric": "归母净利润（报告期累计）",
        "limit": top_n,
        "report_options": report_options(),
        "note": "数据来自东财业绩报表，按「净利润-净利润」降序；单位亿元（原值 ÷ 1亿）。",
    }
    if df is None or df.empty:
        return {
            **base,
            "items": [],
            "total_count": 0,
            "note": base["note"] + " 该报告期暂无披露数据或抓取失败，请切换其他报告期。",
        }
    missing = [c for c in (PROFIT_COL, CODE_COL, NAME_COL) if c not in df.columns]
    if missing:
        raise RuntimeError(f"业绩报表缺少字段：{'、'.join(missing)}")

    work = pd.DataFrame(
        {
            "code": df[CODE_COL].astype(str).str.strip(),
            "name": df[NAME_COL].astype(str).str.strip(),
            "industry": (
                df[INDUSTRY_COL].astype(str).str.strip() if INDUSTRY_COL in df.columns else ""
            ),
            "profit_yuan": pd.to_numeric(df[PROFIT_COL], errors="coerce"),
        }
    )
    work = work[work["profit_yuan"].notna() & (work["code"] != "")]
    work = work.sort_values("profit_yuan", ascending=False, kind="stable").head(top_n)

    items: list[dict[str, Any]] = []
    for rank, (_, row) in enumerate(work.iterrows(), start=1):
        code = str(row["code"]).zfill(6) if str(row["code"]).isdigit() else str(row["code"])
        yuan = float(row["profit_yuan"])
        items.append(
            {
                "rank": rank,
                "code": code,
                "symbol": _to_symbol(code) or code,
                "name": str(row["name"]),
                "industry": str(row["industry"]) or None,
                "profit_yuan": round(yuan, 2),
                "profit_yi": round(yuan / YI, 2),
                "report_date": rd,
            }
        )
    return {**base, "items": items, "total_count": int(len(df))}
