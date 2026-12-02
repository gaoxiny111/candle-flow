"""A股归母净利润 TOP 榜：排序、单位换算、报告期校验、空数据与 API。"""

import pandas as pd
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from sqlalchemy import create_engine

from app.api.deps import get_optional_user
from app.database import Base, get_db
from app.main import app
from app.services import profit_top as svc
from app.services.fundamental_screen import recent_quarter_ends

COLS = ["股票代码", "股票简称", "所处行业", "净利润-净利润"]


def _frame(rows: list[tuple]) -> pd.DataFrame:
    return pd.DataFrame(rows, columns=COLS)


@pytest.fixture()
def sample_frame():
    return _frame([
        ("601939", "建设银行", "银行", 2.74226e11),
        ("601398", "工商银行", "银行", 2.8564e11),
        ("601288", "农业银行", "银行", 2.36546e11),
        ("000001", "测试亏损", "综合", -1.0e8),
        ("999999", "缺净利", "综合", None),
    ])


def test_profit_top_sorts_converts_and_limits(monkeypatch, sample_frame):
    monkeypatch.setattr(svc, "_fetch_yjbb", lambda d: sample_frame)
    out = svc.profit_top(recent_quarter_ends(1)[0], limit=2)
    assert out["unit"] == "亿元"
    assert out["total_count"] == 5
    assert len(out["items"]) == 2
    first, second = out["items"]
    assert first["rank"] == 1 and first["name"] == "工商银行"
    assert first["symbol"] == "601398.SH"
    assert first["profit_yi"] == pytest.approx(2856.4, abs=0.01)
    assert first["profit_yuan"] == pytest.approx(2.8564e11)
    assert second["name"] == "建设银行"
    assert all(it["profit_yi"] >= 0 for it in out["items"]), "亏损行不应排到前面"


def test_profit_top_empty_report_and_resolve(monkeypatch):
    monkeypatch.setattr(svc, "_fetch_yjbb", lambda d: pd.DataFrame())
    out = svc.profit_top(recent_quarter_ends(1)[0])
    assert out["items"] == [] and out["total_count"] == 0
    assert "暂无披露数据" in out["note"]
    assert out["report_options"], "前端下拉需要报告期列表"
    assert svc.resolve_report_date(None) == recent_quarter_ends(1)[0]
    with pytest.raises(ValueError):
        svc.resolve_report_date("2026")
    with pytest.raises(ValueError):
        svc.resolve_report_date("20100101")


def test_api_profit_top(monkeypatch, sample_frame):
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(bind=engine)
    db = sessionmaker(bind=engine, autocommit=False, autoflush=False)()

    def _get_db():
        yield db

    app.dependency_overrides[get_db] = _get_db
    app.dependency_overrides[get_optional_user] = lambda: None
    monkeypatch.setattr(svc, "_fetch_yjbb", lambda d: sample_frame)
    try:
        with TestClient(app) as client:
            r = client.get("/api/v1/fundamentals/profit-top", params={"limit": 3})
            assert r.status_code == 200 and r.json()["code"] == 200
            data = r.json()["data"]
            assert len(data["items"]) == 3
            assert data["items"][0]["name"] == "工商银行"
            r2 = client.get("/api/v1/fundamentals/profit-top", params={"report_date": "bad"})
            assert r2.status_code == 400
    finally:
        app.dependency_overrides.clear()
        db.close()
