import sys

sys.path.insert(0, "/opt/candle-flow/backend")

from app.services import high_dividend as hd  # noqa: E402

df, note = hd._resolve_universe_df("large_cap", None)
print("池规模:", len(df), "|", note)
print("列:", df.columns.tolist())

WATCH = {
    "600941": "中国移动",
    "601088": "中国神华",
    "600519": "贵州茅台",
    "600938": "中国海油",
    "601166": "兴业银行",
    "601818": "光大银行",
    "601398": "工商银行",
    "600036": "招商银行",
}

print("\n=== 点名标的当前行情面 ===")
for code, nm in WATCH.items():
    r = df[df["code"].astype(str) == code]
    if r.empty:
        print(f"{code} {nm}: 不在 large_cap 池中")
        continue
    row = r.iloc[0]
    pe = hd._to_float(row.get("pe_ttm"))
    pb = hd._to_float(row.get("pb"))
    cap = hd._to_float(row.get("market_cap"))
    print(
        f"{code} {row.get('name')}: PE={pe} PB={pb} "
        f"市值={(cap or 0) / 1e8:.0f}亿 | 现口径PE≤15∧PB≤1.5 -> {hd._passes_hard_pe_pb(pe, pb)}"
    )

print("\n=== 阈值放宽对「深扫规模」的影响（性能成本）===")
rows = []
for _, r in df.iterrows():
    rows.append((hd._to_float(r.get("pe_ttm")), hd._to_float(r.get("pb"))))

combos = [
    (15.0, 1.5, "现状"),
    (20.0, 1.5, "仅放 PE"),
    (20.0, 3.0, "放 PE + PB→3"),
    (20.0, None, "放 PE + 去掉 PB"),
    (25.0, 3.0, "PE→25 + PB→3"),
    (999.0, None, "全放开（对照）"),
]
for pe_m, pb_m, label in combos:
    n = 0
    for pe, pb in rows:
        if pe is None or pe <= 0 or pe > pe_m:
            continue
        if pb_m is not None and (pb is None or pb <= 0 or pb > pb_m):
            continue
        n += 1
    print(f"{label:<18} PE<={pe_m:g} PB<={pb_m if pb_m else '∞'} -> 深扫 {n} 只（占池 {n / len(df) * 100:.1f}%，@16并发≈{n * 2 / 16 * 1.2 / 60:.1f} 分钟）")
