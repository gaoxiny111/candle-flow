import sys
import warnings

import akshare as ak
import pandas as pd

sys.path.insert(0, "/opt/candle-flow/backend")
warnings.filterwarnings("ignore")

from app.services import high_dividend as hd  # noqa: E402

CODES = {
    "601166": "兴业银行",
    "601818": "光大银行",
    "601398": "工商银行",
    "600036": "招商银行",
    "600000": "浦发银行",
    "601288": "农业银行",
    "601088": "中国神华",
    "600941": "中国移动",
    "600519": "贵州茅台",
}


def eps_series(fin: pd.DataFrame, col: str) -> pd.Series:
    if col not in fin.columns:
        return pd.Series(dtype=float)
    ann = fin[fin["日期"].astype(str).str.contains("-12-31")].copy()
    years = pd.to_datetime(ann["日期"], errors="coerce").dt.year
    e = pd.to_numeric(ann[col], errors="coerce")
    tmp = pd.DataFrame({"year": years, "eps": e}).dropna()
    if tmp.empty:
        return pd.Series(dtype=float)
    return tmp.groupby("year")["eps"].last().sort_index()


print(f"{'代码':<8}{'名称':<10}{'摊薄(现用)':>11}{'调整后':>10}{'加权':>10}   Δ(调整后-摊薄)")
print("-" * 70)
for code, nm in CODES.items():
    try:
        hist = ak.stock_history_dividend_detail(symbol=code, indicator="分红")
        cash = hd._annual_cash_dps(hist)
        fin = ak.stock_financial_analysis_indicator(symbol=code)
    except Exception as e:  # noqa: BLE001
        print(f"{code:<8}{nm:<10} ERR {e}")
        continue
    p_dil = hd._payout_ratio_3y(cash, eps_series(fin, "摊薄每股收益(元)"))
    p_adj = hd._payout_ratio_3y(cash, eps_series(fin, "每股收益_调整后(元)"))
    p_w = hd._payout_ratio_3y(cash, eps_series(fin, "加权每股收益(元)"))
    d = "" if (p_dil is None or p_adj is None) else f"{p_adj - p_dil:+.2f}pp"
    print(
        f"{code:<8}{nm:<10}{('%.2f' % p_dil) if p_dil else 'None':>11}"
        f"{('%.2f' % p_adj) if p_adj else 'None':>10}"
        f"{('%.2f' % p_w) if p_w else 'None':>10}   {d}"
    )
