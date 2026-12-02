"""美林投资时钟（PMI × CPI）单元测试。"""

import pytest

from app.services import macro_clock as svc


def _raw():
    pmi = {
        "2026-05": 50.0,
        "2026-06": 50.3,
        "2026-07": 49.2,
        "2026-08": 49.8,
        "2026-09": 50.1,
        "2026-10": 49.3,
        "2026-11": 49.4,
    }
    cpi = {
        "2026-05": 1.2,
        "2026-06": 1.0,
        "2026-07": 0.5,
        "2026-08": 0.8,
        "2026-09": 0.9,
        "2026-10": 0.7,
    }
    return {
        "pmi": [[k, v] for k, v in pmi.items()],
        "cpi": [[k, v] for k, v in cpi.items()],
        "updated_at": "2026-12-02T09:00:00",
    }


# ------------------------------------------------------------------ 基础解析


@pytest.mark.parametrize(
    "raw,expect",
    [
        ("2026年11月份", "2026-11"),
        ("2026-10", "2026-10"),
        ("2026-09-30", "2026-09"),
        ("2026年01月份", "2026-01"),
        ("不是月份", None),
        ("2026年13月份", None),
        (None, None),
    ],
)
def test_month_key(raw, expect):
    assert svc._month_key(raw) == expect


def test_cpi_momentum_uses_mean_of_windows():
    vals = [1.2, 1.0, 0.5, 0.8, 0.9, 0.7]
    # 近3月均值 0.80，前3月均值 0.90
    assert svc.cpi_momentum(vals, 5) == pytest.approx(-0.10, abs=1e-6)
    # 历史不足 window 个点时不判
    assert svc.cpi_momentum(vals, 2) is None
    assert svc.cpi_momentum([1.0], 0) is None


def test_cpi_momentum_ignores_single_month_noise():
    """单月从 0.0 抬到 0.1 不应翻转方向——这正是用 3 月均值的目的。"""
    vals = [0.0, 0.0, 0.0, 0.0, 0.0, 0.1]
    assert svc.cpi_momentum(vals, 5) == pytest.approx(0.0333, abs=1e-3)
    assert svc._direction(svc.cpi_momentum(vals, 5)) == "up"
    # 但只要不到 0.02 的门槛就算走平 → 归回落
    assert svc._direction(0.01) == "down"
    assert svc._direction(-0.01) == "down"
    assert svc._direction(0.05) == "up"
    assert svc._direction(None) == "down"


@pytest.mark.parametrize(
    "growth,infl,key",
    [
        ("up", "down", "recovery"),
        ("up", "up", "overheating"),
        ("down", "up", "stagflation"),
        ("down", "down", "recession"),
    ],
)
def test_quadrant_key_matrix(growth, infl, key):
    assert svc.quadrant_key(growth, infl) == key


def test_quadrants_cover_all_states():
    states = {(q["growth"], q["inflation"]) for q in svc.QUADRANTS}
    assert states == {("up", "up"), ("up", "down"), ("down", "up"), ("down", "down")}
    assert len({q["key"] for q in svc.QUADRANTS}) == 4


# ------------------------------------------------------------------ 对齐与判定


def test_build_rows_aligns_and_skips_early_months():
    raw = _raw()
    rows = svc.build_rows(svc._as_map(raw["pmi"]), svc._as_map(raw["cpi"]))
    # CPI 有 6 个点，前 3 个点无法算 3v3 动能 → 只有后 3 个月进入轨迹
    assert [r["month"] for r in rows] == ["2026-08", "2026-09", "2026-10"]
    # 2026-10：PMI 49.3 < 50 收缩；CPI 动能 0.8−0.9 < 0 → 衰退
    assert rows[-1]["growth"] == pytest.approx(-0.7)
    assert rows[-1]["quadrant"] == "recession"


def test_build_rows_limits_trail():
    pmi = {f"20{y}-{m:02d}": 50.0 for y in (24, 25) for m in range(1, 13)}
    cpi = {f"20{y}-{m:02d}": 1.0 for y in (24, 25) for m in range(1, 13)}
    rows = svc.build_rows(pmi, cpi, trail=12)
    assert len(rows) == 12
    assert rows[-1]["month"] == "2025-12"


# ------------------------------------------------------------------ payload


def test_get_clock_payload_appends_latest_uneven_month(monkeypatch):
    """PMI 比 CPI 早一期：末点必须用最新 PMI + 最新 CPI，和徽标判定一致。"""
    monkeypatch.setattr(svc, "_raw", lambda db, now=None, force=False: (_raw(), False))
    out = svc.get_clock(db=None)

    assert out["available"] is True
    assert out["stale"] is False
    assert out["as_of"] == "2026-11"  # 取两序列较新的月份
    assert out["pmi"]["period"] == "2026-11"
    assert out["cpi"]["period"] == "2026-10"
    assert out["pmi"]["value"] == 49.4
    assert out["pmi"]["prev"] == 49.3
    assert out["pmi"]["state"] == "收缩"
    assert out["cpi"]["yoy"] == 0.7
    assert out["cpi"]["momentum"] == pytest.approx(-0.1, abs=1e-6)
    assert out["cpi"]["state"] == "回落"

    assert out["quadrant"]["key"] == "recession"
    assert out["quadrant"]["assets"] == ["债券"]
    assert out["history"][-1]["month"] == "2026-11"
    assert out["history"][-1]["quadrant"] == out["quadrant"]["key"]
    # 末点 pmi 用最新一期，cpi 仍是 10 月值
    assert out["history"][-1]["pmi"] == 49.4
    assert out["history"][-1]["cpi"] == 0.7


def test_get_clock_marks_single_current_quadrant(monkeypatch):
    monkeypatch.setattr(svc, "_raw", lambda db, now=None, force=False: (_raw(), False))
    out = svc.get_clock(db=None)
    assert [q["key"] for q in out["quadrants"] if q["is_current"]] == ["recession"]
    assert len(out["quadrants"]) == 4


def test_get_clock_stale_flag(monkeypatch):
    monkeypatch.setattr(svc, "_raw", lambda db, now=None, force=False: (_raw(), True))
    out = svc.get_clock(db=None)
    assert out["stale"] is True
    assert out["available"] is True


def test_get_clock_degrades_when_source_down(monkeypatch):
    """第三方接口全挂时首页不能 500：返回 available=False，四象限定义照常下发。"""

    def boom(db, now=None, force=False):
        raise RuntimeError("akshare timeout")

    monkeypatch.setattr(svc, "_raw", boom)
    out = svc.get_clock(db=None)
    assert out["available"] is False
    assert out["quadrant"] is None
    assert len(out["quadrants"]) == 4
    assert out["error"]


def test_get_clock_empty_series(monkeypatch):
    monkeypatch.setattr(
        svc, "_raw", lambda db, now=None, force=False: ({"pmi": [], "cpi": []}, False)
    )
    out = svc.get_clock(db=None)
    assert out["available"] is False
