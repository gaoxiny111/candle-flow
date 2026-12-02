"""量化第②档「大盘成长档」对深扫池的影响（仅行情，不打分红/财报接口）。"""

from __future__ import annotations

import os
import sys

# DB 走相对路径（data/candle_flow.db）→ 必须先切到 backend 目录
BACKEND = os.path.abspath(os.path.join("candle-flow", "backend"))
os.chdir(BACKEND)
sys.path.insert(0, BACKEND)

from app.services import high_dividend as hd  # noqa: E402

df = hd._fetch_spot()
print(f"行情池：{len(df)} 只")

both = a_only = b_only = neither = 0
b_rows: list[tuple] = []
for _, r in df.iterrows():
    pe, pb, cap = r.get("pe_ttm"), r.get("pb"), r.get("market_cap")
    pa = hd._passes_tier_prefilter(pe, pb, cap, hd.TIER_A)
    pbb = hd._passes_tier_prefilter(pe, pb, cap, hd.TIER_B)
    if pa and pbb:
        both += 1
    elif pa:
        a_only += 1
    elif pbb:
        b_only += 1
        b_rows.append((str(r.get("code")), str(r.get("name")), pe, pb, float(cap) / 1e8))
    else:
        neither += 1

print(f"①档前置通过（含同时满足②）：{both + a_only}")
print(f"  其中仅①档（PE≤15·PB≤1.5·≥200亿）：{a_only}")
print(f"  同时满足②档前置：{both}")
print(f"仅②档（本次新增深扫）：{b_only}")
print(f"两档都不过：{neither}")

b_rows.sort(key=lambda x: -x[4])
print("\n仅②档前置的样本（前 25 只，按市值降序）：")
for code, name, pe, pb, cap_yi in b_rows[:25]:
    print(f"  {code} {name:<8} PE={pe:>8.2f} PB={pb:>6.2f} 市值={cap_yi:>8.0f}亿")
