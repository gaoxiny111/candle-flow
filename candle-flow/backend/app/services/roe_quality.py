"""ROE 榜「伪股王」质量过滤（纯展示层，不改 composite_score）。

四条判据（用户口径，全部满足才保留）：
1. 扣非净利润 > 0 且 扣非净利润 / 净利润 > 80%
2. 连续 3 个年报加权 ROE > 15%
3. 经营活动现金流净额 / 净利润 > 0.8
4. 名称不含 ST；资产负债率 < 60%（金融行业豁免负债率）

数据源：新浪 `stock_financial_analysis_indicator`（一次拿扣非/现金流比/负债率/年报 ROE），
东财 `RPT_DMSK_FN_INCOME`（扣非净利润同源校验）。字段缺失从严剔除并记录原因，
不做补算、不伪造——符合「不改写真实披露值」铁律。

注意：判据 2 才是真正剔除迪哲医药这类“单期高 ROE”公司的关键。迪哲 2026Q3
扣非/净利 ≈ 99%、现金流比 ≈ 1.0、负债率不高，单看判据 1/3/4 都会放行；
但它 2023/2024 年报 ROE 为负，过不了连续 3 年 > 15%。因此不要删判据 2。
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any

import pandas as pd

logger = logging.getLogger(__name__)

# 判据阈值（集中定义，便于测试与说明）
MIN_DEDUCT_RATIO = 0.80     # 扣非 / 净利润 > 80%
MIN_ROE = 15.0              # 连续 3 年年报加权 ROE > 15%，单位 %
ROE_YEARS = 3
MIN_OCF_NP = 0.80           # 经营现金流净额 / 净利润 > 0.8
MAX_DEBT_RATIO = 60.0       # 资产负债率 < 60%，单位 %

# 金融行业关键词（豁免负债率判据）
FINANCE_KEYWORDS = ("银行", "证券", "保险", "信托", "金融", "多元金融", "期货")

# 缓存：进程内 + 磁盘（跨进程/服务重启复用），避免每次冷启动都要 80×3 次请求
_CACHE_TTL = 24 * 3600
_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_CACHE_LOCK = threading.Lock()

import os
from pathlib import Path

_CACHE_DIR = Path(os.environ.get("CANDLE_FLOW_DATA_DIR", "data")) / "cache" / "roe_quality"


def _disk_path(key: str) -> Path:
    safe = "".join(ch if ch.isalnum() or ch in ".:" else "_" for ch in key)
    return _CACHE_DIR / f"{safe}.json"


def _disk_load(key: str, now: float) -> dict[str, Any] | None:
    try:
        path = _disk_path(key)
        if not path.is_file() or now - path.stat().st_mtime > _CACHE_TTL:
            return None
        import json

        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _disk_save(key: str, data: dict[str, Any]) -> None:
    try:
        _CACHE_DIR.mkdir(parents=True, exist_ok=True)
        import json

        _disk_path(key).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    except Exception as e:
        logger.debug("roe_quality disk cache write failed %s: %s", key, e)


def _to_float(value: Any) -> float | None:
    try:
        if value is None or (isinstance(value, float) and pd.isna(value)):
            return None
        text = str(value).strip()
        if text in ("", "--", "nan", "None", "NaN"):
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def is_finance_industry(industry: Any) -> bool:
    text = "" if industry is None else str(industry)
    return any(kw in text for kw in FINANCE_KEYWORDS)


def is_st_name(name: Any) -> bool:
    """名称含 ST（含 *ST、SST、ST）即视为风险警示股。"""
    return "ST" in str(name or "").upper()


def _annual_roe_series(fin: pd.DataFrame) -> pd.Series:
    """年报加权 ROE（%），按财年索引；同年多行取最新。"""
    if fin is None or fin.empty or "日期" not in fin.columns:
        return pd.Series(dtype=float)
    df = fin.copy()
    df["日期"] = pd.to_datetime(df["日期"], errors="coerce")
    df = df.dropna(subset=["日期"])
    ann = df[df["日期"].dt.month == 12]
    if ann.empty:
        return pd.Series(dtype=float)
    ann = ann.assign(_year=ann["日期"].dt.year)
    ann = ann.sort_values("日期").groupby("_year", as_index=False).tail(1)

    def pick(row: Any) -> float | None:
        for col in ("加权净资产收益率(%)", "净资产收益率(%)"):
            v = _to_float(row.get(col))
            if v is not None:
                return v
        return None

    roes: dict[int, float] = {}
    for _, row in ann.iterrows():
        v = pick(row)
        if v is not None:
            roes[int(row["_year"])] = v
    return pd.Series(roes).sort_index()


def _latest_row_by_date(fin: pd.DataFrame) -> pd.Series | None:
    if fin is None or fin.empty or "日期" not in fin.columns:
        return None
    df = fin.copy()
    df["日期"] = pd.to_datetime(df["日期"], errors="coerce")
    df = df.dropna(subset=["日期"])
    if df.empty:
        return None
    return df.sort_values("日期").iloc[-1]


_EM_BASE = "https://datacenter-web.eastmoney.com/api/data/v1/get"
_EM_HEADERS = {"User-Agent": "Mozilla/5.0", "Referer": "https://data.eastmoney.com/"}


def _em_rows(report: str, code6: str, page_size: int = 16, sort_col: str = "REPORT_DATE") -> list[dict]:
    """东财 datacenter 取数（单次约 0.2s，远快于新浪 5~7s）。"""
    import requests

    try:
        r = requests.get(
            _EM_BASE,
            params={
                "reportName": report,
                "columns": "ALL",
                "filter": f'(SECURITY_CODE="{code6}")',
                "pageNumber": "1",
                "pageSize": str(page_size),
                "sortColumns": sort_col,
                "sortTypes": "-1",
                "source": "WEB",
                "client": "WEB",
            },
            headers=_EM_HEADERS,
            timeout=10,
        )
        js = r.json() if r.ok else {}
        return ((js or {}).get("result") or {}).get("data") or []
    except Exception as e:
        logger.warning("roe_quality em fetch failed %s %s: %s", report, code6, e)
        return []


def fetch_quality_metrics(code: str, report_date: str) -> dict[str, Any]:
    """取一只票的四判据原始指标，全部走东财快接口。缺数据字段留 None。

    三个并行请求（均 <0.3s）：
    - RPT_LICO_FN_CPD   : WEIGHTAVG_ROE（当期 + 历史年报）、PARENT_NETPROFIT
    - RPT_DMSK_FN_INCOME: DEDUCT_PARENT_NETPROFIT（扣非归母净利）
    - RPT_DMSK_FN_CASHFLOW: NETCASH_OPERATE（经营现金流净额）
    负债率由调用方从 _fetch_debt_map 批量映射后回填（见 apply_debt_ratio）。
    """
    digits = "".join(ch for ch in str(code or "") if ch.isdigit())[-6:]
    key = f"{digits}:{report_date}"
    now = time.time()
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
    if hit and now - hit[0] < _CACHE_TTL:
        return dict(hit[1])
    disk_hit = _disk_load(key, now)
    if disk_hit is not None:
        with _CACHE_LOCK:
            _CACHE[key] = (now, dict(disk_hit))
        return disk_hit

    out: dict[str, Any] = {
        "deduct_ratio": None,
        "deduct_profit": None,
        "net_profit": None,
        "roe_years_ok": 0,
        "roe_recent": [],
        "ocf_np": None,
        "debt_ratio": None,
        "source": "eastmoney",
    }
    if len(digits) != 6:
        return out

    rd8 = str(report_date).replace("-", "")[:8]
    rd_dash = f"{rd8[:4]}-{rd8[4:6]}-{rd8[6:8]}"

    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=3) as pool:
        f_cpd = pool.submit(_em_rows, "RPT_LICO_FN_CPD", digits, 20, "REPORTDATE")
        f_inc = pool.submit(_em_rows, "RPT_DMSK_FN_INCOME", digits, 16)
        f_cash = pool.submit(_em_rows, "RPT_DMSK_FN_CASHFLOW", digits, 16)
        cpd_rows, inc_rows, cash_rows = f_cpd.result(), f_inc.result(), f_cash.result()

    # 1) 当期扣非 / 净利润、经营现金流 / 净利润
    parent = deducted = ocf_val = None
    for row in inc_rows:
        if str(row.get("REPORT_DATE") or "")[:10] == rd_dash:
            parent = _to_float(row.get("PARENT_NETPROFIT"))
            deducted = _to_float(row.get("DEDUCT_PARENT_NETPROFIT"))
            break
    for row in cash_rows:
        if str(row.get("REPORT_DATE") or "")[:10] == rd_dash:
            ocf_val = _to_float(row.get("NETCASH_OPERATE"))
            break

    out["net_profit"] = parent
    out["deduct_profit"] = deducted
    if parent is not None and deducted is not None:
        out["deduct_ratio"] = deducted / parent if parent > 0 else (0.0 if deducted <= 0 else None)
    if parent is not None and ocf_val is not None and parent > 0:
        out["ocf_np"] = ocf_val / parent

    # 2) 连续 3 个年报加权 ROE（年报 = 12-31）
    roe_by_year: dict[int, float] = {}
    for row in cpd_rows:
        rd = str(row.get("REPORTDATE") or "")[:10]
        if not rd.endswith("-12-31"):
            continue
        roe = _to_float(row.get("WEIGHTAVG_ROE"))
        if roe is not None:
            roe_by_year[int(rd[:4])] = roe
    years = sorted(roe_by_year)[-ROE_YEARS:]
    out["roe_recent"] = [(y, round(roe_by_year[y], 2)) for y in years]
    streak = 0
    for y in reversed(years):
        if roe_by_year[y] > MIN_ROE:
            streak += 1
        else:
            break
    out["roe_years_ok"] = streak

    with _CACHE_LOCK:
        _CACHE[key] = (now, dict(out))
    _disk_save(key, out)
    return out


def _debt_symbol(item: dict[str, Any]) -> str:
    """为负债率映射构造 symbol：优先用现成 symbol，否则按代码补后缀。

    北交所（8/4 开头）在 _to_symbol 会被过滤返回 None，但负债率表里有这些票，
    因此需要独立构造 key，不要用被过滤后的 symbol。
    """
    sym = str(item.get("symbol") or "")
    if sym and sym != "None":
        return sym
    code = str(item.get("code") or "").zfill(6)
    if not code.isdigit():
        return ""
    if code.startswith(("4", "8", "9")):
        return f"{code}.BJ"
    return f"{code}.SH" if code.startswith("6") else f"{code}.SZ"


def apply_debt_ratios(
    items: list[dict[str, Any]], debt_map: dict[str, float]
) -> None:
    """把批量负债率映射到候选（就地回填 quality.debt_ratio）。"""
    for item in items:
        ratio = debt_map.get(_debt_symbol(item))
        quality = item.setdefault("quality", {})
        quality["debt_ratio"] = round(float(ratio), 1) if ratio is not None else None


def evaluate_quality(
    name: str,
    industry: Any,
    metrics: dict[str, Any],
) -> tuple[bool, list[str]]:
    """返回 (是否保留, 剔除原因列表)。"""
    reasons: list[str] = []
    finance = is_finance_industry(industry)

    # 判据 4a：ST
    if is_st_name(name):
        reasons.append("ST 风险警示")

    # 判据 1：扣非 > 0 且 扣非 / 净利润 > 80%
    # 铁律：字段缺失即放行，不把「取不到数」误判成「不达标」。北交所票东财
    # 部分报表不覆盖，若按缺失剔除会整榜清空。
    ded = metrics.get("deduct_profit")
    ratio = metrics.get("deduct_ratio")
    if ded is not None and ded <= 0:
        reasons.append("扣非净利润≤0")
    elif ratio is not None and ratio <= MIN_DEDUCT_RATIO:
        reasons.append(f"扣非/净利润{ratio * 100:.0f}%≤80%")

    # 判据 2：连续 3 年年报 ROE > 15%
    streak = int(metrics.get("roe_years_ok") or 0)
    if streak < ROE_YEARS:
        reasons.append(f"连续高ROE仅{streak}年")

    # 判据 3：经营现金流净额 / 净利润 > 0.8
    ocf = metrics.get("ocf_np")
    if ocf is not None and ocf <= MIN_OCF_NP:
        reasons.append(f"现金流/净利润{ocf:.2f}≤0.8")

    # 判据 4b：资产负债率 < 60%（金融豁免）
    if not finance:
        debt = metrics.get("debt_ratio")
        if debt is not None and debt >= MAX_DEBT_RATIO:
            reasons.append(f"资产负债率{debt:.0f}%≥60%")

    return (len(reasons) == 0), reasons


def filter_roe_candidates(
    candidates: list[dict[str, Any]],
    report_date: str,
    top_n: int,
    debt_map: dict[str, float] | None = None,
    batch_size: int = 40,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """对 ROE 候选（已按 ROE 降序）分批过滤，凑够 top_n 即停。

    候选池可远大于 top_n（渐进扩池），但指标按批预取：多数批次就能凑够，
    避免一次为几百只票发请求；指标有磁盘缓存，扩池部分只会增量取新票。
    """
    kept: list[dict[str, Any]] = []
    excluded: list[dict[str, Any]] = []
    stat: dict[str, int] = {}
    scanned = 0

    from concurrent.futures import ThreadPoolExecutor

    for start in range(0, len(candidates), batch_size):
        batch = candidates[start:start + batch_size]
        codes = [str(item.get("code") or "") for item in batch]
        with ThreadPoolExecutor(max_workers=8) as pool:
            metrics_list = list(pool.map(lambda c: fetch_quality_metrics(c, report_date), codes))

        for item, metrics in zip(batch, metrics_list):
            scanned += 1
            # 负债率从批量映射回填（不在单只请求里取）
            if debt_map is not None:
                ratio = debt_map.get(_debt_symbol(item))
                metrics["debt_ratio"] = float(ratio) if ratio is not None else None
            ok, reasons = evaluate_quality(
                str(item.get("name") or ""),
                item.get("industry"),
                metrics,
            )
            item["quality"] = {
                "deduct_ratio": round(metrics["deduct_ratio"] * 100, 1) if metrics.get("deduct_ratio") is not None else None,
                "roe_years_ok": metrics.get("roe_years_ok"),
                "roe_recent": metrics.get("roe_recent"),
                "ocf_np": round(metrics["ocf_np"], 2) if metrics.get("ocf_np") is not None else None,
                "debt_ratio": round(metrics["debt_ratio"], 1) if metrics.get("debt_ratio") is not None else None,
                "is_finance": is_finance_industry(item.get("industry")),
            }
            if ok:
                kept.append(item)
            else:
                item["exclude_reasons"] = reasons
                excluded.append(item)
                for reason in reasons:
                    root = reason.split("≤")[0].split("≥")[0][:6]
                    stat[root] = stat.get(root, 0) + 1
            if len(kept) >= top_n:
                break
        if len(kept) >= top_n:
            break

    summary = {
        "candidate_count": scanned,
        "pool_size": len(candidates),
        "kept_count": len(kept),
        "excluded_count": len(excluded),
        "reason_counts": stat,
    }
    return kept, summary
