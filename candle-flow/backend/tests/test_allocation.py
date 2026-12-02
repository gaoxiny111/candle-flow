"""资产配置 / 动态平衡：归类、导入解析、阈值边界、金额与信号。"""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.deps import get_optional_user
from app.database import Base, get_db
from app.main import app
from app.models.allocation import AllocationSnapshot
from app.services import allocation as svc
from app.services.allocation_data import guess_holding, parse_import_text
from app.services.allocation_ocr import parse_ocr_tokens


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


@pytest.fixture()
def client(db_session):
    def _get_db():
        yield db_session

    app.dependency_overrides[get_db] = _get_db
    app.dependency_overrides[get_optional_user] = lambda: None
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


def _hold(sym, cls, qty, price, cost=None, itype="stock_a", manual=None):
    return {
        "symbol": sym, "name": sym, "instrument_type": itype, "asset_class": cls,
        "quantity": qty, "cost_price": cost if cost is not None else price,
        "current_price": price, "manual_market_value": manual,
    }


# ------------------------------------------------------------ 归类 / 导入


def test_guess_holding_rules():
    assert guess_holding("900948", "伊泰B股")["instrument_type"] == "stock_b"
    assert guess_holding("200011", "万科B")["instrument_type"] == "stock_b"
    assert guess_holding("510300", "沪深300ETF")["asset_class"] == "core"
    assert guess_holding("512480", "半导体ETF")["asset_class"] == "satellite"
    assert guess_holding("518880", "黄金ETF")["asset_class"] == "gold"
    assert guess_holding("511010", "国债ETF")["asset_class"] == "bond"
    assert guess_holding("300750", "宁德时代")["asset_class"] == "satellite"
    assert guess_holding("600519", "贵州茅台")["asset_class"] == "core"
    assert guess_holding("110022", "易方达消费行业", "场外基金")["instrument_type"] == "fund_otc"
    # 手工指定优先于猜测
    assert guess_holding("600519", "贵州茅台", "股票", "卫星进攻")["asset_class"] == "satellite"


def test_parse_import_header_and_positional():
    text = (
        "代码,名称,数量,成本价,类型,大类\n"
        "600519,贵州茅台,100,1600,股票,核心底仓\n"
        "900948,伊泰B股,1000,1.2,B股\n"
        "000001,华夏成长混合,5000,1.1,场外基金,卫星进攻\n"
    )
    rows = parse_import_text(text)["rows"]
    assert len(rows) == 3
    assert rows[0]["asset_class"] == "core"
    assert rows[1]["instrument_type"] == "stock_b"
    assert rows[2]["instrument_type"] == "fund_otc"

    positional = parse_import_text("510300 沪深300ETF 10000 4.0 ETF 核心底仓")
    assert positional["rows"][0]["asset_class"] == "core"
    assert parse_import_text("")["rows"] == []


# ------------------------------------------------------------ 平衡计算


def test_threshold_strictly_greater(db_session):
    cfg = svc.get_config(db_session, "u1")
    cfg.deviation_threshold = 5.0
    # 目标 core 47.5%，总资产 10000；core=5250 -> 52.5%，偏离 +5.0pp，恰好不触发
    svc.bulk_replace(db_session, "u1", [
        _hold("510300", "core", 1, 5250, itype="etf"),
        _hold("511010", "bond", 1, 1750, itype="etf"),
        _hold("512480", "satellite", 1, 2250, itype="etf"),
        _hold("518880", "gold", 1, 750, itype="etf"),
    ])
    result = svc.calculate(db_session, "u1", do_refresh=False, persist=False)
    core = next(c for c in result["classes"] if c["asset_class"] == "core")
    assert core["deviation_pp"] == pytest.approx(5.0)
    assert core["status"] == "watch"  # 越界(>50)但未超过阈值
    assert result["triggered_count"] == 0

    svc.update_holding(db_session, "u1", 1, {"current_price": 5300})
    result2 = svc.calculate(db_session, "u1", do_refresh=False, persist=False)
    core2 = next(c for c in result2["classes"] if c["asset_class"] == "core")
    assert core2["deviation_pp"] > 5.0
    assert core2["status"] == "alert"
    assert core2["action"] == "sell"
    assert core2["amount"] == pytest.approx(core2["deviation_pp"] / 100 * result2["total_value"], abs=0.01)


