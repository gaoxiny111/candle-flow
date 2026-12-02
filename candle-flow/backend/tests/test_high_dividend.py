"""高股息筛选口径单测（不打网络）。"""

from __future__ import annotations

import time

import pandas as pd
import pytest

from app.services import high_dividend as hd


def test_thresholds_match_new_rules():
    assert hd.MIN_AVG_YIELD_3Y == 4.0
    assert hd.MIN_LAST_YIELD == 3.0
    assert hd.MIN_DIV_YEARS == 3
    assert hd.MAX_DIV_YEARS == 5
    assert hd.PAYOUT_MIN == 30.0
    assert hd.PAYOUT_MAX == 80.0
    assert hd.PE_MAX == 15.0
    assert hd.PB_MAX == 1.5
    assert hd.ROE_AVG_3Y_MIN == 8.0
    assert hd.ROE_LATEST_MIN == 6.0
    assert hd.OCF_NP_MIN == 0.8
    assert hd.MIN_MARKET_CAP == 200e8


def _plan(report_date: int, dps: float, eps: float | None = None):
    return {
        "report_date": str(report_date),
        "dps": dps,
        "eps": eps,
        "status": "实施分配",
        "ex_date": "2026-07-01",
    }


def test_calc_div_metrics_fy_aggregation(monkeypatch):
    """v18：分红按**会计年度**归集（中期 0630 与末期 1231 同属一个 FY，且只认有末期的年度）。

    构造：FY2023=0.50；FY2024=0.20+0.55=0.75；FY2025=0.25+0.60=0.85；
    最新财年 FY2026 只有中期 0.30（末期未派）→ **不得**被当作「近 1 年」。
    这正是旧口径（按除权年聚合）的系统性错误来源：建设银行近1年息被算成
    1.79%（真实 3.43%）、中国银行 1.69%（真实 3.27%）。
    """
    plans = [
        _plan(20231231, 0.50, 1.00),
        _plan(20240630, 0.20, 0.40),
        _plan(20241231, 0.55, 1.10),
        _plan(20250630, 0.25, 0.50),
        _plan(20251231, 0.60, 1.20),
        _plan(20260630, 0.30, 0.60),
    ]
    monkeypatch.setattr(
        "app.analysis.dividend_data.fetch_dividend_history",
        lambda *a, **k: {"plans": plans, "consecutive_years": 18},
    )
    monkeypatch.setattr(
        hd,
        "_latest_annual_fundamentals",
        lambda *a, **k: {
            "roe": 12.0,
            "roe_avg_3y": 11.0,
            "report_date": "2025-12-31",
            "ocf_np": 1.0,
        },
    )
    m = hd._calc_div_metrics("600000", 10.0)

    assert m["data_ok"] is True
    # 近 3 年均息 = 近 3 个完整会计年度（2023/2024/2025）年均 DPS ÷ 现价
    assert m["avg_div_yield_3y"] == pytest.approx(
        (0.50 + 0.75 + 0.85) / 3 / 10 * 100, abs=0.01
    )
    # 近 1 年息 = 最新**完整**会计年度 FY2025，不能是只含中期的 FY2026
    assert m["last_year_yield"] == pytest.approx(0.85 / 10 * 100, abs=0.01)
    assert m["last_year_div"] == pytest.approx(0.85, abs=0.0001)
    # 支付率 = FY2025 ΣDPS ÷ FY2025 末期基本 EPS（同期口径，不跨年错配）
    assert m["payout_ratio"] == pytest.approx(0.85 / 1.20 * 100, abs=0.01)
    # 连续分红年数按 MAX_DIV_YEARS 截断（东财给 18 年 → 5），保持 3~5 语义
    assert m["consecutive_div_years"] == hd.MAX_DIV_YEARS


def test_calc_div_metrics_no_dividend_record(monkeypatch):
    monkeypatch.setattr(
        "app.analysis.dividend_data.fetch_dividend_history", lambda *a, **k: {"plans": []}
    )
    m = hd._calc_div_metrics("600000", 10.0)
    assert m["data_ok"] is False
    assert m["avg_div_yield_3y"] is None
    assert m["data_note"] == "无现金分红记录"


def test_calc_div_metrics_handles_fetch_error(monkeypatch):
    def _boom(*a, **k):
        raise RuntimeError("net down")

    monkeypatch.setattr("app.analysis.dividend_data.fetch_dividend_history", _boom)
    m = hd._calc_div_metrics("600000", 10.0)
    assert m["data_ok"] is False
    assert m["data_note"] == "分红接口失败"


def test_payout_soft_when_missing():
    row = _base_ok(payout_ratio=None, payout_soft=True)
    assert hd._fail_reasons(row) == []
    row2 = _base_ok(payout_ratio=0.1, payout_soft=False)
    assert any("支付率" in r for r in hd._fail_reasons(row2))


def test_is_bank_row():
    """银行判定：含「银行」「农商行」及例外名单；非银行不得误判。

    误判非银行为银行 = 凭空多出一条特赦通道；漏判银行 = 让它去闯①档。
    两个方向都要紧（详见 ``_is_bank_row`` docstring）。
    """
    assert hd._is_bank_row({"name": "建设银行"}) is True
    assert hd._is_bank_row({"name": "招商银行"}) is True
    assert hd._is_bank_row({"name": "渝农商行"}) is True
    assert hd._is_bank_row({"name": "沪农商行"}) is True
    assert hd._is_bank_row({"name": "张家港行"}) is True   # 简称不含「银行/农商行」
    assert hd._is_bank_row({"name": "中国神华"}) is False
    assert hd._is_bank_row({"name": "中信证券"}) is False
    assert hd._is_bank_row({"name": "中国平安"}) is False
    assert hd._is_bank_row({}) is False


def test_bank_routed_to_tier_c_only():
    """v19：银行走③档（PE≤15 · PB≤1.0 · 均息≥3.5% · 支付率25~80% · 跳过现金流）。

    ①档标题即「非银行」，②档要求现金流≥0.8 且 ROE≥12% —— 银行统一排到③档，
    避免同一只银行在两个档位间被要求互相矛盾的条件。
    """
    bank_ok = _base_ok(name="建设银行", pb=0.8, avg_div_yield_3y=3.6, payout_ratio=30.0,
                       ocf_to_np=-5.0)
    assert hd._evaluate_tiers(bank_ok) == ("C", None, [])
    # 同一只银行按①档规格看会被判负（PB 1.2 仍≤1.5，但均息 4% 与现金流不达）——证明③档确实放宽了
    assert hd._tier_fail_reasons(bank_ok, hd.TIER_A) != []
    # 银行**不是**免检通道：PB≤1.0 比①档更严、ROE 与连续分红照旧
    assert any("PB≤1" in r for r in hd._tier_fail_reasons(
        _base_ok(name="建设银行", pb=1.2, avg_div_yield_3y=3.6, ocf_to_np=-5.0), hd.TIER_C))
    assert any("近3年ROE均" in r for r in hd._tier_fail_reasons(
        _base_ok(name="建设银行", pb=0.8, avg_div_yield_3y=3.6, roe=5.0, roe_avg_3y=5.0), hd.TIER_C))
    assert any("最新ROE" in r for r in hd._tier_fail_reasons(
        _base_ok(name="建设银行", pb=0.8, avg_div_yield_3y=3.6, roe=5.5, roe_avg_3y=9.0), hd.TIER_C))
    assert any("连续分红" in r for r in hd._tier_fail_reasons(
        _base_ok(name="建设银行", pb=0.8, avg_div_yield_3y=3.6, consecutive_div_years=2), hd.TIER_C))
    # 均息 3.5% 是③档门槛：3.4% 仍不命中（同数值非银行按①档 4% 更不命中）
    assert hd._evaluate_tiers(_base_ok(name="中国银行", pb=0.6, avg_div_yield_3y=3.4))[0] is None
    # 支付率下限 25%（①档是 30%）——银行 27.6% 可命中③档
    assert hd._evaluate_tiers(
        _base_ok(name="浦发银行", pb=0.6, avg_div_yield_3y=4.0, payout_ratio=27.6))[0] == "C"


