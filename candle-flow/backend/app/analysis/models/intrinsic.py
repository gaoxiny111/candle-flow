"""内在价值（Intrinsic Value）：先分类 → 再选模型 → 最后交叉验证。

定位（重要，先说清楚）
----------------------
本模块产出的是**展示用参考锚**，与 ``composite_valuation_score``（估值分，
最终进入 composite_score 加权）**严格分离**：它不参与任何评分、不构成第二个
总分。把这里的数字接进评分的任何改动都必须重走口径版本流程（bump
``SCORING_VERSION`` 并全库重建）。

三层结构
--------
1. **分类** ``classify_intrinsic_style``：周期 > 红利 > 成长 > 价值。
   目的就是「DCF 只给现金流可预测的票用」：红利走股息锚、周期走正常化利润 +
   PB-ROE 锚、成长/价值走 DCF。避免所有股票都被 DCF 定价 —— 周期股在景气高点
   的 FCF 被外推，正是最典型的「峰值 DCF 高估」。

   **强周期行业排他（2026-09-29 定案）**：强周期行业一律走周期锚，与股息率高低无关。
   原实现把「|净利同比| > 30%」当成周期**身份**的**必要条件** —— 于是「强周期行业 +
   当年盈利处中枢」的票（中远海控 601919 −23.5%、神华 +4.1%、宝钢 −6.3%）整批漏进
   股息锚。实测全库 723 只强周期行业里有 90 只被判红利，恰好是股息锚最不可靠的场景
   （高股息来自峰值利润、现金流不可持续）。现改为：**行业命中即强制周期**
   （``matched = cyclical_industry``）；盈利波动只用于标记周期**位置**
   （``cyclical_volatile``），不再决定归类。评分侧同源拦截见
   ``dividend_profile.classify_dividend_asset``（唯一实现，5 处调用点共用）。
2. **选模型** ``intrinsic_value_dividend`` / ``intrinsic_value_cyclical`` /
   ``intrinsic_value_dcf`` / ``intrinsic_value_ddm``。
3. **交叉验证** ``compute_intrinsic_value``：≥2 个模型才算「交叉验证」。
   全部可信 → 取**中位数**；只要含一个被标 ``reliable=False`` 的模型 → 取
   **min（保守侧）**，note 里写明「含不可信模型」。只剩 1 个模型
   时明确标注「单模型，未交叉」；一个都没有则返回 None + 原因，绝不用默认值兜底。

   不可信模型**不被剔除出池**（估值偏离、股本缺失等）：整条剔出去会丢掉交叉，
   按原值入中位数又会被无法外推的高值抬高 —— 取 min 两头都避开。

   **例外（2026-10-09 / 2026-10-14 修订）**：``role="high_growth_reference"``
   （高增/峰值情景 DCF）只记入 ``auxiliary`` 或乐观区间上沿，**永不入加权中枢**。
   成长股主锚改用引擎注入的中性 DCF（常态增速≈8%）。池里若只剩可信 DDM，
   标明单模型；DDM 也被分红率闸掉则返回 None，不用高增 DCF 兜底。

单位约定（与项目其余模块一致，**全部用百分数**）
----------------------------------------------
``dividend_yield`` / ``payout_ratio_pct`` / ``profit_yoy`` / ``roe_ttm`` /
``pb_percentile`` 一律是百分数（4.2 表示 4.2%）；只有 ``dividend_per_share`` /
``eps_ttm`` / ``bvps`` / ``price`` 是「元/股」。不要混入 0.042 这种小数写法 ——
本项目历史上多次因 0.04 vs 4.0 的混用产生静默失效。

权威判定优先（铁律 9/10：同一判定不两处各算）
-------------------------------------------
``classify_intrinsic_style`` 接受 ``is_dividend_asset`` / ``is_growth_stock``
两个外部判定：**引擎传入时优先采信**（全系统只有一份红利定义、一份成长定义），
不传时才回退到本模块自带的原始阈值，从而保证本模块可独立运行与单测。
周期行业名单同理走参数注入，缺省时才惰性读取 engine 的
``STRONG_CYCLICAL_INDUSTRIES``（那是唯一来源，不得在此复制第二份）。
"""

from __future__ import annotations

import statistics
from typing import Any

STYLE_CYCLICAL = "cyclical"
STYLE_BANK = "bank"
STYLE_DIVIDEND = "dividend"
STYLE_GROWTH = "growth"
STYLE_VALUE = "value"

# 分类优先级：周期 > 银行 > 红利 > 成长 > 价值。
# 银行必须在红利之前：农行类 3.5% 股息会漏进股息锚或价值 DCF，
# 而通用 FCF-DCF 对存款类机构无定价意义。
STYLE_PRECEDENCE: tuple[str, ...] = (
    STYLE_CYCLICAL,
    STYLE_BANK,
    STYLE_DIVIDEND,
    STYLE_GROWTH,
    STYLE_VALUE,
)

# 银行 PB-ROE 辅锚：合理 PB ≈ ROE × 合理 PE（9–10x）；边际改善放宽上沿
BANK_FAIR_PE_LO = 9.0
BANK_FAIR_PE_HI = 10.0
BANK_FAIR_PE_HI_IMPROVING = 11.0  # H1 净利同比改善时上沿
BANK_DDM_REQUIRED_RETURN = 0.047  # 国债≈1.7% + 风险溢价 3.0%
BANK_DDM_GROWTH = 0.02

# ── 分类阈值 ────────────────────────────────────────────────────────────
# **不再是周期身份的闸门**（2026-09-29 取消）：行业 ∈ STRONG_CYCLICAL_INDUSTRIES
# 即强制走周期框架，本阈值只用于给周期**位置**打标记（盈利大幅波动 / 处中枢）。
# 历史教训：把它当必要条件时，中远海控（同比 −23.5%）、神华（+4.1%）、
# 宝钢（−6.3%）这类「强周期行业 + 当年盈利处中枢」的票整批漏进股息锚。
CYCLICAL_YOY_ABS_MIN_PCT = 30.0
DIVIDEND_YIELD_MIN_PCT = 4.0      # 红利：股息率 ≥ 4%
DIVIDEND_PAYOUT_MIN_PCT = 30.0    # 且分红率 ≥ 30%
GROWTH_YOY_MIN_PCT = 20.0         # 成长：净利同比 > 20%
GROWTH_SCORE_MIN = 60.0           # 且成长模块分 ≥ 60
GROWTH_EXCLUDE_YIELD_PCT = 4.0    # 排除「高股息 + PE<15」的低估值票被成长分支吃掉
GROWTH_EXCLUDE_PE_MAX = 15.0

