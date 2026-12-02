from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict
from typing import Any, Callable

import pandas as pd
from sqlalchemy.orm import Session

from app.analysis.base import ModuleResult, score_to_level
from app.analysis.config import (
    CASHFLOW_VETO_MESSAGE,
    CASHFLOW_VETO_REQUIRE_NEGATIVE_OCF,
    CASHFLOW_VETO_THRESHOLD,
    E_GRADE_SCORE,
    E_GRADE_SOFT_PENALTY,
    E_MID_SCORE,
    E_MID_SOFT_PENALTY,
    MODULE_WEIGHTS,
    RISK_MAX_PENALTY,
    RISK_THRESHOLD,
)
from app.analysis.sector_profile import module_weights_for, resolve_sector_profile
from app.analysis.dividend_profile import (
    CN_10Y_BOND_YIELD_PCT,
    DIVIDEND_ASSET_WACC_PCT,
    classify_dividend_asset,
    dividend_spread_signal,
    dividend_valuation_note,
)
from app.analysis.growth_quality import HIGH_GROWTH_WACC_PCT, classify_high_growth_quality
from app.analysis.growth_profile import classify_growth_stock
from app.analysis.cycle_normalized import cross_cycle_stats
from app.analysis.financials import build_financial_dataframe, industry_averages
from app.analysis.models.dcf import DCFModel
from app.analysis.models.ddm import DDMModel
from app.analysis.models.intrinsic import compute_intrinsic_value
from app.analysis.models.relative import RelativeValuation
from app.analysis.models.comps import calculate_comparable_valuation
from app.analysis.modules.profitability import _estimate_wacc_pct
from app.analysis.config.company_profiles import business_model_of, is_bank
from app.analysis.modules.cashflow import CashflowAnalyzer
from app.analysis.modules.efficiency import EfficiencyAnalyzer
from app.analysis.modules.growth import GrowthAnalyzer
from app.analysis.modules.industry import IndustryAnalyzer
from app.analysis.modules.profitability import ProfitabilityAnalyzer
from app.analysis.modules.risk import RiskAnalyzer
from app.analysis.modules.solvency import SolvencyAnalyzer
from app.database import SessionLocal
from app.services.valuation import get_valuations
from app.services.major_risk_events import COMPLIANCE_VETO_MESSAGE, detect_major_risk_events
from app.utils.symbol import SymbolError, is_etf_symbol, normalize_symbol

logger = logging.getLogger(__name__)

ANALYSIS_CACHE_TTL_SEC = 6 * 3600
ANALYSIS_BATCH_WORKERS = 4
_analysis_cache: dict[str, tuple[float, str, dict[str, Any]]] = {}
_analysis_cache_lock = threading.Lock()
ProgressCb = Callable[[int, int, str], None]


def _json_safe(obj: Any) -> Any:
    """把 numpy/pandas 标量转成原生类型，避免 Pydantic 序列化 500。"""
    if obj is None:
        return None
    # np.float64 是 float 子类，必须先于 isinstance(..., float) 处理
    mod = getattr(type(obj), "__module__", "") or ""
    item = getattr(obj, "item", None)
    if callable(item) and (mod.startswith("numpy") or mod.startswith("pandas")):
        try:
            return _json_safe(item())
        except (ValueError, TypeError):
            pass
    if isinstance(obj, (str, int, float, bool)):
        return obj
    if isinstance(obj, dict):
        return {str(k): _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_json_safe(v) for v in obj]
    try:
        if pd.isna(obj):
            return None
    except (ValueError, TypeError):
        pass
    return obj


def _module_to_dict(m: ModuleResult) -> dict:
    meta = _json_safe(m.metadata) or {}
    if meta.get("insufficient_sample"):
        return {
            "module_name": m.module_name,
            "score": None,
            "level": "N/A",
            "indicators": [],
            "warnings": m.warnings or ["N/A（样本不足）"],
            "metadata": meta,
        }
    return {
        "module_name": m.module_name,
        "score": m.score,
        "level": m.level.value,
        "indicators": [asdict(i) | {"level": i.level.value} for i in m.indicators],
        "warnings": m.warnings,
        "metadata": meta,
    }


def rating_label(score: float) -> str:
    """字母评级，含 B+ 等细档（对齐对照报告）。"""
    if score >= 85:
        return "A"
    if score >= 80:
        return "A-"
    if score >= 74:
        return "B+"
    if score >= 70:
        return "B"
    if score >= 65:
        return "B-"
    if score >= 55:
        return "C"
    if score >= 40:
        return "D"
    return "E"


RATING_ORDER = ("A", "A-", "B+", "B", "B-", "C", "D", "E")

# ── 周期陷阱（低 PE 幻觉）识别 ─────────────────────────────────────
# 强周期行业在景气高点利润暴增 → trailing PE 极低（看起来「便宜」），
# 但紧接着就是业绩下滑 + 杀估值，把低 PE 当成「低估」加分是逻辑反向。
# 判别不用 fuzz 关键词，而用三件事同时成立：
#   ① PE 历史分位 ≤ 30%（看起来便宜）
#   ② PB 历史分位 ≥ 70%（资产端并不便宜 —— 这才是周期高点的真信号：
#      市场已经按高点 ROE 抬高了 PB，便宜只体现在 PE 上）
#   ③ ROE ≥ 15%（盈利确实处于高位）
# PB 分位是这里的关键辨伪项：真周期底部（万华化学 PE分位 27/PB分位 7、
# 璞泰来 PE分位 6/PB分位 16）PE 与 PB 都在低分位，只有「PE 低 + PB 高」
# 才是盈利驱动型的假便宜。
# 只对 STRONG_CYCLICAL_INDUSTRIES 生效（**精确等于**行业名，不做子串模糊匹配），
# 折扣与现金流折减取 max 而非叠加。
CYCLE_TRAP_PE_PCT_MAX = 30.0
CYCLE_TRAP_PB_PCT_MIN = 70.0
CYCLE_TRAP_ROE_MIN = 15.0
CYCLE_TRAP_HAIRCUT = 12.0
# 跨周期口径的周期顶点判据：利润处跨周期中性利润的 1.15 倍以上 = 中高位。
# 为什么需要这条独立判据：cycle_trap_hit 要求 PB 分位 ≥70 且 ROE ≥15，
# 在 PB 分位缺失或资产端尚未被抬高时（利润顶但 PB 还没跟上）会漏判；
# 而「低 PE + 利润处周期中高位」本身就是顶点假便宜的充分证据，不依赖 PB。
CYCLE_PEAK_POSITION_MIN = 1.15
# 绝对 PE 视为「便宜」的上限（周期股口径，与 CYCLE_TRAP_PE_PCT_MAX 平行）
CYCLE_TRAP_PE_ABS_MAX = 15.0
# 估值合理性折减的全局上限（现金流折减与周期陷阱折减共用，禁止叠加）
VALUATION_HAIRCUT_MAX = 22.0

# 强周期行业名录。**取值必须精确等于快照 payload 里的 `industry` 字符串**
# （2026-09-21 线上盘点的 129 个行业名，共 5254 只全覆盖）。
# 刻意用精确匹配而非 `_cycle_kw` 那样的子串判断：子串表对真实行业名
# （特钢Ⅱ / 化学原料 / 化学制品 / 工业金属）几乎全不命中 —— 实测原
# `_cycle_kw` 只覆盖 86 只（1.6%），而 `特钢Ⅱ` 里根本没有「钢铁」二字。
# 本名单只收「产品价格周期主导盈利」的行业，不含半导体/电池等
# 兼具成长属性的板块（那类有独立的成长股估值框架）。
STRONG_CYCLICAL_INDUSTRIES = frozenset({
    # 钢铁
    "普钢", "特钢Ⅱ", "冶钢原料",
    # 有色 / 金属
    "工业金属", "小金属", "能源金属", "贵金属", "金属新材料",
    # 煤炭
    "煤炭开采", "焦炭Ⅱ",
    # 化工 / 建材
    "化学原料", "化学制品", "化学纤维", "农化制品", "塑料", "橡胶",
    "玻璃玻纤", "水泥", "非金属材料Ⅱ",
    # 石油天然气
    "炼化及贸易", "油服工程", "油气开采Ⅱ",
    # 交运（运价 / 油价周期）
    "航运港口", "航空机场",
    # 其他强周期
    "房地产开发", "造纸", "养殖业", "纺织制造",
})


def downgrade_rating(letter: str, steps: int = 1) -> str:
    """字母评级下调 steps 档（最低 E）。"""
    try:
        idx = RATING_ORDER.index(letter)
    except ValueError:
        return letter
    return RATING_ORDER[min(len(RATING_ORDER) - 1, idx + max(0, steps))]


def _penalized_module_score(score: float, *, skip_soft: bool = False) -> float:
    """低分软折价：<40 → ×0.8；<55 → ×0.95。否决维可 skip_soft 避免与降档叠罚。"""
    if skip_soft:
        return score
    if score < E_GRADE_SCORE:
        return score * E_GRADE_SOFT_PENALTY
    if score < E_MID_SCORE:
        return score * E_MID_SOFT_PENALTY
    return score


def _risk_overlap_factor(solvency_score: float | None, cashflow_score: float | None) -> float:
    """偿债/现金流已低分时，风险综合扣分再打折（去重）。返回 0~1，1 表示全额扣。"""
    overlap = 0.0
    if solvency_score is not None and solvency_score < 55:
        overlap += 0.4
    if cashflow_score is not None and cashflow_score < 55:
        overlap += 0.4
    return max(0.2, 1.0 - min(0.8, overlap))


def _cash_conversion_ok(cf: ModuleResult | None) -> bool:
    """高成长保护：要求利润含金量尚可、非纸面富贵/微利稀释。"""
    if cf is None:
        return False
    meta = cf.metadata or {}
    if meta.get("paper_wealth"):
        return False
    if meta.get("micro_profit_diluted"):
        return False
    # 分红含金量重度惩罚视为现金转化不足
    pen = meta.get("dividend_coverage_penalty")
    if pen is not None and float(pen) >= 10:
        return False
    return True


# 成长股估值软化：绝对估值越高，允许的历史分位上限越低（阶梯）。
# 软化本意是「trailing PE 因周期底部/盈利拐点暂时失真」，但该敞口曾被滥用：
# 只要 PE > 80 且分位 < 90 就把 signal 洗成「合理」，于是 603099 长白山
# （PE 80.6 / 分位 86.1）这类「绝对 + 相对双高」的票也被判「合理」。
# 改为双条件交叉：绝对估值档位决定分位门槛，双高即判「偏高」。
SOFTEN_MAX_PCTL = 90.0          # 历史常量，保留兼容既有引用
SOFTEN_PE_HIGH = 80.0           # 进入软化讨论的绝对 PE 下限
SOFTEN_PE_EXTREME = 150.0       # 绝对 PE 极端档
SOFTEN_PCTL_PE_HIGH = 80.0      # PE 80~150 档允许的分位上限
SOFTEN_PCTL_PE_EXTREME = 70.0   # PE >150 档允许的分位上限
SOFTEN_PCTL_PB = 80.0           # PB >8 档允许的分位上限


def _pick_percentile(entry: dict[str, Any]) -> float | None:
    """从相对估值条目里取历史分位（兼容多种字段名）。"""
    for k in ("percentile_5y", "percentile", "percentile_10y"):
        v = entry.get(k)
        if v is not None:
            try:
                return float(v)
            except (TypeError, ValueError):
                return None
    return None


def _apply_valuation_soften_ladder(
    rel: dict[str, Any],
    *,
    pe: float | None,
    pb: float | None,
    is_growth: bool,
    is_div: bool,
) -> None:
    """就地改写 ``rel`` 中 PE_TTM / PB 的 signal 与 note（阶梯软化）。

    仅对成长股（且非红利资产）生效；非成长股不动，避免退化成
    「PE 高 → 算成长 → 免惩罚」的自证循环。
    """
    if not is_growth or is_div:
        return
    for mk in ("PE_TTM", "PB"):
        if mk not in rel or not isinstance(rel[mk], dict):
            continue
        entry = rel[mk]
        pctl = _pick_percentile(entry)
        if mk == "PE_TTM" and pe is not None and float(pe) > SOFTEN_PE_HIGH:
            limit = (
                SOFTEN_PCTL_PE_EXTREME
                if float(pe) > SOFTEN_PE_EXTREME
                else SOFTEN_PCTL_PE_HIGH
            )
            if pctl is not None and pctl >= limit:
                entry["signal"] = "偏高"
                entry["note"] = (
                    f"PE {float(pe):.0f}x 且历史分位 {pctl:.0f}%（≥{limit:.0f}%）"
                    "已处双高区间：成长预期已被充分定价，不再适用成长股软化口径"
                )
            else:
                entry["signal"] = "合理"
                entry["growth_percentile_softened"] = True
                entry["note"] = (
                    f"PE {float(pe):.0f}x 为周期底部/高增长特征，"
                    "trailing PE 失真，参考 PS/营收增速/毛利率"
                    + (f"（历史分位 {pctl:.0f}% < {limit:.0f}%）" if pctl is not None else "")
                )
        elif mk == "PB" and pb is not None and float(pb) > 8:
            if pctl is not None and pctl >= SOFTEN_PCTL_PB:
                entry["signal"] = "偏高"
                entry["note"] = (
                    f"PB {float(pb):.1f}x 且历史分位 {pctl:.0f}%"
                    f"（≥{SOFTEN_PCTL_PB:.0f}%）已处双高区间：不再适用成长股软化口径"
                )
            else:
                entry["signal"] = "合理"
                entry["growth_percentile_softened"] = True
                entry["note"] = (
                    f"PB {float(pb):.1f}x 为成长股/周期底部特征，"
                    "参考技术壁垒（毛利率）与赛道景气度"
                    + (f"（历史分位 {pctl:.0f}% < {SOFTEN_PCTL_PB:.0f}%）" if pctl is not None else "")
                )


def cycle_trap_hit(
    pe_pct: float | None,
    pb_pct: float | None,
    roe: float | None,
) -> bool:
    """周期景气高点的「低 PE 幻觉」判据。

    三件事同时成立才算：
      ① PE 历史分位 ≤ CYCLE_TRAP_PE_PCT_MAX（看起来便宜）
      ② PB 历史分位 ≥ CYCLE_TRAP_PB_PCT_MIN（资产端并不便宜）
      ③ ROE ≥ CYCLE_TRAP_ROE_MIN（盈利确实在高位）

    ②是关键辨伪项：真周期底部（盈利差、ROE 低、市场给低 PB）时 PE 与 PB
    都在低分位；只有「PE 低分位 + PB 高分位 + 高 ROE」才说明便宜来自盈利
    高点而非资产便宜 —— 这正是后续要被杀估值的位置。
    任一输入缺失即返回 False（不猜、不给缺失数据加权）。
    """
    if pe_pct is None or pb_pct is None or roe is None:
        return False
    return (
        float(pe_pct) <= CYCLE_TRAP_PE_PCT_MAX
        and float(pb_pct) >= CYCLE_TRAP_PB_PCT_MIN
        and float(roe) >= CYCLE_TRAP_ROE_MIN
    )


def cycle_peak_trap_hit(
    pe_pct: float | None,
    pe_abs: float | None,
    position_ratio: float | None,
) -> bool:
    """「低 PE + 利润处周期中高位」= 顶点假便宜（跨周期口径）。

    与 ``cycle_trap_hit`` 的分工：后者是「PE 低分位 + PB 高分位 + 高 ROE」的
    资产端三角验证；本函数只看盈利端 —— 只要 PE 看着便宜（历史分位 ≤30% 或
    绝对 PE ≤15）**且**当前利润已高于跨周期中性利润（position ≥1.15×），
    就判定「便宜来自周期顶点」而非「资产便宜」。两条判据互补，调用方取 OR。
    任一输入缺失即返回 False（不猜、不给缺失数据加权）。
    """
    if position_ratio is None:
        return False
    try:
        if float(position_ratio) < CYCLE_PEAK_POSITION_MIN:
            return False
    except (TypeError, ValueError):
        return False
    cheap = (pe_pct is not None and float(pe_pct) <= CYCLE_TRAP_PE_PCT_MAX) or (
        pe_abs is not None and 0 < float(pe_abs) <= CYCLE_TRAP_PE_ABS_MAX
    )
    return bool(cheap)