def test_tier_c_skips_ocf_but_tier_a_enforces_it():
    """③档跳过现金流；①档严格执行（同数值的非银行必被判负）。"""
    bank = _base_ok(name="农业银行", pb=0.7, avg_div_yield_3y=3.6, ocf_to_np=None)
    assert hd._evaluate_tiers(bank) == ("C", None, [])
    assert hd._evaluate_tiers(dict(bank, ocf_to_np=-3.0))[0] == "C"
    non_bank = _base_ok(name="华域汽车", ocf_to_np=0.1)
    assert hd._evaluate_tiers(non_bank)[0] is None
    assert any("现金流" in r for r in hd._tier_fail_reasons(non_bank, hd.TIER_A))
    assert any("现金流" in r for r in hd._tier_fail_reasons(non_bank, hd.TIER_B))


def test_tier_c_thresholds_expose():
    assert hd.PE_MAX_C == 15.0
    assert hd.PB_MAX_C == 1.0
    assert hd.MIN_AVG_YIELD_3Y_C == 3.5
    assert hd.PAYOUT_MIN_C == 25.0
    assert hd.PAYOUT_MAX_C == 80.0
    assert hd.ROE_AVG_3Y_MIN_C == 8.0
    assert hd.ROE_LATEST_MIN_C == 6.0
    assert hd.MIN_MARKET_CAP_C == 200e8
    assert hd.TIER_SPECS[hd.TIER_C]["skip_ocf"] is True
    assert hd.TIER_SPECS[hd.TIER_A]["non_bank_only"] is True
    assert hd.TIER_SPECS[hd.TIER_C]["bank_only"] is True


def test_tier_a_payout_min_raised_to_30():
    """①档支付率下限 29%→30%（非银行）：29.5% 不再命中。"""
    assert hd._evaluate_tiers(_base_ok(payout_ratio=29.5))[0] is None
    assert any("支付率30%～80%" in r for r in hd._tier_fail_reasons(_base_ok(payout_ratio=29.5)))
    assert hd._evaluate_tiers(_base_ok(payout_ratio=30.0))[0] == "A"


def test_row_to_item_exposes_is_bank():
    assert hd._row_to_item(pd.Series(_base_ok(name="建设银行")))["is_bank"] is True
    assert hd._row_to_item(pd.Series(_base_ok(name="中国神华")))["is_bank"] is False


def test_thresholds_expose_tier_c():
    th = hd._thresholds()
    assert th["tier_c_pb_max"] == 1.0
    assert th["tier_c_avg_div_yield_3y_min"] == 3.5
    assert th["tier_c_payout_min"] == 25.0
    assert th["tier_c_market_cap_min_yi"] == 200.0
    assert th["tier_c_skip_ocf"] is True
    assert th["avg_div_yield_3y_min"] == 4.0  # ①档（非银行）标准不变
    assert th["payout_min"] == 30.0


def _base_ok(**over):
    row = {
        "code": "601088",
        "name": "命中",
        "price": 40.0,
        "avg_div_yield_3y": 5.5,
        "last_year_yield": 4.0,
        "consecutive_div_years": 4,
        "payout_ratio": 55.0,
        "pe_ttm": 12.0,
        "pb": 1.2,
        "roe": 12.0,
        "roe_avg_3y": 11.0,
        "roe_report_date": "2024-12-31",
        "ocf_to_np": 1.1,
        "market_cap": 3e11,
        "data_ok": True,
    }
    row.update(over)
    return row


def test_apply_filters_new_rules():
    df = pd.DataFrame(
        [
            _base_ok(),
            _base_ok(code="000001", name="息不够", avg_div_yield_3y=3.0),
            _base_ok(code="000002", name="连续年数超5", consecutive_div_years=8),
            _base_ok(code="000003", name="支付率过高", payout_ratio=90.0),
            _base_ok(code="000004", name="ROE均低", roe=7.0, roe_avg_3y=7.0),
            _base_ok(code="000005", name="市值不够", market_cap=100e8),
        ]
    )
    out = hd._apply_filters(df)
    assert list(out["code"]) == ["601088"]


def test_fail_reasons_lists_missing_conditions():
    assert hd._fail_reasons(_base_ok()) == []
    reasons = hd._fail_reasons(_base_ok(avg_div_yield_3y=2.0, roe=5.0, roe_avg_3y=5.0))
    assert any("近3年均息" in r for r in reasons)
    assert any("近3年ROE均" in r for r in reasons)
    assert any("最新ROE" in r for r in reasons)


def test_roe_dual_thresholds():
    # 均值够、最新够 → 通过
    assert hd._fail_reasons(_base_ok(roe=6.0, roe_avg_3y=8.0)) == []
    # 均值不够
    assert any("近3年ROE均" in r for r in hd._fail_reasons(_base_ok(roe=10.0, roe_avg_3y=7.5)))
    # 最新不够
    assert any("最新ROE" in r for r in hd._fail_reasons(_base_ok(roe=5.5, roe_avg_3y=9.0)))
    # 缺近3年均
    assert any("近3年ROE均" in r for r in hd._fail_reasons(_base_ok(roe=10.0, roe_avg_3y=None)))
    item = hd._row_to_item(pd.Series(_base_ok(roe=6.5, roe_avg_3y=8.5)))
    assert item["passed"] is True
    assert item["roe"] == 6.5
    assert item["roe_avg_3y"] == 8.5


