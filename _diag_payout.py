import json
from pathlib import Path

p = Path("/opt/candle-flow/backend/data/cache/high_dividend/v14_large_cap_None.json")
d = json.load(open(p, encoding="utf-8"))
data = d["data"]
print("data keys:", list(data.keys()))
for k, v in data.items():
    if isinstance(v, list):
        print(f"  {k}: list len={len(v)}")
    elif isinstance(v, dict):
        print(f"  {k}: dict keys={list(v.keys())[:10]}")
    else:
        print(f"  {k}: {v!r}"[:200])

items = data.get("items") or data.get("rows") or data.get("list")
if items is None:
    raise SystemExit("no items key")
print("\nsample item:", json.dumps(items[0], ensure_ascii=False)[:600])

pays = []
for it in items:
    pr = it.get("payout_ratio")
    if pr is None:
        continue
    pays.append((float(pr), it.get("code"), it.get("name"), it.get("passed"), it.get("fail_reasons") or []))
pays.sort()

print(f"\n=== 全池 {len(pays)} 只有 payout 值 ===")
print("=== payout 落入 [27,32) ===")
for pr, code, name, passed, fr in pays:
    if 27.0 <= pr < 32.0:
        print(f"{code} {name}: payout={pr} passed={passed} fails={fr}")

for th in (28.0, 29.0, 30.0):
    new = [x for x in pays if th <= x[0] < 30.0 and x[3] is False and not [f for f in x[4] if "支付率" not in f]]
    print(f"\n门槛={th} -> 新增放行(仅因支付率被卡): {len(new)}")
    for x in new:
        print("   ", x[1], x[2], x[0])