# ── 模型参数 ────────────────────────────────────────────────────────────
# PE 锚：正常化**全年** EPS × 倍数。一体化周期（煤电运港）用略高倍数。
CYCLICAL_NORMAL_PE = 12.0         # 一般周期：10–14 区间中枢
CYCLICAL_NORMAL_PE_INTEGRATED = 13.0  # 长协/一体化周期（如神华）
CYCLICAL_PB_ROE_MULT = 15.0       # 合理 PB = ROE(小数) × 15，即 ROE 10% → PB 1.5
CYCLICAL_PB_FLOOR = 1.0           # 合理 PB 下限
# 双锚交叉：加权而非 min（避免半年度 EPS 压低的 PE 锚单独决定结果）
CYCLICAL_PE_WEIGHT = 0.6
CYCLICAL_PB_WEIGHT = 0.4
# PB 高位折价只作用于 PB 锚（或加权前的 PB），且远轻于旧版对 min 再 ×0.6
CYCLICAL_PB_PCTL_HIGH = 70.0
CYCLICAL_PB_PCTL_EXTREME = 90.0
CYCLICAL_DISCOUNT_HIGH = 0.95          # PB 分位 >70：PB 锚 ×0.95
CYCLICAL_DISCOUNT_EXTREME_ROE_DOWN = 0.85  # >90 且 ROE 走弱
CYCLICAL_DISCOUNT_EXTREME_ROE_OK = 0.95    # >90 且 ROE 未走弱
# 兼容旧测试名：极端档默认用「ROE 未走弱」的轻折价
CYCLICAL_DISCOUNT_EXTREME = CYCLICAL_DISCOUNT_EXTREME_ROE_OK

DIVIDEND_ANCHOR_ALPHA = 0.02      # 股息锚定：要求回报率 = 国债 + 2% 风险溢价
# 股息锚的「目标派息率」：payout 低于此值时按比例折减股息锚。
#
# 为什么必须**行业差异化**（2026-10-14 全库实测，351 只有 payout 的红利资产）：
#   非银红利资产 payout 中位 73.3%（p25 53.1）→ 40% 目标线几乎不触发折减；
#   银行 payout 中位仅 27.1%（p25 22.8，n=26）→ 若用统一 40% 线，
#   **全部 26 只银行会被无差别折减约 32%**。但银行低派息率是**资本充足率的
#   监管要求**（留存利润补充核心一级资本），不是「分红不可持续」，
#   折减它等于惩罚合规经营 —— 与「银行走 DDM 主锚」的既有专业判断冲突。
#   故银行单列更低的目标线（25%），高留存不再视作风险。
# 非银用 40%：p25=53.1，仅约 11% 的非银被折减，靶向「低派息 + 高股息」
# 这种真正可疑的组合（中国建筑 payout 28.7% 即属此类）。
DIVIDEND_TARGET_PAYOUT_PCT = 40.0
DIVIDEND_TARGET_PAYOUT_PCT_BANK = 25.0
DDM_ALPHA = 0.03                  # DDM：要求回报率 = 国债 + 3%
DDM_PAYOUT_MIN_PCT = 20.0         # 分红率过低 → 分红不稳定，DDM 不适用
DDM_PAYOUT_MAX_PCT = 90.0         # 分红率过高 → 不可持续
DDM_DEFAULT_GROWTH = 0.02         # 股利永续增速缺省
DCF_FCF_TO_EPS = 0.85             # 简化：FCF ≈ EPS × 85%（仅独立运行时使用）
DCF_DEFAULT_WACC = 0.09
DCF_DEFAULT_TERMINAL_GROWTH = 0.02
DCF_HIGH_GROWTH_CAP = 0.30
DCF_TRANSITION_CAP = 0.10
DCF_HIGH_YEARS = 3
DCF_MID_YEARS = 2
# 成长/价值双模型交叉权重（成长主锚=中性DCF，高增DCF仅乐观上沿）
GROWTH_WEIGHT_DCF = 0.6
GROWTH_WEIGHT_DDM = 0.4
VALUE_WEIGHT_DCF = 0.4
VALUE_WEIGHT_DDM = 0.6


# ── 小工具 ──────────────────────────────────────────────────────────────
def _f(v: Any) -> float | None:
    if v is None or isinstance(v, bool):
        return None
    try:
        out = float(v)
    except (TypeError, ValueError):
        return None
    if out != out:  # NaN
        return None
    return out


def _engine_cyclical_industries() -> frozenset[str]:
    """周期行业名单的**唯一来源**在 engine（申万三级精确匹配）。

    惰性导入以避免 models ← engine 的循环依赖；engine 调用本模块时会
    显式传入该集合，因此这条回退路径只服务于独立运行/单测。
    """
    from app.analysis.engine import STRONG_CYCLICAL_INDUSTRIES

    return STRONG_CYCLICAL_INDUSTRIES


# ── 1. 分类 ─────────────────────────────────────────────────────────────
def _is_bank_row(row: dict[str, Any]) -> bool:
    if row.get("is_bank") is True:
        return True
    industry = str(row.get("industry") or "")
    return "银行" in industry and not any(
        k in industry for k in ("证券", "保险", "非银", "多元金融")
    )


def bank_pb_roe_anchors(row: dict[str, Any]) -> dict[str, Any]:
    """银行 PB-ROE 辅锚：合理 PB ≈ ROE × 合理 PE；输出价格区间。

    不参与加权中枢（中枢由 DDM 独占），只作对照区间。
    """
    bvps = _f(row.get("bvps"))
    roe = _f(row.get("roe_ttm"))
    profit_yoy = _f(row.get("profit_yoy"))
    improving = profit_yoy is not None and profit_yoy >= 3.0
    pe_lo = BANK_FAIR_PE_LO
    pe_hi = BANK_FAIR_PE_HI_IMPROVING if improving else BANK_FAIR_PE_HI
    pb_lo = pb_hi = price_lo = price_hi = None
    if roe is not None and roe > 0:
        pb_lo = round(roe / 100.0 * pe_lo, 3)
        pb_hi = round(roe / 100.0 * pe_hi, 3)
        if bvps is not None and bvps > 0:
            price_lo = round(bvps * pb_lo, 2)
            price_hi = round(bvps * pb_hi, 2)
    mid = None
    if price_lo is not None and price_hi is not None:
        mid = round((price_lo + price_hi) / 2.0, 2)
    return {
        "roe_ttm_pct": roe,
        "bvps": bvps,
        "fair_pe_lo": pe_lo,
        "fair_pe_hi": pe_hi,
        "pb_lo": pb_lo,
        "pb_hi": pb_hi,
        "price_lo": price_lo,
        "price_hi": price_hi,
        "price_mid": mid,
        "improving": improving,
        "profit_yoy": profit_yoy,
        "note": (
            f"合理PB≈ROE×PE（{pe_lo:.0f}–{pe_hi:.0f}x）"
            + ("；H1净利改善放宽上沿" if improving else "")
        ),
    }