def test_latest_annual_fundamentals_roe_avg_3y(monkeypatch):
    """年报加权 ROE：最新一期 + 近 3 年均值；不足 3 年年报则均值缺失。"""

    class _FakeAk:
        @staticmethod
        def stock_financial_analysis_indicator(symbol: str):
            if symbol == "601088":
                return pd.DataFrame(
                    {
                        "日期": [
                            "2022-12-31",
                            "2023-12-31",
                            "2024-12-31",
                            "2024-06-30",
                            "2021-12-31",
                        ],
                        "加权净资产收益率(%)": [8.0, 9.0, 13.5, 20.0, 7.0],
                        "净资产收益率(%)": [7.5, 8.5, 10.0, 19.0, 6.5],
                        "摊薄每股收益(元)": [0.8, 1.0, 1.2, 0.6, 0.7],
                        "经营现金净流量与净利润的比率(%)": [1.0, 1.1, 1.2, 0.9, 1.0],
                    }
                )
            # 仅 2 年年报 → 无近3年均
            return pd.DataFrame(
                {
                    "日期": ["2023-12-31", "2024-12-31", "2024-06-30"],
                    "加权净资产收益率(%)": [9.0, 10.0, 15.0],
                    "净资产收益率(%)": [8.0, 9.0, 14.0],
                    "摊薄每股收益(元)": [1.0, 1.1, 0.5],
                    "经营现金净流量与净利润的比率(%)": [1.0, 1.0, 1.0],
                }
            )

    monkeypatch.setitem(__import__("sys").modules, "akshare", _FakeAk)
    fund = hd._latest_annual_fundamentals("601088")
    assert fund["report_date"] == "2024-12-31"
    assert fund["roe"] == 13.5
    assert fund["roe_avg_3y"] == pytest.approx((8.0 + 9.0 + 13.5) / 3, abs=0.01)
    # EPS 不再由本函数提供（支付率改用东财财年同期 BASIC_EPS）
    assert "eps" not in fund

    short = hd._latest_annual_fundamentals("000001")
    assert short["roe"] == 10.0
    assert short["roe_avg_3y"] is None


def test_profit_yoy_uses_latest_period_not_annual(monkeypatch):
    """★净利同比必须取最新报告期（中报/季报），不是年报。

    年报同比滞后一整年：梅花生物 2025 年报 +19.7%、但 26H1 -62.6%。
    若取年报，趋势系数会漏掉当期恶化（用户点名案例）。
    """

    class _FakeAk:
        @staticmethod
        def stock_financial_analysis_indicator(symbol: str):
            return pd.DataFrame(
                {
                    "日期": [
                        "2024-12-31", "2025-06-30", "2025-12-31", "2026-06-30",
                    ],
                    "加权净资产收益率(%)": [12.0, 6.0, 21.5, 5.0],
                    "净资产收益率(%)": [11.0, 5.5, 20.0, 4.5],
                    "摊薄每股收益(元)": [1.0, 0.5, 1.0, 0.4],
                    "经营现金净流量与净利润的比率(%)": [1.2, 1.1, 1.22, 1.0],
                    "净利润增长率(%)": [10.0, 19.96, 19.72, -62.56],
                }
            )

    monkeypatch.setitem(__import__("sys").modules, "akshare", _FakeAk)
    fund = hd._latest_annual_fundamentals("600873")
    # 年报 ROE 仍取 2025 年报
    assert fund["report_date"] == "2025-12-31"
    assert fund["roe"] == 21.5
    # ★净利同比取最新报告期（26H1），不是 2025 年报的 +19.72%
    assert fund["profit_yoy"] == pytest.approx(-0.6256, abs=1e-4)
    assert fund["profit_yoy_period"] == "2026-06-30"
    # 趋势系数应因此被压低（-62.6% → 0.55 档）
    assert hd._trend_factor(fund["profit_yoy"], fund["ocf_np"]) == pytest.approx(0.55)


def test_hard_pe_pb_gate():
    assert hd._passes_hard_pe_pb(12.0, 1.2) is True
    assert hd._passes_hard_pe_pb(15.0, 1.5) is True
    assert hd._passes_hard_pe_pb(15.1, 1.2) is False
    assert hd._passes_hard_pe_pb(12.0, 1.6) is False
    assert hd._passes_hard_pe_pb(None, 1.2) is False
    assert hd._passes_hard_pe_pb(-1.0, 1.2) is False
    # 不满足仍进列表：标未命中并写入 fail_reasons
    pe_fail = hd._fail_reasons(_base_ok(pe_ttm=20.0))
    assert any("PE≤" in r for r in pe_fail)
    pb_fail = hd._fail_reasons(_base_ok(pb=2.0))
    assert any("PB≤" in r for r in pb_fail)
    item = hd._row_to_item(pd.Series(_base_ok(pe_ttm=35.0, pb=9.0)))
    assert item["passed"] is False
    assert any("PE≤" in r for r in item["fail_reasons"])
    assert any("PB≤" in r for r in item["fail_reasons"])


def test_to_symbol():
    assert hd._to_symbol("601088") == "601088.SH"
    assert hd._to_symbol("000001") == "000001.SZ"


def test_exclude_beijing_exchange_codes():
    assert hd._is_hs_a_code("601088") is True
    assert hd._is_hs_a_code("000001") is True
    assert hd._is_hs_a_code("300750") is True
    assert hd._is_hs_a_code("920000") is False
    assert hd._is_hs_a_code("830001") is False
    assert hd._is_hs_a_code("430047") is False


def test_main_board_only_scope():
    """候选池仅 A 股主板：沪 600/601/603/605、深 000/001/002/003。"""
    assert hd.MAIN_BOARD_ONLY is True
    for code in ("600000", "601088", "603259", "605499", "000001", "001979", "002415", "003816"):
        assert hd._is_main_board_code(code) is True, code
    # 科创板 688/689 与创业板 300/301 必须排除
    for code in ("688981", "689009", "300750", "301269", "920000", "830001"):
        assert hd._is_main_board_code(code) is False, code


def test_pool_excludes_star_and_chinext(monkeypatch):
    """端到端：科创/创业板标的不得进入候选池（含 large_cap 与 all 两个入口）。"""
    spot = pd.DataFrame(
        {
            "code": ["600000", "000001", "300750", "688981", "601088"],
            "name": ["沪主板", "深主板", "创业板", "科创板", "大盘主板"],
            "price": [10.0, 8.0, 200.0, 60.0, 40.0],
            "pe_ttm": [8.0, 9.0, 20.0, 30.0, 10.0],
            "pb": [0.8, 1.0, 3.0, 5.0, 1.2],
            "market_cap": [300e8, 250e8, 2000e8, 3000e8, 6000e8],
        }
    )
    monkeypatch.setattr(hd, "_fetch_spot", lambda: spot)
    monkeypatch.setattr(
        hd,
        "_calc_div_metrics",
        lambda code, price: hd._empty_metrics(str(code), "mock"),
    )
    for uni in ("large_cap", "all"):
        out = hd.screen_high_dividend_stocks(universe=uni)
        codes = {it["code"] for it in out["items"]}
        assert codes == {"600000", "000001", "601088"}, (uni, codes)
    # 中证红利池同样收敛：成分里的创业板/科创板被剔除
    monkeypatch.setattr(
        hd, "_fetch_csi_dividend_codes", lambda: ["600000", "300750", "688981"]
    )
    out_div = hd.screen_high_dividend_stocks(universe="csi_div")
    assert {it["code"] for it in out_div["items"]} == {"600000"}
    assert "主板" in out_div["pool_note"]


