"""高股息股票筛选器（AkShare 行情 + 东财分红）。

三档口径（按行业分流后命中任一档即入选；各档都不满足仍展示并标注差距）：
  第①档「普通高股息」——**仅非银行**（PE≤15）：
    - 近 5 年窗口内连续现金分红 3～5 年（窗口内 streak ∈ [3, 5]）
    - 近 3 年平均股息率 ≥ 4%，最近 1 年股息率 ≥ 3%
    - 股利支付率 30%～80%，且 ≤ 100%
    - PE(TTM) ≤ 15、PB ≤ 1.5
    - 近 3 年年报 ROE 均值 ≥ 8%，且最新年报 ROE ≥ 6%（加权净资产收益率优先）
    - 经营现金流净额 / 净利润 ≥ 0.8（**严格执行，无豁免**），总市值 ≥ 200 亿
    代表：南钢股份、梅花生物、华域汽车
  第②档「核心资产」（龙头放宽档，质量更高、盘子更大）：
    - 连续现金分红 3～5 年（同一口径）
    - 近 3 年平均股息率 ≥ 3.0%，最近 1 年股息率 ≥ 2%
    - 股利支付率 25%～80%
    - PE(TTM) ≤ 25、PB ≤ 8.0
    - 近 3 年年报 ROE 均值 ≥ 12%，且最新年报 ROE ≥ 12%
    - 经营现金流净额 / 净利润 ≥ 0.6，总市值 ≥ 1000 亿
    代表：贵州茅台、中国神华
  第③档「银行特赦」——**仅银行**（PE≤15）：
    - 连续现金分红 3～5 年、近 3 年年报 ROE 均值 ≥ 8% 且最新 ≥ 6%（保留要求）
    - 近 3 年平均股息率 ≥ 3.5%（降门槛以纳入大行），最近 1 年股息率 ≥ 3%
    - 股利支付率 25%～80%（放宽下限）
    - PE(TTM) ≤ 15、PB ≤ 1.0（银行估值中枢本就低，故比①档更严）
    - **跳过「经营现金流 / 净利润」考核**（存款波动使该指标对银行无意义）
    - 总市值 ≥ 200 亿

**行业分流**：银行只走③档，非银行只走①②档 —— 避免同一只银行在两个档位间
被要求互相矛盾的条件（②档要求现金流≥0.8，③档跳过现金流）。银行身份按证券
简称判定（本链路无行业字段），细节见 ``_is_bank_row``。
**注意**：本数据源不提供不良贷款率 / 拨备覆盖率 / 资本充足率
（见 ``analysis.config.company_profiles``），银行资产质量无法作为闸门，只能由
ROE 与支付率间接约束。

**分红口径：东财财年归集**（``analysis.dividend_data`` + ``services.dividend_store``）。
按报告期把中期(0630)与末期(1231)归入同一会计年度，且只认**有末期**的年度，
避免「最新自然年尚未派完」导致近 1 年股息率被算成半年分红。

**候选池：仅 A 股主板**（沪市 600/601/603/605、深市 000/001/002/003），
排除科创板（688/689）、创业板（300/301）与北交所（4/8/92 开头）。
初始池默认 **A股主板大盘（市值≥200亿）**；可选中证红利 / 沪深主板市值前 N。
"""

from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)

# ── 筛选阈值 ──────────────────────────────────────────────────────
MIN_AVG_YIELD_3Y = 4.0
MIN_LAST_YIELD = 3.0
MIN_DIV_YEARS = 3
MAX_DIV_YEARS = 5
# 支付率 30%～80%：①档（非银行）口径，2026-10-15 由 29% 上调回 30%。
# 银行派息率受资本充足率约束、常态偏低，改走③档（单独放宽到 25%）。
PAYOUT_MIN, PAYOUT_MAX = 30.0, 80.0
PAYOUT_HARD_MAX = 100.0
PE_MAX = 15.0
PB_MAX = 1.5
ROE_AVG_3Y_MIN = 8.0  # 近 3 年年报 ROE 均值
ROE_LATEST_MIN = 6.0  # 最新年报 ROE
OCF_NP_MIN = 0.8
MIN_MARKET_CAP = 200e8  # 200 亿
AVG_YIELD_YEARS = 3

# ── 第②档「核心资产」阈值 ─────────────────────────────────────────
# 估值放宽（PE≤25 / PB≤8，纳入茅台等高 PB 龙头），质量门槛相应回落
# （近3年ROE均≥12% 且最新ROE≥12%，纳入神华等周期龙头），
# 股息门槛（近3年均息≥3.5%→3.0%）与现金流（0.8→0.6）同步放宽，
# 但要求超大盘（市值≥1000亿）。
PE_MAX_B = 25.0
PB_MAX_B = 8.0
MIN_AVG_YIELD_3Y_B = 3.0
MIN_LAST_YIELD_B = 2.0
PAYOUT_MIN_B, PAYOUT_MAX_B = 25.0, 80.0
ROE_AVG_3Y_MIN_B = 12.0
ROE_LATEST_MIN_B = 12.0
OCF_NP_MIN_B = 0.6
MIN_MARKET_CAP_B = 1000e8  # 1000 亿

# ── 第③档「银行特赦」阈值 ────────────────────────────────────────
# 银行**只走本档**（①档标题即「非银行」，②档 ROE≥12% 银行基本不可达，且它
# 要求现金流 —— 与③档「跳过现金流」互斥）。相对①档的差异只有五项：
#   PE≤15（同①）、PB≤1.0（比①的 1.5 更严，银行估值中枢本来就低）、
#   近3年均息≥3.5%（降门槛纳入大行）、支付率 25%～80%（放宽下限）、
#   跳过「经营现金流/净利」（存款波动使该指标对银行无意义）。
# 连续分红 3～5 年、ROE（近3年均≥8%、最新≥6%）、近1年息≥3%、市值≥200亿
# 一律沿用①档基线 —— 即「保留 ROE 和连续分红的要求」，不做全免检通道。
PE_MAX_C = 15.0
PB_MAX_C = 1.0
MIN_AVG_YIELD_3Y_C = 3.5
MIN_LAST_YIELD_C = MIN_LAST_YIELD
PAYOUT_MIN_C, PAYOUT_MAX_C = 25.0, 80.0
ROE_AVG_3Y_MIN_C = ROE_AVG_3Y_MIN
ROE_LATEST_MIN_C = ROE_LATEST_MIN
MIN_MARKET_CAP_C = MIN_MARKET_CAP

TIER_A = "A"
TIER_B = "B"
TIER_C = "C"
TIER_LABELS = {
    TIER_A: "①普通高股息",
    TIER_B: "②核心资产",
    TIER_C: "③银行特赦",
}
# 命中本行业可用档位之一即入选；都不满足时按「差距最小」的那一档展示缺失条件
TIER_SPECS: dict[str, dict[str, Any]] = {
    TIER_A: {
        "pe_max": PE_MAX,
        "pb_max": PB_MAX,
        "avg_yield_min": MIN_AVG_YIELD_3Y,
        "last_yield_min": MIN_LAST_YIELD,
        "payout_min": PAYOUT_MIN,
        "payout_max": PAYOUT_MAX,
        "roe_avg_min": ROE_AVG_3Y_MIN,
        "roe_latest_min": ROE_LATEST_MIN,
        "ocf_min": OCF_NP_MIN,
        "cap_min": MIN_MARKET_CAP,
        "non_bank_only": True,
    },
    TIER_B: {
        "pe_max": PE_MAX_B,
        "pb_max": PB_MAX_B,
        "avg_yield_min": MIN_AVG_YIELD_3Y_B,
        "last_yield_min": MIN_LAST_YIELD_B,
        "payout_min": PAYOUT_MIN_B,
        "payout_max": PAYOUT_MAX_B,
        "roe_avg_min": ROE_AVG_3Y_MIN_B,
        "roe_latest_min": ROE_LATEST_MIN_B,
        "ocf_min": OCF_NP_MIN_B,
        "cap_min": MIN_MARKET_CAP_B,
    },
    TIER_C: {
        "pe_max": PE_MAX_C,
        "pb_max": PB_MAX_C,
        "avg_yield_min": MIN_AVG_YIELD_3Y_C,
        "last_yield_min": MIN_LAST_YIELD_C,
        "payout_min": PAYOUT_MIN_C,
        "payout_max": PAYOUT_MAX_C,
        "roe_avg_min": ROE_AVG_3Y_MIN_C,
        "roe_latest_min": ROE_LATEST_MIN_C,
        "ocf_min": OCF_NP_MIN,  # 保留数值供展示；本档 skip_ocf=True 不考核
        "cap_min": MIN_MARKET_CAP_C,
        "bank_only": True,
        "skip_ocf": True,
    },
}

# 行业分流：银行只走③档，非银行只走①②档（①档定义即「非银行」）。
NON_BANK_TIERS: tuple[str, ...] = (TIER_A, TIER_B)
BANK_TIERS: tuple[str, ...] = (TIER_C,)

CSI_DIVIDEND_INDEX = "000922"
# 软过期标记（仅影响 stale 展示）；有缓存时不因过期自动重扫，须点「重新筛选」
CACHE_TTL_SEC = 7 * 24 * 3600
# v21：①②档「综合分」打分上线（`stock_rank`，池内百分位 + 绝对质量分 ×
# 盈利趋势系数），并**修正净利同比口径**——从「2025 年报同比」改为
# 「最新报告期（中报/季报）同比」+ 新增 `profit_yoy_period` 字段留痕。
# 口径变化须重扫（旧缓存条目持错误同比值）。
# v20：②档「核心资产」放宽——PE≤30→25、PB≤5→8、ROE（近3年均&最新）
# 15%→12%、近3年均息 3.5%→3.0%、现金流/净利 0.8→0.6，纳入茅台/神华等
# 高估值高ROE千亿龙头。口径变化须重扫。
# v19：三档结构（①非银行普通高股息 / ②核心资产 / ③银行特赦），①档支付率
# 29%→30%、②档更名「核心资产」、新增③档（银行 PB≤1.0 / 均息≥3.5% /
# 支付率25~80% / 跳过现金流）。
# v22：①②档趋势系数新增「强周期行业折减」（industry 命中
# engine.STRONG_CYCLICAL_INDUSTRIES 时 -0.06）。industry 随因子库同行读入，
# 会改变 score/position，**必须 bump**，否则旧缓存条目无 industry 字段而静默沿用。
CACHE_VERSION = "v23"
UNIVERSES = ("large_cap", "csi_div", "all")
DEFAULT_UNIVERSE = "large_cap"
# 候选池口径开关：True = 仅 A 股主板（沪 600/601/603/605、深 000/001/002/003），
# 排除科创板 688/689 与创业板 300/301。所有初始池（large_cap / csi_div / all）统一生效。
MAIN_BOARD_ONLY = True
# 深扫并发（每票约 2 次 AkShare）
DEEP_WORKERS = 16
# 深扫每完成 N 只就写盘，避免整段失败后页面一直空
DEEP_CHECKPOINT_EVERY = 25
# 支付率过小视为失真（新浪「股息发放率」常给 0.0006 这类假值）
PAYOUT_NOISE_MAX = 1.0
# 中证红利 ~100 只 × 分红+财务两接口，同步扫会超过 Cloudflare 120s → 磁盘缓存 + 后台刷新
_DISK_CACHE_DIR = Path("data") / "cache" / "high_dividend"

_CACHE: dict[str, Any] = {"ts": 0.0, "key": None, "data": None}
_LOCK = threading.Lock()
_REFRESHING: set[str] = set()

# 兼容旧测试名
MIN_AVG_YIELD_5Y = MIN_AVG_YIELD_3Y
DIV_LOOKBACK_YEARS = AVG_YIELD_YEARS
PE_MIN, PB_MIN = 0.0, 0.0


def _to_float(v: Any) -> float | None:
    if v is None or v == "" or (isinstance(v, float) and np.isnan(v)):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _clean_str(v: Any) -> str | None:
    """规整可空字符串字段（NaN/空串/None → None）。"""
    if v is None:
        return None
    if isinstance(v, float) and np.isnan(v):
        return None
    s = str(v).strip()
    return s or None


def _normalize_code(raw: Any) -> str:
    s = str(raw or "").strip().lower()
    digits = "".join(ch for ch in s if ch.isdigit())
    return digits[-6:].zfill(6) if digits else ""


def _is_hs_a_code(code: str) -> bool:
    """沪深 A 股（含创业板/科创板）；排除北交所 4/8/92 开头。"""
    c = str(code or "").zfill(6)
    if c.startswith(("4", "8")):
        return False
    if c.startswith("92"):
        return False
    return c.startswith(("00", "30", "60", "68"))


