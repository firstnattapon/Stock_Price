"""Tests for pages/Rent_Gradient_v2.py — Space Syntax filter + stable–fast refactor equivalence & UI lock.

Verifies:
1. ``pages/Rent_Gradient.py`` is 100% untouched, every pure UI function & config constant in
   ``Rent_Gradient_v2.py`` is byte-identical to ``Rent_Gradient.py``, and every modified/added top-level
   symbol is accounted for in a strict AST ledger.
2. ``ss_score_mask`` keeps 0–100 at 0%, keeps 80–100 and removes 0–79 at 80%, handles NaN without warnings,
   and respects the study-area display mask.
3. ``draw_space_syntax`` / ``ss_payload`` / ``legend_space_syntax`` preserve original 0–100 scores & colours
   (no rescaling of the filtered subset), remove 0–79 polylines and pins, render inside ``st_folium``,
   and never re-run ``analyse_network`` when the filter slider moves.
4. ``ss_min_score`` persists through config export/import with range validation and survives widget hiding.
5. Compiled/vectorized fast kernels (``HAS_FAST=True``) match pure-Python fallback (``HAS_FAST=False``) and
   original ``pages/Rent_Gradient.py`` within 1e-12 / bit-exact across Space Syntax, Road Scenario, Shortcut,
   CBD Anchor, Network Centrality, Closeness, Rent Rings/Nodes, KML parsing, and Evidence rasters.
6. Monkeypatch bypass guards, Jinja2 token immunity, empty-GeoJSON ``st_folium`` stability, isolated Python 3.12
   ``spec_from_file_location`` loading, non-mutation of cached features, and multi-threaded safety.
7. Full Streamlit ``AppTest`` flow on ``pages/Rent_Gradient_v2.py``.
"""
from __future__ import annotations

import ast
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
import importlib.util
import json
from pathlib import Path
import re
import subprocess
import sys
import warnings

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
orig_mod = _load_module(ORIG_PAGE, "rent_gradient_orig_reference_for_v2")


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
                # Asymmetric reverse edge to verify MultiDiGraph.to_undirected() overwrite parity
                g.add_edge(v, u, 0, length=length + (0.25 if (r + c) % 3 == 0 else 0.0),
                           name=f"ถนนแนวนอน {r}", highway="residential")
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


# Ledger of every top-level symbol in Rent_Gradient_v2.py that intentionally differs from Rent_Gradient.py
SS_FILTER_MODIFIED = {
    "SESSION_KEYS_TO_SAVE": "adds ss_min_score persistence",
    "KEEP_ALIVE_KEYS": "keeps ss_min_score alive when options panel collapses",
    "_SETTING_CHECKS": "validates ss_min_score in [0, 100]",
    "StateManager": "adds ss_min_score default=0",
    "SS_DISPLAY_KEYS": "includes ss_min_score in display snapshot",
    "SpaceSyntaxView": "documents min_score display field",
    "ss_display": "clamps ss_min_score into display dict",
    "ss_payload": "filters polylines & top-N pins by ss_min_score with two-tier cached row JSON",
    "legend_space_syntax": "shows active score filter range caption when min_score > 0",
    "_options_space_syntax": "renders 0–100% minimum score slider",
    "view_space_syntax": "applies ss_min_score to summary/PNG/GeoJSON and caches histogram/CSV/GeoJSON via lru_get",
}
SS_FILTER_ADDED = {
    "_clamp_min_score": "clamps percentage filter to int 0..100",
    "_ss_filter_range_labels": "formats kept/removed range labels",
    "ss_score_mask": "NaN-safe score threshold mask combined with display mask",
}

