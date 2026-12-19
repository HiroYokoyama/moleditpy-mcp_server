"""Regression tests for bugs found in the full debug audit (3.0.1)."""

from __future__ import annotations

import http.client
import json
import os
import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from conftest import load_module, mock_optional_imports


@pytest.fixture(scope="module")
def srv():
    with mock_optional_imports():
        return load_module("server.py")


@pytest.fixture(scope="module")
def bridge_mod():
    with mock_optional_imports():
        return load_module("bridge.py")


@pytest.fixture(scope="module")
def rec():
    with mock_optional_imports():
        return load_module("recovery.py")


# ---------------------------------------------------------------------------
# server.py regressions
# ---------------------------------------------------------------------------


def test_write_sandbox_file_falls_back_when_os_link_denied(srv, tmp_path, monkeypatch):
    target = tmp_path / "out.txt"
    monkeypatch.setattr(
        os, "link", MagicMock(side_effect=PermissionError(5, "Access denied"))
    )
    srv._write_sandbox_file(target, "hello", overwrite=False)
    assert target.read_text(encoding="utf-8") == "hello"

    # Exclusive fallback must still refuse an existing file.
    with pytest.raises(FileExistsError):
        srv._write_sandbox_file(target, "overwrite attempt", overwrite=False)
    assert target.read_text(encoding="utf-8") == "hello"


def test_write_text_file_rejects_missing_or_null_content(srv, tmp_path):
    bridge = MagicMock()
    bridge.call.return_value = {
        "base_dir": str(tmp_path),
        "allowed_extensions": [".txt"],
    }
    for args in ({"path": "a.txt"}, {"path": "a.txt", "content": None}):
        res = srv.dispatch_tool(bridge, "write_text_file", args)
        assert res.get("isError") is True
        assert not (tmp_path / "a.txt").exists()


def test_find_files_respects_allowed_extensions(srv, tmp_path):
    (tmp_path / "mol.xyz").write_text("1\n\nH 0 0 0\n", encoding="utf-8")
    (tmp_path / "secret.env").write_text("TOKEN=1\n", encoding="utf-8")
    bridge = MagicMock()
    bridge.call.return_value = {
        "base_dir": str(tmp_path),
        "allowed_extensions": [".xyz"],
        "read_roots": [],
    }
    res = srv.dispatch_tool(bridge, "find_files", {"root": "files", "pattern": "*"})
    text = res["content"][0]["text"]
    assert "mol.xyz" in text
    assert "secret.env" not in text


def test_run_grep_marks_adjacent_matches_with_colon(srv, tmp_path):
    (tmp_path / "a.py").write_text("zero\nhit1\nhit2\nthree\n", encoding="utf-8")
    out = srv.run_grep(tmp_path, tmp_path, pattern="hit", context=2)
    assert "a.py:2: hit1" in out
    assert "a.py:3: hit2" in out
    assert "a.py-1- zero" in out
    assert "a.py-4- three" in out


def test_slice_lines_empty_file_and_bool_rejection(srv):
    assert srv._slice_lines("", 1, None) == "[lines 0-0 of 0]\n"
    with pytest.raises(ValueError, match="integer"):
        srv._slice_lines("a\nb\n", True, None)
    with pytest.raises(ValueError, match="integer"):
        srv._slice_lines("a\nb\n", 1, False)


def test_hostname_rejects_trailing_junk_after_ipv6_bracket(srv):
    assert srv._hostname("[::1]:7891") == "::1"
    assert srv._hostname("[::1]") == "::1"
    assert srv._hostname("[::1]evil.com") == ""
    assert srv._hostname("[::1") == ""


def test_yaml_scalar_and_frontmatter_comments(srv):
    assert srv._yaml_scalar('"my-skill" # trailing comment') == "my-skill"
    assert srv._yaml_scalar("'my-skill' # trailing comment") == "my-skill"
    fm = srv.parse_frontmatter(
        "---\n"
        'name: "demo-skill" # comment\n'
        "description: hello\n"
        "metadata:\n"
        "# comment before child\n"
        "  author: test\n"
        "---\n"
        "body\n"
    )
    assert fm["name"] == "demo-skill"
    assert fm["metadata"] == {"author": "test"}


def test_scan_skill_checks_size_before_reading_bytes(srv, tmp_path, monkeypatch):
    skill_dir = tmp_path / "huge-skill"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text(
        "---\nname: huge-skill\ndescription: desc\n---\nbody\n", encoding="utf-8"
    )
    big = skill_dir / "big.txt"
    big.write_bytes(b"x" * 10)
    monkeypatch.setattr(srv, "_SKILL_MAX_BYTES", 5)

    real_read_bytes = Path.read_bytes

    def fail_on_big(self):
        if self == big:
            raise AssertionError(
                "read_bytes must not be called on oversized skill file"
            )
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", fail_on_big)
    assert srv._scan_skill(skill_dir) is None


