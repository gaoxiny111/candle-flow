import sys

sys.path.insert(0, "/opt/candle-flow/backend")

from app.services import high_dividend as hd  # noqa: E402

WATCH = {
    "600941": "中国移动",
    "601088": "中国神华",
    "600519": "贵州茅台",
    "600938": "中国海油",
    "601166": "兴业银行",
    "601818": "光大银行",
}

df, _note = hd._resolve_universe_df("large_cap", None)
idx = {str(r["code"]): r for _, r in df.iterrows()}

KEYS = (
    "avg_div_yield_3y",
    "last_year_yield",
    "consecutive_div_years",
    "last_year_div",
    "payout_ratio",
    "payout_soft",
    "roe",
    "roe_avg_3y",
    "ocf_to_np",
)

for code, nm in WATCH.items():
    row = idx.get(code)
    price = hd._to_float(row.get("price")) if row is not None else None
    m = hd._calc_div_metrics(code, float(price or 0.0))
    print("=" * 72)
    print(f"{code} {nm}  price={price}  data_ok={m.get('data_ok')} note={m.get('data_note')}")
    merged = dict(m)
    if row is not None:
        merged["pe_ttm"] = hd._to_float(row.get("pe_ttm"))
        merged["pb"] = hd._to_float(row.get("pb"))
        merged["market_cap"] = hd._to_float(row.get("market_cap"))
        merged["name"] = row.get("name")
        merged["code"] = code
    for k in KEYS:
        print(f"    {k} = {merged.get(k)}")
    print(f"    PE={merged.get('pe_ttm')} PB={merged.get('pb')} 市值={(merged.get('market_cap') or 0) / 1e8:.0f}亿")
    print(f"    >>> 当前口径 fail_reasons = {hd._fail_reasons(merged)}")
