import warnings

import akshare as ak

warnings.filterwarnings("ignore")

SAMPLES = [
    ("601166", "兴业银行[优先股+永续债]"),
    ("600036", "招商银行[优先股+永续债]"),
    ("601398", "工商银行[优先股+永续债]"),
    ("600000", "浦发银行[优先股+永续债]"),
    ("601288", "农业银行[优先股+永续债]"),
    ("600519", "贵州茅台[无优先股]"),
    ("000651", "格力电器[无优先股]"),
    ("601088", "中国神华[无优先股]"),
]

for code, name in SAMPLES:
    try:
        df = ak.stock_financial_analysis_indicator(symbol=code)
    except Exception as e:  # noqa: BLE001
        print(f"{code} {name}: ERR {e}")
        continue
    ann = df[df["日期"].astype(str).str.contains("-12-31")].copy()
    print("=" * 74)
    print(f"{code} {name}")
    cols = ["日期", "摊薄每股收益(元)", "加权每股收益(元)", "每股收益_调整后(元)", "扣除非经常性损益后的每股收益(元)"]
    cols = [c for c in cols if c in ann.columns]
    print(ann[cols].tail(4).to_string(index=False))
    tail = ann[cols].tail(3)
    if "摊薄每股收益(元)" in cols and "每股收益_调整后(元)" in cols:
        d = tail["摊薄每股收益(元)"].astype(float)
        a = tail["每股收益_调整后(元)"].astype(float)
        for y, dv, av in zip(tail["日期"], d, a):
            if dv and av == av and dv == dv:
                print(f"   {y}: 调整后/摊薄 = {av / dv:.4f}  (差额 {dv - av:+.4f} 元)")
