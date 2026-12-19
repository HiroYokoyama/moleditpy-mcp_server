# Changelog

Compiled from the GitHub release notes, pull requests and git history. Dates
are those of the GitHub releases.

Bugs that produced wrong results without any visible error are marked
**Wrong results**, with the versions they affected and what to redo.

## 3.0.2 — 2026-12-19

- **Tool dispatch (`server.py`)**: the 1,000-line `if name == ...` chain in
  `dispatch_tool` is now one handler function per tool, looked up in a
  table. Each tool behaves exactly as before; argument checks, timeouts and
  error reporting stay in `dispatch_tool`.

## 3.0.1 — 2026-12-13

- **File writes on non-hardlink filesystems & sandboxes (`server.py`)**: `_write_sandbox_file` now falls back to exclusive creation (`open(..., "xb")`) when `os.link` fails with `PermissionError`/`OSError` (FAT32/exFAT, SMB/OneDrive, Windows sandboxes), while still refusing concurrent overwrites (`FileExistsError`).
- **Security & protocol hardening (`server.py`, `bridge.py`, `ui.py`)**:
  - Skills scanner (`_scan_skill`) now blocks Windows NTFS junctions/reparse points and enforces `_SKILL_MAX_FILES` / `_SKILL_MAX_BYTES` before reading files into memory; frontmatter parser handles inline `#` comments after quoted scalars and comments before nested mappings.
  - `_resolve_in_package` refuses Windows UNC network paths and absolute paths before calling `.resolve()`.
  - Fixed MCP 2026-07-28 protocol routing and version validation: unknown future `MCP-Protocol-Version` headers return `-32022` instead of falling back to legacy, legacy versions in modern framing are rejected in `auto` mode, `initialize` is refused in `modern` mode, and `Mcp-Session-Id` is never emitted on error responses in `modern`-only mode.
  - `find_files(root="files")` now enforces `allowed_extensions` like `grep_files`; `write_text_file` rejects missing/null `content`; `_hostname` rejects trailing junk after IPv6 brackets (`[::1]evil.com`); `do_POST` drains unread bodies before 403 on Windows; `ui.py` clears `file_io_base_dir` on empty quotes (`""`) instead of resolving CWD and guards `Path.is_dir()` against `OSError` in the status poll timer.
- **Bridge stability & correctness (`bridge.py`, `recovery.py`)**:
  - `MCPBridge.call` emits under `_pending_lock` and `close()` wakes in-flight `"running"` callers as well as `"queued"` callers; per-call modal watch `QTimer` and `_ask_user` timeout timer are parented, stopped, and cleaned up without leaking.
  - `_xyz_charge_override` clears `always_ask_charge` and `skip_chemistry_checks` when `charge` is omitted so user preferences do not make `show_xyz` silently skip chemistry; `_run_python` catches `SystemExit`/`KeyboardInterrupt`; `_request_read_folder` re-reads `file_io_read_roots` after approval to avoid TOCTOU overwrites; `_set_bond_colors` validates dict inputs, bounds-checks atom pairs on real molecules, and pops `None` overrides; `_edit_bonds` refreshes the UI; `_get_selected_atoms` bounds-checks stale 2D indices; `_apply_reaction_smarts` rejects 0-product templates; `_dihedral_deg` uses a floating-point collinearity tolerance; `run_grep` marks adjacent matches with `:`; `_slice_lines` handles empty files and rejects booleans; `read_pending_restart` ignores corrupt timestamps.

## 3.0.0 — 2026-12-05

- New recovery tools: reset_document, restart_app and close_dialogs, so a client can recover the document and the app state over MCP when an earlier operation left dialogs open or the editor in a bad state.
- The tool list is smaller: 15 tools were merged into 4. The old names stay as unadvertised aliases, so existing clients keep working.
- get_app_info is now the one-stop state call, reporting the app and plugin state in one place.

## 2.3.0 — 2026-12-04

