"""股债收益差 ERP 与「宏观 × 估值」二维配置信号（纯展示层）。

ERP = 沪深300 盈利收益率(1/PE) - 10 年期国债收益率，越高说明股票相对债券越便宜。

数据源：
- 沪深300 PE / PE 历史分位：蛋卷估值中心 ``/djapi/index_eva/detail/SH000300``
- 10 年期国债收益率：akshare ``bond_zh_us_rate`` 的「中国国债收益率10年」列

口径说明（必须随展示透出，避免误读）：
- ERP 的「高位/低位」直接按**差值本身的绝对水平**判断（见 ERP_HIGH_CUTOFF），
  与沪深300 PE 历史分位**无关**：低利率环境下 PE 分位偏高但 ERP 仍可能很高，
  用 PE 分位反向代理会系统性误判。
- 两个指标的数据日期可能不同（估值 T、国债 T-1），前端须分别标注。
- 纯展示：不参与 composite_score，不写 SCORING_VERSION。

任何抓取异常都降级到 DB 里最近一次成功的快照，不猜值、不造假。
"""

import logging
import time
from datetime import datetime
from typing import Any

import requests

logger = logging.getLogger(__name__)

DETAIL_URL = "https://danjuanfunds.com/djapi/index_eva/detail/{code}"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Referer": "https://danjuanfunds.com/djmodule/value-center",
}
INDEX_CODE = "SH000300"
INDEX_NAME = "沪深300"
# ERP 绝对水平分档(pct)：A股 ERP 长期中枢约 4%（沪深300 盈利收益率常态 6~8%
# − 10年国债近10年中位 2.84%）；≥4% 记为高位=股票便宜，<4% 记为低位=股票偏贵。
# 这是**经验阈值**，不是历史分位；页面须明示阈值，便于用户按自己口径调整。
ERP_HIGH_CUTOFF = 4.0
TTL_SEC = 6 * 3600
MEM_TTL_SEC = 600

NOTE_ERP = (
    "ERP = 沪深300 盈利收益率(1/PE) − 10年期国债收益率；越高股票越便宜。"
    f"估值状态按 ERP 绝对水平分档：≥{ERP_HIGH_CUTOFF:.0f}pct 为高位（股票便宜），"
    f"<{ERP_HIGH_CUTOFF:.0f}pct 为低位（股票偏贵）——这是经验阈值而非历史分位；"
    "低利率环境下 PE 分位偏高不等于 ERP 低。两指标日期可能差 1 个交易日。"
)

# 四象限配置信号（用户给定的策略矩阵，纯展示文案）
QUADRANTS: dict[tuple[str, str], dict[str, str]] = {
    ("活化", "高位"): {
        "key": "golden",
        "name": "黄金击球区",
        "market": "流动性改善 + 估值极低，股市大概率迎来主升浪。",
        "action": "满仓进攻",
        "detail": "大幅提高权益仓位，价值与成长风格均可配置，享受估值修复与流动性溢价。",
        "tone": "hot",
    },
    ("活化", "低位"): {
        "key": "bubble",
        "name": "泡沫化 / 过热期",
        "market": "资金充裕但估值已高，需警惕政策收紧或盈利不及预期。",
        "action": "逐步止盈",
        "detail": "降低整体权益仓位，将部分高估值成长股切换至仍有安全边际的高股息资产。",
        "tone": "warn",
    },
    ("沉淀", "高位"): {
        "key": "defense",
        "name": "防御 / 左侧布局期",
        "market": "经济偏弱但估值已具吸引力，资金观望情绪浓厚。",
        "action": "底仓收息",
        "detail": "保持中等仓位，极度偏向低估值、高股息的价值股；利用股息率提供安全垫，等待宏观拐点。",
        "tone": "calm",
    },
    ("沉淀", "低位"): {
        "key": "crisis",
        "name": "至暗时刻 / 系统性风险",
        "market": "流动性枯竭 + 估值高企，股债双杀风险极高。",
        "action": "空仓 / 重仓固收",
        "detail": "大幅降低权益仓位至最低限度，将资金转移至国债、同业存单等固收资产避险。",
        "tone": "cold",
    },
}

_cache: tuple[float, dict[str, Any]] | None = None


def _num(value: Any) -> float | None:
    if value in (None, "", "-", "--"):
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if v == v else None