def test_suggestions_sell_profit_first_and_buy_weights(db_session):
    svc.bulk_replace(db_session, "u2", [
        _hold("600519", "core", 10, 100, cost=50),     # 浮盈 100%
        _hold("601318", "core", 100, 100, cost=200),   # 浮亏 -50%
        _hold("510300", "satellite", 100, 10),
    ])
    result = svc.calculate(db_session, "u2", do_refresh=False, persist=False)
    core = next(c for c in result["classes"] if c["asset_class"] == "core")
    assert core["suggestions"], "core 超配应给出建议"
    assert core["suggestions"][0]["symbol"] == "600519"
    assert "止盈" in core["suggestions"][0]["reason"]

    satellite = next(c for c in result["classes"] if c["asset_class"] == "satellite")
    if satellite["action"] == "buy" and satellite["suggestions"]:
        assert satellite["suggestions"][0]["symbol"] == "510300"


def test_manual_market_value_takes_precedence(db_session):
    svc.bulk_replace(db_session, "u3", [
        _hold("110022", "core", 1000, 0, itype="fund_otc", manual=6000),
        _hold("518880", "gold", 10, 10, itype="gold"),
    ])
    result = svc.calculate(db_session, "u3", do_refresh=False, persist=False)
    assert result["total_value"] == pytest.approx(6100)
    core = next(c for c in result["classes"] if c["asset_class"] == "core")
    assert core["value"] == pytest.approx(6000)


def test_signal_upsert_and_resolve(db_session):
    svc.bulk_replace(db_session, "u4", [
        _hold("600519", "core", 1, 7000),
        _hold("511010", "bond", 1, 1000),
        _hold("512480", "satellite", 1, 2000),
    ])
    first = svc.calculate(db_session, "u4", do_refresh=False)
    assert first["triggered_count"] >= 1
    assert len(svc.list_signals(db_session, "u4", status="open")) == first["triggered_count"]

    # 第二次同向触发 -> 更新而非重复插入
    svc.calculate(db_session, "u4", do_refresh=False)
    assert len(svc.list_signals(db_session, "u4", status="open")) == first["triggered_count"]

    # 恢复均衡 -> 旧信号 resolved
    svc.bulk_replace(db_session, "u4", [
        _hold("510300", "core", 1, 4750, itype="etf"),
        _hold("511010", "bond", 1, 1750, itype="etf"),
        _hold("512480", "satellite", 1, 2250, itype="etf"),
        _hold("518880", "gold", 1, 750, itype="etf"),
    ])
    third = svc.calculate(db_session, "u4", do_refresh=False)
    assert third["triggered_count"] == 0
    assert svc.list_signals(db_session, "u4", status="open") == []
    assert svc.list_signals(db_session, "u4", status="resolved")


# ---------------------------------------------------------------- API


def test_api_flow(client):
    r = client.get("/api/v1/allocation/options")
    assert r.status_code == 200 and r.json()["code"] == 200
    assert len(r.json()["data"]["classes"]) == 4

    r = client.post("/api/v1/allocation/holdings/import", json={"text": "600519 贵州茅台 100 1600 股票 核心底仓"})
    assert r.status_code == 200 and r.json()["data"]["rows"][0]["asset_class"] == "core"

    rows = r.json()["data"]["rows"]
    rows[0]["current_price"] = 1600  # 导入预览不含现价，实际由「刷新行情」补齐
    r = client.post("/api/v1/allocation/holdings/bulk", json={"holdings": rows})
    assert r.status_code == 200 and len(r.json()["data"]) == 1

    r = client.get("/api/v1/allocation/holdings")
    assert len(r.json()["data"]) == 1

    r = client.post("/api/v1/allocation/calculate", json={"refresh": False})
    assert r.status_code == 200
    assert r.json()["data"]["total_value"] == pytest.approx(160000)

    r = client.get("/api/v1/allocation/latest")
    assert r.json()["data"]["from_snapshot"] is True

    r = client.get("/api/v1/allocation/signals")
    assert r.status_code == 200


# -------------------------------------------------------------- 当日盈亏


