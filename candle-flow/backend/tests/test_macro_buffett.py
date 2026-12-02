from datetime import date

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base
from app.models.macro_buffett import MacroBuffett  # noqa: F401 - 注册到 Base.metadata
from app.services import macro_buffett as svc


@pytest.fixture()
def db_session():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    s = session()
    yield s
    s.close()


def test_package_thresholds():
    """阈值分档：<80 满仓、80~120（含端点）中性、>120 降仓；缺数据不猜。"""
    assert svc._package({"ratio_pct": 61.64})["signal"]["key"] == "heavy"
    assert svc._package({"ratio_pct": 79.99})["signal"]["key"] == "heavy"
    assert svc._package({"ratio_pct": 80.0})["signal"]["key"] == "neutral"
    assert svc._package({"ratio_pct": 100.0})["signal"]["key"] == "neutral"
    assert svc._package({"ratio_pct": 120.0})["signal"]["key"] == "neutral"
    assert svc._package({"ratio_pct": 120.01})["signal"]["key"] == "reduce"
    assert svc._package({})["signal"]["key"] == "unknown"
    assert svc._package({"ratio_pct": 61.64})["level"] == "低估"
    assert svc._package({"ratio_pct": 130.0})["level"] == "高估"


def test_package_empty_keeps_frontend_contract():
    """无数据时键位必须完整，且比率为空，避免前端 undefined.toFixed 崩溃。"""
    out = svc._package({})
    assert out["ratio_pct"] is None
    assert out["market_cap_yi"] is None
    assert out["market_breakdown_yi"] == {"sh": None, "sz": None, "bj": None}
    assert out["market_coverage"]["complete"] is False
    assert out["market_coverage"]["fetched"] == 0
    assert out["gdp_ttm_yi"] is None
    assert out["market_date"] == ""
    assert out["gdp_period"] == ""
    assert out["signal"]["key"] == "unknown"
    assert "不构成投资建议" in out["note"]


def test_market_date_uses_shanghai_and_weekend_fallback(monkeypatch):
    """周六取数时回退周五，且日期来自 A 股时区。"""
    from app.services import akshare_client

    monkeypatch.setattr(akshare_client, "trading_today", lambda: date(2026, 12, 5))
    assert svc._market_date() == "2026-12-04"


def test_fetch_gdp_ttm_from_quarterly_cumulative(monkeypatch):
    """季度累计值拆单季后取最近 4 季 TTM。"""
    import akshare as ak
    import pandas as pd

    df = pd.DataFrame([
        {"季度": "2026年第1-3季度", "国内生产总值-绝对值": 1071071.2},
        {"季度": "2026年第1-2季度", "国内生产总值-绝对值": 695704.0},
        {"季度": "2026年第1季度", "国内生产总值-绝对值": 334192.9},
        {"季度": "2025年第1-4季度", "国内生产总值-绝对值": 1401879.2},
        {"季度": "2025年第1-3季度", "国内生产总值-绝对值": 1013967.9},
    ])
    monkeypatch.setattr(ak, "macro_china_gdp", lambda: df)

    ttm, period = svc._fetch_gdp_ttm()
    assert ttm == pytest.approx(1458982.5, rel=1e-6)
    assert period == "2025Q4~2026Q3"


def test_fetch_market_cap_unifies_units_and_includes_bse(monkeypatch):
    """上交所亿元 + 深交所元÷1e8 + 北交所亿元 → 沪深北合计。

    深交所接口必须显式收到最新交易日，防止默认值回退到 2024 年旧快照。
    """
    import akshare as ak
    import pandas as pd

    sse = pd.DataFrame([{"项目": "总市值", "股票": 644599.76}])
    szse = pd.DataFrame([{"证券类别": "股票", "总市值": 3.695225e13}])
    monkeypatch.setattr(svc, "_market_date", lambda: "2026-12-02")
    monkeypatch.setattr(ak, "stock_sse_summary", lambda: sse)

    def _szse(*, date):
        assert date == "20261202"
        return szse

    monkeypatch.setattr(ak, "stock_szse_summary", _szse)
    monkeypatch.setattr(svc, "_fetch_bse_market_cap", lambda: (7671.23, "test-bse-source"))

    out = svc._fetch_market_cap()
    assert out["market_cap_yi"] == pytest.approx(1021793.5, rel=1e-6)
    assert out["market_breakdown_yi"] == {"sh": 644599.8, "sz": 369522.5, "bj": 7671.2}
    assert out["market_cap_sources"]["bj"] == "test-bse-source"
    assert out["market_date"] == "2026-12-02"
    assert svc._market_coverage(out["market_breakdown_yi"])["complete"] is True


