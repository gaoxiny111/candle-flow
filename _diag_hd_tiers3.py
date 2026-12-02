"""v19 三档口径实测（②版：真实估值）。

本地 factor_snapshots 为空、东财 push2 被拦 → 用**新浪财报指标**的年报
「每股净资产_调整前」与「摊薄每股收益」配合现价反算 PB 与静态 PE，
从而真实验证③档最关键的那条：**PB≤1.0**（比①档 PB≤1.5 更严）。

口径说明（输出里也标注）：
  PB = 现价 ÷ 最近年报每股净资产（年报口径，非 MRQ → 银行 PB 会略偏高约 3~5%）
  PE = 现价 ÷ 最近年报摊薄 EPS（静态 PE）
  市值 = 占位 5000 亿（所有 20 只银行均 ≫200 亿，不影响③档判定）
"""
from __future__ import annotations

import os
import sys

BACKEND = os.path.abspath(os.path.join("candle-flow", "backend"))
os.chdir(BACKEND)
sys.path.insert(0, BACKEND)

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
OTHERS = [
    ("600282", "南钢股份"), ("600873", "梅花生物"), ("600741", "华域汽车"),
    ("600519", "贵州茅台"), ("601088", "中国神华"),
]


def _num(v):
    try:
        f = float(v)
        return None if f != f or f <= 0 else f
    except (TypeError, ValueError):
        return None


def _annual_valuation(code: str) -> tuple[float | None, float | None]:
    """返回 (最近年报每股净资产, 最近年报摊薄 EPS)。"""
    import akshare as ak

    try:
        df = ak.stock_financial_analysis_indicator(symbol=code)
    except Exception:  # noqa: BLE001
        return None, None
    if df is None or df.empty or "日期" not in df.columns:
        return None, None
    ann = df[df["日期"].astype(str).str.contains("-12-31", na=False)]
    if ann.empty:
        return None, None
    row = ann.loc[ann["日期"].idxmax()]
    return _num(row.get("每股净资产_调整前(元)")), _num(row.get("摊薄每股收益(元)"))


spot = hd._fetch_spot()
price_map = dict(zip(spot["code"].astype(str), spot["price"]))
print(f"行情池 {len(spot)} 只；估值 = 现价 ÷ 新浪年报 BPS/EPS\n")

rows = []
for code, name in BANKS + OTHERS:
    price = price_map.get(code)
    if price is None:
        print(f"{code} {name}: 行情池无此代码")
        continue
    price = float(price)
    bps, eps = _annual_valuation(code)
    pb = (price / bps) if bps else None
    pe = (price / eps) if eps else None
    m = hd._calc_div_metrics(code, price)
    row = dict(m)
    row.update({
        "code": code,
        "name": name,
        "price": price,
        # 真实反算：PE 静态 / PB 年报口径
        "pe_ttm": pe,
        "pb": pb,
        "market_cap": 5000e8,  # 占位（银行均 ≫200 亿，不影响③档）
    })
    tier, near, fails = hd._evaluate_tiers(row)
    rows.append((code, name, row, tier, near, fails, pb, pe))


def f(v, fmt="{:.2f}"):
    return "-" if v is None else fmt.format(v)


print(f"{'代码':<8}{'名称':<10}{'现价':>7}{'BPS':>7}{'PB':>6}{'PE':>6}"
      f"{'均息':>6}{'近1年':>7}{'支付率':>7}{'ROE3y':>7}{'OCF/NP':>8}  档位")
print("-" * 106)
for code, name, r, tier, near, fails, pb, pe in rows:
    mark = f"命中{tier}" if tier else f"未命中(近{near})"
    print(
        f"{code:<8}{name:<10}{f(r.get('price')):>7}{f(r.get('price') / pb if pb else None):>7}"
        f"{f(pb):>6}{f(pe):>6}{f(r.get('avg_div_yield_3y')):>6}"
        f"{f(r.get('last_year_yield')):>7}{f(r.get('payout_ratio')):>7}"
        f"{f(r.get('roe_avg_3y')):>7}{f(r.get('ocf_to_np')):>8}  {mark}"
    )

bank_codes = dict(BANKS)
print("\n【银行】逐票缺失条件：")
for code, name, r, tier, near, fails, pb, pe in rows:
    if code in bank_codes:
        print(f"  {code} {name:<8} PB={f(pb, '{:.3f}')} "
              f"{'✓ 命中③档' if tier else '✗ ' + ' · '.join(fails)}")

hit = [n for c, n, _, t, _, _, _, _ in rows if c in bank_codes and t]
miss = [n for c, n, _, t, _, _, _, _ in rows if c in bank_codes and not t]
print(f"\n【银行】命中 {len(hit)}/{len(bank_codes)}：{'、'.join(hit)}")
print(f"【银行】未命中 {len(miss)}：{'、'.join(miss)}")

print("\n【银行】未命中原因分布：")
from collections import Counter  # noqa: E402

c = Counter()
for code, name, r, t, near, fails, pb, pe in rows:
    if code in bank_codes and not t:
        for x in fails:
            c[x] += 1
for k, v in c.most_common():
    print(f"  {v:>2} 只  {k}")

print("\n【③档 PB≤1.0 的作用】真实 PB 下的边界票：")
for code, name, r, t, near, fails, pb, pe in rows:
    if code in bank_codes and pb:
        flag = "超③档PB门" if pb > hd.PB_MAX_C else "在门内"
        print(f"  {name:<8} PB={pb:.3f}  {flag}  判定={'命中'+str(t) if t else '未命中'}")

print("\n【③档 均息 3.5 的边界】银行均息升序（门槛 3.5%）：")
bank_yields = sorted(
    ((r.get("avg_div_yield_3y"), n) for c_, n, r, *_ in rows if c_ in bank_codes and r.get("avg_div_yield_3y")),
)
for y, n in bank_yields[:8]:
    print(f"  {n:<10}{y:.2f}%  {'✓' if y >= 3.5 else '✗ 差 %.2f' % (3.5 - y)}")

print("\n【非银行代表股】")
for code, name, r, t, near, fails, pb, pe in rows:
    if code in dict(OTHERS):
        print(f"  {code} {name:<8} PE={f(pe)} PB={f(pb)} 均息={f(r.get('avg_div_yield_3y'))} "
              f"①档缺={hd._tier_fail_reasons(r, hd.TIER_A)} "
              f"②档缺={hd._tier_fail_reasons(r, hd.TIER_B)} → {('命中' + str(t)) if t else '未命中'}")

print("\n自证：CACHE_VERSION", hd.CACHE_VERSION, "| C 档 PB 门", hd.PB_MAX_C,
      "| C 档跳现金流", hd.TIER_SPECS[hd.TIER_C]["skip_ocf"], "| ①档支付率下限", hd.PAYOUT_MIN)