def _hold_daily(sym, cls, qty, cur, prev, itype="stock_a", prev_date="2026-11-25", manual=None):
    row = _hold(sym, cls, qty, cur, itype=itype, manual=manual)
    row["prev_price"] = prev
    row["prev_price_date"] = prev_date
    return row


def test_daily_pnl_per_holding_and_summary(db_session):
    svc.bulk_replace(db_session, "u5", [
        _hold_daily("600519", "core", 100, 1500, 1480),                    # +2000
        _hold_daily("900948", "core", 1000, 1.25, 1.20, itype="stock_b"),  # +50
        _hold_daily("110022", "satellite", 1000, 3.2, 3.0, itype="fund_otc"),  # +200
        _hold("518880", "gold", 10, 10, itype="gold"),                     # 无基准 -> 不参与
    ])
    rows = {h["symbol"]: h for h in svc.list_holdings(db_session, "u5")}
    assert rows["600519"]["daily_pnl"] == pytest.approx(2000)
    assert rows["600519"]["daily_pct"] == pytest.approx(20 / 1480 * 100, abs=1e-4)
    assert rows["600519"]["daily_basis"] == "2026-11-25 收盘"
    assert rows["110022"]["daily_basis"] == "2026-11-25 净值"
    assert rows["518880"]["daily_pnl"] is None
    assert "无基准价" in rows["518880"]["daily_basis"]

    result = svc.calculate(db_session, "u5", do_refresh=False, persist=False)
    base = 100 * 1480 + 1000 * 1.2 + 1000 * 3.0
    assert result["total_daily_pnl"] == pytest.approx(2250)
    assert result["total_daily_pct"] == pytest.approx(2250 / base * 100, abs=1e-4)
    assert result["daily_covered"] == 3
    assert result["daily_count"] == 4
    core = next(c for c in result["classes"] if c["asset_class"] == "core")
    assert core["daily_pnl"] == pytest.approx(2050)
    gold = next(c for c in result["classes"] if c["asset_class"] == "gold")
    assert gold["daily_pnl"] == 0 and gold["daily_covered"] == 0


def test_daily_pnl_negative_and_zero_quantity(db_session):
    svc.bulk_replace(db_session, "u6", [
        _hold_daily("600519", "core", 100, 1400, 1500, prev_date=""),  # -10000
        _hold_daily("510300", "core", 0, 4.0, 3.9, itype="etf"),       # 无数量 -> 不参与
    ])
    rows = svc.list_holdings(db_session, "u6")
    assert rows[0]["daily_pnl"] == pytest.approx(-10000)
    assert rows[0]["daily_pct"] == pytest.approx(-100 / 15, abs=1e-4)
    assert rows[0]["daily_basis"] == "上一交易日收盘"
    assert rows[1]["daily_pnl"] is None
    result = svc.calculate(db_session, "u6", do_refresh=False, persist=False)
    assert result["total_daily_pnl"] == pytest.approx(-10000)
    assert result["total_daily_pct"] < 0


def test_refresh_persists_prev_price_and_keeps_last_when_missing(db_session, monkeypatch):
    svc.bulk_replace(db_session, "u7", [_hold_daily("600519", "core", 100, 1500, 1480)])
    calls = {"n": 0}

    def _fake(symbol, itype, name=""):
        calls["n"] += 1
        if calls["n"] == 1:
            return {"price": 1510.0, "prev_price": 1490.0, "prev_price_date": "2026-11-26",
                    "price_source": "test"}
        return {"price": 1520.0, "prev_price": 0.0, "price_source": "test"}

    monkeypatch.setattr(svc, "resolve_quote", _fake)
    svc.refresh_prices(db_session, "u7")
    row = svc.list_holdings(db_session, "u7")[0]
    assert row["current_price"] == 1510 and row["prev_price"] == 1490
    assert row["daily_pnl"] == pytest.approx(2000)

    svc.refresh_prices(db_session, "u7")
    row2 = svc.list_holdings(db_session, "u7")[0]
    assert row2["current_price"] == 1520
    assert row2["prev_price"] == 1490, "取价源没给基准时不应把上次基准清零"
    assert row2["daily_pnl"] == pytest.approx(3000)


