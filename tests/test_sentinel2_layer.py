"""Tests for the Sentinel-2 L1C True Color map layer (Date: Single + Date: Mosaic)."""
from __future__ import annotations

from collections import OrderedDict
from datetime import date
import importlib.util
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import folium
import pytest
import streamlit_folium as stf
from streamlit.testing.v1 import AppTest

ROOT = Path(__file__).resolve().parents[1]
PAGE = ROOT / "pages" / "Rent_Gradient.py"


def _load_page():
    name = "rent_gradient_sentinel2_under_test"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, PAGE)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


rg = _load_page()


def _make_ctx(**show_overrides):
    show = {key: rg.StateManager._DEFAULTS.get(key) for key in rg.SHOW_KEYS}
    show.update(show_overrides)
    return rg.Ctx(
        markers=[],
        colors=dict(rg.StateManager._DEFAULTS[rg.StateManager.K_COLORS]),
        iso=None,
        inter=None,
        net=None,
        rent=None,
        anchor=None,
        anchor_closeness=None,
        evidence=None,
        show=show,
        center=(20.22129, 100.40199),
        ss=None,
        cache=OrderedDict(),
        scenario=None,
    )


def _mock_state(monkeypatch):
    store = {}
    monkeypatch.setattr(rg.st, "session_state", store)
    monkeypatch.setattr(rg, "_remote_payload", lambda: None)
    rg.StateManager.initialize()
    return store


def test_sentinel2_layer_is_registered_first_and_wired_into_state():
    assert rg.LAYERS[0].id == "sentinel2"
    layer = rg.LAYERS[0]
    assert layer.group == "บริบท & overlay"
    assert layer.show_key == "show_sentinel2"
    assert layer.draw is rg.draw_sentinel2
    assert layer.options is rg._options_sentinel2
    assert layer.legend is rg.legend_sentinel2

    defaults = rg.StateManager._DEFAULTS
    assert defaults["show_sentinel2"] is False
    assert defaults["sentinel2_source"] == "esri_l1c"
    assert defaults["sentinel2_date_mode"] == "single"
    assert defaults["sentinel2_cloud_max"] == 30
    assert defaults["sentinel2_opacity"] == 1.0
    assert defaults["sentinel2_cdse_layer"] == "1_TRUE-COLOR"

    for key in rg.SENTINEL2_OPTION_KEYS:
        assert key in defaults, key
        assert key in rg.KEEP_ALIVE_KEYS, key
        assert key in rg.SHOW_KEYS, key

    # Secret hygiene: personal CDSE instance ID must not be written into shared config bundles
    assert "sentinel2_cdse_instance_id" not in rg.SESSION_KEYS_TO_SAVE
    assert "sentinel2_scene_oid" not in rg.SESSION_KEYS_TO_SAVE
    assert {
        "show_sentinel2", "sentinel2_source", "sentinel2_date_mode", "sentinel2_date",
        "sentinel2_mosaic_from", "sentinel2_mosaic_to", "sentinel2_cloud_max",
        "sentinel2_mosaic_order", "sentinel2_opacity", "sentinel2_cdse_layer",
    } <= set(rg.SESSION_KEYS_TO_SAVE)