def classify_intrinsic_style_detail(
    row: dict[str, Any],
    *,
    is_dividend_asset: bool | None = None,
    is_growth_stock: bool | None = None,
    cyclical_industries: frozenset[str] | None = None,
    is_bank: bool | None = None,
) -> dict[str, Any]:
    """返回 ``{"style", "reason", "matched"}``；三态缺失一律留痕不猜。

    ``is_dividend_asset`` / ``is_growth_stock`` 为 None 时才用本模块的原始
    阈值（保证独立可用）；引擎传入时以引擎的权威判定为准（铁律 10）。
    """
    industry = str(row.get("industry") or "").strip()
    dy = _f(row.get("dividend_yield"))
    payout = _f(row.get("payout_ratio_pct"))
    if payout is None:
        payout = _f(row.get("payout_ratio"))
    profit_yoy = _f(row.get("profit_yoy"))
    if profit_yoy is None:
        profit_yoy = _f(row.get("net_profit_growth_yoy"))
    pe = _f(row.get("pe_ttm"))
    growth_score = _f(row.get("growth_score"))

    industries = (
        cyclical_industries if cyclical_industries is not None
        else _engine_cyclical_industries()
    )

    # 红利命中（三态：权威判定优先，None 时才用本模块阈值；False 表示明确不是）。
    # 在周期闸之前先算出来，供「周期锁」使用 —— 否则强周期红利股会先漏到②。
    _div_hit = is_dividend_asset is True or (
        is_dividend_asset is None
        and dy is not None
        and dy >= DIVIDEND_YIELD_MIN_PCT
        and payout is not None
        and payout >= DIVIDEND_PAYOUT_MIN_PCT
        and (pe is None or pe > 0)
    )

    # ① 周期优先：行业命中（**精确等于**申万三级行业名）→ 强制走周期框架。
    # 2026-09-29 定案：取消原「|净利同比| > 30%」硬闸。该闸曾被当作周期身份的
    # **必要条件**，于是「强周期行业 + 当年盈利处中枢」的票（中远海控 −23.5%、
    # 神华 +4.1%、宝钢 −6.3%）整批漏进股息锚 —— 恰是股息锚最不可靠的场景。
    # 利润波动幅度是**周期位置**的输入（高点/低点），不是「是不是周期股」的判据。
    # 名单与评分侧同源（engine.STRONG_CYCLICAL_INDUSTRIES），评分侧的同类拦截在
    # ``dividend_profile.classify_dividend_asset``（唯一实现），两层口径已对齐。
    if industry and industry in industries:
        _volatile = (
            profit_yoy is not None
            and abs(profit_yoy) > CYCLICAL_YOY_ABS_MIN_PCT
        )
        _lock_txt = (
            "；该行业同时被判为红利资产，但周期锁生效：股息锚仅作对照，不替代周期锚"
            if _div_hit
            else ""
        )
        if profit_yoy is None:
            # 三态留痕：周期位置无法判定（不按「波动为 0」免检），但仍强制归周期。
            return {
                "style": STYLE_CYCLICAL,
                "matched": "cyclical_industry_yoy_missing",
                "partial": True,
                "reason": (
                    f"强周期行业「{industry}」（申万三级精确命中）→ 强制走周期框架："
                    "正常化利润 + PB-ROE 双锚，禁用峰值 DCF。"
                    "净利同比缺失 → 周期位置未判定（已留痕），不改变周期归类"
                    + _lock_txt
                ),
            }
        _pos_txt = (
            f"净利同比 {profit_yoy:.1f}%（|同比|>{CYCLICAL_YOY_ABS_MIN_PCT:.0f}%）"
            "→ 盈利大幅波动，周期位置待判"
            if _volatile
            else f"净利同比 {profit_yoy:.1f}%（|同比|未过 "
            f"{CYCLICAL_YOY_ABS_MIN_PCT:.0f}%，盈利处中枢）"
            "→ 仅用于周期位置判断，不影响周期归类"
        )
        return {
            "style": STYLE_CYCLICAL,
            "matched": "cyclical_volatile" if _volatile else "cyclical_industry",
            "reason": (
                f"强周期行业「{industry}」（申万三级精确命中）→ 强制走周期框架："
                "正常化利润 + PB-ROE 双锚，禁用峰值 DCF。" + _pos_txt + _lock_txt
            ),
        }

    # ①b 银行：禁用通用 FCF-DCF；DDM 主锚 + PB-ROE 辅锚
    _bank = is_bank is True or (is_bank is None and _is_bank_row(row))
    if _bank:
        return {
            "style": STYLE_BANK,
            "matched": "bank_industry",
            "reason": (
                f"银行行业「{industry or '银行'}」→ DDM 主锚 + PB-ROE 辅锚；"
                "通用 FCF-DCF（经营现金流−资本开支）对存款类机构无定价意义，已剔除"
            ),
        }

    # ② 红利：权威判定优先
    if is_dividend_asset is True:
        return {
            "style": STYLE_DIVIDEND,
            "matched": "dividend_authoritative",
            "reason": "红利资产（引擎 classify_dividend_asset 判定）→ 走股息锚定价值，不用 DCF",
        }
    if is_dividend_asset is None and _div_hit:
        return {
            "style": STYLE_DIVIDEND,
            "matched": "dividend_threshold",
            "reason": (
                f"股息率 {dy:.1f}%≥{DIVIDEND_YIELD_MIN_PCT:.0f}% 且分红率 "
                f"{payout:.1f}%≥{DIVIDEND_PAYOUT_MIN_PCT:.0f}% → 股息锚定价值"
            ),
        }

    # ③ 成长：权威判定优先
    if is_growth_stock is True:
        return {
            "style": STYLE_GROWTH,
            "matched": "growth_authoritative",
            "reason": "成长股（引擎 classify_growth_stock 判定）→ 走 DCF，可叠加 DDM 交叉",
        }
    if is_growth_stock is None and profit_yoy is not None and profit_yoy > GROWTH_YOY_MIN_PCT:
        blocked_by_yield = (
            dy is not None and dy >= GROWTH_EXCLUDE_YIELD_PCT
            and pe is not None and 0 < pe < GROWTH_EXCLUDE_PE_MAX
        )
        if growth_score is not None and growth_score >= GROWTH_SCORE_MIN and not blocked_by_yield:
            return {
                "style": STYLE_GROWTH,
                "matched": "growth_threshold",
                "reason": (
                    f"净利同比 {profit_yoy:.1f}%>{GROWTH_YOY_MIN_PCT:.0f}% 且成长分 "
                    f"{growth_score:.0f}≥{GROWTH_SCORE_MIN:.0f} → 走 DCF"
                ),
            }
        if blocked_by_yield:
            return {
                "style": STYLE_VALUE,
                "matched": "growth_blocked_by_dividend",
                "reason": (
                    f"净利同比 {profit_yoy:.1f}% 但股息率 {dy:.1f}% 且 PE {pe:.1f}<"
                    f"{GROWTH_EXCLUDE_PE_MAX:.0f}（低估值高股息），不按成长股定价"
                ),
            }

    return {
        "style": STYLE_VALUE,
        "matched": "value_default",
        "reason": "未命中周期/红利/成长条件 → 按价值/普通股走 DCF，可叠加 DDM 交叉",
    }


