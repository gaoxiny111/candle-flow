"""可转债双低筛选引擎单测（不依赖网络）。"""

from datetime import date

from app.services import convertible_bond_data as data
from app.services import convertible_bond_screen as svc


def _row(**kwargs):
    base = {
        "code": "113056",
        "name": "重银转债",
        "stock_code": "601963",
        "stock_name": "重庆银行",
        "price": 119.18,
        "premium_rt": 2.69,
        "double_low": 121.87,
        "pure_bond_value": 105.0,
        "rating": "AAA",
        "scale_yi": 113.33,
        "scale_source": "集思录剩余规模",
        "years_left": 2.3,
        "ytm": -3.2,
        "ytm_estimated": 0,
        "redeem_status": "正常",
        "snapshot_date": date.today(),
    }
    base.update(kwargs)
    return base


def test_reject_rules(monkeypatch=None):
    th = svc.PROFILES["standard"]
    assert svc._reject_reason(_row(), th) is None
    assert svc._reject_reason(_row(price=130.01), th) == "价格超上限"
    assert svc._reject_reason(_row(premium_rt=30.01), th) == "溢价率超上限"
    assert svc._reject_reason(_row(double_low=130.01), th) == "双低值超上限"
    assert svc._reject_reason(_row(scale_yi=0.29), th) == "剩余规模过小"
    assert svc._reject_reason(_row(years_left=0.9), th) == "剩余期限过短"
    assert svc._reject_reason(_row(rating="A+"), th) == "评级低于下限"
    assert svc._reject_reason(_row(stock_name="ST三房"), th) == "正股ST/退市"
    assert svc._reject_reason(_row(redeem_status="已强赎"), th) == "已公告强赎"
    assert svc._reject_reason(_row(price=None), th) == "价格缺失"


def test_st_detection():
    assert svc.is_st("ST东时") is True
    assert svc.is_st("*ST三房") is True
    assert svc.is_st("重庆银行") is False


def test_rating_order():
    assert data.rating_rank("AAA") == 6
    assert data.rating_rank("AA+") == 5
    assert data.rating_rank("AA-") == 3
    assert data.rating_rank("A+") == 2
    assert data.rating_rank("BBB") == -2
    assert data.rating_rank("未知") is None


def test_ytm_estimate_reasonable():
    ytm = data.estimate_ytm(100.0, [0.5, 0.8, 1.0, 1.5, 2.0, 2.5], 110.0, 6.0)
    assert ytm is not None
    assert 2.0 < ytm < 4.0
    assert data.estimate_ytm(None, [0.5], 110.0, 6.0) is None
    assert data.estimate_ytm(100.0, [0.5], 110.0, 0.0) is None


def test_ytm_negative_when_price_above_bond_floor():
    # 价格远高于债底时 YTM 为负，不应被截断为 0
    ytm = data.estimate_ytm(140.0, [0.3, 0.5, 0.8, 1.0, 1.5, 2.0], 110.0, 5.0)
    assert ytm is not None and ytm < 0


def test_screen_sorts_by_double_low_and_equal_weights(monkeypatch):
    rows = [
        _row(code="A", name="A债", double_low=125.0),
        _row(code="B", name="B债", double_low=118.0),
        _row(code="C", name="C债", double_low=121.0),
        _row(code="D", name="D债", double_low=119.0, price=135.0),  # 被价格门槛剔除
    ]
    monkeypatch.setattr(svc, "refresh_snapshot", lambda force=False: (rows, True))
    report = svc.screen(object(), profile="standard", overrides={"pool_size": 2},
                        fundamental_check=False)

    assert report["stats"]["total"] == 4
    assert report["stats"]["passed"] == 3
    assert report["stats"]["rejected"]["价格超上限"] == 1
    assert [it["code"] for it in report["items"]] == ["B", "C"]
    assert all(it["weight_pct"] == 50.0 for it in report["items"])
    assert report["portfolio"]["size"] == 2
    assert report["refreshed"] is True


def test_screen_cache_hit_not_marked_stale(monkeypatch):
    """refresh=False 命中当日缓存时不应误报 stale（refreshed=False != 历史快照）。"""
    rows = [_row(code="CACHED")]
    monkeypatch.setattr(svc, "refresh_snapshot", lambda force=False: (rows, False))
    report = svc.screen(object(), profile="standard", fundamental_check=False)
    assert report["stale"] is False
    assert report["refreshed"] is False


def test_screen_old_snapshot_marked_stale(monkeypatch):
    rows = [_row(code="OLD", snapshot_date=date(2026, 1, 1))]
    monkeypatch.setattr(svc, "refresh_snapshot", lambda force=False: (rows, False))
    report = svc.screen(object(), profile="standard", fundamental_check=False)
    assert report["stale"] is True