def _is_main_board_code(code: str) -> bool:
    """A 股主板：沪市 600/601/603/605、深市 000/001/002/003。

    判据统一复用 ``core.bull_tactics.is_main_board``（铁律5：同一判定不两处各算）——
    与打板策略 / K线同步 / 榜单 ``include_gem=False`` 同源。此处只做「裸 6 位代码
    → 标准符号」的适配；创业板（300/301）、科创板（688/689）与北交所均排除。
    """
    c = str(code or "").strip()
    if not c:
        return False
    from app.core.bull_tactics import is_main_board
    from app.utils.symbol import SymbolError, normalize_symbol

    try:
        return is_main_board(normalize_symbol(c))
    except SymbolError:
        return False


def _spot_from_em() -> pd.DataFrame:
    import akshare as ak

    df = ak.stock_zh_a_spot_em()
    df = df.rename(
        columns={
            "代码": "code",
            "名称": "name",
            "最新价": "price",
            "市盈率-动态": "pe_ttm",
            "市净率": "pb",
            "总市值": "market_cap",
        }
    )
    return df


def _spot_from_sina_plus_factors() -> pd.DataFrame:
    """新浪价 + 因子库 PE/PB/市值。

    盘前/集合竞价阶段新浪 ``最新价`` 常为 0，改用 ``昨收`` 兜底，
    否则整池会被滤成空表，后续布尔索引还会丢掉 ``code`` 列触发 KeyError。
    """
    import akshare as ak

    spot = ak.stock_zh_a_spot()
    rename = {"代码": "code", "名称": "name", "最新价": "price", "昨收": "pre_close"}
    spot = spot.rename(columns={k: v for k, v in rename.items() if k in spot.columns})
    if "code" not in spot.columns:
        raise RuntimeError(f"新浪行情缺代码列: {list(spot.columns)}")
    spot["code"] = spot["code"].map(_normalize_code)
    price = pd.to_numeric(spot.get("price"), errors="coerce")
    if "pre_close" in spot.columns:
        pre = pd.to_numeric(spot["pre_close"], errors="coerce")
        price = price.where(price.fillna(0) > 0, pre)
    spot["price"] = price
    spot = spot[spot["code"].str.len() == 6][["code", "name", "price"]].copy()

    from sqlalchemy import text

    from app.database import SessionLocal

    sql = text(
        """
        SELECT substr(symbol, 1, 6) AS code,
               coalesce(pe_ttm, json_extract(payload, '$.market.pe_ttm')) AS pe_ttm,
               json_extract(payload, '$.market.pb') AS pb,
               json_extract(payload, '$.market.market_cap') AS market_cap,
               json_extract(payload, '$.industry') AS industry
        FROM factor_snapshots
        WHERE composite_score IS NOT NULL
        """
    )
    db = SessionLocal()
    try:
        rows = [dict(r._mapping) for r in db.execute(sql)]
    finally:
        db.close()
    if not rows:
        spot["pe_ttm"] = np.nan
        spot["pb"] = np.nan
        spot["market_cap"] = np.nan
        spot["industry"] = None
        return spot
    fac = pd.DataFrame(rows)
    fac["code"] = fac["code"].astype(str).str.zfill(6)
    return spot.merge(fac, on="code", how="left")