FAST_STABLE_MODIFIED = {
    "_remote_payload": "pools HTTP connection via rent_gradient_fast.http_get",
    "anchor_study_polygon": "vectorized shapely.transform (identical polygon, zero deprecation warning)",
    "find_cbd_anchors": "parallel Numba anchor_dijkstra_fast with monkeypatch guard on csgraph_dijkstra",
    "_component_axes": "single-pass Numba parcel_label_stats_fast second moments",
    "_parcel_cells": "single-pass Numba parcel_label_stats_fast area/perimeter/edge/moments",
    "_classify_colors": "parallel Numba classify_colors_fast nearest-legend + 3x3 majority vote",
    "_WEB_MERCATOR": "reuses pre-built pyproj Transformer from rent_gradient_fast",
    "_WEB_MERCATOR_INV": "reuses pre-built inverse pyproj Transformer from rent_gradient_fast",
    "fetch_wms_image": "pools WMS HTTP connection via rent_gradient_fast.http_get",
    "_legend_lut": "memoizes 32,768-entry 5-bit RGB LUT via cached_legend_lut",
    "_plan_tile_shares": "single-pass Numba plan_tile_shares_fast classifier & histogram",
    "build_rent_nodes_geojson": "vectorized haversine_km_batch distance & rent prediction",
    "ring_coverage_areas_km2": "vectorized shapely.transform + reused outer buffer",
    "count_nodes_per_ring": "vectorized haversine_km_batch ring assignment",
    "safe_fetch_isochrone": "pools API HTTP connection via rent_gradient_fast.http_get",
    "download_github_bundle": "pools GitHub HTTP connection via rent_gradient_fast.http_get",
    "compute_weighted_closeness": "parallel Numba exact & pivot Dijkstra with csgraph_dijkstra monkeypatch guard",
    "_compute_centrality_impl": "undirected_length_graph + Numba 1-core Brandes edge betweenness + plasma LUT",
    "build_segment_network": "vectorized polyline stats via polyline_stats_batch",
    "_assemble_segment_network": "compiled Numba segment transition builder via build_transitions_fast",
    "_subtree_sums": "compiled Numba subtree_sums_fast",
    "_local_pass": "parallel Numba binary-heap ss_local_pass_fast with exact pairwise summation",
    "_global_pass": "parallel Numba binary-heap ss_global_component_fast + Brandes choice accumulation",
    "gradient_hex": "vectorized LUT RGB-to-hex formatting",
    "segments_geojson": "pre-rounded coordinate views & direct column lists",
    "add_new_roads": "compiled flat-piece coordinate extraction via network_flat_pieces_fast",
    "delta_hex": "vectorized diverging LUT RGB-to-hex formatting",
    "suggest_shortcut": "compiled Numba candidate pair search via shortcut_best_pair_fast",
    "_parse_coordinates": "C-level np.fromstring KML coordinate parser via parse_kml_coordinates_fast",
    "lru_get": "32-entry session LRU cache capacity for multi-parameter views",
    "line_rows": "hoisted JSON encoder & escape loop",
    "point_rows": "hoisted JSON encoder & escape loop",
    "CompactLines": "_FastTemplate zero-Jinja2 renderer compatible with Folium and st_folium",
    "CompactPoints": "_FastTemplate zero-Jinja2 renderer compatible with Folium and st_folium",
    "ViewMemory": "_FastTemplate zero-Jinja2 renderer compatible with Folium and st_folium",
    "LayerToggleAll": "_FastTemplate zero-Jinja2 renderer compatible with Folium and st_folium",
    "LegendBox": "_FastTemplate zero-Jinja2 renderer preserving exact original 6px spacer HTML",
    "draw_rent_rings": "guards empty ring feature list against Folium GeoJsonTooltip assertion crash",
    "draw_golden": "guards empty golden_spots feature list against Folium GeoJsonTooltip assertion crash",
    "draw_railway": "uses cached _CompactRailway renderer instead of 11,663-feature folium.GeoJson",
    "ss_line_rows": "vectorized coordinate cache + active-index loop",
    "draw_space_syntax": "escapes '{' as '&#123;' in marker tooltips for Branca/Jinja2 safety",
    "scenario_payload": "reuses cached flat coordinate JSON fragments",
    "add_basemap": "uses _RawElement instead of Jinja2 folium.Element",
    "build_base_map": "uses _RawElement for MAP_CHROME_CSS and TOOLTIP_STYLE",
    "_render_sidebar_anchor_panel": "caches Anchor JSON download string via lru_get (100% identical widgets/labels)",
    "_evidence_summary": "caches Evidence JSON download string via lru_get (100% identical widgets/labels)",
    "view_road_scenario": "caches scenario CSV bytes via lru_get (100% identical widgets/labels)",
    "perform_calculation": "copies cached isochrone feature dicts/properties instead of mutating cache in-place",
    "load_bundled_graph": "memoizes read-only bundled Chiang Khong MultiDiGraph across sessions when unpatched",
    "_ss_load_network": "memoizes read-only demo SegmentNetwork across sessions when unpatched",
}
FAST_STABLE_ADDED = {
    "_RawElement": "zero-Jinja2 Branca Element subclass",
    "_FastTemplateModule": "st_folium-compatible module shim exposing .script and .html callables",
    "_FastTemplate": "zero-Jinja2 template wrapper for MacroElement subclasses",
    "_tooltip_js_block": "direct JS tooltip builder avoiding Jinja2 template parsing",
    "_CompactRailway": "compact Leaflet canvas/SVG renderer for 11,663 KML railway features",
    "_build_railway_compact": "converts parsed KML GeoJSON into compact line/point JSON + searchable hidden text",
    "_ORIG_PARSE_KML": "reference to unpatched _parse_kml_to_geojson for monkeypatch detection",
    "_railway_cached_bundle": "@st.cache_data bundle caching pre-encoded compact railway JSON",
    "_ORIG_LOAD_GRAPH_BYTES": "reference to unpatched _load_graph_bytes for monkeypatch detection",
    "_load_bundled_graph_uncached": "raw bundled zip loader passed to process-wide memoizer",
    "_ORIG_LOAD_BUNDLED_GRAPH": "reference to unpatched load_bundled_graph for monkeypatch detection",
    "_ORIG_BUILD_SEGMENT_NETWORK": "reference to unpatched build_segment_network for monkeypatch detection",
}

