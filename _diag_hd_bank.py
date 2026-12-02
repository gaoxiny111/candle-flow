"""诊断高股息筛选中的银行股：

A. 探测数据源是否提供不良贷款率 / 拨备覆盖率 / 资本充足率
   （直接看 akshare stock_financial_analysis_indicator 的列名）
B. 实测 A 股主板银行股当前卡在哪些条件（走真实 _calc_div_metrics）
"""

from __future__ import annotations

import os
import sys

BACKEND = os.path.abspath(os.path.join("candle-flow", "backend"))
os.chdir(BACKEND)  # DB 走相对路径
sys.path.insert(0, BACKEND)

import akshare as ak  # noqa: E402
import pandas as pd  # noqa: E402

from app.services import high_dividend as hd  # noqa: E402

pd.set_option("display.width", 200)

# ── A. 列名探测：银行专项风控指标是否存在 ──────────────────────────────
print("=" * 78)
print("A. 数据源列名探测（601398 工商银行）")
print("=" * 78)
try:
    fin = ak.stock_financial_analysis_indicator(symbol="601398")
    cols = list(fin.columns)
    print(f"列数：{len(cols)}")
    for c in cols:
        print("   ", c)
    print("\n搜索结果：")
    for kw in ("不良", "拨备", "充足", "覆盖", "逾期", "资产质量", "净息差", "存贷"):
        hits = [c for c in cols if kw in str(c)]
        print(f"  {kw:6s} -> {hits if hits else '无'}")
except Exception as e:  # noqa: BLE001
    print("财务指标接口失败：", e)

# ── B. 银行股卡点实测 ────────────────────────────────────────────────
BANKS = [
    ("601398", "工商银行"), ("601939", "建设银行"), ("601288", "农业银行"),
    ("601988", "中国银行"), ("600036", "招商银行"), ("601166", "兴业银行"),
    ("601328", "交通银行"), ("600000", "浦发银行"), ("600016", "民生银行"),
    ("601998", "中信银行"), ("601818", "光大银行"), ("600015", "华夏银行"),
    ("601169", "北京银行"), ("601229", "上海银行"), ("600919", "江苏银行"),
    ("601009", "南京银行"), ("600926", "杭州银行"), ("601838", "成都银行"),
    ("601077", "渝农商行"), ("601658", "邮储银行"),
]

print("\n" + "=" * 78)
print("B. 银行股卡点实测（新浪分红 + 财务指标）")
print("=" * 78)

spot = hd._fetch_spot()
price_map = dict(zip(spot["code"].astype(str), spot["price"]))
pe_map = dict(zip(spot["code"].astype(str), spot["pe_ttm"]))
pb_map = dict(zip(spot["code"].astype(str), spot["pb"]))
cap_map = dict(zip(spot["code"].astype(str), spot["market_cap"]))
print(f"行情池 {len(spot)} 只\n")

rows = []
for code, name in BANKS:
    price = price_map.get(code)
    if price is None:
        print(f"{code} {name}: 行情池无此代码（已剔ST/非主板？）")
        continue
    m = hd._calc_div_metrics(code, float(price))
    row = dict(m)
    row["code"] = code
    row["name"] = name
    row["price"] = float(price)
    row["pe_ttm"] = pe_map.get(code)
    row["pb"] = pb_map.get(code)
    row["market_cap"] = cap_map.get(code)
    fa = hd._tier_fail_reasons(row, hd.TIER_A)
    fb = hd._tier_fail_reasons(row, hd.TIER_B)
    tier, near, fails = hd._evaluate_tiers(row)
    rows.append((code, name, row, fa, fb, tier, fails))

hdr = f"{'代码':<8}{'名称':<10}{'均息3y':>7}{'近1年息':>8}{'连续':>5}{'支付率':>8}{'ROE':>7}{'ROE3y':>7}{'OCF/NP':>8}{'市值亿':>8}  命中"
print(hdr)
print("-" * 110)
for code, name, r, fa, fb, tier, fails in rows:
    def f(v, fmt="{:.2f}"):
        return "-" if v is None else fmt.format(v)
    print(
        f"{code:<8}{name:<10}{f(r.get('avg_div_yield_3y')):>7}{f(r.get('last_year_yield')):>8}"
        f"{str(r.get('consecutive_div_years') or '-'):>5}{f(r.get('payout_ratio')):>8}"
        f"{f(r.get('roe')):>7}{f(r.get('roe_avg_3y')):>7}{f(r.get('ocf_to_np')):>8}"
        f"{f((r.get('market_cap') or 0) / 1e8, '{:.0f}'):>8}  {tier or '未命中(' + str(fails) + ')'}"
    )

print("\n" + "-" * 110)
print("逐票缺失条件：")
for code, name, r, fa, fb, tier, fails in rows:
    print(f"  {code} {name:<8} 距①档差: {fa if fa else '无(命中①)'}")
    print(f"  {'':<13} 距②档差: {fb if fb else '无(命中②)'}")

# 汇总：每条条件挡住多少只银行
print("\n" + "=" * 78)
print("C. 各条件对银行股的拦截计数（①档口径）")
print("=" * 78)
from collections import Counter  # noqa: E402

ca, cb = Counter(), Counter()
for code, name, r, fa, fb, tier, fails in rows:
    for x in fa:
        ca[x] += 1
    for x in fb:
        cb[x] += 1
print(f"①档（样本 {len(rows)} 只）：")
for k, v in ca.most_common():
    print(f"   {v:>3} 只  {k}")
print(f"②档：")
for k, v in cb.most_common():
    print(f"   {v:>3} 只  {k}")