def classify_intrinsic_style(
    row: dict[str, Any],
    *,
    is_dividend_asset: bool | None = None,
    is_growth_stock: bool | None = None,
    cyclical_industries: frozenset[str] | None = None,
    is_bank: bool | None = None,
) -> str:
    """分类入口，返回 ``cyclical`` / ``bank`` / ``dividend`` / ``growth`` / ``value``。"""
    return classify_intrinsic_style_detail(
        row,
        is_dividend_asset=is_dividend_asset,
        is_growth_stock=is_growth_stock,
        cyclical_industries=cyclical_industries,
        is_bank=is_bank,
    )["style"]


# ── 2. 四类资产的内在价值模型 ────────────────────────────────────────────
def dividend_payout_sustainability(
    payout_pct: float | None,
    *,
    target_payout_pct: float = DIVIDEND_TARGET_PAYOUT_PCT,
    is_bank: bool = False,
) -> tuple[float, str | None]:
    """股息锚的「派息可持续性折扣」：``min(1, payout / 目标派息率)``。

    【为什么需要】中国建筑 601668 实测（2026-10-14）：DPS 0.27 元、payout 仅 28.7%，
    原股息锚 ``V = DPS/r = 0.27/3.7% = 7.35 元`` 隐含「0.27 元**全额**永续、
    27 年零增长」—— 但公司只把 28.7% 的利润派出来，剩余 71.3% 是否转化为未来
    分红完全没有依据，净利还在 −15.4% 下滑（Q2 单季同比 −86%）。
    安全边际因此虚高到 +60.1%，与同 payload 的现金流 E 级 / 含金量 32 分矛盾。

    折扣的语义：把「全部利润永久派发」的隐含假设，按真实派息率折算为
    「按当前派息率可持续派发」的口径。**只折减、不加成**（``min(1, ...)``）：
    payout 高于目标派息率时不放大分母，避免给高派息票反向送分。

    ``is_bank=True`` 时改用 ``DIVIDEND_TARGET_PAYOUT_PCT_BANK``（25%）：银行高留存
    是资本充足率的监管要求，不是可持续性缺陷（详见常量注释）。

    **不改写 DPS 本身**（铁律 1）：折扣只作用于本锚的输出价值，且随 note 留痕。

    缺 ``payout_pct``（None）→ 折扣 1.0 + 明确文案「分红率不可得，未折减」，
    不猜、不影响既有取值（与 ``check_dividend_coverage`` 的「缺字段放行」一致）。
    """
    p = _f(payout_pct)
    if p is None:
        return 1.0, "分红率不可得，未作派息可持续性折减"
    if p <= 0:
        # payout=0 与「缺失」不同：真实披露为 0 表示不派息，但此时通常 DPS=0
        # 已被上游拦掉。这里保守按 0 处理，避免 0 派息票拿到全额股息锚。
        return 0.0, "分红率≤0（不派息），股息锚不成立"
    target = (
        float(DIVIDEND_TARGET_PAYOUT_PCT_BANK)
        if is_bank
        else float(target_payout_pct)
    )
    if target <= 0:
        return 1.0, "目标派息率非正，未作派息可持续性折减"
    factor = min(1.0, p / target)
    if factor >= 1.0:
        return 1.0, (
            f"分红率 {p:.1f}% ≥ 目标派息率 {target:.0f}%，"
            "派息可持续性充分，未折减"
        )
    _bank_txt = "（银行口径，高留存属资本充足率要求）" if is_bank else ""
    return factor, (
        f"派息可持续性折减 ×{factor:.2f}：分红率 {p:.1f}% ÷ 目标派息率 "
        f"{target:.0f}%{_bank_txt}（折减只作用于股息锚，DPS 原值不改写）"
    )



def intrinsic_value_dividend(
    row: dict[str, Any],
    *,
    rf_pct: float | None = None,
    alpha: float = DIVIDEND_ANCHOR_ALPHA,
    payout_pct: float | None = None,
    is_bank: bool | None = None,
) -> tuple[float | None, str]:
    """红利资产：股息锚定价值（零增长资本化），不用 DCF。

    ``V = DPS / (国债收益率 + 风险溢价) × 派息可持续性折扣``。``rf_pct`` 缺省取
    ``CN_10Y_BOND_YIELD_PCT``（全系统同一个国债口径，铁律 10）。

    ``payout_pct`` 缺省从 ``row["payout_ratio_pct"]`` / ``row["payout_ratio"]`` 读；
    折扣见 ``dividend_payout_sustainability``（银行用更低的目标派息率）。
    折减倍数与原因一律随 note 留痕，便于核对「相同 DPS 为什么两家公司估值不同」。
    """
    from app.analysis.dividend_profile import CN_10Y_BOND_YIELD_PCT

    rf = float(CN_10Y_BOND_YIELD_PCT if rf_pct is None else rf_pct)
    dps = _f(row.get("dividend_per_share"))
    dy = _f(row.get("dividend_yield"))
    if dps is None or dps <= 0 or dy is None or dy <= 0:
        return None, "分红数据不足，无法计算股息锚定价值"
    cost = rf / 100.0 + float(alpha)
    if cost <= 0:
        return None, "要求回报率非正，无法计算股息锚定价值"

    if payout_pct is None:
        payout_pct = row.get("payout_ratio_pct")
    if payout_pct is None:
        payout_pct = row.get("payout_ratio")
    _bank = row.get("is_bank") if is_bank is None else is_bank
    sustain, sustain_note = dividend_payout_sustainability(
        payout_pct, is_bank=bool(_bank)
    )
    if sustain <= 0:
        return None, f"股息锚定价值不成立：{sustain_note}"


    raw_value = dps / cost
    value = raw_value * sustain
    spread = dy - rf
    _note = (
        f"红利锚定价值：每股股息 {dps:.2f} 元 ÷ (国债 {rf:.1f}% + 风险溢价 "
        f"{float(alpha) * 100:.1f}%) = {raw_value:.2f} 元"
    )
    if sustain < 1.0:
        _note += f"，{sustain_note} → {value:.2f} 元"
    else:
        _note += f"；{sustain_note}"
    _note += (
        f"；当前股息率 {dy:.1f}%，相对国债利差 {spread:.1f}pct"
        "（零增长资本化，不含股利成长）"
    )
    return value, _note



def _is_interim_report_date(report_date: Any) -> bool:
    s = str(report_date or "").strip()
    if len(s) >= 8 and s[:8].isdigit():
        return not s[4:8] == "1231"
    return False