def test_sentinel2_date_parsing_range_and_config_validation(monkeypatch):
    assert rg._parse_iso_date("2026-11-29") == date(2026, 11, 29)
    assert rg._parse_iso_date("2015-06-23") == date(2015, 6, 23)
    assert rg._parse_iso_date("2015-06-22") is None  # before Sentinel-2A launch
    assert rg._parse_iso_date("2026/11/29") is None
    assert rg._parse_iso_date("not-a-date") is None
    assert rg._parse_iso_date("") is None

    # Reversed Mosaic dates are automatically normalized
    start_d, end_d = rg._sentinel2_effective_range("2026-12-20", "2026-11-01", today=date(2026, 12, 29))
    assert (start_d, end_d) == (date(2026, 11, 1), date(2026, 12, 20))

    # Default Mosaic range is 60 days ending today
    d0, d1 = rg._sentinel2_effective_range("", "", today=date(2026, 12, 29))
    assert (d0, d1) == (date(2026, 10, 30), date(2026, 12, 29))

    # Import / export validation
    state = _mock_state(monkeypatch)
    good = {
        "show_sentinel2": True,
        "sentinel2_source": "pc_l2a",
        "sentinel2_date_mode": "mosaic",
        "sentinel2_date": "2026-11-29",
        "sentinel2_mosaic_from": "2026-10-01",
        "sentinel2_mosaic_to": "2026-12-29",
        "sentinel2_cloud_max": 25,
        "sentinel2_mosaic_order": "most_recent",
        "sentinel2_opacity": 0.75,
        "sentinel2_cdse_layer": "1_TRUE-COLOR",
    }
    assert rg.StateManager.import_config({"settings": good}) == []
    for k, v in good.items():
        assert state[k] == v

    exported = json.loads(rg.StateManager.export_config())
    for k, v in good.items():
        assert exported["settings"][k] == v

    bad = {
        "sentinel2_source": "unknown",
        "sentinel2_date_mode": "weekly",
        "sentinel2_date": "bad-date",
        "sentinel2_mosaic_from": "2010-01-01",
        "sentinel2_mosaic_to": "99-99-99",
        "sentinel2_cloud_max": 150,
        "sentinel2_mosaic_order": "random",
        "sentinel2_opacity": 0.01,
    }
    skipped = set(rg.StateManager.import_config({"settings": bad}))
    assert skipped == set(bad)


def test_esri_l1c_params_for_single_and_mosaic_modes():
    today = date(2026, 12, 29)

    # 1. Single mode — auto-latest pass within 90 days
    cfg_auto = rg._sentinel2_config({"sentinel2_date_mode": "single", "sentinel2_date": "", "sentinel2_cloud_max": 30}, today=today)
    p_auto = rg.build_sentinel2_esri_params(cfg_auto, today=today)
    mr_auto = json.loads(p_auto["mosaicRule"])
    rf = json.loads(p_auto["renderingRule"])
    assert rf["rasterFunction"] == "Stretch" and rf["rasterFunctionArguments"]["DRA"] is False
    assert mr_auto["sortField"] == "acquisitiondate" and mr_auto["ascending"] is False
    assert "cloudcover <= 0.3" in mr_auto["where"]
    assert "," in p_auto["time"]

    # 2. Single mode — explicit calendar date
    cfg_day = rg._sentinel2_config({"sentinel2_date_mode": "single", "sentinel2_date": "2026-11-29"}, today=today)
    p_day = rg.build_sentinel2_esri_params(cfg_day, today=today)
    t0, t1 = rg._sentinel2_time_bounds_ms(date(2026, 11, 29), date(2026, 11, 29))
    assert p_day["time"] == f"{t0},{t1}"
    assert json.loads(p_day["mosaicRule"])["where"] == "category = 1"

    # 3. Single mode — locked raster OID from scene picker
    cfg_oid = rg._sentinel2_config({"sentinel2_date_mode": "single", "sentinel2_date": "2026-11-29", "sentinel2_scene_oid": 29388762}, today=today)
    p_oid = rg.build_sentinel2_esri_params(cfg_oid, today=today)
    assert "time" not in p_oid
    assert json.loads(p_oid["mosaicRule"]) == {"mosaicMethod": "esriMosaicLockRaster", "lockRasterIds": [29388762]}

    # 4. Mosaic mode — least_cc, most_recent, least_recent
    for order, field, asc in [
        ("least_cc", "cloudcover", True),
        ("most_recent", "acquisitiondate", False),
        ("least_recent", "acquisitiondate", True),
    ]:
        cfg_m = rg._sentinel2_config({
            "sentinel2_date_mode": "mosaic",
            "sentinel2_mosaic_from": "2026-10-01",
            "sentinel2_mosaic_to": "2026-12-04",
            "sentinel2_cloud_max": 20,
            "sentinel2_mosaic_order": order,
        }, today=today)
        p_m = rg.build_sentinel2_esri_params(cfg_m, today=today)
        mr_m = json.loads(p_m["mosaicRule"])
        mt0, mt1 = rg._sentinel2_time_bounds_ms(date(2026, 10, 1), date(2026, 12, 4))
        assert p_m["time"] == f"{mt0},{mt1}"
        assert mr_m["sortField"] == field and mr_m["ascending"] is asc
        assert "cloudcover <= 0.2" in mr_m["where"]