- The bundled skill is served through the MCP Skills extension, so a client can fetch it from the server instead of copying it by hand.
- The server instructions now tell clients to push the undo checkpoint after an edit rather than before it.
- PySide6-Essentials 6.12.x is allowed, except 6.12.0.

## 2.2.2 — 2026-11-21

- Loading a molecule over MCP can replace the 2D canvas (the clear option) instead of adding the new molecule beside what is already drawn.
- The bridge answers MoleditPy 5.3.1's distance-bond confirmation for d/f-block metals itself, so an XYZ load no longer stalls on that dialog.

## 2.2.1 — 2026-11-20

- XYZ loads involving d/f-block metals now report the charge that was kept, instead of leaving the caller to guess which charge the load used.

## 2.2.0 — 2026-11-11

- run_python is now the user's choice: a setting in Status & Settings offers Allowed (as before), Ask each time, or Off. Ask shows the code in a dialog and runs it only on Yes; Off refuses the call and leaves the tool out of the tool list. Before this, run_python was always on, asked nobody, and could widen its own file access through the plugin settings with no dialog at all.
- UNC and device paths are refused by request_read_folder, set_file_io_config and absolute-path reads. On Windows such a path opens a connection to the host it names and offers the user's credentials.
- The file tools can no longer rewrite the plugin's own settings.json, which could otherwise have been used to turn run_python back on or to approve a read-only folder without the dialog.
- SECURITY.md was corrected: it described the server as having no authentication. It now covers the bearer token as a credential, the three run_python settings, and what the file sandbox does and does not limit.

## 2.1.0 — 2026-11-05

- MCP settings now live in a settings.json inside the plugin folder, with a one-time import of the legacy app settings. The authentication token is preserved, the legacy settings are left untouched, saves are atomic, and a damaged settings file is retained rather than overwritten.

## 2.0.4 — 2026-10-30

- Loading XYZ after an MCP edit no longer hangs: the app's modal "Unsaved Changes" box had no one to answer it, so the load timed out and every later load timed out too. A load with unsaved work is now refused with an error naming discard_unsaved, and discard_unsaved=true discards the changes and loads. As a safety net, any operation that opens a modal dialog now answers with an error naming the dialog instead of timing out; the approval dialogs are exempt.
- Code formatted with ruff; no behaviour change.

## 2.0.3 — 2026-10-24

- A full-source audit pass: its findings were fixed across the server, the bridge and the plugin lifecycle.
- **Wrong results**, 1.1.0 to 2.0.2: apply_reaction_smarts silently fell back to the first reaction match when the atom_index anchor was not found in any match, so the transformation could be applied at a site the caller had not chosen. An unmatched anchor is now an error, and nothing is changed.
- **Wrong results**, all earlier versions: boolean arguments were taken as sent, and a raw HTTP request, which bypasses a client's schema validation, could pass the string "false" for a boolean — which Python reads as true — and have it authorise the action anyway, including file deletion. Arguments are now checked against each tool's schema on the server, and a non-boolean value for a boolean parameter is rejected.
- write_file_with_xyz_block validates before writing: precision must be an integer from 1 to 12, atom_order a non-empty list of integer indices, coordinates finite, and the comment a single line. timeout_seconds must be finite, and image zoom a positive number.
- Code search and the app-source listing no longer follow symlinks or Windows reparse points, and a file that disappears mid-scan is skipped instead of failing the search. save_molecule_image publishes its PNG through the same staged sandbox writer as the other file tools.
- Stopping the server closes the bridge with it: calls still queued are woken with an error instead of hanging until their timeout, a failed start cleans up after itself instead of leaving half-initialised state, and the Status dialog's refresh timer runs only while the dialog is visible. get_plugin_dev_manual fetches the V5 manual; it pointed at V4.

## 2.0.2 — 2026-10-23

- Zenodo drafts keep their native metadata, a failed archive upload can be resumed instead of starting over, and a draft can be recovered even before Zenodo has assigned it a version.
- Molecule-editing tools validate atom indices and charge arguments before changing anything, and reject invalid arguments instead of applying a partial edit.

