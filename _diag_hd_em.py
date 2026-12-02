"""验证 dividend_data.fetch_dividend_history（东财 RPT_SHAREBONUS_DET）可用性与口径。"""

from __future__ import annotations

import os
import sys

BACKEND = os.path.abspath(os.path.join("candle-flow", "backend"))
os.chdir(BACKEND)
sys.path.insert(0, BACKEND)

from app.analysis.dividend_data import fetch_dividend_history  # noqa: E402

SAMPLES = [
    ("601398", "工商银行", 8.41),
    ("601939", "建设银行", 11.34),
    ("601288", "农业银行", 7.12),
    ("601988", "中国银行", 6.92),
    ("601088", "中国神华", 40.0),
    ("600900", "长江电力", 28.0),
]

for code, name, price in SAMPLES:
    d = fetch_dividend_history(code)
    print("=" * 80)
    print(f"{code} {name}  现价 {price}")
    if not d:
        print("  !! 接口不可用 / 无数据")
        continue
    lf = d.get("latest_fy")
    print(f"  latest_fy = {lf}")
    print(f"  current_interim = {d.get('current_interim')}")
    print(f"  consecutive_years = {d.get('consecutive_years')}")
    plans = d.get("plans") or []
    print(f"  plans（{len(plans)} 条，前 8）：")
    for p in plans[:8]:
        print(
            f"    FY{p['report_date'][:4]} 报告期{p['report_date']} "
            f"DPS={p['dps']} 进度={p['status']} 除权={p['ex_date']} EPS={p['eps']}"
        )
    # 按 FY 归集近 3 个完整财年
    fy: dict[int, float] = {}
    for p in plans:
        if p.get("dps") is None:
            continue
        y = int(p["report_date"][:4])
        fy[y] = fy.get(y, 0.0) + float(p["dps"])
    full = sorted(
        y for y in fy if any(p["report_date"] == f"{y}1231" for p in plans)
    )
    last3 = full[-3:]
    if last3:
        avg_dps = sum(fy[y] for y in last3) / len(last3)
        print(f"  近3完整财年 {last3} → 各年DPS {[round(fy[y], 4) for y in last3]}")
        print(f"  → 均息 = {avg_dps / price * 100:.2f}%    最新财年股息率 = {fy[last3[-1]] / price * 100:.2f}%")
        eps_latest = next(
            (p.get("eps") for p in plans if p["report_date"] == f"{last3[-1]}1231"), None
        )
        if eps_latest:
            print(f"  → 最新财年 payout = {fy[last3[-1]] / float(eps_latest) * 100:.2f}%  (EPS={eps_latest})")