# Pure UI functions & configuration constants that MUST remain 100% byte-identical to Rent_Gradient.py
LOCKED_IDENTICAL_UI_AND_CONFIG = {
    "PAGE_CONFIG", "DEFAULT_CONFIG", "ANCHOR_CONFIG", "NETWORK_CONFIG", "PARCEL_CONFIG",
    "EVIDENCE_CONFIG", "RENT_CONFIG", "ANALYSIS_CONFIG", "ROAD_SCENARIO_CONFIG", "OVERPASS_CONFIG",
    "MAP_STYLES", "MAP_CHROME_CSS", "TOOLTIP_STYLE", "LAYERS", "VIEWS", "STAGES",
    "render_header", "render_metrics_row", "render_sidebar",
    "_render_sidebar_config_section", "_render_sidebar_marker_input", "_render_sidebar_marker_list",
    "_render_sidebar_network_panel", "_render_sidebar_rent_panel", "_render_sidebar_isochrone_settings",
    "_render_sidebar_layers_panel", "_render_sidebar_space_syntax_panel", "_render_sidebar_road_scenario_panel",
    "_options_road_scenario", "legend_road_scenario", "legend_stack", "_legend_swatch_row",
    "_build_bid_rent_figure", "_build_golden_spots_df", "_summary_row", "_render_help",
    "_render_scenario_help", "view_curve", "view_rings", "view_gold", "view_marks", "view_theory",
    "render_views", "render_map", "main",
}


def test_original_rent_gradient_is_untouched_and_v2_only_modifies_space_syntax_filter():
    git_diff = subprocess.run(
        ["git", "diff", "--", str(ORIG_PAGE)], cwd=ROOT, capture_output=True, text=True, check=False,
    )
    if git_diff.returncode == 0:
        assert git_diff.stdout == "", "pages/Rent_Gradient.py must remain 100% untouched!"

    orig = _top_level_sources(ORIG_PAGE)
    curr = _top_level_sources(V2_PAGE)

    expected_modified = set(SS_FILTER_MODIFIED) | set(FAST_STABLE_MODIFIED)
    expected_added = set(SS_FILTER_ADDED) | set(FAST_STABLE_ADDED)

    missing = set(orig) - set(curr)
    assert not missing, f"unexpectedly dropped from Rent_Gradient_v2.py: {missing}"
    added = set(curr) - set(orig)
    assert added == expected_added, f"unexpected top-level additions: {added ^ expected_added}"
    changed = {name for name in orig if orig[name] != curr[name]}
    assert changed == expected_modified, f"unexpectedly modified symbols: {changed ^ expected_modified}"

    # Strict UI & Config lock: every pure UI renderer and constant must be byte-for-byte identical
    for symbol in sorted(LOCKED_IDENTICAL_UI_AND_CONFIG):
        assert symbol in orig and symbol in curr, f"missing locked UI/config symbol: {symbol}"
        assert orig[symbol] == curr[symbol], f"UI/config symbol drifted from Rent_Gradient.py: {symbol}"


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