## 2.0.1 — 2026-10-21

- MCP worker signal receivers were fixed: bridge and tester callbacks are registered as typed GUI slots, so delayed results, failures and cleanup reach the right handler even after a window has closed.

## 2.0.0 — 2026-10-19

- Migrated to PySide6 for MoleditPy 5; the plugin declares support for MoleditPy 5.0.0 through 5.x. The 1.x line targeted the PyQt6-based app.
- First-party code is now licensed LGPL-3.0-or-later, with both license texts included in distributions.

## 1.8.7 — 2026-10-09

- Read-only folders are managed in an editable table in the Status dialog, and the Status monitor gives clearer feedback.

## 1.8.6 — 2026-10-09

- Privileged MCP requests require the bearer token: authentication is enforced for the operations that can run code or write files.
- Hardening: MCP connections are bounded, sandbox file writes are preserved when a write fails partway, loopback credentials are kept out of environment proxies, and release and Zenodo workflow inputs are treated as validated data.

## 1.8.5 — 2026-10-01

- set_bond_color_override writes the override store and redraws once, as atom colours already did. Colouring each bond through the per-bond call redrew the whole molecule every time, so colouring ~240 bonds outlasted the HTTP timeout.
- load_from_mol_block strips trailing whitespace only. A blank title line was being removed, which shifted the header and made valid mol blocks fail to parse.
- trigger_3d_conversion waits for the background conversion to finish (or fail, reporting the status-bar message) before returning; wait=false and timeout_seconds control the wait, and a new bridge operation, get_3d_conversion_status, reports progress.
- get_app_info no longer reports the version as "unknown" on Linux: it looks the version up in the package the main window came from.
- get_molecule_image renders the 3D view synchronously before capturing, so a capture straight after a style change cannot read an undrawn frame.

## 1.8.4 — 2026-10-01

- reload_plugins rebuilds the plugin menus after reloading, as the Plugin Manager's Reload button does. It previously only re-ran the plugins, so a reloaded plugin's menu items kept calling the previous load's code.

## 1.8.3 — 2026-09-29

- Reloading the plugin stops the previous load's server first. The host calls no teardown hook on reload, so the old server kept the port and the new load reported it as taken (or as another instance). A server that was running is restored after the reload.

## 1.8.2 — 2026-09-29

- The server probes its port before binding: if another MoleditPy instance already serves it, manual start and auto-start report that instead of failing or splitting traffic. The status dialog shows the same state.

## 1.8.1 — 2026-09-24

- request_read_folder failed with "Paths don't have the same drive" when the folder was on a different Windows drive than the base directory; it now asks the user as intended.
- set_3d_camera picks a perpendicular screen-up when the kept view_up would lie along the new viewing direction, instead of failing. An explicitly parallel view_up is still an error.

## 1.8.0 — 2026-09-24

- New request_read_folder tool: a client can ask for a read-only folder, which the person at the MoleditPy window approves or refuses in a dialog. The read tools then accept absolute paths inside it; writes stay in the base directory. set_file_io_config asks the same way before widening access, and Status & Settings gains a Read-only folders row.
- New edit_bonds tool: add or remove bonds by atom index, the way the Bond Editor plugin does, as a single undo step.
- set_3d_style gains the ball_and_stick, cpk, wireframe and stick styles. set_3d_camera can aim by atom indices (direction_atoms, plane_atoms, focal_atoms) and offers parallel projection.
- Molecule images can be saved with a background colour or transparency, and set_cpk_color_override applies a batch of colours with one redraw.
- get_current_molecule no longer fails on a structure without perceived bonds: it reports the formula and weight from the atoms, with no SMILES, and says so.
- The bundled mcp-gui-tester was updated (0.5.1): SSE-framed responses are decoded, tools/list follows pagination, the handshake is completed properly, https endpoints work, and union-type parameters get suitable forms.

## 1.7.1 — 2026-09-24

