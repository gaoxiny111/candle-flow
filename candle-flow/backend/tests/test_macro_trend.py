"""宏观估值历史序列（ERP / 巴菲特指标）单元测试。"""

import pytest

from app.services import macro_trend as svc


def _raw_points():
    return {
        "erp": [
            ["2005-01-31", 1.20],
            ["2016-12-30", 3.10],
            ["2024-06-28", 5.80],
            ["2026-12-01", 6.20],
        ],
        "buffett": [
            ["2005-04-08", 23.80],
            ["2016-12-30", 60.10],
            ["2026-12-01", 83.20],
        ],
        "updated_at": "2026-12-02T09:00:00",
    }


def test_sample_keeps_endpoints_and_shape():
    points = [[f"d{i}", float(i)] for i in range(1000)]
    out = svc._sample(points, max_points=100)
    assert len(out) == 100
    assert out[0] == points[0]
    assert out[-1] == points[-1]
    # 抽样后仍单调，不能把曲线扭成锯齿
    vals = [v for _, v in out]
    assert vals == sorted(vals)


def test_clip_range_filters_by_last_point():
    points = [["2016-01-01", 1.0], ["2025-12-01", 2.0], ["2026-12-01", 3.0]]
    out = svc._clip_range(points, 365)
    assert [p[0] for p in out] == ["2025-12-01", "2026-12-01"]
    assert svc._clip_range(points, None) == points


def test_anchor_buffett_matches_current_ratio():
    """等比锚定后，末端必须严格等于当日官方比值。"""
    out = svc._anchor_buffett(_raw_points()["buffett"], 61.64)
    assert out[-1][1] == pytest.approx(61.64, abs=0.01)
    # 形状保留：仍单调递增
    assert out[0][1] < out[1][1] < out[2][1]
    # 等比：放大系数处处相同（2 位小数展示精度内的误差）
    k0 = out[0][1] / 23.80
    k1 = out[1][1] / 60.10
    assert k0 == pytest.approx(k1, rel=2e-3)


def test_anchor_buffett_without_current_keeps_raw():
    raw = _raw_points()["buffett"]
    assert svc._anchor_buffett(raw, None) == raw
    assert svc._anchor_buffett([], 61.64) == []


def test_align_erp_offsets_to_current_value():
    out = svc._align_erp(_raw_points()["erp"], 6.55)
    assert out[-1][1] == pytest.approx(6.55, abs=0.01)
    # 平移量处处相同
    deltas = {round(o[1] - r[1], 6) for o, r in zip(out, _raw_points()["erp"])}
    assert len(deltas) == 1


def test_align_erp_skips_when_offset_too_large():
    """位移超过 1pct 说明两个 PE 源口径差异过大，宁可不平也不扭曲历史。"""
    raw = _raw_points()["erp"]
    assert svc._align_erp(raw, 9.50) == raw


def test_band_payload_covers_full_axis():
    """分带必须无缝覆盖全轴，否则图表会出现空洞。"""
    for bands, lo, hi in ((svc.ERP_BANDS, None, None), (svc.BUFFETT_BANDS, None, None)):
        ordered = sorted(bands, key=lambda b: (b["from"] is not None, b["from"] or 0))
        for prev, nxt in zip(ordered, ordered[1:]):
            if prev["to"] is None:
                continue
            assert prev["to"] == nxt["from"], (prev, nxt)


def test_get_trend_builds_payload(monkeypatch):
    monkeypatch.setattr(svc, "_raw", lambda db, now=None, force=False: (_raw_points(), False))
    monkeypatch.setattr(
        svc, "_current_snapshot", lambda db: {"erp": 6.55, "buffett_ratio": 61.64}
    )

    out = svc.get_trend(db=None, range_key="10y")
    assert out["range"] == "10y"
    assert out["stale"] is False
    assert out["erp"]["unit"] == "pct"
    assert out["erp"]["points"][-1][1] == pytest.approx(6.55, abs=0.01)
    assert out["buffett"]["points"][-1][1] == pytest.approx(61.64, abs=0.01)
    assert out["buffett"]["stat"]["max"] == pytest.approx(61.64, abs=0.02)
    assert {b["label"] for b in out["erp"]["bands"]} >= {"适中"}
    assert [r["key"] for r in out["ranges"]][0] == "3m"


def test_get_trend_unknown_range_falls_back(monkeypatch):
    monkeypatch.setattr(svc, "_raw", lambda db, now=None, force=False: (_raw_points(), False))
    monkeypatch.setattr(svc, "_current_snapshot", lambda db: {})
    out = svc.get_trend(db=None, range_key="20y")
    assert out["range"] == svc.DEFAULT_RANGE


def test_get_trend_marks_stale(monkeypatch):
    monkeypatch.setattr(svc, "_raw", lambda db, now=None, force=False: (_raw_points(), True))
    monkeypatch.setattr(svc, "_current_snapshot", lambda db: {})
    out = svc.get_trend(db=None, range_key="all")
    assert out["stale"] is True
    assert out["erp"]["points"]


def test_fetch_all_raw_isolates_single_source_failure(monkeypatch):
    """巴菲特源失败不能把可用的 ERP 历史也一起清空。"""
    monkeypatch.setattr(svc, "_fetch_erp_raw", lambda: _raw_points()["erp"])

    def _boom():
        raise RuntimeError("buffett source down")

    monkeypatch.setattr(svc, "_fetch_buffett_raw", _boom)
    out = svc._fetch_all_raw()
    assert out["erp"] == _raw_points()["erp"]
    assert "buffett" not in out
    assert "buffett source down" in out["source_errors"]["buffett"]


def test_raw_merges_cached_failed_series(monkeypatch):
    """单源失败 + 有旧缓存时，两条线都保留，并明确标记 stale。"""
    stored = _raw_points()

    class _DB:
        def get(self, *args):
            return None

    monkeypatch.setattr(svc, "_load_db", lambda db: stored.copy())
    monkeypatch.setattr(svc, "_save_db", lambda db, payload: None)
    monkeypatch.setattr(
        svc, "_fetch_all_raw",
        lambda: {"erp": [["2026-12-02", 6.3]], "source_errors": {"buffett": "down"}},
    )
    out, stale = svc._raw(_DB(), now=2e9)
    assert stale is True
    assert out["erp"][-1][0] == "2026-12-02"
    assert out["buffett"] == stored["buffett"]


def test_raw_double_failure_without_cache_returns_empty_payload(monkeypatch):
    """冷缓存双源故障返回空壳而不是抛 500。"""
    svc.clear_cache()
    class _DB:
        def get(self, *args):
            return None

    monkeypatch.setattr(svc, "_load_db", lambda db: None)
    monkeypatch.setattr(svc, "_fetch_all_raw", lambda: {"source_errors": {"all": "down"}})
    out, stale = svc._raw(_DB(), now=2e9)
    assert stale is True
    assert out.get("erp") is None
    assert out["source_errors"]["all"] == "down"
    svc.clear_cache()