def test_fast_kernels_match_pure_python_and_orig_page_for_space_syntax_and_scenario(monkeypatch):
    graph = _grid_graph(7)
    mask_fn = lambda net: np.ones(net.n_segments, dtype=bool)

    fast_net = v2.build_segment_network(graph)
    orig_net = orig_mod.build_segment_network(graph)
    fast_res = {k: v2.analyse_network(fast_net, kind=k, radii=(400.0, None), with_choice=True)
                for k in ("angular", "topological", "metric")}
    orig_res = {k: orig_mod.analyse_network(orig_net, kind=k, radii=(400.0, None), with_choice=True)
                for k in ("angular", "topological", "metric")}
    fast_sc = v2.suggest_shortcut(fast_net, mask_fn(fast_net))
    orig_sc = orig_mod.suggest_shortcut(orig_net, mask_fn(orig_net))
    assert fast_sc == orig_sc

    p0 = (float(fast_net.seg_mid_lonlat[0, 1]), float(fast_net.seg_mid_lonlat[0, 0]))
    p1 = (float(fast_net.seg_mid_lonlat[-1, 1]), float(fast_net.seg_mid_lonlat[-1, 0]))
    road_spec = [{"name": "ถนนตัดใหม่ทดสอบ", "points": fast_sc["points"] if fast_sc else [p0, p1]}]
    fast_scn = v2.add_new_roads(fast_net, road_spec)
    orig_scn = orig_mod.add_new_roads(orig_net, road_spec)
    fast_scn_res = v2.analyse_network(fast_scn.net, kind="angular", radii=(400.0, None), with_choice=True)
    orig_scn_res = orig_mod.analyse_network(orig_scn.net, kind="angular", radii=(400.0, None), with_choice=True)
    fast_cmp = v2.compare_scenario(
        fast_net, fast_res["angular"], mask_fn(fast_net),
        fast_scn, fast_scn_res, mask_fn(fast_scn.net), "integration", "n", "linear",
    )
    orig_cmp = orig_mod.compare_scenario(
        orig_net, orig_res["angular"], mask_fn(orig_net),
        orig_scn, orig_scn_res, mask_fn(orig_scn.net), "integration", "n", "linear",
    )

    monkeypatch.setattr(v2, "HAS_FAST", False)
    py_net = v2.build_segment_network(graph)
    py_res = {k: v2.analyse_network(py_net, kind=k, radii=(400.0, None), with_choice=True)
              for k in ("angular", "topological", "metric")}

    for ref_net in (orig_net, py_net):
        assert np.array_equal(fast_net.seg_len, ref_net.seg_len)
        assert np.array_equal(fast_net.seg_bend_deg, ref_net.seg_bend_deg)
        assert np.array_equal(fast_net.seg_mid_xy, ref_net.seg_mid_xy)
        assert np.array_equal(fast_net.tr_from, ref_net.tr_from)
        assert np.array_equal(fast_net.tr_to, ref_net.tr_to)
        assert np.array_equal(fast_net.tr_deflection_deg, ref_net.tr_deflection_deg)

    for ref_res in (orig_res, py_res):
        for k in ("angular", "topological", "metric"):
            for rkey in ("400", "n"):
                assert np.array_equal(fast_res[k].nc[rkey], ref_res[k].nc[rkey])
                assert np.allclose(fast_res[k].td[rkey], ref_res[k].td[rkey], rtol=0, atol=1e-11, equal_nan=True)
                assert np.allclose(fast_res[k].choice[rkey], ref_res[k].choice[rkey], rtol=0, atol=1e-11, equal_nan=True)
                assert np.allclose(fast_res[k].integration[rkey], ref_res[k].integration[rkey], rtol=0, atol=1e-11, equal_nan=True)
                assert np.allclose(fast_res[k].choice_norm[rkey], ref_res[k].choice_norm[rkey], rtol=0, atol=1e-11, equal_nan=True)

    assert np.array_equal(fast_scn.parent, orig_scn.parent)
    assert np.array_equal(fast_scn.is_new, orig_scn.is_new)
    assert np.allclose(fast_cmp["after"], orig_cmp["after"], rtol=0, atol=1e-11, equal_nan=True)
    assert np.allclose(fast_cmp["score_after"], orig_cmp["score_after"], rtol=0, atol=1e-11, equal_nan=True)


