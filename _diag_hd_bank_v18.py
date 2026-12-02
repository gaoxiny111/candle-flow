"""v18 新口径下银行股判定实测（东财财年归集 + 银行近3年均息 3.5%）。

注意：本地 factor_snapshots 为空 → 行情回退路径的 PE/PB/市值 为 NaN。
脚本对银行股填占位估值（PE/PB/市值），以隔离「本地缺因子库」这一点，
实测重点放在本次改动的目标上：分红口径与银行均息门槛。
"""

from __future__ import annotations

import os
import sys

BACKEND = os.path.abspath(os.path.join("candle-flow", "backend"))
os.chdir(BACKEND)
sys.path.insert(0, BACKEND)

import pandas as pd  # noqa: E402

from app.services import high_dividend as hd  # noqa: E402

BANKS = [
    ("601398", "工商银行"), ("601939", "建设银行"), ("601288", "农业银行"),
    ("601988", "中国银行"), ("600036", "招商银行"), ("601166", "兴业银行"),
    ("601328", "交通银行"), ("600000", "浦发银行"), ("600016", "民生银行"),
    ("601998", "中信银行"), ("601818", "光大银行"), ("600015", "华夏银行"),
    ("601169", "北京银行"), ("601229", "上海银行"), ("600919", "江苏银行"),
    ("601009", "南京银行"), ("600926", "杭州银行"), ("601838", "成都银行"),
    ("601077", "渝农商行"), ("601658", "邮储银行"),
]

spot = hd._fetch_spot()
price_map = dict(zip(spot["code"].astype(str), spot["price"]))
print(f"行情池 {len(spot)} 只（本地 PE/PB/市值为 NaN，银行股按占位估值参与判定）\n")

rows = []
for code, name in BANKS:
    price = price_map.get(code)
    if price is None:
        print(f"{code} {name}: 行情池无此代码")
        continue
    m = hd._calc_div_metrics(code, float(price))
    row = dict(m)
    row.update({
        "code": code, "name": name, "price": float(price),
        # 占位估值：银行普遍 PE 5~8 / PB 0.4~0.9 / 市值 ≫200亿（均满足档①前置）
        "pe_ttm": 6.5, "pb": 0.7, "market_cap": 300e8,
    })
    tier, near, fails = hd._evaluate_tiers(row)
    rows.append((code, name, row, tier, fails))

hdr = (f"{'代码':<8}{'名称':<10}{'现价':>7}{'均息':>7}{'近1年':>7}{'连续':>5}"
       f"{'支付率':>8}{'EPS末':>7}{'ROE':>7}{'ROE3y':>7}{'OCF/NP':>8}  判定")
print(hdr)
print("-" * 112)
for code, name, r, tier, fails in rows:
    def f(v, fmt="{:.2f}"):
        return "-" if v is None else fmt.format(v)
    mark = f"命中①档" if tier else "未命中"
    print(
        f"{code:<8}{name:<10}{f(r.get('price')):>7}{f(r.get('avg_div_yield_3y')):>7}"
        f"{f(r.get('last_year_yield')):>7}{str(r.get('consecutive_div_years')):>5}"
        f"{f(r.get('payout_ratio')):>8}{f(r.get('last_year_div'), '{:.4f}'):>7}"
        f"{f(r.get('roe')):>7}{f(r.get('roe_avg_3y')):>7}{f(r.get('ocf_to_np')):>8}  {mark}"
    )

print("\n逐票缺失条件：")
for code, name, r, tier, fails in rows:
    print(f"  {code} {name:<8} {'✓ 命中' if tier else '✗ ' + ' · '.join(fails)}")

hit = [n for _, n, _, t, _ in rows if t]
print(f"\n命中 {len(hit)}/{len(rows)} 只：{'、'.join(hit)}")

print("\n未命中原因分布：")
from collections import Counter  # noqa: E402

c = Counter()
for _, _, _, t, fails in rows:
    if not t:
        for x in fails:
            c[x] += 1
for k, v in c.most_common():
    print(f"  {v:>2} 只  {k}")

print("\n银行判定自证（_is_bank_row）：", hd._is_bank_row({"name": "建设银行"}),
      hd._is_bank_row({"name": "渝农商行"}), hd._is_bank_row({"name": "张家港行"}),
      hd._is_bank_row({"name": "中国神华"}))
print("thresholds.bank_avg_div_yield_3y_min =", hd._thresholds()["bank_avg_div_yield_3y_min"])