def _fetch_spot() -> pd.DataFrame:
    df: pd.DataFrame | None = None
    try:
        df = _spot_from_em()
        logger.info("高股息行情：东财 spot_em 成功，%s 行", len(df))
    except Exception as e:  # noqa: BLE001
        logger.warning("东财 stock_zh_a_spot_em 失败，回退新浪+因子库：%s", e)
        df = _spot_from_sina_plus_factors()
        logger.info("高股息行情：回退路径成功，%s 行", len(df))

    keep = ["code", "name", "price", "pe_ttm", "pb", "market_cap", "industry"]
    for c in keep:
        if c not in df.columns:
            df[c] = None if c == "industry" else np.nan
    df = df[keep].copy()
    df["code"] = df["code"].map(_normalize_code)
    df = df[df["code"].str.len() == 6]
    df = df[df["code"].map(_is_hs_a_code)].copy()
    df = df[~df["name"].astype(str).str.contains("ST|退", regex=True, na=False)].copy()
    df = df[~df["name"].astype(str).str.contains(r"B$|Ｂ", regex=True, na=False)].copy()
    df = df[pd.to_numeric(df["price"], errors="coerce").fillna(0) > 0]
    for col in ("price", "pe_ttm", "pb", "market_cap"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    return df.drop_duplicates(subset=["code"]).reset_index(drop=True)


def _fetch_csi_dividend_codes() -> list[str]:
    import akshare as ak

    cons = ak.index_stock_cons_csindex(symbol=CSI_DIVIDEND_INDEX)
    col = "成分券代码" if "成分券代码" in cons.columns else cons.columns[4]
    return [str(c).zfill(6) for c in cons[col].tolist()]


# 注：原 `_annual_cash_dps` / `_consecutive_div_years` / `_annual_eps_series` /
# `_payout_ratio_3y` 四个基于新浪 `stock_history_dividend_detail` 的分红口径函数
# 已于 v18 移除。它们按**除权除息日的自然年**聚合分红，把尚未派完的最新自然年
# 当作「近 1 年」（建设银行 1.79% vs 真实 3.43%、中国银行 1.69% vs 3.27%），
# 而一年内分两笔的年度又会叠加虚增（工商银行 4.26% vs 真实 3.67%）。
# 分红口径现统一走东财财年归集（``app.services.dividend_store.compute_profile``），
# 见 ``_calc_div_metrics``；**不要再在此文件内另起一套年度聚合**。


def _pick_roe_weighted(row: Any) -> float | None:
    """优先加权 ROE，摊薄列仅兜底。"""
    get = row.get if hasattr(row, "get") else lambda k, d=None: row[k] if k in row.index else d
    for col in ("加权净资产收益率(%)", "净资产收益率(%)"):
        v = get(col)
        if v is None or (isinstance(v, float) and np.isnan(v)):
            continue
        s = str(v).strip()
        if s in ("", "--", "nan", "None"):
            continue
        try:
            return float(v)
        except (TypeError, ValueError):
            continue
    return None


def _annual_roe_series(fin: pd.DataFrame) -> pd.Series:
    """年报加权 ROE（%），按财年索引（每年取该年最晚一期）。"""
    if fin is None or fin.empty or "日期" not in fin.columns:
        return pd.Series(dtype=float)
    df = fin.copy()
    df["日期"] = pd.to_datetime(df["日期"], errors="coerce")
    df = df.dropna(subset=["日期"])
    if df.empty:
        return pd.Series(dtype=float)
    ann = df[df["日期"].dt.month == 12]
    if ann.empty:
        return pd.Series(dtype=float)
    ann = ann.assign(_year=ann["日期"].dt.year)
    # 同年多行时取日期最新
    ann = ann.sort_values("日期").groupby("_year", as_index=False).tail(1)
    roes: dict[int, float] = {}
    for _, row in ann.iterrows():
        v = _pick_roe_weighted(row)
        if v is not None:
            roes[int(row["_year"])] = v
    if not roes:
        return pd.Series(dtype=float)
    return pd.Series(roes).sort_index()


def _latest_annual_fundamentals(code: str) -> dict[str, Any]:
    """年报基本面：最新 ROE、近 3 年 ROE 均值、经营现金流/净利比率、净利同比。

    注：EPS 不再由本函数提供 —— 支付率已改用东财财年同期 BASIC_EPS
    （见 ``_fy_final_eps`` / ``_calc_div_metrics``），避免同一年度两处各算。
    """
    import akshare as ak

    empty: dict[str, Any] = {
        "roe": None,
        "roe_avg_3y": None,
        "report_date": None,
        "ocf_np": None,
        "profit_yoy": None,
        "profit_yoy_period": None,
    }
    try:
        df = ak.stock_financial_analysis_indicator(symbol=code)
    except Exception:  # noqa: BLE001
        return empty
    if df is None or df.empty or "日期" not in df.columns:
        return empty

    df = df.copy()
    df["日期"] = pd.to_datetime(df["日期"], errors="coerce")
    df = df.dropna(subset=["日期"])
    if df.empty:
        return empty

    roe_by_year = _annual_roe_series(df)

    roe = None
    roe_avg_3y = None
    report_date = None
    if not roe_by_year.empty:
        recent = roe_by_year.tail(AVG_YIELD_YEARS)
        roe = float(recent.iloc[-1])
        if len(recent) >= AVG_YIELD_YEARS:
            roe_avg_3y = float(recent.mean())
        # 报告期：该最新财年对应的年报日期
        y = int(recent.index[-1])
        ann = df[(df["日期"].dt.month == 12) & (df["日期"].dt.year == y)]
        if not ann.empty:
            report_date = ann["日期"].max()

    # OCF：取最近年报行（按日期）
    annual = df[df["日期"].dt.month == 12]
    src = annual if not annual.empty else df
    row = src.loc[src["日期"].idxmax()]

    ocf_np = _to_float(row.get("经营现金净流量与净利润的比率(%)"))
    if ocf_np is not None and ocf_np > 10:
        ocf_np = ocf_np / 100.0

    # 净利同比：取**最新报告期**（含中报/季报，不限于年报）的
    # 「扣除非经常性损益后的净利润增长率(%)」，缺失时退回「净利润增长率(%)」。
    # ★必须用最新报告期：年报同比滞后一整年，会让「当年利润大幅下滑」的票
    #   （如梅花生物 2025 年报 +19.7% 但 26H1 -62.6%）趋势系数失效。
    profit_yoy = None
    profit_yoy_period = None
    yoy_cols = ("扣除非经常性损益后的净利润增长率(%)", "净利润增长率(%)")
    df_sorted = df.sort_values("日期")
    for _, row in df_sorted.iloc[::-1].iterrows():  # 从最新往前找有值的
        for col in yoy_cols:
            v = _to_float(row.get(col))
            if v is not None:
                profit_yoy = v / 100.0  # 新浪为百分数 → 存小数
                profit_yoy_period = pd.to_datetime(row.get("日期")).strftime("%Y-%m-%d")
                break
        if profit_yoy is not None:
            break

    return {
        "roe": roe,
        "roe_avg_3y": None if roe_avg_3y is None else round(roe_avg_3y, 2),
        "report_date": report_date.strftime("%Y-%m-%d") if report_date is not None and pd.notna(report_date) else None,
        "ocf_np": ocf_np,
        "profit_yoy": None if profit_yoy is None else round(profit_yoy, 4),
        "profit_yoy_period": profit_yoy_period,
    }


def _empty_metrics(code: str, reason: str = "分红数据不足") -> dict[str, Any]:
    return {
        "code": code,
        "avg_div_yield_3y": None,
        "avg_div_yield_5y": None,
        "last_year_yield": None,
        "consecutive_div_years": None,
        "last_year_div": None,
        "payout_ratio": None,
        "payout_soft": False,
        "roe": None,
        "roe_avg_3y": None,
        "roe_report_date": None,
        "ocf_to_np": None,
        "profit_yoy": None,
        "profit_yoy_period": None,
        "data_ok": False,
        "data_note": reason,
    }


def _fy_final_eps(plans: list[dict[str, Any]] | None, fy: Any) -> float | None:
    """取指定会计年度末期(1231)预案的基本每股收益（东财 BASIC_EPS = 全年 EPS）。"""
    if fy is None:
        return None
    want = f"{int(fy)}1231"
    for p in plans or []:
        if str(p.get("report_date") or "") == want:
            return _to_float(p.get("eps"))
    return None


def _calc_div_metrics(code: str, price: float) -> dict[str, Any]:
    """单票指标（软计算：不因未达标而丢弃，便于前端列出未命中）。

    分红口径走**东财财年归集**（复用 ``dividend_store.compute_profile``，全仓唯一
    实现）：按报告期把中期(0630)与末期(1231)归入同一会计年度，且只认有末期的年度。

    为什么不用自然年/除权年聚合：最新自然年尚未派完（中期分红可能还是预案或未到
    除权日），会把「近 1 年」算成半年分红 —— 实测建设银行近1年息被低估到 1.79%
    （真实 3.43%）、中国银行 1.69%（真实 3.27%）；反过来，一年内分两笔派息的年度
    又会因叠加而虚高（工商银行旧口径均息 4.26% vs 真实 3.67%）。
    """
    from app.analysis.dividend_data import fetch_dividend_history
    from app.services.dividend_store import compute_profile

    try:
        hist = fetch_dividend_history(code)
    except Exception:  # noqa: BLE001
        return _empty_metrics(code, "分红接口失败")
    prof = compute_profile(hist)
    if not prof:
        return _empty_metrics(code, "无现金分红记录")

    dps_avg = _to_float(prof.get("dps_3y_avg"))  # 近 3 个完整会计年度年均每股分红
    dps_latest = _to_float(prof.get("dps_latest_fy"))
    latest_fy = prof.get("latest_fy")

    avg_yield_3y = None
    last_yield = None
    if price and price > 0:
        if dps_avg is not None:
            avg_yield_3y = dps_avg / price * 100.0
        if dps_latest is not None:
            last_yield = dps_latest / price * 100.0

    # 连续分红年数：东财口径（含最近一个完整会计年度），按 MAX_DIV_YEARS 窗口
    # 截断以保持「近 5 年窗口内连续分红 3～5 年」的原有语义 —— 未截断时长年
    # 分红股会给出 16～23 年（工行 16 / 中行 20 / 长电 23），全部落在区间外被误杀。
    consec = min(int(prof.get("consecutive_years") or 0), MAX_DIV_YEARS)

    # 支付率：最新完整会计年度 ΣDPS ÷ 该年度末期基本 EPS（同期口径，不再跨年错配）
    payout = None
    eps_fy = _fy_final_eps(hist.get("plans") if isinstance(hist, dict) else None, latest_fy)
    if eps_fy is not None and eps_fy > 0 and dps_latest is not None:
        payout = dps_latest / eps_fy * 100.0
    if payout is not None and payout < PAYOUT_NOISE_MAX:
        payout = None

    payout_soft = False
    if payout is None and consec >= MIN_DIV_YEARS and avg_yield_3y is not None and avg_yield_3y > 0:
        # 缺失/失真时不直接判负：连续分红 + 有现金分红则支付率条件软通过
        payout_soft = True

    fund = _latest_annual_fundamentals(code)
    return {
        "code": code,
        "avg_div_yield_3y": None if avg_yield_3y is None else round(avg_yield_3y, 2),
        "avg_div_yield_5y": None if avg_yield_3y is None else round(avg_yield_3y, 2),
        "last_year_yield": None if last_yield is None else round(last_yield, 2),
        "consecutive_div_years": int(consec),
        "last_year_div": None if dps_latest is None else round(dps_latest, 4),
        "payout_ratio": None if payout is None else round(float(payout), 2),
        "payout_soft": payout_soft,
        "roe": None if fund.get("roe") is None else round(float(fund["roe"]), 2),
        "roe_avg_3y": (
            None if fund.get("roe_avg_3y") is None else round(float(fund["roe_avg_3y"]), 2)
        ),
        "roe_report_date": fund.get("report_date"),
        "ocf_to_np": None if fund.get("ocf_np") is None else round(float(fund["ocf_np"]), 3),
        "profit_yoy": fund.get("profit_yoy"),
        "profit_yoy_period": fund.get("profit_yoy_period"),
        "data_ok": True,
        "data_note": "",
    }


_SCAN_PROGRESS: dict[str, Any] = {
    "running": False,
    "phase": "",
    "planned": 0,
    "done": 0,
    "deep": 0,
    "light": 0,
}


def _set_scan_progress(**kwargs: Any) -> None:
    with _LOCK:
        _SCAN_PROGRESS.update(kwargs)


def _collect_dividend_records(df: pd.DataFrame) -> list[dict[str, Any]]:
    from concurrent.futures import ThreadPoolExecutor, as_completed

    records: list[dict[str, Any]] = []
    if df is None or df.empty or "code" not in df.columns:
        return records
    pairs = list(zip(df["code"].tolist(), df["price"].tolist()))
    workers = min(DEEP_WORKERS, max(4, len(pairs)))
    done = 0
    _set_scan_progress(running=True, phase="deep", planned=len(pairs), done=0, deep=len(pairs))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {
            pool.submit(
                _calc_div_metrics,
                str(code),
                float(price) if price is not None else 0.0,
            ): code
            for code, price in pairs
        }
        for fut in as_completed(futs):
            done += 1
            try:
                m = fut.result()
            except Exception:  # noqa: BLE001
                m = _empty_metrics(str(futs[fut]), "计算异常")
            if m:
                records.append(m)
            if done % 10 == 0 or done == len(pairs):
                _set_scan_progress(done=done)
                logger.info(
                    "高股息深扫进度 %s/%s，已回填 %s 只",
                    done,
                    len(pairs),
                    len(records),
                )
    return records


def _item_spot_reject(row: pd.Series) -> dict[str, Any]:
    """三档估值前置均未过门：不打分红/财报接口，仅用行情标未命中（大幅加速大盘池）。"""
    cap = _to_float(row.get("market_cap"))
    code = str(row.get("code") or "")
    pe = _to_float(row.get("pe_ttm"))
    pb = _to_float(row.get("pb"))
    fails = _prefilter_fail_labels(pe, pb, cap)
    return {
        "code": code,
        "symbol": _to_symbol(code),
        "name": str(row.get("name") or ""),
        "price": _to_float(row.get("price")),
        "avg_div_yield_3y": None,
        "avg_div_yield_5y": None,
        "last_year_yield": None,
        "consecutive_div_years": None,
        "last_year_div": None,
        "payout_ratio": None,
        "payout_soft": False,
        "roe": None,
        "roe_avg_3y": None,
        "roe_report_date": None,
        "ocf_to_np": None,
        "profit_yoy": None,
        "profit_yoy_period": None,
        "pe_ttm": pe,
        "pb": pb,
        "market_cap": cap,
        "market_cap_yi": None if cap is None else round(cap / 1e8, 2),
        "industry": _clean_str(row.get("industry")),
        "passed": False,
        "tier": None,
        "nearest_tier": None,
        "is_bank": _is_bank_row(row),
        "fail_reasons": fails,
    }


def _item_deep_pending(row: pd.Series) -> dict[str, Any]:
    """估值过门、分红尚未算完：先上榜，标「分红计算中」。"""
    cap = _to_float(row.get("market_cap"))
    code = str(row.get("code") or "")
    return {
        "code": code,
        "symbol": _to_symbol(code),
        "name": str(row.get("name") or ""),
        "price": _to_float(row.get("price")),
        "avg_div_yield_3y": None,
        "avg_div_yield_5y": None,
        "last_year_yield": None,
        "consecutive_div_years": None,
        "last_year_div": None,
        "payout_ratio": None,
        "payout_soft": False,
        "roe": None,
        "roe_avg_3y": None,
        "roe_report_date": None,
        "ocf_to_np": None,
        "profit_yoy": None,
        "pe_ttm": _to_float(row.get("pe_ttm")),
        "pb": _to_float(row.get("pb")),
        "market_cap": cap,
        "market_cap_yi": None if cap is None else round(cap / 1e8, 2),
        "industry": _clean_str(row.get("industry")),
        "passed": False,
        "tier": None,
        "nearest_tier": None,
        "is_bank": _is_bank_row(row),
        "fail_reasons": ["分红计算中"],
    }


_TIER_RANK = {TIER_A: 0, TIER_B: 1, TIER_C: 2}


def _sort_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """①档在前、②档次之、③档再次、未命中最后；同档内按近 3 年均息降序。"""

    def _sort_key(it: dict[str, Any]) -> tuple:
        y = it.get("avg_div_yield_3y")
        yv = float(y) if y is not None else -1.0
        return (_TIER_RANK.get(it.get("tier"), 2), -yv)

    items.sort(key=_sort_key)
    return items


# ── ③档银行综合分（展示层排序，不参与 composite、不影响命中判定）────────
# 权重：盈利质量ROE 42% + 股息稳定 22% + 现金流质量 13% + 估值 15% + 市值流动性 8%。
# ROE 权重最高，压制「低 PB 高息价值陷阱」排到前面；现金流对银行只是参考
# （③档跳过 OCF 考核），故仅 13%。纯展示层：不 bump CACHE_VERSION。
BANK_RANK_WEIGHTS = {
    "profit": 0.42,      # 盈利质量（ROE）
    "dividend": 0.22,    # 股息稳定
    "cashflow": 0.13,    # 现金流质量
    "valuation": 0.15,   # 估值
    "liquidity": 0.08,   # 市值流动性
}
# 定位分档（综合分 → 仓位角色）
BANK_POSITIONS: tuple[tuple[float, str], ...] = (
    (62.0, "底仓"),
    (52.0, "增强仓"),
    (45.0, "观察仓"),
    (0.0, "低优先"),
)
BANK_RANK_NOTE = (
    "③档银行按综合分排序：盈利质量ROE 42% + 股息稳定 22% + 现金流质量 13% + "
    "估值 15% + 市值流动性 8%（ROE 权重最高，压制低 PB 高息的价值陷阱）"
)


def _bank_norm(x: Any, lo: float, hi: float) -> float | None:
    """线性归一到 0~100；hi<lo 为反向映射（值越低分越高）。缺失返回 None。"""
    v = _to_float(x)
    if v is None or hi == lo:
        return None
    return max(0.0, min(100.0, (v - lo) / (hi - lo) * 100.0))


def _bank_rank(it: dict[str, Any]) -> dict[str, Any] | None:
    """③档银行综合分：五维加权；任一维整体缺数据则按可用维重归一。"""
    sub: dict[str, float] = {}

    # 盈利质量：最新 ROE 与近 3 年 ROE 均值各半（6%→0 分，18%→100 分）
    roe_parts = [
        s
        for s in (
            _bank_norm(it.get("roe"), 6.0, 18.0),
            _bank_norm(it.get("roe_avg_3y"), 6.0, 18.0),
        )
        if s is not None
    ]
    if roe_parts:
        sub["profit"] = sum(roe_parts) / len(roe_parts)

    # 股息稳定：近3年均息 55% + 近1年息 25% + 连续分红 20%
    div_terms: list[tuple[float, float]] = []
    avg_y = _bank_norm(it.get("avg_div_yield_3y"), 2.5, 6.5)
    if avg_y is not None:
        div_terms.append((0.55, avg_y))
    last_y = _bank_norm(it.get("last_year_yield"), 2.0, 6.0)
    if last_y is not None:
        div_terms.append((0.25, last_y))
    streak = _to_float(it.get("consecutive_div_years"))
    if streak is not None:
        div_terms.append((0.20, min(streak, 5.0) / 5.0 * 100.0))
    if div_terms:
        wsum = sum(w for w, _ in div_terms)
        sub["dividend"] = sum(w * s for w, s in div_terms) / wsum

    # 现金流质量：OCF/净利（-0.5→0 分，8→100 分；银行该指标噪声大，仅 13%）
    cf = _bank_norm(it.get("ocf_to_np"), -0.5, 8.0)
    if cf is not None:
        sub["cashflow"] = cf

    # 估值：PE（≤4→100，≥12→0）与 PB（≤0.4→100，≥1.0→0）各半 —— PB 低加分被压制
    val_terms: list[tuple[float, float]] = []
    pe = _bank_norm(it.get("pe_ttm"), 12.0, 4.0)
    if pe is not None:
        val_terms.append((0.5, pe))
    pb = _bank_norm(it.get("pb"), 1.0, 0.4)
    if pb is not None:
        val_terms.append((0.5, pb))
    if val_terms:
        wsum = sum(w for w, _ in val_terms)
        sub["valuation"] = sum(w * s for w, s in val_terms) / wsum

    # 市值流动性：log10(市值亿) 800亿→0 分，15000亿→100 分
    cap_yi = _to_float(it.get("market_cap_yi"))
    if cap_yi is not None and cap_yi > 0:
        import math as _math

        sub["liquidity"] = _bank_norm(_math.log10(cap_yi), 2.90, 4.18) or 0.0

    if not sub:
        return None
    wsum = sum(BANK_RANK_WEIGHTS[k] for k in sub)
    score = sum(BANK_RANK_WEIGHTS[k] * v for k, v in sub.items()) / wsum
    position = next(label for floor, label in BANK_POSITIONS if score >= floor)
    return {"score": round(score, 1), "position": position, "sub": {k: round(v, 1) for k, v in sub.items()}}


def _apply_bank_rank(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """给③档命中条目附加 bank_rank（综合分+定位），并把③档按综合分降序。"""
    out = []
    for it in items:
        it = dict(it)  # 不改缓存里的条目
        if it.get("tier") == TIER_C:
            it["bank_rank"] = _bank_rank(it)
        out.append(it)

    def _sort_key(it: dict[str, Any]) -> tuple:
        tr = _TIER_RANK.get(it.get("tier"), 2)
        y = it.get("avg_div_yield_3y")
        yv = float(y) if y is not None else -1.0
        if it.get("tier") == TIER_C:
            s = (it.get("bank_rank") or {}).get("score")
            if s is not None:
                return (tr, -float(s), -yv)
        return (tr, -yv)

    out.sort(key=_sort_key)
    return out


# ── ①②档「相对排序综合分」（池内百分位 + 绝对质量分 × 趋势系数）────────
# 与③档银行的「绝对阈值映射」不同，①②档用**池内百分位**（rank(pct)），
# 分数只反映在**同档命中集**里的相对位置；趋势系数用于防「高息陷阱」
# （如泸州老窖静态均息 7.99% 很高，但利润下滑 → 打折）。
#
# 三层结构（用户口径）：
#   L1 池内百分位：解决「池内谁更好」；
#   L2 绝对质量分：解决「刚达标票垫底」（神华/长电绝对质量不差，只是池内排名不高）；
#   L3 盈利趋势系数：压掉高息陷阱（梅花生物/浙能电力/中远海控 H1 利润下滑）。
#     ★口径：利润同比取**最新报告期**（中报/季报），不是年报 —— 年报滞后一年。
SCORE_WEIGHTS = {
    "roe": 0.42,        # 盈利质量（最新 ROE + 近3年 ROE 均值）
    "dividend": 0.22,   # 股息稳定（近3年均息 / 近1年息 / 连续分红年 / 支付率）
    "cashflow": 0.13,   # 现金流质量（现金流/净利）
    "valuation": 0.15,  # 估值（PE、PB）
    "cap": 0.08,        # 市值流动性
}
SCORE_ROE_SUB = (("roe", 0.6), ("roe_avg_3y", 0.4))
SCORE_DIV_SUB = (("avg_div_yield_3y", 0.3), ("last_year_yield", 0.3),
                 ("consecutive_div_years", 0.2))
# 支付率健康度：离 50% 越近越好（过低=收息不足/过高=透支）；从 50 出发每偏 1% 扣 2 分
SCORE_PAYOUT_IDEAL = 50.0
SCORE_PAYOUT_PENALTY = 2.0
SCORE_RANK_MIX = 0.5  # 池内百分位占比；余下为绝对质量分

# 定位名（①②档共用）。「稳健增强」是「底仓」被硬过滤后的**首选承接档**。
# ★必须定义在 SCORE_POSITIONS 之前（该元组按名引用）。
POS_BOTTOM = "底仓"
POS_SOLID_ENHANCE = "稳健增强"
POS_ENHANCE = "增强仓"
POS_WATCH = "观察仓"
POS_CAUTION = "谨慎"

# 定位分档（综合分 → 仓位角色）。①②档共用；②档另有「收息底仓」旁路。
# ★本表只是「分数侧」候选线，**真正定档由 `_resolve_position` 统一裁决**：
#   先过硬闸门（`_bottom_gate_reasons` 空 = 有资格），再比分数。
#   闸门失败 → 直接「谨慎」（资格优先于分数，避免高分掩盖盈利/周期风险）。
SCORE_POSITIONS: tuple[tuple[float, str], ...] = (
    (58.0, POS_BOTTOM),
    (50.0, POS_SOLID_ENHANCE),
    (42.0, POS_WATCH),
    (0.0, POS_CAUTION),
)
# 绝对质量分阈值（各档一套：门槛不同，映射刻度随之）。每维 0~100，
# 与池内百分位各占 50%。「≥X 加分」即把 hi 定在 X 的合理上沿。
SCORE_ABS_A = {
    # 盈利：ROE 最新/3y均各半，6%→0 分、18%→100 分
    "roe_lo": 6.0, "roe_hi": 18.0,
    # 股息：均息 4%→0 分、7%→100 分（①档门槛 4% 起算）
    "div_lo": 4.0, "div_hi": 7.0,
    # 现金流：OCF/NP 0.8→0 分、1.6→100 分（①档门槛 0.8 起算）
    "cf_lo": 0.8, "cf_hi": 1.6,
    # 估值：PE≤8→100、≥15→0；PB≤0.8→100、≥1.5→0（①档门槛 PE15/PB1.5）
    "pe_hi": 15.0, "pe_lo": 8.0, "pb_hi": 1.5, "pb_lo": 0.8,
    # 市值：200亿→0 分、3000亿→100 分（对数刻度）
    "cap_lo": 200.0, "cap_hi": 3000.0,
}
SCORE_ABS_B = {
    # 盈利：ROE 最新/3y均各半，8%→0 分、20%→100 分
    "roe_lo": 8.0, "roe_hi": 20.0,
    # 股息：均息 3%→0 分、6%→100 分
    "div_lo": 3.0, "div_hi": 6.0,
    # 现金流：OCF/NP 0.6→0 分、1.5→100 分（②档门槛 0.6 起算）
    "cf_lo": 0.6, "cf_hi": 1.5,
    # 估值：PE≤10→100、≥25→0；PB≤1.5→100、≥8→0
    "pe_hi": 25.0, "pe_lo": 10.0, "pb_hi": 8.0, "pb_lo": 1.5,
    # 市值：1000亿→0 分、16000亿→100 分（对数刻度）
    "cap_lo": 1000.0, "cap_hi": 16000.0,
}
SCORE_ABS_BY_TIER: dict[str, dict[str, float]] = {
    TIER_A: SCORE_ABS_A,
    TIER_B: SCORE_ABS_B,
}
# 归一化锚点：把 raw_score 中位锚到该值（不改排序）
SCORE_ANCHOR = 58.0
SCORE_ANCHOR_MAX_SCALE = 1.6

# 趋势系数的「强周期身份」额外折减：周期股当期高息常由**周期顶部利润**被动抬高，
# 而非稳定收息能力，故在利润同比分档之外再压一档。
# 行业判定唯一来源 `engine.STRONG_CYCLICAL_INDUSTRIES`（申万三级**精确**名，铁律 16），
# 不另建名单 —— 此前用大类名（"港口"/"钢铁"）实测 0 命中（库里存的是"航运港口"/"普钢"）。
SCORE_CYCLICAL_PENALTY = 0.06

# ---------------------------------------------------------------------------
# 「底仓 / 稳健增强」双层硬过滤（2026-10-16 用户口径，**以期望表为准**）
#
# 目的：综合分高 ≠ 适合做底仓。分数只反映「当前静态质量」，而底仓要的是
# **可持续的收息能力**。故在分数分档之上再加一层**独立于分数**的资格闸门。
#
# ★与初版的关键差异（用户裁决「以期望表为准」）：
#   闸门**同时作用于「底仓」与「稳健增强」**两层 —— 否则格力电器(79.2 分、
#   过不了 ROE 闸门) 会落进「稳健增强」而非期望的「谨慎」。
#   闸门失败 → 直接落「谨慎」，**不看分数**（分数高但资格不够，就不该拿仓位建议）。
#
# 语义（一句话）：先过闸门，再比分数。
#   过闸门(4条全过) 且 score≥58      → 底仓
#   过闸门          且 score≥50      → 稳健增强
#   闸门失败                          → 谨慎   ← 资格优先于分数
#   其余（过闸门但 score<50）         → 观察仓（score≥42）/ 谨慎
#
# 典型被拦对象：
#   - 强周期（中远海控/南钢股份/梅花生物/唐山港/北新建材）：当期高息由周期顶部利润被动抬高；
#   - ROE 大幅下滑（格力电器）：历史均值高但最新 ROE 已明显掉档；
#   - 现金流不覆盖利润：高分可能来自会计口径或一次性因素；
#   - 连续分红不足 5 年（浙能电力 3 年）：尚未证明穿越周期的分红意愿。
# ---------------------------------------------------------------------------
# 底仓/稳健增强不得命中强周期（复用 engine 唯一名单，铁律 16）
BOTTOM_REQUIRE_NON_CYCLICAL = True
# 最新 ROE / 3年均 ROE 的最低保有比例：<0.85 视为「盈利明显下滑」
BOTTOM_MIN_ROE_RETENTION = 0.85
# 现金流/净利下限：避免高分来自会计口径或一次性因素
BOTTOM_MIN_CF_TO_NI = 0.7
# 连续分红年数下限：需证明穿越周期的分红意愿
BOTTOM_MIN_DIV_YEARS = 5
# 「稳健增强」承接线：过闸门后 score≥该值 → 稳健增强（用户口径 55）
POSITION_SOLID_ENHANCE_FLOOR = 55.0

# ★环形导入：`app/analysis/__init__.py` 顶部就有 `from app.analysis.engine
#   import FundamentalEngine`，若本模块在冷启动时写 `from app.analysis.engine
#   import STRONG_CYCLICAL_INDUSTRIES`，会去半初始化模块取名而抛 ImportError。
#   必须「导入模块对象 + 取属性」，已实测 5/5 冷启动成功。

def _is_strong_cyclical(industry: Any) -> bool:
    """行业名是否属于强周期（精确匹配 `engine.STRONG_CYCLICAL_INDUSTRIES`）。"""
    ind = _clean_str(industry)
    if not ind:
        return False
    import app.analysis.engine as _eng

    return ind in _eng.STRONG_CYCLICAL_INDUSTRIES


def _bottom_gate_reasons(it: dict[str, Any]) -> list[str]:
    """返回「不能进底仓」的原因列表（空列表 = 通过全部 4 条硬规则）。

    ★字段映射（用户口径 → 本链路真实字段名）：
      industry          → ``industry``（申万三级精确名，因子库 payload）
      roe_latest        → ``roe``
      roe_3y_avg        → ``roe_avg_3y``   ← 注意不是 roe_3y_avg
      cf_to_ni          → ``ocf_to_np``
      div_years         → ``consecutive_div_years``
    任一字段缺失 → **不放行也不否决**？→ 此处取**保守否决**（缺数据不足以证明
    它配得上底仓），并写明原因。底仓是「要拿真金白银长期压的仓」，证据不足即不授。
    """
    reasons: list[str] = []

    # 规则 1：强周期行业不得进底仓（复用 engine 唯一名单）
    if BOTTOM_REQUIRE_NON_CYCLICAL and _is_strong_cyclical(it.get("industry")):
        reasons.append(f"强周期行业（{it.get('industry')}）")

    # 规则 2：最新 ROE 相对 3 年均值明显下滑
    roe_latest = _to_float(it.get("roe"))
    roe_3y = _to_float(it.get("roe_avg_3y"))
    if roe_latest is None or roe_3y is None:
        reasons.append("ROE 数据缺失")
    elif roe_3y <= 0:
        # 3 年均值为负或 0：无法构成「保有率」，视为盈利基础不稳
        reasons.append(f"3年均ROE 非正（{roe_3y:.2f}%）")
    elif (roe_latest / roe_3y) < BOTTOM_MIN_ROE_RETENTION:
        reasons.append(
            f"ROE 下滑（最新 {roe_latest:.2f}% / 3年均 {roe_3y:.2f}%"
            f" = {roe_latest / roe_3y:.2f} < {BOTTOM_MIN_ROE_RETENTION}）"
        )

    # 规则 3：现金流/净利覆盖不足
    cf = _to_float(it.get("ocf_to_np"))
    if cf is None:
        reasons.append("现金流数据缺失")
    elif cf < BOTTOM_MIN_CF_TO_NI:
        reasons.append(f"现金流/净利 {cf:.2f} < {BOTTOM_MIN_CF_TO_NI}")

    # 规则 4：连续分红年数不足
    dy = _to_float(it.get("consecutive_div_years"))
    if dy is None:
        reasons.append("连续分红年数缺失")
    elif dy < BOTTOM_MIN_DIV_YEARS:
        reasons.append(
            f"连续分红 {dy:.0f} 年 < {BOTTOM_MIN_DIV_YEARS} 年"
        )

    return reasons


def _qualify_bottom(it: dict[str, Any]) -> bool:
    """是否通过底仓硬过滤（4 条全过才 True）。"""
    return not _bottom_gate_reasons(it)


def _score_ladder_position(score: float) -> str:
    """纯分数分档（不考虑资格闸门）。"""
    return next(label for floor, label in SCORE_POSITIONS if score >= floor)


def _resolve_position(score: float, it: dict[str, Any]) -> str:
    """★统一定档入口：**先过资格闸门，再比分数**（2026-10-16 用户口径）。

    规则（以用户期望表为准）：
      1. 闸门失败（强周期 / ROE 下滑 / 现金流不足 / 分红<5年）
         → **直接「谨慎」**，不看分数。资格不够就不该给仓位建议，
           否则高分会掩盖「盈利下行」或「周期风险」。
      2. 过闸门 且 score≥58 → 底仓
      3. 过闸门 且 score≥50 → 稳健增强
      4. 过闸门 且 score≥42 → 观察仓
      5. else              → 谨慎

    ★任何路径（含②档「收息底仓」旁路）都不得绕过本函数 —— 否则它就是免检通道。
    """
    if _bottom_gate_reasons(it):
        return POS_CAUTION
    return _score_ladder_position(score)


def _resolve_position_gated(
    score: float, gate_reasons: list[str], *, income_anchor: bool = False
) -> str:
    """`_resolve_position` 的免重复计算版（闸门结果已算好，避免二次求值）。

    额外处理②档「收息底仓」旁路：**只升不降**，且闸门失败者不得借旁路绕过。
    """
    if gate_reasons:
        return POS_CAUTION
    pos = _score_ladder_position(score)
    if income_anchor and pos not in (POS_BOTTOM, INCOME_ANCHOR["position"]):
        pos = INCOME_ANCHOR["position"]
    return pos


SCORE_RANK_NOTES: dict[str, str] = {
    TIER_A: (
        "①档普通高股息按综合分排序（池内百分位 + 绝对质量分各半）：盈利质量ROE 42% + "
        "股息稳定 22% + 现金流质量 13% + 估值 15% + 市值流动性 8%；再乘「盈利趋势系数」"
        "压掉高息陷阱（利润大幅下滑者降档，如梅花生物/浙能电力/中远海控），"
        "强周期行业（航运港口/普钢/化学制品等）再额外折减"
    ),
    TIER_B: (
        "②档核心资产按综合分排序（池内百分位 + 绝对质量分各半）：盈利质量ROE 42% + "
        "股息稳定 22% + 现金流质量 13% + 估值 15% + 市值流动性 8%，再乘「盈利趋势系数」"
        "防高息陷阱（强周期行业再额外折减）；绝对质量分保证「刚达标的合规龙头」"
        "（如神华/长电）不被池内末位压制"
    ),
}
# 定位硬过滤说明（①②档共用）——附加到榜单 notes，让「为何不是底仓」可见。
POSITION_GATE_NOTE = (
    "「底仓 / 稳健增强」另有资格硬过滤（**资格优先于分数**）："
    "① 强周期行业不得入选（航运港口/普钢/化学制品等，来源 engine 唯一名单）；"
    "② 最新 ROE ÷ 3年均 ROE ≥ 0.85（否则视为盈利明显下滑，如格力电器）；"
    "③ 现金流/净利 ≥ 0.7；④ 连续分红 ≥ 5 年（如浙能电力仅 3 年）。"
    "任一不满足 → 直接落「谨慎」，即使综合分很高"
)
# 兼容旧名（此前只给②档用）
CORE_WEIGHTS = SCORE_WEIGHTS
CORE_ROE_SUB = SCORE_ROE_SUB
CORE_DIV_SUB = SCORE_DIV_SUB
CORE_POSITIONS = SCORE_POSITIONS
CORE_PAYOUT_IDEAL = SCORE_PAYOUT_IDEAL
CORE_PAYOUT_PENALTY = SCORE_PAYOUT_PENALTY
CORE_RANK_MIX = SCORE_RANK_MIX
CORE_ABS = SCORE_ABS_B
CORE_RANK_NOTE = SCORE_RANK_NOTES[TIER_B]

# 「收息底仓」旁路：用户口径 —— 量化分可以不高，但**分红连续 + 现金流强**的
# 大市值龙头仍可作收息底仓（典型：中国神华，ROE 刚过 12% 线导致量化分垫底，
# 但连续分红 5 年、OCF/净利 1.2、市值万亿）。
INCOME_ANCHOR = {
    "min_consecutive_years": 5,      # 连续分红打满窗口
    "min_cash_to_profit": 1.0,       # 现金流/净利 ≥ 1（真金白银覆盖利润）
    "min_avg_yield_3y": 4.0,         # 近 3 年均息 ≥ 4%
    "min_market_cap_yi": 5000.0,     # 万亿级大盘
    "min_trend_coef": 0.70,          # 盈利未大幅恶化（-15%~-30% 档起步）
    "position": "底仓(收息)",
}


def _pct_rank_score(
    values: list[Any], *, higher_is_better: bool = True
) -> list[float | None]:
    """池内百分位打分（rank(pct)×100）：缺值为 None、不参与排名。"""
    numeric = [_to_float(v) for v in values]
    series = pd.Series(numeric, dtype="float64")
    valid = series.notna()
    if not valid.any():
        return [None] * len(values)
    pct = series.rank(pct=True, na_option="keep")
    if not higher_is_better:
        pct = 1.0 - pct
    pct = pct * 100.0
    return [None if pd.isna(v) else round(float(v), 1) for v in pct]


def _payout_health_score(v: Any) -> float | None:
    """支付率健康度：50% 附近满分，偏离越大扣分（0~100）。"""
    p = _to_float(v)
    if p is None:
        return None
    return max(0.0, 100.0 - abs(p - SCORE_PAYOUT_IDEAL) * SCORE_PAYOUT_PENALTY)


def _weighted_dim(terms: list[tuple[float, float | None]]) -> float | None:
    """子项加权；缺项自动重归一权重。"""
    present = [(w, s) for w, s in terms if s is not None]
    if not present:
        return None
    wsum = sum(w for w, _ in present)
    return sum(w * s for w, s in present) / wsum


def _trend_factor(
    profit_yoy: Any, cash_to_profit: Any, industry: Any = None
) -> float:
    """盈利趋势修正系数（防高息陷阱）；利润同比缺失时按中性 0.95。

    `profit_yoy` 取**最新报告期**（含中报/季报）的净利同比，非年报口径 ——
    年报同比滞后一整年，会让当年利润已大幅下滑的票（梅花生物 26H1 -62.6%
    但 2025 年报 +19.7%）逃过修正。

    `industry` 命中 ``engine.STRONG_CYCLICAL_INDUSTRIES`` 时额外扣
    ``SCORE_CYCLICAL_PENALTY`` —— 周期股当期高息常由周期顶部利润被动抬高，
    不等于稳定收息能力（典型：中远海控/南钢股份）。
    """
    yoy = _to_float(profit_yoy)
    if yoy is None:
        base = 0.95
    elif yoy >= 0.05:
        base = 1.0
    elif yoy >= 0.0:
        base = 0.95
    elif yoy >= -0.15:
        base = 0.85
    elif yoy >= -0.30:
        base = 0.70
    else:
        base = 0.55
    cf = _to_float(cash_to_profit)
    if cf is not None:
        if cf < 0.5:
            base -= 0.10
        elif cf < 0.8:
            base -= 0.05
    if _is_strong_cyclical(industry):
        base -= SCORE_CYCLICAL_PENALTY
    return max(base, 0.4)


def _abs_score(x: Any, lo: float, hi: float) -> float | None:
    """绝对质量分：lo→0、hi→100（hi<lo 为反向，值越低分越高），线性夹逼。"""
    return _bank_norm(x, lo, hi)


def _core_abs_dims(it: dict[str, Any], tier: str = TIER_B) -> dict[str, float]:
    """①②档绝对质量分五维（不依赖池，缺项不加）。阈值随档位不同。"""
    out: dict[str, float] = {}
    cfg = SCORE_ABS_BY_TIER.get(tier, SCORE_ABS_B)
    roe_s = _weighted_dim([
        (0.6, _abs_score(it.get("roe"), cfg["roe_lo"], cfg["roe_hi"])),
        (0.4, _abs_score(it.get("roe_avg_3y"), cfg["roe_lo"], cfg["roe_hi"])),
    ])
    if roe_s is not None:
        out["roe"] = roe_s
    div_terms = [
        (0.3, _abs_score(it.get("avg_div_yield_3y"), cfg["div_lo"], cfg["div_hi"])),
        (0.3, _abs_score(it.get("last_year_yield"), cfg["div_lo"], cfg["div_hi"])),
        (0.2, _abs_score(it.get("consecutive_div_years"), 0.0, 5.0)),
    ]
    payout_s = _payout_health_score(it.get("payout_ratio"))
    div_terms.append((0.2, payout_s))
    div_s = _weighted_dim(div_terms)
    if div_s is not None:
        out["dividend"] = div_s
    cf_s = _abs_score(it.get("ocf_to_np"), cfg["cf_lo"], cfg["cf_hi"])
    if cf_s is not None:
        out["cashflow"] = cf_s
    val_s = _weighted_dim([
        (0.5, _abs_score(it.get("pe_ttm"), cfg["pe_hi"], cfg["pe_lo"])),
        (0.5, _abs_score(it.get("pb"), cfg["pb_hi"], cfg["pb_lo"])),
    ])
    if val_s is not None:
        out["valuation"] = val_s
    import math as _math

    cap = _to_float(it.get("market_cap_yi"))
    if cap is not None and cap > 0:
        cap_s = _abs_score(_math.log10(cap), _math.log10(cfg["cap_lo"]), _math.log10(cfg["cap_hi"]))
        if cap_s is not None:
            out["cap"] = cap_s
    return out


def _income_anchor(it: dict[str, Any], trend_coef: float) -> bool:
    """「收息底仓」旁路判定：分红连续性 + 现金流 + 股息 + 大市值 + 盈利未大幅恶化。"""
    cfg = INCOME_ANCHOR
    consec = _to_float(it.get("consecutive_div_years"))
    ocf = _to_float(it.get("ocf_to_np"))
    avg_y = _to_float(it.get("avg_div_yield_3y"))
    cap = _to_float(it.get("market_cap_yi"))
    if None in (consec, ocf, avg_y, cap):
        return False
    return (
        consec >= cfg["min_consecutive_years"]
        and ocf >= cfg["min_cash_to_profit"]
        and avg_y >= cfg["min_avg_yield_3y"]
        and cap >= cfg["min_market_cap_yi"]
        and trend_coef >= cfg["min_trend_coef"]
    )


def _score_rank_all(
    items: list[dict[str, Any]], tier: str = TIER_B
) -> dict[str, dict[str, Any]]:
    """给指定档位命中集算综合分（池内百分位 + 绝对质量分 × 趋势系数）。

    返回 ``{code: rank_info}``。①②档各自独立成池（①档池内百分位只跟自己比）。
    """
    pool = [it for it in items if it.get("tier") == tier]
    if not pool:
        return {}

    def _col(key: str) -> list[Any]:
        return [it.get(key) for it in pool]

    # 各子项池内百分位
    pe_pct = _pct_rank_score(_col("pe_ttm"), higher_is_better=False)
    pb_pct = _pct_rank_score(_col("pb"), higher_is_better=False)
    col_pct: dict[str, list[float | None]] = {
        "roe": _pct_rank_score(_col("roe")),
        "roe_avg_3y": _pct_rank_score(_col("roe_avg_3y")),
        "avg_div_yield_3y": _pct_rank_score(_col("avg_div_yield_3y")),
        "last_year_yield": _pct_rank_score(_col("last_year_yield")),
        "consecutive_div_years": _pct_rank_score(_col("consecutive_div_years")),
        "ocf_to_np": _pct_rank_score(_col("ocf_to_np")),
        "pe_ttm": pe_pct,
        "pb": pb_pct,
        "market_cap_yi": _pct_rank_score(_col("market_cap_yi")),
    }

    out: dict[str, dict[str, Any]] = {}
    for i, it in enumerate(pool):
        payout_s = _payout_health_score(it.get("payout_ratio"))
        roe_s = _weighted_dim([(w, col_pct[k][i]) for k, w in SCORE_ROE_SUB])
        div_s = _weighted_dim(
            [(w, col_pct[k][i]) for k, w in SCORE_DIV_SUB] + [(0.2, payout_s)]
        )
        cash_s = col_pct["ocf_to_np"][i]
        val_s = _weighted_dim([(0.5, col_pct["pe_ttm"][i]), (0.5, col_pct["pb"][i])])
        cap_s = col_pct["market_cap_yi"][i]

        pct_dims = {
            k: v
            for k, v in (
                ("roe", roe_s), ("dividend", div_s), ("cashflow", cash_s),
                ("valuation", val_s), ("cap", cap_s),
            )
            if v is not None
        }
        if not pct_dims:
            continue
        wsum = sum(SCORE_WEIGHTS[k] for k in pct_dims)
        pct_score = sum(SCORE_WEIGHTS[k] * v for k, v in pct_dims.items()) / wsum

        # 绝对质量分：同一套权重，缺维重归一
        abs_dims = _core_abs_dims(it, tier)
        if abs_dims:
            wsum_a = sum(SCORE_WEIGHTS[k] for k in abs_dims)
            abs_score = sum(SCORE_WEIGHTS[k] * v for k, v in abs_dims.items()) / wsum_a
        else:
            abs_score = pct_score
        raw = SCORE_RANK_MIX * pct_score + (1.0 - SCORE_RANK_MIX) * abs_score

        coef = _trend_factor(
            it.get("profit_yoy"), it.get("ocf_to_np"), it.get("industry")
        )
        score = raw * coef
        position = next(label for floor, label in SCORE_POSITIONS if score >= floor)
        anchor = _income_anchor(it, coef)
        out[str(it.get("code"))] = {
            "score": round(score, 1),
            "raw_score": round(raw, 1),
            "pct_score": round(pct_score, 1),
            "abs_score": round(abs_score, 1),
            "trend_coef": round(coef, 2),
            "position": position,
            "income_anchor": anchor,
            "gate_reasons": _bottom_gate_reasons(it),
            # 供归一化阶段统一裁决定位（闸门需读 industry/roe/ocf/div_years）
            "_it": it,
            "sub": {k: round(v, 1) for k, v in pct_dims.items()},
        }

    # 池内重新归一：把 raw_score 的中位锚到 ~58，避免整体分普遍偏低（不改排序）。
    # 注意锚在 raw_score 上而非乘系数后的 score —— 否则趋势系数会被「归一化 +
    # 分档线」叠加惩罚两次。
    if out:
        raws = sorted(r["raw_score"] for r in out.values())
        mid = raws[len(raws) // 2]
        if mid > 0:
            scale = min(SCORE_ANCHOR / mid, SCORE_ANCHOR_MAX_SCALE)
            for r in out.values():
                r["score"] = round(min(r["raw_score"] * scale * r["trend_coef"], 100.0), 1)
                # ★统一定档：闸门失败 → 谨慎；过闸门才按分数分档。
                # 收息底仓旁路（只升不降）也在该函数内，且同样受闸门约束。
                r["position"] = _resolve_position_gated(
                    r["score"], r["gate_reasons"], income_anchor=r.get("income_anchor", False)
                )
                r.pop("_it", None)  # 内部字段，不下发
    return out


def _core_rank_all(items: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """②档核心资产综合分（兼容旧名）。"""
    return _score_rank_all(items, TIER_B)


def _score_rank_map(items: list[dict[str, Any]]) -> dict[str, dict[str, dict[str, Any]]]:
    """①②档各自成池算分，返回 ``{tier: {code: rank_info}}``。"""
    return {t: _score_rank_all(items, t) for t in (TIER_A, TIER_B)}


def _apply_score_ranks(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """给①②档命中条目附加 ``stock_rank``（统一字段），并按档内综合分降序。"""
    ranks = _score_rank_map(items)
    out = []
    for it in items:
        it = dict(it)
        tier = it.get("tier")
        if tier in (TIER_A, TIER_B):
            r = (ranks.get(tier) or {}).get(str(it.get("code")))
            if r is not None:
                it["stock_rank"] = r
                if tier == TIER_B:
                    it["core_rank"] = r  # 向后兼容
        out.append(it)

    def _sort_key(it: dict[str, Any]) -> tuple:
        tr = _TIER_RANK.get(it.get("tier"), 2)
        y = it.get("avg_div_yield_3y")
        yv = float(y) if y is not None else -1.0
        if it.get("tier") == TIER_C:
            s = (it.get("bank_rank") or {}).get("score")
            if s is not None:
                return (tr, -float(s), -yv)
        if it.get("tier") in (TIER_A, TIER_B):
            s = (it.get("stock_rank") or {}).get("score")
            if s is not None:
                return (tr, -float(s), -yv)
        return (tr, -yv)

    out.sort(key=_sort_key)
    return out


def _apply_core_rank(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """兼容旧名：① ②档统一打分排序。"""
    return _apply_score_ranks(items)


def _report_from_items(
    items: list[dict[str, Any]],
    *,
    universe: str,
    pool_note: str,
    scanned: int,
    deep_n: int,
    light_n: int,
    partial: bool = False,
) -> dict[str, Any]:
    items = _sort_items(list(items))
    matched = sum(1 for it in items if it.get("passed"))
    matched_a = sum(1 for it in items if it.get("tier") == TIER_A)
    matched_b = sum(1 for it in items if it.get("tier") == TIER_B)
    matched_c = sum(1 for it in items if it.get("tier") == TIER_C)
    rejected = len(items) - matched
    notes = _notes() + [
        pool_note,
        f"估值过门深扫 {deep_n} 只；行情未过门快标 {light_n} 只",
    ]
    if partial:
        notes.append("分红深扫进行中，已缓存行情快照；本页会自动刷新补全")
    else:
        notes.append("列表含未命中标的，并标注未通过条件")
    return {
        "count": len(items),
        "matched": matched,
        "matched_a": matched_a,
        "matched_b": matched_b,
        "matched_c": matched_c,
        "rejected": rejected,
        "scanned": scanned,
        "deep_scanned": deep_n,
        "spot_rejected": light_n,
        "universe": universe,
        "pool_note": pool_note,
        "items": items,
        "notes": notes,
        "thresholds": _thresholds(),
        "partial": partial,
    }


def _resolve_universe_df(
    universe: str,
    limit: int | None,
) -> tuple[pd.DataFrame, str]:
    df_spot = _fetch_spot()
    # 候选池口径（唯一闸门）：仅 A 股主板，剔科创板 688/689 与创业板 300/301。
    # 三个初始池（large_cap / csi_div / all）统一生效，避免任一入口漏挂。
    if MAIN_BOARD_ONLY:
        df_spot = df_spot[df_spot["code"].map(_is_main_board_code)].copy()
    if universe == "csi_div":
        codes = set(_fetch_csi_dividend_codes())
        df = df_spot[df_spot["code"].isin(codes)].copy()
        pool_note = (
            f"中证红利({CSI_DIVIDEND_INDEX}) 成分股且为主板"
            "（已剔成分中的科创板/创业板，含未命中，含 PE/PB 未过）"
        )
    elif universe == "large_cap":
        cap = pd.to_numeric(df_spot["market_cap"], errors="coerce")
        df = df_spot[cap >= MIN_MARKET_CAP].copy()
        df = df.sort_values("market_cap", ascending=False)
        pool_note = "A股主板大盘（市值≥200亿，已剔科创板/创业板，含未命中）"
    else:
        df = df_spot.sort_values("market_cap", ascending=False).copy()
        pool_note = "沪深 A 股主板（已剔北交所/ST/科创板/创业板，含未命中）"
        if limit is not None and limit > 0:
            df = df.head(int(limit)).copy()
            pool_note += f"，前 {int(limit)} 只"
    return df, pool_note


def _split_deep_light(df: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    """深扫分流：满足①档（PE≤15·PB≤1.5·市值≥200亿）或②档（PE≤25·PB≤8·市值≥1000亿）前置。"""
    deep_mask = df.apply(
        lambda r: _passes_prefilter_any(r.get("pe_ttm"), r.get("pb"), r.get("market_cap")),
        axis=1,
    )
    return df.loc[deep_mask].copy(), df.loc[~deep_mask].copy()


def _merge_deep_records(df_deep: pd.DataFrame, records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if df_deep.empty:
        return []
    if not records:
        out: list[dict[str, Any]] = []
        for _, row in df_deep.iterrows():
            stub = row.copy()
            for k, v in _empty_metrics(str(row["code"])).items():
                stub[k] = v
            out.append(_row_to_item(stub))
        return out
    df_div = pd.DataFrame(records)
    merged = df_deep.merge(df_div, on="code", how="left")
    for col, default in (
        ("data_ok", False),
        ("data_note", "分红数据不足"),
        ("avg_div_yield_3y", None),
        ("last_year_yield", None),
        ("consecutive_div_years", None),
        ("payout_ratio", None),
        ("payout_soft", False),
        ("roe", None),
        ("roe_avg_3y", None),
        ("roe_report_date", None),
        ("ocf_to_np", None),
        ("profit_yoy", None),
        ("profit_yoy_period", None),
    ):
        if col not in merged.columns:
            merged[col] = default
        else:
            if col == "data_ok":
                merged[col] = merged[col].fillna(False)
            elif col == "payout_soft":
                merged[col] = merged[col].fillna(False)
            elif col == "data_note":
                merged[col] = merged[col].fillna("分红数据不足")
    return [_row_to_item(row) for _, row in merged.iterrows()]


# 简称不含「银行」「农商行」的 A 股银行（张家港行 002839 是唯一一只）
_BANK_NAME_EXCEPTIONS = ("张家港行",)


def _is_bank_row(row: dict[str, Any] | pd.Series) -> bool:
    """是否银行股 —— 用于**档位分流**（银行只走③档，非银行只走①②档）。

    按股票简称判定（``industry`` 虽已随因子库同行读入，但「银行」这个身份在
    申万三级里是「银行」二字精确名，简称判定与之等价且更省一次字符串比较）；
    这与 ``analysis.config.company_profiles.is_bank`` 的行业关键词「银行」同源。

    A 股银行简称绝大多数形如「XX银行」；农商行系为「XX农商行」；仅
    ``_BANK_NAME_EXCEPTIONS`` 例外。**两个方向都要紧**：漏判银行会让它去闯
    ①档（PB≤1.5 而不是③档的 PB≤1.0、且被要求现金流≥0.8），误判非银行为银行
    则给出一条不该存在的特赦通道 —— 好在含「银行」字样的非银行 A 股标的实际
    不存在，故按简称判定的风险集中在「漏判」，由 ``_BANK_NAME_EXCEPTIONS`` 兜住。
    """
    get = row.get if hasattr(row, "get") else (lambda k, d=None: row[k] if k in row.index else d)
    name = str(get("name") or "")
    if not name:
        return False
    return "银行" in name or "农商行" in name or name in _BANK_NAME_EXCEPTIONS


def _tier_fail_reasons(row: dict[str, Any] | pd.Series, tier: str = TIER_A) -> list[str]:
    """按指定档位规格返回未通过条件的中文标签；空列表表示该档全部通过。"""
    spec = TIER_SPECS[tier]
    reasons: list[str] = []
    get = row.get if hasattr(row, "get") else lambda k, d=None: row[k] if k in row.index else d

    if not get("data_ok", True):
        note = get("data_note") or "数据不足"
        return [str(note)]

    avg3 = _to_float(get("avg_div_yield_3y"))
    if avg3 is None:
        avg3 = _to_float(get("avg_div_yield_5y"))
    last_y = _to_float(get("last_year_yield"))
    consec = get("consecutive_div_years")
    payout = _to_float(get("payout_ratio"))
    pe = _to_float(get("pe_ttm"))
    pb = _to_float(get("pb"))
    roe = _to_float(get("roe"))
    roe_avg = _to_float(get("roe_avg_3y"))
    ocf = _to_float(get("ocf_to_np"))
    cap = _to_float(get("market_cap"))

    if consec is None or int(consec) < MIN_DIV_YEARS or int(consec) > MAX_DIV_YEARS:
        reasons.append(f"连续分红{MIN_DIV_YEARS}～{MAX_DIV_YEARS}年")
    # 行业差异化不再在单条门槛上做 in-place 放宽，而是由「档位分流」承担：
    # 银行走③档（均息 3.5%），非银行走①②档（均息 4% / 3.5%）。
    if avg3 is None or avg3 < spec["avg_yield_min"]:
        reasons.append(f"近3年均息≥{spec['avg_yield_min']:g}%")
    if last_y is None or last_y < spec["last_yield_min"]:
        reasons.append(f"近1年息≥{spec['last_yield_min']:g}%")
    payout_soft = bool(get("payout_soft", False))
    if payout is None or (payout is not None and payout < PAYOUT_NOISE_MAX):
        if not payout_soft:
            reasons.append("支付率缺失")
        # 软通过：连续分红+有现金分红，不因支付率失真判负
    else:
        if payout < spec["payout_min"] or payout > spec["payout_max"]:
            reasons.append(f"支付率{spec['payout_min']:g}%～{spec['payout_max']:g}%")
        if payout > PAYOUT_HARD_MAX:
            reasons.append("支付率≤100%")
    # PE/PB：命中硬条件（不满足标未命中，但仍在列表展示）
    if pe is None or pe <= 0 or pe > spec["pe_max"]:
        reasons.append(f"PE≤{spec['pe_max']:g}")
    if pb is None or pb <= 0 or pb > spec["pb_max"]:
        reasons.append(f"PB≤{spec['pb_max']:g}")
    if roe_avg is None or roe_avg < spec["roe_avg_min"]:
        reasons.append(f"近3年ROE均≥{spec['roe_avg_min']:g}%")
    if roe is None or roe < spec["roe_latest_min"]:
        reasons.append(f"最新ROE≥{spec['roe_latest_min']:g}%")
    # ③档跳过「经营现金流/净利」：银行存款波动使该指标失真、无可比性。
    # ①档必须严格执行（用户 2026-10-15 明确）。
    if not spec.get("skip_ocf"):
        if ocf is None or ocf < spec["ocf_min"]:
            reasons.append(f"现金流/净利≥{spec['ocf_min']:g}")
    if cap is None or cap < spec["cap_min"]:
        reasons.append(f"市值≥{spec['cap_min'] / 1e8:.0f}亿")
    return reasons


def _fail_reasons(row: dict[str, Any] | pd.Series) -> list[str]:
    """兼容旧调用：默认按第①档（普通高股息）返回未通过条件。"""
    return _tier_fail_reasons(row, TIER_A)


def _tiers_for_row(row: dict[str, Any] | pd.Series) -> tuple[str, ...]:
    """行业分流：银行只走③档（特赦档），非银行只走①②档。

    ①档标题即「普通高股息（非银行）」；②档要求 ROE≥12% 且现金流≥0.8，银行
    基本不可达、且其现金流要求与③档「跳过现金流」互斥 —— 故银行统一排到③档，
    避免出现「同一只银行在两个档位间被要求互相矛盾的条件」。
    """
    return BANK_TIERS if _is_bank_row(row) else NON_BANK_TIERS


def _evaluate_tiers(row: dict[str, Any] | pd.Series) -> tuple[str | None, str | None, list[str]]:
    """三档判定（先按行业分流，再按档内优先级）。

    返回 ``(命中档位, 最接近的未命中档位, 该档缺失条件)``：
    - 命中本行业可用档位之一 → ``(tier, None, [])``
    - 全部不满足 → ``(None, 差距更小的档位, 该档缺失条件)``，仅用于前端标注
    """
    best_tier: str | None = None
    best_fails: list[str] | None = None
    for tier in _tiers_for_row(row):
        fails = _tier_fail_reasons(row, tier)
        if not fails:
            return tier, None, []
        if best_fails is None or len(fails) < len(best_fails):
            best_tier, best_fails = tier, fails
    return None, best_tier, best_fails or []


def _passes_any_tier(row: dict[str, Any] | pd.Series) -> bool:
    return any(not _tier_fail_reasons(row, t) for t in _tiers_for_row(row))


def _apply_filters(df: pd.DataFrame) -> pd.DataFrame:
    """保留命中任一一档的行（用于单测 / 兼容）。"""
    if df.empty:
        return df.copy()
    mask = df.apply(lambda r: _passes_any_tier(r), axis=1)
    return df[mask].copy()


def _passes_hard_pe_pb(pe: Any, pb: Any) -> bool:
    """第①档估值门槛（须有效正值且 PE≤15、PB≤1.5）；不满足仍进列表。"""
    pe_v = _to_float(pe)
    pb_v = _to_float(pb)
    if pe_v is None or pe_v <= 0 or pe_v > PE_MAX:
        return False
    if pb_v is None or pb_v <= 0 or pb_v > PB_MAX:
        return False
    return True


def _passes_tier_prefilter(pe: Any, pb: Any, cap: Any, tier: str) -> bool:
    """某档的「估值 + 市值」前置：不过门者不打分红/财报接口。"""
    spec = TIER_SPECS[tier]
    pe_v = _to_float(pe)
    pb_v = _to_float(pb)
    cap_v = _to_float(cap)
    if pe_v is None or pe_v <= 0 or pe_v > spec["pe_max"]:
        return False
    if pb_v is None or pb_v <= 0 or pb_v > spec["pb_max"]:
        return False
    if cap_v is None or cap_v < spec["cap_min"]:
        return False
    return True


def _passes_prefilter_any(pe: Any, pb: Any, cap: Any) -> bool:
    """任一档的「估值 + 市值」前置通过即值得深扫分红/财报。

    **刻意不按行业分流**：快照阶段只能按简称猜行业，而漏判的代价是「新档位静默
    失效」——被判「行情未过门」的票永远不会再去拉分红。③档前置
    （PE≤15 · PB≤1.0 · 市值≥200亿）严格被①档前置（PE≤15 · PB≤1.5 · ≥200亿）
    包含，故三档取并集既不会漏扫、也不会多扫。
    """
    return any(_passes_tier_prefilter(pe, pb, cap, t) for t in TIER_SPECS)


def _prefilter_fail_labels(pe: Any, pb: Any, cap: Any) -> list[str]:
    """三档前置都不满足时，给出未过门的可读标签。"""
    spec_b = TIER_SPECS[TIER_B]
    pe_v = _to_float(pe)
    pb_v = _to_float(pb)
    cap_v = _to_float(cap)
    fails: list[str] = []
    if pe_v is None or pe_v <= 0 or pe_v > spec_b["pe_max"]:
        fails.append(f"PE≤{spec_b['pe_max']:g}")
    if pb_v is None or pb_v <= 0 or pb_v > spec_b["pb_max"]:
        fails.append(f"PB≤{spec_b['pb_max']:g}")
    if fails:
        return fails
    # 估值落在宽松档内，但①/②档的市值组合都不成立（如 PE 20~30 却不足 1000 亿）
    if cap_v is None or cap_v < TIER_SPECS[TIER_A]["cap_min"]:
        return [f"市值≥{MIN_MARKET_CAP / 1e8:.0f}亿"]
    return [
        "未达①档(PE≤15·PB≤1.5·市值≥200亿)或②档(PE≤25·PB≤8·市值≥1000亿)"
    ]


def _notes() -> list[str]:
    return [
        "候选池：仅 A 股主板（沪 600/601/603/605、深 000/001/002/003），不含科创板 688 与创业板 300",
        "三档互斥分流：非银行走①②档，银行走③档；命中任一档即入选，"
        "各档都不满足仍展示，并标注距较近档位的差距",
        "① 普通高股息（非银行）：PE≤15 · PB≤1.5 · 市值≥200亿 · 连续分红3～5年 · 近3年均息≥4% · "
        "近1年息≥3% · 支付率30%～80% · 近3年ROE均≥8% · 最新ROE≥6% · 现金流/净利≥0.8（严格执行）",
        "② 核心资产：PE≤25 · PB≤8.0 · 市值≥1000亿 · 连续分红3～5年 · 近3年均息≥3.0% · "
        "近1年息≥2% · 支付率25%～80% · 近3年ROE均≥12% · 最新ROE≥12% · 现金流/净利≥0.6",
        "③ 银行特赦：PE≤15 · PB≤1.0 · 市值≥200亿 · 连续分红3～5年 · 近3年均息≥3.5% · "
        "近1年息≥3% · 支付率25%～80% · 近3年ROE均≥8% · 最新ROE≥6% · **跳过现金流考核**",
        "银行身份按证券简称判定（含「银行」「农商行」；张家港行 002839 单列例外）——"
        "本链路无行业字段；③档只是放宽估值/股息/支付率与现金流，ROE 与连续分红照旧",
        "分红口径：东财财年归集（按报告期，中期+末期同属一个会计年度，且只认有末期(1231)的年度）",
        "股息率=该会计年度每股现金分红/现价；近3年均息=近3个完整会计年度的年均每股分红/现价；"
        "近1年息=最新完整会计年度每股分红/现价",
        "支付率=最新完整会计年度Σ派息/该年度末期基本EPS（失真或缺失时软通过）",
        POSITION_GATE_NOTE,
    ]


def _thresholds() -> dict[str, Any]:
    return {
        "avg_div_yield_3y_min": MIN_AVG_YIELD_3Y,
        "last_year_yield_min": MIN_LAST_YIELD,
        "consecutive_div_years_min": MIN_DIV_YEARS,
        "consecutive_div_years_max": MAX_DIV_YEARS,
        "payout_min": PAYOUT_MIN,
        "payout_max": PAYOUT_MAX,
        "pe_max": PE_MAX,
        "pb_max": PB_MAX,
        "roe_avg_3y_min": ROE_AVG_3Y_MIN,
        "roe_latest_min": ROE_LATEST_MIN,
        "ocf_to_np_min": OCF_NP_MIN,
        "market_cap_min_yi": MIN_MARKET_CAP / 1e8,
        # 第②档「核心资产」
        "tier_b_avg_div_yield_3y_min": MIN_AVG_YIELD_3Y_B,
        "tier_b_last_year_yield_min": MIN_LAST_YIELD_B,
        "tier_b_payout_min": PAYOUT_MIN_B,
        "tier_b_payout_max": PAYOUT_MAX_B,
        "tier_b_pe_max": PE_MAX_B,
        "tier_b_pb_max": PB_MAX_B,
        "tier_b_roe_avg_3y_min": ROE_AVG_3Y_MIN_B,
        "tier_b_roe_latest_min": ROE_LATEST_MIN_B,
        "tier_b_ocf_to_np_min": OCF_NP_MIN_B,
        "tier_b_market_cap_min_yi": MIN_MARKET_CAP_B / 1e8,
        # 第③档「银行特赦」（仅银行）
        "tier_c_avg_div_yield_3y_min": MIN_AVG_YIELD_3Y_C,
        "tier_c_last_year_yield_min": MIN_LAST_YIELD_C,
        "tier_c_payout_min": PAYOUT_MIN_C,
        "tier_c_payout_max": PAYOUT_MAX_C,
        "tier_c_pe_max": PE_MAX_C,
        "tier_c_pb_max": PB_MAX_C,
        "tier_c_roe_avg_3y_min": ROE_AVG_3Y_MIN_C,
        "tier_c_roe_latest_min": ROE_LATEST_MIN_C,
        "tier_c_market_cap_min_yi": MIN_MARKET_CAP_C / 1e8,
        "tier_c_skip_ocf": True,
        # 候选池口径自证：是否限定 A 股主板（剔科创板/创业板）
        "main_board_only": MAIN_BOARD_ONLY,
    }


def _row_to_item(row: pd.Series) -> dict[str, Any]:
    cap = _to_float(row.get("market_cap"))
    code = row.get("code")
    if code is None or (isinstance(code, float) and np.isnan(code)):
        code = ""
    code = str(code)
    avg3 = _to_float(row.get("avg_div_yield_3y"))
    if avg3 is None:
        avg3 = _to_float(row.get("avg_div_yield_5y"))
    consec = row.get("consecutive_div_years")
    tier, nearest_tier, fails = _evaluate_tiers(row)
    return {
        "code": code,
        "symbol": _to_symbol(code),
        "name": str(row.get("name") or ""),
        "price": _to_float(row.get("price")),
        "avg_div_yield_3y": avg3,
        "avg_div_yield_5y": avg3,
        "last_year_yield": _to_float(row.get("last_year_yield")),
        "consecutive_div_years": None if consec is None or (isinstance(consec, float) and np.isnan(consec)) else int(consec),
        "last_year_div": _to_float(row.get("last_year_div")),
        "payout_ratio": _to_float(row.get("payout_ratio")),
        "payout_soft": bool(row.get("payout_soft", False)),
        "roe": _to_float(row.get("roe")),
        "roe_avg_3y": _to_float(row.get("roe_avg_3y")),
        "roe_report_date": (
            None
            if row.get("roe_report_date") is None
            or (isinstance(row.get("roe_report_date"), float) and np.isnan(row.get("roe_report_date")))
            else str(row.get("roe_report_date"))
        ),
        "ocf_to_np": _to_float(row.get("ocf_to_np")),
        "profit_yoy": _to_float(row.get("profit_yoy")),
        "profit_yoy_period": (
            None
            if row.get("profit_yoy_period") is None
            or (isinstance(row.get("profit_yoy_period"), float) and np.isnan(row.get("profit_yoy_period")))
            else str(row.get("profit_yoy_period"))
        ),
        "pe_ttm": _to_float(row.get("pe_ttm")),
        "pb": _to_float(row.get("pb")),
        "market_cap": cap,
        "market_cap_yi": None if cap is None else round(cap / 1e8, 2),
        "industry": _clean_str(row.get("industry")),
        "passed": tier is not None,
        "tier": tier,
        "nearest_tier": nearest_tier,
        "is_bank": _is_bank_row(row),
        "fail_reasons": fails,
    }


def build_quick_spot_board(
    *,
    universe: str = DEFAULT_UNIVERSE,
    limit: int | None = None,
) -> dict[str, Any]:
    """仅行情：秒级可缓存上榜（估值未过门快标 + 过门标「分红计算中」）。"""
    logger.info("高股息快照：拉取行情 universe=%s", universe)
    df, pool_note = _resolve_universe_df(universe, limit)
    if df.empty:
        _set_scan_progress(running=False, phase="", planned=0, done=0, deep=0, light=0)
        return {
            "count": 0,
            "matched": 0,
            "rejected": 0,
            "scanned": 0,
            "universe": universe,
            "pool_note": pool_note + "（初始池为空）",
            "items": [],
            "notes": _notes() + [pool_note, "初始池为空"],
            "thresholds": _thresholds(),
            "partial": True,
        }
    df_deep, df_light = _split_deep_light(df)
    _set_scan_progress(
        running=True,
        phase="quick",
        planned=len(df_deep),
        done=0,
        deep=len(df_deep),
        light=len(df_light),
    )
    items: list[dict[str, Any]] = []
    if not df_light.empty:
        items.extend(_item_spot_reject(row) for _, row in df_light.iterrows())
    if not df_deep.empty:
        items.extend(_item_deep_pending(row) for _, row in df_deep.iterrows())
    return _report_from_items(
        items,
        universe=universe,
        pool_note=pool_note,
        scanned=len(df),
        deep_n=len(df_deep),
        light_n=len(df_light),
        partial=True,
    )


def screen_high_dividend_stocks(
    *,
    universe: str = DEFAULT_UNIVERSE,
    limit: int | None = None,
    on_checkpoint: Any | None = None,
) -> dict[str, Any]:
    logger.info("高股息筛选：获取 A 股实时行情…")
    df, pool_note = _resolve_universe_df(universe, limit)

    if df.empty:
        logger.warning("高股息筛选：初始池为空（行情源可能无可用价）")
        _set_scan_progress(running=False, phase="", planned=0, done=0, deep=0, light=0)
        return {
            "count": 0,
            "matched": 0,
            "rejected": 0,
            "scanned": 0,
            "universe": universe,
            "pool_note": pool_note + "（初始池为空）",
            "items": [],
            "notes": _notes() + [pool_note, "初始池为空：东财不可用且新浪现价为0时请稍后重试"],
            "thresholds": _thresholds(),
            "partial": False,
        }

    scanned = len(df)
    df_deep, df_light = _split_deep_light(df)
    _set_scan_progress(
        running=True,
        phase="split",
        planned=len(df_deep),
        done=0,
        deep=len(df_deep),
        light=len(df_light),
    )
    logger.info(
        "高股息筛选：池 %s，估值过门深扫 %s，行情未过门快标 %s",
        scanned,
        len(df_deep),
        len(df_light),
    )

    light_items = (
        [_item_spot_reject(row) for _, row in df_light.iterrows()] if not df_light.empty else []
    )

    def _checkpoint(records: list[dict[str, Any]], done: int, total: int) -> None:
        if on_checkpoint is None:
            return
        # 已完成的深扫票 + 未完成的 pending + 行情未过门
        done_codes = {str(r.get("code")) for r in records}
        pending_rows = df_deep[~df_deep["code"].astype(str).isin(done_codes)]
        deep_done = _merge_deep_records(df_deep[df_deep["code"].astype(str).isin(done_codes)], records)
        deep_pend = [_item_deep_pending(row) for _, row in pending_rows.iterrows()]
        board = _report_from_items(
            light_items + deep_done + deep_pend,
            universe=universe,
            pool_note=pool_note,
            scanned=scanned,
            deep_n=len(df_deep),
            light_n=len(df_light),
            partial=done < total,
        )
        try:
            on_checkpoint(board)
        except Exception:  # noqa: BLE001
            logger.debug("高股息 checkpoint 回调失败", exc_info=True)

    records: list[dict[str, Any]] = []
    if not df_deep.empty:
        # 带进度的深扫
        from concurrent.futures import ThreadPoolExecutor, as_completed

        pairs = list(zip(df_deep["code"].tolist(), df_deep["price"].tolist()))
        workers = min(DEEP_WORKERS, max(4, len(pairs)))
        _set_scan_progress(running=True, phase="deep", planned=len(pairs), done=0, deep=len(pairs))
        done = 0
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = {
                pool.submit(
                    _calc_div_metrics,
                    str(code),
                    float(price) if price is not None else 0.0,
                ): code
                for code, price in pairs
            }
            for fut in as_completed(futs):
                done += 1
                try:
                    m = fut.result()
                except Exception:  # noqa: BLE001
                    m = _empty_metrics(str(futs[fut]), "计算异常")
                if m:
                    records.append(m)
                _set_scan_progress(done=done)
                if done % DEEP_CHECKPOINT_EVERY == 0 or done == len(pairs):
                    logger.info("高股息深扫进度 %s/%s", done, len(pairs))
                    _checkpoint(records, done, len(pairs))

    deep_items = _merge_deep_records(df_deep, records)
    _set_scan_progress(running=False, phase="done", done=len(df_deep))
    return _report_from_items(
        light_items + deep_items,
        universe=universe,
        pool_note=pool_note,
        scanned=scanned,
        deep_n=len(df_deep),
        light_n=len(df_light),
        partial=False,
    )


def _to_symbol(code: str) -> str:
    c = str(code).zfill(6)
    if c.startswith(("5", "6", "9")):
        return f"{c}.SH"
    return f"{c}.SZ"


def _disk_path(cache_key: str) -> Path:
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in cache_key)
    return _DISK_CACHE_DIR / f"{safe}.json"


def _load_disk(cache_key: str) -> tuple[dict[str, Any] | None, float]:
    path = _disk_path(cache_key)
    if not path.is_file():
        return None, 0.0
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        ts = float(payload.get("ts") or 0.0)
        data = payload.get("data")
        if not isinstance(data, dict):
            return None, 0.0
        return data, ts
    except Exception:  # noqa: BLE001
        logger.warning("高股息磁盘缓存读取失败：%s", path, exc_info=True)
        return None, 0.0


def _save_disk(cache_key: str, data: dict[str, Any], ts: float | None = None) -> None:
    path = _disk_path(cache_key)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"ts": float(ts if ts is not None else time.time()), "key": cache_key, "data": data}
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
    except Exception:  # noqa: BLE001
        logger.warning("高股息磁盘缓存写入失败：%s", path, exc_info=True)


def _slice_report(data: dict[str, Any], top: int) -> dict[str, Any]:
    """按 top 截断下发；top 很大时返回全量（前端可本地搜索/分页）。

    下发前给③档银行附加 ``bank_rank``、给①②档附加 ``stock_rank`` 综合分
    并各自按其排序（纯展示层，不重算 composite、不影响命中判定）。
    """
    out = dict(data)
    items = _apply_bank_rank(list(out.get("items") or []))
    items = _apply_score_ranks(items)
    notes = list(out.get("notes") or [])
    if any(it.get("bank_rank") for it in items) and BANK_RANK_NOTE not in notes:
        notes.append(BANK_RANK_NOTE)
    tiers_present = {it.get("tier") for it in items if it.get("stock_rank")}
    for t in (TIER_A, TIER_B):
        if t in tiers_present:
            note = SCORE_RANK_NOTES[t]
            if note not in notes:
                notes.append(note)
    out["notes"] = notes
    matched_all = sum(1 for it in items if it.get("passed"))
    rejected_all = len(items) - matched_all
    top_n = max(1, min(int(top), 6000))
    if top_n >= len(items):
        shown = items
    else:
        passed = [it for it in items if it.get("passed")]
        failed = [it for it in items if not it.get("passed")]
        if len(passed) >= top_n:
            shown = passed[:top_n]
        else:
            shown = passed + failed[: max(0, top_n - len(passed))]
    out["items"] = shown
    out["count"] = len(shown)
    out["matched"] = matched_all
    out["rejected"] = rejected_all
    out["total_matched"] = matched_all
    return out


def _pool_wait_hint(universe: str) -> str:
    if universe == "large_cap":
        return (
            "A股主板大盘（市值≥200亿，不含科创板/创业板）：先按双档估值前置快筛"
            "（①PE≤15·PB≤1.5 或 ②PE≤25·PB≤8），仅过门者拉分红（通常 1～3 分钟）"
        )
    if universe == "csi_div":
        return f"中证红利({CSI_DIVIDEND_INDEX})内的主板成分股约 100 只，约 1～2 分钟"
    return "沪深 A 股主板市值前 N，约 1～2 分钟"


def _computing_stub(universe: str, pool_note: str = "") -> dict[str, Any]:
    if pool_note:
        note = pool_note
    elif universe == "csi_div":
        note = f"中证红利({CSI_DIVIDEND_INDEX}) 主板成分股"
    elif universe == "large_cap":
        note = "A股主板大盘（市值≥200亿）"
    else:
        note = "沪深 A 股主板"
    with _LOCK:
        prog = dict(_SCAN_PROGRESS)
    return {
        "count": 0,
        "matched": 0,
        "rejected": 0,
        "scanned": 0,
        "universe": universe,
        "pool_note": note,
        "items": [],
        "notes": _notes() + [note, _pool_wait_hint(universe), "后台筛选中，请稍候自动刷新"],
        "thresholds": _thresholds(),
        "progress": prog,
        "wait_hint": _pool_wait_hint(universe),
    }


def _store_result(
    cache_key: str,
    data: dict[str, Any],
    *,
    keep_refreshing: bool = False,
) -> None:
    now = time.time()
    with _LOCK:
        _CACHE.update(ts=now, key=cache_key, data=data)
        if keep_refreshing or data.get("partial"):
            _REFRESHING.add(cache_key)
        else:
            _REFRESHING.discard(cache_key)
    _save_disk(cache_key, data, ts=now)


def _schedule_refresh(cache_key: str, universe: str, limit: int | None) -> bool:
    """单飞后台刷新；已在跑则返回 False。

    先写行情快照（立刻有列表可看），再深扫分红并阶段性落盘。
    """
    with _LOCK:
        if cache_key in _REFRESHING:
            return False
        _REFRESHING.add(cache_key)

    def _job() -> None:
        try:
            logger.info("高股息后台筛选开始 key=%s", cache_key)
            # ① 行情快照：数秒内可缓存，避免页面一直空
            try:
                quick = build_quick_spot_board(universe=universe, limit=limit)
                if quick.get("items"):
                    _store_result(cache_key, quick, keep_refreshing=True)
                    logger.info(
                        "高股息快照已缓存 key=%s scanned=%s deep=%s",
                        cache_key,
                        quick.get("scanned"),
                        quick.get("deep_scanned"),
                    )
            except Exception:  # noqa: BLE001
                logger.exception("高股息快照失败 key=%s，继续尝试全量", cache_key)

            def _ckpt(board: dict[str, Any]) -> None:
                _store_result(cache_key, board, keep_refreshing=True)

            data = screen_high_dividend_stocks(
                universe=universe,
                limit=limit,
                on_checkpoint=_ckpt,
            )
            _store_result(cache_key, data, keep_refreshing=False)
            logger.info(
                "高股息后台筛选完成 key=%s matched=%s scanned=%s",
                cache_key,
                data.get("matched"),
                data.get("scanned"),
            )
        except Exception:  # noqa: BLE001
            logger.exception("高股息后台筛选失败 key=%s", cache_key)
            with _LOCK:
                _REFRESHING.discard(cache_key)

    threading.Thread(target=_job, name=f"hd-refresh-{cache_key}", daemon=True).start()
    return True


def scan_high_dividend(
    *,
    universe: str = DEFAULT_UNIVERSE,
    limit: int | None = None,
    refresh: bool = False,
    top: int = 50,
) -> dict[str, Any]:
    """HTTP 路径不阻塞全量 AkShare 扫描（避免 Cloudflare 524）。

    - 内存/磁盘有完整结果：立刻返回，不因过期自动重扫（须 refresh=True）
    - partial（深扫未完）：继续后台补齐
    - 冷启动无缓存：立刻返回 status=computing，后台计算，前端轮询
    """
    uni = universe if universe in UNIVERSES else DEFAULT_UNIVERSE
    # large_cap / csi_div：池内全量扫描；all：可截前 N
    if uni in ("large_cap", "csi_div"):
        lim = None
    else:
        lim = limit if limit and limit > 0 else 200
    cache_key = f"{CACHE_VERSION}:{uni}:{lim}"
    now = time.time()

    mem_data: dict[str, Any] | None = None
    mem_ts = 0.0
    refreshing = False
    with _LOCK:
        if _CACHE["data"] is not None and _CACHE["key"] == cache_key:
            mem_data = dict(_CACHE["data"])
            mem_ts = float(_CACHE["ts"] or 0.0)
        refreshing = cache_key in _REFRESHING

    disk_data, disk_ts = (None, 0.0)
    if mem_data is None:
        disk_data, disk_ts = _load_disk(cache_key)
        if disk_data is not None:
            with _LOCK:
                # 重启后灌回内存，后续请求免读盘
                if _CACHE["data"] is None or _CACHE["key"] != cache_key:
                    _CACHE.update(ts=disk_ts, key=cache_key, data=disk_data)
            mem_data, mem_ts = disk_data, disk_ts

    fresh = mem_data is not None and (now - mem_ts) < CACHE_TTL_SEC

    with _LOCK:
        prog = dict(_SCAN_PROGRESS)

    if mem_data is not None:
        partial = bool(mem_data.get("partial"))
        # 仅用户强制刷新，或深扫未完成时才后台重算；过期不自动扫
        if (refresh or partial) and not refreshing:
            _schedule_refresh(cache_key, uni, lim)
            refreshing = True
        out = _slice_report(mem_data, top)
        out["cached"] = (not refresh) and (not partial)
        out["stale"] = not fresh
        out["partial"] = partial
        out["status"] = (
            "refreshing"
            if (refresh or refreshing or partial)
            else "ready"
        )
        out["progress"] = prog
        out["wait_hint"] = _pool_wait_hint(uni)
        return out

    # 冷启动：不阻塞，后台算
    started = _schedule_refresh(cache_key, uni, lim)
    out = _slice_report(_computing_stub(uni), top)
    out["cached"] = False
    out["stale"] = False
    out["status"] = "computing"
    out["refresh_started"] = started
    out["progress"] = prog
    out["wait_hint"] = _pool_wait_hint(uni)
    return out


def invalidate_cache() -> None:
    with _LOCK:
        _CACHE.update(ts=0.0, key=None, data=None)
        _REFRESHING.clear()
    try:
        if _DISK_CACHE_DIR.is_dir():
            for p in _DISK_CACHE_DIR.glob("*.json"):
                p.unlink(missing_ok=True)
    except Exception:  # noqa: BLE001
        logger.warning("清理高股息磁盘缓存失败", exc_info=True)