def test_fast_kernels_match_orig_page_for_anchor_centrality_closeness_rent_and_evidence(monkeypatch):
    graph = _grid_graph(6)
    center = (20.2425, 100.4125)
    monkeypatch.setattr(v2, "_fetch_osm_graph", lambda wkt, nt="drive": (graph, True, None))
    monkeypatch.setattr(orig_mod, "_fetch_osm_graph", lambda wkt, nt="drive": (graph, True, None))

    fast_anchors = v2.find_cbd_anchors(graph, center, 1500.0)
    orig_anchors = orig_mod.find_cbd_anchors(graph, center, 1500.0)
    for obj in ("composite", "closeness"):
        assert fast_anchors[obj]["anchor"]["node_id"] == orig_anchors[obj]["anchor"]["node_id"]
        assert fast_anchors[obj]["anchor"]["score"] == pytest.approx(orig_anchors[obj]["anchor"]["score"], abs=1e-12)
        assert fast_anchors[obj]["stability"] == orig_anchors[obj]["stability"]

    u_fast = v2._fast.undirected_length_graph(graph)
    u_orig = graph.to_undirected()
    fast_close_exact, m_fe = v2.compute_weighted_closeness(u_fast)
    orig_close_exact, m_oe = orig_mod.compute_weighted_closeness(u_orig)
    assert m_fe == m_oe == "exact-scipy"
    for k, val in orig_close_exact.items():
        assert fast_close_exact[k] == pytest.approx(val, abs=1e-12)

    with monkeypatch.context() as mp:
        mp.setitem(v2.NETWORK_CONFIG, "closeness_exact_threshold", 5)
        mp.setitem(v2.NETWORK_CONFIG, "closeness_k_pivots", 10)
        mp.setitem(orig_mod.NETWORK_CONFIG, "closeness_exact_threshold", 5)
        mp.setitem(orig_mod.NETWORK_CONFIG, "closeness_k_pivots", 10)
        fast_close_piv, m_fp = v2.compute_weighted_closeness(u_fast)
        orig_close_piv, m_op = orig_mod.compute_weighted_closeness(u_orig)
    assert m_fp == m_op == "pivot-approx"
    for k, val in orig_close_piv.items():
        assert fast_close_piv[k] == pytest.approx(val, abs=1e-12)

    poly_wkt = "POLYGON ((100.40 20.23, 100.43 20.23, 100.43 20.26, 100.40 20.26, 100.40 20.23))"
    fast_cent = v2._compute_centrality_impl(poly_wkt, "drive")
    orig_cent = orig_mod._compute_centrality_impl(poly_wkt, "drive")
    assert len(fast_cent["edges"]["features"]) == len(orig_cent["edges"]["features"])
    for f1, f2 in zip(fast_cent["edges"]["features"], orig_cent["edges"]["features"]):
        assert f1["geometry"] == f2["geometry"]
        assert f1["properties"]["color"] == f2["properties"]["color"]
        assert f1["properties"]["betweenness"] == pytest.approx(f2["properties"]["betweenness"], abs=1e-12)
        assert f1["properties"]["stroke_weight"] == pytest.approx(f2["properties"]["stroke_weight"], abs=1e-12)
    assert len(fast_cent["golden_spots"]) == len(orig_cent["golden_spots"])
    for g1, g2 in zip(fast_cent["golden_spots"], orig_cent["golden_spots"]):
        assert g1["node_id"] == g2["node_id"]
        assert g1["score"] == pytest.approx(g2["score"], abs=1e-12)

    # Rent nodes, ring coverage areas, and ring node counts
    fast_rnodes = v2.build_rent_nodes_geojson(fast_cent["nodes"], center[0], center[1], 1000.0, 0.35, 3.0)
    orig_rnodes = orig_mod.build_rent_nodes_geojson(orig_cent["nodes"], center[0], center[1], 1000.0, 0.35, 3.0)
    assert fast_rnodes == orig_rnodes

    cov_geo = {"type": "Polygon", "coordinates": [[[100.40, 20.23], [100.43, 20.23], [100.43, 20.26], [100.40, 20.26], [100.40, 20.23]]]}
    fast_areas = v2.ring_coverage_areas_km2(cov_geo, center[0], center[1], 0.5, 4)
    orig_areas = orig_mod.ring_coverage_areas_km2(cov_geo, center[0], center[1], 0.5, 4)
    assert np.allclose(fast_areas, orig_areas, rtol=0, atol=1e-12)

    fast_rc = v2.count_nodes_per_ring(fast_cent["nodes"], center[0], center[1], 0.5, 4)
    orig_rc = orig_mod.count_nodes_per_ring(orig_cent["nodes"], center[0], center[1], 0.5, 4)
    assert fast_rc[0] == orig_rc[0] and fast_rc[2] == orig_rc[2]
    for a, b in zip(fast_rc[1], orig_rc[1]):
        assert np.allclose(a, b, rtol=0, atol=1e-12)

    # Evidence rasters & KML coordinates
    legend, _ = v2.load_cityplan_legend()
    lut = v2._legend_lut(legend, v2.ZONING_COLOR_TOLERANCE)
    rng = np.random.default_rng(19)
    rgba = rng.integers(0, 256, size=(64, 64, 4), dtype=np.uint8)
    rgba[..., 3] = 255
    assert np.array_equal(
        v2._classify_colors(rgba, legend, v2.ZONING_COLOR_TOLERANCE),
        orig_mod._classify_colors(rgba, legend, orig_mod.ZONING_COLOR_TOLERANCE),
    )
    s_fast = v2._plan_tile_shares(rgba, lut, len(legend), cells=4)
    s_orig = orig_mod._plan_tile_shares(rgba, lut, len(legend), cells=4)
    assert np.array_equal(s_fast["shares"], s_orig["shares"])
    assert s_fast["colours"] == s_orig["colours"] and s_fast["red_pixels"] == s_orig["red_pixels"]

    parcel_rgba = np.zeros((128, 128, 4), dtype=np.uint8)
    parcel_rgba[::16, :, :] = [0, 0, 0, 255]
    parcel_rgba[:, ::16, :] = [0, 0, 0, 255]
    p_fast = v2._parcel_cells(parcel_rgba, m_per_px=1.0)
    p_orig = orig_mod._parcel_cells(parcel_rgba, m_per_px=1.0)
    assert p_fast["cell_count"] == p_orig["cell_count"]
    assert np.allclose(p_fast["area_m2"], p_orig["area_m2"], rtol=0, atol=1e-11)
    assert np.allclose(p_fast["aspect"], p_orig["aspect"], rtol=0, atol=1e-11)

    kml_coords = "100.41,20.24,0 100.42,20.25,0\n100.43,20.26"
    assert v2._parse_coordinates(kml_coords) == orig_mod._parse_coordinates(kml_coords)