def test_fund_estimate_used_when_nav_not_yet_disclosed(db_session):
    """当日净值未披露时，当日盈亏用盘中估值相对最新净值；披露后自动切回净值之差。"""
    from datetime import datetime

    from app.models.allocation import AssetHolding

    today = datetime.now().strftime("%Y-%m-%d")
    svc.bulk_replace(db_session, "u10", [
        _hold_daily("160119", "core", 76645.3, 1.6959, 1.7042, itype="fund_otc", prev_date="2026-11-26"),
    ])
    db_session.query(AssetHolding).filter(AssetHolding.symbol == "160119").update(
        {"estimate_price": 1.8221, "estimate_date": today, "price_date": "2026-11-26"}
    )
    db_session.commit()

    row = svc.list_holdings(db_session, "u10")[0]
    est_pct = (1.8221 - 1.6959) / 1.6959 * 100
    assert row["daily_pct"] == pytest.approx(est_pct, abs=1e-4)
    assert row["daily_pnl"] == pytest.approx((1.8221 - 1.6959) * 76645.3, abs=0.5)
    assert "盘中估值" in row["daily_basis"]
    # 市值仍按已披露净值，不受估值影响
    assert row["market_value"] == pytest.approx(76645.3 * 1.6959)

    result = svc.calculate(db_session, "u10", do_refresh=False, persist=False)
    core = next(c for c in result["classes"] if c["asset_class"] == "core")
    assert core["daily_pnl"] == pytest.approx((1.8221 - 1.6959) * 76645.3, abs=0.5)
    assert core["daily_pct"] == pytest.approx(est_pct, abs=1e-4)


def test_fund_estimate_ignored_when_stale_or_nav_fresh(db_session):
    """估值日期不是今天、或当日净值已披露：不用估值，走净值之差。"""
    from app.models.allocation import AssetHolding

    svc.bulk_replace(db_session, "u11", [
        _hold_daily("013308", "satellite", 1000, 0.8167, 0.8066, itype="fund_otc", prev_date="2026-11-26"),
    ])
    # 估值是昨天的 -> 忽略
    db_session.query(AssetHolding).filter(AssetHolding.symbol == "013308").update(
        {"estimate_price": 0.9, "estimate_date": "2026-11-26", "price_date": "2026-11-26"}
    )
    db_session.commit()
    row = svc.list_holdings(db_session, "u11")[0]
    assert row["daily_pnl"] == pytest.approx((0.8167 - 0.8066) * 1000)
    assert "盘中估值" not in row["daily_basis"]

    # 净值是今天的 -> 忽略估值，用净值之差
    from datetime import datetime

    today = datetime.now().strftime("%Y-%m-%d")
    db_session.query(AssetHolding).filter(AssetHolding.symbol == "013308").update(
        {"estimate_price": 0.9, "estimate_date": today, "price_date": today}
    )
    db_session.commit()
    row = svc.list_holdings(db_session, "u11")[0]
    assert row["daily_pnl"] == pytest.approx((0.8167 - 0.8066) * 1000)
    assert "盘中估值" not in row["daily_basis"]


