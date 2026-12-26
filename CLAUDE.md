# CLAUDE.md — moleditpy-mcp_server

MCP Server plugin for MoleditPy. Exposes the molecular editor's operations via the Model Context Protocol (MCP) over a local HTTP connection, enabling AI assistants (Claude Desktop, etc.) to query and control the editor.

## Installation

Copy (or symlink) `mcp_server/` to the MoleditPy plugin directory:

- **Windows:** `C:\Users\<You>\.moleditpy\plugins\mcp_server\`
- **Linux/macOS:** `~/.moleditpy/plugins/mcp_server/`

No `pip install` is needed — the plugin has no extra dependencies beyond MoleditPy itself: the HTTP server is the standard library's `http.server`, and RDKit/PySide6 come from the host app.

## Running Tests

```bash
# Unit + bridge tests (no MoleditPy install needed)
pytest tests/ -v

# With coverage
pytest tests/ -v --cov=mcp_server --cov-report=term-missing

# Single test file
pytest tests/test_bridge.py -v
```

All tests run headlessly. `tests/conftest.py` mocks PySide6, RDKit, pyvista, and `moleditpy` at the import level via a custom `MetaPathFinder`, so no real MoleditPy install is required for the unit suite.

## Architecture

| Module | Role |
|---|---|
| `mcp_server/__init__.py` | Plugin entry point — `initialize(context)`, `MCPServerPlugin` lifecycle (start/stop) |
| `mcp_server/bridge.py` | `MCPBridge` — runs named host operations (`execute_operation`) on the Qt main thread via `PluginContext`; `bridge.call()` blocks the HTTP thread until the result is back |
| `mcp_server/server.py` | `MCPHttpServer` — Streamable HTTP transport (stdlib `http.server`) on a daemon thread; speaks both the 2026-07-28 stateless protocol and the `initialize` handshake era, selected by `protocol_mode`. Tool calls go through `dispatch_tool`, which validates boolean arguments and looks the tool up in `_TOOL_HANDLERS`: one `_tool_<name>(bridge, name, arguments)` function per tool. A new tool needs its schema in `_TOOLS`, a handler and a table entry |
| `mcp_server/recovery.py` | Document reset and app restart for a stale session, each taking a project snapshot first and refusing while a modal dialog is open |
| `mcp_server/settings.py` | `SettingsContext` — the plugin-local `settings.json` (see Key Settings) |
| `mcp_server/ui.py` | `MCPStatusDialog` — Qt settings dialog (port, auto-start, file I/O base dir) |

The plugin follows the standard MoleditPy plugin contract: `initialize(context: PluginContext)` registers menu items and delegates host operations through `PluginContext`. A `SettingsContext` adapter
keeps `get_setting` / `set_setting` calls in the plugin-local JSON file.

## Key Settings

All settings are stored in `mcp_server/settings.json`, beside `__init__.py`.
`settings.py::SettingsContext` wraps the host context, so UI and bridge calls
read/write the same local file. It imports known `plugin.mcp_server.<key>`
legacy host settings only when the local file is absent; never deletes or
writes old app settings. Existing local files are authoritative. Keep corrupt
files untouched and use atomic writes. Never package or commit settings.json.
Tests must redirect `_SETTINGS_PATH` to a synthetic temporary directory.

Setting keys used by this plugin:

| Key | Type | Default | Where set |
|---|---|---|---|
| `auth_token` | str | random token | Plugin startup; preserved during migration |
| `file_io_read_roots` | list[str] | `[]` | GUI / approved folder request |
| `run_python_mode` | str (`allow`/`ask`/`off`) | `allow` | GUI combo (Status & Settings dialog); read by the bridge before any code runs |
| `auto_start` | bool | `False` | GUI checkbox (Status & Settings dialog) |
| `port` | int | `7891` | GUI port spinner |
| `file_io_base_dir` | str or None | `None` (file tools disabled) | GUI browse field or `set_file_io_config` MCP tool |
| `file_io_allowed_extensions` | list[str] | see `_DEFAULT_EXTENSIONS` | `set_file_io_config` MCP tool |
| `protocol_mode` | str (`auto`/`legacy`/`modern`) | `auto` | GUI combo (Status & Settings dialog) |

## Protocol Eras

`server.py` serves two revisions on one endpoint. A request is "modern"
(2026-07-28) when it declares `io.modelcontextprotocol/protocolVersion` in
`params._meta`, sends `MCP-Protocol-Version: 2026-07-28`, or calls
`server/discover`; otherwise it is handshake-era. Modern requests are
validated (`validate_modern_request`) against their mirrored `Mcp-Method` /
`Mcp-Name` headers and answered with `_meta.serverInfo`, no session id, and
HTTP 400/404 for `-32020` / `-32022` / `-32601`. Per-connection config lives
on the `HTTPServer` instance (`mcp_*` attributes), not on `_MCPHandler`, so
multiple servers can run in one process.

## Skills Extension

`mcp_server/skills/<name>/` ships inside the plugin (the only folder installed
and zipped) and is served through `io.modelcontextprotocol/skills`:
`skills/list`, `skills/get`, `resources/list`, `resources/read`. The extension
and `resources: {}` are declared only in `server/discover` (never in
`initialize`) and only when a valid skill exists. Manifests (`digest`
`sha256:<hex>`, `size`) are rescanned on every request so they always describe
the bytes served; `resources/read` looks URIs up in that manifest exactly, so
no path is ever built from a client URI. Unknown URIs give -32602. The
frontmatter is parsed by a small YAML-subset parser (`parse_frontmatter`;
PyYAML is not a MoleditPy dependency) that tests compare against PyYAML.

## Request Guards

`do_POST`/`do_OPTIONS` refuse (403) a non-loopback `Origin` and a `Host` that
is not the bound address (`_request_is_local`): the endpoint runs arbitrary
Python, so a web page must not reach it. CORS echoes loopback origins only.
Bodies over `_MAX_BODY_BYTES` get 413; non-object JSON-RPC messages get
-32600. On Windows the socket binds with `SO_EXCLUSIVEADDRUSE` instead of
`SO_REUSEADDR`, which there would let two servers share one port silently.
Tool string arguments go through `_str_arg()` (null/blank -> default,
non-string -> error) rather than `arguments.get(k, "").strip()`.

## Adding New MCP Tools

1. Add a handler function `_my_tool(ctx, args)` in `bridge.py` and a branch for it in the `execute_operation()` if-chain.
2. Add the tool definition (name, description, input schema) to the `_TOOLS` list in `server.py`.
3. In `server.py`, add a `_tool_my_tool(bridge, name, arguments)` handler that calls `bridge.call("my_tool", ...)` and formats the result via `_tool_ok`/`_tool_err`, and register it in the `_TOOL_HANDLERS` table that `dispatch_tool()` looks up.
4. Add tests in `tests/test_bridge.py` (operation) and `tests/test_server.py` (schema + dispatch).
5. Multi-line string arguments should also accept a JSON array of lines — pass them through `_text_arg()` in `server.py`.
6. Add the tool name to the right annotation set (`_READ_ONLY_TOOLS`,
   `_DESTRUCTIVE_TOOLS`, `_IDEMPOTENT_TOOLS`, `_OPEN_WORLD_TOOLS`) —
   `test_annotation_name_sets_reference_real_tools` guards typos.

## CI

Two jobs in `.github/workflows/test.yml`:
- `test` — runs `pytest tests/` on Python 3.11–3.13, no MoleditPy install
- `test-integration` — clones the main app (`HiroYokoyama/python_molecular_editor`) and runs the full suite against the real `PluginContext`

## Copied maintenance scripts

See [scripts/COMMON_TOOLS.md](scripts/COMMON_TOOLS.md) for canonical ownership, pinned versions and update instructions. Common script unit tests stay in the canonical repository; retain this repository's own integration checks.