def test_scan_returns_computing_without_blocking(monkeypatch, tmp_path):
    """冷启动不得同步扫全池（否则 Cloudflare 524）。"""
    hd.invalidate_cache()
    monkeypatch.setattr(hd, "_DISK_CACHE_DIR", tmp_path)
    called = {"n": 0}

    def _fake_quick(**kwargs):
        return {
            "count": 1,
            "matched": 0,
            "rejected": 1,
            "scanned": 1,
            "deep_scanned": 1,
            "spot_rejected": 0,
            "universe": "csi_div",
            "pool_note": "quick",
            "items": [hd._row_to_item(pd.Series(_base_ok()))],
            "notes": [],
            "thresholds": hd._thresholds(),
            "partial": True,
        }

    def _fake_screen(**kwargs):
        called["n"] += 1
        time.sleep(0.05)
        return {
            "count": 1,
            "matched": 1,
            "rejected": 0,
            "scanned": 1,
            "universe": "csi_div",
            "pool_note": "test",
            "items": [hd._row_to_item(pd.Series(_base_ok()))],
            "notes": [],
            "thresholds": hd._thresholds(),
            "partial": False,
        }

    monkeypatch.setattr(hd, "build_quick_spot_board", _fake_quick)
    monkeypatch.setattr(hd, "screen_high_dividend_stocks", _fake_screen)

    t0 = time.time()
    out = hd.scan_high_dividend(universe="csi_div", top=50, refresh=False)
    assert time.time() - t0 < 1.0
    assert out["status"] == "computing"
    assert out["items"] == []

    # 等后台写完，再请求应命中缓存
    for _ in range(50):
        time.sleep(0.05)
        with hd._LOCK:
            if hd._CACHE["data"] is not None and not hd._CACHE["data"].get("partial"):
                break
    out2 = hd.scan_high_dividend(universe="csi_div", top=50, refresh=False)
    assert out2["status"] in ("ready", "refreshing")
    assert out2["matched"] == 1
    assert called["n"] >= 1
    hd.invalidate_cache()


def test_scan_serves_stale_disk_without_auto_refresh(monkeypatch, tmp_path):
    """过期缓存仍直接返回，不后台重扫；仅 refresh=True 才调度。"""
    hd.invalidate_cache()
    monkeypatch.setattr(hd, "_DISK_CACHE_DIR", tmp_path)
    key = f"{hd.CACHE_VERSION}:csi_div:None"
    payload = {
        "count": 1,
        "matched": 1,
        "rejected": 0,
        "scanned": 1,
        "universe": "csi_div",
        "pool_note": "disk",
        "items": [hd._row_to_item(pd.Series(_base_ok()))],
        "notes": [],
        "thresholds": hd._thresholds(),
    }
    hd._save_disk(key, payload, ts=time.time() - hd.CACHE_TTL_SEC - 10)

    scheduled = {"n": 0}

    def _fake_schedule(cache_key, universe, limit):
        scheduled["n"] += 1
        return True

    monkeypatch.setattr(hd, "_schedule_refresh", _fake_schedule)

    out = hd.scan_high_dividend(universe="csi_div", top=50, refresh=False)
    assert out["matched"] == 1
    assert out["stale"] is True
    assert out["cached"] is True
    assert out["status"] == "ready"
    assert scheduled["n"] == 0

    out2 = hd.scan_high_dividend(universe="csi_div", top=50, refresh=True)
    assert out2["matched"] == 1
    assert out2["status"] == "refreshing"
    assert scheduled["n"] == 1
    hd.invalidate_cache()


def test_large_cap_universe_filters_by_market_cap(monkeypatch):
    spot = pd.DataFrame(
        {
            "code": ["600000", "600001", "000001"],
            "name": ["大盘A", "小盘B", "大盘C"],
            "price": [10.0, 5.0, 8.0],
            "pe_ttm": [8.0, 20.0, 9.0],
            "pb": [0.8, 2.0, 1.0],
            "market_cap": [300e8, 50e8, 250e8],
        }
    )
    monkeypatch.setattr(hd, "_fetch_spot", lambda: spot)
    monkeypatch.setattr(
        hd,
        "_calc_div_metrics",
        lambda code, price: hd._empty_metrics(str(code), "mock"),
    )
    out = hd.screen_high_dividend_stocks(universe="large_cap")
    assert out["universe"] == "large_cap"
    assert "市值≥200亿" in out["pool_note"]
    assert out["scanned"] == 2
    codes = {it["code"] for it in out["items"]}
    assert codes == {"600000", "000001"}


def test_default_universe_is_large_cap():
    assert hd.DEFAULT_UNIVERSE == "large_cap"


def test_spot_reject_skips_deep_fetch(monkeypatch):
    """PE/PB 未过门不进深扫，仍出现在未命中列表。"""
    spot = pd.DataFrame(
        {
            "code": ["600000", "600010"],
            "name": ["估值OK", "PE过高"],
            "price": [10.0, 12.0],
            "pe_ttm": [8.0, 40.0],
            "pb": [0.9, 1.0],
            "market_cap": [300e8, 280e8],
        }
    )
    deep_codes: list[str] = []

    def _fake_calc(code, price):
        deep_codes.append(str(code))
        return hd._empty_metrics(str(code), "mock")

    monkeypatch.setattr(hd, "_fetch_spot", lambda: spot)
    monkeypatch.setattr(hd, "_calc_div_metrics", _fake_calc)
    out = hd.screen_high_dividend_stocks(universe="large_cap")
    assert out["deep_scanned"] == 1
    assert out["spot_rejected"] == 1
    assert deep_codes == ["600000"]
    pe_hi = next(it for it in out["items"] if it["code"] == "600010")
    assert pe_hi["passed"] is False
    assert any("PE" in r for r in pe_hi["fail_reasons"])


def test_quick_spot_board_lists_pending(monkeypatch):
    spot = pd.DataFrame(
        {
            "code": ["600000", "600010"],
            "name": ["估值OK", "PE过高"],
            "price": [10.0, 12.0],
            "pe_ttm": [8.0, 40.0],
            "pb": [0.9, 1.0],
            "market_cap": [300e8, 280e8],
        }
    )
    monkeypatch.setattr(hd, "_fetch_spot", lambda: spot)
    out = hd.build_quick_spot_board(universe="large_cap")
    assert out["partial"] is True
    assert out["scanned"] == 2
    assert len(out["items"]) == 2
    ok = next(it for it in out["items"] if it["code"] == "600000")
    assert "分红计算中" in (ok.get("fail_reasons") or [])


# ── 第②档「核心资产」（PE≤25 · PB≤8 · ROE≥12 · 市值≥1000亿）─────────────


def _base_ok_b(**over):
    """满足第②档、但明显不满足第①档的样例（PE 20 / PB 3.0 / 市值 1500 亿）。"""
    row = {
        "code": "600519",
        "name": "核心资产",
        "price": 100.0,
        "avg_div_yield_3y": 4.0,
        "last_year_yield": 2.5,
        "consecutive_div_years": 4,
        "payout_ratio": 45.0,
        "pe_ttm": 20.0,
        "pb": 3.0,
        "roe": 20.0,
        "roe_avg_3y": 18.0,
        "roe_report_date": "2024-12-31",
        "ocf_to_np": 1.2,
        "market_cap": 1500e8,
        "data_ok": True,
    }
    row.update(over)
    return row


