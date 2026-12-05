"""Tests for the 3.0.0 tool surface: merged tools, legacy aliases, recovery tools."""

from __future__ import annotations

import pytest
from conftest import load_module, make_bridge, mock_optional_imports

MERGED_AWAY = (
    "enter_3d_mode",
    "exit_3d_mode",
    "refresh_ui",
    "refresh_3d_view",
    "fit_2d_view",
    "reset_3d_camera",
    "set_cpk_color_override",
    "reset_cpk_color_override",
    "set_bond_color_override",
    "add_hydrogens",
    "remove_hydrogens",
    "clear_overlay",
    "get_plugin_dir",
    "get_file_io_config",
    "list_app_source_tree",
)
NEW = (
    "set_view_mode",
    "refresh_view",
    "set_color_override",
    "hydrogens",
    "reset_document",
    "restart_app",
    "close_dialogs",
)


@pytest.fixture()
def srv():
    with mock_optional_imports():
        yield load_module("server.py")


VIEW_OPS = {
    op: {"success": True}
    for op in (
        "enter_3d_mode",
        "exit_3d_mode",
        "refresh_3d_view",
        "refresh_ui",
        "fit_2d_view",
        "reset_3d_camera",
    )
}


def ops(bridge):
    return [c.args[0] for c in bridge.call.call_args_list]


def text(result):
    return result["content"][0]["text"]


def test_tool_list(srv):
    names = {t["name"] for t in srv._TOOLS}
    assert set(NEW) <= names
    assert not names & set(MERGED_AWAY)
    assert {t["name"] for t in srv._LEGACY_TOOLS} == set(MERGED_AWAY)
    assert len(srv._TOOLS) == 53


@pytest.mark.parametrize("name", MERGED_AWAY)
def test_legacy_names_still_dispatch(srv, name):
    bridge = make_bridge(
        {
            **VIEW_OPS,
            "highlight_atoms": {},
            "highlight_bonds": {"bonds_colored": 1},
            "reset_cpk_color_override": {"cleared_atoms": 0, "cleared_bonds": 0},
            "add_hydrogens": {"num_atoms": 5},
            "remove_hydrogens": {"num_atoms": 3},
            "clear_overlay": {"removed": 0},
            "get_plugin_dir": {"plugin_dir": "/p"},
            "get_file_io_config": {},
            "list_app_source_tree": {"content": "tree"},
        }
    )
    args = {
        "set_cpk_color_override": {"atom_colors": {"0": "red"}},
        "set_bond_color_override": {"bond_colors": {"0": "red"}},
    }.get(name, {})
    result = srv.dispatch_tool(bridge, name, args)
    assert "Unknown tool" not in text(result)


def test_legacy_boolean_still_validated(srv):
    result = srv.dispatch_tool(
        make_bridge(), "add_hydrogens", {"explicit_only": "false"}
    )
    assert result.get("isError") is True


def test_set_view_mode(srv):
    bridge = make_bridge(VIEW_OPS)
    assert "3D" in text(srv.dispatch_tool(bridge, "set_view_mode", {"mode": "3d"}))
    assert "2D" in text(srv.dispatch_tool(bridge, "set_view_mode", {"mode": "2D"}))
    assert ops(bridge) == ["enter_3d_mode", "exit_3d_mode"]
    assert srv.dispatch_tool(bridge, "set_view_mode", {"mode": "4d"})["isError"]


def test_refresh_view_options(srv):
    bridge = make_bridge(VIEW_OPS)
    srv.dispatch_tool(bridge, "refresh_view", {})
    assert ops(bridge) == ["refresh_3d_view", "refresh_ui"]
    bridge = make_bridge(VIEW_OPS)
    result = srv.dispatch_tool(
        bridge, "refresh_view", {"fit_2d": True, "reset_3d_camera": True}
    )
    assert ops(bridge) == [
        "refresh_3d_view",
        "refresh_ui",
        "fit_2d_view",
        "reset_3d_camera",
    ]
    assert result.get("isError") is not True


def test_set_color_override_resets_then_colors(srv):
    bridge = make_bridge(
        {
            "reset_cpk_color_override": {"cleared_atoms": 2, "cleared_bonds": 1},
            "highlight_atoms": {},
            "highlight_bonds": {"bonds_colored": 1},
        }
    )
    result = srv.dispatch_tool(
        bridge,
        "set_color_override",
        {
            "reset": "all",
            "atom_colors": {"0": "#FF0000"},
            "atom_pair_colors": {"0-1": "blue"},
        },
    )
    assert ops(bridge) == [
        "reset_cpk_color_override",
        "highlight_atoms",
        "highlight_bonds",
    ]
    body = text(result)
    assert "cleared" in body and "1 atom(s)" in body and "1 bond(s)" in body


