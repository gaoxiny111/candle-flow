"""ETF 指数估值（「我的关注」指数估值列）单测 —— 不打网络。"""

from __future__ import annotations

from app.services.index_valuation import (
    COMMODITY_TAG,
    classify_pe_percentile,
    get_index_valuations,
    resolve_index_code,
)


def test_resolve_explicit_etf_codes():
    assert resolve_index_code("510330.SH", "沪深300ETF华夏") == "SH000300"
    assert resolve_index_code("510500.SH", "") == "SH000905"
    assert resolve_index_code("513010.SH", "恒生科技ETF易方达") == "HKHSTECH"
    assert resolve_index_code("513300.SH", "纳斯达克ETF华夏") == "NDX"


def test_resolve_by_name_when_code_unknown():
    # 未在显式表里的代码，靠简称兜底；长词优先，避免「恒生科技」被「恒生」截胡
    assert resolve_index_code("510999.SH", "恒生科技指数ETF") == "HKHSTECH"
    assert resolve_index_code("510998.SH", "恒生指数ETF") == "HKHSI"
    assert resolve_index_code("510997.SH", "沪深300价值ETF") == "SH000300"


def test_commodity_has_no_pe():
    # 商品类（黄金/白银/豆粕…）没有盈利口径，返回特殊标记而不是硬凑指数
    assert resolve_index_code("518850.SH", "黄金ETF华夏") == COMMODITY_TAG
    assert resolve_index_code("159980.SZ", "有色期货ETF") is None


def test_unknown_etf_returns_none():
    assert resolve_index_code("512880.SH", "证券ETF") is None


def test_classify_bands():
    assert classify_pe_percentile(9.0)[0] == "低估"
    assert classify_pe_percentile(29.9)[0] == "低估"
    assert classify_pe_percentile(30)[0] == "合理"
    assert classify_pe_percentile(69.9)[0] == "合理"
    # 边界 70 归偏高、85 仍偏高（>85 才是高估），与用户口径表一致
    assert classify_pe_percentile(70)[0] == "偏高"
    assert classify_pe_percentile(85)[0] == "偏高"
    assert classify_pe_percentile(85.1)[0] == "高估"
    assert classify_pe_percentile(None) is None


def test_advice_texts():
    assert "1.5~2" in classify_pe_percentile(10)[2]
    assert "正常定投" in classify_pe_percentile(50)[2]
    assert "减半" in classify_pe_percentile(80)[2]
    assert "止盈" in classify_pe_percentile(95)[2]


def test_commodity_and_unknown_are_not_pending():
    out = get_index_valuations(
        [("518850.SH", "黄金ETF华夏"), ("512880.SH", "证券ETF")],
        db=None,
        now=0.0,
    )
    assert out["518850.SH"]["index_level"] is None
    assert out["518850.SH"]["index_valuation_pending"] is False
    assert "商品" in (out["518850.SH"]["index_note"] or "")
    assert out["512880.SH"]["index_level"] is None
    assert out["512880.SH"]["index_valuation_pending"] is False


def test_fetch_merges_into_symbols(monkeypatch):
    def _fake_detail(code):
        return {
            "index_code": code,
            "name": "沪深300",
            "pe": 12.8,
            "pb": 1.36,
            "pe_percentile": 51.6,
            "pb_percentile": 27.0,
            "eva_type": "mid",
            "trade_date": "10-27",
        }

    monkeypatch.setattr("app.services.index_valuation._fetch_detail", _fake_detail)
    monkeypatch.setattr("app.services.index_valuation._load_from_db", lambda db, codes: {})
    out = get_index_valuations([("510330.SH", "沪深300ETF华夏")], db=None, now=1e12)
    row = out["510330.SH"]
    assert row["index_name"] == "沪深300"
    assert row["index_pe_percentile"] == 51.6
    assert row["index_level"] == "合理"
    assert row["index_advice"] == "按基准金额正常定投"


def test_fetch_failure_marks_pending(monkeypatch):
    monkeypatch.setattr("app.services.index_valuation._fetch_detail", lambda code: None)
    monkeypatch.setattr("app.services.index_valuation._load_from_db", lambda db, codes: {})
    out = get_index_valuations([("510500.SH", "中证500ETF南方")], db=None, now=1e12)
    row = out["510500.SH"]
    assert row["index_level"] is None
    assert row["index_valuation_pending"] is True
    assert row["index_code"] == "SH000905"