def _annualize_factor_for_report(report_date: Any) -> float | None:
    """中报/季报累计 EPS → 粗估全年倍数；年报返回 1.0；无法识别返回 None。"""
    s = str(report_date or "").strip()
    if len(s) < 8 or not s[:8].isdigit():
        return None
    mmdd = s[4:8]
    if mmdd == "1231":
        return 1.0
    return {"0331": 4.0, "0630": 2.0, "0930": 4.0 / 3.0}.get(mmdd)


def _resolve_cyclical_eps(row: dict[str, Any]) -> tuple[float | None, str]:
    """解析全年口径 EPS。禁止把半年度累计 EPS 直接当全年正常化利润。"""
    eps_norm = _f(row.get("eps_normalized"))
    if eps_norm is not None and eps_norm > 0:
        return eps_norm, "跨周期中性利润/股本"

    eps_med = _f(row.get("eps_5y_median"))
    if eps_med is not None and eps_med > 0:
        return eps_med, "近 5 年 EPS 中位数"

    eps_annual = _f(row.get("eps_annual_latest"))
    if eps_annual is not None and eps_annual > 0:
        return eps_annual, "最近完整年报 EPS"

    report_date = row.get("eps_report_date") or row.get("latest_report")
    eps_raw = _f(row.get("eps_ttm"))
    is_interim = bool(row.get("eps_is_interim")) or _is_interim_report_date(report_date)
    if eps_raw is not None and eps_raw > 0:
        if is_interim:
            factor = _annualize_factor_for_report(report_date) or 2.0
            return eps_raw * factor, (
                f"最新累计 EPS {eps_raw:.2f}×{factor:g} 年化"
                f"（报告期 {report_date}；禁止直接用半年度当全年）"
            )
        return eps_raw, "最新年报/TTM EPS"
    return None, "EPS 不可得"


def cyclical_anchors(row: dict[str, Any]) -> dict[str, Any]:
    """周期双锚明细（唯一实现，``intrinsic_value_cyclical`` 与组装层共用）。

    - 正常化 PE 锚：全年口径 EPS × PE 倍数（一体化周期略高）
    - PB-ROE 锚：合理 PB × BVPS；高位折价只打在 PB 锚上
    - 双锚加权（默认 0.6/0.4），不再对 min 再叠 40% 折价
    """
    eps_norm, eps_src = _resolve_cyclical_eps(row)
    integrated = bool(row.get("soft_cyclical") or row.get("cyclical_integrated"))
    pe_mult = (
        _f(row.get("cyclical_pe_mult"))
        or (CYCLICAL_NORMAL_PE_INTEGRATED if integrated else CYCLICAL_NORMAL_PE)
    )

    bvps = _f(row.get("bvps"))
    roe = _f(row.get("roe_ttm"))
    pb_pctl = _f(row.get("pb_percentile"))
    roe_trend = _f(row.get("roe_trend"))  # 同比变动（pct），<0 走弱

    v_pe: float | None = None
    if eps_norm is not None and eps_norm > 0 and pe_mult is not None:
        v_pe = eps_norm * float(pe_mult)

    pb_target: float | None = None
    if roe is not None and roe > 0:
        pb_target = max(CYCLICAL_PB_FLOOR, roe / 100.0 * CYCLICAL_PB_ROE_MULT)
    elif roe is not None:
        pb_target = CYCLICAL_PB_FLOOR
    v_pb_raw: float | None = None
    if bvps is not None and bvps > 0 and pb_target is not None:
        v_pb_raw = bvps * pb_target

    # PB 高位折价：只作用于 PB 锚；一体化周期最多轻折 5%
    discount = 1.0
    discount_label = ""
    v_pb = v_pb_raw
    if v_pb is not None and pb_pctl is not None:
        if pb_pctl > CYCLICAL_PB_PCTL_EXTREME:
            if integrated:
                discount = CYCLICAL_DISCOUNT_EXTREME_ROE_OK
                discount_label = (
                    f"PB 分位 {pb_pctl:.0f}% 偏高，一体化周期仅轻折价 "
                    f"{(1 - discount) * 100:.0f}%（作用于 PB 锚）"
                )
            elif roe_trend is not None and roe_trend < 0:
                discount = CYCLICAL_DISCOUNT_EXTREME_ROE_DOWN
                discount_label = (
                    f"PB 分位 {pb_pctl:.0f}%>{CYCLICAL_PB_PCTL_EXTREME:.0f}% 且 ROE 走弱，"
                    f"PB 锚折价 {(1 - discount) * 100:.0f}%"
                )
            else:
                discount = CYCLICAL_DISCOUNT_EXTREME_ROE_OK
                discount_label = (
                    f"PB 分位 {pb_pctl:.0f}%>{CYCLICAL_PB_PCTL_EXTREME:.0f}% 但 ROE 未走弱，"
                    f"PB 锚轻折价 {(1 - discount) * 100:.0f}%"
                )
            v_pb = v_pb * discount
        elif pb_pctl > CYCLICAL_PB_PCTL_HIGH:
            discount = 1.0 if integrated else CYCLICAL_DISCOUNT_HIGH
            if discount < 1.0:
                discount_label = (
                    f"PB 分位 {pb_pctl:.0f}%>{CYCLICAL_PB_PCTL_HIGH:.0f}%，"
                    f"PB 锚轻折价 {(1 - discount) * 100:.0f}%"
                )
                v_pb = v_pb * discount

    intrinsic: float | None = None
    anchor_used: str | None = None
    if v_pe is not None and v_pb is not None:
        intrinsic = CYCLICAL_PE_WEIGHT * v_pe + CYCLICAL_PB_WEIGHT * v_pb
        anchor_used = "weighted"
    elif v_pe is not None:
        intrinsic = v_pe
        anchor_used = "normalized_pe"
    elif v_pb is not None:
        intrinsic = v_pb
        anchor_used = "pb_roe"

    return {
        "eps_normalized": eps_norm,
        "eps_source": eps_src,
        "normal_pe": float(pe_mult) if pe_mult is not None else CYCLICAL_NORMAL_PE,
        "value_normalized_pe": v_pe,
        "bvps": bvps,
        "roe_ttm_pct": roe,
        "pb_target": pb_target,
        "value_pb_roe": v_pb,
        "value_pb_roe_raw": v_pb_raw,
        "anchor_used": anchor_used,
        "pb_percentile": pb_pctl,
        "discount": discount,
        "discount_label": discount_label,
        "discount_target": "pb_anchor",
        "soft_cyclical": integrated,
        "pe_weight": CYCLICAL_PE_WEIGHT,
        "pb_weight": CYCLICAL_PB_WEIGHT,
        "intrinsic_value_per_share": None if intrinsic is None else round(intrinsic, 4),
    }


