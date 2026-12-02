"""ROE 榜「伪股王」四判据过滤测试。"""

import pandas as pd
import pytest

from app.services import roe_quality as rq


def _good() -> dict:
    return {
        "deduct_ratio": 0.95,
        "deduct_profit": 9.5e8,
        "net_profit": 1.0e9,
        "roe_years_ok": 3,
        "roe_recent": [(2023, 18.0), (2024, 20.0), (2025, 22.0)],
        "ocf_np": 1.2,
        "debt_ratio": 45.0,
        "source": "test",
    }


def test_good_company_passes():
    ok, reasons = rq.evaluate_quality("贵州茅台", "白酒", _good())
    assert ok and reasons == []


def test_deduct_profit_filter():
    m = _good()
    m["deduct_profit"] = -1.0
    ok, reasons = rq.evaluate_quality("某公司", "半导体", m)
    assert not ok and any("扣非净利润" in r for r in reasons)

    m = _good()
    m["deduct_ratio"] = 0.5
    ok, reasons = rq.evaluate_quality("某公司", "半导体", m)
    assert not ok and any("80%" in r for r in reasons)


def test_consecutive_roe_filter():
    m = _good()
    m["roe_years_ok"] = 1  # 单期高 ROE，如迪哲医药
    ok, reasons = rq.evaluate_quality("迪哲医药", "化学制药", m)
    assert not ok and any("连续高ROE" in r for r in reasons)


def test_ocf_filter():
    m = _good()
    m["ocf_np"] = 0.3
    ok, reasons = rq.evaluate_quality("某公司", "贸易", m)
    assert not ok and any("现金流" in r for r in reasons)


def test_st_and_debt_filter():
    ok, reasons = rq.evaluate_quality("ST海钦", "物流", _good())
    assert not ok and any("ST" in r for r in reasons)

    m = _good()
    m["debt_ratio"] = 88.0
    ok, reasons = rq.evaluate_quality("某公司", "房地产", m)
    assert not ok and any("资产负债率" in r for r in reasons)


def test_finance_exempt_from_debt_filter():
    m = _good()
    m["debt_ratio"] = 92.0  # 银行天然高负债
    ok, reasons = rq.evaluate_quality("工商银行", "银行", m)
    assert ok and reasons == [], f"金融应豁免负债率，实际 {reasons}"
    assert rq.is_finance_industry("保险") and rq.is_finance_industry("证券")
    assert not rq.is_finance_industry("白酒")


def test_missing_data_is_excluded():
    # 字段缺失即放行（铁律），但 ROE 年限拿不到视为 0 年，仍会被连续 ROE 判据剔除
    ok, reasons = rq.evaluate_quality("某公司", "半导体", {})
    assert not ok and any("连续高ROE" in r for r in reasons), f"实际 {reasons}"

    # 单独验证：其他三项有值且达标时，仅某字段缺失不会误杀
    m = {**_good(), "ocf_np": None, "debt_ratio": None, "deduct_ratio": None}
    ok, reasons = rq.evaluate_quality("某公司", "半导体", m)
    assert ok and reasons == [], f"字段缺失应放行，实际 {reasons}"


def test_annual_roe_series_and_streak():
    fin = pd.DataFrame({
        "日期": ["2023-12-31", "2024-12-31", "2025-12-31", "2026-03-31", "2026-09-30"],
        "加权净资产收益率(%)": [16.0, 18.0, 21.0, 50.0, 115.0],
        "净资产收益率(%)": [15.0, 17.0, 20.0, 45.0, 100.0],
    })
    series = rq._annual_roe_series(fin)
    assert list(series.index) == [2023, 2024, 2025]
    assert series.iloc[-1] == 21.0

    metrics = {
        "deduct_ratio": 0.99, "deduct_profit": 1.0, "net_profit": 1.0,
        "ocf_np": 1.0, "debt_ratio": 40.0,
        "roe_years_ok": 0, "roe_recent": [],
    }
    streak = 0
    for _, value in series.iloc[::-1].items():
        if float(value) > rq.MIN_ROE:
            streak += 1
        else:
            break
    metrics["roe_years_ok"] = streak
    assert streak == 3
    ok, reasons = rq.evaluate_quality("某公司", "半导体", metrics)
    assert ok and reasons == []


def test_filter_roe_candidates(monkeypatch):
    metrics_map = {
        "600519": _good(),
        "688192": {**_good(), "roe_years_ok": 1},  # 伪股王：单期高 ROE
        "600030": {**_good(), "debt_ratio": 92.0},  # 券商金融豁免
    }
    monkeypatch.setattr(
        rq, "fetch_quality_metrics",
        lambda code, rd: metrics_map.get(code, _good()),
    )
    candidates = [
        {"code": "688192", "name": "迪哲医药", "industry": "化学制药", "raw_value": 115.0},
        {"code": "600519", "name": "贵州茅台", "industry": "白酒", "raw_value": 34.5},
        {"code": "600030", "name": "中信证券", "industry": "证券", "raw_value": 12.0},
    ]
    kept, summary = rq.filter_roe_candidates(candidates, "20260930", top_n=10)
    assert [it["code"] for it in kept] == ["600519", "600030"]
    assert summary["candidate_count"] == 3
    assert summary["kept_count"] == 2
    assert summary["excluded_count"] == 1
    assert "连续高ROE" in str(summary["reason_counts"])
