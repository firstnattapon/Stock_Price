"""Tests for pages/Rent_Gradient_v2.py — Space Syntax minimum-score percentage filter (🧭 Space Syntax).

Verifies:
1. ``pages/Rent_Gradient.py`` is untouched and every shared function in ``Rent_Gradient_v2.py`` matches it.
2. ``ss_score_mask`` keeps 0–100 at 0%, keeps 80–100 and removes 0–79 at 80%, handles NaN without warnings,
   and respects the study-area display mask.
3. ``draw_space_syntax`` / ``ss_payload`` / ``legend_space_syntax`` preserve original 0–100 scores & colours
   (no rescaling of the filtered subset), remove 0–79 polylines and pins, render inside ``st_folium``,
   and never re-run ``analyse_network`` when the filter slider moves.
4. ``ss_min_score`` persists through config export/import with range validation and survives widget hiding.
5. Full Streamlit ``AppTest`` flow on ``pages/Rent_Gradient_v2.py`` (before analysis, Chiang Khong offline demo,
   filtering at 80% in both linear and quantile modes, PNG & stats views, and UI lock).
"""
from __future__ import annotations

import ast
import importlib.util
import json
import re
import sys
import warnings
from collections import OrderedDict
from pathlib import Path

import folium
import networkx as nx
import numpy as np
import pytest
import streamlit_folium as stf
from streamlit.testing.v1 import AppTest

ROOT = Path(__file__).resolve().parents[1]
ORIG_PAGE = ROOT / "pages" / "Rent_Gradient.py"
V2_PAGE = ROOT / "pages" / "Rent_Gradient_v2.py"