def test_tier_b_thresholds():
    assert hd.PE_MAX_B == 25.0
    assert hd.PB_MAX_B == 8.0
    assert hd.MIN_AVG_YIELD_3Y_B == 3.0
    assert hd.MIN_LAST_YIELD_B == 2.0
    assert hd.PAYOUT_MIN_B == 25.0
    assert hd.PAYOUT_MAX_B == 80.0
    assert hd.ROE_AVG_3Y_MIN_B == 12.0
    assert hd.ROE_LATEST_MIN_B == 12.0
    assert hd.OCF_NP_MIN_B == 0.6
    assert hd.MIN_MARKET_CAP_B == 1000e8


def test_tier_b_hit_when_tier_a_fails():
    """PE 20 / PB 3.0 / 市值 1500 亿：①档不满足，②档命中。"""
    row = _base_ok_b()
    assert hd._fail_reasons(row) != []  # ①档仍有缺失
    assert hd._evaluate_tiers(row) == ("B", None, [])
    item = hd._row_to_item(pd.Series(row))
    assert item["passed"] is True
    assert item["tier"] == "B"
    assert item["nearest_tier"] is None
    assert item["fail_reasons"] == []


def test_tier_a_takes_priority_and_sorts_first():
    """同时满足两档 → 记①档，且排序在②档之前。"""
    both = hd._row_to_item(
        pd.Series(
            _base_ok_b(pe_ttm=10.0, pb=1.0, avg_div_yield_3y=5.0, last_year_yield=4.0)
        )
    )
    assert both["tier"] == "A"
    only_b = hd._row_to_item(pd.Series(_base_ok_b(avg_div_yield_3y=6.0)))
    assert only_b["tier"] == "B"
    items = hd._sort_items([only_b, both])
    assert [it["tier"] for it in items] == ["A", "B"]


def test_tier_b_quality_and_scale_gates():
    # 近 3 年 ROE 均不足 12%
    assert hd._evaluate_tiers(_base_ok_b(roe_avg_3y=10.0, roe=16.0))[0] is None
    # 最新 ROE 不足 12%
    assert hd._evaluate_tiers(_base_ok_b(roe=10.0, roe_avg_3y=16.0))[0] is None
    # 市值不足 1000 亿
    assert hd._evaluate_tiers(_base_ok_b(market_cap=800e8))[0] is None
    # 支付率低于 25%
    assert hd._evaluate_tiers(_base_ok_b(payout_ratio=20.0))[0] is None
    # 近 3 年均息低于 3.0%
    assert hd._evaluate_tiers(_base_ok_b(avg_div_yield_3y=2.5))[0] is None
    # 现金流/净利低于 0.6（②档放宽线）
    assert hd._evaluate_tiers(_base_ok_b(ocf_to_np=0.5))[0] is None


def test_tier_b_nearest_label_when_both_fail():
    """PE 35：①档缺 3 项、②档只缺 PE → 标②档差距。"""
    tier, nearest, fails = hd._evaluate_tiers(_base_ok_b(pe_ttm=35.0))
    assert tier is None
    assert nearest == "B"
    assert fails == ["PE≤25"]


def test_apply_filters_accepts_either_tier():
    df = pd.DataFrame(
        [
            _base_ok(),  # ①档
            _base_ok_b(),  # ②档
            _base_ok_b(code="000009", roe_avg_3y=10.0, roe=11.0),  # 两档都不满足
        ]
    )
    out = hd._apply_filters(df)
    assert list(out["code"]) == ["601088", "600519"]


def test_prefilter_any_tier():
    # ①档前置：PE≤15 · PB≤1.5 · 市值≥200 亿
    assert hd._passes_prefilter_any(10.0, 1.0, 300e8) is True
    # ②档前置：PE≤25 · PB≤8 · 市值≥1000 亿
    assert hd._passes_prefilter_any(25.0, 3.0, 1500e8) is True
    # PE 20 / 市值 300 亿：落在②档估值内但市值不够 → 两档组合都不成立
    assert hd._passes_prefilter_any(20.0, 1.0, 300e8) is False
    # PE 40 / PB 9：直接出局
    assert hd._passes_prefilter_any(40.0, 1.0, 3000e8) is False
    assert hd._passes_prefilter_any(20.0, 9.0, 3000e8) is False


def test_prefilter_fail_labels():
    assert hd._prefilter_fail_labels(40.0, 1.0, 3000e8) == ["PE≤25"]
    assert hd._prefilter_fail_labels(20.0, 1.0, 150e8) == ["市值≥200亿"]
    assert hd._prefilter_fail_labels(20.0, 1.0, 300e8)[0].startswith("未达①档")


def test_spot_reject_carries_tier_fields(monkeypatch):
    """快筛未过门：条目带 tier/nearest_tier=None，前半段估值越界文案为②档口径。"""
    spot = pd.DataFrame(
        {
            "code": ["600020"],
            "name": ["PE过高"],
            "price": [12.0],
            "pe_ttm": [45.0],
            "pb": [1.0],
            "market_cap": [3000e8],
        }
    )
    monkeypatch.setattr(hd, "_fetch_spot", lambda: spot)
    out = hd.build_quick_spot_board(universe="large_cap")
    it = out["items"][0]
    assert it["passed"] is False
    assert it["tier"] is None and it["nearest_tier"] is None
    assert "PE≤25" in it["fail_reasons"]


def test_thresholds_expose_tier_b():
    th = hd._thresholds()
    assert th["tier_b_pe_max"] == 25.0
    assert th["tier_b_pb_max"] == 8.0
    assert th["tier_b_roe_avg_3y_min"] == 12.0
    assert th["tier_b_roe_latest_min"] == 12.0
    assert th["tier_b_market_cap_min_yi"] == 1000.0
    assert th["pe_max"] == 15.0  # ①档键名保持向后兼容