def test_modern_protocol_routing_and_session_header(srv):
    # Unknown future version with Mcp-Method must be classified modern -> -32022.
    msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    hdrs = {"mcp-protocol-version": "2029-01-01", "mcp-method": "tools/list"}
    assert srv.is_modern_request(msg, hdrs) is True
    err = srv.validate_modern_request(msg, hdrs, mode="auto")
    assert err is not None and err["code"] == -32022

    # Legacy version in modern framing must be rejected even in auto mode.
    hdrs_legacy = {"mcp-protocol-version": "2024-11-05", "mcp-method": "tools/list"}
    assert srv.is_modern_request(msg, hdrs_legacy) is True
    err2 = srv.validate_modern_request(msg, hdrs_legacy, mode="auto")
    assert err2 is not None and err2["code"] == -32022

    # In modern-only mode, error responses must not emit Mcp-Session-Id and
    # initialize must be refused.
    bridge = MagicMock()
    server = srv.MCPHttpServer(
        bridge,
        server_name="MCP Server",
        server_version="3.0.1",
        port=0,
        auth_token="t" * 32,
        protocol_mode="modern",
    )
    server.start()
    try:
        assert server.port > 0
        conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
        try:
            conn.request(
                "POST",
                "/mcp",
                body=b"{not-json",
                headers={
                    "Authorization": "Bearer " + "t" * 32,
                    "Content-Type": "application/json",
                },
            )
            resp = conn.getresponse()
            resp.read()
            assert "Mcp-Session-Id" not in resp.headers

            init_body = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "initialize",
                    "params": {
                        "_meta": {
                            "io.modelcontextprotocol/protocolVersion": "2026-07-28"
                        }
                    },
                }
            ).encode()
            conn.request(
                "POST",
                "/mcp",
                body=init_body,
                headers={
                    "Authorization": "Bearer " + "t" * 32,
                    "Content-Type": "application/json",
                    "MCP-Protocol-Version": "2026-07-28",
                    "Mcp-Method": "initialize",
                },
            )
            resp2 = conn.getresponse()
            payload2 = json.loads(resp2.read())
            assert resp2.status == 404
            assert payload2["error"]["code"] == -32601
            assert "Mcp-Session-Id" not in resp2.headers
        finally:
            conn.close()
    finally:
        server.stop()


# ---------------------------------------------------------------------------
# bridge.py regressions
# ---------------------------------------------------------------------------


def test_resolve_in_package_refuses_unc_and_absolute_before_resolve(
    bridge_mod, tmp_path
):
    with pytest.raises(ValueError, match="Network"):
        bridge_mod._resolve_in_package(tmp_path, r"\\attacker.example\share\file.py")
    with pytest.raises(ValueError, match="outside"):
        bridge_mod._resolve_in_package(tmp_path, str(tmp_path / "other.py"))


def test_xyz_charge_override_clears_always_ask_when_charge_omitted(bridge_mod):
    io_mgr = MagicMock()
    settings = {"always_ask_charge": True, "skip_chemistry_checks": True}
    mw = MagicMock()
    mw.io_manager = io_mgr
    mw.init_manager.settings = settings
    ctx = MagicMock()
    ctx.get_main_window.return_value = mw

    with bridge_mod._xyz_charge_override(ctx, charge=None, skip=False):
        assert settings["always_ask_charge"] is False
        assert settings["skip_chemistry_checks"] is False

    assert settings["always_ask_charge"] is True
    assert settings["skip_chemistry_checks"] is True


def test_run_python_catches_system_exit(bridge_mod):
    ctx = MagicMock()
    ctx.get_setting.return_value = "allow"
    with pytest.raises(RuntimeError, match="SystemExit"):
        bridge_mod._run_python(ctx, {"code": "import sys; sys.exit(2)"})


def test_set_bond_colors_pops_none_and_validates_types(bridge_mod):
    ctx = MagicMock()
    store = {0: "#FF0000", 1: "#00FF00"}
    v3d = MagicMock()
    v3d._plugin_bond_color_overrides = store
    v3d.set_3d_style = MagicMock()
    ctx.get_main_window.return_value.view_3d_manager = v3d

    bridge_mod._set_bond_colors(ctx, {"bond_colors": {"0": None, "1": "#0000FF"}})
    assert 0 not in store
    assert store[1] == "#0000FF"

    with pytest.raises(ValueError, match="dict"):
        bridge_mod._set_bond_colors(ctx, {"bond_colors": ["not-a-dict"]})


def test_dihedral_deg_rejects_floating_point_collinear_diagonal(bridge_mod):
    with pytest.raises(ValueError, match="collinear"):
        bridge_mod._dihedral_deg([0, 0, 0], [1, 1, 1], [2, 2, 2], [3, 2, 2])


def test_clamp_dimension_rejects_bool_and_preserves_default(bridge_mod):
    assert bridge_mod._clamp_dimension(True, 700) == 700
    assert bridge_mod._clamp_dimension(None, 700) == 700


def test_bridge_close_wakes_running_caller():
    import importlib
    from bridge_qt_stubs import install_bridge_qt_stubs, remove_bridge_qt_stubs

    install_bridge_qt_stubs()
    try:
        bm = importlib.import_module("mcp_server.bridge")
        bridge = bm.MCPBridge(MagicMock())
        ev = threading.Event()
        c = {
            "event": ev,
            "lock": threading.Lock(),
            "state": "running",
            "result": None,
            "error": None,
        }
        bridge._pending = {id(c): c}
        bridge.close()
        assert ev.is_set()
        assert isinstance(c["error"], RuntimeError)
    finally:
        remove_bridge_qt_stubs()


# ---------------------------------------------------------------------------
# recovery.py regression
# ---------------------------------------------------------------------------


def test_read_pending_restart_ignores_corrupt_timestamp(rec, tmp_path, monkeypatch):
    monkeypatch.setenv("MOLEDITPY_MCP_RECOVERY_DIR", str(tmp_path))
    restart_file = tmp_path / rec.RESTART_NAME
    restart_file.write_text(
        json.dumps({"snapshot": "x", "created": "not-a-number"}), encoding="utf-8"
    )
    assert rec.read_pending_restart() is None
    assert not restart_file.exists()