def test_set_color_override_needs_something(srv):
    result = srv.dispatch_tool(make_bridge(), "set_color_override", {})
    assert result["isError"] is True


def test_set_color_override_error_propagates(srv):
    bridge = make_bridge()
    bridge.call.side_effect = ValueError("no bond between 0 and 5")
    result = srv.dispatch_tool(
        bridge, "set_color_override", {"atom_pair_colors": {"0-5": "red"}}
    )
    assert result["isError"] is True
    assert "no bond" in text(result)


def test_hydrogens(srv):
    bridge = make_bridge(
        {"add_hydrogens": {"num_atoms": 9}, "remove_hydrogens": {"num_atoms": 3}}
    )
    assert "9 atom" in text(srv.dispatch_tool(bridge, "hydrogens", {"action": "add"}))
    assert "3 atom" in text(
        srv.dispatch_tool(bridge, "hydrogens", {"action": "remove"})
    )
    assert srv.dispatch_tool(bridge, "hydrogens", {"action": "strip"})["isError"]


def test_compare_structures_clear_overlay(srv):
    bridge = make_bridge({"clear_overlay": {"removed": 2}})
    result = srv.dispatch_tool(bridge, "compare_structures", {"clear_overlay": True})
    assert ops(bridge) == ["clear_overlay"]
    assert "2 actors" in text(result)


def test_get_app_info_is_one_stop(srv):
    bridge = make_bridge(
        {
            "get_app_info": {
                "app": "MoleditPy",
                "version": "5.4.0",
                "mcp_plugin_version": "3.0.0",
                "stale_qt_errors": {"count": 2, "recent": ["scene.py:10: gone"]},
                "recovery_snapshot": "/r/last_snapshot.pmeprj",
                "dialogs": [
                    {
                        "title": "Unsaved Changes",
                        "kind": "QMessageBox",
                        "modal": True,
                        "error_dialog": False,
                        "text": "Save?",
                    }
                ],
                "document": {"file_path": "/w/a.pmeprj", "unsaved": True, "view": "3d"},
            },
            "get_plugin_dir": {"plugin_dir": "/plugins"},
            "get_file_io_config": {
                "base_dir": "/sandbox",
                "allowed_extensions": [".inp"],
                "read_roots": [],
            },
        }
    )
    body = text(srv.dispatch_tool(bridge, "get_app_info", {}))
    for expected in (
        "5.4.0",
        "Document: /w/a.pmeprj; unsaved changes; view 3D",
        "Plugin directory: /plugins",
        "File I/O base directory: /sandbox",
        "Open dialogs: 1",
        "Unsaved Changes [QMessageBox; modal]: Save?",
        "Stale Qt object errors since start/reset: 2",
        "scene.py:10: gone",
        "Recovery snapshot: /r/last_snapshot.pmeprj",
    ):
        assert expected in body


def test_reset_document_output(srv):
    bridge = make_bridge(
        {
            "reset_document": {
                "success": True,
                "snapshot": "/r/s.pmeprj",
                "file_path": "/w/a.pmeprj",
                "unsaved": True,
                "verified": True,
                "mismatch": [],
                "stale_errors_cleared": 3,
                "closed_error_dialogs": 1,
            }
        }
    )
    body = text(srv.dispatch_tool(bridge, "reset_document", {}))
    assert "Verified" in body and "Cleared 3" in body and "undo history" in body


def test_reset_document_refusal_is_an_error(srv):
    bridge = make_bridge()
    bridge.call.side_effect = ValueError("A dialog is open in MoleditPy ('X').")
    result = srv.dispatch_tool(bridge, "reset_document", {})
    assert result["isError"] is True
    assert "dialog is open" in text(result)


def test_restart_app_output(srv):
    bridge = make_bridge(
        {"restart_app": {"scheduled": True, "snapshot": "/r/s.pmeprj"}}
    )
    body = text(srv.dispatch_tool(bridge, "restart_app", {}))
    assert "restart scheduled" in body and "get_current_molecule" in body


def test_close_dialogs_output_and_arguments(srv):
    bridge = make_bridge(
        {
            "close_dialogs": {
                "closed": [{"title": "Error", "kind": "QMessageBox"}],
                "still_open": [],
            }
        }
    )
    body = text(
        srv.dispatch_tool(
            bridge, "close_dialogs", {"title": "err", "include_modeless": True}
        )
    )
    assert "Closed 1 dialog(s)" in body
    assert bridge.call.call_args.args[1] == {"title": "err", "include_modeless": True}


def test_recovery_tools_are_destructive(srv):
    for name in ("reset_document", "restart_app", "close_dialogs", "hydrogens"):
        tool = next(t for t in srv._TOOLS if t["name"] == name)
        assert tool["annotations"]["destructiveHint"] is True