def test_screen_promotes_tier_b_into_deep_scan(monkeypatch):
    """★端到端不变量：②档票（PE 15~25）必须进深扫，否则新档位会被静默漏掉。"""
    spot = pd.DataFrame(
        {
            "code": ["600900", "600519", "600010"],
            "name": ["①档命中", "②档命中", "PE过高"],
            "price": [10.0, 100.0, 12.0],
            "pe_ttm": [8.0, 22.0, 45.0],
            "pb": [0.9, 3.2, 1.0],
            "market_cap": [900e8, 1500e8, 3000e8],
        }
    )
    deep_codes: list[str] = []

    def _metrics(code: str, **over):
        d = {
            "code": code,
            "avg_div_yield_3y": 4.0,
            "avg_div_yield_5y": 4.0,
            "last_year_yield": 2.5,
            "consecutive_div_years": 4,
            "last_year_div": 1.0,
            "payout_ratio": 45.0,
            "payout_soft": False,
            "roe": 18.0,
            "roe_avg_3y": 18.0,
            "roe_report_date": "2024-12-31",
            "ocf_to_np": 1.2,
            "data_ok": True,
            "data_note": "",
        }
        d.update(over)
        return d

    def _fake_calc(code, price):
        deep_codes.append(str(code))
        if str(code) == "600900":  # ①档口径
            return _metrics(str(code), avg_div_yield_3y=5.0, last_year_yield=3.5,
                            payout_ratio=55.0, roe=12.0, roe_avg_3y=11.0)
        return _metrics(str(code))  # ②档口径

    monkeypatch.setattr(hd, "_fetch_spot", lambda: spot)
    monkeypatch.setattr(hd, "_calc_div_metrics", _fake_calc)

    out = hd.screen_high_dividend_stocks(universe="large_cap")

    assert sorted(deep_codes) == ["600519", "600900"]
    assert out["deep_scanned"] == 2
    assert out["spot_rejected"] == 1
    assert out["matched"] == 2
    assert out["matched_a"] == 1
    assert out["matched_b"] == 1

    by_code = {it["code"]: it for it in out["items"]}
    assert by_code["600900"]["tier"] == "A"
    assert by_code["600519"]["tier"] == "B"
    assert by_code["600519"]["passed"] is True
    assert by_code["600010"]["passed"] is False
    # ①档排在②档之前
    assert [it["code"] for it in out["items"]][:2] == ["600900", "600519"]


# ── 第③档「银行特赦」（PE≤15 · PB≤1.0 · 均息≥3.5% · 支付率25~80% · 跳过现金流）──


def _base_ok_c(**over):
    """命中第③档的银行样例（PB 0.8 / 均息 3.6% / 支付率 30% / 现金流缺失）。"""
    row = {
        "code": "601939",
        "name": "建设银行",
        "price": 10.0,
        "avg_div_yield_3y": 3.6,
        "last_year_yield": 3.4,
        "consecutive_div_years": 5,
        "payout_ratio": 30.0,
        "pe_ttm": 6.5,
        "pb": 0.8,
        "roe": 10.5,
        "roe_avg_3y": 10.8,
        "roe_report_date": "2025-12-31",
        "ocf_to_np": None,
        "market_cap": 2500e8,
        "data_ok": True,
    }
    row.update(over)
    return row


def test_tier_c_hit_from_bank_sample():
    row = _base_ok_c()
    assert hd._evaluate_tiers(row) == ("C", None, [])
    item = hd._row_to_item(pd.Series(row))
    assert item["tier"] == "C"
    assert item["passed"] is True
    assert item["is_bank"] is True
    assert item["fail_reasons"] == []


def test_tier_c_nearest_label_for_bank():
    """银行 PE 20 超出③档（PE≤15）→ 标③档差距，不得标①②档。"""
    tier, nearest, fails = hd._evaluate_tiers(_base_ok_c(pe_ttm=20.0))
    assert tier is None
    assert nearest == "C"
    assert fails == ["PE≤15"]


def test_sort_orders_tier_a_b_then_c():
    items = hd._sort_items(
        [
            hd._row_to_item(pd.Series(_base_ok_c())),
            hd._row_to_item(pd.Series(_base_ok_b())),
            hd._row_to_item(pd.Series(_base_ok())),
        ]
    )
    assert [it["tier"] for it in items] == ["A", "B", "C"]


def test_screen_promotes_bank_into_deep_scan(monkeypatch):
    """★端到端不变量：银行票必须进深扫并命中③档（PB 0.8 在①档门内，不得被快筛漏掉）。"""
    spot = pd.DataFrame(
        {
            "code": ["601939", "600010"],
            "name": ["建设银行", "PE过高"],
            "price": [10.0, 12.0],
            "pe_ttm": [6.5, 45.0],
            "pb": [0.8, 1.0],
            "market_cap": [2500e8, 3000e8],
        }
    )
    deep_codes: list[str] = []

    def _fake_calc(code, price):
        deep_codes.append(str(code))
        return {
            "code": str(code),
            "avg_div_yield_3y": 3.6,
            "avg_div_yield_5y": 3.6,
            "last_year_yield": 3.4,
            "consecutive_div_years": 5,
            "last_year_div": 0.36,
            "payout_ratio": 30.0,
            "payout_soft": False,
            "roe": 10.5,
            "roe_avg_3y": 10.8,
            "roe_report_date": "2025-12-31",
            "ocf_to_np": -1.2,  # 银行为负（存款波动）仍命中③档
            "data_ok": True,
            "data_note": "",
        }

    monkeypatch.setattr(hd, "_fetch_spot", lambda: spot)
    monkeypatch.setattr(hd, "_calc_div_metrics", _fake_calc)

    out = hd.screen_high_dividend_stocks(universe="large_cap")

    assert deep_codes == ["601939"]
    assert out["matched"] == 1
    assert out["matched_a"] == 0
    assert out["matched_b"] == 0
    assert out["matched_c"] == 1
    assert out["items"][0]["tier"] == "C"



# ── ③档银行综合分（展示层排序，不影响命中判定与 composite）───────────────


def _bank_sample(**over):
    row = {
        "tier": "C",
        "passed": True,
        "is_bank": True,
        "name": "样本银行",
        "roe": 13.0,
        "roe_avg_3y": 13.0,
        "avg_div_yield_3y": 4.5,
        "last_year_yield": 4.5,
        "consecutive_div_years": 5,
        "payout_ratio": 30.0,
        "ocf_to_np": 1.0,
        "pe_ttm": 6.0,
        "pb": 0.6,
        "market_cap_yi": 2000.0,
    }
    row.update(over)
    return row


def test_bank_rank_score_and_position():
    strong = hd._bank_rank(_bank_sample(roe=15.4, roe_avg_3y=17.3, ocf_to_np=5.64))
    weak = hd._bank_rank(
        _bank_sample(roe=8.3, roe_avg_3y=8.6, avg_div_yield_3y=6.42,
                     last_year_yield=6.69, pe_ttm=4.0, pb=0.31)
    )
    assert strong is not None and weak is not None
    # ROE 权重最高 → 高 ROE 银行压过「低 PB 高息」的价值陷阱
    assert strong["score"] > weak["score"]
    assert strong["position"] == "底仓"
    assert weak["position"] == "观察仓"
    assert set(strong["sub"]) == {"profit", "dividend", "cashflow", "valuation", "liquidity"}


def test_bank_rank_missing_fields_renormalize():
    only_roe = hd._bank_rank(_bank_sample(
        roe=15.0, roe_avg_3y=15.0, avg_div_yield_3y=None, last_year_yield=None,
        consecutive_div_years=None, ocf_to_np=None, pe_ttm=None, pb=None,
        market_cap_yi=None,
    ))
    assert only_roe is not None
    # 只有盈利质量维可用 → 分数即该维归一值，权重重归一
    assert only_roe["sub"] == {"profit": 75.0}
    assert hd._bank_rank(_bank_sample(
        roe=None, roe_avg_3y=None, avg_div_yield_3y=None, last_year_yield=None,
        consecutive_div_years=None, ocf_to_np=None, pe_ttm=None, pb=None,
        market_cap_yi=None,
    )) is None