def test_fund_estimate_from_tracking_etf(monkeypatch):
    """天天基金已下架官方估值：联接基金用跟踪 ETF 涨跌估算；纳指 QDII 亦估算（实时无成交回退日线）。"""
    from datetime import datetime

    from app.services import allocation_data as data_svc

    today = datetime.now().strftime("%Y-%m-%d")
    monkeypatch.setattr(data_svc, "fetch_fund_nav", lambda c: {
        "nav": 1.6959, "nav_date": "2026-11-26", "prev_nav": 1.7041,
        "prev_nav_date": "2026-11-25", "name": "南方中证500ETF联接(LOF)A",
        "source": "fund_eastmoney_lsjz", "estimate": None, "estimate_time": None,
    })

    def _fake_spot(sym):
        if sym == "510500.SH":
            return {"price": 6.20, "prev_price": 5.80, "volume": 1000000,
                    "price_source": "t", "price_date": today, "prev_price_date": "", "name": ""}
        return None

    monkeypatch.setattr(data_svc, "_quote_from_spot", _fake_spot)
    q = data_svc.resolve_quote("160119", "fund_otc", "南方中证500ETF联接A")
    assert q["estimate_price"] == pytest.approx(1.6959 * (6.20 / 5.80))
    assert q["estimate_date"] == today
    assert q["price"] == pytest.approx(1.6959)  # 市值仍按净值

    # 纳指 QDII：用场内纳指 ETF（513100）估算；实时源无成交时回退最近交易日日线涨跌
    def _fake_spot_qdii(sym):
        if sym == "513100.SH":
            # QDII ETF 实时源常见状态：现价=昨收、volume=0
            return {"price": 2.176, "prev_price": 2.176, "volume": 0,
                    "price_source": "tencent", "price_date": today,
                    "prev_price_date": "", "name": ""}
        return None

    def _fake_daily_qdii(sym):
        if sym == "513100.SH":
            return {"price": 2.176, "prev_price": 2.162, "price_source": "daily_close",
                    "price_date": "2026-12-01", "prev_price_date": "2026-11-30", "name": ""}
        return None

    monkeypatch.setattr(data_svc, "_quote_from_spot", _fake_spot_qdii)
    monkeypatch.setattr(data_svc, "_quote_from_daily", _fake_daily_qdii)
    q2 = data_svc.resolve_quote("021000", "fund_otc", "南方纳斯达克100指数发起(QDII)I")
    assert q2["estimate_price"] == pytest.approx(1.6959 * (2.176 / 2.162))
    assert q2["estimate_date"] == today
    assert q2["price"] == pytest.approx(1.6959)  # 市值仍按已披露净值


def test_old_snapshot_gets_daily_fields(db_session):
    svc.bulk_replace(db_session, "u8", [_hold_daily("600519", "core", 100, 1500, 1480)])
    result = svc.calculate(db_session, "u8", do_refresh=False, persist=True)
    snap = db_session.query(AllocationSnapshot).first()
    import json
    payload = json.loads(snap.payload)
    payload.pop("total_daily_pnl")
    for c in payload["classes"]:
        c.pop("daily_pnl", None)
    snap.payload = json.dumps(payload)
    db_session.commit()
    latest = svc.get_latest(db_session, "u8")
    assert latest["from_snapshot"] is True
    assert latest["total_daily_pnl"] == pytest.approx(2000)
    assert next(c for c in latest["classes"] if c["asset_class"] == "core")["daily_pnl"] == pytest.approx(2000)


# -------------------------------------------------------------- 图片 OCR 解析


def _ocr_item(x, y, text, score=0.95):
    return ([[x, y], [x + 40, y], [x + 40, y + 16], [x, y + 16]], text, score)


def test_ocr_table_layout_maps_columns():
    """带表头的表格截图：按列坐标取值，不与下一行错位。"""
    result = [
        _ocr_item(20, 10, "代码"), _ocr_item(120, 10, "名称"), _ocr_item(260, 10, "类型"),
        _ocr_item(360, 10, "大类"), _ocr_item(460, 10, "数量/份额"),
        _ocr_item(560, 10, "成本价"), _ocr_item(660, 10, "现价"),
        _ocr_item(20, 40, "601088.SH"), _ocr_item(120, 40, "中国神华"),
        _ocr_item(260, 40, "A股股票"), _ocr_item(360, 40, "核心底仓"),
        _ocr_item(460, 40, "2000"), _ocr_item(560, 40, "42.333"), _ocr_item(660, 40, "53"),
        _ocr_item(20, 70, "000051"), _ocr_item(120, 70, "华夏沪深300ETF联接A"),
        _ocr_item(260, 70, "场外基金"), _ocr_item(360, 70, "核心底仓"),
        _ocr_item(460, 70, "145319.45"), _ocr_item(560, 70, "1.7586"), _ocr_item(660, 70, "1.5096"),
    ]
    data = parse_ocr_tokens(result)
    assert len(data["rows"]) == 2
    a, b = data["rows"]
    assert a["symbol"] == "601088.SH" and a["name"] == "中国神华"
    assert a["quantity"] == pytest.approx(2000)
    assert a["cost_price"] == pytest.approx(42.333)
    assert a["current_price"] == pytest.approx(53)
    assert b["symbol"] == "000051" and b["instrument_type"] == "fund_otc"
    assert b["quantity"] == pytest.approx(145319.45)  # 不能被第一行的 2000 污染
    assert b["cost_price"] == pytest.approx(1.7586)


