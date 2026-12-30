"""Tests for the categorized, collapsed-by-default sidebar in pages/Rent_Gradient.py."""
from __future__ import annotations

import ast
import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest
import streamlit_folium as stf
from streamlit.testing.v1 import AppTest

ROOT = Path(__file__).resolve().parents[1]
PAGE = ROOT / "pages" / "Rent_Gradient.py"


def _load_page():
    name = "rent_gradient_sidebar_under_test"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, PAGE)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


rg = _load_page()

EXPECTED_TOP_EXPANDERS = [
    "📍 ① หมุด & Isochrone CBD",
    "🎯 ② Automated CBD Anchor",
    "🕸️ ③ วิเคราะห์โครงข่าย (Network)",
    "🧭 ④ Space Syntax (การเข้าถึงถนน)",
    "🛣️ ⑤ จำลองถนนตัดใหม่",
    "💰 ⑥ Rent Gradient (Bid-Rent)",
    "🗺️ ชั้นแผนที่ & สไตล์ (Layers)",
    "⚙️ ระบบ · Config · API Key · Cache",
]

EXPECTED_LAYER_SUB_EXPANDERS = [
    "🛣️ โครงข่ายถนน",
    "💰 Rent Gradient",
    "🎯 Automated Anchor",
    "🛰️ บริบท & overlay",
]

EXPECTED_SYSTEM_SUB_EXPANDERS = [
    "🔑 Geoapify API Key",
    "💾 จัดการ Config (Export/Import)",
    "🗄️ จัดการ Cache (OSMnx)",
]


def _direct_sidebar_items(at: AppTest):
    """Direct sidebar children, unwrapping transparent ``st.container()`` slots (not expanders)."""
    items = []
    for child in at.sidebar.children.values():
        if type(child).__name__ == "Block" and child.proto.WhichOneof("type") == "flex_container":
            items.extend(child.children.values())
        else:
            items.append(child)
    return items


def _make_offline_app(monkeypatch, rendered=None) -> AppTest:
    monkeypatch.setattr(rg.StateManager, "_load_remote_defaults", staticmethod(lambda defaults: []))
    monkeypatch.setattr(stf, "st_folium", lambda m, **kw: (rendered.append(m) if rendered is not None else None) or {})
    import requests
    monkeypatch.setattr(requests, "post", lambda *a, **kw: SimpleNamespace(status_code=404, json=lambda: {}))
    monkeypatch.setattr(requests, "get", lambda *a, **kw: SimpleNamespace(status_code=404, json=lambda: {}))

    def app():
        import rent_gradient_sidebar_under_test
        rent_gradient_sidebar_under_test.main()

    return AppTest.from_function(app, default_timeout=60)


def test_every_sidebar_expander_is_collapsed_by_default_in_ast():
    tree = ast.parse(PAGE.read_text(encoding="utf-8"))
    sidebar_fns = {
        node.name: node
        for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and (node.name == "render_sidebar" or node.name.startswith("_render_sidebar_"))
    }
    assert "render_sidebar" in sidebar_fns
    expander_calls = []
    for fn_name, fn_node in sidebar_fns.items():
        for call in ast.walk(fn_node):
            if (
                isinstance(call, ast.Call)
                and isinstance(call.func, ast.Attribute)
                and isinstance(call.func.value, ast.Name)
                and call.func.value.id == "st"
                and call.func.attr == "expander"
            ):
                kw = {k.arg: k.value for k in call.keywords if k.arg}
                assert "expanded" in kw, f"{fn_name} st.expander must explicitly set expanded=False"
                assert isinstance(kw["expanded"], ast.Constant) and kw["expanded"].value is False, (
                    f"{fn_name} st.expander must default to expanded=False"
                )
                expander_calls.append((fn_name, call.lineno))
    assert len(expander_calls) >= 10


def test_sidebar_is_categorized_and_all_expanders_start_hidden(monkeypatch):
    rendered = []
    at = _make_offline_app(monkeypatch, rendered=rendered).run()
    assert not at.exception and not at.error

    # Inspect direct top-level elements of the sidebar (unwrapping layout Block slots, not expanders)
    direct = _direct_sidebar_items(at)
    assert [type(item).__name__ for item in direct] == [
        "Header",
        "Toggle",
        "Markdown", "Expander", "Expander",
        "Markdown", "Expander", "Expander", "Expander", "Expander",
        "Markdown", "Expander", "Expander",
    ]
    assert direct[0].value == "⚙️ การตั้งค่า"
    assert direct[1].key == "ui_locked"
    assert [item.label for item in direct if type(item).__name__ == "Expander"] == EXPECTED_TOP_EXPANDERS

    # Layers expander contains the 4 organized layer groups
    layers_exp = next(exp for exp in direct if getattr(exp, "label", None) == "🗺️ ชั้นแผนที่ & สไตล์ (Layers)")
    assert [
        child.label for child in layers_exp.children.values() if type(child).__name__ == "Expander"
    ] == EXPECTED_LAYER_SUB_EXPANDERS

    # System expander contains API Key, Config, and Cache sub-expanders
    system_exp = next(exp for exp in direct if getattr(exp, "label", None) == "⚙️ ระบบ · Config · API Key · Cache")
    assert [
        child.label for child in system_exp.children.values() if type(child).__name__ == "Expander"
    ] == EXPECTED_SYSTEM_SUB_EXPANDERS

    # Every single expander in the sidebar (top-level + nested) starts collapsed (expanded=False)
    all_expanders = list(at.sidebar.expander)
    assert len(all_expanders) == (
        len(EXPECTED_TOP_EXPANDERS) + len(EXPECTED_LAYER_SUB_EXPANDERS) + len(EXPECTED_SYSTEM_SUB_EXPANDERS)
    )
    assert all(exp.proto.expanded is False for exp in all_expanders), [
        (exp.label, exp.proto.expanded) for exp in all_expanders if exp.proto.expanded
    ]


def test_categorized_sidebar_controls_stay_reachable_and_respect_lock(monkeypatch):
    at = _make_offline_app(monkeypatch).run()
    assert not at.exception

    # All expected controls live in their organized expanders and are unlocked initially
    assert not at.text_input(key="api_key").disabled
    assert not at.text_input(key="manual_coords").disabled
    assert not at.text_input(key="anchor_center_input").disabled
    assert not at.selectbox(key="map_style_name").disabled
    assert not at.checkbox(key="show_sentinel2").disabled

    # Toggling lock disables controls across every category
    at.toggle(key="ui_locked").set_value(True).run()
    assert not at.exception
    assert at.text_input(key="api_key").disabled
    assert at.text_input(key="manual_coords").disabled
    assert at.text_input(key="anchor_center_input").disabled
    assert at.selectbox(key="map_style_name").disabled
    assert at.checkbox(key="show_sentinel2").disabled
    assert at.slider(key="ss_radius_m").disabled
    assert at.text_area(key="ss_new_roads").disabled
