import akshare as ak

CODE = "601166"

df = ak.stock_financial_analysis_indicator(symbol=CODE)
print("shape:", df.shape)
cols = df.columns.tolist()
print("n cols:", len(cols))
print("\n=== 列名中含 每股收益 / 净利润 / 股本 / 优先股 ===")
for c in cols:
    if any(k in c for k in ("每股收益", "净利润", "股本", "优先股", "普通股", "其他权益")):
        print("   ", repr(c))

ann = df[df["日期"].astype(str).str.contains("-12-31")].copy()
print("\n=== 年报行数:", len(ann), " 最近 6 年 ===")
show = [c for c in cols if any(k in c for k in ("每股收益", "净利润", "股本", "优先股", "普通股"))]
tail = ann[["日期"] + show].tail(6)
for _, r in tail.iterrows():
    print("-" * 60)
    for c in ["日期"] + show:
        print(f"   {c}: {r[c]}")