def test_apply_bank_rank_sorts_tier_c_and_no_mutation():
    c_strong = _bank_sample(name="强银行", roe=15.4, roe_avg_3y=17.3, ocf_to_np=5.64)
    c_weak = _bank_sample(name="弱银行", roe=8.3, roe_avg_3y=8.6)
    a_item = {"tier": "A", "passed": True, "avg_div_yield_3y": 5.0, "name": "①档"}
    plain = {"tier": None, "passed": False, "avg_div_yield_3y": 9.0, "name": "未命中"}
    before = dict(c_weak)
    out = hd._apply_bank_rank([c_weak, plain, c_strong, a_item])
    names = [it["name"] for it in out]
    assert names == ["①档", "强银行", "弱银行", "未命中"]
    assert out[1]["bank_rank"]["score"] > out[2]["bank_rank"]["score"]
    assert "bank_rank" not in out[0] and "bank_rank" not in out[3]
    # 不改写入参（缓存条目不被污染）
    assert "bank_rank" not in before


def test_slice_report_attaches_bank_rank_and_note():
    data = {
        "items": [_bank_sample(name="成都银行", roe=15.4, roe_avg_3y=17.3, ocf_to_np=5.64)],
        "notes": ["已有备注"],
        "count": 1,
    }
    out = hd._slice_report(data, 50)
    it = out["items"][0]
    assert it["bank_rank"]["position"] == "底仓"
    assert any("综合分" in n for n in out["notes"])
    # 幂等：二次调用不重复加备注
    out2 = hd._slice_report(out, 50)
    assert sum(1 for n in out2["notes"] if "综合分" in n) == 1


# ── ②档核心资产综合分（池内百分位 + 绝对质量分 + 趋势系数）──────────────


def _core_sample(**over):
    row = {
        "code": "600000", "symbol": "600000.SH", "name": "样本核心", "tier": "B",
        "passed": True, "pe_ttm": 15.0, "pb": 3.0, "avg_div_yield_3y": 4.5,
        "last_year_yield": 4.5, "consecutive_div_years": 5, "payout_ratio": 60.0,
        "roe": 20.0, "roe_avg_3y": 20.0, "ocf_to_np": 1.2, "market_cap_yi": 5000.0,
        "profit_yoy": 0.10,
        # 默认非强周期（「银行Ⅱ」不在 engine.STRONG_CYCLICAL_INDUSTRIES 内）：
        # 底仓/稳健增强闸门要求 industry 非强周期，缺省须给一个确定值。
        "industry": "银行Ⅱ",
    }
    row.update(over)
    return row


def test_trend_factor_ladder():
    assert hd._trend_factor(0.10, 1.0) == 1.0
    assert hd._trend_factor(0.02, 1.0) == 0.95
    assert hd._trend_factor(-0.10, 1.0) == 0.85
    assert hd._trend_factor(-0.20, 1.0) == 0.70
    assert hd._trend_factor(-0.50, 1.0) == 0.55
    # 现金流低于 0.5 / 0.8 再各扣 0.10 / 0.05
    assert hd._trend_factor(0.10, 0.4) == 0.90
    assert hd._trend_factor(0.10, 0.7) == 0.95
    # 最差档 0.55，再因现金流<0.5 扣 0.10 → 0.45
    assert hd._trend_factor(-0.90, 0.1) == pytest.approx(0.45)
    # 0.70 档 - 0.10 = 0.60
    assert hd._trend_factor(-0.20, 0.3) == pytest.approx(0.60)
    # 下限 0.40：0.55 - 0.10 - 0.05（两段现金流扣减不叠加，仅按最严一档）
    assert hd._trend_factor(-0.50, 0.3) == pytest.approx(0.45)
    # 利润同比缺失按中性 0.95
    assert hd._trend_factor(None, 1.0) == 0.95


def test_trend_factor_cyclical_penalty():
    """强周期行业额外折减 0.06（行业名精确匹配 engine.STRONG_CYCLICAL_INDUSTRIES）。"""
    # 「航运港口」在名单内（中远海控/唐山港）
    assert hd._trend_factor(0.10, 1.0, "航运港口") == pytest.approx(0.94)
    # 「普钢」在名单内（南钢股份）
    assert hd._trend_factor(0.10, 1.0, "普钢") == pytest.approx(0.94)
    # 「电力」不在名单内（申能股份/浙能电力不是强周期）
    assert hd._trend_factor(0.10, 1.0, "电力") == 1.0
    # 缺行业 / None / 空串 → 不加罚
    assert hd._trend_factor(0.10, 1.0, None) == 1.0
    assert hd._trend_factor(0.10, 1.0, "") == 1.0
    # 与现金流扣减叠加，仍受下限 0.40 约束
    assert hd._trend_factor(-0.50, 0.3, "航运港口") == pytest.approx(0.40)
    # 不在名单内的近似名不误伤（子串不生效 —— 名单是精确匹配）
    assert hd._trend_factor(0.10, 1.0, "港口") == 1.0
    assert hd._trend_factor(0.10, 1.0, "钢铁") == 1.0


def test_is_strong_cyclical_matches_engine_list():
    """周期判定唯一来源 engine.STRONG_CYCLICAL_INDUSTRIES，不得自建名单。"""
    from app.analysis.engine import STRONG_CYCLICAL_INDUSTRIES

    # 全名单：本地判定必须与 engine 完全一致（逐名双向校验，防自建名单漂移）
    assert len(STRONG_CYCLICAL_INDUSTRIES) == 28
    for ind in STRONG_CYCLICAL_INDUSTRIES:
        assert hd._is_strong_cyclical(ind) is True, ind

    # 库里真实存在的非周期行业名（申万三级精确名）
    for ind in ("保险Ⅱ", "白色家电", "电力", "计算机设备", "医药商业", "汽车零部件"):
        assert ind not in STRONG_CYCLICAL_INDUSTRIES
        assert hd._is_strong_cyclical(ind) is False

    # 近似名不得误伤（名单是精确匹配，不做子串）
    for ind in ("港口", "钢铁", "建材", "化工", "航运"):
        assert hd._is_strong_cyclical(ind) is False

    assert hd._is_strong_cyclical(None) is False
    assert hd._is_strong_cyclical(float("nan")) is False
    assert hd._is_strong_cyclical("") is False


def test_pct_rank_score_direction():
    vals = [10.0, 20.0, 30.0]
    hi = hd._pct_rank_score(vals)                 # 越高越好
    lo = hd._pct_rank_score(vals, higher_is_better=False)
    assert hi[2] > hi[1] > hi[0]
    assert lo[0] > lo[1] > lo[2]
    assert hi[0] + lo[0] == pytest.approx(100.0)
    # 缺值不参与排名、返回 None
    mixed = hd._pct_rank_score([10.0, None, 30.0])
    assert mixed[1] is None and mixed[0] is not None and mixed[2] is not None