- compare_structures draws the overlay as a stick model told apart by carbon colour, so a shift smaller than an atom sphere (invisible in the old translucent-points overlay) can be seen. Shared bonds no longer z-fight into stripes, and clear_overlay restores the previous style and the colour overrides it replaced.
- show_xyz_in_viewer and load_xyz_file refit the camera after a load, unless keep_camera is set, so a new molecule is always framed.

## 1.7.0 — 2026-09-24

- XYZ loading no longer stalls on the app's modal charge dialog when bond perception fails: the bridge answers the prompt itself for the duration of the call. An explicit charge argument is used once; a failure falls back to distance-based bonds and says so.
- New tools: load_xyz_file (multi-frame files take a frame argument, and keep_camera steps through a trajectory), set_3d_camera and get_3d_camera, save_molecule_image, measure_geometry (distances, angles and dihedrals by atom index), and compare_structures with clear_overlay (Kabsch RMSD against another structure, with an optional translucent overlay).
- get_molecule_image can overlay atom indices on a capture with atom_labels.

## 1.6.4 — 2026-09-24

- Results in the 2026-07-28 protocol era now declare resultType "complete". Without it, Claude Code connected but refused the tool list, so no tools were usable from that client.

## 1.6.3 — 2026-09-24

- The server refuses requests with a non-loopback Origin or a Host that is not the bound address. The endpoint can run arbitrary Python, and the wildcard CORS header let any web page drive it, including via DNS rebinding; CORS now echoes loopback origins only. The server also binds exclusively on Windows, where a second server could previously share the port silently, and request bodies are capped at 16 MB.
- **Wrong results**, 1.6.0 to 1.6.2: optimize_geometry reported success when the force field could not be set up at all, so the geometry had not been optimised. It now reports the failure; re-run any optimisation those versions claimed to have done. Gasteiger charges that came out as NaN are reported as n/a instead of invalid numbers.
- apply_reaction_smarts no longer calls an invalid product a non-match, and out-of-range atom indices and bad colour keys get clear errors.
- A bridge call that times out before starting is withdrawn instead of being applied later, and set_file_io_config rejects a bare-string extension list and an empty base directory.
- Code search no longer returns nothing when MoleditPy is installed under a .venv or venv directory.

## 1.6.2 — 2026-09-23

- Plugin metadata (tags and description) aligned with the plugin registry entry, which is re-synced from these constants on every release.

## 1.6.1 — 2026-09-22

- README: MoleditPy compatibility badge added.

## 1.6.0 — 2026-09-08

- New get_molecule_image tool: the 2D canvas or 3D viewer rendered as a real MCP image (base64 PNG). Before this, the only way for a client to look at a molecule was run_python, whose text result cannot carry image data.
- New tools working directly on the current molecule through RDKit: get_molecule_descriptors, add_hydrogens, remove_hydrogens, optimize_geometry (MMFF94/UFF on an existing conformer, distinct from trigger_3d_conversion, which generates one), set_atom_charge, delete_atoms, substructure_search, and compute_partial_charges (Gasteiger, computed on a private copy so the canvas is never mutated). The mutating tools push an undo checkpoint and re-sanitize before accepting a result.
- get_molecule_image puts the 3D viewer back to its own size after a capture: PyVista's screenshot had resized the window the user was looking at to the requested image size and left it that way.

## 1.5.3 — 2026-08-11

- apply_reaction_smarts rejected correct reaction SMARTS as producing an invalid molecule. It ran the reaction on the hydrogen-added molecule first and only retried on the bare molecule when there was no match at all, but a product that lowers a mapped atom's hydrogen count came out over-valent — a match, so the retry never fired. Both reactants are now tried in turn and the first that yields a sanitizable product wins; oxidation-style patterns (alcohol to carbonyl, amine to imine) work. A pattern that matches nothing still reports "did not match", and a genuinely impossible product still reports the sanitization error.

## 1.5.2 — 2026-07-28

- get_app_info reports the real app version. It always answered "unknown": the main window has no version attribute and the settings carry none, so it now falls back to the app's canonical version, the one the About dialog uses.

