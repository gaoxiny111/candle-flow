"""财务指标榜单：五视角取数、排序方向、单位换算、负债率映射与 API。"""

import pandas as pd
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.deps import get_optional_user
from app.database import Base, get_db
from app.main import app
from app.services import rank_board as svc
from app.services.fundamental_screen import recent_quarter_ends

COLS = [
    "股票代码", "股票简称", "所处行业", "净利润-净利润",
    "净资产收益率", "每股经营现金流量", "销售毛利率",
]


def _frame(rows: list[tuple]) -> pd.DataFrame:
    return pd.DataFrame(rows, columns=COLS)


@pytest.fixture()
def sample_frame():
    return _frame([
        ("601398", "工商银行", "银行", 2.8564e11, 15.2, 8.3, 40.1),
        ("600519", "贵州茅台", "白酒", 8.62e10, 34.5, 67.2, 91.5),
        ("000001", "测试亏损", "综合", -1.0e8, -3.2, -0.5, 12.0),
        ("301308", "缺指标", "半导体", 1.0e8, None, None, None),
    ])


@pytest.fixture()
def patch_yjbb(monkeypatch, sample_frame):
    monkeypatch.setattr(svc, "_fetch_yjbb", lambda d: sample_frame)
    monkeypatch.setattr(svc, "_fetch_debt_map", lambda d: {
        "601398.SH": 92.1,
        "600519.SH": 18.5,
        "000001.SZ": 88.0,
        "301308.SZ": 25.4,
    })
    monkeypatch.setattr(svc, "get_valuations", lambda symbols, **kw: [
        # dividend_yield 故意给一个与静态口径不同的值：榜单若还在用 TTM 就会红
        {"symbol": "601398.SH", "price": 8.12, "pe_percentile": 42.3, "dividend_yield": 9.99},
        {"symbol": "600519.SH", "price": 1520.0, "pe_percentile": 18.6, "dividend_yield": 9.88},
        {"symbol": "000001.SZ", "price": 11.3, "pe_percentile": None, "dividend_yield": None},
        {"symbol": "301308.SZ", "price": None, "pe_percentile": 91.2, "dividend_yield": None},
    ])
    # 静态股息率：分红档案按财年归集，dps_latest_fy ÷ 最新价
    # 工行 0.4166 / 8.12 = 5.13%，与上面的 TTM 9.99% 明显不同
    monkeypatch.setattr(svc.dividend_store, "load_all", lambda db=None: {
        "601398.SH": {"latest_fy": 2025, "dps_latest_fy": 0.4166, "dps_3y_avg": 0.40},
        "600519.SH": {"latest_fy": 2025, "dps_latest_fy": 27.0, "dps_3y_avg": 25.0},
    })
    # ROE 榜质量过滤：直接放行候选，保持既有榜单断言（判据本身由 test_roe_quality.py 覆盖）
    def _passthrough(candidates, rd, top_n, debt_map=None):
        for c in candidates:
            c["quality"] = {}
        return candidates[:top_n], {
            "candidate_count": len(candidates), "kept_count": min(top_n, len(candidates)),
            "excluded_count": max(0, len(candidates) - top_n), "reason_counts": {},
        }

    monkeypatch.setattr(svc, "filter_roe_candidates", _passthrough)


def test_all_metrics_return_items(patch_yjbb):
    rd = recent_quarter_ends(1)[0]
    expected = {
        "profit": ("亿元", "工商银行"),
        "roe": ("%", "贵州茅台"),
        "ocf": ("元/股", "贵州茅台"),
        "gross_margin": ("%", "贵州茅台"),
        "debt_ratio": ("%", "贵州茅台"),
    }
    for key, (unit, first_name) in expected.items():
        out = svc.rank_board(key, rd, limit=4)
        assert out["metric"] == key
        assert out["unit"] == unit
        assert out["total_count"] == 4
        assert out["items"][0]["name"] == first_name, f"{key} 榜首不符"
        # 比率榜会剔除指标缺失行（3 条），净利润/负债率榜保留全部 4 条
        expected_len = 3 if key in {"roe", "ocf", "gross_margin"} else 4
        assert len(out["items"]) == expected_len
        assert [it["rank"] for it in out["items"]] == list(range(1, expected_len + 1))


def test_profit_yi_and_value_scale(patch_yjbb):
    out = svc.rank_board("profit", recent_quarter_ends(1)[0], limit=1)
    item = out["items"][0]
    assert item["value"] == pytest.approx(2856.4, abs=0.01)
    assert item["raw_value"] == pytest.approx(2.8564e11)
    assert item["symbol"] == "601398.SH"
    assert item["bar_ratio"] == pytest.approx(1.0)


def test_profit_board_extra_fields(patch_yjbb):
    """净利润榜每行补齐同报告期的五列展示字段，缺失留 None 不造值。"""
    out = svc.rank_board("profit", recent_quarter_ends(1)[0], limit=4)
    items = {it["code"]: it for it in out["items"]}
    icbc = items["601398"]
    assert icbc["roe"] == pytest.approx(15.2)
    assert icbc["ocf_per_share"] == pytest.approx(8.3)
    assert icbc["gross_margin"] == pytest.approx(40.1)
    assert icbc["debt_ratio"] == pytest.approx(92.1)
    assert icbc["dividend_yield"] == pytest.approx(5.13)  # 静态口径，不是 TTM 9.99%
    assert icbc["div_fy"] == 2025
    # 三项财报指标全缺失的行一律留 None
    missing = items["301308"]
    assert missing["roe"] is None
    assert missing["ocf_per_share"] is None
    assert missing["gross_margin"] is None
    assert missing["dividend_yield"] is None
    # 其他榜单不塞这些字段，保持原结构
    roe_board = svc.rank_board("roe", recent_quarter_ends(1)[0], limit=2)
    assert "gross_margin" not in roe_board["items"][0]


