"""Tests for the MCP Skills extension (io.modelcontextprotocol/skills)."""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from conftest import PKG_DIR, load_module, mock_optional_imports

MODERN = "2026-07-28"
EXT = "io.modelcontextprotocol/skills"
SKILL_URI = "skill://moleditpy-mcp/SKILL.md"
SHIPPED = PKG_DIR / "skills" / "moleditpy-mcp" / "SKILL.md"


@pytest.fixture()
def srv():
    with mock_optional_imports():
        yield load_module("server.py")


def _write_skill(root: Path, name: str, extra: str = "", body: str = "Body\n") -> Path:
    skill_dir = root / name
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_bytes(
        (
            f"---\nname: {name}\ndescription: Does {name} things.\n{extra}---\n{body}"
        ).encode()
    )
    return skill_dir


def _handler(srv_mod: Any, mode: str = "auto") -> Any:
    cls = srv_mod._MCPHandler
    cls.bridge = MagicMock()
    cls.session_id = "test-session"
    cls.server_name = "Test Server"
    cls.server_version = "1.0"
    cls.protocol_mode = mode
    handler = object.__new__(cls)
    handler._authenticated = MagicMock(return_value=True)
    handler.send_response = MagicMock()
    handler.send_header = MagicMock()
    handler.end_headers = MagicMock()
    handler.wfile = MagicMock()
    return handler


def _modern(handler: Any, method: str, **params: Any) -> dict:
    body = dict(params)
    body["_meta"] = {"io.modelcontextprotocol/protocolVersion": MODERN}
    handler.headers = {"mcp-protocol-version": MODERN, "mcp-method": method}
    handler._process({"jsonrpc": "2.0", "id": 7, "method": method, "params": body})
    return json.loads(handler.wfile.write.call_args[0][0])


def _legacy(handler: Any, method: str, **params: Any) -> dict:
    handler.headers = {}
    handler._process({"jsonrpc": "2.0", "id": 7, "method": method, "params": params})
    return json.loads(handler.wfile.write.call_args[0][0])


# ---------------------------------------------------------------------------
# The shipped skill
# ---------------------------------------------------------------------------


def test_the_skill_ships_inside_the_plugin_package():
    # Only mcp_server/ is installed and zipped, so the skill must live there.
    assert SHIPPED.is_file()
    assert not (PKG_DIR.parent / "skills").exists(), "a second copy would drift"


def test_release_config_packages_the_whole_plugin_folder():
    config = json.loads(
        (PKG_DIR.parent / "scripts" / "release-config.json").read_text(encoding="utf-8")
    )
    assert config["package"] == "mcp_server"
    assert not any("skills" in pattern for pattern in config["exclude"])


def test_shipped_skill_is_listed_with_a_correct_manifest(srv):
    result = srv.skills_list_result()
    assert result["ttlMs"] > 0 and result["cacheScope"] == "public"
    assert [s["uri"] for s in result["skills"]] == [SKILL_URI]
    entry = result["skills"][0]
    assert entry["frontmatter"]["name"] == "moleditpy-mcp"
    assert entry["frontmatter"]["description"].startswith("Drive the MoleditPy")
    data = SHIPPED.read_bytes()
    assert entry["resources"] == [
        {
            "uri": SKILL_URI,
            "digest": "sha256:" + hashlib.sha256(data).hexdigest(),
            "size": len(data),
        }
    ]


def test_shipped_frontmatter_matches_a_real_yaml_parser(srv):
    yaml = pytest.importorskip("yaml")
    text = SHIPPED.read_text(encoding="utf-8")
    block = text.split("---", 2)[1]
    assert srv.parse_frontmatter(text) == yaml.safe_load(block)


def test_reading_skill_md_returns_the_bytes_the_manifest_describes(srv):
    entry = srv.skills_get_result({"uri": SKILL_URI})["skill"]
    content = srv.resources_read_result({"uri": SKILL_URI})["contents"][0]
    assert content["uri"] == SKILL_URI
    assert content["mimeType"] == "text/markdown"
    raw = content["text"].encode("utf-8")
    manifest = entry["resources"][0]
    assert manifest["digest"] == "sha256:" + hashlib.sha256(raw).hexdigest()
    assert manifest["size"] == len(raw)


# ---------------------------------------------------------------------------
# Frontmatter parser
# ---------------------------------------------------------------------------