def test_stability_guards_monkeypatch_jinja2_empty_layers_isolated_load_and_threads(monkeypatch):
    # 1. Monkeypatching csgraph_dijkstra bypasses fast path cleanly
    graph = _grid_graph(4)
    called = []
    real_dijkstra = v2.csgraph_dijkstra
    monkeypatch.setattr(v2, "csgraph_dijkstra", lambda *a, **kw: (called.append(1), real_dijkstra(*a, **kw))[1])
    v2.compute_weighted_closeness(graph.to_undirected())
    assert len(called) >= 1
    called.clear()
    v2.find_cbd_anchors(graph, (20.241, 100.411), 1500.0)
    assert len(called) >= 1

    # 2. Jinja2 special tokens & empty GeoJSON feature lists render safely in Folium & st_folium
    for _, _, data in graph.edges(data=True):
        data["name"] = "ซอย {{ 7*7 }} {% endfor %} {# comment #} <script>x</script>"
    ctx = _make_ss_ctx(graph, ss_topn=3, show_golden_spots=True, show_rent_rings=True)
    ctx = v2.Ctx(**{
        **ctx.__dict__,
        "net": {"golden_spots_geojson": {"type": "FeatureCollection", "features": []}},
        "rent": {
            "rings_geojson": {"type": "FeatureCollection", "features": []},
            "anchor": {"lat": 20.241, "lon": 100.411, "source": "test"},
            "model": {"r0": 1000.0, "lam": 0.35, "is_index": False, "unit_label": "฿/ตร.ม."},
        },
    })
    fmap = v2.build_base_map(ctx)
    v2.ViewMemory("tok").add_to(fmap)
    drawn, warns = v2.render_layers(ctx, fmap)
    assert warns == []
    folium.LayerControl().add_to(fmap)
    v2.LayerToggleAll().add_to(fmap)
    leg = v2.legend_stack(ctx, drawn)
    assert leg is not None
    fmap.get_root().add_child(leg)
    html = fmap.get_root().render()
    assert "<script>x</script>" not in html
    assert "&#123;&#123; 7*7 }}" in html or "{{ 7*7 }}" in html
    js_res = stf._generate_leaflet_string(fmap)
    leaflet_js = js_res[0] if isinstance(js_res, tuple) else js_res
    assert "L.polyline" in leaflet_js and "rg-layer-all" in leaflet_js

    # 3. Isolated spec_from_file_location load without sys.modules registration (Python 3.12 @dataclass safety)
    spec = importlib.util.spec_from_file_location("rg_v2_isolated_no_sys_modules", V2_PAGE)
    isolated = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(isolated)
    assert hasattr(isolated, "SegmentNetwork") and hasattr(isolated, "Ctx")

    # 4. perform_calculation does not mutate cached @st.cache_data feature dicts
    state = dict(v2.StateManager._DEFAULTS)
    state["markers"] = []
    state["api_key"] = "test-key"
    state["time_intervals"] = [5]
    state["travel_mode"] = "drive"
    monkeypatch.setattr(v2.st, "session_state", state)
    cached_feature = {
        "type": "Feature",
        "geometry": {"type": "Polygon", "coordinates": [[[100.0, 20.0], [100.1, 20.0], [100.1, 20.1], [100.0, 20.0]]]},
        "properties": {"value": 300},
    }
    monkeypatch.setattr(v2, "fetch_api_data_cached", lambda *a: ([cached_feature], None))
    monkeypatch.setattr(v2, "perform_rent_gradient", lambda quiet=True: None)
    monkeypatch.setattr(v2.st, "toast", lambda *a, **k: None)
    v2.perform_calculation([(0, {"lat": 20.0, "lng": 100.0, "active": True})])
    assert cached_feature["properties"] == {"value": 300}

    # 5. Concurrent thread safety across Space Syntax and Brandes edge betweenness
    t_graph = _grid_graph(5)
    t_net = v2.build_segment_network(t_graph)
    exp_ss = v2.analyse_network(t_net, kind="angular", radii=(400.0, None), with_choice=True)
    exp_bc = v2._fast.edge_betweenness_for_multigraph(v2._fast.undirected_length_graph(t_graph))

    def _worker(_):
        r = v2.analyse_network(t_net, kind="angular", radii=(400.0, None), with_choice=True)
        b = v2._fast.edge_betweenness_for_multigraph(v2._fast.undirected_length_graph(t_graph))
        return r, b

    with ThreadPoolExecutor(max_workers=6) as pool:
        runs = list(pool.map(_worker, range(12)))
    for r, b in runs:
        for rk in ("400", "n"):
            assert np.array_equal(r.integration[rk], exp_ss.integration[rk], equal_nan=True)
            assert np.array_equal(r.choice_norm[rk], exp_ss.choice_norm[rk], equal_nan=True)
        assert b == exp_bc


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
