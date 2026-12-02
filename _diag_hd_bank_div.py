"""核实银行股「近1年息」异常原因：是数据缺陷还是真实低分红。"""

from __future__ import annotations

import os
import sys

BACKEND = os.path.abspath(os.path.join("candle-flow", "backend"))
os.chdir(BACKEND)
sys.path.insert(0, BACKEND)

import akshare as ak  # noqa: E402
import pandas as pd  # noqa: E402

from app.services import high_dividend as hd  # noqa: E402

pd.set_option("display.width", 220)
pd.set_option("display.max_columns", 50)

for code, name in [
    ("601398", "工商银行"), ("601288", "农业银行"), ("601939", "建设银行"),
    ("601988", "中国银行"), ("600926", "杭州银行"), ("601838", "成都银行"),
]:
    print("=" * 90)
    print(f"{code} {name} —— 分红明细原始记录（2023 年后）")
    print("=" * 90)
    try:
        hist = ak.stock_history_dividend_detail(symbol=code, indicator="分红")
        print(f"列：{list(hist.columns)}")
        h = hist.copy()
        if "公告日期" in h.columns:
            h = h[pd.to_datetime(h["公告日期"], errors="coerce") >= "2023-01-01"]
        print(h.to_string())
        print("\n按年度聚合（_annual_cash_dps 口径）：")
        dps = hd._annual_cash_dps(hist)
        print(dps.to_string())
        print(f"\n连续分红年数（window={hd.MAX_DIV_YEARS}）：{hd._consecutive_div_years(dps, window=hd.MAX_DIV_YEARS)}")
    except Exception as e:  # noqa: BLE001
        print("接口失败：", e)

# 新浪 spot 是否真的缺 PE/PB/市值
print("\n" + "=" * 90)
print("行情路径探测：_spot_from_sina_plus_factors")
print("=" * 90)
import inspect  # noqa: E402

print(inspect.getsource(hd._spot_from_sina_plus_factors))