FRONTMATTER_CASES = [
    "---\nname: a\ndescription: plain text here\n---\n",
    "---\nname: a\ndescription: >\n  folded\n  over lines\n\n  new para\n---\n",
    "---\nname: a\ndescription: >-\n  folded\n  stripped\n---\n",
    "---\nname: a\ndescription: |\n  literal\n    indented\n  end\n---\n",
    "---\nname: a\ndescription: |-\n  literal\n  stripped\n---\n",
    '---\nname: \'a\'\ndescription: "quoted: \\"x\\""\nlicense: MIT\n---\n',
    (
        "---\nname: a\ndescription: d # a comment\nmetadata:\n  author: someone\n"
        "  version: 3\n  beta: true\n---\n"
    ),
    "---\r\nname: a\r\ndescription: >\r\n  crlf\r\n  lines\r\n---\r\n",
    "---\nname: a\n# comment line\ndescription: it's fine\nempty:\n---\n",
]


@pytest.mark.parametrize("text", FRONTMATTER_CASES)
def test_frontmatter_parser_agrees_with_pyyaml(srv, text):
    yaml = pytest.importorskip("yaml")
    block = text.replace("\r\n", "\n").split("---\n", 2)[1]
    assert srv.parse_frontmatter(text) == yaml.safe_load(block)


@pytest.mark.parametrize(
    "text",
    [
        "no frontmatter\n",
        "---\nname: a\ndescription: never closed\n",
        "---\nname: a\n- a list item\n---\n",
    ],
)
def test_frontmatter_parser_rejects_what_it_does_not_understand(srv, text):
    with pytest.raises(srv.SkillError):
        srv.parse_frontmatter(text)


# ---------------------------------------------------------------------------
# Scanning a skills folder
# ---------------------------------------------------------------------------


def test_supporting_files_are_in_the_manifest_once_each(srv, tmp_path):
    skill_dir = _write_skill(tmp_path, "demo")
    (skill_dir / "references").mkdir()
    (skill_dir / "references" / "MORE.md").write_text("more\n", encoding="utf-8")
    (skill_dir / "run.py").write_text("print(1)\n", encoding="utf-8")
    entry = srv.skills_list_result(tmp_path)["skills"][0]
    uris = [r["uri"] for r in entry["resources"]]
    assert sorted(uris) == sorted(
        [
            "skill://demo/SKILL.md",
            "skill://demo/references/MORE.md",
            "skill://demo/run.py",
        ]
    )
    assert len(set(uris)) == len(uris)
    for resource in entry["resources"]:
        data = srv.resources_read_result({"uri": resource["uri"]}, tmp_path)
        text = data["contents"][0]["text"].encode("utf-8")
        assert resource["digest"] == "sha256:" + hashlib.sha256(text).hexdigest()
        assert resource["size"] == len(text)
    py = srv.resources_read_result({"uri": "skill://demo/run.py"}, tmp_path)
    assert py["contents"][0]["mimeType"] == "text/x-python"


def test_hidden_files_and_caches_are_not_served(srv, tmp_path):
    skill_dir = _write_skill(tmp_path, "demo")
    (skill_dir / ".secret").write_text("x", encoding="utf-8")
    (skill_dir / "__pycache__").mkdir()
    (skill_dir / "__pycache__" / "a.pyc").write_bytes(b"\0")
    entry = srv.skills_list_result(tmp_path)["skills"][0]
    assert [r["uri"] for r in entry["resources"]] == ["skill://demo/SKILL.md"]


def test_binary_files_are_served_as_a_blob(srv, tmp_path):
    skill_dir = _write_skill(tmp_path, "demo")
    payload = b"\x89PNG\xff\x00\x01"
    (skill_dir / "icon.png").write_bytes(payload)
    content = srv.resources_read_result({"uri": "skill://demo/icon.png"}, tmp_path)[
        "contents"
    ][0]
    assert "text" not in content
    assert base64.b64decode(content["blob"]) == payload
    manifest = srv.skills_get_result({"uri": "skill://demo/SKILL.md"}, tmp_path)
    sizes = {r["uri"]: r["size"] for r in manifest["skill"]["resources"]}
    assert sizes["skill://demo/icon.png"] == len(payload)


@pytest.mark.parametrize(
    "folder, frontmatter_name",
    [
        ("demo", "other"),  # path segment must equal frontmatter name
        ("Bad_Name", "Bad_Name"),  # not a valid skill name
    ],
)
def test_skills_with_an_invalid_name_are_skipped(
    srv, tmp_path, folder, frontmatter_name
):
    skill_dir = tmp_path / folder
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text(
        f"---\nname: {frontmatter_name}\ndescription: d\n---\n", encoding="utf-8"
    )
    assert srv.skills_list_result(tmp_path)["skills"] == []