def _fetch_pe() -> tuple[float | None, float | None, str]:
    """返回 (pe, pe_percentile 0~100, 交易日期)。"""
    r = requests.get(DETAIL_URL.format(code=INDEX_CODE), headers=HEADERS, timeout=10)
    r.raise_for_status()
    payload = r.json()
    if payload.get("result_code") not in (0, "0", None):
        raise ValueError(f"蛋卷返回异常: {payload.get('result_code')}")
    d = payload.get("data") or {}
    pe = _num(d.get("pe"))
    pct = _num(d.get("pe_percentile"))
    if pct is not None and pct <= 1:
        pct *= 100  # 蛋卷原始是 0~1，统一成 0~100
    date = str(d.get("date") or "")
    if pe is None or pe <= 0:
        raise ValueError("蛋卷未返回有效 PE")
    return pe, pct, date


def _full_date(short: str, bond_date: str) -> str:
    """蛋卷只给 MM-DD，用国债数据日期的年份补全，避免前端误读。"""
    if len(short) == 5 and short[2] == "-" and len(bond_date) >= 4:
        return f"{bond_date[:4]}-{short}"
    return short


def _fetch_bond() -> tuple[float | None, str]:
    """返回 (10年期国债收益率 %, 日期)。"""
    import akshare as ak

    df = ak.bond_zh_us_rate(start_date="20260101")
    if df is None or getattr(df, "empty", True):
        raise ValueError("国债收益率数据为空")
    col = "中国国债收益率10年"
    if col not in df.columns:
        raise ValueError("国债收益率字段缺失")
    clean = df.dropna(subset=[col])
    if clean.empty:
        raise ValueError("国债收益率无有效值")
    last = clean.iloc[-1]
    return _num(last[col]), str(last["日期"])


def _fetch() -> dict[str, Any]:
    pe, pct, pe_date = _fetch_pe()
    bond, bond_date = _fetch_bond()
    if bond is None:
        raise ValueError("10年期国债收益率无效")
    pe_date = _full_date(pe_date, bond_date)
    return {
        "index_code": INDEX_CODE,
        "index_name": INDEX_NAME,
        "pe": round(pe, 4),
        "pe_percentile": round(pct, 2) if pct is not None else None,
        "pe_date": pe_date,
        "bond_yield_10y": round(bond, 4),
        "bond_date": bond_date,
        "earnings_yield": round(100.0 / pe, 4),
        "erp": round(100.0 / pe - bond, 4),
    }