def test_boards_all_profit_extra_fields(patch_yjbb):
    out = svc.rank_boards_all(recent_quarter_ends(1)[0], limit=4)
    icbc = out["boards"]["profit"]["items"][0]
    assert icbc["name"] == "工商银行"
    assert icbc["roe"] == pytest.approx(15.2)
    assert icbc["debt_ratio"] == pytest.approx(92.1)
    assert icbc["dividend_yield"] == pytest.approx(5.13)


def test_debt_ratio_ascending_and_bar_direction(patch_yjbb):
    out = svc.rank_board("debt_ratio", recent_quarter_ends(1)[0], limit=4)
    values = [it["value"] for it in out["items"]]
    assert values == sorted(values), "资产负债率榜应升序（越低越靠前）"
    assert out["items"][0]["name"] == "贵州茅台"  # 18.5% 最低
    assert "金融" in out["note"], "应提示银行/保险不适用"
    assert out["items"][0]["bar_ratio"] > out["items"][-1]["bar_ratio"], "低负债率条应更长"


def test_null_metric_skipped(patch_yjbb):
    out = svc.rank_board("roe", recent_quarter_ends(1)[0], limit=10)
    assert all(it["code"] != "301308" for it in out["items"])


def test_debt_map_unavailable(monkeypatch, sample_frame):
    monkeypatch.setattr(svc, "_fetch_yjbb", lambda d: sample_frame)
    monkeypatch.setattr(svc, "_fetch_debt_map", lambda d: {})
    monkeypatch.setattr(svc, "get_valuations", lambda symbols, **kw: [])
    out = svc.rank_board("debt_ratio", recent_quarter_ends(1)[0])
    assert out["items"] == []
    assert "暂不可用" in out["note"]


def test_quote_enrichment(patch_yjbb):
    out = svc.rank_boards_all(recent_quarter_ends(1)[0], limit=4)
    profit_items = {it["code"]: it for it in out["boards"]["profit"]["items"]}
    assert profit_items["601398"]["price"] == pytest.approx(8.12)
    assert profit_items["601398"]["pe_percentile"] == pytest.approx(42.3)
    assert profit_items["600519"]["price"] == pytest.approx(1520.0)
    assert profit_items["000001"]["pe_percentile"] is None, "未缓存分位应留空，不造假"
    assert profit_items["301308"]["price"] is None


def test_invalid_metric_and_empty_frame(monkeypatch):
    with pytest.raises(ValueError):
        svc.rank_board("unknown")
    monkeypatch.setattr(svc, "_fetch_yjbb", lambda d: pd.DataFrame())
    out = svc.rank_board("roe", recent_quarter_ends(1)[0])
    assert out["items"] == [] and "暂无披露数据" in out["note"]


def test_boards_all_returns_five_boards(patch_yjbb):
    out = svc.rank_boards_all(recent_quarter_ends(1)[0], limit=3)
    assert set(out["boards"].keys()) == set(svc.METRIC_ORDER)
    assert len(out["boards"]) == 5
    for key in svc.METRIC_ORDER:
        assert len(out["boards"][key]["items"]) == 3
    assert out["boards"]["profit"]["items"][0]["name"] == "工商银行"
    assert out["boards"]["debt_ratio"]["items"][0]["name"] == "贵州茅台"


def test_api_rank_boards(patch_yjbb):
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(bind=engine)
    db = sessionmaker(bind=engine, autocommit=False, autoflush=False)()

    def _get_db():
        yield db

    app.dependency_overrides[get_db] = _get_db
    app.dependency_overrides[get_optional_user] = lambda: None
    try:
        with TestClient(app) as client:
            r = client.get("/api/v1/fundamentals/rank-boards", params={"limit": 2})
            assert r.status_code == 200 and r.json()["code"] == 200
            data = r.json()["data"]
            assert set(data["boards"].keys()) == set(svc.METRIC_ORDER)
            assert len(data["boards"]["roe"]["items"]) == 2
    finally:
        app.dependency_overrides.clear()
        db.close()


def test_api_rank_board(patch_yjbb):
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(bind=engine)
    db = sessionmaker(bind=engine, autocommit=False, autoflush=False)()

    def _get_db():
        yield db

    app.dependency_overrides[get_db] = _get_db
    app.dependency_overrides[get_optional_user] = lambda: None
    try:
        with TestClient(app) as client:
            r = client.get("/api/v1/fundamentals/rank-board", params={"metric": "roe", "limit": 3})
            assert r.status_code == 200 and r.json()["code"] == 200
            data = r.json()["data"]
            assert data["metric"] == "roe"
            assert len(data["items"]) == 3
            assert data["items"][0]["name"] == "贵州茅台"
            assert len(data["metric_options"]) == 5
            r2 = client.get("/api/v1/fundamentals/rank-board", params={"metric": "bad"})
            assert r2.status_code == 400
    finally:
        app.dependency_overrides.clear()
        db.close()