def test_a_broken_skill_does_not_hide_the_others(srv, tmp_path):
    _write_skill(tmp_path, "good")
    bad = tmp_path / "bad"
    bad.mkdir()
    (bad / "SKILL.md").write_text("no frontmatter\n", encoding="utf-8")
    (tmp_path / "nosk").mkdir()  # a folder without SKILL.md
    uris = [s["uri"] for s in srv.skills_list_result(tmp_path)["skills"]]
    assert uris == ["skill://good/SKILL.md"]


def test_missing_description_skips_the_skill(srv, tmp_path):
    skill_dir = tmp_path / "demo"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text("---\nname: demo\n---\n", encoding="utf-8")
    assert srv.skills_list_result(tmp_path)["skills"] == []


def test_skill_over_the_size_limit_is_skipped(srv, tmp_path, monkeypatch):
    _write_skill(tmp_path, "demo", body="x" * 100)
    monkeypatch.setattr(srv, "_SKILL_MAX_BYTES", 50)
    assert srv.skills_list_result(tmp_path)["skills"] == []


def test_no_skills_folder_means_no_skills(srv, tmp_path):
    assert srv.skills_list_result(tmp_path / "absent")["skills"] == []


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_symlinked_files_are_not_followed(srv, tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("private", encoding="utf-8")
    skills = tmp_path / "skills"
    skill_dir = _write_skill(skills, "demo")
    (skill_dir / "link.txt").symlink_to(outside)
    entry = srv.skills_list_result(skills)["skills"][0]
    assert [r["uri"] for r in entry["resources"]] == ["skill://demo/SKILL.md"]
    with pytest.raises(srv.SkillError):
        srv.resources_read_result({"uri": "skill://demo/link.txt"}, skills)


@pytest.mark.parametrize(
    "uri",
    [
        "skill://moleditpy-mcp/../server.py",
        "skill://moleditpy-mcp/../../README.md",
        "skill://moleditpy-mcp/%2e%2e/server.py",
        "skill://moleditpy-mcp/",
        "skill://moleditpy-mcp",
        "skill://other/SKILL.md",
        "file:///etc/passwd",
        str(SHIPPED),
    ],
)
def test_only_manifest_uris_are_readable(srv, uri):
    with pytest.raises(srv.SkillError):
        srv.resources_read_result({"uri": uri})


@pytest.mark.parametrize("params", [{}, {"uri": ""}, {"uri": 3}, {"uri": None}])
def test_uri_must_be_a_string(srv, params):
    with pytest.raises(srv.SkillError):
        srv.skills_get_result(params)
    with pytest.raises(srv.SkillError):
        srv.resources_read_result(params)


def test_skills_get_requires_the_skill_md_uri(srv, tmp_path):
    skill_dir = _write_skill(tmp_path, "demo")
    (skill_dir / "MORE.md").write_text("m", encoding="utf-8")
    with pytest.raises(srv.SkillError, match="No skill is served"):
        srv.skills_get_result({"uri": "skill://demo/MORE.md"}, tmp_path)


def test_a_changed_file_is_reflected_without_a_restart(srv, tmp_path):
    skill_dir = _write_skill(tmp_path, "demo")
    before = srv.skills_list_result(tmp_path)["skills"][0]["resources"][0]["digest"]
    (skill_dir / "SKILL.md").write_text(
        "---\nname: demo\ndescription: changed\n---\n", encoding="utf-8"
    )
    after = srv.skills_list_result(tmp_path)["skills"][0]
    assert after["resources"][0]["digest"] != before
    assert after["frontmatter"]["description"] == "changed"


def test_resources_list_names_each_skill(srv, tmp_path):
    _write_skill(tmp_path, "demo")
    assert srv.resources_list_result(tmp_path)["resources"] == [
        {
            "uri": "skill://demo/SKILL.md",
            "name": "demo",
            "description": "Does demo things.",
            "mimeType": "text/markdown",
        }
    ]


# ---------------------------------------------------------------------------
# Capabilities and JSON-RPC dispatch
# ---------------------------------------------------------------------------


def test_discover_declares_the_extension_and_resources(srv):
    caps = srv.build_discover_result("auto", "n", "v")["capabilities"]
    assert caps == {"tools": {}, "resources": {}, "extensions": {EXT: {}}}


def test_discover_omits_the_extension_without_skills(srv, monkeypatch, tmp_path):
    monkeypatch.setattr(srv, "_SKILLS_DIR", tmp_path / "absent")
    assert srv.build_discover_result("auto", "n", "v")["capabilities"] == {"tools": {}}


def test_initialize_is_unchanged(srv):
    handler = _handler(srv)
    body = _legacy(handler, "initialize", protocolVersion="2025-06-18")
    assert body["result"]["capabilities"] == {"tools": {}}


def test_modern_skills_list(srv):
    body = _modern(_handler(srv), "skills/list")
    result = body["result"]
    assert result["resultType"] == "complete"
    assert result["ttlMs"] > 0 and result["cacheScope"] == "public"
    assert [s["uri"] for s in result["skills"]] == [SKILL_URI]
    assert "nextCursor" not in result


def test_modern_skills_get_and_read(srv):
    handler = _handler(srv)
    skill = _modern(handler, "skills/get", uri=SKILL_URI)["result"]["skill"]
    assert skill["uri"] == SKILL_URI
    read = _modern(_handler(srv), "resources/read", uri=SKILL_URI)["result"]
    assert read["resultType"] == "complete"
    assert read["contents"][0]["text"] == SHIPPED.read_bytes().decode("utf-8")


@pytest.mark.parametrize("method", ["skills/get", "resources/read"])
def test_unknown_uri_is_invalid_params(srv, method):
    handler = _handler(srv)
    body = _modern(handler, method, uri="skill://nope/SKILL.md")
    assert body["error"]["code"] == -32602
    assert "skill://nope/SKILL.md" in body["error"]["message"]
    assert handler.send_response.call_args[0][0] == 200


def test_resources_list_and_templates(srv):
    listed = _modern(_handler(srv), "resources/list")["result"]["resources"]
    assert [r["uri"] for r in listed] == [SKILL_URI]
    templates = _modern(_handler(srv), "resources/templates/list")["result"]
    assert templates["resourceTemplates"] == []


def test_legacy_clients_can_also_read_the_skill(srv):
    body = _legacy(_handler(srv), "resources/read", uri=SKILL_URI)
    assert body["result"]["contents"][0]["uri"] == SKILL_URI


def test_legacy_only_mode_still_refuses_modern_skills_requests(srv):
    handler = _handler(srv, mode="legacy")
    body = _modern(handler, "skills/list")
    assert body["error"]["code"] == -32022


def test_modern_request_needs_the_mirrored_method_header(srv):
    handler = _handler(srv)
    handler.headers = {"mcp-protocol-version": MODERN, "mcp-method": "skills/get"}
    handler._process(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "skills/list",
            "params": {"_meta": {"io.modelcontextprotocol/protocolVersion": MODERN}},
        }
    )
    body = json.loads(handler.wfile.write.call_args[0][0])
    assert body["error"]["code"] == -32020