def _load_db(db: Any) -> dict[str, Any] | None:
    from app.models.macro_erp import MacroErp

    row = db.get(MacroErp, 1)
    if row is None:
        return None
    return {
        "index_code": row.index_code or INDEX_CODE,
        "index_name": INDEX_NAME,
        "pe": row.pe,
        "pe_percentile": row.pe_percentile,
        "pe_date": row.trade_date,
        "bond_yield_10y": row.bond_yield_10y,
        "bond_date": row.bond_date,
        "earnings_yield": round(100.0 / row.pe, 4) if row.pe else None,
        "erp": row.erp,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


def _upsert(db: Any, item: dict[str, Any]) -> None:
    from app.models.macro_erp import MacroErp

    row = db.get(MacroErp, 1)
    if row is None:
        row = MacroErp(id=1)
        db.add(row)
    row.trade_date = item["pe_date"]
    row.index_code = item["index_code"]
    row.pe = item["pe"]
    row.pe_percentile = item["pe_percentile"]
    row.bond_yield_10y = item["bond_yield_10y"]
    row.bond_date = item["bond_date"]
    row.erp = item["erp"]
    row.updated_at = datetime.now()
    db.commit()


def get_erp(db: Any = None, *, now: float | None = None) -> dict[str, Any]:
    """返回 ERP 快照 + 估值状态；抓取失败降级到 DB。"""
    global _cache
    ts = time.time() if now is None else now
    if _cache and ts - _cache[0] < MEM_TTL_SEC:
        return _package(_cache[1])

    own_db = None
    session = db
    if session is None:
        from app.database import SessionLocal

        own_db = SessionLocal()
        session = own_db

    try:
        stored = _load_db(session) if session is not None else None
        fresh = False
        if stored and stored.get("updated_at"):
            try:
                fresh = ts - datetime.fromisoformat(stored["updated_at"]).timestamp() < TTL_SEC
            except ValueError:
                fresh = False
        if fresh:
            _cache = (ts, stored)
            return _package(stored)

        try:
            fetched = _fetch()
            if session is not None:
                _upsert(session, fetched)
            _cache = (ts, fetched)
            return _package(fetched)
        except Exception as e:  # noqa: BLE001 - 外部接口异常一律降级
            logger.warning("erp fetch failed, fallback to db: %s", e)
            if stored:
                _cache = (ts, stored)
                return _package(stored)
            return _package({})
    finally:
        if own_db is not None:
            own_db.close()


def _package(item: dict[str, Any]) -> dict[str, Any]:
    """按 ERP 绝对水平判估值状态；PE 分位只作展示参考，不参与判断。"""
    erp = item.get("erp")
    if erp is None:
        level, state, note = "数据暂缺", "未知", "ERP 数据暂缺，不给出估值状态。"
    elif erp >= ERP_HIGH_CUTOFF:
        level, state = "高位（股票便宜）", "高位"
        note = (
            f"ERP {erp:.2f}pct ≥ {ERP_HIGH_CUTOFF:.0f}pct，股票相对债券便宜。"
            f"（当前 10年国债 {(item.get('bond_yield_10y') or 0):.2f}% 处于历史低位，抬升了 ERP）"
        )
    else:
        level, state = "低位（股票偏贵）", "低位"
        note = f"ERP {erp:.2f}pct < {ERP_HIGH_CUTOFF:.0f}pct，股票相对债券偏贵。"
    return {
        **item,
        "valuation_state": state,
        "valuation_level": level,
        "valuation_note": note,
        "erp_note": NOTE_ERP,
        "erp_cutoff": ERP_HIGH_CUTOFF,
    }


def macro_state(scissors: float | None, delta: float | None) -> tuple[str, str, str]:
    """由剪刀差与环比判断宏观状态，返回 (状态, 细分, 说明)。

    状态只有两档：活化 / 沉淀；细分为 转正 / 收窄 / 走扩 / 数据暂缺。
    """
    if scissors is None:
        return "未知", "数据暂缺", "货币供应量数据暂缺，不给出宏观状态。"
    if scissors > 0:
        return "活化", "转正", f"剪刀差 {scissors:+.2f}pct 已转正，资金活化。"
    if delta is not None and delta > 0:
        return "活化", "收窄", f"剪刀差 {scissors:+.2f}pct、环比 {delta:+.2f}pct 收窄，资金活化改善。"
    d = f"、环比 {delta:+.2f}pct" if delta is not None else ""
    return "沉淀", "走扩", f"剪刀差 {scissors:+.2f}pct{d}，负值未收窄，资金沉淀。"


def build_signal(money: dict[str, Any], erp_item: dict[str, Any]) -> dict[str, Any]:
    """把剪刀差与 ERP 交叉成四象限配置信号。"""
    macro, macro_detail, macro_note = macro_state(
        money.get("scissors"), money.get("scissors_delta")
    )
    valuation = erp_item.get("valuation_state", "未知")
    cell = QUADRANTS.get((macro, valuation))
    if cell is None:
        cell = {
            "key": "unknown",
            "name": "信号暂缺",
            "market": "宏观或估值指标数据不全，无法给出象限判断。",
            "action": "维持现有仓位",
            "detail": "请稍后重试；不得用猜测值代替缺失指标。",
            "tone": "muted",
        }

    latest = money.get("latest") or {}
    return {
        "macro_state": macro,
        "macro_detail": macro_detail,
        "macro_note": macro_note,
        "valuation_state": valuation,
        "valuation_level": erp_item.get("valuation_level", ""),
        "valuation_note": erp_item.get("valuation_note", ""),
        "erp_cutoff": erp_item.get("erp_cutoff", ERP_HIGH_CUTOFF),
        "scissors": money.get("scissors"),
        "scissors_delta": money.get("scissors_delta"),
        "scissors_month": latest.get("month"),
        "erp": erp_item.get("erp"),
        "pe": erp_item.get("pe"),
        "pe_percentile": erp_item.get("pe_percentile"),
        "bond_yield_10y": erp_item.get("bond_yield_10y"),
        "pe_date": erp_item.get("pe_date"),
        "bond_date": erp_item.get("bond_date"),
        "quadrant": cell,
        "quadrants": [dict(v, macro=m, valuation=v_) for (m, v_), v in QUADRANTS.items()],
        "notes": [
            NOTE_ERP,
            "宏观状态：剪刀差 >0 或环比收窄记为活化；否则记为沉淀。",
            f"估值状态：ERP ≥{ERP_HIGH_CUTOFF:.0f}pct 为高位（股票便宜），否则为低位；按差值绝对水平，非历史分位。",
            "四象限仅为配置思路提示，不构成投资建议；不参与系统评分与调仓信号。",
        ],
    }


def clear_cache() -> None:
    global _cache
    _cache = None