class FundamentalEngine:
    """基本面分析总引擎。"""

    def __init__(self, weights: dict[str, float] | None = None):
        self.weights = weights or dict(MODULE_WEIGHTS)
        self.analyzers = {
            "profitability": ProfitabilityAnalyzer(),
            "growth": GrowthAnalyzer(),
            "cashflow": CashflowAnalyzer(),
            "solvency": SolvencyAnalyzer(),
            "efficiency": EfficiencyAnalyzer(),
            "risk": RiskAnalyzer(),
            "industry": IndustryAnalyzer(),
        }

    def run_full_analysis(
        self,
        symbol: str,
        db: Session | None = None,
        **kwargs,
    ) -> dict[str, Any]:
        sym = normalize_symbol(symbol)
        if is_etf_symbol(sym):
            return skipped_etf_report(sym)

        market: dict[str, Any] = {}
        fin_df = pd.DataFrame()
        meta: dict[str, Any] = {}

        def _load_fin() -> tuple[pd.DataFrame, dict[str, Any]]:
            return build_financial_dataframe(sym)

        def _load_quotes() -> dict[str, Any]:
            try:
                vals = get_valuations([sym], db=None, include_history=True)
                return vals[0] if vals else {}
            except Exception:
                return {}

        def _load_risks() -> dict[str, Any]:
            try:
                return detect_major_risk_events(sym)
            except Exception as e:
                logger.warning("major risk scan failed for %s: %s", sym, e)
                return {"fatal": False, "events": [], "event_count": 0, "message": ""}

        with ThreadPoolExecutor(max_workers=3) as pool:
            f_fin = pool.submit(_load_fin)
            f_mkt = pool.submit(_load_quotes)
            f_risk = pool.submit(_load_risks)
            fin_df, meta = f_fin.result()
            market = f_mkt.result() or {}
            major_risks = f_risk.result() or {}

        meta["symbol"] = sym

        # 股息率单一来源（铁律 9：同一判定不得两处各算）：东财估值接口失败时
        # 用真实分红/股价回退，必须在 ctx 构建前完成。盈利/风险/现金流模块经
        # ctx 拿 dividend_yield，估值模块经 market 拿；若回退只写在 _run_valuation
        # 里，东财失败时会出现三方矛盾——盈利模块判「非红利」（WACC 7%、
        # ROIC<WACC 成立）+ 估值模块判「红利」（四因子框架高分）+ 长线信号
        # 「红利龙头底仓」，并连带触发价值陷阱一票否决锁 28
        # （海螺水泥 600585 2026-09-20 线上实测事故：同代码本地 73.4 B / 线上 60.7 C）。
        if market.get("dividend_yield") is None:
            div_meta = meta.get("dividend") or {}
            d0 = div_meta.get("d0")
            price = market.get("price")
            if d0 and price and float(price) > 0:
                market["dividend_yield"] = round(float(d0) / float(price) * 100, 2)
                logger.info(
                    "[%s] 股息率回退计算: D0=%.2f/股价=%.2f=%.2f%%",
                    sym, float(d0), float(price), float(market["dividend_yield"]),
                )

        # PE_TTM：亏损不输出负 PE；尽量与年报成长窗口对齐，避免「净利+472% vs PE−64」打架
        self._sanitize_market_pe(market, meta, fin_df)

        symbol_roe = meta.get("latest_roe")
        if symbol_roe is None and not fin_df.empty and "roe" in fin_df.columns:
            symbol_roe = float(fin_df["roe"].iloc[-1])

        # 微利稀释闸门判据（cashflow.py MICRO_PROFIT_*）：最新报告期净利率百分数。
        # 现金流模块在模块循环内运行，无法读取「盈利模块算完后」才知道的值，
        # 因此这里直接从 fin_df 取（与盈利模块 dupont.net_margin 同源同口径：
        # net_profit / revenue 的最新一期），保证两处一致且不依赖模块顺序。
        net_margin_pct: float | None = None
        if (
            not fin_df.empty
            and "net_profit" in fin_df.columns
            and "revenue" in fin_df.columns
        ):
            _rev_latest = fin_df["revenue"].dropna()
            _np_latest = fin_df["net_profit"].dropna()
            if len(_rev_latest) and len(_np_latest) and float(_rev_latest.iloc[-1]) != 0:
                net_margin_pct = (
                    float(_np_latest.iloc[-1]) / float(_rev_latest.iloc[-1]) * 100.0
                )

        ctx = {
            "debt_ratio": meta.get("debt_ratio"),
            "debt_ratio_estimated": meta.get("debt_ratio_estimated", False),
            "debt_ratio_period": meta.get("debt_ratio_period"),
            "debt_ratio_scope": meta.get("debt_ratio_scope"),
            "revenue_yoy": meta.get("revenue_yoy"),
            "profit_yoy": meta.get("profit_yoy"),
            "profit_yoy_forward": meta.get("profit_yoy_forward"),
            "profit_yoy_extreme": bool(meta.get("profit_yoy_extreme")),
            "ocf_per_share": meta.get("ocf_per_share"),
            # 微利稀释闸门判据（cashflow.py MICRO_PROFIT_*）：最新报告期净利率百分数。
            "net_margin": net_margin_pct,
            "latest_roe": meta.get("latest_roe"),
            "latest_report": meta.get("latest_report"),
            "annual_dates": meta.get("annual_dates") or meta.get("report_dates") or [],
            "balance_sheet": meta.get("balance_sheet") or {},
            "interest_bearing_ratio": meta.get("interest_bearing_ratio"),
            "interest_bearing_debt": meta.get("interest_bearing_debt"),
            "short_term_borrowings": meta.get("short_term_borrowings"),
            "current_ratio": meta.get("current_ratio"),
            "quick_ratio": meta.get("quick_ratio"),
            "symbol_roe": symbol_roe,
            # 各模块依赖 symbol 做公司画像/商业模式/同业匹配，此前漏传导致
            # 只能靠「名称」命中画像（商络电子有画像所以正常），
            # 而无画像的同类公司（深圳华强等）一律识别不到分销模式。
            "symbol": sym,
            "industry": meta.get("industry") or "",
            "name": meta.get("name") or market.get("name") or "",
            "audit_opinion": major_risks.get("audit_opinion_hint") or "标准无保留",
            "pledge_ratio": major_risks.get("pledge_ratio") or 0,
            "pledge_invalid": bool(major_risks.get("pledge_invalid")),
            "major_risk_events": major_risks.get("events") or [],
            "survival_released_labels": major_risks.get("released_labels") or [],
            "survival_released_count": int(major_risks.get("survival_released_count") or 0),
            "observe_risk_events": major_risks.get("observe_events") or [],
            "risk_released": bool(major_risks.get("risk_released")),
            "risk_lock_commitment": bool(major_risks.get("risk_lock_commitment")),
            "risk_release_type": major_risks.get("risk_release_type") or "",
            # 减持窗口期倒计时 + 大宗交易折价率（供 risk 模块计价、前端展示）
            "reduce_window": major_risks.get("reduce_window"),
            "reduce_remaining_days": major_risks.get("reduce_remaining_days"),
            "in_reduce_window": bool(major_risks.get("in_reduce_window")),
            "latest_block_trade": major_risks.get("latest_block_trade"),
            "block_trades": major_risks.get("block_trades") or [],
            "latest_cash_ratio": meta.get("latest_cash_ratio"),
            "latest_cash_ratio_source": meta.get("latest_cash_ratio_source"),
            "eps": meta.get("eps"),
            "deducted_net_profit": meta.get("deducted_net_profit"),
            "parent_net_profit": meta.get("parent_net_profit"),
            "deducted_yoy_pct": meta.get("deducted_yoy_pct"),
            # 上年同期归母净利：growth 模块「扭亏型伪成长」检测的同比分母。
            # 同期对同期（中报对去年中报），由 financials 统一产出，模块侧只消费。
            "last_year_net_profit": meta.get("last_year_net_profit"),
            "last_year_deducted_net_profit": meta.get("last_year_deducted_net_profit"),
            "single_quarter": meta.get("single_quarter"),
            "ar_metrics": meta.get("ar_metrics"),
            # 营运效率跟踪（应收周转天数变化率 / 存货营收比），供 efficiency
            # 模块做利润侵蚀预警。口径由 financials._ops_efficiency_from_sina
            # 统一产出（同期对同期），模块侧只消费不重算。
            "ops_efficiency": meta.get("ops_efficiency"),
            "payout_ratio_pct": meta.get("payout_ratio_pct"),
            "dividend_info": meta.get("dividend"),
            "interim_balance_sheet": meta.get("interim_balance_sheet"),
            "dividend_yield": market.get("dividend_yield"),
            "pe_ttm": market.get("pe_ttm"),
            # PB 供「周期底部反转」判定用（growth_profile.CYCLE_TROUGH_PB_MAX）：
            # 周期底部 E→0 时 PE 失效，必须用 PB 判断市场是否已定价衰退。
            # 传给所有模块是为了让各处的 classify_growth_stock 得到同一结论
            # （同一判定不在两处各算、不产生两个 is_growth）。
            "pb": market.get("pb"),
            "latest_gross_margin": meta.get("latest_gross_margin"),
            # 跨周期年度归母净利序列（1231 口径，financials 单一来源）：
            # 供成长模块判定「单期顶点增速是否获跨周期记录证实」。
            "cycle_annual_profit": meta.get("cycle_annual_profit"),
            "industry_avg": industry_averages(meta.get("industry", ""), meta.get("latest_report")),
            **kwargs,
        }

        # 行业口径隔离（模块跑之前）：金融/地产先关掉通用 FCF 等错口径
        _name_s = str(meta.get("name") or market.get("name") or "")
        _ind_s = str(meta.get("industry") or "")
        sector_early = resolve_sector_profile(
            industry=_ind_s, name=_name_s, symbol=sym
        )
        ctx["sector_kind"] = sector_early.kind
        ctx["disable_generic_fcf"] = sector_early.disable_generic_fcf
        meta["_sector_early"] = sector_early.to_dict()

        module_results: dict[str, ModuleResult] = {}
        for name, analyzer in self.analyzers.items():
            module_results[name] = analyzer.analyze(fin_df, **ctx)

        cf = module_results.get("cashflow")
        # 成长模块已算出规范的 3 年净利 CAGR 与 V 型拐点标记，预先写回 meta，
        # 供估值模块复用。否则估值模块自行用 pct_change(3) 粗算（把「3 年累计
        # 变动」当 CAGR，且基期为负时得出无意义的负值），会与引擎后文
        # classify_growth_stock 的结论互相矛盾——表现为估值 rationale 声称
        # 「以 PEG/PS 为主」但 PEG 从未进入构成（深圳华强即如此）。
        _gm = module_results.get("growth")
        if _gm is not None:
            meta["_growth_cagr_3y"] = _gm.metadata.get("profit_cagr_3y")
            meta["_growth_v_shape"] = bool(_gm.metadata.get("v_shape"))
            meta["_growth_marginal_recovery"] = bool(_gm.metadata.get("marginal_recovery"))
            # 银行：最新期（常为 H1）净利同比改善应体现在成长分，避免只看年报低增速
            if sector_early.kind == "bank":
                _py = meta.get("profit_yoy")
                try:
                    _py_f = float(_py) if _py is not None else None
                except (TypeError, ValueError):
                    _py_f = None
                if _py_f is not None and _py_f >= 3.0 and float(_gm.score) < 78.0:
                    _lifted = min(78.0, max(float(_gm.score), float(_gm.score) + 5.0))
                    if _lifted > float(_gm.score):
                        _gm.score = round(_lifted, 1)
                        _gm.level = score_to_level(_gm.score)
                        _gm.metadata["bank_interim_yoy_lift"] = True
                        _gm.metadata["bank_interim_profit_yoy"] = _py_f
                        _gm.warnings.append(
                            f"银行最新期净利同比+{_py_f:.2f}%已计入成长分"
                            f"（低增长常态，权重已降；不可线性外推）"
                        )
        # 净利率已在算 ctx 前由 fin_df 直接算出并透传（见上方 net_margin_pct），
        # 此处仅把百分数口径写回现金流 metadata 留痕，便于报告自证闸门判据。
        if cf is not None and net_margin_pct is not None:
            cf.metadata["net_margin_pct"] = net_margin_pct
        valuation = self._run_valuation(
            fin_df,
            market,
            meta,
            db=db,
            cashflow_score=cf.score if cf is not None else None,
            skip_cf_haircut=sector_early.skip_valuation_cf_haircut,
        )
        val_score = float(valuation.get("composite_valuation_score", 50.0))

        # ── 成长股识别（权重分轨前完成，保证画像一致）────────────────
        growth_mod = module_results.get("growth")
        prof_mod = module_results.get("profitability")
        _is_div_hint = bool((valuation or {}).get("is_dividend_asset")) if valuation else False
        gs = classify_growth_stock(
            symbol=sym,
            gross_margin_pct=(
                growth_quality.gross_margin_pct
                if (growth_quality := (valuation.get("growth_quality") or {}))
                else None
            ),
            revenue_yoy=meta.get("revenue_yoy"),
            profit_yoy=meta.get("profit_yoy"),
            profit_cagr_3y=float(growth_mod.metadata.get("profit_cagr_3y") or -99)
            if growth_mod
            else None,
            pe_ttm=market.get("pe_ttm"),
            pb=market.get("pb"),
            is_v_shape=bool(growth_mod.metadata.get("v_shape")) if growth_mod else False,
            is_marginal_recovery=bool(growth_mod.metadata.get("marginal_recovery"))
            if growth_mod
            else False,
            is_high_growth_quality=bool(valuation.get("is_high_growth_quality")),
            is_dividend_asset=_is_div_hint,
        )
        if prof_mod is not None:
            prof_mod.metadata["is_growth_stock"] = gs.get("is_growth_stock")
            prof_mod.metadata["growth_stock_tier"] = gs.get("tier")

        from app.analysis.cyclical_profile import classify_cyclical_stock

        _is_growth_for_w = bool(gs.get("is_growth_stock")) or bool(
            valuation.get("is_high_growth_quality")
        )
        _cyc_cls = classify_cyclical_stock(
            symbol=sym,
            industry=_ind_s,
            pe_ttm=market.get("pe_ttm"),
            profit_cagr_3y=(
                float(_gm.metadata.get("profit_cagr_3y"))
                if _gm is not None and _gm.metadata.get("profit_cagr_3y") is not None
                else None
            ),
            profit_yoy=meta.get("profit_yoy"),
            is_dividend_asset=_is_div_hint,
            is_growth_stock=_is_growth_for_w,
        )
        sector = resolve_sector_profile(
            industry=_ind_s,
            name=_name_s,
            symbol=sym,
            is_dividend_asset=_is_div_hint,
            is_growth_stock=_is_growth_for_w,
            is_cyclical=bool(_cyc_cls.get("is_cyclical")),
        )
        active_weights = module_weights_for(sector)

        # 对照报告：盈利/成长/偿债/现金流/估值 加权；效率与行业仅展示。
        # 低分软折价；现金流否决维不再叠软折价。
        #
        # 造血闸门（口径 C，2026-10-14）：现金流模块低分是否「触发否决降档」需同时
        # 看经营现金流是否为负。此处先算好，供合成侧（是否跳过敏折价）与下方否决块
        # 共用**同一个判定**，避免两处各算导致口径分叉（铁律 5）。
        _ocf_ps_raw_c = meta.get("ocf_per_share")
        try:
            _ocf_ps_c: float | None = (
                None if _ocf_ps_raw_c is None else float(_ocf_ps_raw_c)
            )
        except (TypeError, ValueError):
            _ocf_ps_c = None
        _ocf_negative_c = _ocf_ps_c is not None and _ocf_ps_c < 0.0
        _veto_allowed_c = (
            (not CASHFLOW_VETO_REQUIRE_NEGATIVE_OCF) or _ocf_negative_c
        )

        def _compose(v_score: float, weights: dict[str, float] | None = None) -> float:
            wmap = weights or active_weights
            composite = 0.0
            weight_sum = 0.0
            cf_mod = module_results.get("cashflow")
            sol_mod = module_results.get("solvency")
            for name, w in wmap.items():
                if name == "valuation":
                    composite += _penalized_module_score(v_score) * w
                    weight_sum += w
                    continue
                result = module_results.get(name)
                if result is None:
                    continue
                # 现金流将触发否决降档时，合成侧不再 ×0.8，避免双重惩罚。
                # 口径 C：只有「模块分低 **且** 经营现金流为负」才算真否决；
                # 否则仍照常吃软折价，不给出「既不否决、又不折价」的免检通道。
                skip = (
                    name == "cashflow"
                    and result.score < CASHFLOW_VETO_THRESHOLD
                    and not sector.soft_cashflow_veto
                    and _veto_allowed_c
                )
                composite += _penalized_module_score(result.score, skip_soft=skip) * w
                weight_sum += w
            if weight_sum > 0:
                composite /= weight_sum
            risk = module_results["risk"]
            if risk.score < RISK_THRESHOLD:
                risk_gap = (RISK_THRESHOLD - risk.score) / RISK_THRESHOLD
                overlap = _risk_overlap_factor(
                    sol_mod.score if sol_mod is not None else None,
                    cf_mod.score if cf_mod is not None else None,
                )
                composite *= 1.0 - RISK_MAX_PENALTY * overlap * max(0.0, min(1.0, risk_gap))
            return round(max(0.0, min(100.0, composite)), 1)

        composite = _compose(val_score)

        # ── 短板惩罚：任一子项（含营运效率/行业/风险）<60 → 综合分封顶 <A ──
        _has_d_grade = val_score < 60.0
        for _mr in module_results.values():
            if _mr is not None and float(_mr.score) < 60.0:
                _has_d_grade = True
                break
        if _has_d_grade:
            composite = min(composite, 79.9)

        # ── 极端增速：风险预警与成长性联动，禁止风险维虚高满分稀释短板 ──
        _yoy_raw = meta.get("profit_yoy")
        _growth_extreme = bool(meta.get("profit_yoy_extreme")) or (
            _yoy_raw is not None and abs(float(_yoy_raw)) > 300.0
        )
        if _growth_extreme:
            _risk_mod = module_results["risk"]
            _risk_s = float(_risk_mod.score)
            _risk_capped = min(_risk_s, 75.0)
            # 展示分与计入口径一致：雷达/模块列表显示封顶后的 75，不再并陈 100·A
            if _risk_capped < _risk_s:
                _risk_mod.score = _risk_capped
                _risk_mod.level = score_to_level(_risk_capped)
                _risk_mod.metadata["score_capped_at"] = 75.0
                _risk_mod.metadata["score_cap_reason"] = "极端增速联动封顶75"
                _risk_mod.metadata["score_raw_before_cap"] = _risk_s
            composite = round(composite * 0.85 + _risk_capped * 0.15, 1)
            if _has_d_grade:
                composite = min(composite, 79.9)
            all_warnings_pending = (
                f"净利同比{float(_yoy_raw):+.0f}% 属极端增速，不可线性外推；"
                f"风险预警已按75计入（展示分同步封顶）、综合分已短板封顶"
                if _yoy_raw is not None
                else "极端增速：风险预警已按75计入（展示分同步封顶）、综合分已短板封顶"
            )
            # 稍后并入 all_warnings（此处先挂 meta，避免前移声明）
            meta["_growth_extreme_composite_note"] = all_warnings_pending

        letter = rating_label(composite)

        # ── 高成长保护：须利润含金量/现金转化尚可，防伪成长抬分 ──
        prof_s = module_results.get("profitability")
        growth_s = module_results.get("growth")
        cf_s = module_results.get("cashflow")
        growth_protect_note = ""
        if (
            prof_s is not None
            and prof_s.score >= 85
            and growth_s is not None
            and growth_s.score >= 85
            and cf_s is not None
            and cf_s.score <= 60
            and composite < 70
        ):
            if _cash_conversion_ok(cf_s):
                composite = 70.0
                letter = rating_label(composite)
                growth_protect_note = "高成长+现金转化尚可，综合分保护至 70"
            else:
                growth_protect_note = "高成长但现金转化弱，不触发综合分保护"

        # 价值陷阱：E 档 / ROIC<WACC / ST·退市·连续亏损 → 估值分锁定 ≤28
        val_score, valuation, composite, letter = self._apply_value_trap_veto(
            val_score,
            valuation,
            composite,
            letter,
            module_results,
            name=str(meta.get("name") or market.get("name") or ""),
            industry=_ind_s,
            disable_roic_trap=sector.disable_roic_wacc_trap,
            compose_fn=_compose,
        )

        all_warnings: list[str] = []
        for r in module_results.values():
            all_warnings.extend(r.warnings)
        _ext_note = meta.pop("_growth_extreme_composite_note", None)
        if _ext_note:
            all_warnings.append(str(_ext_note))
        _pe_note = meta.pop("_pe_align_warning", None)
        if _pe_note:
            all_warnings.append(str(_pe_note))
        # 模块间可能重复同一提示（如应收恶化），按原文去重保序
        _seen_w: set[str] = set()
        deduped: list[str] = []
        for w in all_warnings:
            if w and w not in _seen_w:
                _seen_w.add(w)
                deduped.append(w)
        all_warnings = deduped

        # ── 风险阈值标签：≤2条→风险可控，3-4→风险中等，≥5→风险较高 ──
        risk_warning_count = len(all_warnings)
        if risk_warning_count <= 2:
            risk_level_label = "风险可控"
        elif risk_warning_count <= 4:
            risk_level_label = "风险中等"
        else:
            risk_level_label = "风险较高"

        if valuation.get("value_trap_veto") and valuation.get("value_trap_message"):
            msg = str(valuation["value_trap_message"])
            if msg not in all_warnings:
                all_warnings.insert(0, msg)

        cashflow_veto = False
        # 造血闸门判定已在 _compose 之前算好（_veto_allowed_c / _ocf_ps_c），此处复用，
        # 不重复计算（铁律 5）。
        # 区别「真·造血失效」与「仅 FCF 覆盖分红弱」：只有前者构成「现金流不合格」。
        if (
            cf is not None
            and cf.score < CASHFLOW_VETO_THRESHOLD
            and not sector.soft_cashflow_veto
            and _veto_allowed_c
        ):
            cashflow_veto = True
            letter = downgrade_rating(letter, 1)
            if CASHFLOW_VETO_MESSAGE not in all_warnings:
                all_warnings.insert(0, CASHFLOW_VETO_MESSAGE)
            if _ocf_ps_c is not None:
                _ocf_note = (
                    f"现金流否决依据：经营现金流为负（每股经营现金流量 "
                    f"{_ocf_ps_c:.3f} 元）"
                )
                if _ocf_note not in all_warnings:
                    all_warnings.append(_ocf_note)
        elif (
            cf is not None
            and cf.score < CASHFLOW_VETO_THRESHOLD
            and not sector.soft_cashflow_veto
            and not _veto_allowed_c
        ):
            # 模块分低但经营现金流为正/缺失 → 只留低分与既有扣分，不降档
            if _ocf_ps_c is None:
                _hold_note = (
                    "现金流模块得分偏低，但每股经营现金流量数据不可得，"
                    "未触发否决降档（留痕待核）"
                )
            else:
                _hold_note = (
                    f"现金流模块得分偏低（{cf.score:.0f}分），但经营现金流为正"
                    f"（每股 {_ocf_ps_c:.3f} 元），FCF 覆盖偏弱属质量问题，"
                    f"不按「现金流不合格」否决降档"
                )
            if _hold_note not in all_warnings:
                all_warnings.append(_hold_note)
        elif (
            cf is not None
            and cf.score < CASHFLOW_VETO_THRESHOLD
            and sector.soft_cashflow_veto
        ):
            note = f"{sector.label}不适用通用现金流否决（口径隔离）"
            if note not in all_warnings:
                all_warnings.append(note)

        if growth_protect_note and growth_protect_note not in all_warnings:
            all_warnings.append(growth_protect_note)

        # 生存级重大风险：顶部红灯，强制 E；观察级仅警告/扣分，不熔断
        compliance_veto = bool(major_risks.get("fatal"))
        if compliance_veto:
            letter = "E"
            composite = min(composite, 25.0)
            if COMPLIANCE_VETO_MESSAGE not in all_warnings:
                all_warnings.insert(0, COMPLIANCE_VETO_MESSAGE)
            for ev in major_risks.get("events") or []:
                line = f"【{ev.get('label')}】{ev.get('notice_date') or ''} {ev.get('title') or ''}".strip()
                if line and line not in all_warnings:
                    all_warnings.insert(1, line)
            valuation = dict(valuation)
            if val_score > 28.0:
                valuation["valuation_score_base"] = round(val_score, 1)
                valuation["composite_valuation_score"] = 28.0
                val_score = 28.0
            valuation["value_trap_veto"] = True
            valuation["value_trap_message"] = COMPLIANCE_VETO_MESSAGE
            base_r = valuation.get("valuation_rationale") or ""
            valuation["valuation_rationale"] = (
                (base_r + "；" if base_r else "")
                + "合规/生存风险一票否决，财务与相对估值仅作参考"
            )
            if module_results.get("risk") is not None:
                module_results["risk"].metadata["compliance_veto"] = True

        # 生存级风险的解除留痕：已撤销/已消除的生存级事项不再一票否决，
        # 但必须在报告里显式呈现解除依据（否则用户无法判断"低分是否已过时"）。
        released_survival = major_risks.get("events_released") or []
        if released_survival:
            rel_lines = [
                (
                    f"〔已解除〕【{ev.get('label')}】"
                    f"{ev.get('release_date') or ''} {ev.get('release_title') or ''}"
                    f"（原风险公告 {ev.get('notice_date') or '日期未披露'}）"
                ).strip()
                for ev in released_survival
            ]
            for line in reversed(rel_lines):
                if line and line not in all_warnings:
                    all_warnings.insert(0, line)

        observe_events = major_risks.get("observe_events") or []
        if observe_events and not compliance_veto:
            obs_msg = major_risks.get("observe_message") or "命中观察级风险，警惕情绪杀跌"
            if obs_msg not in all_warnings:
                all_warnings.insert(0, obs_msg)
            for ev in observe_events:
                line = f"〔观察〕【{ev.get('label')}】{ev.get('notice_date') or ''} {ev.get('title') or ''}".strip()
                if line and line not in all_warnings:
                    all_warnings.append(line)
            # 观察级软扣分：综合分下调，但不强制 E、不触发价值陷阱
            composite = round(max(0.0, composite - min(30.0, 8.0 * len(observe_events))), 1)
            letter = rating_label(composite)

        pr = major_risks.get("pledge_ratio")
        if pr is not None and module_results.get("risk") is not None:
            module_results["risk"].metadata["pledge_ratio"] = pr
            module_results["risk"].metadata["pledge_invalid"] = bool(
                major_risks.get("pledge_invalid")
            )
        peer_sample_ok = bool(valuation.get("peer_sample_ok"))
        ind = module_results.get("industry")
        if ind is not None and ind.metadata.get("insufficient_sample"):
            peer_sample_ok = False
        show_pe_pct = market.get("pe_percentile") if peer_sample_ok else None
        show_pb_pct = market.get("pb_percentile") if peer_sample_ok else None

        # ── 五维雷达 + 多空判断 ──────────────────────────────────
        def _bull_bear(score: float) -> str:
            if score >= 70:
                return "看多"
            if score >= 45:
                return "中性"
            if score >= 30:
                return "偏空"
            return "看空"

        # 五维（前端雷达图用）
        dim_scores = {
            "盈利能力": module_results["profitability"].score,
            "成长性": module_results["growth"].score,
            "现金流质量": module_results["cashflow"].score,
            "偿债能力": module_results["solvency"].score,
            "估值合理性": val_score,
        }

        # 短期观点：DDM安全边际 + 股息率支撑 + 成长边际修复 + PE水平
        ddm_scenarios = valuation.get("ddm", {}).get("scenarios", []) if valuation else []
        mid_mos = 0.0
        for sc in ddm_scenarios:
            if sc.get("name") == "中性" and sc.get("margin_of_safety_pct") is not None:
                mid_mos = float(sc["margin_of_safety_pct"])
                break
        price_v = market.get("price") or 0
        pe_v = market.get("pe_ttm") or 0
        dy_v = market.get("dividend_yield") or 0

        short_score = 50
        short_signals: list[str] = []
        if mid_mos >= 0:
            short_score += 15
            short_signals.append(f"DDM中性安全边际+{mid_mos:.0f}%")
        else:
            short_score -= 10
            short_signals.append(f"DDM中性安全边际{mid_mos:.0f}%")
        if dy_v >= 4:
            short_score += 10
            short_signals.append(f"股息率{dy_v:.1f}%有支撑")
        if module_results["growth"].score >= 75:
            short_score += 10
            short_signals.append("成长边际修复")
        if module_results["cashflow"].score >= 80:
            short_score += 8
            short_signals.append("现金流健康")
        if pe_v >= 18:
            short_score -= 10
            short_signals.append(f"PE {pe_v:.1f}偏高压制")
        short_score = max(0, min(100, short_score))

        # 中长期观点：ROE + 偿债 + 分红承诺 + 资产注入 + 红利属性
        #
        # 【2026-10-14 修复】原实现有两个缺陷（中国建筑 601668 实测暴露）：
        #   ① 文案硬编码「分红承诺≥65%」——只要 classify_dividend_asset 判真就写。
        #      而该类判定在 observe 档**不看分红率**（股息率 3.8%+PE≤25 即可命中），
        #      于是 payout 仅 28.7% 的中国建筑也显示「分红承诺≥65%」，
        #      与同一 payload 里 valuation.relative.分红比例.current=28.7 直接打架。
        #   ② 红利加分完全不读「分红含金量」（现金流模块 E 级、已扣 15 分）与
        #      cashflow_veto / 存贷双高，导致现金流已判不合格的票仍拿
        #      +12/+8 红利加分并打上「红利龙头底仓」。
        # 现改为：文案从真实 payout 生成；含金量过低或现金流被否决时不给红利加分、
        # 不打龙头标签，并收敛 long_score。
        #
        # 注意：long_score 是「信号」不是评分，不参与 composite_score（铁律 10）。
        # 本处只收敛视图分数，不改写 composite / 模块分。
        long_score = 50
        long_signals: list[str] = []
        if module_results["profitability"].score >= 80:
            long_score += 15
            long_signals.append("盈利能力稳健")
        if module_results["solvency"].score >= 85:
            long_score += 10
            long_signals.append("偿债极强")

        # 红利属性加分（由 classify_dividend_asset 判定）
        if valuation.get("is_dividend_asset"):
            _dp = valuation.get("dividend_profile") or {}
            _payout = _dp.get("payout_ratio_pct")
            if _payout is None:
                _payout = meta.get("payout_ratio_pct")
            _dp_tier = str(_dp.get("tier") or "")
            _cf_meta = (module_results["cashflow"].metadata or {})
            _dq_score = _cf_meta.get("dividend_quality_score")
            _dq_low = _dq_score is not None and float(_dq_score) < 50.0
            _cf_veto = bool(cashflow_veto)
            _micro = bool(_cf_meta.get("micro_profit_cap_applied"))
            # 分红承诺文案：按真实分红率生成，不再硬编码 65%
            if _payout is not None:
                if float(_payout) >= 65.0:
                    long_score += 12
                    long_signals.append(f"分红承诺{float(_payout):.0f}%")
                elif float(_payout) >= 40.0:
                    long_score += 6
                    long_signals.append(f"分红率{float(_payout):.0f}%中等")
                else:
                    long_signals.append(f"分红率{float(_payout):.0f}%偏低")
            else:
                long_signals.append("分红率不可得")
            # 「红利龙头底仓」只在分红链条自证健康时给出
            if _dq_low:
                long_signals.append("分红含金量不足，不按稳定红利资产看待")
            elif _cf_veto:
                long_signals.append("现金流被否决，红利属性仅作参考")
            else:
                long_score += 8
                long_signals.append("红利龙头底仓")
            # 含金量过低 / 现金流否决 / 微利稀释：收敛中长期确定性
            if _dq_low or _cf_veto or _micro:
                _cap = 50.0
                _why = (
                    "分红含金量不足"
                    if _dq_low
                    else "现金流被否决"
                    if _cf_veto
                    else "微利稀释"
                )
                if long_score > _cap:
                    long_score = _cap
                    long_signals.append(f"{_why}→中长期确定性上限{_cap:.0f}")
        # 资产注入外延增长：神华等有growth模块外延指标时加分
        growth_meta = module_results["growth"].metadata or {}
        if growth_meta.get("marginal_recovery") or any("资产注入" in w for w in all_warnings):
            long_score += 10
            long_signals.append("资产注入规模跃升")
        long_score = min(long_score, 100)

        short_view = _bull_bear(short_score)
        long_view = _bull_bear(long_score)

        return {
            "symbol": sym,
            "name": meta.get("name") or market.get("name") or "",
            "industry": meta.get("industry") or "",
            "report_dates": meta.get("report_dates") or [],
            "latest_report": meta.get("latest_report"),
            # 净利同比随快照落库（factor_db.upsert 存整个 result），供扫描层 PEG / 买点信号使用。
            # 此前只写进内部 ctx，confluence 服务的 PEG 恒为 None → 强买入信号永不可达。
            "profit_yoy": meta.get("profit_yoy"),
            "composite_score": composite,
            "final_rating": letter,
            "final_rating_letter": letter,
            "sector_profile": sector.to_dict(),
            "module_weights": dict(active_weights),
            "dim_scores": dim_scores,
            "short_term_view": {"score": short_score, "view": short_view, "signals": short_signals},
            "long_term_view": {"score": long_score, "view": long_view, "signals": long_signals},
            "cashflow_veto": cashflow_veto,
            "compliance_veto": compliance_veto,
            "major_risks": _json_safe(major_risks),
            "peer_sample_ok": peer_sample_ok,
            "modules": {k: _module_to_dict(v) for k, v in module_results.items()},
            "valuation": valuation,
            "market": {
                "price": market.get("price"),
                "pe_ttm": market.get("pe_ttm"),
                "pb": market.get("pb"),
                "pe_percentile": show_pe_pct,
                "pb_percentile": show_pb_pct,
                "pe_percentile_na": None if peer_sample_ok else "N/A（样本不足）",
                "market_cap": market.get("market_cap"),
                "dividend_yield": market.get("dividend_yield"),
                "pe_ttm_basis": market.get("pe_ttm_basis"),
                "pe_ttm_note": market.get("pe_ttm_note"),
                "pe_ttm_annual_aligned": market.get("pe_ttm_annual_aligned"),
                "pe_ttm_raw": market.get("pe_ttm_raw"),
                "eps_normal": market.get("eps_normal"),
                "eps_normal_lo": market.get("eps_normal_lo"),
                "eps_normal_hi": market.get("eps_normal_hi"),
                "pe_normal": market.get("pe_normal"),
                "pe_normal_lo": market.get("pe_normal_lo"),
                "pe_normal_hi": market.get("pe_normal_hi"),
                "pe_normal_note": market.get("pe_normal_note"),
            },
            "warnings": all_warnings,
            "risk_level_label": risk_level_label,
            "risk_warning_count": risk_warning_count,
            "summary": self._generate_summary(
                composite,
                letter,
                module_results,
                all_warnings,
                val_score,
                cashflow_veto=cashflow_veto,
                compliance_veto=compliance_veto,
            ),
        }

    def _run_valuation(
        self,
        fin_df: pd.DataFrame,
        market: dict,
        meta: dict,
        db: Session | None = None,
        cashflow_score: float | None = None,
        skip_cf_haircut: bool = False,
    ) -> dict:
        result: dict[str, Any] = {}
        pe = market.get("pe_ttm")
        pb = market.get("pb")
        pe_pct = market.get("pe_percentile")
        pb_pct = market.get("pb_percentile")
        div = market.get("dividend_yield")
        # 绝对估值硬封顶的留痕（仅成长路赋值；在此初始化以覆盖 bank/div/周期分支，
        # 否则这些分支不经过通用分支会在下方 rationale 读取处 NameError）。
        rationale_parts_abs_cap = ""

        # 股息率回退已上移到 run_full_analysis（ctx 构建前）——保证盈利/风险/
        # 现金流/估值各模块的红利资产分类同源（铁律 9），此处不再重复计算。

        growth_rate, growth_label = self._growth_for_peg(fin_df, meta)
        current = {
            "PE_TTM": pe,
            "PB": pb,
            "PS": None,
            "profit_growth_rate": growth_rate,
            "profit_growth_label": growth_label,
        }

        comps: dict[str, Any] = {}
        industry_frame = None
        try:
            comps = calculate_comparable_valuation(
                meta.get("symbol") or market.get("symbol") or "",
                market=market,
                meta=meta,
                fin_df=fin_df,
                db=db,
            )
            result["comps"] = comps
            # 喂给相对估值：行业 PE/PB 中位数（用可比公司均值近似）；样本不足则不喂
            if not comps.get("insufficient_sample") and (
                comps.get("avg_pe") is not None or comps.get("avg_pb") is not None
            ):
                row: dict[str, float] = {}
                if comps.get("avg_pe") is not None:
                    row["PE_TTM"] = float(comps["avg_pe"])
                if comps.get("avg_pb") is not None:
                    row["PB"] = float(comps["avg_pb"])
                industry_frame = pd.DataFrame([row])
        except Exception as e:
            logger.warning("comparable valuation failed: %s", e)
            result["comps"] = {
                "stock_code": meta.get("symbol") or "",
                "comparables": [],
                "avg_pe": None,
                "avg_pb": None,
                "valuation_range": {},
                "warning": f"可比估值计算失败: {e}",
                "peer_count": 0,
                "insufficient_sample": True,
            }
            comps = result["comps"]

        sample_ok = not bool(comps.get("insufficient_sample")) and int(comps.get("peer_count") or 0) >= 5
        result["peer_sample_ok"] = sample_ok

        rv = RelativeValuation()
        rel = rv.analyze(current, history=None, industry=industry_frame)
        # 无历史分位时，用绝对估值给信号（避免 PE 有值却 signal=「—」不参与打分）
        if pe is not None and "PE_TTM" in rel and rel["PE_TTM"].get("signal") in (None, "—"):
            p = float(pe)
            if 0 < p <= 12:
                rel["PE_TTM"]["signal"] = "低估"
            elif p <= 20:
                rel["PE_TTM"]["signal"] = "合理"
            elif p > 35:
                rel["PE_TTM"]["signal"] = "高估"
        if pb is not None and "PB" in rel and rel["PB"].get("signal") in (None, "—"):
            b = float(pb)
            if 0 < b <= 2.0:
                rel["PB"]["signal"] = "低估"
            elif b <= 3.5:
                rel["PB"]["signal"] = "合理"
            elif b > 6:
                rel["PB"]["signal"] = "高估"
        # 图四：同业样本不足时 PE/PB 分位显示 N/A，不展示假精确分位
        if sample_ok:
            if pe_pct is not None and "PE_TTM" in rel:
                rel["PE_TTM"]["percentile_5y"] = pe_pct
                if pe is not None and 0 < float(pe) <= 12:
                    rel["PE_TTM"]["signal"] = "低估"
                elif pe_pct is not None and float(pe_pct) >= 75 and pe is not None and float(pe) > 20:
                    rel["PE_TTM"]["signal"] = "高估"
            if pb_pct is not None and "PB" in rel:
                rel["PB"]["percentile_5y"] = pb_pct
                if pb is not None and 0 < float(pb) <= 1.5:
                    rel["PB"]["signal"] = "低估"
        else:
            if "PE_TTM" in rel:
                rel["PE_TTM"]["percentile_5y"] = None
                rel["PE_TTM"]["percentile_na"] = "N/A（样本不足）"
            if "PB" in rel:
                rel["PB"]["percentile_5y"] = None
                rel["PB"]["percentile_na"] = "N/A（样本不足）"
        if div is not None:
            dy = float(div)
            rel["股息率"] = {
                "current": round(dy, 2),
                "signal": "低估" if dy >= 5 else ("合理" if dy >= 2 else "高估"),
                "percentile_5y": None,
            }

        # 优先使用真实分红率（分红历史/年报口径），无则回退 股息率×PE 估算
        real_payout = meta.get("payout_ratio_pct")
        div_profile = classify_dividend_asset(
            dividend_yield_pct=div,
            pe_ttm=pe,
            payout_ratio_pct=float(real_payout) if real_payout is not None else None,
            industry=meta.get("industry"),
            cyclical_industries=STRONG_CYCLICAL_INDUSTRIES,
        )
        is_div = bool(div_profile.get("is_dividend_asset"))
        result["dividend_profile"] = div_profile
        result["is_dividend_asset"] = is_div
        _is_bank = is_bank(
            str(meta.get("name") or market.get("name") or ""),
            str(meta.get("symbol") or market.get("symbol") or ""),
            str(meta.get("industry") or ""),
        )
        result["is_bank"] = _is_bank

        # ── 成长股/周期底部反转识别（用于估值框架切换） ──────────────
        # 这里只算 growth_stock_tier，不影响 value_trap_veto（那个在 run_full_analysis 前）
        gs_ctx = classify_growth_stock(
            symbol=meta.get("symbol"),
            gross_margin_pct=meta.get("latest_gross_margin"),
            revenue_yoy=meta.get("revenue_yoy"),
            profit_yoy=meta.get("profit_yoy"),
            # 优先复用成长模块算好的规范 CAGR / V 型拐点，保证与引擎后文
            # 的判定完全一致（否则估值侧会漏掉「CAGR 为负但拐点已确认」的反转股，
            # is_growth 判 False，PEG 核心锚与动态PE 都进不了估值构成）。
            profit_cagr_3y=(
                meta.get("_growth_cagr_3y")
                if meta.get("_growth_cagr_3y") is not None
                else (
                    float(fin_df["net_profit"].pct_change(3).dropna().iloc[-1] * 100)
                    if len(fin_df) >= 4 and "net_profit" in fin_df.columns
                    else None
                )
            ),
            is_v_shape=bool(meta.get("_growth_v_shape")),
            is_marginal_recovery=bool(meta.get("_growth_marginal_recovery")),
            pe_ttm=pe,
            pb=pb,
            is_high_growth_quality=bool(result.get("is_high_growth_quality")),
            is_dividend_asset=is_div,
        )
        is_growth = bool(gs_ctx.get("is_growth_stock"))
        result["growth_stock_profile"] = gs_ctx
        result["is_growth_stock"] = is_growth
        # 周期/资源股识别（全局，供估值模块复用）
        _cycle_kw = ("化工", "农化", "农化制品", "化肥", "磷", "矿", "煤炭", "有色", "钢铁", "石油", "天然气", "农药")
        is_cycle_val = any(k in str(meta.get("industry") or "") for k in _cycle_kw)

        # ── 成长股：PE/PB 极端值（周期底部/高增长）不直接判高估 ─────
        # 前提：is_growth 已由 growth_profile 严格认定（含 PB≤CYCLE_TROUGH_PB_MAX
        # 的周期底部校验），不再是「PE 高 → 算成长股 → 免 PE 惩罚」的自证循环。
        # 即便 is_growth 为真，仍需交叉校验历史分位：软化只适用于
        # 「绝对估值高但历史分位不极端」的成长股；若分位本身已在 90% 以上，
        # 说明市场已把成长预期充分定价，不能再以「成长股」为由洗白（否则
        # 越贵的票越宽松，正是 600722 金牛化工那类高 PE 高 PB 票的漏洞）。
        # 门槛按「绝对估值有多贵」分档（阶梯），而不是单一 90% 常量：
        #   PE > 150        → 分位 ≥ 70 即判偏高（绝对估值已是天文数字，
        #                     分位不高往往只因自身盈利塌陷拉高了历史基数）
        #   PE 80 ~ 150     → 分位 ≥ 80 即判偏高（长白山 PE 80.6 / 分位 86.1
        #                     落在此档：绝对与相对双双高企，不应软化）
        #   PB > 8 同理     → 分位 ≥ 80
        # 依据：软化本意是「trailing PE 因周期底部/盈利拐点暂时失真」，
        # 而「绝对估值极高 + 历史分位偏高」是双重确认的贵，属于该敞口被滥用
        # 的典型（600722 金牛化工 PE 193、603099 长白山 PE 80.6 皆属此列）。
        if is_growth and not is_div:
            _apply_valuation_soften_ladder(
                rel, pe=pe, pb=pb, is_growth=is_growth, is_div=is_div
            )
        if is_growth and not is_div and "PEG" in rel and (
                rel["PEG"].get("growth_rate") is not None
                and float(rel["PEG"]["growth_rate"]) <= 0
            ):
                rel["PEG"]["value"] = None
                rel["PEG"]["current"] = None
                rel["PEG"]["signal"] = "—"
                rel["PEG"]["note"] = "成长股/周期底部：负CAGR使PEG失真，参考PS与营收增速"

        if is_div:
            # 红利资产：PEG 成长尺子不适用
            # 彻底清空 value/current/growth_rate/growth_label，
            # 避免前端仍展示 13.9 这类失真数字误导用户
            if "PEG" in rel:
                rel["PEG"]["value"] = None
                rel["PEG"]["current"] = None
                rel["PEG"]["growth_rate"] = None
                rel["PEG"]["growth_label"] = None
                rel["PEG"]["signal"] = "—"
                rel["PEG"]["skipped_for_dividend_asset"] = True
                rel["PEG"]["note"] = (
                    "高股息/红利资产不适用 PEG 成长估值；"
                    "建议改看股息率利差、分红确定性与 EV/EBITDA"
                )
            # 历史分位偏高 ≠ 泡沫：降级为「合理偏高」说明，不参与「高估」扣分
            for _mk in ("PE_TTM", "PB"):
                if _mk in rel:
                    pct = rel[_mk].get("percentile_5y")
                    if rel[_mk].get("signal") == "高估" or (
                        pct is not None and float(pct) >= 75
                    ):
                        rel[_mk]["signal"] = "合理"
                        rel[_mk]["dividend_percentile_softened"] = True
                        rel[_mk]["note"] = dividend_valuation_note(
                            dividend_yield_pct=div_profile.get("dividend_yield_pct"),
                            payout_ratio_pct=div_profile.get("payout_ratio_pct"),
                            pe_percentile=float(pct) if pct is not None else pe_pct,
                        )
            spread = div_profile.get("div_bond_spread_pct")
            spread_sig, _spread_pts = dividend_spread_signal(
                float(spread) if spread is not None else None
            )
            rel["股息国债利差"] = {
                "current": spread,
                "dividend_yield_pct": div_profile.get("dividend_yield_pct"),
                "bond_yield_pct": div_profile.get("bond_yield_pct"),
                "signal": spread_sig,
                "percentile_5y": None,
                "note": "股息率 − 十年期国债收益率；资产荒/降息周期下的红利定价锚",
            }
            po = div_profile.get("payout_ratio_pct")
            if po is not None:
                if float(po) >= 65:
                    po_sig, po_pts = "低估", 86.0
                elif float(po) >= 50:
                    po_sig, po_pts = "合理", 74.0
                else:
                    po_sig, po_pts = "偏贵", 45.0
                rel["分红比例"] = {
                    "current": round(float(po), 1),
                    "signal": po_sig,
                    "score_hint": po_pts,
                    "percentile_5y": None,
                    "note": (
                        f"{meta.get('dividend', {}).get('fy') or '最近完整'}年度现金分红/归母净利"
                        if real_payout is not None
                        else "估分红率=股息率×PE；≥65% 体现股东回报确定性"
                    ),
                }

        # 可比公司信号优先补强相对估值（仅样本充足时）
        comps_signal = (comps or {}).get("signal") if sample_ok else None
        if comps_signal and pe is not None and "PE_TTM" in rel:
            if rel["PE_TTM"].get("signal") in (None, "—"):
                rel["PE_TTM"]["signal"] = comps_signal
            # 红利资产：不让可比「高估」再锁死分数
            elif is_div and comps_signal == "高估":
                rel["PE_TTM"]["signal"] = "合理"
                rel["PE_TTM"]["note"] = dividend_valuation_note(
                    dividend_yield_pct=div_profile.get("dividend_yield_pct"),
                    payout_ratio_pct=div_profile.get("payout_ratio_pct"),
                    pe_percentile=pe_pct,
                )
        result["relative"] = rel

        # ── 跨周期中性利润口径：估值打分「周期换锚」与内在价值「周期正常化锚」
        # 共用同一次产出（铁律 10：同一判定不两处各算）。提前到分支之前，
        # 使内在价值组装层也能拿到 position_ratio / neutral。
        _ind_anchor = str(meta.get("industry") or "").strip()
        _cycle_stats = cross_cycle_stats(meta.get("cycle_annual_profit"))

        scores: list[float] = []
        weights_list: list[float] = []
        breakdown: list[dict[str, Any]] = []

        def _add_points(factor: str, points: float, detail: str, weight: float = 1.0) -> None:
            scores.append(points)
            weights_list.append(weight)
            breakdown.append({"factor": factor, "points": round(points, 1), "detail": detail})

        if _is_bank:
            # 银行估值模板：股息吸引力 + PB + 相对同业（不用自身 PE 历史高分位误杀）
            bank_w = {
                "股息率吸引力": 0.40,
                "绝对PB": 0.25,
                "相对同业": 0.20,
                "资本缓冲": 0.15,
            }
            # 1) 股息率
            if div is not None:
                dy = float(div)
                if dy >= 4.5:
                    dy_s, dy_d = 88.0, f"股息率{dy:.2f}%具备吸引力"
                elif dy >= 3.2:
                    dy_s, dy_d = 78.0, f"股息率{dy:.2f}%具备吸引力（银行高股息价值）"
                elif dy >= 2.5:
                    dy_s, dy_d = 65.0, f"股息率{dy:.2f}%尚可"
                else:
                    dy_s, dy_d = 45.0, f"股息率{dy:.2f}%偏薄"
            else:
                dy_s, dy_d = 55.0, "股息率缺失"
            _add_points("股息率吸引力", dy_s, dy_d, weight=bank_w["股息率吸引力"])
            # 2) 绝对 PB（**银行专用刻度**）
            # 通用制造业阈值（0.75/0.95/1.15）对银行完全不适用：全库 29 只银行
            # PB 实测区间仅 0.27~0.95（中位 0.69），跨度 0.68，旧阈值把 16/29 只
            # （55%）全塞进同一档 86 分 —— 华夏 PB 0.27 与北京 PB 0.64 同分，
            # 而质地最好的招行（PB 0.94 全行业最贵）反被压到 76 分，方向颠倒。
            # 改为按银行业真实分布切档（约 0.4/0.6/0.8 三线），恢复区分度。
            if pb is not None and float(pb) > 0:
                pbv = float(pb)
                if pbv <= 0.40:
                    pb_s = 88.0
                elif pbv <= 0.60:
                    pb_s = 78.0
                elif pbv <= 0.80:
                    pb_s = 66.0
                elif pbv <= 1.00:
                    pb_s = 54.0
                else:
                    pb_s = 40.0
                _add_points("绝对PB", pb_s, f"PB={pbv:.2f}（银行刻度）", weight=bank_w["绝对PB"])
            # 3) 相对同业（PE/PB 中位）；历史自身分位只作文案，不进高权打分
            peer_pe = (comps.get("median_pe") or comps.get("avg_pe")) if sample_ok else None
            peer_pb = (comps.get("median_pb") or comps.get("avg_pb")) if sample_ok else None
            rel_bits: list[str] = []
            rel_s = 58.0
            if pe is not None and peer_pe is not None and float(peer_pe) > 0:
                rpe = float(pe) / float(peer_pe)
                if rpe < 0.9:
                    rel_s = 72.0
                    rel_bits.append(f"PE相对行业略便宜（{float(pe):.1f}/{float(peer_pe):.1f}）")
                elif rpe <= 1.15:
                    rel_s = 58.0
                    rel_bits.append(f"PE相对行业略贵/持平（{float(pe):.1f}/{float(peer_pe):.1f}）")
                else:
                    rel_s = 42.0
                    rel_bits.append(f"PE相对行业偏贵（{float(pe):.1f}/{float(peer_pe):.1f}）")
            if pb is not None and peer_pb is not None and float(peer_pb) > 0:
                rpb = float(pb) / float(peer_pb)
                if rpb > 1.05:
                    rel_s = min(rel_s, 52.0)
                    rel_bits.append(f"PB相对行业略贵（{float(pb):.2f}/{float(peer_pb):.2f}）")
                elif rpb < 0.95:
                    rel_s = max(rel_s, 68.0)
                    rel_bits.append(f"PB相对行业略便宜")
            if pe_pct is not None:
                rel_bits.append(
                    f"自身历史PE分位约{float(pe_pct):.0f}%（银行不作主扣分锚）"
                )
            _add_points(
                "相对同业",
                rel_s,
                "；".join(rel_bits) or "同业样本不足",
                weight=bank_w["相对同业"],
            )
            # 4) 资本缓冲（权益/总资产 vs 同业中位 8.06%）
            from app.analysis.config.company_profiles import bank_benchmarks

            _eq_med = float(bank_benchmarks().get("equity_ratio_pct") or 8.06)
            _dr = meta.get("debt_ratio")
            if _dr is not None:
                _eq = 100.0 - float(_dr)
                _diff = _eq - _eq_med
                buf_s = max(40.0, min(78.0, 60.0 + _diff * 4.0))
                buf_d = (
                    f"权益/总资产{_eq:.2f}%（同业中位{_eq_med:.2f}%），"
                    + ("资本缓冲偏低" if _diff < -0.5 else "资本缓冲尚可")
                )
            else:
                buf_s, buf_d = 55.0, "资本缓冲数据缺失"
            _add_points("资本缓冲", buf_s, buf_d, weight=bank_w["资本缓冲"])

            base_score = round(
                sum(s * w for s, w in zip(scores, weights_list)) / max(sum(weights_list), 1e-9),
                1,
            )
            result["valuation_framework"] = "bank_ddm_pb_roe"
            # 统一相对估值文案，避免「分位96%」与「分位10分」并陈误解
            if "PE_TTM" in rel and pe is not None:
                _msg = f"PE {float(pe):.1f}"
                if pe_pct is not None:
                    _msg += f"，自身历史分位约{float(pe_pct):.0f}%"
                if peer_pe is not None:
                    _msg += f"；行业中位{float(peer_pe):.2f}，相对行业不算便宜"
                rel["PE_TTM"]["note"] = _msg
                if pe_pct is not None:
                    rel["PE_TTM"]["percentile_5y"] = float(pe_pct)

        elif is_div:
            # 红利股估值框架：股息率利差 40% + 分红确定性 30%
            # + 自由现金流覆盖 20% + PE历史分位 10%（弱化历史分位噪音）
            div_factors = self._dividend_valuation_factors(
                fin_df=fin_df,
                meta=meta,
                div_profile=div_profile,
                pe_pct=pe_pct,
                pb_pct=pb_pct,
                cashflow_score=cashflow_score,
            )
            # 权重保持 0.40/0.30/0.20/0.10（**维持「分位不作主锚」的设计意图**）。
            # 曾试过把 PE/PB分位 提到 0.17/0.20，实测 361 只红利票**全部升分**
            # （多数 +9），与「压制估值偏贵票」的初衷相反 —— 因该因子在分位低时
            # 给 90 分（历史便宜），多数红利票分位不高故得分偏高，提权即普遍抬分。
            # 故仅保留下面「分位缺失时退出加权」这一条真实修复。
            weights = {"股息率利差": 0.40, "分红确定性": 0.30, "分红现金覆盖": 0.20, "PE/PB分位": 0.10}
            # 分位缺失时该因子退出加权（铁律 7：缺失 ≠ 中性）。原实现给 55 分
            # 参与加权，等于给无信息的票一个假的「中等估值」；现由 Σw 归一化兜住。
            _div_weights = dict(weights)
            if pe_pct is None and pb_pct is None:
                _div_weights.pop("PE/PB分位", None)
            for name, item in div_factors.items():
                _add_points(name, float(item["score"]), str(item.get("detail") or ""))
            _div_wsum = sum(_div_weights.values())
            base_score = round(
                sum(div_factors[n]["score"] * w for n, w in _div_weights.items())
                / max(_div_wsum, 1e-9),
                1,
            )
            result["dividend_valuation_factors"] = {
                n: {
                    "score": it["score"],
                    "weight": _div_weights.get(n, 0.0),
                    "detail": it.get("detail"),
                }
                for n, it in div_factors.items()
            }
            # 周期/资源股溢价因子（原「资源壁垒溢价 +4 / 红利定价锚 +2」）已移除：
            # 1) 红利定价锚对「股息率利差≥2.8%」再 +2，而利差本身就是 40% 权重的
            #    「股息率利差」因子（≥2.5% 已得 88 分）——同一事实重复计分；
            # 2) 资源壁垒溢价按绝对 PE<12 加分，与 10% 权重的 PE/PB 分位因子重复
            #    计入「便宜」这一维度，且关键词（矿/磷/农化）对煤炭等行业名不生效，
            #    实测中国神华/陕西煤业/兖矿能源/中煤能源/云天化/淮北矿业六只样本
            #    无一触发，属近乎死代码；
            # 3) 原 _add_points 展示的 88/85 分与实际贡献（+4/+2 且不进加权）口径不符。
            # 周期股的分红承诺已有独立加分（_dividend_valuation_factors 内
            # 「周期股分红承诺≥45% +5」），无需外部再溢价。
        else:
            # ── 估值评分：历史分位50% + 相对估值30% + 股息率20% ──
            # 强周期股换锚：PE 历史分位在周期股上方向是反的 —— 利润处顶点时
            # PE 天然显得低（分位低 → 被读成「历史底部」），利润塌陷时 PE 天然
            # 显得高。故周期股不看 PE 分位，改看资产端（PB 分位）+ 跨周期中性
            # 利润（PE）+ 现金回报（股息率−国债利差）。相对 PE 保留（同业口径，
            # 非自身历史分位）。_ind_anchor / _cycle_stats 已在上方分支外统一产出。
            cycle_neutral_pe: float | None = None
            # 中性利润用 cross_cycle_stats 的 `neutral`（窗口中位数）：与成长侧
            # 闸门同一口径、同一函数产出，避免「同一判定两处各算」（铁律10）。
            _neutral_profit = _cycle_stats.get("neutral") if _cycle_stats else None
            if (
                _neutral_profit
                and market.get("market_cap")
                and float(_neutral_profit) > 0
                and float(market["market_cap"]) > 0
            ):
                cycle_neutral_pe = round(
                    float(market["market_cap"]) / float(_neutral_profit), 1
                )
            position_ratio = (
                _cycle_stats.get("position_ratio") if _cycle_stats else None
            )
            _is_cycle_anchor = _ind_anchor in STRONG_CYCLICAL_INDUSTRIES and not is_div
            anchor_added = False
            _spread_added = False
            if _is_cycle_anchor:
                if pb_pct is not None:
                    ppb = float(pb_pct)
                    if ppb < 10:
                        pb_pct_score = 90.0
                    elif ppb < 30:
                        pb_pct_score = 70.0
                    elif ppb < 70:
                        pb_pct_score = 50.0
                    elif ppb < 90:
                        pb_pct_score = 30.0
                    else:
                        pb_pct_score = 10.0
                    _add_points("PB历史分位", pb_pct_score, f"分位{ppb:.0f}%", weight=0.35)
                    anchor_added = True
                if cycle_neutral_pe is not None:
                    npe = cycle_neutral_pe
                    if npe < 8:
                        npe_score = 88.0
                    elif npe < 12:
                        npe_score = 74.0
                    elif npe < 18:
                        npe_score = 55.0
                    elif npe < 25:
                        npe_score = 38.0
                    else:
                        npe_score = 25.0
                    _add_points(
                        "中性利润PE",
                        npe_score,
                        f"市值/跨周期中性利润={npe:.1f}x"
                        f"（中性利润（{_cycle_stats['n']}年中位）"
                        f"{float(_neutral_profit) / 1e8:.1f}亿，"
                        f"当前利润位置 {float(position_ratio):.2f}x）",
                        weight=0.35,
                    )
                    anchor_added = True
                if div is not None:
                    _sp = round(float(div) - CN_10Y_BOND_YIELD_PCT, 2)
                    _, _sp_pts = dividend_spread_signal(_sp)
                    _add_points(
                        "股息国债利差",
                        _sp_pts,
                        f"股息率{float(div):.1f}%−国债{CN_10Y_BOND_YIELD_PCT:.1f}%={_sp:.1f}pct",
                        weight=0.30,
                    )
                    anchor_added = True
                    _spread_added = True
            pe_pct_val = rel.get("PE_TTM", {}).get("percentile_5y")
            # 爆款/极端增速：评分用常态 PE，避免年报峰值 EPS 把绝对 PE 打成「便宜」
            _pe_anchor = pe
            if (
                market.get("pe_normal") is not None
                and (
                    meta.get("profit_yoy_extreme")
                    or market.get("eps_blockbuster_excluded")
                )
            ):
                _pe_anchor = market.get("pe_normal")
            if not anchor_added:
                # 1. PE历史分位（权重50%）；周期锚数据全缺时回退此口径
                if pe_pct_val is not None:
                    pp = float(pe_pct_val)
                    if pp < 10:
                        pe_pct_score = 90.0
                    elif pp < 30:
                        pe_pct_score = 70.0
                    elif pp < 70:
                        pe_pct_score = 50.0
                    elif pp < 90:
                        pe_pct_score = 30.0
                    else:
                        pe_pct_score = 10.0
                    _add_points("PE历史分位", pe_pct_score, f"分位{pp:.0f}%", weight=0.50)
                    # 绝对估值地板（**只打矛盾组合**）：分位口径对「上市即高估值、
                    # 从未便宜过」的成长股天然失效 —— 自身历史就是一部泡沫史，
                    # 当下永远是最低分位。故仅当「分位极低(<30) 且 绝对 PE 极高(>80)」
                    # 这一自相矛盾的组合出现时，才用绝对 PE 封顶；
                    # 「分位本身就高(≥30)」属正常惩罚路径，不在此列。
                    # 案例：寒武纪 PE 175 / 分位 0%（上市 358 日）、宇树 PE 291 / 分位 0%。
                    # 只降不升，不改写分位原值（铁律 1）。
                    if (
                        pe_pct_score > 30.0
                        and pe_pct_val is not None
                        and float(pe_pct_val) < 30.0
                    ):
                        # 取当前 PE 与常态 PE 中**较小者**做判据：只要任一口径
                        # 显示不贵就不封顶，避免常态 PE 因爆款折算虚高造成误封。
                        _pv_abs = None
                        if _pe_anchor is not None and 0 < float(_pe_anchor):
                            _pv_abs = float(_pe_anchor)
                        if pe is not None and 0 < float(pe) and (
                            _pv_abs is None or float(pe) < _pv_abs
                        ):
                            _pv_abs = float(pe)
                        _abs_cap: float | None = None
                        if _pv_abs is not None:
                            if _pv_abs > 150:
                                _abs_cap = 10.0
                            elif _pv_abs > 80:
                                _abs_cap = 30.0
                        if _abs_cap is not None and pe_pct_score > _abs_cap:
                            breakdown[-1]["points"] = _abs_cap
                            scores[-1] = _abs_cap
                            breakdown[-1]["detail"] += (
                                f"；分位与绝对估值矛盾（PE={_pv_abs:.0f}）"
                                f"封顶 {_abs_cap:.0f}"
                            )
                            pe_pct_score = _abs_cap
                elif _pe_anchor is not None and 0 < float(_pe_anchor):
                    # 无历史分位时用绝对PE回退（极端增速用常态PE）
                    pv = float(_pe_anchor)
                    _pe_label = (
                        f"常态PE={pv:.1f}"
                        if _pe_anchor is not pe and pe is not None
                        else f"PE={pv:.1f}"
                    )
                    if pv < 12:
                        _add_points("绝对PE", 88, f"{_pe_label}<12（无分位数据）")
                    elif pv < 20:
                        _add_points("绝对PE", 65, f"{_pe_label}（无分位数据）")
                    elif pv < 35:
                        _add_points("绝对PE", 48, f"{_pe_label}（无分位数据）")
                    else:
                        _add_points("绝对PE", 38, f"{_pe_label}（无分位数据）")
            # 2. 相对估值（权重30%）：PE / 同行中位数；行业中位PE>60 自动降权
            peer_pe = (
                (comps.get("median_pe") or comps.get("avg_pe")) if sample_ok else None
            )
            _comps_ref_only = bool((comps or {}).get("reference_only")) or (
                comps_signal == "参考"
            )
            if (
                meta.get("profit_yoy_extreme")
                and comps_signal == "低估"
            ):
                _comps_ref_only = True
            if (
                _pe_anchor is not None
                and peer_pe is not None
                and float(peer_pe) > 0
                and not _comps_ref_only
            ):
                relative_pe = float(_pe_anchor) / float(peer_pe)
                if relative_pe < 0.8:
                    rel_score = 80.0
                elif relative_pe < 1.2:
                    rel_score = 50.0
                else:
                    rel_score = 20.0
                _rel_w = 0.10 if float(peer_pe) > 60 else 0.30
                _add_points(
                    "相对PE",
                    rel_score,
                    f"PE/可比中位={relative_pe:.2f}"
                    + (f"（可比中位PE={float(peer_pe):.0f}>60，已降权）" if _rel_w < 0.30 else ""),
                    weight=_rel_w,
                )
            elif _comps_ref_only and peer_pe is not None:
                _add_points(
                    "相对PE",
                    50.0,
                    f"可比中位PE={float(peer_pe):.0f}，影视/低基数行业或爆款周期股"
                    f"相对估值仅作参考，不单独出低估",
                    weight=0.10,
                )
            elif comps_signal and comps_signal != "参考":
                # 无可比中位数时用信号回退
                if comps_signal == "低估":
                    _add_points("可比公司", 82, "相对可比低估")
                elif comps_signal == "高估":
                    _add_points("可比公司", 30, "相对可比高估")
            # 3. 股息率（权重20%）；已用「股息国债利差」入锚的周期股不重复计
            if div is not None and not _spread_added:
                dy = float(div)
                if dy > 4:
                    div_score = 90.0
                elif dy > 3:
                    div_score = 70.0
                elif dy > 2:
                    div_score = 50.0
                else:
                    div_score = 30.0
                _add_points("股息率", div_score, f"股息率={dy:.1f}%", weight=0.20)
            # ── 成长股估值框架补充 ─────────────────────────────────────────
            if is_growth:
                # ★ 成长因子绝对估值封顶：毛利率溢价/营收增速是「贵得有理由」的辩护，
                # 但 PE/PB 越过极端线后任何辩护都不成立 —— 否则出现
                # 「海光信息 PE 149 / PB 18.5 → 毛利率88+营收88 → 估值分 75.7 偏便宜」
                # 这类失真（对比寒武纪 PE175 被分位矛盾封顶压到 66）。
                # 注意与上方「分位矛盾封顶」互补：后者要求分位<30，本约束**不看分位**
                # （分位 50 也可能是失真分位），只看绝对估值本身。
                #
                # ★ 非对称设计（2026-10-14 全库实测后修订）：
                #   PE 是**盈利口径**的主闸门（分子是每股收益，直接对应「贵不贵」）；
                #   PB 是**资产负债表口径**的辅闸门，对轻资产高 ROE 成长股会误伤 ——
                #   实测「PB>15 但 PE<60」共 8 只（中际旭创 PE40/PB21、同花顺 PE41/PB20、
                #   新易盛 PE35/PB19、长鑫科技 PE38/PB16 等），这些票按盈利口径确实便宜
                #   （前瞻 PE 更低），若让 PB 单独封顶会把它们从 70~77 一并砸到 62。
                #   故：**PB 档只在 PE 未能判便宜（PE 为 None 或 PE≥60）时才参与**；
                #   PE 本身已便宜时，PB 高交由「相对估值/分位」自然惩罚，不叠一道硬锁。
                #
                # ★ 绝对估值闸门用**原始 PE（pe）**，不用 `_pe_anchor`（常态 PE）！
                #   2026-10-14 线上实测发现：`_pe_anchor` 在 `profit_yoy_extreme` 时
                #   被换成 `market["pe_normal"]`，而 pe_normal 对高增科技股会**高于**
                #   原始 TTM（海光原始 PE149 → pe_normal 389、寒武纪 175 → 343、
                #   中际旭创 40 → 216）。若用 pe_normal 做闸门，等于用一个本身已被
                #   平滑放大的数去做「贵不贵」的终判 → 中际旭创（原始 PE 40，真便宜）
                #   被误判极端并砸到 50/60。常态 PE 的职责是**修正盈利基准**（已在
                #   分位/相对估值因子内部消化），不是再叠一道更狠的绝对估值否决。
                #   故此处只看用户可见、可核验的 `pe`（行情 TTM）。
                _gb_cap: float = 100.0
                _gb_note = ""
                _abs_pe_v = pe
                _pe_cheap_hint = _abs_pe_v is not None and 0 < float(_abs_pe_v) < 60
                if _abs_pe_v is not None and float(_abs_pe_v) > 0:
                    _ap = float(_abs_pe_v)
                    if _ap > 200:
                        _gb_cap, _gb_note = 40.0, f"PE={_ap:.0f} 极端"
                    elif _ap > 100:
                        _gb_cap, _gb_note = 55.0, f"PE={_ap:.0f} 极高"
                    elif _ap > 60:
                        _gb_cap, _gb_note = 70.0, f"PE={_ap:.0f} 偏高"
                if pb is not None and float(pb) > 0 and not _pe_cheap_hint:
                    _bp = float(pb)
                    _pb_cap, _pb_note = 100.0, ""
                    if _bp > 25:
                        _pb_cap, _pb_note = 40.0, f"PB={_bp:.1f} 极端"
                    elif _bp > 15:
                        _pb_cap, _pb_note = 55.0, f"PB={_bp:.1f} 极高"
                    elif _bp > 10:
                        _pb_cap, _pb_note = 70.0, f"PB={_bp:.1f} 偏高"
                    if _pb_cap < _gb_cap:
                        _gb_cap, _gb_note = _pb_cap, _pb_note
                # 毛利率溢价（技术壁垒代理）
                gm = meta.get("latest_gross_margin")
                if gm is not None:
                    gm = float(gm)
                    if gm >= 50:
                        _add_points("毛利率溢价", min(88, _gb_cap), f"毛利率{gm:.0f}% 技术壁垒强" + (f"；绝对估值封顶（{_gb_note}）" if _gb_cap < 88 else ""))
                    elif gm >= 40:
                        _add_points("毛利率溢价", min(76, _gb_cap), f"毛利率{gm:.0f}% 有技术壁垒" + (f"；绝对估值封顶（{_gb_note}）" if _gb_cap < 76 else ""))
                    elif gm >= 30:
                        _add_points("毛利率溢价", min(65, _gb_cap), f"毛利率{gm:.0f}% 有一定壁垒")
                # 营收增速（赛道景气度代理）
                ry = meta.get("revenue_yoy")
                if ry is not None:
                    ry = float(ry)
                    if ry >= 30:
                        _add_points("营收增速", min(88, _gb_cap), f"营收同比+{ry:.0f}% 高景气" + (f"；绝对估值封顶（{_gb_note}）" if _gb_cap < 88 else ""))
                    elif ry >= 15:
                        _add_points("营收增速", min(75, _gb_cap), f"营收同比+{ry:.0f}% 景气" + (f"；绝对估值封顶（{_gb_note}）" if _gb_cap < 75 else ""))
                    elif ry >= 0:
                        _add_points("营收增速", min(60, _gb_cap), f"营收同比+{ry:.0f}%")
                # 周期底部反转加分
                if gs_ctx.get("tier") == "turnaround":
                    _add_points("周期反转溢价", 72, "CAGR负但拐点确认，底部区域")
                # ── 动态PE（基于利润增速估算前瞻PE） ───────────────────────
                # 成长股核心：静态PE失真，前瞻PE更有参考价值
                if pe is not None and float(pe) > 0:
                    peg_growth = None
                    for b in breakdown:
                        if "PEG" in b.get("factor", ""):
                            # 从 PEG breakdown 取 growth_rate
                            break
                    # 回退：用前瞻口径同比或 CAGR 估算前瞻PE。
                    # 必须用 profit_yoy_forward（已抑制基期接近0/并表暴增的极值），
                    # 直接用真实同比会把 +493% 当成可持续增速，算出 4x 的前瞻PE。
                    profit_yoy_val = meta.get("profit_yoy_forward")
                    if profit_yoy_val is None:
                        profit_yoy_val = meta.get("profit_yoy")
                    if profit_yoy_val is not None and float(profit_yoy_val) > 10:
                        fwd_growth = float(profit_yoy_val) / 100.0
                        fwd_pe = float(pe) / (1.0 + fwd_growth)
                        _ext_note = (
                            f"（实际披露同比+{float(meta.get('profit_yoy') or 0):.0f}%"
                            f"已按+{float(profit_yoy_val):.0f}%折减）"
                            if meta.get("profit_yoy_extreme")
                            else f"（基于净利同比+{float(profit_yoy_val):.0f}%）"
                        )
                        if fwd_pe < 20:
                            _add_points("动态PE(1Y)", 82, f"前瞻PE={fwd_pe:.1f}x{_ext_note}")
                        elif fwd_pe < 30:
                            _add_points("动态PE(1Y)", 72, f"前瞻PE={fwd_pe:.1f}x{_ext_note}")
                        elif fwd_pe < 45:
                            _add_points("动态PE(1Y)", 60, f"前瞻PE={fwd_pe:.1f}x{_ext_note}")
                    # PEG<1 成长股核心定价锚：额外强调
                    peg_val = rel.get("PEG", {}).get("value")
                    if peg_val is not None and float(peg_val) > 0 and float(peg_val) < 1:
                        if float(peg_val) < 0.5:
                            _add_points("PEG核心锚", 90, f"PEG={float(peg_val):.2f}<<1，成长股核心低估信号")
                        else:
                            _add_points("PEG核心锚", 80, f"PEG={float(peg_val):.2f}<1，成长股低估信号")
                # ── 成长股静态PE/PB软化：PEG<1时降低PE/PB“高估”惩罚 ──────
                peg_val = rel.get("PEG", {}).get("value")
                if peg_val is not None and float(peg_val) < 1:
                    for i, b in enumerate(breakdown):
                        if b["factor"] == "PE_TTM" and b["points"] <= 35:
                            # PE_TTM 判“高估”但 PEG<1 →  soften 到 55
                            scores[i] = 55.0
                            breakdown[i]["points"] = 55.0
                            breakdown[i]["detail"] += "；PEG<1软化（静态PE失真）"
                        elif b["factor"] == "PB" and b["points"] <= 35:
                            scores[i] = 55.0
                            breakdown[i]["points"] = 55.0
                            breakdown[i]["detail"] += "；成长股PB软化"
            # 加权平均：核心三因子（分位50%+相对30%+股息20%）+ 成长补充因子（等权bonus）
            total_w = sum(weights_list)
            # 注意：total_w==0 时给 100.0 而非 55.0 —— 该哨兵值随后会被下方
            # 「成长股绝对估值硬封顶」接管。若给 55.0，无异于凭空送一个中性分，
            # 且会绕过硬封顶（55 已高于部分档位阈值），留下免检通道。
            base_score = sum(s * w for s, w in zip(scores, weights_list)) / total_w if total_w > 0 else 100.0
            # ★ 成长股绝对估值硬封顶（第二道锁）：即便各因子加权后仍偏高，绝对估值
            # 越过极端线时 base_score 本身封顶。与上方「成长因子打折」互补 ——
            # 打折防止单个因子虚高，本封顶兜住「多因子联手仍托出高分」的残余。
            # 同上方非对称规则：PE 已判便宜(<60) 时 PB 档不参与，避免误伤轻资产高 ROE 票。
            # 绝对估值闸门同样用**原始 PE(pe)**，不用被平滑放大的 `_pe_anchor`（见上方长注释）。
            if is_growth and not is_div:
                _hc = 100.0
                _hc_note = ""
                _abs_pe_h = pe
                _pe_cheap_h = _abs_pe_h is not None and 0 < float(_abs_pe_h) < 60
                if _abs_pe_h is not None and float(_abs_pe_h) > 0:
                    _ahp = float(_abs_pe_h)
                    if _ahp > 200:
                        _hc, _hc_note = 50.0, f"PE={_ahp:.0f} 极端"
                    elif _ahp > 100:
                        _hc, _hc_note = 62.0, f"PE={_ahp:.0f} 极高"
                    elif _ahp > 60:
                        _hc, _hc_note = 74.0, f"PE={_ahp:.0f} 偏高"
                if pb is not None and float(pb) > 0 and not _pe_cheap_h:
                    _bhp = float(pb)
                    _pbc, _pbn = 100.0, ""
                    if _bhp > 25:
                        _pbc, _pbn = 50.0, f"PB={_bhp:.1f} 极端"
                    elif _bhp > 15:
                        _pbc, _pbn = 62.0, f"PB={_bhp:.1f} 极高"
                    elif _bhp > 10:
                        _pbc, _pbn = 74.0, f"PB={_bhp:.1f} 偏高"
                    if _pbc < _hc:
                        _hc, _hc_note = _pbc, _pbn
                if _hc < 100.0 and base_score > _hc:
                    base_score = _hc
                    rationale_parts_abs_cap = _hc_note
                else:
                    rationale_parts_abs_cap = ""
            else:
                rationale_parts_abs_cap = ""
        rationale_parts: list[str] = []
        if _is_bank:
            rationale_parts.append(
                "银行估值模板：股息率+PB+相对同业+资本缓冲；"
                "自身PE历史高分位不作主扣分锚；整体合理偏低，非深度低估"
            )
        elif is_div:
            rationale_parts.append(
                dividend_valuation_note(
                    dividend_yield_pct=div_profile.get("dividend_yield_pct"),
                    payout_ratio_pct=div_profile.get("payout_ratio_pct"),
                    pe_percentile=pe_pct,
                )
            )
            rationale_parts.append(
                "红利/高股息口径：以股息率、分红比例、国债利差与现金流覆盖为主，弱化 PE/PB/PEG 历史分位"
            )
        elif is_growth:
            rationale_parts.append(
                "成长/周期反转口径：PE/PB 极端值不直接判高估，"
                "参考毛利率（技术壁垒）、营收增速（赛道景气）与周期位置"
            )
        elif _is_cycle_anchor:
            rationale_parts.append(
                "强周期口径：不使用 PE 历史分位（利润在顶/在底时 PE 方向相反），"
                "改以 PB 历史分位 + 跨周期中性利润 PE + 股息率−国债利差为锚；"
                "仅当低 PE 与利润处周期中低位同时成立才确认低估"
                + (
                    f"（当前利润位置 {float(position_ratio):.2f}× 跨周期中性利润）"
                    if position_ratio is not None
                    else "（跨周期窗口不足，位置未判定）"
                )
            )
        if breakdown:
            parts = [f"{b['factor']}{b['points']:.0f}" for b in breakdown]
            verb = "加权" if is_div and not is_cycle_val else "均值"
            # 若被绝对估值硬封顶改写，构成行的数值已不等于各因子的加权和 ——
            # 必须显式标注，否则「构成：… → 均值 74」会被误读为算错（铁律 4）。
            _sum_note = "（原值）" if not rationale_parts_abs_cap else "（封顶前原值）"
            rationale_parts.append(
                "构成：" + "、".join(parts) + f" → {verb} {base_score:.0f}{_sum_note}"
            )
        else:
            rationale_parts.append("暂无相对估值信号，采用默认中性分")
        if rationale_parts_abs_cap:
            rationale_parts.append(
                f"绝对估值硬封顶：{rationale_parts_abs_cap}，base 封顶至 {base_score:.0f}"
            )

        haircut = 0.0
        # 高成长科技股：现金流滞后是常态，不因现金流低分扣减估值
        # 金融/地产等：通用 FCF 口径不适用，跳过现金流折减
        revenue_yoy_hg = meta.get("revenue_yoy")
        is_high_growth_val = revenue_yoy_hg is not None and float(revenue_yoy_hg) >= 30
        if (
            not skip_cf_haircut
            and not is_high_growth_val
            and cashflow_score is not None
            and cashflow_score < 45
        ):
            cheap_looking = any(
                (rel.get(k) or {}).get("signal") == "低估" for k in ("PE_TTM", "PB", "PEG")
            ) or base_score >= 70
            if cheap_looking or base_score >= 60:
                haircut = min(
                    VALUATION_HAIRCUT_MAX, max(8.0, (45.0 - float(cashflow_score)) * 0.55)
                )
                rationale_parts.append(
                    f"现金流质量仅 {cashflow_score:.0f} 分，估值合理性折减 {haircut:.0f} 分"
                    f"（账面估值偏便宜但造血不足）"
                )

        # ── 周期陷阱折减：与现金流折减取 max，不叠加 ──────────────────
        # 单只票在两个理由同时成立时只吃一次折减，避免惩罚叠加把周期股
        # 一路打到地板（铁律：惩罚有限度、禁止叠加）。
        cycle_haircut = 0.0
        _ind_c = str(meta.get("industry") or "").strip()
        if _ind_c in STRONG_CYCLICAL_INDUSTRIES and not is_div:
            pe_pct_c = (rel.get("PE_TTM") or {}).get("percentile_5y")
            pb_pct_c = (rel.get("PB") or {}).get("percentile_5y")
            roe_c_raw = meta.get("latest_roe")
            roe_c = float(roe_c_raw) if roe_c_raw is not None else None
            _trap_asset = cycle_trap_hit(pe_pct_c, pb_pct_c, roe_c)
            _trap_peak = cycle_peak_trap_hit(pe_pct_c, pe, position_ratio)
            # 真低估双条件：低 PE **且** 利润未处周期中高位。只有低 PE 而利润
            # 已在跨周期中性利润之上（position ≥1.15×）= 顶点假便宜，绝不确认低估。
            _pe_cheap = (
                pe_pct_c is not None and float(pe_pct_c) <= CYCLE_TRAP_PE_PCT_MAX
            ) or (pe is not None and 0 < float(pe) <= CYCLE_TRAP_PE_ABS_MAX)
            _profit_low = position_ratio is not None and float(position_ratio) <= 1.0
            _cyc = _cycle_stats or {}
            result["cycle_position"] = {
                "position_ratio": position_ratio,
                "cycle_avg_profit": _cyc.get("avg"),
                "cycle_median_profit": _cyc.get("median"),
                # 判据实际使用的中性利润（窗口中位数）—— 与成长侧闸门同源同口径。
                "cycle_neutral_profit": _cyc.get("neutral"),
                "cycle_cagr_pct": _cyc.get("cagr_pct"),
                "neutral_pe": cycle_neutral_pe,
                "period": (
                    f"{str(_cyc.get('base_period'))[:4]}–{str(_cyc.get('latest_period'))[:4]}"
                    if _cyc.get("base_period")
                    else None
                ),
                "series": _cyc.get("series"),
                "pe_cheap": bool(_pe_cheap),
                "profit_cycle_low": bool(_profit_low),
                "true_undervalued": bool(_pe_cheap and _profit_low),
            }
            # 盈利中枢确认：仅当利润已处周期中高位（或 peak 判据命中）才折减；
            # 资产端三角命中但利润仍在中枢附近/之下 → 仅提示，防误伤修复初期。
            _roe_above_mid = (
                position_ratio is not None
                and float(position_ratio) >= CYCLE_PEAK_POSITION_MIN
            )
            if _trap_peak or (_trap_asset and _roe_above_mid):
                cycle_haircut = CYCLE_TRAP_HAIRCUT
                result["cycle_trap_warning"] = True
                _bits: list[str] = []
                if pe_pct_c is not None:
                    _bits.append(f"PE 历史分位 {float(pe_pct_c):.0f}%")
                if pe is not None and float(pe) > 0:
                    _bits.append(f"PE {float(pe):.1f}x")
                if position_ratio is not None:
                    _bits.append(f"利润位置 {float(position_ratio):.2f}× 跨周期中性利润")
                if pb_pct_c is not None:
                    _bits.append(f"PB 历史分位 {float(pb_pct_c):.0f}%")
                if roe_c is not None:
                    _bits.append(f"ROE {roe_c:.1f}%")
                result["cycle_trap_note"] = (
                    f"{_ind_c}：" + "、".join(_bits)
                    + "，典型景气高点特征，低 PE 不等于低估"
                )
                rationale_parts.append(
                    result["cycle_trap_note"] + f"，估值合理性折减 {cycle_haircut:.0f} 分"
                )
            elif _trap_asset and not _roe_above_mid:
                result["cycle_trap_warning"] = True
                result["cycle_trap_note"] = (
                    f"{_ind_c}：低PE+高PB+高ROE 呈周期特征，但盈利未显著高于"
                    f"跨周期中性利润，仅提示周期风险、不作估值折减"
                )
                rationale_parts.append(result["cycle_trap_note"])
            elif _pe_cheap and not _profit_low:
                rationale_parts.append(
                    "PE 显低但利润仍在跨周期中性利润之下（周期中低位），"
                    "未确认低估亦不按顶点折减"
                )
        if cycle_haircut > haircut:
            haircut = cycle_haircut
            # 周期折减胜出时，现金流折减的文案不再成立（分数只减了一次），
            # 必须把误导性的那句话摘掉，否则文案与实际扣分口径不符。
            rationale_parts = [p for p in rationale_parts if "造血不足" not in p]

        final_score = max(20.0, base_score - haircut)
        result["composite_valuation_score"] = final_score
        result["valuation_score_breakdown"] = breakdown
        result["valuation_score_base"] = round(base_score, 1)
        result["valuation_score_haircut"] = round(haircut, 1)
        result["valuation_rationale"] = "；".join(rationale_parts)

        if not fin_df.empty:
            result["dcf"] = self._build_dcf(fin_df, market, meta)
            # ── 银行：通用 FCF-DCF 无定价意义，强制剔除 ──
            if _is_bank:
                dcf_r = result["dcf"]
                dcf_r["role"] = "not_applicable_bank"
                dcf_r["suppressed"] = True
                dcf_r["is_reliable"] = False
                dcf_r["display_label"] = "通用DCF不适用于银行"
                dcf_r["intrinsic_value_per_share"] = None
                dcf_r["margin_of_safety_pct"] = None
                dcf_r["note"] = (
                    "银行不适用通用 FCF-DCF（经营现金流−资本开支对存款类机构无定价意义）；"
                    "内在价值请见 DDM 主锚 + PB-ROE 辅锚"
                )
            # ── 高成长：主锚已是中性 DCF；评分侧仍避免被 DCF 安全边际单独拉低 ──
            revenue_yoy_v = meta.get("revenue_yoy")
            if (not _is_bank) and revenue_yoy_v is not None and float(revenue_yoy_v) >= 30:
                dcf_r = result["dcf"]
                # role 由 _build_dcf 标成 normal_growth（入池）或保留 high 仅在 dcf_high
                if dcf_r.get("role") != "normal_growth":
                    dcf_r["display_label"] = "DCF内在价值（高成长对照）"
                if final_score < 55:
                    final_score = 60.0
                    result["composite_valuation_score"] = final_score
                    _bd = result.get("valuation_score_breakdown") or []
                    _has_peg = any("PEG" in str(b.get("factor") or "") for b in _bd)
                    _note = "；高成长股估值以中性DCF×DDM交叉+相对估值为主"
                    _note += (
                        "，PEG/PS 已纳入构成"
                        if _has_peg
                        else "（PEG 未纳入本次构成：成长口径未确认）"
                    )
                    result["valuation_rationale"] = (
                        (result.get("valuation_rationale") or "") + _note
                    )
            # ── 强周期股：禁用峰值 DCF 作定价锚（**仅展示口径**）──────────
            # 周期股景气高点的 FCF 被永续外推 → DCF 系统性高估，故内在价值改由
            # 「正常化利润 + PB-ROE 锚」承担（见 result["intrinsic_value"]）。
            # 注意：此处**不清空** intrinsic_value_per_share —— 它仍是估值分
            # 「无相对估值信号」兜底路径（本函数末尾）的输入，清空会改变
            # composite_valuation_score，那是另一套口径流程。
            elif (not _is_bank) and _ind_anchor in STRONG_CYCLICAL_INDUSTRIES and not is_div:
                dcf_r = result["dcf"]
                dcf_r["role"] = "not_applicable_cyclical"
                dcf_r["suppressed"] = True
                dcf_r["display_label"] = "周期股禁用峰值DCF"
                dcf_r["note"] = (
                    (dcf_r.get("note") or "")
                    + "；强周期股不以峰值 FCF 的 DCF 作定价锚（利润在周期顶点时 "
                    "DCF 会被系统性高估），内在价值请见「周期正常化锚」"
                )

        # 红利/银行/高分红/成长：构建 DDM（银行必建，作主锚）
        payout_ratio_pct = meta.get("payout_ratio_pct")
        is_high_payout = (
            payout_ratio_pct is not None and float(payout_ratio_pct) >= 60
        )
        if (_is_bank or is_div or is_high_payout or is_growth) and not fin_df.empty:
            result["ddm"] = self._build_ddm(market, meta, bank_mode=_is_bank)

        # ── 内在价值：先分类 → 再选模型 → 最后交叉验证 ──────────────────
        # 与 composite_valuation_score（估值分）严格分离：本块是展示参考锚，
        # 不参与任何评分。取代原先「DCF 40% + DDM 40% + 机构目标价 20%」的
        # 固定拼盘 —— 那种拼法对周期股等于用峰值 DCF 定价，对红利股又让 DCF
        # 的抑制形同虚设（被抑制后权重被静默归一化给 DDM）；
        # 且「机构目标价」至今无数据源，恒 None，20% 权重从来只体现在文案里。
        intrinsic = self._build_intrinsic_value(
            fin_df=fin_df,
            market=market,
            meta=meta,
            result=result,
            div_profile=div_profile,
            is_div=is_div,
            is_growth=is_growth,
            cycle_stats=_cycle_stats,
            is_bank=_is_bank,
        )
        result["intrinsic_value"] = intrinsic
        # 旧键位保留（shape 已由「固定拼盘」改为「按 style 选模」）：
        # 全仓检索确认无其他消费方，仅作向后兼容的键位占位。
        result["combined_intrinsic_value"] = {
            "intrinsic_value_per_share": intrinsic.get("intrinsic_value_per_share"),
            "components": [
                {"model": k, "value": v.get("value"), "weight": None}
                for k, v in (intrinsic.get("models") or {}).items()
            ],
            "note": intrinsic.get("note"),
            "cross_model": intrinsic.get("cross_model"),
            "cross_basis": intrinsic.get("cross_basis"),
            "conservative": intrinsic.get("conservative"),
            "style": intrinsic.get("style"),
            "auxiliary": intrinsic.get("auxiliary") or {},
        }

        # 无相对估值信号时：仅用「可信」DCF 的安全边际粗估，避免默认 55 / 爆表估值污染分数
        dcf = result.get("dcf") or {}
        if not scores and dcf.get("intrinsic_value_per_share"):
            # 高增情景对照：不单独用其安全边际打高分/低分
            if dcf.get("role") == "high_growth_reference":
                result["composite_valuation_score"] = max(final_score, 60.0)
                result["valuation_rationale"] = (
                    (result.get("valuation_rationale") or "")
                    + "；高增情景 DCF 仅作对照，估值分不以该安全边际定锚"
                )
            elif dcf.get("is_reliable"):
                price = market.get("price")
                iv = dcf["intrinsic_value_per_share"]
                if price and float(price) > 0:
                    mos = (float(iv) - float(price)) / float(price)
                    if mos > 0.3:
                        result["composite_valuation_score"] = 82.0
                    elif mos > 0:
                        result["composite_valuation_score"] = 70.0
                    else:
                        result["composite_valuation_score"] = 50.0
                    result["valuation_rationale"] = (
                        f"无相对估值信号，按 DCF 安全边际 {mos * 100:.0f}% 给分 "
                        f"{result['composite_valuation_score']:.0f}"
                    )

        return result

    @staticmethod
    def _bvps(fin_df: pd.DataFrame, market: dict, meta: dict) -> tuple[float | None, str]:
        """每股净资产（BVPS）。行情口径优先，其次由 EPS/ROE 还原。

        只做「取数」，不参与任何判定；两条路径都不可得时返回 None + 来源留痕，
        由 `models.intrinsic` 决定退化为「只有正常化 PE 单锚」而不是拿 0 凑。
        """
        def _num(v: Any) -> float | None:
            try:
                return float(v) if v is not None else None
            except (TypeError, ValueError):
                return None

        price, pb = _num(market.get("price")), _num(market.get("pb"))
        if price and pb and pb > 0:
            return price / pb, "price/PB（行情口径）"
        eps, roe = _num(meta.get("eps")), _num(meta.get("latest_roe"))
        if eps is not None and roe is not None and roe > 0:
            # 净资产 ≈ 净利/ROE，股本 ≈ 净利/EPS → BVPS ≈ EPS/(ROE/100)
            # 中报 EPS 会低估 BVPS，优先行情 PB 路径
            latest = str(meta.get("latest_report") or "")
            if latest and not latest.endswith("1231"):
                pass  # 继续尝试，但宁可用 PB
            else:
                return eps / (roe / 100.0), "EPS÷ROE 还原（无 PB 数据）"
        return None, "缺失"

    @staticmethod
    def _sanitize_market_pe(
        market: dict[str, Any],
        meta: dict[str, Any],
        fin_df: pd.DataFrame,
    ) -> None:
        """亏损不输出负 PE；TTM 失真时尝试用最近年报 EPS 对齐成长窗口。

        另算常态 EPS/PE：剔爆款峰值后中位，并在极端增速时并入 2026E 代理区间，
        避免用「利润顶点年报」单独支撑低估结论。
        """
        pe_raw = market.get("pe_ttm")
        price = market.get("price")
        try:
            pe_f = float(pe_raw) if pe_raw is not None else None
        except (TypeError, ValueError):
            pe_f = None
        try:
            price_f = float(price) if price is not None else None
        except (TypeError, ValueError):
            price_f = None

        annual_eps, _ = FundamentalEngine._annual_eps_stats(fin_df, meta)
        latest_report = str(meta.get("latest_report") or "")
        pe_basis = "行情TTM"

        if pe_f is not None and pe_f <= 0:
            # 负/零 PE 无意义：先清空，再用年报 EPS 重算（若年报仍盈利）
            market["pe_ttm"] = None
            market["pe_ttm_raw"] = pe_f
            if annual_eps is not None and annual_eps > 0 and price_f and price_f > 0:
                market["pe_ttm"] = round(price_f / annual_eps, 2)
                pe_basis = "年报EPS对齐"
                market["pe_ttm_note"] = (
                    f"滚动TTM为负（{pe_f:.1f}），已改用最近年报EPS={annual_eps:.3f}"
                    f" 对齐成长窗口（报告期优先年报）"
                )
            else:
                market["pe_ttm_note"] = (
                    "净利窗口亏损，不输出负PE，改看PB/PS"
                )
                pe_basis = "无效(亏损)"
        elif (
            pe_f is not None
            and pe_f > 0
            and annual_eps is not None
            and annual_eps > 0
            and price_f
            and price_f > 0
            and latest_report
            and not latest_report.endswith("1231")
            and bool(meta.get("profit_yoy_extreme"))
        ):
            # 极端增速 + 非年报最新期：补一年报对齐 PE 供对照（主 pe_ttm 仍保留 TTM）
            aligned = round(price_f / annual_eps, 2)
            market["pe_ttm_annual_aligned"] = aligned
            market["pe_ttm_note"] = (
                f"净利窗口对齐提示：成长性多用年报口径，年报对齐PE={aligned:.1f}"
                f"（行情TTM={pe_f:.1f}）"
            )
            pe_basis = "行情TTM+年报对照"

        market["pe_ttm_basis"] = pe_basis

        # ── 常态 EPS / PE（并列展示，评分优先用常态锚）──
        normal = FundamentalEngine._estimate_eps_normal(fin_df, meta)
        if normal and price_f and price_f > 0:
            eps_n = normal["eps_normal"]
            eps_lo = normal["eps_normal_lo"]
            eps_hi = normal["eps_normal_hi"]
            market["eps_normal"] = eps_n
            market["eps_normal_lo"] = eps_lo
            market["eps_normal_hi"] = eps_hi
            market["eps_blockbuster_excluded"] = normal.get("eps_blockbuster_excluded")
            if eps_n and eps_n > 0:
                market["pe_normal"] = round(price_f / eps_n, 2)
            if eps_hi and eps_hi > 0:
                market["pe_normal_lo"] = round(price_f / eps_hi, 2)
            if eps_lo and eps_lo > 0:
                market["pe_normal_hi"] = round(price_f / eps_lo, 2)
            pe_ann = market.get("pe_ttm") or market.get("pe_ttm_annual_aligned")
            pe_n = market.get("pe_normal")
            pe_n_lo = market.get("pe_normal_lo")
            pe_n_hi = market.get("pe_normal_hi")
            if pe_n is not None and pe_n_lo is not None and pe_n_hi is not None:
                band = f"{min(pe_n_lo, pe_n_hi):.0f}—{max(pe_n_lo, pe_n_hi):.0f}"
                market["pe_normal_note"] = (
                    f"PE {pe_ann:.1f}（年报口径）并列 "
                    f"PE {band}（常态/2026E口径，eps_normal={eps_n:.3f}）"
                    if pe_ann is not None
                    else f"PE {band}（常态/2026E口径，eps_normal={eps_n:.3f}）"
                )
                # 并入 pe_ttm_note，前端现有字段即可看到双口径
                _extra = market["pe_normal_note"]
                if market.get("pe_ttm_note"):
                    if "常态" not in str(market["pe_ttm_note"]):
                        market["pe_ttm_note"] = f"{market['pe_ttm_note']}；{_extra}"
                else:
                    market["pe_ttm_note"] = _extra

        if market.get("pe_ttm_note"):
            meta.setdefault("_pe_align_warning", market["pe_ttm_note"])

    @staticmethod
    def _annual_eps_list(fin_df: pd.DataFrame) -> list[float]:
        """年报正 EPS 序列（按时间顺序）。"""
        vals: list[float] = []
        if fin_df is None or fin_df.empty or "eps" not in fin_df.columns:
            return vals
        for _, r in fin_df.iterrows():
            rd = str(r.get("report_date") or "")
            if rd and len(rd) >= 8 and not rd.endswith("1231"):
                continue
            try:
                e = float(r.get("eps"))
            except (TypeError, ValueError):
                continue
            if e == e and e > 0:
                vals.append(e)
        return vals

    @staticmethod
    def _estimate_eps_normal(
        fin_df: pd.DataFrame, meta: dict
    ) -> dict[str, Any] | None:
        """常态 EPS：median([近年剔爆款, 2026E代理])。

        无机构一致预期数据源时，极端增速/爆款年用 peak×0.45~0.55 作 2026E 代理
        （对应光线类「峰值年报 EPS→常态约一半」的量级）。
        """
        vals = FundamentalEngine._annual_eps_list(fin_df)
        if not vals:
            try:
                e = float(meta.get("eps")) if meta.get("eps") is not None else None
            except (TypeError, ValueError):
                e = None
            if e is None or e <= 0:
                return None
            vals = [e]

        peak = max(vals)
        others = [e for e in vals if e < peak * 0.85]
        med_rest = None
        if others:
            s = sorted(others)
            med_rest = (
                s[len(s) // 2]
                if len(s) % 2
                else (s[len(s) // 2 - 1] + s[len(s) // 2]) / 2.0
            )
        elif len(vals) >= 2:
            s = sorted(vals[:-1])
            med_rest = (
                s[len(s) // 2]
                if len(s) % 2
                else (s[len(s) // 2 - 1] + s[len(s) // 2]) / 2.0
            )
        blockbuster = bool(
            med_rest is not None and med_rest > 0 and peak >= 2.0 * med_rest
        )
        extreme = bool(meta.get("profit_yoy_extreme")) or blockbuster

        sample: list[float] = []
        if blockbuster:
            sample.extend(e for e in vals if e < peak * 0.85)
        else:
            sample.extend(vals[-4:])
        if extreme:
            # 2026E 代理区间（无一致预期时）
            sample.append(peak * 0.45)
            sample.append(peak * 0.55)
        sample = [e for e in sample if e > 0]
        if not sample:
            sample = list(vals)

        s = sorted(sample)
        if len(s) % 2:
            eps_normal = s[len(s) // 2]
        else:
            eps_normal = (s[len(s) // 2 - 1] + s[len(s) // 2]) / 2.0

        if extreme:
            eps_lo = peak * 0.44
            eps_hi = peak * 0.56
        else:
            eps_lo = min(sample)
            eps_hi = max(sample)

        return {
            "eps_normal": round(eps_normal, 4),
            "eps_normal_lo": round(min(eps_lo, eps_normal), 4),
            "eps_normal_hi": round(max(eps_hi, eps_normal), 4),
            "eps_blockbuster_excluded": blockbuster,
            "eps_annual_peak": round(peak, 4),
        }

    @staticmethod
    def _annual_eps_stats(
        fin_df: pd.DataFrame, meta: dict
    ) -> tuple[float | None, float | None]:
        """从年报序列取最近全年 EPS 与近 5 年中位数（供周期锚，避开中报累计）。"""
        vals = FundamentalEngine._annual_eps_list(fin_df)
        if not vals:
            return None, None
        latest = vals[-1]
        window = vals[-5:]
        med = sorted(window)[len(window) // 2] if window else None
        # 偶数窗口取中间两值均值
        if window and len(window) % 2 == 0:
            s = sorted(window)
            med = (s[len(s) // 2 - 1] + s[len(s) // 2]) / 2.0
        _ = meta
        return latest, med

    def _build_intrinsic_value(
        self,
        *,
        fin_df: pd.DataFrame,
        market: dict,
        meta: dict,
        result: dict,
        div_profile: dict,
        is_div: bool,
        is_growth: bool,
        cycle_stats: dict[str, Any] | None,
        is_bank: bool = False,
    ) -> dict[str, Any]:
        """把引擎已有数据组装成 row，交给 `models.intrinsic`（分类/选模/交叉）。

        本方法只做「取数与口径注入」，不做任何模型运算与判定 —— 分类、模型公式、
        交叉规则全部在 `app.analysis.models.intrinsic` 内，单一实现、可独立单测。
        """
        try:
            price = float(market["price"]) if market.get("price") else None
        except (TypeError, ValueError):
            price = None

        # 每股分红（DPS）：真实分红历史优先，回退「股息率×股价」——与 _build_ddm 同源
        div_info = meta.get("dividend") or {}
        dps = None
        try:
            d0 = div_info.get("d0")
            if d0 is not None and float(d0) > 0:
                dps = float(d0)
        except (TypeError, ValueError):
            dps = None
        if dps is None and market.get("dividend_yield") is not None and price:
            dps = float(market["dividend_yield"]) / 100.0 * price

        # 正常化 EPS：跨周期中性利润（窗口中位数）/ 股本
        # —— 与估值打分「中性利润 PE」用的是同一次 cross_cycle_stats 产出（铁律10），
        # 不是另算一套「5 年中位 EPS」。
        eps_normalized = None
        shares_for_eps, shares_src = self._resolve_shares(fin_df, market, meta, warn=False)
        neutral = (cycle_stats or {}).get("neutral")
        if neutral is not None:
            try:
                neutral_f = float(neutral)
            except (TypeError, ValueError):
                neutral_f = 0.0
            # 默认 10 亿股不可靠：宁缺毋滥，避免假「正常化 EPS」
            if (
                neutral_f > 0
                and shares_for_eps
                and shares_for_eps > 0
                and shares_src != "default_1e9"
            ):
                eps_normalized = neutral_f / shares_for_eps
                _ = shares_src

        # 年报 EPS 序列：供周期锚回退（禁止把中报累计 EPS 当全年）
        eps_annual_latest, eps_5y_median = self._annual_eps_stats(fin_df, meta)
        latest_report = str(meta.get("latest_report") or "")
        eps_is_interim = bool(latest_report) and not latest_report.endswith("1231")

        bvps, bvps_src = self._bvps(fin_df, market, meta)
        _ = bvps_src

        # 分红率：优先真实披露值；缺失时用红利分类里的估算值（该估算同时供
        # 红利框架的「分红比例」因子使用，保持同一份口径）。
        payout_pct = meta.get("payout_ratio_pct")
        if payout_pct is None:
            payout_pct = div_profile.get("payout_ratio_pct")

        from app.analysis.config.company_profiles import get_company_profile

        _prof = get_company_profile(
            str(meta.get("name") or market.get("name") or ""),
            str(meta.get("symbol") or market.get("symbol") or ""),
        )
        soft_cyclical = bool(
            _prof.get("cyclical_integrated") or _prof.get("cyclical_soft")
        )
        # ROE 趋势：中报年化 vs 最新年报 ROE（有则用）
        roe_trend = None
        try:
            if meta.get("annualized_interim_roe") is not None and meta.get("latest_roe") is not None:
                roe_trend = float(meta["annualized_interim_roe"]) - float(meta["latest_roe"])
        except (TypeError, ValueError):
            roe_trend = None

        row: dict[str, Any] = {
            "industry": str(meta.get("industry") or "").strip(),
            "price": price,
            "pe_ttm": market.get("pe_ttm"),
            "pb": market.get("pb"),
            "pb_percentile": market.get("pb_percentile"),
            "dividend_yield": market.get("dividend_yield"),
            "payout_ratio_pct": payout_pct,
            "dividend_per_share": dps,
            # eps_ttm：周期锚侧会再做 interim 年化；此处仍传最新披露值供留痕
            "eps_ttm": meta.get("eps"),
            "eps_normalized": eps_normalized,
            "eps_5y_median": eps_5y_median,
            "eps_annual_latest": eps_annual_latest,
            "eps_report_date": latest_report or None,
            "eps_is_interim": eps_is_interim,
            "latest_report": latest_report or None,
            "bvps": bvps,
            "roe_ttm": meta.get("latest_roe"),
            "roe_trend": roe_trend,
            "profit_yoy": meta.get("profit_yoy"),
            "soft_cyclical": soft_cyclical,
            "cyclical_integrated": soft_cyclical,
            # growth_score 此处不注入：引擎传的是权威 is_growth_stock，
            # 模块自带的 growth_score 阈值只服务于独立运行/单测。
            "growth_score": None,
            "is_bank": bool(is_bank),
        }

        # ── 注入引擎已有的 DCF / DDM，避免同一份模型在本仓算两遍（铁律10）──
        dcf_obj = result.get("dcf") or {}
        dcf_value = dcf_obj.get("intrinsic_value_per_share")
        dcf_reliable = bool(dcf_obj.get("is_reliable"))
        dcf_high_v = dcf_obj.get("dcf_high") or dcf_obj.get("scenario_optimistic")
        dcf_payload = None
        if dcf_obj.get("role") == "not_applicable_bank":
            dcf_payload = {
                "value": None,
                "note": dcf_obj.get("note"),
                "reliable": False,
                "role": "not_applicable_bank",
            }
        elif dcf_value is not None:
            _note = (
                f"三阶段 DCF（真实 FCF 口径：{dcf_obj.get('fcf_source') or '未知'}；"
                f"股本来源：{dcf_obj.get('shares_source') or '未知'}）"
            )
            if dcf_obj.get("role") == "normal_growth":
                _note += "；中性DCF（常态增速≈8%）入池；高增情景仅乐观区间上沿"
            elif dcf_obj.get("role") == "high_growth_reference":
                _note += "；高增/峰值情景 DCF 只作对照，不参与加权中枢"
            elif not dcf_reliable:
                _note += (
                    "；该 DCF 已被标记不可信（估值偏离或股本缺失），"
                    "仍参与交叉但按保守侧取 min（不会被其高值拉高）"
                )
            dcf_payload = {
                "value": dcf_value,
                "note": _note,
                "reliable": dcf_reliable,
                "role": dcf_obj.get("role"),
                "dcf_high": dcf_high_v,
            }

        ddm_obj = result.get("ddm") or {}
        ddm_value = None
        for _sc in ddm_obj.get("scenarios") or []:
            if _sc.get("name") == "中性":
                ddm_value = _sc.get("intrinsic_value_per_share")
                break
        ddm_payload = None
        if ddm_value is not None:
            _ddm_note = (
                f"DDM 戈登中性情景（D0={ddm_obj.get('d0')} 元，"
                f"{ddm_obj.get('d0_source') or '来源未知'}）"
            )
            if ddm_obj.get("bank_mode"):
                _ddm_note += "；银行口径 r=4.7%、g=2%"
            ddm_payload = {
                "value": ddm_value,
                "note": _ddm_note,
                "reliable": True,
            }

        out = compute_intrinsic_value(
            row,
            dcf=dcf_payload,
            ddm=ddm_payload,
            is_dividend_asset=is_div,
            is_growth_stock=is_growth,
            cyclical_industries=STRONG_CYCLICAL_INDUSTRIES,
            is_bank=is_bank,
        )
        out["bvps_source"] = bvps_src
        out["eps_normalized_source"] = (
            "跨周期中性利润（窗口中位数）÷股本" if eps_normalized is not None else None
        )
        return out

    @staticmethod
    def _apply_value_trap_veto(
        val_score: float,
        valuation: dict[str, Any],
        composite: float,
        letter: str,
        modules: dict[str, ModuleResult],
        *,
        name: str,
        compose_fn,
        industry: str = "",
        disable_roic_trap: bool = False,
        cap: float = 28.0,
    ) -> tuple[float, dict[str, Any], float, str]:
        """
        价值陷阱一票否决：综合已是 E、ROIC<WACC、ST/退市/连续亏损时，
        相对估值（低 PB 等）不得给高分，锁定 ≤cap 并重算综合分。
        """
        reasons: list[str] = []
        prof = modules.get("profitability")
        risk = modules.get("risk")
        cf = modules.get("cashflow")

        if letter == "E":
            reasons.append("综合评级已为 E")
        if prof is not None and prof.metadata.get("roic_below_wacc"):
            # 盈利模块优先用 3 年均值判定；仅单期且无归一化时不锁估值（防会计便宜误杀）
            has_multi = prof.metadata.get("roic_normalized") is not None
            years_below = int(prof.metadata.get("roic_below_wacc_years") or 0)
            if has_multi or years_below >= 2:
                reasons.append("ROIC低于WACC")
            elif years_below == 0 and has_multi is False:
                # 兼容：模块已标 below 但未写归一化字段 → 仍采纳（历史行为）
                reasons.append("ROIC低于WACC")
        if risk is not None and risk.metadata.get("delist_risk"):
            reasons.append("存在退市/ST风险标识")
        if risk is not None and int(risk.metadata.get("consecutive_loss_years") or 0) >= 2:
            reasons.append(f"净利润连续{int(risk.metadata['consecutive_loss_years'])}年亏损")
        if cf is not None and cf.metadata.get("paper_wealth"):
            reasons.append("亏损现金背离（纸面富贵）")
        name_u = (name or "").upper()
        if "ST" in name_u or "退" in (name or ""):
            if "存在退市/ST风险标识" not in reasons:
                reasons.append("证券简称含ST/退")

        # 银行/保险/公用/电信/红利/高成长：禁用 ROIC<WACC 锁估值
        _ = industry
        if disable_roic_trap or (
            prof is not None
            and (
                prof.metadata.get("is_dividend_asset")
                or prof.metadata.get("is_high_growth_quality")
                or prof.metadata.get("is_growth_stock")
            )
        ):
            reasons = [r for r in reasons if r != "ROIC低于WACC"]

        if not reasons:
            return val_score, valuation, composite, letter

        if val_score <= cap:
            valuation = dict(valuation)
            valuation["value_trap_veto"] = True
            valuation["value_trap_message"] = (
                "基本面恶化，低估值为陷阱，不适用相对估值（"
                + "；".join(reasons)
                + "）"
            )
            # 仍写清 rationale，即使分数已低
            base_r = valuation.get("valuation_rationale") or ""
            valuation["valuation_rationale"] = (
                (base_r + "；" if base_r else "")
                + f"价值陷阱锁定 ≤{cap:.0f}："
                + "、".join(reasons)
            )
            return val_score, valuation, composite, letter

        valuation = dict(valuation)
        valuation["value_trap_veto"] = True
        valuation["valuation_score_base"] = round(val_score, 1)
        valuation["valuation_score_haircut"] = round(max(0.0, val_score - cap), 1)
        valuation["composite_valuation_score"] = cap
        msg = "基本面恶化，低估值为陷阱，不适用相对估值（" + "；".join(reasons) + "）"
        valuation["value_trap_message"] = msg
        base_r = valuation.get("valuation_rationale") or ""
        valuation["valuation_rationale"] = (
            (base_r + "；" if base_r else "")
            + f"价值陷阱一票否决，估值合理性由 {val_score:.0f} 锁定为 {cap:.0f}："
            + "、".join(reasons)
        )
        new_score = float(cap)
        new_composite = compose_fn(new_score)
        new_letter = rating_label(new_composite)
        return new_score, valuation, new_composite, new_letter

    @staticmethod
    def _peg_base_check(window, base: float | None = None) -> str | None:
        """基数校验：正 CAGR 是否由「崩塌趋势」或「过低基期」算出来的。

        ``window`` 用于找**峰值与最新值**（应传完整可用序列，才能看见早期的
        高位与崩塌）；``base`` 是 CAGR 的实际起点净利（3年CAGR 时 = 倒数第4期），
        缺省取 ``window`` 最老一期。

        返回不通过原因（字符串），通过则返回 None。

        两个判据都以「窗口内峰值」为参照，而不是相邻两期比较 —— 「利润腰斩」
        可能是一次性事件（资产减值）也可能是趋势性下滑；与峰值比能同时覆盖，
        且与「基期过低」共用同一条基线。
        """
        try:
            vals = [float(v) for v in window.dropna()]
        except (TypeError, ValueError):
            return None
        if len(vals) < 2:
            return None
        peak = max(vals)
        if peak <= 0:
            return None
        latest = vals[-1]
        if base is None:
            base = vals[0]
        if latest < peak * 0.5:
            return (
                f"最近一期净利不足窗口峰值50%"
                f"（{latest / 1e8:.2f}亿 vs 峰值{peak / 1e8:.2f}亿）"
            )
        if 0 < base < peak * 0.2:
            return (
                f"基期净利过低（{base / 1e8:.2f}亿 < 峰值{peak / 1e8:.2f}亿的20%）"
            )
        return None

    @staticmethod
    def _growth_for_peg(fin_df: pd.DataFrame, meta: dict) -> tuple[float | None, str]:
        """PEG 的分母（全系统唯一来源）。

        **只接受多年年报口径的增速**，且窗口不可用时 PEG 直接判「不适用」：
          1) 年报点 ≥4：近 3 年净利 CAGR；
          2) 年报点 ≥2：全部年报点的 CAGR（跨度须 ≥1 年）作为补充。
        **窗口存在但窗口内负增长/含亏损 → 返回 None，禁止退化成单期同比。**

        为什么必须堵住「回退单期同比」：PEG 的定义是「多年可持续增速」倍率，
        单期同比（尤其周期股底部的低基数反弹）不是可持续增速。混用会造出
        「PE 越贵、越靠一次性暴增算出越便宜」的反向信号。实测（2026-09-21，
        5254 只快照）：走回退分支的 1452 只（27.6%）中 1002 只 PEG<1、437 只
        拿到「PEG核心锚」加分；PE 最高的 25 只（PE 164~285）增速全部等于
        +300%（极值折减上限），即晶丰明源 PE 285.4 / PEG 0.95「低估」这类结论。
        抽查其中 12 只，年报点均为 5 个而 3 年 CAGR 全部为负或不可比
        （亏损基期）——「多年趋势向下 + 单季暴增」正是典型的周期陷阱。

        仅当完全没有多年窗口（新上市票年报点 <2）时才回退单期同比，
        且拒绝已按极值折减过的同比（那是系统对「该增速不可持续」的自认）。

        **基数校验（2026-09-22 新增）**：即使窗口内存量点全为正、CAGR 为正，
        仍需校验「这个正 CAGR 是不是被基数效应或崩塌趋势算出来的」。两类陷阱：

          ① **崩塌趋势**：最近一期净利 < 窗口内峰值 × ``_PEG_PEAK_KEEP``(0.5)。
             立霸股份 603519 净利 6.40亿(2023) → 1.59亿(2024) → 1.57亿(2025)，
             长窗口 CAGR 仍为 +9.27%（起点 2021 年 1.10 亿偏低），但利润已从
             高点腰斩且连续两年下滑 —— 用这个分母算出的 PEG 会「越崩越便宜」。
          ② **基期过低**：起点净利 < 窗口内峰值 × ``_PEG_BASE_KEEP``(0.2)，
             即 CAGR 的增长几乎全部来自「从坑里爬出来」，不代表可持续增速。

        命中任一 → PEG 不适用（返回 None）。**方向只会更严**：把原本会给出
        PEG 的票改判 None，而 PEG 为 None 时全站按保守口径处理（不触发强买入），
        不会产生新的乐观信号。
        """
        if fin_df is not None and not fin_df.empty and "net_profit" in fin_df.columns:
            clean = fin_df["net_profit"].dropna()
            if len(clean) >= 4:
                start, end = float(clean.iloc[-4]), float(clean.iloc[-1])
                if start > 0 and end > 0:
                    cagr = ((end / start) ** (1 / 3) - 1) * 100
                    if cagr > 0:
                        # 校验窗口用完整序列（才看得见早期高位与崩塌），
                        # base 显式传 CAGR 起点（倒数第 4 期）。
                        reason = FundamentalEngine._peg_base_check(clean, start)
                        if reason is not None:
                            return None, f"{reason}，PEG不适用"
                        return round(cagr, 2), "3年净利CAGR"
            if len(clean) >= 2:
                start, end = float(clean.iloc[0]), float(clean.iloc[-1])
                span = max(len(clean) - 1, 1)
                if start > 0 and end > 0:
                    cagr = ((end / start) ** (1 / span) - 1) * 100
                    if cagr > 0:
                        reason = FundamentalEngine._peg_base_check(clean, start)
                        if reason is not None:
                            return None, f"{reason}，PEG不适用"
                        return round(cagr, 2), f"{span}年净利CAGR"
                # 年报窗口已存在但不可用（亏损基期 / 负增长）→ PEG 不适用
                return None, "年报窗口负增长/含亏损，PEG不适用"
        # 极值同比（±300% 折减后）本身就是「该增速不可持续」的自认，不能做 PEG 分母
        if meta.get("profit_yoy_extreme"):
            return None, "单期同比为极值（已折减），不足以做PEG分母"
        yoy = meta.get("profit_yoy")
        if yoy is not None and float(yoy) > 0:
            return round(float(yoy), 2), "最新净利同比（无年报序列）"
        return None, "净利增速"

    @staticmethod
    def _growth_rate(meta: dict) -> float:
        # 前瞻外推场景统一取折减口径，避免把一次性暴增当作长期增速
        raw = meta.get("profit_yoy_forward")
        if raw is None:
            raw = meta.get("profit_yoy")
        if raw is None:
            return 0.05
        raw_f = float(raw)
        # 兼容误传小数（0.25=25%）与正常百分数（25 / 91）
        if 0 < abs(raw_f) < 1.5:
            growth = raw_f
        else:
            growth = raw_f / 100.0
        # 低负债现金奶牛允许略高长期增速上限，避免过度悲观
        dr = meta.get("debt_ratio")
        cap = 0.14 if dr is not None and float(dr) < 30 else 0.12
        # 高毛利高成长：DCF 仍保守，但给更高扩张期增速上限（仍远低于市场叙事）
        gm = meta.get("latest_gross_margin")
        hq = classify_high_growth_quality(
            gross_margin_pct=float(gm) if gm is not None else None,
            profit_yoy_pct=raw_f if abs(raw_f) >= 1.5 else raw_f * 100.0,
        )
        if hq.get("is_high_growth_quality"):
            cap = 0.18
        return max(0.02, min(cap, growth))

    @staticmethod
    def _dynamic_wacc(
        debt_ratio: float | None,
        *,
        is_dividend_asset: bool = False,
        is_high_growth_quality: bool = False,
        interest_bearing_ratio: float | None = None,
        business_model: str = "",
    ) -> float:
        """DCF 折现率。统一委托 `_estimate_wacc_pct`（有息负债率口径），保证全系统单一 WACC。

        此前本函数用「含应付的资产负债率」独立分档：宁德时代 DR 63.65%（含应付
        账款/合同负债）→ 12%，而盈利模块按有息负债率 12.79% 给 7%——同一公司
        两个 WACC。应付账款/合同负债等经营性负债不构成资本成本，
        见 `_estimate_wacc_pct` docstring。
        """
        return _estimate_wacc_pct(
            debt_ratio,
            is_dividend_asset=is_dividend_asset,
            is_high_growth_quality=is_high_growth_quality,
            interest_bearing_ratio=interest_bearing_ratio,
            business_model=business_model,
        ) / 100.0

    @staticmethod
    def _resolve_shares(
        fin_df: pd.DataFrame, market: dict, meta: dict, *, warn: bool = True
    ) -> tuple[float, str]:
        """优先行情股本 → 市值/股价 → 净利润/EPS → 默认 10 亿（告警）。

        ``warn=False`` 供同一只票的第二次取数使用（DCF 与内在价值锚都要股本，
        但「股本缺失」这条告警只需出现一次，否则日志翻倍且无法据此计数）。
        """
        raw = market.get("total_shares")
        if raw is not None and float(raw) > 0:
            return float(raw), "market.total_shares"

        price = market.get("price")
        mcap = market.get("market_cap")
        if price and mcap and float(price) > 0 and float(mcap) > 0:
            shares = float(mcap) / float(price)
            if shares > 1e6:  # 排除明显单位错误
                return shares, "market_cap/price"

        if not fin_df.empty and "net_profit" in fin_df.columns and "eps" in fin_df.columns:
            last = fin_df.iloc[-1]
            np_ = last.get("net_profit")
            eps = last.get("eps")
            if pd.notna(np_) and pd.notna(eps) and abs(float(eps)) > 1e-9:
                shares = float(np_) / float(eps)
                if shares > 1e6:
                    return shares, "net_profit/eps"

        eps = meta.get("eps")
        if eps and not fin_df.empty and "net_profit" in fin_df.columns:
            np_ = fin_df["net_profit"].iloc[-1]
            if pd.notna(np_) and abs(float(eps)) > 1e-9:
                shares = float(np_) / float(eps)
                if shares > 1e6:
                    return shares, "meta.eps"

        if warn:
            logger.warning(
                "[%s] 无法获取有效股本，使用默认值 10亿股，估值结果可能失真",
                meta.get("symbol") or market.get("symbol") or "?",
            )
        return 1e9, "default_1e9"

    @staticmethod
    def _base_fcf(fin_df: pd.DataFrame, symbol: str, *, is_high_growth: bool = False) -> tuple[float | None, str]:
        """真实 FCF = OCF − |CapEx|；为负时降级，高成长用 OCF×0.5（扩张期CapEx偏高，OCF更能反映造血能力）。"""
        ocf = float(fin_df.get("operating_cashflow", pd.Series([0])).iloc[-1] or 0)
        capex_raw = fin_df.get("capital_expenditure", pd.Series([0])).iloc[-1]
        capex = abs(float(capex_raw or 0))
        real_fcf = ocf - capex if ocf else 0.0

        if real_fcf > 0:
            return real_fcf, "ocf-capex"
        if ocf > 0:
            # 高成长科技股：扩张期CapEx偏高导致真实FCF为负，用OCF×0.5近似正常化FCF
            if is_high_growth:
                logger.info("[%s] 高成长股真实FCF为负，使用 OCF*0.5 作为基期（扩张期CapEx偏高）", symbol)
                return ocf * 0.5, "ocf*0.5_high_growth"
            logger.info("[%s] 真实FCF为负/无效，降级使用 OCF*0.3 作为基期", symbol)
            return ocf * 0.3, "ocf*0.3"
        logger.warning("[%s] 无有效现金流数据，跳过 DCF 估值", symbol)
        return None, "skip"

    @staticmethod
    def _dividend_valuation_factors(
        *,
        fin_df: pd.DataFrame,
        meta: dict,
        div_profile: dict,
        pe_pct: float | None,
        pb_pct: float | None,
        cashflow_score: float | None,
    ) -> dict[str, dict[str, Any]]:
        """
        红利股估值四因子加权框架（替代 PE/PB 分位均值）：
        股息率利差 40% + 分红确定性 30% + 自由现金流覆盖 20% + PE 分位 10%
        """
        div_info = meta.get("dividend") or {}
        # 1. 股息率利差（当前股息率 - 10Y 国债）
        dy = div_profile.get("dividend_yield_pct")
        bond = div_profile.get("bond_yield_pct") or CN_10Y_BOND_YIELD_PCT
        spread = (float(dy) - float(bond)) if dy is not None else None
        if spread is not None:
            spread_pct = spread  # 百分点
            if spread_pct >= 2.5:
                spread_score = 88.0
                spread_detail = f"股息率{dy:.1f}%−国债{bond:.1f}%={spread_pct:.1f}pct，利差极宽（≥2.5%）"
            elif spread_pct >= 1.5:
                spread_score = 78.0
                spread_detail = f"股息率{dy:.1f}%−国债{bond:.1f}%={spread_pct:.1f}pct，利差充足（≥1.5%）"
            elif spread_pct >= 0.5:
                spread_score = 65.0
                spread_detail = f"股息率{dy:.1f}%−国债{bond:.1f}%={spread_pct:.1f}pct，利差尚可（≥0.5%）"
            else:
                spread_score = 45.0
                spread_detail = f"股息率{dy:.1f}%−国债{bond:.1f}%={spread_pct:.1f}pct，利差偏薄（<0.5%）"
        else:
            spread_score = 60.0
            spread_detail = "股息率数据缺失，利差无法计算"

        # 2. 分红确定性（真实分红率 + 连续年数 + 承诺）
        payout = div_info.get("payout_ratio_pct") or div_profile.get("payout_ratio_pct")
        consec = div_info.get("consecutive_years")
        det_score = 50.0
        det_parts: list[str] = []
        if payout is not None and float(payout) >= 65:
            det_score += 25
            det_parts.append(f"分红率{float(payout):.1f}%≥65%")
        elif payout is not None and float(payout) >= 50:
            det_score += 15
            det_parts.append(f"分红率{float(payout):.1f}%≥50%")
        elif payout is not None and float(payout) >= 40:
            det_score += 8
            det_parts.append(f"分红率{float(payout):.1f}%≥40%")
        if consec and int(consec) >= 10:
            det_score += 12
            det_parts.append(f"连续分红{int(consec)}年")
        elif consec and int(consec) >= 5:
            det_score += 8
            det_parts.append(f"连续分红{int(consec)}年")
        elif consec and int(consec) >= 3:
            det_score += 4
            det_parts.append(f"连续分红{int(consec)}年")
        # 周期股分红承诺（≥45%）额外加分
        ind = str(meta.get("industry") or "")
        cycle_kw = ("化工", "农化", "化肥", "磷", "矿", "煤炭", "有色", "钢铁", "石油", "天然气")
        if any(k in ind for k in cycle_kw) and payout is not None and float(payout) >= 45:
            det_score += 5
            det_parts.append("周期股分红承诺≥45%")
        # 分红率≥70% 且连续≥15年 → 分红承诺极强
        if payout is not None and float(payout) >= 70 and consec and int(consec) >= 15:
            det_score += 5
            det_parts.append("分红承诺极强")
        det_score = min(det_score, 95.0)
        if not det_parts:
            det_parts.append("分红数据有限")
        certainty_detail = "；".join(det_parts)

        # 3. 自由现金流覆盖（FCF/分红倍数 + OCF/净利辅助）
        ocf_np = meta.get("latest_cash_ratio")  # OCF/净利
        fcf_div_gap = div_info.get("fcf_dividend_gap")
        fcf = div_info.get("fcf")
        cash_total = div_info.get("cash_total")
        cover_score = 50.0
        cover_parts: list[str] = []
        # 核心指标：FCF / 现金分红 覆盖倍数
        fcf_coverage = None
        if fcf is not None and cash_total is not None and float(cash_total) > 0:
            fcf_coverage = float(fcf) / float(cash_total)
        if fcf_coverage is not None:
            if fcf_coverage >= 1.5:
                cover_score += 35
                cover_parts.append(f"FCF/分红={fcf_coverage:.1f}x，覆盖充裕")
            elif fcf_coverage >= 1.0:
                cover_score += 25
                cover_parts.append(f"FCF/分红={fcf_coverage:.1f}x，覆盖无压力")
            elif fcf_coverage >= 0.8:
                cover_score += 12
                cover_parts.append(f"FCF/分红={fcf_coverage:.1f}x，覆盖偏紧")
            else:
                cover_score -= 5
                cover_parts.append(f"FCF/分红={fcf_coverage:.1f}x<1，需消耗存量现金")
        else:
            # 回退：用 OCF/净利代理
            if ocf_np is not None and float(ocf_np) >= 1.5:
                cover_score += 30
                cover_parts.append(f"OCF/净利={float(ocf_np):.2f}，造血充裕")
            elif ocf_np is not None and float(ocf_np) >= 1.0:
                cover_score += 20
                cover_parts.append(f"OCF/净利={float(ocf_np):.2f}，覆盖无压力")
            elif ocf_np is not None and float(ocf_np) >= 0.7:
                cover_score += 10
                cover_parts.append(f"OCF/净利={float(ocf_np):.2f}，覆盖偏紧")
        if cashflow_score is not None and float(cashflow_score) >= 70:
            cover_score += 8
            cover_parts.append(f"现金流质量{float(cashflow_score):.0f}分")
        # 连续高分红历史 → 覆盖信心加分
        if consec and int(consec) >= 15:
            cover_score += 3
        # FCF 覆盖分红缺口（轻扣分，不否决——OCF 仍充裕）
        if fcf_div_gap is not None:
            gap = float(fcf_div_gap)
            if gap < 0:
                cover_score -= 6
                fcf_yi = float(fcf) / 1e8 if fcf and float(fcf) > 1e6 else float(fcf or 0)
                cash_yi = float(cash_total) / 1e8 if cash_total and float(cash_total) > 1e6 else float(cash_total or 0)
                gap_yi = abs(gap) / 1e8 if abs(gap) > 1e6 else abs(gap)
                cover_parts.append(
                    f"FCF {fcf_yi:.0f}亿 < 现金分红 {cash_yi:.0f}亿，缺口{gap_yi:.0f}亿"
                )
            elif gap > 0 and fcf_coverage is None:
                cover_score += 5
                cover_parts.append(f"FCF覆盖分红有余")
        cover_score = max(30.0, min(cover_score, 95.0))
        cover_detail = "；".join(cover_parts) if cover_parts else "现金流覆盖数据不足"

        # 4. PE 历史分位（弱权重 10%，红利框架不作主锚）
        pct_parts: list[str] = []
        if pe_pct is not None:
            pp = float(pe_pct)
            pct_parts.append(f"PE分位{pp:.0f}%")
            if pp >= 90:
                pct_score = 42.0
            elif pp >= 75:
                pct_score = 50.0
            elif pp >= 50:
                pct_score = 58.0
            elif pp >= 30:
                pct_score = 70.0
            elif pp <= 10:
                pct_score = 90.0
            else:
                pct_score = 75.0
        else:
            pct_score = 55.0
        pct_detail = "、".join(pct_parts) + "（弱权重，红利框架不作主锚）" if pct_parts else "PE分位数据缺失（弱权重）"

        return {
            "股息率利差": {"score": spread_score, "detail": spread_detail},
            "分红确定性": {"score": det_score, "detail": certainty_detail},
            "分红现金覆盖": {"score": cover_score, "detail": cover_detail},
            "PE/PB分位": {"score": pct_score, "detail": pct_detail},
        }

    def _build_ddm(
        self, market: dict, meta: dict, *, bank_mode: bool = False
    ) -> dict[str, Any]:
        """
        DDM（戈登股利贴现模型）三情景估值。
        D0 取 meta["dividend"]["d0"]（真实每股分红），回退 股息率×股价。
        银行中性情景：r=4.7%（国债1.7%+溢价3%）、g=2%。
        """
        div_info = meta.get("dividend") or {}
        d0 = div_info.get("d0")
        price = market.get("price")
        dy = market.get("dividend_yield")
        if d0 is None or float(d0) <= 0:
            if dy is not None and price and float(price) > 0:
                d0 = float(dy) / 100.0 * float(price)
                d0_src = "股息率×股价回退"
            else:
                return {
                    "model": "DDM",
                    "d0": None,
                    "scenarios": [],
                    "current_price": price,
                    "note": "D0 数据缺失，跳过 DDM",
                    "bank_mode": bank_mode,
                }
        else:
            d0 = float(d0)
            d0_src = f"分红历史（{div_info.get('fy', '')}年度）"

        if bank_mode:
            # 保守/中性/乐观：银行高股息价值口径（中性对齐国债+3%溢价）
            scenarios_def = [
                ("保守", 0.015, 0.055),
                ("中性", 0.020, 0.047),
                ("乐观", 0.025, 0.042),
            ]
        else:
            scenarios_def = [
                ("保守", 0.02, 0.08),
                ("中性", 0.03, 0.07),
                ("乐观", 0.03, 0.065),
            ]
        scenarios: list[dict[str, Any]] = []
        for name, g, r in scenarios_def:
            model = DDMModel(required_return=r, terminal_growth=g)
            ddm_result = model.value(d0)
            iv = ddm_result.get("intrinsic_value_per_share")
            if iv is not None and price and float(price) > 0:
                mos = round((float(iv) - float(price)) / float(price) * 100, 1)
            else:
                mos = None
            scenarios.append({
                "name": name,
                "terminal_growth": g,
                "required_return": r,
                "intrinsic_value_per_share": round(iv, 2) if iv is not None else None,
                "margin_of_safety_pct": mos,
            })

        # 说明：本返回体刻意**不含**「前瞻股息率 / 前瞻分红」类文字结论。
        # 前瞻口径需要机构 EPS 预测（本仓无数据源，`consensus_target_price` 恒 None）
        # 与中期分红进度，两者都不可得。此前这里有一段硬编码文案 ——
        # 写死「2026 中期已派 0.98 元（分红比例 74%）、EPS 中枢 2.86-3.15 元、
        # 前瞻股息率约 5.5%-6%」，对**任何**走 DDM 的红利股都输出同一串数字
        # （不参与打分、只做展示，但会误导）。已删除。宁可少一句，不臆造。
        if bank_mode:
            _note = (
                f"D0={d0:.2f}元（{d0_src}）；银行DDM："
                "中性 r=4.7%（国债1.7%+溢价3%）、g=2%；"
                "保守 g1.5%/r5.5%、乐观 g2.5%/r4.2%"
            )
        else:
            _note = (
                f"D0={d0:.2f}元（{d0_src}）；"
                "戈登模型 V=D0(1+g)/(r−g)；"
                "保守 g2%/r8%、中性 g3%/r7%、乐观 g3%/r6.5%"
            )
        return {
            "model": "DDM",
            "d0": round(d0, 2),
            "d0_source": d0_src,
            "scenarios": scenarios,
            "current_price": price,
            "bank_mode": bank_mode,
            "note": _note,
        }

    def _build_dcf(self, fin_df: pd.DataFrame, market: dict, meta: dict) -> dict[str, Any]:
        symbol = str(meta.get("symbol") or market.get("symbol") or "")
        # ── 提前检测高成长，用于基期FCF选择与参数适配 ──
        revenue_yoy_val = meta.get("revenue_yoy")
        is_high_growth = revenue_yoy_val is not None and float(revenue_yoy_val) >= 30
        base_fcf, fcf_src = self._base_fcf(fin_df, symbol, is_high_growth=is_high_growth)
        if base_fcf is None:
            return {
                "intrinsic_value_per_share": None,
                "note": "现金流数据缺失，跳过 DCF",
                "is_reliable": False,
                "fcf_source": fcf_src,
                "role": "skipped",
            }

        shares, shares_src = self._resolve_shares(fin_df, market, meta)
        growth = self._growth_rate(meta)
        debt_ratio = meta.get("debt_ratio")
        div_profile = classify_dividend_asset(
            dividend_yield_pct=market.get("dividend_yield"),
            pe_ttm=market.get("pe_ttm"),
            payout_ratio_pct=float(meta["payout_ratio_pct"]) if meta.get("payout_ratio_pct") is not None else None,
            industry=meta.get("industry"),
            cyclical_industries=STRONG_CYCLICAL_INDUSTRIES,
        )
        gm = meta.get("latest_gross_margin")
        if gm is None and not fin_df.empty and "gross_margin" in fin_df.columns:
            gms = fin_df["gross_margin"].dropna()
            if len(gms):
                gm = float(gms.iloc[-1])
        hq = classify_high_growth_quality(
            gross_margin_pct=float(gm) if gm is not None else None,
            profit_yoy_pct=meta.get("profit_yoy"),
        )
        is_hgq = bool(hq.get("is_high_growth_quality"))
        is_div = bool(div_profile.get("is_dividend_asset"))

        # 红利资产：不以 DCF 作定价锚，避免低 WACC 撑出夸张内在价值与相对估值打架
        if is_div:
            return _json_safe(
                {
                    "intrinsic_value_per_share": None,
                    "margin_of_safety_pct": None,
                    "role": "not_applicable_dividend",
                    "suppressed": True,
                    "is_reliable": False,
                    "fcf_source": fcf_src,
                    "shares_source": shares_src,
                    "dividend_asset": True,
                    "high_growth_quality": is_hgq,
                    "note": (
                        "红利/高股息资产不以 DCF 为核心定价依据（已隐藏内在价值与安全边际），"
                        "请以股息率相对十年国债利差及分红稳定性为主锚；"
                        f"资本成本口径 WACC≈{DIVIDEND_ASSET_WACC_PCT:.1f}%"
                    ),
                }
            )

        wacc = self._dynamic_wacc(
            debt_ratio,
            is_dividend_asset=False,
            is_high_growth_quality=is_hgq,
            interest_bearing_ratio=(
                float(meta["interest_bearing_ratio"])
                if meta.get("interest_bearing_ratio") is not None
                else None
            ),
            business_model=business_model_of(
                str(meta.get("name") or market.get("name") or ""),
                symbol,
                str(meta.get("industry") or ""),
            ),
        )
        # ── 高成长科技股（营收增速>30%）：DCF参数适配 ──
        # 半导体等行业用更高WACC（8-10%），永续增速3-5%（原2%）
        industry_str = str(meta.get("industry") or "")
        is_semiconductor = any(k in industry_str for k in ("半导体", "芯片", "集成电路", "封测", "光模块"))
        if is_high_growth:
            # 高成长：永续增速3-5%
            terminal = 0.04 if is_semiconductor else 0.035
            # 半导体行业WACC用8-10%（原可能7%偏低）
            if is_semiconductor and wacc < 0.08:
                wacc = 0.09
        elif is_hgq:
            terminal = 0.03
        elif debt_ratio is not None and float(debt_ratio) <= 30:
            terminal = 0.025
        else:
            terminal = 0.02

        model = DCFModel(wacc=wacc, terminal_growth=terminal)
        need_normal_split = bool(
            is_high_growth
            or meta.get("profit_yoy_extreme")
            or (meta.get("profit_yoy") is not None and abs(float(meta["profit_yoy"])) > 100)
        )

        # 高增/峰值情景（仅乐观区间上沿，不入加权中枢）
        dcf_high = model.value(
            base_fcf=base_fcf,
            high_growth_rate=max(growth, 0.18) if need_normal_split else growth,
            transition_growth_rate=max(0.05, growth * 0.5),
            shares_outstanding=shares,
            growth_cap=0.25 if need_normal_split else 0.15,
        )
        dcf_high_iv = dcf_high.get("intrinsic_value_per_share")

        if need_normal_split:
            # 中性 DCF：常态增速 8% + 基期 FCF 向常态折扣（峰值利润年不可永续）
            base_fcf_normal = base_fcf * (
                0.55 if meta.get("profit_yoy_extreme") else 0.75
            )
            dcf = model.value(
                base_fcf=base_fcf_normal,
                high_growth_rate=0.08,
                transition_growth_rate=0.04,
                shares_outstanding=shares,
                growth_cap=0.10,
            )
            dcf["role"] = "normal_growth"
            dcf["display_label"] = "DCF内在价值（中性/常态增速）"
            dcf["fcf_source"] = f"{fcf_src}+normal_haircut"
            base_note = (
                "中性DCF入池（营收常态增速≈8%，基期FCF已向常态折扣）；"
                f"高增情景IV={dcf_high_iv}仅作乐观区间上沿，不参与加权中枢"
            )
            if is_high_growth:
                base_note += (
                    f"；WACC≈{wacc*100:.1f}%，永续增速{terminal*100:.1f}%"
                )
        else:
            dcf = model.value(
                base_fcf=base_fcf,
                high_growth_rate=growth,
                transition_growth_rate=max(0.03, growth * 0.5),
                shares_outstanding=shares,
            )
            dcf["role"] = "standard"
            dcf["fcf_source"] = fcf_src
            base_note = (
                f"三阶段DCF（WACC≈{wacc*100:.1f}%，永续{terminal*100:.1f}%；"
                f"基期FCF来源={fcf_src}）"
            )

        dcf["shares_source"] = shares_src
        dcf["dcf_high"] = dcf_high_iv
        dcf["scenario_optimistic"] = dcf_high_iv
        if is_hgq and not need_normal_split:
            base_note += (
                f"；高毛利高成长赛道已用 WACC≈{HIGH_GROWTH_WACC_PCT:.1f}%"
            )
        dcf["note"] = base_note
        dcf["dividend_asset"] = False
        dcf["high_growth_quality"] = is_hgq
        dcf["suppressed"] = False

        price = market.get("price")
        iv = dcf.get("intrinsic_value_per_share")
        if price and iv and float(price) > 0:
            dcf["margin_of_safety_pct"] = round((float(iv) - float(price)) / float(price) * 100, 1)
            # 偏离现价 3 倍以上视为不可信（常见原因：股本默认 10 亿 / 高成长叙事未计入）
            if float(iv) > float(price) * 3 or float(iv) < float(price) / 3:
                logger.warning(
                    "[%s] DCF估值异常！计算值: %.2f, 现价: %s, 股本来源: %s, FCF来源: %s",
                    symbol,
                    float(iv),
                    price,
                    shares_src,
                    fcf_src,
                )
                dcf["is_reliable"] = False
                dcf["note"] = base_note + "；估值偏离现价过大，已标记不可信（勿作核心定价）"
            else:
                dcf["is_reliable"] = bool(shares_src != "default_1e9")
            # 高成长且安全边际极差：中性锚仍可信时保留；仅标注勿单独外推
            if is_hgq and float(dcf.get("margin_of_safety_pct") or 0) < -50:
                if dcf.get("role") == "normal_growth":
                    dcf["note"] = base_note + "；相对现价折价较大，请与DDM/相对估值交叉"
                else:
                    dcf["is_reliable"] = False
                    dcf["note"] = (
                        base_note
                        + "；相对现价安全边际极差，仅作压力测试，请勿作为核心定价"
                    )
        else:
            # 无现价对照时：默认股本一律不可信
            dcf["is_reliable"] = bool(iv) and shares_src != "default_1e9"

        return _json_safe(dcf)

    def _generate_summary(
        self,
        score: float,
        letter: str,
        modules: dict[str, ModuleResult],
        warnings: list[str],
        val_score: float,
        cashflow_veto: bool = False,
        compliance_veto: bool = False,
    ) -> str:
        lines = [f"综合评分 {score:.1f} 分，评级 {letter}。"]
        if compliance_veto:
            lines.append(f"  ※ {COMPLIANCE_VETO_MESSAGE}")
        if cashflow_veto:
            lines.append(f"  ※ {CASHFLOW_VETO_MESSAGE}")
        for key in ("profitability", "growth", "cashflow", "solvency"):
            r = modules.get(key)
            if r:
                lines.append(f"  {r.module_name}: {r.score} 分 ({r.level.value})")
        lines.append(f"  估值合理性: {val_score:.1f} 分")
        if warnings:
            lines.append(f"\n共 {len(warnings)} 条风险提示：")
            for w in warnings[:5]:
                lines.append(f"  · {w}")
        return "\n".join(lines)


def skipped_etf_report(symbol: str) -> dict[str, Any]:
    """ETF 不跑个股财报模型：股息率 / 综合分 / 评级留空。"""
    return {
        "symbol": symbol,
        "name": "",
        "industry": "",
        "report_dates": [],
        "composite_score": None,
        "final_rating": None,
        "final_rating_letter": None,
        "cashflow_veto": False,
        "compliance_veto": False,
        "major_risks": {"fatal": False, "events": [], "event_count": 0},
        "modules": {},
        "valuation": {},
        "market": {
            "price": None,
            "pe_ttm": None,
            "pb": None,
            "pe_percentile": None,
            "pb_percentile": None,
            "market_cap": None,
            "dividend_yield": None,
        },
        "warnings": [],
        "summary": "ETF 不适用个股基本面评分，已跳过股息率、综合分与评级。",
        "skipped": True,
        "skip_reason": "etf",
    }


def analyze_symbol_full(
    db: Session,
    symbol: str,
    *,
    use_cache: bool = True,
    **kwargs,
) -> dict[str, Any]:
    sym = normalize_symbol(symbol)
    if use_cache:
        with _analysis_cache_lock:
            hit = _analysis_cache.get(sym)
            if hit and time.time() - hit[0] < ANALYSIS_CACHE_TTL_SEC:
                return _json_safe(hit[2])

    report = _json_safe(FundamentalEngine().run_full_analysis(sym, db=db, **kwargs))
    fingerprint = ",".join(str(x) for x in (report.get("report_dates") or [])[-3:])
    if use_cache and not report.get("skipped"):
        with _analysis_cache_lock:
            _analysis_cache[sym] = (time.time(), fingerprint, report)
    return report


def analyze_symbols_batch(
    symbols: list[str],
    *,
    use_cache: bool = True,
    progress: ProgressCb | None = None,
) -> dict[str, Any]:
    """批量深度基本面分析：共享财报预热 + 进程内缓存 + 有限并发。"""
    wanted: list[str] = []
    seen: set[str] = set()
    for raw in symbols:
        try:
            sym = normalize_symbol(str(raw).strip())
        except SymbolError:
            continue
        key = sym.upper()
        if key in seen:
            continue
        seen.add(key)
        wanted.append(sym)
        if len(wanted) >= 50:
            break

    if not wanted:
        return {"items": [], "count": 0, "cached": 0}

    # 预热业绩快照，避免每票冷启动拉 yjbb
    try:
        from app.services.fundamental_screen import resolve_latest_report_frame, resolve_report_frames

        resolve_latest_report_frame()
        resolve_report_frames(5)
    except Exception as exc:
        logger.debug("analysis batch warmup skipped: %s", exc)

    items: list[dict[str, Any] | None] = [None] * len(wanted)
    cached = 0
    done = 0
    total = len(wanted)
    if progress:
        progress(0, total, "analysis")

    def _one(idx: int, sym: str) -> tuple[int, dict[str, Any], bool]:
        from_cache = False
        if use_cache:
            with _analysis_cache_lock:
                hit = _analysis_cache.get(sym)
                if hit and time.time() - hit[0] < ANALYSIS_CACHE_TTL_SEC:
                    return idx, hit[2], True
        db = SessionLocal()
        try:
            report = analyze_symbol_full(db, sym, use_cache=use_cache)
            return idx, report, from_cache
        finally:
            db.close()

    workers = min(ANALYSIS_BATCH_WORKERS, max(1, len(wanted)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(_one, i, sym) for i, sym in enumerate(wanted)]
        for fut in as_completed(futures):
            idx, report, from_cache = fut.result()
            items[idx] = report
            if from_cache:
                cached += 1
            done += 1
            if progress:
                progress(done, total, "analysis")

    return {
        "items": [x for x in items if x is not None],
        "count": sum(1 for x in items if x is not None),
        "cached": cached,
        "requested": len(wanted),
    }