# ---------------------------------------------------------------------------
# Real HTTP round trip
# ---------------------------------------------------------------------------


def _post(port: int, method: str, token: str | None, **params: Any):
    params["_meta"] = {"io.modelcontextprotocol/protocolVersion": MODERN}
    headers = {
        "Content-Type": "application/json",
        "MCP-Protocol-Version": MODERN,
        "Mcp-Method": method,
    }
    if token:
        headers["Authorization"] = "Bearer " + token
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request(
            "POST",
            "/mcp",
            body=json.dumps(
                {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
            ),
            headers=headers,
        )
        response = conn.getresponse()
        return response.status, response.read()
    finally:
        conn.close()


def test_http_round_trip_verifies_like_a_host(srv):
    server = srv.MCPHttpServer(MagicMock(), "Skills", "0", port=0)
    server.auth_token = "tok"
    server.start()
    try:
        port = server._httpd.server_address[1]
        status, raw = _post(port, "server/discover", "tok")
        assert status == 200
        assert json.loads(raw)["result"]["capabilities"]["extensions"] == {EXT: {}}

        status, raw = _post(port, "skills/list", "tok")
        assert status == 200
        skills = json.loads(raw)["result"]["skills"]
        for skill in skills:
            # What a host does before loading: fetch each file, check it.
            for resource in skill["resources"]:
                status, raw = _post(port, "resources/read", "tok", uri=resource["uri"])
                assert status == 200
                content = json.loads(raw)["result"]["contents"][0]
                data = content["text"].encode("utf-8")
                assert resource["size"] == len(data)
                assert (
                    resource["digest"] == "sha256:" + hashlib.sha256(data).hexdigest()
                )

        status, _ = _post(port, "skills/list", None)
        assert status == 401
    finally:
        server.stop()