def intrinsic_value_cyclical(row: dict[str, Any]) -> tuple[float | None, str]:
    """周期资产：全年 EPS×PE + PB-ROE 加权；PB 高位轻折价；禁用峰值 DCF。"""
    a = cyclical_anchors(row)
    iv = a["intrinsic_value_per_share"]
    if iv is None:
        return None, "周期估值数据不足（正常化 EPS 与 BVPS 均不可得）"

    parts: list[str] = []
    if a["value_normalized_pe"] is not None:
        parts.append(
            f"正常化全年 EPS {a['eps_normalized']:.2f} 元（{a['eps_source']}）×"
            f"{a['normal_pe']:.0f}PE = {a['value_normalized_pe']:.2f} 元"
        )
    if a.get("value_pb_roe_raw") is not None:
        parts.append(
            f"PB 锚 合理PB {a['pb_target']:.2f}×BVPS {a['bvps']:.2f} = "
            f"{a['value_pb_roe_raw']:.2f} 元"
        )
        if a["discount_label"] and a.get("value_pb_roe") is not None:
            parts.append(
                f"{a['discount_label']} → PB 锚 {a['value_pb_roe']:.2f} 元"
            )
    elif a["value_pb_roe"] is not None:
        parts.append(
            f"PB 锚 合理PB {a['pb_target']:.2f}×BVPS {a['bvps']:.2f} = "
            f"{a['value_pb_roe']:.2f} 元"
        )
    if a["anchor_used"] == "weighted":
        parts.append(
            f"加权 "
            f"{a['pe_weight']:.0%}×PE锚 + {a['pb_weight']:.0%}×PB锚 = {iv:.2f} 元"
        )
    else:
        parts.append(f"单锚 {a['anchor_used']} = {iv:.2f} 元")
    if a["soft_cyclical"]:
        parts.append("一体化/长协周期：轻折价、略高 PE 倍数")
    parts.append(f"周期内在价值≈{iv:.2f} 元")
    return iv, "周期估值（禁用峰值 DCF）：" + "；".join(parts)


def intrinsic_value_dcf(row: dict[str, Any]) -> tuple[float | None, str]:
    """成长/价值资产：三阶段 DCF（简化口径，仅供独立运行；引擎优先用真实 FCF 版）。"""
    eps = _f(row.get("eps_ttm"))
    if eps is None or eps <= 0:
        return None, "EPS 为负或为零，DCF 不适用"

    g_raw = _f(row.get("profit_yoy"))
    g1 = min(max((g_raw or 15.0) / 100.0, 0.0), DCF_HIGH_GROWTH_CAP)
    g2 = min(g1 * 0.5, DCF_TRANSITION_CAP)
    wacc = _f(row.get("wacc"))
    wacc = DCF_DEFAULT_WACC if wacc is None else wacc
    tg = _f(row.get("terminal_growth"))
    tg = DCF_DEFAULT_TERMINAL_GROWTH if tg is None else tg
    if wacc <= tg:
        return None, "WACC 需大于永续增长率"

    fcf = eps * DCF_FCF_TO_EPS
    pv = 0.0
    for y in range(1, DCF_HIGH_YEARS + 1):
        fcf *= 1 + g1
        pv += fcf / (1 + wacc) ** y
    for y in range(1, DCF_MID_YEARS + 1):
        fcf *= 1 + g2
        pv += fcf / (1 + wacc) ** (DCF_HIGH_YEARS + y)
    terminal = fcf * (1 + tg) / (wacc - tg)
    pv += terminal / (1 + wacc) ** (DCF_HIGH_YEARS + DCF_MID_YEARS)

    return pv, (
        f"DCF 三阶段：高增 {g1 * 100:.0f}%×{DCF_HIGH_YEARS}年 + 过渡 "
        f"{g2 * 100:.0f}%×{DCF_MID_YEARS}年 + 永续 {tg * 100:.0f}%，"
        f"WACC={wacc * 100:.1f}%，FCF≈EPS×{DCF_FCF_TO_EPS:.0%}，内在价值≈{pv:.2f} 元"
    )


def ddm_payout_allows(
    payout_pct: float | None,
    *,
    is_bank: bool = False,
) -> bool:
    """DDM 适用性闸门（**唯一实现**）：分红率必须落在 [20%, 90%]。

    三态语义：``payout_pct is None`` → 不可得 → 返回 False（不判、不给结论），
    调用方须在 note 里体现「分红率不可得」而非当成「不适用」。
    过低（<20%）说明分红不稳定，过高（>90%）不具备可持续性。

    银行例外：分红率缺失时仍允许（大行分红稳定、口径常滞后）；允许区间略宽。
    """
    p = _f(payout_pct)
    if is_bank:
        if p is None:
            return True
        return 10.0 <= p <= 95.0
    if p is None:
        return False
    return DDM_PAYOUT_MIN_PCT <= p <= DDM_PAYOUT_MAX_PCT


def intrinsic_value_ddm(
    row: dict[str, Any],
    *,
    rf_pct: float | None = None,
    alpha: float = DDM_ALPHA,
) -> tuple[float | None, str | None]:
    """DDM（戈登）补充模型：仅用于分红稳定且分红率合理的票。"""
    from app.analysis.dividend_profile import CN_10Y_BOND_YIELD_PCT

    rf = float(CN_10Y_BOND_YIELD_PCT if rf_pct is None else rf_pct)
    dps = _f(row.get("dividend_per_share"))
    payout = _f(row.get("payout_ratio_pct"))
    if dps is None or dps <= 0:
        return None, None
    # 分红率闸门（含「不可得 → 不判」的三态语义）
    if not ddm_payout_allows(payout):
        return None, None
    r = rf / 100.0 + float(alpha)
    g = _f(row.get("dividend_growth"))
    g = DDM_DEFAULT_GROWTH if g is None else g
    if r <= g:
        return None, None
    value = dps * (1 + g) / (r - g)
    return value, (
        f"DDM：DPS {dps:.2f} 元，r={r * 100:.1f}%（国债 {rf:.1f}% + "
        f"{float(alpha) * 100:.1f}%），g={g * 100:.1f}%，价值≈{value:.2f} 元"
    )