def test_fetch_computes_ratio(monkeypatch):
    monkeypatch.setattr(svc, "_fetch_market_cap", lambda: {
        "market_cap_yi": 907327.8,
        "market_breakdown_yi": {"sh": 640951.2, "sz": 258376.6, "bj": 8000.0},
        "market_cap_sources": {"sh": "sse", "sz": "szse", "bj": "bse"},
        "market_date": "2026-12-02",
    })
    monkeypatch.setattr(svc, "_fetch_gdp_ttm", lambda: (1458982.5, "2025Q4~2026Q3"))

    item = svc._fetch()
    assert item["ratio_pct"] == pytest.approx(62.19, abs=0.01)
    assert item["market_date"] == "2026-12-02"
    assert item["gdp_period"] == "2025Q4~2026Q3"
    assert svc._package(item)["market_coverage"]["complete"] is True


def test_parse_tencent_bse_quotes_uses_total_market_cap_field():
    """腾讯字段 45 是总市值（亿元），不能误取 44 的流通市值。"""
    fields = [""] * 46
    fields[0], fields[2], fields[3] = "62", "920839", "22.25"
    fields[44], fields[45] = "14.51", "26.30"
    text = 'v_bj920839="' + "~".join(fields) + '";'
    assert svc._parse_tencent_bse_quotes(text) == {"920839": 26.30}


def test_package_rejects_legacy_two_exchange_snapshot():
    """旧版只有沪深合计的快照不得继续冒充全市场比值。"""
    out = svc._package({
        "market_cap_yi": 899327.8,
        "ratio_pct": 61.64,
        "market_breakdown_yi": {"sh": 640951.2, "sz": 258376.6},
    })
    assert out["ratio_pct"] is None
    assert out["signal"]["key"] == "unknown"
    assert out["market_coverage"]["missing"] == ["北交所"]


def test_get_buffett_falls_back_to_db(db_session, monkeypatch):
    """外部源失败时降级到 DB 快照，不猜值。"""
    from datetime import datetime

    from app.models.macro_buffett import MacroBuffett

    svc.clear_cache()
    db_session.add(MacroBuffett(
        id=1, market_cap_yi=900000.0, gdp_ttm_yi=1500000.0, ratio_pct=60.0,
        market_breakdown_json='{"sh": 640000.0, "sz": 252000.0, "bj": 8000.0}',
        market_date="2026-11-30", gdp_period="2025Q3~2026Q2",
        updated_at=datetime.now(),
    ))
    db_session.commit()

    def _boom():
        raise RuntimeError("source down")

    monkeypatch.setattr(svc, "_fetch", _boom)
    out = svc.get_buffett(db=db_session, now=2e9)  # 远超 TTL，强制走抓取分支
    assert out["ratio_pct"] == 60.0
    assert out["signal"]["key"] == "heavy"
    assert out["gdp_period"] == "2025Q3~2026Q2"
    svc.clear_cache()


def test_get_buffett_without_any_snapshot_returns_unknown(db_session, monkeypatch):
    """DB 无快照且外部源失败时返回完整空壳，不猜值。"""
    svc.clear_cache()

    def _boom():
        raise RuntimeError("source down")

    monkeypatch.setattr(svc, "_fetch", _boom)
    out = svc.get_buffett(db=db_session, now=2e9)
    assert out["ratio_pct"] is None
    assert out["market_cap_yi"] is None
    assert out["gdp_ttm_yi"] is None
    assert out["signal"]["key"] == "unknown"
    svc.clear_cache()
