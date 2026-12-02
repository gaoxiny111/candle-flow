"""宏观 × 估值二维配置信号（纯展示层）的口径回归测试。"""

from app.services.macro_erp import ERP_HIGH_CUTOFF, _full_date, _package, build_signal, macro_state


def test_valuation_state_uses_erp_absolute_not_pe_percentile():
    """回归：低利率抬升 ERP 时，即使 PE 分位 70% 也必须判为高位（股票便宜）。"""
    high = _package({"erp": 5.7326, "pe": 13.643, "pe_percentile": 70.12, "bond_yield_10y": 1.5972})
    assert high["valuation_state"] == "高位"
    assert "股票便宜" in high["valuation_level"]

    low = _package({"erp": 2.5, "pe": 25.0, "pe_percentile": 10.0, "bond_yield_10y": 1.6})
    assert low["valuation_state"] == "低位"

    edge = _package({"erp": ERP_HIGH_CUTOFF, "bond_yield_10y": 1.6})
    assert edge["valuation_state"] == "高位"

    assert _package({"erp": None, "bond_yield_10y": 1.6})["valuation_state"] == "未知"


def test_macro_state_four_cases():
    assert macro_state(0.5, -0.1)[:2] == ("活化", "转正")
    assert macro_state(-2.7, 1.3)[:2] == ("活化", "收窄")
    assert macro_state(-4.0, -0.3)[:2] == ("沉淀", "走扩")
    assert macro_state(-4.0, 0.0)[:2] == ("沉淀", "走扩")
    assert macro_state(None, None)[:2] == ("未知", "数据暂缺")


def test_build_signal_four_quadrants():
    money = {"scissors": -2.7, "scissors_delta": 1.3, "latest": {"month": "2026-10"}}
    erp_high = {"valuation_state": "高位", "erp": 6.0, "valuation_note": "x"}
    erp_low = {"valuation_state": "低位", "erp": 3.0, "valuation_note": "y"}

    sig = build_signal(money, erp_low)
    assert sig["quadrant"]["key"] == "bubble"
    assert sig["macro_state"] == "活化" and sig["valuation_state"] == "低位"
    assert len(sig["quadrants"]) == 4
    assert all("action" in q and "detail" in q for q in sig["quadrants"])

    sig = build_signal({**money, "scissors": -4.0, "scissors_delta": -0.5}, erp_high)
    assert sig["quadrant"]["key"] == "defense"

    sig = build_signal({**money, "scissors": -4.0, "scissors_delta": -0.5}, erp_low)
    assert sig["quadrant"]["key"] == "crisis"

    sig = build_signal({**money, "scissors": 1.0, "scissors_delta": 0.2}, erp_high)
    assert sig["quadrant"]["key"] == "golden"


def test_build_signal_missing_data_is_honest():
    sig = build_signal(
        {"scissors": None, "scissors_delta": None, "latest": None},
        {"valuation_state": "未知", "erp": None},
    )
    assert sig["quadrant"]["key"] == "unknown"
    assert sig["quadrant"]["action"] == "维持现有仓位"


def test_full_date_completion():
    assert _full_date("11-27", "2026-11-27") == "2026-11-27"
    assert _full_date("2026-11-27", "2026-11-27") == "2026-11-27"
    assert _full_date("", "2026-11-27") == ""