def test_payout_health_score_peaks_at_ideal():
    assert hd._payout_health_score(50.0) == 100.0
    assert hd._payout_health_score(60.0) == 80.0
    assert hd._payout_health_score(30.0) == 60.0
    assert hd._payout_health_score(None) is None


def test_core_rank_trend_penalty_suppresses_value_trap():
    """高息但利润大幅下滑 → 趋势系数压缩，排到靠后档。"""
    healthy = _core_sample(code="600001", name="健康", profit_yoy=0.10)
    trap = _core_sample(code="600002", name="陷阱", avg_div_yield_3y=8.0,
                           last_year_yield=8.0, profit_yoy=-0.35, ocf_to_np=0.40)
    out = hd._apply_core_rank([healthy, trap])
    names = [it["name"] for it in out]
    assert names[0] == "健康"           # 高息陷阱被压到后面
    trap_rank = next(it["stock_rank"] for it in out if it["name"] == "陷阱")
    assert trap_rank["trend_coef"] == pytest.approx(0.45)  # -0.35→0.55 档，cf<0.5 再 -0.10
    assert trap_rank["position"] == "谨慎"


def test_core_rank_fields_and_renormalize():
    out = hd._apply_core_rank([_core_sample()])
    r = out[0]["stock_rank"]
    assert {"score", "raw_score", "pct_score", "abs_score", "trend_coef",
            "position", "sub"} <= set(r)
    assert r["score"] > 0
    assert out[0]["core_rank"] is r          # 兼容别名指向同一份
    # 全维缺失 → 不附加 stock_rank
    blank = _core_sample(code="600003", pe_ttm=None, pb=None, avg_div_yield_3y=None,
                            last_year_yield=None, consecutive_div_years=None,
                            payout_ratio=None, roe=None, roe_avg_3y=None,
                            ocf_to_np=None, market_cap_yi=None)
    out2 = hd._apply_core_rank([blank])
    assert out2[0].get("stock_rank") is None
    assert out2[0].get("core_rank") is None


def test_income_anchor_bypass_promotes_not_demotes():
    """收息底仓旁路：量化分低但分红+现金流强 → 升为底仓(收息)；
    已够底仓的保留「底仓」不被改写。

    ★2026-10-16 起旁路受资格闸门约束：强周期行业（如中国神华的「煤炭开采」）
    不得借旁路绕过考核 —— 否则它就是免检通道（铁律 18）。故此处改用非强周期
    样本验证「只升不降」，并另加用例验证强周期被拦。
    """
    # 非强周期样本：量化分低 → 应被旁路升到「底仓(收息)」
    low_score = _core_sample(
        code="601988", name="低分非周期性", industry="银行Ⅱ",
        roe=13.0, roe_avg_3y=13.5, ocf_to_np=1.196,
        avg_div_yield_3y=4.31, last_year_yield=3.98, market_cap_yi=10964.0,
        pe_ttm=20.31, pb=2.43, profit_yoy=-0.12,
    )
    midea = _core_sample(
        code="000333", name="美的集团", industry="白色家电",
        roe=22.0, roe_avg_3y=21.07, ocf_to_np=1.198,
        avg_div_yield_3y=4.23, market_cap_yi=6386.0, pe_ttm=14.39, pb=3.02,
        profit_yoy=0.09,
    )
    # 不满足旁路（现金流弱 / 市值小）
    weak = _core_sample(code="000568", name="泸州老窖", industry="白酒Ⅱ",
                        ocf_to_np=0.656,
                        avg_div_yield_3y=7.99, market_cap_yi=1034.0, profit_yoy=-0.25)
    out = {it["name"]: it["stock_rank"]
           for it in hd._apply_core_rank([low_score, midea, weak])}
    assert out["低分非周期性"]["income_anchor"] is True
    assert out["低分非周期性"]["position"] == "底仓(收息)"
    assert out["美的集团"].get("income_anchor") is True
    assert out["美的集团"]["position"] == "底仓"      # 打分已是底仓 → 不被降级
    assert out["泸州老窖"].get("income_anchor") is False


def test_cyclical_cannot_bypass_gate_via_income_anchor():
    """★强周期不得借「收息底仓」旁路绕过资格闸门（铁律 18 免检通道）。

    中国神华 = 煤炭开采（engine 强周期名单内）、分红 5 年、现金流 1.196 ——
    旁路条件全部满足，但闸门必须优先：定位落在「谨慎」，且 gate_reasons 留痕。
    """
    shenhua = _core_sample(
        code="601088", name="中国神华", industry="煤炭开采",
        roe=12.76, roe_avg_3y=13.89, ocf_to_np=1.196,
        avg_div_yield_3y=4.31, last_year_yield=3.98, market_cap_yi=10964.0,
        pe_ttm=20.31, pb=2.43, profit_yoy=-0.12,
    )
    out = hd._apply_core_rank([shenhua])[0]["stock_rank"]
    assert out["income_anchor"] is True          # 旁路条件本身是满足的
    assert out["position"] == "谨慎"              # 但闸门优先，不给底仓
    assert any("强周期" in r for r in out["gate_reasons"])


def test_slice_report_attaches_core_rank():
    data = {"items": [_core_sample()], "notes": [], "count": 1}
    out = hd._slice_report(data, 50)
    assert out["items"][0]["stock_rank"]["score"] > 0
    assert any("核心资产" in n and "综合分" in n for n in out["notes"])


def test_a_tier_scored_separately_from_b():
    """①档独立成池：池内百分位只跟①档自己比，且阈值刻度用 SCORE_ABS_A。"""
    a1 = _core_sample(code="600001", name="甲", tier="A", roe=10.0, roe_avg_3y=9.0,
                      avg_div_yield_3y=5.0, pe_ttm=12.0, pb=1.2, ocf_to_np=0.9,
                      market_cap_yi=300.0, profit_yoy=0.05)
    a2 = _core_sample(code="600002", name="乙", tier="A", roe=16.0, roe_avg_3y=15.0,
                      avg_div_yield_3y=6.5, pe_ttm=9.0, pb=0.9, ocf_to_np=1.4,
                      market_cap_yi=1200.0, profit_yoy=0.08)
    b1 = _core_sample(code="600003", name="丙", tier="B", roe=22.0, roe_avg_3y=20.0,
                      avg_div_yield_3y=4.0, pe_ttm=20.0, pb=4.0, ocf_to_np=1.2,
                      market_cap_yi=8000.0, profit_yoy=0.05)
    out = hd._apply_core_rank([a1, a2, b1])
    by_name = {it["name"]: it for it in out}
    assert by_name["乙"]["stock_rank"]["score"] > by_name["甲"]["stock_rank"]["score"]
    # ①档条目不能带 core_rank 别名，②档才能
    assert "core_rank" not in by_name["乙"] or by_name["乙"]["core_rank"] is None
    assert by_name["丙"]["core_rank"] is not None
    # ①档在前
    assert [it["tier"] for it in out] == ["A", "A", "B"]
    assert any("①档普通高股息" in n for n in hd._slice_report(
        {"items": [a1, a2, b1], "notes": [], "count": 3}, 50)["notes"])