## 1.5.1 — 2026-07-28

- get_app_info failed on every call when the plugin was installed in a subfolder (mounted as e.g. AI.mcp_server), because the version lookup imported a hard-coded package name. It now resolves the version relative to the plugin itself first.

## 1.5.0 — 2026-07-28

- The server speaks the MCP 2026-07-28 protocol revision as well as the legacy handshake era, chosen by the new protocol_mode setting ("auto" by default) in the Status & Settings dialog. Modern requests carry their protocol version, client info and capabilities per request instead of a session; server/discover advertises the supported versions, capabilities and instructions; and spec violations are answered with the specified error codes.
- New code-search tools, so an assistant writing a plugin can search instead of reading whole files: grep_files (regex or fixed-string search with glob, case and context options) and find_files (name-glob listing), over the installed MoleditPy package, the user's plugin directory and the file-I/O sandbox. read_text_file and get_app_source take start_line/end_line, so a grep hit can be read in place.
- Every tool now carries MCP annotations (readOnly, destructive, idempotent, openWorld), so clients know which calls need confirmation.
- Handler configuration moved onto the HTTP server instance: two servers in one process previously overwrote each other's bridge, name, session id and mode.
- The bundled GUI tester speaks both protocol eras, shows real JSON-RPC errors instead of a bare HTTP status, and has a Server tab showing the negotiated era, capabilities and the server's instructions.
- SKILL.md gained a troubleshooting section for failed plugin reloads and misbehaving tools: reload_plugins cannot fix stale module references or app-level problems, so it sets out the escalation — restart MoleditPy, restart the server, re-verify with get_app_info — and warns about the undo history and unsaved state a restart loses.
- GUI tester 0.4.3: the parameter form starts at three quarters of the pane height, with the result tabs taking the remaining quarter.

## 1.4.3 — 2026-07-10

- The Status dialog's client-config snippet is now a selector of nine client templates (Claude Desktop/Code, Cursor, Windsurf, Zed, VS Code, Codex CLI, Antigravity, curl), each with a note on where it goes and a copy button, replacing the single Claude Desktop snippet.
- Tool descriptions prefer plain multi-line strings; the array-of-lines form stays accepted as a fallback for clients that escape newlines.
- GUI tester: the status label moved to a bottom status bar, the parameter pane is resizable, and argument history is kept in memory for the session instead of a dotfile in the home directory.
- SKILL.md gained a "What MoleditPy is" section, and its 2D/3D note was corrected: apply_reaction_smarts auto-converts its product to 3D.

## 1.4.2 — 2026-07-10

- GUI tester: a Refresh tools button re-fetches the tool list on the existing connection; parameter forms handle any oneOf union schema; each tool's last-sent arguments are remembered and prefilled, with a Reset form button; custom headers can be set; and image and resource results are rendered inline.
- trigger_3d_conversion allows 60 seconds instead of the default 10-second bridge timeout: the RDKit ETKDG+MMFF fallback runs in the bridge thread and could exceed 10 seconds on larger molecules, failing a conversion that would have succeeded.
- The get_mapped_smiles description no longer points at highlight_atoms, the tool's name before its rename.

## 1.4.1 — 2026-07-10

- highlight_bonds is renamed set_bond_color_override (the old name stays as a hidden alias): bond colour overrides persist across redraws, as the atom ones do. A new atom_pair_colors argument colours the bond between two atoms directly and errors when there is no such bond.

## 1.4.0 — 2026-07-10

- highlight_atoms is renamed set_cpk_color_override (the old name stays as a hidden alias), because the override persists across redraws. New reset_cpk_color_override clears atom and bond overrides, by scope, with a single redraw.
- The get_selected_atoms description was corrected: only the 2D editor selection is captured.
- GUI tester 0.2.0: oneOf (string-or-array) parameter schemas get a multiline editor and send a real JSON array when the input parses as one.

## 1.3.1 — 2026-07-10