def test_esri_layer_renders_in_folium_and_st_folium_with_layer_control():
    ctx = _make_ctx(
        show_sentinel2=True,
        sentinel2_source="esri_l1c",
        sentinel2_date_mode="single",
        sentinel2_date="2026-11-29",
        sentinel2_opacity=0.85,
    )
    m = folium.Map(location=list(ctx.center), zoom_start=14)
    drawn, warnings = rg.render_layers(ctx, m)
    assert warnings == []
    assert [l.id for l in drawn] == ["sentinel2"]
    folium.LayerControl().add_to(m)

    layer_obj = next(c for c in m._children.values() if isinstance(c, rg._ArcGISImageTileLayer))
    assert layer_obj.overlay is True
    assert layer_obj.layer_name == "Sentinel-2 L1C True Color"
    assert layer_obj.options["opacity"] == 0.85
    assert layer_obj.options["maxNativeZoom"] == 15

    # Full Folium HTML rendering
    html = m.get_root().render()
    assert "sentinel.arcgis.com/arcgis/rest/services/Sentinel2/ImageServer/exportImage" in html
    assert "Sentinel-2 L1C True Color" in html
    assert "getTileUrl" in html

    # streamlit-folium rendering uses _template.module.script directly and rewrites _id
    js, _ = stf._generate_leaflet_string(m)
    assert f"var {layer_obj.get_name()} = (function" in js
    assert f'"{layer_obj.layer_name}"' in js and layer_obj.get_name() in js
    assert "exportImage" in js


def test_cdse_wms_source_sanitizes_id_and_builds_single_and_mosaic_wms():
    # Full URL pasted by user extracts instance ID cleanly; malicious input rejected
    assert rg._sanitize_cdse_instance_id("https://sh.dataspace.copernicus.eu/ogc/wms/abc12345-6789-0def?foo=1") == "abc12345-6789-0def"
    assert rg._sanitize_cdse_instance_id("bad/../id") == ""

    # Missing instance ID fails gracefully via render_layers warning
    ctx_missing = _make_ctx(show_sentinel2=True, sentinel2_source="cdse_wms", sentinel2_cdse_instance_id="")
    m0 = folium.Map()
    drawn0, warnings0 = rg.render_layers(ctx_missing, m0)
    assert drawn0 == [] and len(warnings0) == 1 and "Instance ID" in warnings0[0]

    # Single mode with valid Instance ID
    ctx_s = _make_ctx(
        show_sentinel2=True,
        sentinel2_source="cdse_wms",
        sentinel2_cdse_instance_id="11112222-3333-4444-5555-666677778888",
        sentinel2_cdse_layer="1_TRUE-COLOR",
        sentinel2_date_mode="single",
        sentinel2_date="2026-12-29",
        sentinel2_cloud_max=30,
        sentinel2_opacity=0.9,
    )
    wms_s = rg.draw_sentinel2(ctx_s)
    assert isinstance(wms_s, folium.WmsTileLayer)
    assert wms_s.url == "https://sh.dataspace.copernicus.eu/ogc/wms/11112222-3333-4444-5555-666677778888"
    assert wms_s.options["layers"] == "1_TRUE-COLOR"
    assert wms_s.options["TIME"] == "2026-12-29/2026-12-29"
    assert wms_s.options["MAXCC"] == "30"
    assert wms_s.options["PRIORITY"] == "mostRecent"
    assert wms_s.options["opacity"] == 0.9

    # Mosaic mode with valid Instance ID
    ctx_m = _make_ctx(
        show_sentinel2=True,
        sentinel2_source="cdse_wms",
        sentinel2_cdse_instance_id="11112222-3333-4444-5555-666677778888",
        sentinel2_date_mode="mosaic",
        sentinel2_mosaic_from="2026-10-01",
        sentinel2_mosaic_to="2026-12-29",
        sentinel2_cloud_max=15,
        sentinel2_mosaic_order="least_cc",
    )
    wms_m = rg.draw_sentinel2(ctx_m)
    assert wms_m.options["TIME"] == "2026-10-01/2026-12-29"
    assert wms_m.options["MAXCC"] == "15"
    assert wms_m.options["PRIORITY"] == "leastCC"


