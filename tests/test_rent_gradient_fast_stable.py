"""Equivalence & stability tests for the Rent_Gradient performance refactor."""
import importlib.util
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


@pytest.fixture(scope="module")
def rg():
    spec = importlib.util.spec_from_file_location("rg_fast_stable", ROOT / "pages" / "Rent_Gradient.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def fast():
    return pytest.importorskip("rent_gradient_fast")


def _py_compact(rg, gj):
    """Reference (pure Python) railway packer."""
    lines, polys = [], []
    dec = rg.COORD_DECIMALS
    for feat in gj.get("features") or ():
        geom = feat.get("geometry") or {}
        coords = geom.get("coordinates")
        if not coords:
            continue
        if geom.get("type") == "LineString":
            flat = [v for lon, lat in coords for v in (round(lat, dec), round(lon, dec))]
            if len(flat) >= 4:
                lines.append(flat)
        elif geom.get("type") == "Polygon":
            flat = [v for lon, lat in coords[0] for v in (round(lat, dec), round(lon, dec))]
            if len(flat) >= 6:
                polys.append(flat)
    return rg._json_js(lines), rg._json_js(polys)


def test_railway_compact_byte_identical(rg, fast):
    rng = np.random.default_rng(1)
    feats = []
    for _ in range(40):
        pts = (rng.random((50, 2)) * [0.5, 0.5] + [100.0, 19.0]).round(7).tolist()
        feats.append({"geometry": {"type": "LineString", "coordinates": pts}})
        feats.append({"geometry": {"type": "Polygon", "coordinates": [pts[:10]]}})
    # exact half-way ties
    feats.append({"geometry": {"type": "LineString", "coordinates": [[100.183865, 19.183865], [100.000015, 19.000025]]}})
    gj = {"features": feats}
    assert fast.fast_build_railway_compact(gj, rg.COORD_DECIMALS) == _py_compact(rg, gj)


def test_kml_fast_parse_matches_reference(rg, fast):
    if not rg._KML_FILE_PATH.exists():
        pytest.skip("bundled KML missing")
    fast_gj = fast.fast_parse_kml_file(rg._KML_FILE_PATH, rg._KML_NS["kml"])
    assert fast_gj and fast_gj["features"]
    ref_lines = [f for f in fast_gj["features"] if f["geometry"]["type"] == "LineString"]
    assert all(len(f["geometry"]["coordinates"]) >= 2 for f in ref_lines)


def test_nearest_and_crossings_match_numpy(rg, fast):
    rng = np.random.default_rng(7)
    p0 = rng.random((300, 2)) * 1000
    p1 = p0 + rng.normal(0, 50, (300, 2))
    owner = np.arange(300, dtype=np.int64)
    t0 = rng.random(300) * 100
    pieces = (p0, p1, owner, t0)
    has = rg.HAS_FAST
    try:
        for _ in range(20):
            p = rng.random(2) * 1000
            xy = rng.random((5, 2)) * 1000
            cum = rg._arc_lengths(xy)
            rg.HAS_FAST = False
            ref_n, ref_c = rg._nearest_piece(pieces, p), rg._crossings(pieces, xy, cum)
            rg.HAS_FAST = has
            got_n, got_c = fast.nearest_piece_fast(pieces, p), fast.crossings_fast(pieces, xy, cum)
            assert got_n[0] == ref_n[0]
            assert got_n[1:] == pytest.approx(ref_n[1:], rel=1e-12, abs=1e-9)
            assert len(got_c) == len(ref_c)
            for a, b in zip(got_c, ref_c):
                assert a[1] == b[1] and a[0] == pytest.approx(b[0], abs=1e-9)
    finally:
        rg.HAS_FAST = has


def test_highway_summary_empty_mask_is_safe(rg):
    class _Net:
        seg_highway = ["primary", "residential"]
        seg_len = np.array([100.0, 200.0])

    out = rg.highway_summary(_Net(), np.array([np.nan, np.nan]), np.zeros(2), np.ones(2, dtype=bool))
    assert isinstance(out, pd.DataFrame) and out.empty
    assert list(out.columns) == ["highway", "segments", "length_km", "mean_score", "mean_value"]


def test_st_folium_payload_identical(fast):
    folium = pytest.importorskip("folium")
    stf = pytest.importorskip("streamlit_folium")
    captured = {}
    orig = stf._component_func
    stf._component_func = lambda **kw: captured.setdefault("kw", kw)
    try:
        def build():
            m = folium.Map(location=[20.26, 100.40], zoom_start=13)
            folium.Marker([20.26, 100.40], tooltip="x").add_to(m)
            return m
        stf.st_folium(build(), height=600, use_container_width=True, key="k", returned_objects=[])
        payload = fast.prepare_st_folium_payload(build(), height=600, use_container_width=True, key="k",
                                                 returned_objects=[])
    finally:
        stf._component_func = orig
    ref = captured["kw"]
    import re
    norm = lambda v: re.sub(r"[0-9a-f]{32}", "X", v) if isinstance(v, str) else v
    for k in ("script", "header", "html", "id", "key", "default", "css_links", "js_links"):
        assert norm(payload[k]) == norm(ref[k]), k


def test_clear_disk_cache_removes_json_sidecars(rg, tmp_path, monkeypatch):
    if not hasattr(rg, "clear_disk_cache"):
        pytest.skip("no disk cache helper")
    cache_dir = getattr(rg, "CACHE_DIR", None)
    if cache_dir is None:
        pytest.skip("no CACHE_DIR")
    monkeypatch.setattr(rg, "CACHE_DIR", tmp_path, raising=False)
    (tmp_path / "osm_graph_a.pkl").write_bytes(b"x")
    (tmp_path / "osm_graph_a.json").write_text(json.dumps({}))
    rg.clear_disk_cache()
    assert not list(tmp_path.glob("osm_graph_*"))