def test_ocr_card_layout_uses_labels():
    """券商 App 竖排卡片：数量 / 成本价靠标签就近取值。"""
    result = [
        _ocr_item(30, 10, "中国神华"),
        _ocr_item(30, 34, "601088"),
        _ocr_item(30, 60, "持仓数量"), _ocr_item(200, 60, "2,000"),
        _ocr_item(30, 86, "成本价"), _ocr_item(200, 86, "42.333"),
        _ocr_item(30, 112, "现价"), _ocr_item(200, 112, "53.000"),
    ]
    data = parse_ocr_tokens(result)
    assert len(data["rows"]) == 1
    row = data["rows"][0]
    assert row["symbol"].startswith("601088") and row["name"] == "中国神华"
    assert row["quantity"] == pytest.approx(2000)
    assert row["cost_price"] == pytest.approx(42.333)
    assert row["current_price"] == pytest.approx(53)


def test_ocr_no_code_returns_raw_text():
    result = [_ocr_item(20, 10, "持仓明细"), _ocr_item(20, 40, "暂无证券代码")]
    data = parse_ocr_tokens(result)
    assert data["rows"] == [] and "持仓明细" in data["raw_text"]
    assert any("证券代码" in w for w in data["warnings"])


# -------------------------------------------------------------- 外币折算（B股美元计价）


def test_usd_holding_value_and_daily_pnl_converted_to_cny():
    from app.services import allocation as svc2
    from app.services.allocation_data import guess_holding

    g = guess_holding("900948", "伊泰B股")
    assert g["instrument_type"] == "stock_b" and g["currency"] == "USD"

    h = {
        "currency": "USD", "fx_rate": 6.67, "quantity": 12100,
        "cost_price": 3.169, "current_price": 2.844, "prev_price": 2.816,
        "asset_class": "core", "instrument_type": "stock_b",
    }
    assert svc2.holding_value(h) == pytest.approx(12100 * 2.844 * 6.67)
    assert svc2.holding_daily_pnl(h) == pytest.approx((2.844 - 2.816) * 12100 * 6.67)
    # 汇总分母同步折算，否则百分比会被汇率放大
    summary = svc2.daily_summary([h])
    row = summary["daily_by_class"]["core"]
    assert row["daily_pct"] == pytest.approx((2.844 - 2.816) / 2.816 * 100, rel=1e-3)
    assert summary["total_daily_pnl"] == pytest.approx((2.844 - 2.816) * 12100 * 6.67, abs=0.01)


def test_cny_holding_ignores_fx_rate():
    from app.services import allocation as svc2

    h = {"currency": "CNY", "fx_rate": 6.67, "quantity": 100,
         "current_price": 10, "prev_price": 9, "cost_price": 8}
    assert svc2.holding_value(h) == pytest.approx(1000)
    assert svc2.holding_daily_pnl(h) == pytest.approx(100)


def test_holding_pnl_usd_converted_and_missing_cost_is_none(db_session):
    """持有收益 = 市值 - 成本市值；外币两边同汇率，缺成本价时不猜值。"""
    svc.bulk_replace(db_session, "u9", [
        {
            "symbol": "900948", "name": "伊泰B股", "instrument_type": "stock_b",
            "asset_class": "core", "quantity": 100, "cost_price": 3.0,
            "current_price": 4.0, "currency": "USD", "fx_rate": 6.67,
        },
        {
            "symbol": "000001", "name": "无成本价", "instrument_type": "stock_a",
            "asset_class": "core", "quantity": 100, "cost_price": 0,
            "current_price": 10.0, "currency": "CNY", "fx_rate": 1,
        },
    ])
    rows = {h["symbol"]: h for h in svc.list_holdings(db_session, "u9")}
    assert rows["900948"]["pnl"] == pytest.approx(100 * (4.0 - 3.0) * 6.67, abs=0.01)
    assert rows["900948"]["pnl_pct"] == pytest.approx((4.0 - 3.0) / 3.0 * 100, abs=1e-3)
    assert rows["000001"]["pnl"] is None
    assert rows["000001"]["pnl_pct"] is None