def test_planetary_computer_source_single_and_mosaic_mocked(monkeypatch):
    monkeypatch.setattr(
        rg, "_pc_find_single_item",
        lambda lat, lon, d, cc: {"id": "S2C_MSIL2A_20261219_TEST", "date": "2026-12-19", "cloud": 8.9},
    )
    monkeypatch.setattr(
        rg, "_pc_register_mosaic",
        lambda f_s, t_s, cc, order: "pc1.mock.searchid123",
    )

    ctx_s = _make_ctx(
        show_sentinel2=True, sentinel2_source="pc_l2a", sentinel2_date_mode="single",
        sentinel2_date="2026-12-19", sentinel2_opacity=0.8,
    )
    tile_s = rg.draw_sentinel2(ctx_s)
    assert isinstance(tile_s, folium.TileLayer)
    assert "item=S2C_MSIL2A_20261219_TEST" in tile_s.tiles
    assert tile_s.options["opacity"] == 0.8

    ctx_m = _make_ctx(
        show_sentinel2=True, sentinel2_source="pc_l2a", sentinel2_date_mode="mosaic",
        sentinel2_mosaic_from="2026-10-01", sentinel2_mosaic_to="2026-12-29",
    )
    tile_m = rg.draw_sentinel2(ctx_m)
    assert isinstance(tile_m, folium.TileLayer)
    assert "/mosaic/pc1.mock.searchid123/tiles/WebMercatorQuad/{z}/{x}/{y}@1x" in tile_m.tiles

    # No matching scene produces clean warning via render_layers
    monkeypatch.setattr(rg, "_pc_find_single_item", lambda *a: None)
    drawn, warnings = rg.render_layers(ctx_s, folium.Map())
    assert drawn == [] and len(warnings) == 1 and "ไม่พบภาพ Sentinel-2" in warnings[0]


def test_copernicus_browser_deep_link_and_legend():
    cfg_single = rg._sentinel2_config({"sentinel2_date_mode": "single", "sentinel2_date": "2026-12-29", "sentinel2_cloud_max": 30})
    url_s = rg.build_copernicus_browser_url(20.22129, 100.40199, cfg_single)
    q_s = parse_qs(urlparse(url_s).query)
    assert q_s["datasetId"] == ["S2_L1C_CDAS"]
    assert q_s["layerId"] == ["1_TRUE_COLOR"]
    assert q_s["dateMode"] == ["SINGLE"]
    assert q_s["fromTime"] == ["2026-12-29T00:00:00.000Z"]
    assert q_s["cloudCoverage"] == ["30"]
    assert "visualizationUrl" not in q_s

    cfg_auto = rg._sentinel2_config({"sentinel2_date_mode": "single", "sentinel2_date": ""})
    q_a = parse_qs(urlparse(rg.build_copernicus_browser_url(20.22129, 100.40199, cfg_auto)).query)
    assert q_a["date"] == ["latest"] and q_a["dateMode"] == ["SINGLE"]

    cfg_mosaic = rg._sentinel2_config({
        "sentinel2_date_mode": "mosaic",
        "sentinel2_mosaic_from": "2026-10-01",
        "sentinel2_mosaic_to": "2026-12-29",
        "sentinel2_mosaic_order": "least_cc",
        "sentinel2_cloud_max": 25,
    })
    q_m = parse_qs(urlparse(rg.build_copernicus_browser_url(20.22129, 100.40199, cfg_mosaic)).query)
    assert q_m["dateMode"] == ["MOSAIC"]
    assert q_m["mosaickingOrder"] == ["leastCC"]
    assert q_m["fromTime"] == ["2026-10-01T00:00:00.000Z"]
    assert q_m["toTime"] == ["2026-12-29T23:59:59.999Z"]

    leg_s = rg.legend_sentinel2(_make_ctx(sentinel2_date_mode="single", sentinel2_date="2026-11-29", sentinel2_cloud_max=30))
    assert "Sentinel-2 L1C True Color" in leg_s and "Single · 2026-11-29" in leg_s
    leg_m = rg.legend_sentinel2(_make_ctx(
        sentinel2_date_mode="mosaic", sentinel2_mosaic_from="2026-10-01", sentinel2_mosaic_to="2026-12-29",
    ))
    assert "Mosaic · 2026-10-01 → 2026-12-29" in leg_m