def _load_module(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


v2 = _load_module(V2_PAGE, "rent_gradient_v2_filter_under_test")


def _top_level_sources(path: Path) -> dict[str, str]:
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    out: dict[str, str] = {}
    for node in ast.parse(text).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            name = node.name
        elif isinstance(node, ast.Assign):
            name = ",".join(n.id for t in node.targets for n in ast.walk(t) if isinstance(n, ast.Name))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            name = node.target.id
        else:
            continue
        start = min([node.lineno] + [d.lineno for d in getattr(node, "decorator_list", [])])
        out[name] = "\n".join(line.rstrip() for line in lines[start - 1:node.end_lineno])
    return out


def _grid_graph(n: int = 7, step_deg: float = 0.001, lat0: float = 20.24, lon0: float = 100.41) -> nx.MultiDiGraph:
    g = nx.MultiDiGraph()
    g.graph["crs"] = "epsg:4326"
    for r in range(n):
        for c in range(n):
            idx = r * n + c
            g.add_node(idx, y=lat0 + r * step_deg, x=lon0 + c * step_deg)
    for r in range(n):
        for c in range(n):
            u = r * n + c
            if c + 1 < n:
                v = r * n + (c + 1)
                length = 110.0 + 7.0 * ((r + c) % 4)
                g.add_edge(u, v, 0, length=length, name=f"ถนนแนวนอน {r}", highway="residential")
                g.add_edge(v, u, 0, length=length, name=f"ถนนแนวนอน {r}", highway="residential")
            if r + 1 < n:
                v = (r + 1) * n + c
                length = 115.0 + 5.0 * ((r * 2 + c) % 5)
                g.add_edge(u, v, 0, length=length, name=f"ถนนแนวตั้ง {c}", highway="secondary")
                g.add_edge(v, u, 0, length=length, name=f"ถนนแนวตั้ง {c}", highway="secondary")
    return g


def _make_ss_ctx(graph: nx.MultiDiGraph | None = None, **show_overrides):
    graph = graph or _grid_graph(7)
    net = v2.build_segment_network(graph)
    result = v2.analyse_network(net, radii=(400.0, None), with_choice=True)
    meta = {"source": "test", "lat": 20.243, "lon": 100.413, "radius_m": 2000.0, "network": "drive"}
    show = {key: v2.StateManager._DEFAULTS.get(key) for key in v2.SHOW_KEYS}
    show.update({"ss_palette": v2.DEFAULT_PALETTE, "ss_scale": "linear", "ss_thick": True, "ss_topn": 10})
    show.update(show_overrides)
    mask = v2._display_mask(net, meta)
    ss_view = v2.SpaceSyntaxView(
        net=net, meta=meta, result=result, mask=mask, display=v2.ss_display(show, result),
    )
    return v2.Ctx(
        markers=[],
        colors=dict(v2.StateManager._DEFAULTS[v2.StateManager.K_COLORS]),
        iso=None,
        inter=None,
        net=None,
        rent=None,
        anchor=None,
        anchor_closeness=None,
        evidence=None,
        show=show,
        center=(20.243, 100.413),
        ss=ss_view,
        cache=OrderedDict(),
        scenario=None,
    )


def test_original_rent_gradient_is_untouched_and_v2_only_modifies_space_syntax_filter():
    orig = _top_level_sources(ORIG_PAGE)
    curr = _top_level_sources(V2_PAGE)
    expected_modified = {
        "SESSION_KEYS_TO_SAVE",
        "KEEP_ALIVE_KEYS",
        "_SETTING_CHECKS",
        "StateManager",
        "SS_DISPLAY_KEYS",
        "SpaceSyntaxView",
        "ss_display",
        "ss_payload",
        "legend_space_syntax",
        "_options_space_syntax",
        "view_space_syntax",
    }
    expected_added = {"_clamp_min_score", "_ss_filter_range_labels", "ss_score_mask"}

    missing = set(orig) - set(curr)
    assert not missing, f"unexpectedly dropped from Rent_Gradient_v2.py: {missing}"
    added = set(curr) - set(orig)
    assert added == expected_added, f"unexpected top-level additions: {added ^ expected_added}"
    changed = {name for name in orig if orig[name] != curr[name]}
    assert changed == expected_modified, f"unexpectedly modified symbols: {changed ^ expected_modified}"


def test_ss_score_mask_filters_80_to_100_and_removes_0_to_79_without_nan_warnings():
    scores = np.array([0.0, 45.2, 79.0, 79.94, 79.99, 80.0, 80.1, 95.5, 100.0, np.nan, 99.0])
    mask = np.array([True, True, True, True, True, True, True, True, True, True, False])

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        m0 = v2.ss_score_mask(mask, scores, 0)
        m80 = v2.ss_score_mask(mask, scores, 80)
        m100 = v2.ss_score_mask(mask, scores, 100)
    assert caught == []

    # 0% keeps the entire display mask unchanged (including disconnected NaN segments inside mask)
    assert np.array_equal(m0, mask)

    # 80% keeps only segments inside mask with score >= 80 (80..100) and removes 0..79 (and NaN, and outside-mask)
    expected_80 = np.array([False, False, False, False, False, True, True, True, True, False, False])
    assert np.array_equal(m80, expected_80)
    assert float(scores[m80].min()) >= 80.0 and float(scores[m80].max()) <= 100.0

    # 100% keeps only score >= 100 inside mask
    expected_100 = np.array([False, False, False, False, False, False, False, False, True, False, False])
    assert np.array_equal(m100, expected_100)


def test_80_percent_filter_removes_0_to_79_lines_and_pins_while_preserving_original_colours():
    ctx_all = _make_ss_ctx(ss_min_score=0, ss_topn=25)
    ctx_80 = _make_ss_ctx(ss_min_score=80, ss_topn=25)

    p_all = v2.ss_payload(ctx_all)
    p_80 = v2.ss_payload(ctx_80)

    # Full-network 0–100 scores and hex colours must NOT be stretched/rescaled when filtering
    assert np.array_equal(p_all["scaled"]["score"], p_80["scaled"]["score"], equal_nan=True)
    assert np.array_equal(p_all["columns"]["color"], p_80["columns"]["color"])

    rows_all = json.loads(p_all["rows_json"])
    rows_80 = json.loads(p_80["rows_json"])
    assert 0 < len(rows_80) < len(rows_all)

    # Every remaining map polyline must have score in [80, 100]; all 0–79 segments were removed
    shown_scores = [row[2][1] for row in rows_80]
    assert all(80.0 <= s <= 100.0 for s in shown_scores), shown_scores
    removed_count = int((p_all["scaled"]["score"][ctx_all.ss.mask] < 80.0).sum())
    assert len(rows_all) - len(rows_80) == removed_count

    # Every top-N marker pin on the map must also be >= 80 (no pin floating on a removed 0–79 segment)
    assert all(80.0 <= pin["score"] <= 100.0 for pin in p_80["top"])

    # Legend reports the active filter without hardcoded text hex colours (respects light/dark MAP_CHROME_CSS)
    legend_all = v2.legend_space_syntax(ctx_all)
    legend_80 = v2.legend_space_syntax(ctx_80)
    assert "กรองคะแนน" not in legend_all
    assert "กรองคะแนน 80–100 (ลบ 0–79)" in legend_80
    assert not re.search(r"(?<![-\w])color:\s*#", legend_80)

    # Verify both Folium HTML and st_folium render the layer cleanly into Leaflet JS
    fmap = v2.build_base_map(ctx_80)
    drawn, warns = v2.render_layers(ctx_80, fmap)
    folium.LayerControl().add_to(fmap)
    assert warns == [] and any(layer.id == "space_syntax" for layer in drawn)
    html = fmap.get_root().render()
    encoded_title = json.dumps("🧭 Space Syntax (ไล่สีตามคะแนน)")
    assert encoded_title in html and "L.polyline" in html and "คะแนน (0–100):" in html
    js_result = stf._generate_leaflet_string(fmap)
    leaflet_js = js_result[0] if isinstance(js_result, tuple) else js_result
    assert encoded_title in leaflet_js and "L.polyline" in leaflet_js


def test_ss_min_score_config_round_trip_and_validation(monkeypatch):
    state = {}
    monkeypatch.setattr(v2.st, "session_state", state)
    monkeypatch.setattr(v2, "_remote_payload", lambda: None)
    v2.StateManager.initialize()
    assert state["ss_min_score"] == 0
    assert "ss_min_score" in v2.SESSION_KEYS_TO_SAVE
    assert "ss_min_score" in v2.KEEP_ALIVE_KEYS
    assert "ss_min_score" in v2.SHOW_KEYS

    state["ss_min_score"] = 80
    exported = json.loads(v2.StateManager.export_config())
    assert exported["settings"]["ss_min_score"] == 80

    state["ss_min_score"] = 0
    assert v2.StateManager.import_config(exported) == []
    assert state["ss_min_score"] == 80

    # Invalid values are skipped and do not corrupt session state
    for bad_val in (-5, 105, "80%", True, None):
        skipped = v2.StateManager.import_config({"settings": {"ss_min_score": bad_val}})
        assert "ss_min_score" in skipped
        assert state["ss_min_score"] == 80


def _run_v2_app():
    import rent_gradient_v2_filter_under_test
    rent_gradient_v2_filter_under_test.main()


def test_apptest_space_syntax_filter_80_percent_end_to_end(monkeypatch):
    if not v2.BUNDLED_CACHE_ZIP.exists():
        pytest.skip("Geoapify_Map/osmnx_cache.zip not present")

    rendered_maps: list[folium.Map] = []
    monkeypatch.setattr(v2.StateManager, "_load_remote_defaults", staticmethod(lambda defaults: []))
    monkeypatch.setattr(v2, "st_folium", lambda m, *a, **k: rendered_maps.append(m) or {})

    at = AppTest.from_function(_run_v2_app, default_timeout=120)
    at.session_state["ss_radii"] = ["800 m"]
    at.session_state["ss_choice"] = False
    at.run(timeout=120)
    assert not at.exception

    # Slider is already available under 🧭 Space Syntax before running analysis
    assert at.slider(key="ss_min_score").value == 0

    # Run offline Chiang Khong demo
    demo_btn = next(b for b in at.button if "ตัวอย่างเชียงของ" in b.label)
    demo_btn.click().run(timeout=180)
    assert not at.exception and not at.error

    def current_ss_rows(fmap: folium.Map) -> list:
        for child in fmap._children.values():
            if isinstance(child, folium.FeatureGroup) and child.layer_name == "🧭 Space Syntax (ไล่สีตามคะแนน)":
                for sub in child._children.values():
                    if type(sub).__name__ == "CompactLines":
                        return json.loads(sub.rows_json)
        raise AssertionError("Space Syntax CompactLines not found on rendered map")

    rows_0 = current_ss_rows(rendered_maps[-1])
    assert len(rows_0) > 100
    assert any(r[2][1] < 80.0 for r in rows_0)

    # Track analyse_network calls: moving the filter slider must NOT recompute Space Syntax
    analyse_calls = []
    orig_analyse = v2.analyse_network
    monkeypatch.setattr(v2, "analyse_network", lambda *a, **k: analyse_calls.append(1) or orig_analyse(*a, **k))

    # Set filter to 80% in Linear mode -> only 80..100 remain, 0..79 removed
    at.slider(key="ss_min_score").set_value(80).run(timeout=120)
    assert not at.exception and analyse_calls == []
    assert any("แสดงคะแนน **80–100** (ลบ 0–79 ออก)" in c.value for c in at.caption)
    rows_80_linear = current_ss_rows(rendered_maps[-1])
    assert 0 < len(rows_80_linear) < len(rows_0)
    assert all(80.0 <= r[2][1] <= 100.0 for r in rows_80_linear)

    # Switch to Quantile mode at 80% -> top 20% of segments (80..100 percentile), 0..79 removed
    at.radio(key="ss_scale").set_value("quantile").run(timeout=120)
    assert not at.exception and analyse_calls == []
    rows_80_quantile = current_ss_rows(rendered_maps[-1])
    assert 0 < len(rows_80_quantile) < len(rows_0)
    assert all(80.0 <= r[2][1] <= 100.0 for r in rows_80_quantile)

    # Unticking and reticking the layer checkbox remembers ss_min_score == 80
    at.checkbox(key="show_space_syntax").uncheck().run(timeout=120)
    at.checkbox(key="show_space_syntax").check().run(timeout=120)
    assert at.slider(key="ss_min_score").value == 80

    # Check Space Syntax views below the map (stats + PNG) with 80% filter active
    at.radio(key="analytics_view").set_value("space_syntax").run(timeout=120)
    assert not at.exception
    seg_metric = next(m for m in at.metric if "Segment (แสดง / ทั้งหมด)" in m.label)
    assert seg_metric.value.startswith(f"{len(rows_80_quantile):,} /")

    at.radio(key="ss_view").set_value("png").run(timeout=120)
    assert not at.exception

    # Locking UI disables ss_min_score slider
    at.toggle(key="ui_locked").set_value(True).run(timeout=120)
    assert at.slider(key="ss_min_score").disabled
