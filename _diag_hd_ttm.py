"""三种年度归属口径对比 + 银行差异化方案量化。

口径：
  ① 现状     ：按除权除息日的自然年聚合
  ② 财年归属 ：除权日在 1~7 月 → 归属上一财年；8~12 月 → 本财年
               （A股末期分红惯例在次年 5~7 月除权，中期分红在当年 8~12 月）
  ③ TTM      ：滚动 12 个月已实施分红合计
"""

from __future__ import annotations

import os
import sys
from datetime import datetime

BACKEND = os.path.abspath(os.path.join("candle-flow", "backend"))
os.chdir(BACKEND)
sys.path.insert(0, BACKEND)

import akshare as ak  # noqa: E402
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


def _impl_records(code: str) -> pd.DataFrame:
    hist = ak.stock_history_dividend_detail(symbol=code, indicator="分红")
    if hist is None or hist.empty or "派息" not in hist.columns:
        return pd.DataFrame(columns=["ex_date", "dps"])
    df = hist.copy()
    if "进度" in df.columns:
        impl = df[df["进度"].astype(str).str.contains("实施", na=False)]
        if not impl.empty:
            df = impl
    dps = pd.to_numeric(df["派息"], errors="coerce") / 10.0
    ex = pd.to_datetime(df["除权除息日"], errors="coerce")
    if "公告日期" in df.columns:
        ex = ex.fillna(pd.to_datetime(df["公告日期"], errors="coerce"))
    tmp = pd.DataFrame({"ex_date": ex, "dps": dps}).dropna()
    return tmp[tmp["dps"] > 0].sort_values("ex_date")


def _fy_year(d) -> int:
    """财年归属：1~7 月除权 → 上一财年；8~12 月 → 本财年。"""
    return d.year - 1 if d.month <= 7 else d.year


def _ttm_dps(rec: pd.DataFrame, asof: datetime) -> float:
    start = asof - pd.DateOffset(years=1)
    m = (rec["ex_date"] > start) & (rec["ex_date"] <= asof)
    return float(rec.loc[m, "dps"].sum())


spot = hd._fetch_spot()
price_map = dict(zip(spot["code"].astype(str), spot["price"]))
print(f"行情池 {len(spot)} 只\n")

today = datetime(2026, 10, 15)
out = []
for code, name in BANKS:
    price = price_map.get(code)
    if price is None:
        out.append((code, name, None, None))
        continue
    price = float(price)
    rec = _impl_records(code)
    if rec.empty:
        out.append((code, name, None, None))
        continue

    # ① 现状：除权自然年
    cy = rec.groupby(rec["ex_date"].dt.year)["dps"].sum().sort_index()
    cy_years = sorted(cy.index)
    v1_avg = float(cy[cy_years[-3:]].mean() / price * 100.0) if cy_years else None
    v1_last = float(cy.iloc[-1] / price * 100.0)

    # ② 财年归属
    fy = rec.groupby(rec["ex_date"].map(_fy_year))["dps"].sum().sort_index()
    fy_years = sorted(fy.index)
    v2_avg = float(fy[fy_years[-3:]].mean() / price * 100.0) if fy_years else None
    v2_last = float(fy.iloc[-1] / price * 100.0)

    # ③ TTM
    ttm = _ttm_dps(rec, today)
    v3_last = ttm / price * 100.0
    v3_avg = sum(_ttm_dps(rec, today - pd.DateOffset(years=i)) for i in range(3)) / 3 / price * 100.0

    out.append((code, name, {
        "price": price, "v1_avg": v1_avg, "v1_last": v1_last,
        "v2_avg": v2_avg, "v2_last": v2_last,
        "v3_avg": v3_avg, "v3_last": v3_last,
        "fy_dps": fy.to_dict(), "cy_dps": cy.to_dict(),
    }, None))

print(f"{'代码':<8}{'名称':<10}{'现价':>7}|{'均息①':>8}{'均息②':>8}{'均息③':>8}|{'近1①':>7}{'近1②':>7}{'近1③':>7}")
print("-" * 92)
for code, name, d, _ in out:
    if d is None:
        print(f"{code:<8}{name:<10}     — 数据缺失")
        continue
    print(
        f"{code:<8}{name:<10}{d['price']:>7.2f}|"
        f"{d['v1_avg']:>8.2f}{d['v2_avg']:>8.2f}{d['v3_avg']:>8.2f}|"
        f"{d['v1_last']:>7.2f}{d['v2_last']:>7.2f}{d['v3_last']:>7.2f}"
    )

print("\n各口径下「近3年均息<4%」与「近1年息<3%」的银行数：")
for key, label in (("1", "现状(除权年)"), ("2", "财年归属"), ("3", "TTM")):
    a = [r[1] for r in out if r[2] and r[2][f"v{key}_avg"] is not None and r[2][f"v{key}_avg"] < 4.0]
    b = [r[1] for r in out if r[2] and r[2][f"v{key}_last"] is not None and r[2][f"v{key}_last"] < 3.0]
    print(f"  {label:<12} 均息<4%: {len(a):>2} 只 {a}")
    print(f"  {'':<12} 近1年<3%: {len(b):>2} 只 {b}")

# 建行逐年明细（验证财年归属正确性）
print("\n建设银行逐年 DPS 对照（现状 vs 财年归属）：")
for code, name, d, _ in out:
    if code == "601939" and d:
        print(f"  现状(除权年)：{d['cy_dps']}")
        print(f"  财年归属    ：{d['fy_dps']}")
        print("  真实值参考  ：2024年度 = 中期0.197+末期0.206 = 0.403；2025年度 = 0.1858+0.2029 = 0.3887")