def test_screen_strict_profile_is_tighter(monkeypatch):
    # 双低 125 在 standard 档可通过；strict 档价格/溢价/双低三重超限
    rows = [_row(price=125.0, premium_rt=25.0, double_low=125.0)]
    monkeypatch.setattr(svc, "refresh_snapshot", lambda force=False: (rows, True))
    standard = svc.screen(object(), profile="standard", fundamental_check=False)
    strict = svc.screen(object(), profile="strict", fundamental_check=False)
    assert standard["stats"]["passed"] == 1
    assert strict["stats"]["passed"] == 0


def test_refresh_snapshot_cache_hit_without_force(monkeypatch):
    """refresh=False 的缓存命中路径必须能读模块级缓存（global 声明回归）。"""
    rows = [_row(code="CACHED")]
    monkeypatch.setattr(data, "_cache_rows", rows)
    monkeypatch.setattr(data, "_cache_at", __import__("time").time())
    monkeypatch.setattr(data, "build_snapshot", lambda: (_ for _ in ()).throw(
        AssertionError("命中缓存不应重新抓取")))
    got, refreshed = data.refresh_snapshot(force=False)
    assert refreshed is False
    assert [r["code"] for r in got] == ["CACHED"]


def test_risk_flags_and_sell_checks(monkeypatch):
    rows = [
        _row(code="X", years_left=0.4, scale_yi=0.5, ytm=-30.0,
             ytm_estimated=1, scale_source="东财发行规模(代理)",
             redeem_status="已公告", price=125.0),
    ]
    monkeypatch.setattr(svc, "refresh_snapshot", lambda force=False: (rows, True))
    item = svc.screen(
        object(), profile="loose", overrides={"exclude_redeem": False},
        fundamental_check=False,
    )["items"][0]
    assert "已公告" in item["risk_flags"]
    assert "临期券·期权价值压缩" in item["risk_flags"]
    assert "深度负YTM·债底保护弱" in item["risk_flags"]
    assert "规模为发行规模代理" in item["risk_flags"]
    assert any("强赎" in x for x in item["sell_checks"])

    # 止盈线是持仓后的卖出规则：价格高于 130 已被入场门槛剔除，
    # 因此单独验证 _sell_checks 对未来价格上涨的判定
    checks = svc._sell_checks(_row(price=138.0), svc.PROFILES["standard"])
    assert any("止盈" in x for x in checks)


def test_fundamental_filter_rejects_loss_making_stock(monkeypatch):
    """伪双低反例：正股当期+扣非均亏损、连续两年 ROE<0 -> 剔除。"""
    metrics = {
        "net_profit": -1.2e9,
        "deduct_profit": -1.3e9,
        "roe_recent": [(2023, 21.15), (2024, -36.07), (2025, -26.47)],
    }
    monkeypatch.setattr(
        "app.services.roe_quality.fetch_quality_metrics", lambda code, rd: dict(metrics)
    )
    kept, stat = svc.apply_fundamental_filter([_row(stock_code="600481")])
    assert kept == []
    assert stat["excluded"] == 1
    assert "正股当期净利润≤0" in stat["reason_counts"]


def test_fundamental_filter_keeps_profitable_bank(monkeypatch):
    """银行 ROE 9%~14% 不应被误杀：判据只看亏损，不套用 ROE>15% 伪股王标准。"""
    metrics = {
        "net_profit": 5.4e9,
        "deduct_profit": 5.3e9,
        "roe_recent": [(2023, 10.14), (2024, 9.29), (2025, 9.5)],
    }
    monkeypatch.setattr(
        "app.services.roe_quality.fetch_quality_metrics", lambda code, rd: dict(metrics)
    )
    rows = [_row(code="113056", stock_code="601963")]
    kept, stat = svc.apply_fundamental_filter(rows)
    assert len(kept) == 1
    assert stat["excluded"] == 0
    assert kept[0]["_stock_quality"]["ok"] is True


def test_fundamental_filter_missing_data_passes_with_flag(monkeypatch):
    """字段缺失放行并标记 unverified，不把「取不到数」误判成「不达标」。"""
    monkeypatch.setattr(
        "app.services.roe_quality.fetch_quality_metrics", lambda code, rd: {}
    )
    rows = [_row(code="113056", stock_code="601963")]
    kept, stat = svc.apply_fundamental_filter(rows)
    assert len(kept) == 1
    assert stat["unverified"] == 1
    assert kept[0]["_stock_quality"]["unverified"] is True


def test_screen_integrates_fundamental_filter(monkeypatch):
    """screen 默认接入基本面过滤，并把淘汰计入 rejected 分布。"""
    rows = [_row(code="A", stock_code="600481")]
    monkeypatch.setattr(svc, "refresh_snapshot", lambda force=False: (rows, True))

    def fake_filter(passed, report_date=None):
        return [], {
            "checked": 1, "excluded": 1, "unverified": 0,
            "reason_counts": {"正股当期净利润≤0": 1},
        }

    monkeypatch.setattr(svc, "apply_fundamental_filter", fake_filter)
    report = svc.screen(object(), profile="standard")
    assert report["stats"]["passed"] == 0
    assert report["stats"]["picked"] == 0
    assert report["stats"]["rejected"]["正股当期净利润≤0"] == 1
    assert report["stats"]["fundamental"]["excluded"] == 1