def test_streamlit_apptest_single_and_mosaic_controls(monkeypatch):
    rendered = []
    # Mock remote HTTP so AppTest stays completely offline and deterministic
    fake_scenes_payload = {
        "features": [
            {"attributes": {"objectid": 29388762, "acquisitiondate": 1795924959000, "cloudcover": 0.0, "productname": "S2C_MSIL1C_20261129"}},
            {"attributes": {"objectid": 29376960, "acquisitiondate": 1795492961000, "cloudcover": 0.0858, "productname": "S2B_MSIL1C_20261124"}},
        ]
    }

    def fake_get(url, *args, **kwargs):
        if "Sentinel2/ImageServer/query" in str(url):
            return SimpleNamespace(status_code=200, json=lambda: fake_scenes_payload)
        return SimpleNamespace(status_code=404, json=lambda: {})

    import requests
    monkeypatch.setattr(requests, "get", fake_get)
    monkeypatch.setattr(stf, "st_folium", lambda m, **kw: rendered.append(m) or {})

    at = AppTest.from_file(str(PAGE), default_timeout=20).run()
    assert not at.exception and not at.error
    # Hidden by default
    assert at.checkbox(key="show_sentinel2").value is False
    assert not any(r.key == "sentinel2_date_mode" for r in at.radio)

    # Tick Sentinel-2 layer → Date: Single controls appear & layer renders on map
    at.checkbox(key="show_sentinel2").check().run()
    assert not at.exception and not at.error
    assert at.radio(key="sentinel2_date_mode").value == "single"
    assert at.slider(key="sentinel2_cloud_max").value == 30
    assert at.slider(key="sentinel2_opacity").value == 1.0
    m_single = rendered[-1]
    s2_layers = [c for c in m_single._children.values() if getattr(c, "layer_name", "") == "Sentinel-2 L1C True Color"]
    assert len(s2_layers) == 1

    # Switch to Date: Mosaic → Mosaic range & priority controls appear & layer updates
    at.radio(key="sentinel2_date_mode").set_value("mosaic").run()
    assert not at.exception and not at.error
    assert at.selectbox(key="sentinel2_mosaic_order").value == "least_cc"
    at.slider(key="sentinel2_cloud_max").set_value(15).run()
    at.slider(key="sentinel2_opacity").set_value(0.75).run()
    at.selectbox(key="sentinel2_mosaic_order").set_value("most_recent").run()
    assert not at.exception and not at.error

    m_mosaic = rendered[-1]
    s2_m = next(c for c in m_mosaic._children.values() if getattr(c, "layer_name", "") == "Sentinel-2 L1C True Color")
    assert s2_m.options["opacity"] == 0.75
    assert "cloudcover+%3C%3D+0.15" in s2_m.export_url or "cloudcover%20%3C%3D%200.15" in s2_m.export_url
    assert "acquisitiondate" in s2_m.export_url