# ── 3. 交叉验证与最终输出 ────────────────────────────────────────────────
def compute_intrinsic_value(
    row: dict[str, Any],
    *,
    dcf: dict[str, Any] | None = None,
    ddm: dict[str, Any] | None = None,
    is_dividend_asset: bool | None = None,
    is_growth_stock: bool | None = None,
    cyclical_industries: frozenset[str] | None = None,
    is_bank: bool | None = None,
) -> dict[str, Any]:
    """按 style 选模型 → 交叉验证 → 安全边际。

    ``dcf`` / ``ddm`` 允许调用方注入更权威的模型结果
    （形如 ``{"value": float|None, "note": str, "reliable": bool}``）：
    引擎会传自己那套「真实 FCF + 动态 WACC + 三情景」的 DCF，
    避免同一份 DCF 在本仓算两遍（铁律 10）。

    交叉规则（2026-09-29 修订：不可信模型「入池但取保守侧」）：
      - ≥2 个模型 → ``cross_model=True``：
          * 全部可信 → 取**中位数**，``cross_basis="median"``
          * 含任一 ``reliable=False`` → 取 **min（保守锚）**，
            ``cross_basis="conservative"``、``conservative=True``，note 写明
            「含不可信模型」
      - 只有 1 个 → ``cross_model=False``，note 明确写「单模型，未交叉」
      - 0 个 → 返回 None + 原因（不兜底、不给默认值）

    为什么一般不可信模型不剔除：估值偏离或股本缺失的 DCF 整条剔出去会丢掉
    交叉，按原值入中位数又会被无法外推的高值抬高。取 min 两头都避开。

    ``role="high_growth_reference"`` 是例外：高增/峰值情景只进 ``auxiliary``
    与乐观区间上沿，不入 ``models`` 加权中枢。

    银行：禁用 FCF-DCF；DDM 独占中枢；PB-ROE 只进 auxiliary 区间。

    DDM 候选（无论注入还是自算）一律受 ``ddm_payout_allows`` 分红率闸门约束。
    """
    detail = classify_intrinsic_style_detail(
        row,
        is_dividend_asset=is_dividend_asset,
        is_growth_stock=is_growth_stock,
        cyclical_industries=cyclical_industries,
        is_bank=is_bank,
    )
    style = detail["style"]
    price = _f(row.get("price"))
    bank_mode = style == STYLE_BANK

    models: dict[str, dict[str, Any]] = {}
    # 辅助参考（display_only，**不入 models、不参与交叉验证**）：
    # 周期股的股息锚，高增/峰值情景 DCF，银行 PB-ROE。
    auxiliary: dict[str, Any] = {}
    dcf_high_iv = _f((dcf or {}).get("dcf_high")) if dcf is not None else None
    bank_pb_meta: dict[str, Any] | None = None

    def _put(name: str, value: Any, note: str | None, reliable: bool = True) -> None:
        v = _f(value)
        if v is None or v <= 0:
            return
        models[name] = {"value": v, "note": note, "reliable": reliable}

    def _park(name: str, value: Any, note: str | None, reason: str) -> None:
        v = _f(value)
        if v is None or v <= 0:
            return
        auxiliary[name] = {
            "value": round(v, 2),
            "note": note,
            "reliable": False,
            "reason": reason,
        }

    def _resolve_dcf() -> None:
        """DCF 候选：注入优先（引擎中性 DCF）；高增情景永不入池。"""
        if dcf is not None and _f(dcf.get("value")) is not None:
            if dcf.get("role") == "high_growth_reference":
                _park(
                    "dcf",
                    dcf.get("value"),
                    dcf.get("note"),
                    "高增/峰值情景 DCF 仅作乐观对照，不参与交叉取值；"
                    "成长股主锚请用中性 DCF（常态增速）",
                )
                return
            if dcf.get("role") in (
                "not_applicable_bank",
                "not_applicable_dividend",
                "not_applicable_cyclical",
            ):
                _park(
                    "dcf",
                    dcf.get("value"),
                    dcf.get("note"),
                    str(dcf.get("note") or "该 DCF 不适用当前风格，不参与交叉"),
                )
                return
            note = dcf.get("note") or ""
            if dcf.get("role") == "normal_growth":
                note = (
                    note
                    + "；成长股主锚：中性DCF入池与DDM加权（DCF 60%/DDM 40%）"
                )
            _put("dcf", dcf.get("value"), note, bool(dcf.get("reliable", True)))
            if dcf_high_iv is not None:
                _park(
                    "dcf_high",
                    dcf_high_iv,
                    "高增情景 DCF",
                    "乐观高增情景，只作区间上沿、不入加权中枢",
                )
            return
        v, n = intrinsic_value_dcf(row)
        _put("dcf", v, n)

    def _resolve_ddm() -> None:
        """DDM 候选：分红率闸门统一走 ddm_payout_allows（唯一实现，注入值同受闸门约束）。"""
        if not ddm_payout_allows(row.get("payout_ratio_pct"), is_bank=bank_mode):
            return
        if ddm is not None and _f(ddm.get("value")) is not None:
            _put("ddm", ddm.get("value"), ddm.get("note"), bool(ddm.get("reliable", True)))
            return
        # 银行独立运行：用银行口径 r/g
        if bank_mode:
            dps = _f(row.get("dividend_per_share"))
            if dps is not None and dps > 0:
                r, g = BANK_DDM_REQUIRED_RETURN, BANK_DDM_GROWTH
                if r > g:
                    v = dps * (1 + g) / (r - g)
                    _put(
                        "ddm",
                        v,
                        (
                            f"银行DDM：DPS {dps:.2f} 元，r={r*100:.1f}%"
                            f"（国债+风险溢价），g={g*100:.1f}%，价值≈{v:.2f} 元"
                        ),
                    )
                    return
        v, n = intrinsic_value_ddm(row)
        _put("ddm", v, n)

    if style == STYLE_BANK:
        _resolve_ddm()
        bank_pb_meta = bank_pb_roe_anchors(row)
        if bank_pb_meta.get("price_mid") is not None:
            _lo = bank_pb_meta.get("price_lo")
            _hi = bank_pb_meta.get("price_hi")
            auxiliary["pb_roe"] = {
                "value": bank_pb_meta["price_mid"],
                "price_lo": _lo,
                "price_hi": _hi,
                "note": bank_pb_meta.get("note"),
                "anchors": bank_pb_meta,
                "reliable": False,
                "reason": (
                    f"银行 PB-ROE 辅锚 "
                    f"{_lo}–{_hi} 元（不入加权中枢；中枢由 DDM 独占）"
                ),
            }
        # 若误注入了 FCF-DCF，明确剔除说明
        if dcf is not None and _f(dcf.get("value")) is not None:
            if dcf.get("role") != "not_applicable_bank":
                _park(
                    "dcf",
                    dcf.get("value"),
                    dcf.get("note"),
                    "通用 FCF-DCF 不适用于银行，已剔除",
                )

    elif style == STYLE_DIVIDEND:
        v, n = intrinsic_value_dividend(row, is_bank=bank_mode)
        _put("dividend_anchor", v, n)
        _resolve_ddm()

    elif style == STYLE_CYCLICAL:
        anchors = cyclical_anchors(row)
        v, n = intrinsic_value_cyclical(row)
        _put("cyclical_anchor", v, n)
        if "cyclical_anchor" in models:
            models["cyclical_anchor"]["anchors"] = anchors
        # ── 兜底注释（2026-09-29 确认保留「周期 > 红利」优先级的落地说明）──
        # 若该股同时满足红利条件，股息锚仅作为辅助参考，不替代周期锚。
        # 周期股不用 DCF 定价（峰值 FCF 外推会高估），同理也不该用股息锚定价：
        # 景气高点的股息来自峰值利润、现金流不可持续，把它当永续年金做零增长
        # 资本化，算出的「内在价值」会虚高。故此处只把股息锚记进 auxiliary
        # 供人工对照 —— 它不入 models、不参与交叉验证、不影响任何分数。
        _aux_v, _aux_n = intrinsic_value_dividend(row, is_bank=bank_mode)
        if _aux_v is not None:
            _park(
                "dividend_anchor",
                _aux_v,
                _aux_n,
                "周期股不用股息锚定价：景气高点的高股息来自峰值利润、"
                "现金流不可持续（仅作对照参考）",
            )

    else:  # growth / value
        _resolve_dcf()
        _resolve_ddm()

    base = {
        "style": style,
        "style_reason": detail["reason"],
        "style_matched": detail["matched"],
        "current_price": price,
        "display_only": True,
    }

    if not models:
        if "dcf" in auxiliary:
            _ref = auxiliary["dcf"]["value"]
            empty_note = (
                f"高成长 DCF（{_ref:.2f} 元）仅作对照、不参与取值；"
                "其余模型不可用，无法给出内在价值"
            )
        else:
            empty_note = "数据不足，无法计算内在价值"
        return {
            **base,
            "intrinsic_value_per_share": None,
            "cross_model": False,
            "cross_basis": None,
            "conservative": False,
            "model_count": 0,
            "models": {},
            "unreliable_models": [],
            "auxiliary": auxiliary,
            "margin_of_safety_pct": None,
            "note": empty_note,
        }

    # 2026-09-29 修订：不可信模型不再被剔除出池，改为「入池但取保守侧」。
    # 2026-10-14：成长主锚=中性DCF（60%）+DDM（40%）；高增DCF只抬区间上沿。
    vals = [m["value"] for m in models.values()]
    unreliable = [k for k, m in models.items() if not m["reliable"]]
    cross = len(models) >= 2
    iv_lo = min(vals) if vals else None
    iv_hi = max(vals) if vals else None
    # 乐观上沿：优先用高增情景，否则取池内 max
    if dcf_high_iv is not None and dcf_high_iv > 0:
        iv_hi = max(iv_hi or 0.0, dcf_high_iv)
    elif "dcf_high" in auxiliary:
        _hi = _f(auxiliary["dcf_high"].get("value"))
        if _hi is not None:
            iv_hi = max(iv_hi or 0.0, _hi)

    if (
        cross
        and style in (STYLE_GROWTH, STYLE_VALUE)
        and "dcf" in models
        and "ddm" in models
        and not unreliable
    ):
        # 全部可信：成长中性 DCF 主锚 / 价值 DDM 主锚；区间下沿 DDM、上沿高增DCF
        w_dcf = GROWTH_WEIGHT_DCF if style == STYLE_GROWTH else VALUE_WEIGHT_DCF
        w_ddm = GROWTH_WEIGHT_DDM if style == STYLE_GROWTH else VALUE_WEIGHT_DDM
        final = models["dcf"]["value"] * w_dcf + models["ddm"]["value"] * w_ddm
        if style == STYLE_GROWTH:
            iv_lo = models["ddm"]["value"]
        cross_basis = "weighted"
        note = (
            f"交叉验证（{style}：中性DCF {w_dcf:.0%}+DDM {w_ddm:.0%} 加权 "
            f"{final:.2f} 元；区间 {iv_lo:.2f}～{iv_hi:.2f}"
            + ("，上沿为高增情景" if dcf_high_iv or "dcf_high" in auxiliary else "")
            + "）"
        )
    elif cross:
        if unreliable:
            final = min(vals)          # 保守锚：宁可低估，不可被不可信的高值拉高
            cross_basis = "conservative"
            _unrel_label = "、".join(unreliable)
            note = (
                f"交叉验证（含不可信模型 {_unrel_label}，取保守值 {final:.2f} 元；"
                f"参与：{'+'.join(models)}；区间 {iv_lo:.2f}～{iv_hi:.2f}）"
            )
        else:
            final = statistics.median(vals)
            cross_basis = "median"
            note = (
                "交叉验证（" + "+".join(models)
                + f" 中位数 {final:.2f} 元；区间 {iv_lo:.2f}～{iv_hi:.2f}）"
            )
    else:
        only = next(iter(models))
        final = vals[0]
        cross_basis = None
        if bank_mode and only == "ddm":
            # 银行：文案明确是 DDM 主锚，不是「含不可信 DCF 的保守值」
            _pb = auxiliary.get("pb_roe") or {}
            _plo, _phi = _pb.get("price_lo"), _pb.get("price_hi")
            if _plo is not None and _phi is not None:
                iv_lo, iv_hi = float(_plo), float(_phi)
            note = (
                f"DDM 内在价值：{final:.2f} 元（银行主锚）；"
                f"通用 FCF-DCF 不适用于银行，已剔除"
            )
            if _plo is not None and _phi is not None:
                note += f"；PB-ROE 辅锚：{_plo}–{_phi} 元"
            if price and price > 0:
                note += (
                    f"；现价 {price:.2f} 元，DDM 安全边际 "
                    f"{(final / price - 1) * 100:+.1f}%"
                )
        else:
            note = f"单模型参考，未交叉（仅 {only}）"
            if unreliable:
                note += "；该模型被标记不可信，结果仅供参考"
            if "dcf" in auxiliary:
                note += (
                    f"；高成长 DCF {auxiliary['dcf']['value']:.2f} 元仅作对照，未入池"
                )

    margin = (final / price - 1) * 100 if price and price > 0 else None
    return {
        **base,
        "intrinsic_value_per_share": round(final, 2),
        "iv_mid": round(final, 2),
        "iv_lo": round(iv_lo, 2) if iv_lo is not None else None,
        "iv_hi": round(iv_hi, 2) if iv_hi is not None else None,
        "iv_range": (
            [round(iv_lo, 2), round(iv_hi, 2)]
            if iv_lo is not None and iv_hi is not None
            else None
        ),
        "cross_model": cross,
        "cross_basis": cross_basis,
        "conservative": cross_basis in ("conservative", "weighted_conservative"),
        "model_count": len(models),
        "models": {
            k: {
                "value": round(m["value"], 2),
                "note": m["note"],
                "reliable": m["reliable"],
                **({"anchors": m["anchors"]} if "anchors" in m else {}),
            }
            for k, m in models.items()
        },
        "unreliable_models": unreliable,
        "auxiliary": auxiliary,
        "margin_of_safety_pct": round(margin, 1) if margin is not None else None,
        "note": note,
    }