- All multi-line tool arguments (mol_block, xyz_text, code for run_python, file content, header/footer) also accept an array of lines, for clients that deliver a literal \n instead of real newlines. The schemas recommend the array form.

## 1.3.0 — 2026-07-10

- New tools: list_available_plugins, which fetches the official plugin registry with an optional search filter, and open_plugin_installer, which opens the Plugin Installer (and explains the manual download from the Plugin Explorer when the installer is not installed).
- A SKILL.md now ships with the plugin, teaching AI agents how to drive MoleditPy through MCP.

## 1.2.0 — 2026-07-10

- New write_file_with_xyz_block tool, the preferred way to write coordinate-bearing files: it composes a header, an XYZ block from the live molecule, and a footer, with options for element style, atom order or subset, precision, and the standard XYZ header.
- New get_xyz_atoms bridge operation: per-atom symbol, atomic number and coordinates.

## 1.1.3 — 2026-07-09

- apply_reaction_smarts converts its product to 3D by default (convert_to_3d=false opts out). A chained transformation saw no molecule, because the product existed only on the 2D canvas while the current molecule is read from the 3D manager.
- The result includes the product's fresh mapped SMILES, with a warning: the SMILES round-trip reassigns atom indices, so indices from before the transformation are stale.

## 1.1.2 — 2026-07-09

- apply_reaction_smarts replaces the original molecule instead of adding the product beside it on the 2D canvas. A single undo restores the pre-transformation molecule.

## 1.1.1 — 2026-07-09

- apply_reaction_smarts falsely aborted valid transformations with a massive-atom-loss error when the editor molecule carried explicit hydrogens: the guard compared a count including hydrogens against the hydrogen-stripped product count. It now compares heavy-atom counts on both sides.

## 1.1.0 — 2026-07-09

- New apply_reaction_smarts tool: SMARTS-based editing of the molecule in the 2D editor, ported from the Chat with Molecule plugin. It offers an optional atom_index anchor for multi-site matches, an atom-loss safety guard, and an automatic undo checkpoint.
- New get_mapped_smiles tool: the current molecule as SMILES with each atom's index embedded as a map number, plus a per-atom legend, so a client can choose which atom_index to target. The editor molecule is left untouched.

## 1.0.0 — 2026-07-09

- New exit_3d_mode tool, the counterpart of enter_3d_mode, returning the UI to 2D editing mode.
- PubChem name lookup fixed: PubChem renamed its IsomericSMILES property, lookups failed with a KeyError, and either key is now accepted.
- The Status dialog's base-directory field validates and resolves the path the same way the set_file_io_config tool does. A typo there previously sandboxed every file tool to a directory that could never resolve, failing confusingly on the next file call instead of where the mistake was made.
- A standalone GUI tester for any Streamable-HTTP MCP server ships in tools/: a schema-driven tool list and parameter forms, with result and raw JSON tabs.
- The GUI tester is packaged as the pip-installable mcp-gui-tester 0.1.0, with console-script and python -m entry points, replacing the loose script under tools/.
- A server start that fails for a reason other than an OS error no longer escapes into the menu action and crashes it: the failure is reported in the status bar and the traceback is logged. Stopping the server now closes its listening socket; every start/stop cycle previously leaked one socket file descriptor.
- highlight_atoms and highlight_bonds answer with a clear error when the 3D viewer is not active, instead of an AttributeError from calling a method on a missing controller.

## 0.2.2 — 2026-07-04

- Packaging and README only: the release package now includes the README and LICENSE, and the README gained a downloads badge and a mojibake fix.

## 0.2.1 — 2026-07-04

- The fit_3d_view tool is renamed fit_2d_view, following the PluginContext rename in the app: the tool fits the 2D editor canvas, not the 3D viewport.

## 0.2.0 — 2026-07-01

- The Status dialog could fail with a KeyError when it refreshed: the client-configuration JSON it displays was passed through string formatting, which read the JSON's braces as format placeholders. The braces are now escaped, so the snippet is shown as written.

## 0.1.0 — 2026-07-01

- First release.
