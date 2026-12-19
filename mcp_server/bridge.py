#!/usr/bin/env python3
"""
Thread-safe bridge between the MCP HTTP server thread and the Qt main thread.

The MCP server runs in a background thread and cannot call MoleditPy's
PluginContext methods directly (Qt requires all UI operations on the main thread).
MCPBridge solves this by emitting a queued Qt signal from the server thread;
Qt automatically delivers it to the main thread's event loop, which runs the
operation and sets a threading.Event to wake the waiting server thread.

The pure-Python dispatch logic lives in ``execute_operation`` (a module-level
function with no Qt dependency) so it can be unit-tested without a QApplication.
"""

from __future__ import annotations

import contextlib
import logging
import math
import threading
from collections.abc import Iterator
from typing import Any

from PySide6.QtCore import QObject, Qt, QTimer, Signal, Slot

logger = logging.getLogger(__name__)

# Default set of extensions the file I/O tools are allowed to touch.
# Covers common DFT/QM input formats, plain text, and data files.
_DEFAULT_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".inp",
        ".gjf",
        ".com",
        ".nw",
        ".in",
        ".orca",
        ".xyz",
        ".mol",
        ".mol2",
        ".sdf",
        ".pdb",
        ".cif",
        ".txt",
        ".csv",
        ".dat",
        ".log",
        ".out",
        ".json",
        ".yaml",
        ".yml",
        ".py",
        ".sh",
        ".bash",
        ".fchk",
        ".chk",
        ".cfg",
        ".conf",
    }
)


# ---------------------------------------------------------------------------
# Pure-Python dispatch — no Qt dependency, fully unit-testable
# ---------------------------------------------------------------------------


def execute_operation(ctx: Any, operation: str, args: dict[str, Any]) -> Any:
    """
    Dispatch *operation* to the appropriate PluginContext method and return
    the result. All code here runs on the Qt main thread (via MCPBridge).

    Args:
        ctx:       The active ``PluginContext`` instance.
        operation: One of the named operations understood by the bridge.
        args:      Keyword arguments for the operation (may be empty).

    Raises:
        ValueError: If *operation* is unrecognised.
    """
    if operation == "get_molecule_info":
        return _get_molecule_info(ctx)

    if operation == "get_xyz_block":
        xyz = ctx.to_xyz_block()
        return {"xyz_block": xyz, "has_data": xyz is not None}

    if operation == "load_smiles":
        smiles = args.get("smiles", "").strip()
        if not smiles:
            raise ValueError("'smiles' argument is required")
        cleared = _clear_before_load(ctx, args)
        ctx.load_from_smiles(smiles)
        return {"success": True, "cleared": cleared}

    if operation == "show_xyz":
        xyz_text = args.get("xyz_text", "").strip()
        source_name = args.get("source_name", "MCP input")
        if not xyz_text:
            raise ValueError("'xyz_text' argument is required")
        charge = args.get("charge")
        if charge is not None:
            if isinstance(charge, bool) or not isinstance(charge, int):
                raise ValueError("'charge' must be an integer")
        skip = bool(args.get("skip_chemistry", False))
        frame = args.get("frame")
        if frame is not None:
            frame = _int_arg(frame, "frame")
        xyz_text, frame_idx, n_frames = _select_xyz_frame(xyz_text, frame)
        plotter = ctx.plotter if args.get("keep_camera") else None
        camera = plotter.camera_position if plotter is not None else None
        discard = bool(args.get("discard_unsaved", False))
        with _unsaved_changes_override(ctx, discard) as unsaved:
            with _xyz_charge_override(ctx, charge, skip) as state:
                mol = ctx.show_xyz_data(xyz_text, source_name=source_name)
        if unsaved["blocked"]:
            raise ValueError(_UNSAVED_MESSAGE)
        if camera is not None and mol is not None:
            plotter.camera_position = camera
            plotter.render()
        elif mol is not None:
            # Frame the new molecule: the viewer otherwise keeps whatever
            # zoom and center the previous structure left behind.
            ctx.reset_3d_camera()
        result = _show_xyz_result(mol, charge, state)
        if n_frames > 1:
            result.update(frame=frame_idx, num_frames=n_frames)
        return result

    if operation == "get_atom_properties":
        return _get_atom_properties(ctx, args.get("atom_indices") or [])

    if operation == "get_xyz_atoms":
        return _get_xyz_atoms(ctx)

    if operation == "get_bond_info":
        return _get_bond_info(ctx)

    if operation == "load_mol_block":
        return _load_mol_block(ctx, args)

    if operation == "apply_reaction_smarts":
        return _apply_reaction_smarts(ctx, args)

    if operation == "get_mapped_smiles":
        return _get_mapped_smiles(ctx)

    if operation == "trigger_3d_conversion":
        return _trigger_3d_conversion(ctx)

    if operation == "get_3d_conversion_status":
        return _get_3d_conversion_status(ctx)

    if operation == "highlight_atoms":
        atom_colors = args.get("atom_colors")
        if not atom_colors:
            raise ValueError("'atom_colors' argument is required")
        if not isinstance(atom_colors, dict):
            raise ValueError(
                "'atom_colors' must be an object mapping atom index to color"
            )
        ctrl = ctx.get_3d_controller()
        if ctrl is None:
            raise ValueError(
                "3D controller is not available (is the 3D viewer active?)"
            )
        # Parse every key before coloring any atom, so a bad key leaves the
        # view untouched instead of half-applied.
        resolved = {
            _int_arg(idx, "atom index"): color for idx, color in atom_colors.items()
        }
        manager = _view_3d_manager(ctx)
        if isinstance(getattr(manager, "_plugin_color_overrides", None), dict):
            # One redraw for the whole batch: the per-atom controller call
            # redraws the molecule every time (seconds for a large molecule).
            _set_atom_color_overrides(ctx, manager, resolved)
            _restyle_and_redraw(manager, None)
        else:
            for idx, color in resolved.items():
                ctrl.set_atom_color(idx, color)
            ctx.refresh_3d_view()
        return {"success": True}

    if operation == "highlight_bonds":
        return _set_bond_colors(ctx, args)

    if operation == "push_undo_checkpoint":
        ctx.push_undo_checkpoint()
        return {"success": True}

    if operation == "enter_3d_mode":
        ctx.enter_3d_viewer_mode()
        return {"success": True}

    if operation == "exit_3d_mode":
        return _exit_3d_mode(ctx)

    if operation == "fit_2d_view":
        ctx.fit_2d_view()
        return {"success": True}

    if operation == "reset_3d_camera":
        ctx.reset_3d_camera()
        return {"success": True}

    if operation == "refresh_3d_view":
        ctx.refresh_3d_view()
        return {"success": True}

    if operation == "check_chemistry":
        ctx.check_chemistry_problems()
        ctx.refresh_ui()
        return {"success": True}

    if operation == "refresh_ui":
        ctx.refresh_ui()
        return {"success": True}

    if operation == "run_python":
        return _run_python(ctx, args)

    if operation == "get_run_python_mode":
        return {"mode": run_python_mode(ctx)}

    if operation == "get_selected_atoms":
        return _get_selected_atoms(ctx)

    if operation == "clear_canvas":
        ctx.clear_canvas(push_to_undo=True)
        return {"success": True}

    if operation == "get_app_info":
        return _get_app_info(ctx)

    if operation == "get_plugin_dir":
        mw = ctx.get_main_window()
        if mw is None or not hasattr(mw, "plugin_manager"):
            raise ValueError("Plugin manager is not available on main window")
        return {"plugin_dir": str(mw.plugin_manager.plugin_dir)}

    if operation == "close_dialogs":
        return _recovery().close_dialogs(
            ctx,
            title=args.get("title") or None,
            include_modeless=bool(args.get("include_modeless", False)),
        )

    if operation == "reset_document":
        return _recovery_call(lambda: _recovery().reset_document(ctx))

    if operation == "restart_app":
        plugin = ctx.get_window("server_plugin") if hasattr(ctx, "get_window") else None
        return _recovery_call(
            lambda: _recovery().schedule_restart(ctx, resume_server=True, plugin=plugin)
        )

    if operation == "reload_plugins":
        mw = ctx.get_main_window()
        if mw is None or not hasattr(mw, "plugin_manager"):
            raise ValueError("Plugin manager is not available on main window")
        plugins = mw.plugin_manager.discover_plugins(mw)
        # discover_plugins only re-runs the plugins; the menus still hold the
        # previous load's actions until rebuilt (the Plugin Manager's Reload
        # button does the same two steps).
        mw.plugin_manager.rebuild_plugin_menus()
        return {"success": True, "plugin_count": len(plugins) if plugins else 0}

    if operation == "list_app_source_tree":
        return _list_app_source_tree(args)

    if operation == "get_app_source":
        return _get_app_source(args)

    if operation == "get_app_source_root":
        return _get_app_source_root()

    if operation == "reset_cpk_color_override":
        return _reset_cpk_color_override(ctx, args)

    if operation == "open_plugin_installer":
        return _open_plugin_installer(ctx)

    if operation == "get_file_io_config":
        return _get_file_io_config(ctx)

    if operation == "set_file_io_config":
        return _set_file_io_config(ctx, args)

    if operation == "get_molecule_image":
        return _get_molecule_image(ctx, args)

    if operation == "get_3d_camera":
        return _get_3d_camera(ctx)

    if operation == "set_3d_camera":
        return _set_3d_camera(ctx, args)

    if operation == "measure_geometry":
        return _measure_geometry(ctx, args)

    if operation == "compare_structures":
        return _compare_structures(ctx, args)

    if operation == "clear_overlay":
        return _clear_overlay(ctx)

    if operation == "set_3d_style":
        return _set_3d_style(ctx, args)

    if operation == "edit_bonds":
        return _edit_bonds(ctx, args)

    if operation == "request_read_folder":
        return _request_read_folder(ctx, args)

    if operation == "get_molecule_descriptors":
        return _get_molecule_descriptors(ctx)

    if operation == "add_hydrogens":
        return _add_hydrogens(ctx, args)

    if operation == "remove_hydrogens":
        return _remove_hydrogens(ctx)

    if operation == "optimize_geometry":
        return _optimize_geometry(ctx, args)

    if operation == "set_atom_charge":
        return _set_atom_charge(ctx, args)

    if operation == "delete_atoms":
        return _delete_atoms(ctx, args)

    if operation == "substructure_search":
        return _substructure_search(ctx, args)

    if operation == "compute_partial_charges":
        return _compute_partial_charges(ctx, args)

    raise ValueError(f"Unknown operation: {operation!r}")


def _int_arg(value: Any, what: str) -> int:
    """``int(value)`` with an error message that names the argument."""
    if isinstance(value, bool) or (
        isinstance(value, float)
        and (not math.isfinite(value) or not value.is_integer())
    ):
        raise ValueError(f"Invalid {what} {value!r}: expected an integer.")
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"Invalid {what} {value!r}: expected an integer.") from None


def _check_atom_index(mol: Any, value: Any) -> int:
    """Validate *value* as an atom index of *mol*.

    RDKit's own out-of-range error is a multi-line C++ "Range Error" dump that
    tells the client nothing about which index was wrong or what the valid
    range is.
    """
    idx = _int_arg(value, "atom index")
    num_atoms = mol.GetNumAtoms()
    if idx < 0 or idx >= num_atoms:
        raise ValueError(f"atom_index {idx} is out of range (0-{num_atoms - 1})")
    return idx


def _parse_atom_pair(pair: str) -> tuple:
    """Parse an 'i-j' (or 'i,j') atom-pair key into two int indices."""
    for sep in ("-", ","):
        if sep in pair:
            left, _, right = pair.partition(sep)
            try:
                return int(left.strip()), int(right.strip())
            except ValueError:
                break
    raise ValueError(
        f"Invalid atom pair {pair!r}: expected 'atomIndex1-atomIndex2', e.g. '0-3'."
    )


def _set_bond_colors(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    raw_bond = args.get("bond_colors")
    raw_pair = args.get("atom_pair_colors")
    if raw_bond is not None and not isinstance(raw_bond, dict):
        raise ValueError("'bond_colors' must be a dict mapping bond index to color.")
    if raw_pair is not None and not isinstance(raw_pair, dict):
        raise ValueError(
            "'atom_pair_colors' must be a dict mapping atom pair to color."
        )
    bond_colors = raw_bond or {}
    pair_colors = raw_pair or {}
    if not bond_colors and not pair_colors:
        raise ValueError("Provide 'bond_colors' and/or 'atom_pair_colors'.")
    ctrl = ctx.get_3d_controller()
    if ctrl is None:
        raise ValueError("3D controller is not available (is the 3D viewer active?)")

    resolved: dict[int, Any] = {}
    if pair_colors:
        mol = ctx.current_molecule
        if mol is None:
            raise ValueError(
                "No molecule with 3D data — run trigger_3d_conversion first."
            )
        num_atoms = mol.GetNumAtoms()
        for pair, color in pair_colors.items():
            idx1, idx2 = _parse_atom_pair(str(pair))
            if isinstance(num_atoms, int):
                idx1 = _check_atom_index(mol, idx1)
                idx2 = _check_atom_index(mol, idx2)
            bond = mol.GetBondBetweenAtoms(idx1, idx2)
            if bond is None:
                raise ValueError(f"No bond exists between atoms {idx1} and {idx2}.")
            resolved[bond.GetIdx()] = color
    for idx_str, color in bond_colors.items():
        resolved[_int_arg(idx_str, "bond index")] = color

    manager = _view_3d_manager(ctx)
    store = getattr(manager, "_plugin_bond_color_overrides", None)
    if isinstance(store, dict):
        # One redraw for the whole batch, as for atom colors: the per-bond
        # controller call redraws the molecule every time, and a few hundred
        # bonds outlast the HTTP timeout.
        for bond_idx, color in resolved.items():
            if color is None:
                store.pop(bond_idx, None)
            else:
                store[bond_idx] = color
        _restyle_and_redraw(manager, None)
    else:
        for bond_idx, color in resolved.items():
            ctrl.set_bond_color(bond_idx, color)
        ctx.refresh_3d_view()
    return {"success": True, "bonds_colored": len(resolved)}


def _reset_cpk_color_override(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    """Clear plugin CPK color overrides (atoms and/or bonds) and redraw once."""
    scope = args.get("scope", "all")
    if scope not in ("atoms", "bonds", "all"):
        raise ValueError("'scope' must be 'atoms', 'bonds', or 'all'")
    mw = ctx.get_main_window()
    v3d = getattr(mw, "view_3d_manager", None) if mw else None
    if v3d is None:
        raise ValueError("3D view is not available")
    # Overrides are stored on the 3D manager and reapplied on every redraw;
    # update_*_color_override(idx, None) removes one entry but triggers a
    # full redraw per call, so clear the stores directly and redraw once.
    cleared_atoms = cleared_bonds = 0
    if scope in ("atoms", "all") and hasattr(v3d, "_plugin_color_overrides"):
        cleared_atoms = len(v3d._plugin_color_overrides)
        v3d._plugin_color_overrides.clear()
    if scope in ("bonds", "all") and hasattr(v3d, "_plugin_bond_color_overrides"):
        cleared_bonds = len(v3d._plugin_bond_color_overrides)
        v3d._plugin_bond_color_overrides.clear()
    if getattr(v3d, "current_mol", None) is not None and (
        cleared_atoms or cleared_bonds
    ):
        v3d.draw_molecule_3d(v3d.current_mol)
    return {"cleared_atoms": cleared_atoms, "cleared_bonds": cleared_bonds}


def _find_menu_action(actions: Any, needle: str) -> Any:
    """Recursively search QAction lists (incl. submenus) for a text match."""
    for action in actions:
        text = str(action.text()).replace("&", "").replace("...", "").strip()
        if needle.lower() in text.lower():
            return action
        submenu = action.menu()
        if submenu is not None:
            found = _find_menu_action(submenu.actions(), needle)
            if found is not None:
                return found
    return None


def _open_plugin_installer(ctx: Any) -> dict[str, Any]:
    mw = ctx.get_main_window()
    if mw is None:
        raise ValueError("Main window is not available")
    action = _find_menu_action(mw.menuBar().actions(), "Plugin Installer")
    if action is None:
        return {"found": False}
    # The installer opens a modal dialog (dlg.exec()); trigger it only after
    # this bridge call has returned so the MCP request does not block inside
    # the dialog's event loop.
    QTimer.singleShot(0, action.trigger)
    return {"found": True}


def _get_molecule_info(ctx: Any) -> dict[str, Any]:
    mol = ctx.current_molecule
    if mol is None:
        return {
            "loaded": False,
            "smiles": None,
            "formula": None,
            "molecular_weight": 0.0,
            "num_atoms": 0,
            "num_bonds": 0,
            "has_3d_coords": False,
        }
    from rdkit import Chem  # pylint: disable=import-outside-toplevel
    from rdkit.Chem import (  # pylint: disable=import-outside-toplevel
        Descriptors,
        rdMolDescriptors,
    )

    info: dict[str, Any] = {
        "loaded": True,
        "num_atoms": mol.GetNumAtoms(),
        "num_bonds": mol.GetNumBonds(),
        "has_3d_coords": mol.GetNumConformers() > 0,
    }
    try:
        info.update(
            smiles=Chem.MolToSmiles(mol),
            formula=rdMolDescriptors.CalcMolFormula(mol),
            molecular_weight=round(Descriptors.MolWt(mol), 4),
        )
    except (RuntimeError, ValueError):
        # A structure loaded with distance-based bonds only (skip_chemistry)
        # has no perceived valences, and RDKit refuses SMILES/formula for it.
        # Report what the atoms alone determine instead of failing the call.
        symbols = [mol.GetAtomWithIdx(i).GetSymbol() for i in range(info["num_atoms"])]
        table = Chem.GetPeriodicTable()
        info.update(
            smiles=None,
            formula=_hill_formula(symbols),
            molecular_weight=round(sum(table.GetAtomicWeight(s) for s in symbols), 4),
            note=(
                "Bond orders are not perceived (loaded with distance-based "
                "bonds only), so no SMILES; formula and weight count the "
                "atoms as loaded."
            ),
        )
    return info


def _hill_formula(symbols: list[str]) -> str:
    """Hill-order formula from explicit atoms (C, H first, then A-Z)."""
    counts: dict[str, int] = {}
    for sym in symbols:
        counts[sym] = counts.get(sym, 0) + 1
    if "C" in counts:
        first = [e for e in ("C", "H") if e in counts]
        order = first + sorted(e for e in counts if e not in first)
    else:
        order = sorted(counts)
    return "".join(e + (str(counts[e]) if counts[e] > 1 else "") for e in order)


def _get_atom_properties(ctx: Any, atom_indices: Any) -> dict[str, Any]:
    mol = ctx.current_molecule
    if mol is None:
        return {"atoms": []}
    if atom_indices is not None and not isinstance(atom_indices, (list, tuple)):
        raise ValueError("'atom_indices' must be a list of integer atom indices")
    if atom_indices:
        atom_indices = [_check_atom_index(mol, i) for i in atom_indices]
    else:
        atom_indices = list(range(mol.GetNumAtoms()))
    atoms: list[dict[str, Any]] = []
    for idx in atom_indices:
        atom = mol.GetAtomWithIdx(idx)
        atoms.append(
            {
                "index": idx,
                "symbol": atom.GetSymbol(),
                "atomic_num": atom.GetAtomicNum(),
                "formal_charge": atom.GetFormalCharge(),
                "hybridization": str(atom.GetHybridization()),
                "total_hs": atom.GetTotalNumHs(),
                "num_radical_electrons": atom.GetNumRadicalElectrons(),
            }
        )
    return {"atoms": atoms}


def _get_xyz_atoms(ctx: Any) -> dict[str, Any]:
    mol = ctx.current_molecule
    if mol is None or mol.GetNumConformers() == 0:
        return {"atoms": [], "has_data": False}
    conf = mol.GetConformer()
    atoms: list[dict[str, Any]] = []
    for atom in mol.GetAtoms():
        idx = atom.GetIdx()
        pos = conf.GetAtomPosition(idx)
        atoms.append(
            {
                "index": idx,
                "symbol": atom.GetSymbol(),
                "atomic_num": atom.GetAtomicNum(),
                "x": float(pos.x),
                "y": float(pos.y),
                "z": float(pos.z),
            }
        )
    return {"atoms": atoms, "has_data": True}


_BOND_TYPE_NAMES = {
    1.0: "SINGLE",
    2.0: "DOUBLE",
    3.0: "TRIPLE",
    1.5: "AROMATIC",
}


def _get_bond_info(ctx: Any) -> dict[str, Any]:
    mol = ctx.current_molecule
    if mol is None:
        return {"bonds": []}
    bonds: list[dict[str, Any]] = []
    for bond in mol.GetBonds():
        bond_order = bond.GetBondTypeAsDouble()
        bonds.append(
            {
                "index": bond.GetIdx(),
                "atom1": bond.GetBeginAtomIdx(),
                "atom2": bond.GetEndAtomIdx(),
                "bond_type": _BOND_TYPE_NAMES.get(bond_order, str(bond_order)),
            }
        )
    return {"bonds": bonds}


def _get_selected_atoms(ctx: Any) -> dict[str, Any]:
    indices: list[int] = ctx.get_selected_atom_indices()
    mol = ctx.current_molecule
    atoms: list[dict[str, Any]] = []
    if mol and indices:
        n_atoms = mol.GetNumAtoms()
        for idx in indices:
            if isinstance(n_atoms, int) and not (0 <= idx < n_atoms):
                continue
            atom = mol.GetAtomWithIdx(idx)
            atoms.append(
                {
                    "index": idx,
                    "symbol": atom.GetSymbol(),
                    "atomic_num": atom.GetAtomicNum(),
                }
            )
    return {"selected_atoms": atoms, "count": len(atoms)}


def _load_mol_block(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    from rdkit import Chem  # pylint: disable=import-outside-toplevel

    # Trailing whitespace only: a molfile's first line is its title and may be
    # blank, so stripping leading newlines shifts the header and fails the parse.
    mol_block = args.get("mol_block", "").rstrip()
    if not mol_block.strip():
        raise ValueError("'mol_block' argument is required")
    mol = Chem.MolFromMolBlock(mol_block, removeHs=False)
    if mol is None:
        return {"success": False}
    # Parse first: a bad block must leave the canvas as it was.
    cleared = _clear_before_load(ctx, args)
    ctx.current_molecule = mol
    ctx.push_undo_checkpoint()
    ctx.refresh_ui()
    return {"success": True, "cleared": cleared}


def _clear_before_load(ctx: Any, args: dict[str, Any]) -> bool:
    """Clear the 2D canvas and the current molecule before a load.

    MoleditPy's SMILES import *adds* to the 2D scene, and setting the
    current molecule leaves the scene alone, so a load would otherwise merge
    into (or sit beside) whatever is already drawn -- including a structure
    left on the canvas after another plugin opened a file. ``clear`` (default
    true) clears exactly as the clear_canvas tool does, undo checkpoint
    included, so the user can undo back to the previous structure.
    Returns whether the canvas was cleared.
    """
    clear = args.get("clear", True)
    if clear is None:
        clear = True
    if not isinstance(clear, bool):
        raise ValueError("'clear' must be a boolean")
    if clear:
        ctx.clear_canvas(push_to_undo=True)
    return clear


_XYZ_SETTING_KEYS = ("skip_chemistry_checks", "always_ask_charge")
_MISSING = object()


@contextlib.contextmanager
def _xyz_charge_override(
    ctx: Any, charge: int | None, skip: bool
) -> Iterator[dict[str, Any]]:
    """Answer MoleditPy's XYZ charge prompt on the caller's behalf.

    Loading XYZ text first tries bond perception with charge 0 and, when that
    fails (or 'always ask' is on), opens a modal charge dialog. Over MCP no
    one is there to answer it, so for the duration of the call the prompt is
    replaced by one that returns *charge* once and then "skip chemistry"
    (a second prompt means perception failed with that charge; looping on the
    same answer would never end). An explicit *charge* also bypasses the
    silent charge-0 attempt, which can "succeed" with wrong bond orders for
    an ion. The app's settings and prompt are restored afterwards.

    From MoleditPy 5.3.1, an XYZ containing an element RDKit cannot assign
    bond orders to (d/f-block metals) asks no charge: it asks
    confirm_distance_bonds() whether to load distance-based bonds, and that
    is answered "yes" here. A *charge* given for such a file is not applied.
    """
    state: dict[str, Any] = {"prompts": 0, "fallback": False}
    mw = ctx.get_main_window() if hasattr(ctx, "get_main_window") else None
    io_mgr = getattr(mw, "io_manager", None)
    settings = getattr(getattr(mw, "init_manager", None), "settings", None)
    if io_mgr is None or not isinstance(settings, dict):
        yield state
        return

    def _prompt() -> tuple:
        state["prompts"] += 1
        if charge is not None and state["prompts"] == 1:
            return charge, True, False
        state["fallback"] = True
        return 0, True, True

    def _confirm(_elements: str) -> bool:
        return True

    answers = {"prompt_for_charge": _prompt, "confirm_distance_bonds": _confirm}
    own = vars(io_mgr) if hasattr(io_mgr, "__dict__") else {}
    saved_answers = {name: own.get(name, _MISSING) for name in answers}
    saved = {k: settings.get(k, _MISSING) for k in _XYZ_SETTING_KEYS}
    for name, answer in answers.items():
        setattr(io_mgr, name, answer)
    if skip:
        settings["skip_chemistry_checks"] = True
    elif charge is not None:
        settings["skip_chemistry_checks"] = False
        settings["always_ask_charge"] = True
    else:
        settings["skip_chemistry_checks"] = False
        settings["always_ask_charge"] = False
    try:
        yield state
    finally:
        for name, original in saved_answers.items():
            if original is _MISSING:
                delattr(io_mgr, name)
            else:
                setattr(io_mgr, name, original)
        for key, value in saved.items():
            if value is _MISSING:
                settings.pop(key, None)
            else:
                settings[key] = value


_UNSAVED_MESSAGE = (
    "MoleditPy has unsaved changes, and loading would replace them. Nothing "
    "was loaded. Save the document in MoleditPy first, or call again with "
    "discard_unsaved=true to discard the changes and load."
)


def _document_has_unsaved_work(mw: Any, state_mgr: Any) -> bool:
    """Whether the app's check_unsaved_changes would open its dialog: there
    are unsaved changes and the document is not empty."""
    if not getattr(state_mgr, "has_unsaved_changes", False):
        return False
    data = getattr(state_mgr, "data", None)
    atoms = getattr(data, "atoms", None)
    current_3d = getattr(getattr(mw, "view_3d_manager", None), "current_mol", None)
    return bool(atoms) or current_3d is not None


@contextlib.contextmanager
def _unsaved_changes_override(ctx: Any, discard: bool) -> Iterator[dict[str, Any]]:
    """Answer MoleditPy's "Unsaved Changes" question on the caller's behalf.

    Loading a new document first calls ``state_manager.check_unsaved_changes``,
    which opens a modal Yes/No/Cancel box when the document has unsaved
    edits -- and MCP edits (edit_bonds, delete_atoms, ...) always leave some.
    Over MCP no one is there to answer it, so the call would time out with
    the box left on screen. For the duration of the call the check is
    replaced: with *discard* it proceeds (the "No" answer); otherwise it
    cancels the load when there is unsaved work and sets ``blocked``, so the
    caller can report it instead of silently throwing the edits away.
    """
    state: dict[str, Any] = {"blocked": False}
    mw = ctx.get_main_window() if hasattr(ctx, "get_main_window") else None
    state_mgr = getattr(mw, "state_manager", None)
    if state_mgr is None or not hasattr(state_mgr, "check_unsaved_changes"):
        yield state
        return

    def _check() -> bool:
        if discard or not _document_has_unsaved_work(mw, state_mgr):
            return True
        state["blocked"] = True
        return False

    own = vars(state_mgr) if hasattr(state_mgr, "__dict__") else {}
    saved = own.get("check_unsaved_changes", _MISSING)
    state_mgr.check_unsaved_changes = _check
    try:
        yield state
    finally:
        if saved is _MISSING:
            try:
                del state_mgr.check_unsaved_changes
            except AttributeError:
                pass
        else:
            state_mgr.check_unsaved_changes = saved


def _show_xyz_result(
    mol: Any, charge: int | None, state: dict[str, Any]
) -> dict[str, Any]:
    """Summarize how an XYZ load went: which charge was used, whether bond
    perception was skipped (distance-based bonds only), and why."""
    if mol is None:
        return {"success": False}
    skipped = bool(
        mol.HasProp("_xyz_skip_checks") and mol.GetIntProp("_xyz_skip_checks")
    )
    result: dict[str, Any] = {
        "success": True,
        "chemistry_skipped": skipped,
        "charge": None
        if skipped
        else (mol.GetIntProp("_xyz_charge") if mol.HasProp("_xyz_charge") else charge),
        "num_atoms": mol.GetNumAtoms(),
        "num_bonds": mol.GetNumBonds(),
    }
    # Set by MoleditPy 5.3.1+ for elements RDKit cannot assign bond orders to.
    if mol.HasProp("_xyz_no_valence_elements"):
        elements = mol.GetProp("_xyz_no_valence_elements")
        note = (
            f"RDKit cannot assign bond orders to {elements}, so bonds were "
            "estimated from interatomic distances."
        )
        if charge is not None:
            note += f" The charge {charge} was not applied."
        result["note"] = note
    elif state.get("fallback"):
        result["note"] = (
            f"Bond perception failed with charge {charge}; loaded with distance-based bonds."
            if charge is not None
            else "Bond perception failed with charge 0; loaded with distance-based bonds. "
            "Pass 'charge' for ions."
        )
    return result


def _get_mapped_smiles(ctx: Any) -> dict[str, Any]:
    """
    Return the current molecule's SMILES with every atom's RDKit index
    embedded as an atom map number (map number = index + 1, because RDKit
    reserves map number 0 for "unmapped"). Lets an AI client identify which
    atom_index to target in apply_reaction_smarts / highlight_atoms.
    """
    from rdkit import Chem  # pylint: disable=import-outside-toplevel

    mol = ctx.current_molecule
    if mol is None:
        return {"loaded": False, "mapped_smiles": None, "atoms": []}
    tagged = Chem.Mol(mol)
    atoms = []
    for atom in tagged.GetAtoms():
        idx = atom.GetIdx()
        atom.SetAtomMapNum(idx + 1)
        atoms.append({"index": idx, "map_num": idx + 1, "symbol": atom.GetSymbol()})
    return {
        "loaded": True,
        "mapped_smiles": Chem.MolToSmiles(tagged),
        "atoms": atoms,
    }


def _select_product_by_anchor(
    rxn: Any, reactant: Any, products: Any, atom_index: Any
) -> int | None:
    """
    Pick the RunReactants product whose match contains *atom_index*.

    RunReactants enumerates products in the same order as
    GetSubstructMatches(uniquify=False) enumerates matches, so the match
    index maps onto the product index. Among matches containing the anchor
    atom, the product retaining the most atoms is preferred (same heuristic
    as the Chat with Molecule plugin). Reject an unmatched anchor.
    """
    if atom_index is None:
        return 0
    try:
        target = _int_arg(atom_index, "atom index")
        matches = reactant.GetSubstructMatches(rxn.GetReactants()[0], uniquify=False)
        candidates = []
        for i, match in enumerate(matches):
            if i >= len(products):
                break
            if target in match and products[i]:
                candidates.append((i, products[i][0].GetNumAtoms()))
        if candidates:
            candidates.sort(key=lambda item: item[1], reverse=True)
            return candidates[0][0]
        logger.warning("Anchor atom %s not found in any reaction match", target)
    except Exception:  # pylint: disable=broad-except
        raise ValueError(
            "Cannot identify a reaction product for the anchor atom"
        ) from None
    return None


def _clean_reaction_product(new_mol: Any) -> Any:
    """Sanitize a raw reaction product, or return None if it is not a molecule.

    Returning None rather than raising lets the caller retry the reaction on a
    differently prepared reactant.
    """
    from rdkit import Chem  # pylint: disable=import-outside-toplevel

    try:
        new_mol.UpdatePropertyCache(strict=False)
        Chem.SanitizeMol(new_mol)
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("Product sanitization warning: %s", exc)
    try:
        new_mol = Chem.RemoveHs(
            new_mol, implicitOnly=False, updateExplicitCount=True, sanitize=True
        )
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("RemoveHs failed on product: %s", exc)

    # Template atom maps leak into the product; strip them before export.
    for atom in new_mol.GetAtoms():
        atom.SetAtomMapNum(0)

    try:
        return Chem.MolFromSmiles(Chem.MolToSmiles(new_mol))
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("Product SMILES round-trip failed: %s", exc)
        return None


def _apply_reaction_smarts(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    """
    Apply a Reaction SMARTS transformation to the current molecule and load
    the product into the 2D editor.

    Adapted from the Chat with Molecule plugin's apply_transformation flow:
    run the reaction with explicit hydrogens (retry implicit), optionally
    anchor the match site to *atom_index*, guard against destructive
    products, then sanitize and round-trip through SMILES.
    """
    from rdkit import Chem  # pylint: disable=import-outside-toplevel
    from rdkit.Chem import AllChem  # pylint: disable=import-outside-toplevel

    reaction_smarts = (args.get("reaction_smarts") or "").strip()
    if not reaction_smarts:
        raise ValueError("'reaction_smarts' argument is required")

    mol = ctx.current_molecule
    if mol is None:
        raise ValueError("No molecule loaded")

    anchor = args.get("atom_index")
    if anchor is not None:
        anchor = _check_atom_index(mol, anchor)

    try:
        rxn = AllChem.ReactionFromSmarts(reaction_smarts)
    except Exception as exc:
        raise ValueError(f"Invalid reaction SMARTS: {exc}") from exc
    if rxn is None or rxn.GetNumProductTemplates() == 0:
        raise ValueError(
            "Invalid reaction SMARTS: pattern must define at least one product template."
        )

    # Try with explicit hydrogens first so a SMARTS can match [H], then without.
    # Both attempts are needed: AddHs turns hydrogens into real atoms, so a
    # product that lowers a mapped atom's hydrogen count ([CH2:1] -> [CH:1]=)
    # leaves those atoms bonded and the product is over-valent. Retrying only on
    # "no match" missed that -- every oxidation-style pattern (alcohol to
    # aldehyde or ketone, amine to imine) failed with "refine the SMARTS" even
    # though the SMARTS was right.
    attempt = None
    matched = False
    for candidate in (Chem.AddHs(mol), mol):
        products = rxn.RunReactants((candidate,))
        if not products:
            continue
        selected = _select_product_by_anchor(rxn, candidate, products, anchor)
        if selected is None or not products[selected]:
            continue
        matched = True
        clean_mol = _clean_reaction_product(products[selected][0])
        if clean_mol is not None:
            attempt = (products, selected, clean_mol)
            break

    if attempt is None:
        # "Did not match" only when neither attempt matched: an explicit-H
        # match whose product failed sanitization, followed by an implicit-H
        # attempt that matched nothing, is a bad product, not a bad pattern.
        if not matched:
            raise ValueError(
                "The reaction pattern did not match the current molecule. "
                "Check the SMARTS (explicit [H] atoms are available for matching)."
            )
        raise ValueError(
            "Transformation produced an invalid molecule (failed sanitization). "
            "Refine the reaction SMARTS."
        )
    products, selected, clean_mol = attempt

    # Compare heavy atoms on both sides: the editor molecule may carry
    # explicit hydrogens (e.g. after 3D conversion) while clean_mol is
    # H-stripped, and mixing the two counts falsely trips the guard.
    orig_count = mol.GetNumHeavyAtoms()
    new_count = clean_mol.GetNumHeavyAtoms()
    if orig_count > 5 and new_count < orig_count * 0.7:
        raise ValueError(
            f"Safety guard: transformation caused massive atom loss "
            f"({orig_count} -> {new_count} heavy atoms). Aborted."
        )

    final_smiles = Chem.MolToSmiles(clean_mol)
    # Atom indices are reassigned by the SMILES round-trip, so pre-apply
    # atom_index values are stale. Report the new mapping (map = index + 1)
    # computed from a re-parse of final_smiles — the same string the editor
    # is about to load — so chained transformations can target atoms
    # without an extra get_mapped_smiles call.
    mapped_smiles = None
    report_mol = Chem.MolFromSmiles(final_smiles)
    if report_mol is not None:
        for atom in report_mol.GetAtoms():
            atom.SetAtomMapNum(atom.GetIdx() + 1)
        mapped_smiles = Chem.MolToSmiles(report_mol)
    # load_from_smiles ADDS to the canvas; clear the original molecule first
    # so the product replaces it. No intermediate undo checkpoint — a single
    # undo must restore the pre-transformation state, not an empty canvas.
    ctx.clear_canvas(push_to_undo=False)
    ctx.load_from_smiles(final_smiles)
    ctx.push_undo_checkpoint()
    # ctx.current_molecule reads the 3D manager's molecule, which only the
    # 2D->3D pipeline populates. Without converting, the next
    # apply_reaction_smarts would see no molecule, breaking chained edits.
    converted_3d = False
    if args.get("convert_to_3d", True):
        try:
            _trigger_3d_conversion(ctx)
            converted_3d = True
        except Exception as exc:  # pylint: disable=broad-except
            logger.warning("Post-transformation 3D conversion failed: %s", exc)
    ctx.refresh_ui()
    return {
        "success": True,
        "smiles": final_smiles,
        "num_products": len(products),
        "selected_product": selected,
        "converted_3d": converted_3d,
        "mapped_smiles": mapped_smiles,
    }


def _exit_3d_mode(ctx: Any) -> dict[str, Any]:
    """Switch the UI back to 2D editing mode (counterpart of enter_3d_mode)."""
    # Not in the PluginContext API yet; used as soon as a future app adds it.
    exit_fn = getattr(ctx, "exit_3d_viewer_mode", None)
    if exit_fn is not None:
        exit_fn()
        return {"success": True}
    mw = ctx.get_main_window()
    if mw is None or not hasattr(mw, "ui_manager"):
        raise ValueError("Main window UI manager is not available")
    fn = getattr(mw.ui_manager, "restore_ui_for_editing", None)
    if fn is None:
        raise ValueError(
            "This MoleditPy version does not support exiting 3D viewer mode"
        )
    fn()
    return {"success": True}


def _trigger_3d_conversion(ctx: Any) -> dict[str, Any]:
    # Prefer the native compute manager (non-blocking trigger).
    mw = ctx.get_main_window()
    if mw is not None and hasattr(mw, "compute_manager"):
        cm = mw.compute_manager
        if hasattr(cm, "trigger_conversion"):
            cm.trigger_conversion()
            # Runs in a worker thread; poll get_3d_conversion_status.
            return {"success": True, "async": True}
    # Fallback: RDKit ETKDG + MMFF in-thread.
    from rdkit import Chem  # pylint: disable=import-outside-toplevel
    from rdkit.Chem import AllChem  # pylint: disable=import-outside-toplevel

    mol = ctx.current_molecule
    if mol is None:
        raise ValueError("No molecule loaded")
    mol_h = Chem.AddHs(mol)
    if AllChem.EmbedMolecule(mol_h, AllChem.ETKDGv3()) != 0:
        raise ValueError("3D embedding failed — molecule may be too constrained")
    AllChem.MMFFOptimizeMolecule(mol_h)
    ctx.current_molecule = mol_h
    ctx.push_undo_checkpoint()
    ctx.enter_3d_viewer_mode()
    ctx.refresh_ui()
    return {"success": True}


def _get_3d_conversion_status(ctx: Any) -> dict[str, Any]:
    """Whether a background 2D-to-3D conversion is still running, and the
    outcome once it is not (a failure leaves its message in the status bar)."""
    mw = ctx.get_main_window()
    cm = getattr(mw, "compute_manager", None) if mw is not None else None
    running = bool(
        getattr(cm, "_conversion_run_ids", None)
        or getattr(cm, "active_worker_ids", None)
    )
    mol = ctx.current_molecule
    message = ""
    status_bar = getattr(mw, "statusBar", None) if mw is not None else None
    if callable(status_bar):
        try:
            message = str(status_bar().currentMessage() or "")
        except Exception:  # pylint: disable=broad-except
            logger.debug("Status bar message unavailable", exc_info=True)
    return {
        "running": running,
        "has_3d": mol is not None and mol.GetNumConformers() > 0,
        "message": message,
    }


def _find_moleditpy_spec() -> Any:
    """Return the importlib.util spec for the moleditpy package (tries both install names)."""
    import importlib.util  # pylint: disable=import-outside-toplevel

    for name in ("moleditpy", "moleditpy_linux"):
        spec = importlib.util.find_spec(name)
        if spec is not None and spec.submodule_search_locations:
            return spec
    raise ValueError(
        "moleditpy package not found in the current Python environment. "
        "Tried package names: moleditpy, moleditpy_linux."
    )


def _moleditpy_pkg_root() -> Any:
    """Resolved root directory of the installed moleditpy package."""
    from pathlib import Path  # pylint: disable=import-outside-toplevel

    return Path(_find_moleditpy_spec().submodule_search_locations[0]).resolve()


def _resolve_in_package(pkg_root: Any, rel_path: str) -> Any:
    """Resolve *rel_path* under *pkg_root*, refusing anything that escapes it."""
    from pathlib import Path  # pylint: disable=import-outside-toplevel

    refuse_network_path(rel_path)
    if Path(rel_path).is_absolute():
        raise ValueError(f"Path {rel_path!r} is outside the moleditpy package")
    target = (pkg_root / rel_path).resolve()
    try:
        target.relative_to(pkg_root)
    except ValueError:
        raise ValueError(
            f"Path {rel_path!r} is outside the moleditpy package"
        ) from None
    return target


def _list_app_source_tree(args: dict[str, Any]) -> dict[str, Any]:
    pkg_root = _moleditpy_pkg_root()
    rel_path = (args.get("path") or "").strip()
    start = _resolve_in_package(pkg_root, rel_path) if rel_path else pkg_root
    if not start.is_dir():
        raise ValueError(f"{rel_path!r} is not a directory in the moleditpy package")
    lines: list[str] = [f"{start.name}/  [{start}]"]
    _append_tree(start, "", lines)
    return {"content": "\n".join(lines)}


def _is_link(path: Any) -> bool:
    import stat

    try:
        info = path.lstat()
        return stat.S_ISLNK(info.st_mode) or bool(
            getattr(info, "st_file_attributes", 0)
            & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
        )
    except OSError:
        return True


def _append_tree(directory: Any, prefix: str, lines: list[str]) -> None:
    from pathlib import Path  # pylint: disable=import-outside-toplevel

    skip = {"__pycache__", ".git", ".mypy_cache", ".pytest_cache"}
    entries = sorted(
        [
            e
            for e in Path(directory).iterdir()
            if e.name not in skip
            and not e.name.endswith((".pyc", ".pyo"))
            and not _is_link(e)
        ],
        key=lambda p: (p.is_file(), p.name.lower()),
    )
    for i, entry in enumerate(entries):
        is_last = i == len(entries) - 1
        connector = "└── " if is_last else "├── "
        if entry.is_dir():
            lines.append(f"{prefix}{connector}{entry.name}/")
            _append_tree(entry, prefix + ("    " if is_last else "│   "), lines)
        else:
            lines.append(
                f"{prefix}{connector}{entry.name}  ({entry.stat().st_size:,} bytes)"
            )


def _get_app_source_root() -> dict[str, Any]:
    return {"root": str(_moleditpy_pkg_root())}


def _get_app_source(args: dict[str, Any]) -> dict[str, Any]:
    rel_path = (args.get("path") or "").strip()
    if not rel_path:
        raise ValueError("'path' argument is required")
    target = _resolve_in_package(_moleditpy_pkg_root(), rel_path)
    if target.is_dir():
        entries = sorted(target.iterdir(), key=lambda p: (p.is_file(), p.name.lower()))
        lines = [f"Directory listing: {rel_path}"]
        for e in entries:
            lines.append(
                f"  {'[dir]' if e.is_dir() else '[file]'}  {e.name}"
                + (f"  ({e.stat().st_size:,} bytes)" if e.is_file() else "")
            )
        return {"type": "directory", "content": "\n".join(lines)}
    if not target.exists():
        raise ValueError(f"{rel_path!r} does not exist in the moleditpy package")
    size = target.stat().st_size
    if size > 200 * 1024:
        raise ValueError(
            f"File is {size:,} bytes; exceeds the 200 KB read limit for source files"
        )
    return {"type": "file", "content": target.read_text(encoding="utf-8")}


RUN_PYTHON_ALLOW = "allow"
RUN_PYTHON_ASK = "ask"
RUN_PYTHON_OFF = "off"
RUN_PYTHON_MODES = (RUN_PYTHON_ALLOW, RUN_PYTHON_ASK, RUN_PYTHON_OFF)

#: How much of the code the approval dialog shows. The rest still runs, so the
#: dialog says when there is more than it can show.
_RUN_PYTHON_PREVIEW_CHARS = 4000


class RunPythonRefused(ValueError):
    """run_python is switched off, or the user said no to this call."""


def run_python_mode(ctx: Any) -> str:
    """What the user allows run_python to do. Anything unreadable is "allow",
    the behaviour before the setting existed."""
    mode = ctx.get_setting("run_python_mode", RUN_PYTHON_ALLOW)
    return mode if mode in RUN_PYTHON_MODES else RUN_PYTHON_ALLOW


def _run_python(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    import contextlib  # pylint: disable=import-outside-toplevel
    import io  # pylint: disable=import-outside-toplevel

    raw_code = args.get("code")
    code = raw_code.strip() if isinstance(raw_code, str) else ""
    if not code:
        raise ValueError("'code' argument is required")
    # Decided here, on the GUI thread, from the user's own setting: the file
    # sandbox and its approval dialogs mean nothing to code that can open any
    # file and rewrite those settings itself.
    mode = run_python_mode(ctx)
    if mode == RUN_PYTHON_OFF:
        raise RunPythonRefused(
            "run_python is switched off in MCP Server > Status & Settings. "
            "Only the user can enable it there; do not retry."
        )
    if mode == RUN_PYTHON_ASK:
        shown = code[:_RUN_PYTHON_PREVIEW_CHARS]
        more = len(code) - len(shown)
        text = (
            "An MCP client asks to run this Python code inside MoleditPy. It "
            "runs with your full access to this computer, not only to the "
            "molecule:\n\n"
            f"{shown}\n\n"
            + (f"... and {more:,} more characters not shown.\n\n" if more > 0 else "")
            + "Run it?"
        )
        if not _ask_user(ctx, "MCP Server: run Python code?", text):
            raise RunPythonRefused(
                "The user declined to run this code; nothing was executed. "
                "Do not retry the same request."
            )
    namespace: dict[str, Any] = {"ctx": ctx, "result": None}
    stdout_buf = io.StringIO()
    stderr_buf = io.StringIO()
    with contextlib.redirect_stdout(stdout_buf), contextlib.redirect_stderr(stderr_buf):
        try:
            exec(code, namespace)  # noqa: S102
        except (SystemExit, KeyboardInterrupt) as exc:
            raise RuntimeError(
                f"run_python aborted with {type(exc).__name__}: {exc}"
            ) from None
    return {
        "stdout": stdout_buf.getvalue(),
        "stderr": stderr_buf.getvalue(),
        "result": repr(namespace.get("result")),
    }


# The same two functions as in server.py. Each module is loaded on its own by
# the test suite, so neither can import from the other or from a third.
def is_network_path(path: str) -> bool:
    """A UNC or Windows device path: ``\\\\host\\share``, ``//host/share``, ``\\\\.\\pipe``.



    By its spelling alone, so nothing has to touch the path to find out.

    """

    text = str(path).strip()

    return len(text) >= 2 and text[0] in "\\/" and text[1] in "\\/"


def refuse_network_path(path: str) -> None:
    """Raise before a client-supplied path can make this process reach a host.



    Resolving or testing a UNC path on Windows opens an SMB connection to the

    host it names and offers the user's credentials to it. A folder on a share

    can still be the base directory: the user picks that in the dialog, and

    paths relative to it are unaffected.

    """

    if is_network_path(path):
        raise ValueError(
            "Network (UNC) and device paths are not accepted from an MCP "
            "client. Use a path on a local drive, or one relative to the base "
            "directory."
        )


def _get_file_io_config(ctx: Any) -> dict[str, Any]:
    base_dir = ctx.get_setting("file_io_base_dir", None)
    exts_raw = ctx.get_setting("file_io_allowed_extensions", None)
    allowed_exts = sorted(
        set(exts_raw) if exts_raw is not None else _DEFAULT_EXTENSIONS
    )
    return {
        "base_dir": base_dir,
        "allowed_extensions": allowed_exts,
        "read_roots": _read_roots(ctx),
    }


def _read_roots(ctx: Any) -> list[str]:
    """The user-approved read-only folders that still exist."""
    raw = ctx.get_setting("file_io_read_roots", None)
    if not isinstance(raw, (list, tuple)):
        return []
    import os  # pylint: disable=import-outside-toplevel

    return [str(r) for r in raw if isinstance(r, str) and os.path.isdir(r)]


#: The approval dialog closes itself as "No" after this long -- shorter than
#: the server's wait for the answer (APPROVAL_WAIT_SECONDS in server.py), so a
#: late "Yes" can never apply a change the client was already told failed.
APPROVAL_TIMEOUT_MS = 240_000

_approval_pending = False


def _ask_user(ctx: Any, title: str, text: str) -> bool:
    """Modal Yes/No in the app window, defaulting to No.

    Approval has to come from the person at the MoleditPy window, not from
    the MCP client: a client asking for wider file access must not be able
    to grant it to itself. A modal dialog runs a nested event loop in which
    further MCP requests are still served, so a second approval request
    while one is open is refused instead of stacking dialogs.
    """
    global _approval_pending  # pylint: disable=global-statement
    if _approval_pending:
        raise ValueError("Another request is waiting for the user's answer.")
    from PySide6.QtWidgets import QMessageBox  # pylint: disable=import-outside-toplevel

    parent = ctx.get_main_window() if hasattr(ctx, "get_main_window") else None
    box = QMessageBox(parent)
    box.setWindowTitle(title)
    box.setTextFormat(Qt.TextFormat.PlainText)
    box.setText(text)
    box.setStandardButtons(
        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
    )
    box.setDefaultButton(QMessageBox.StandardButton.No)
    timer = QTimer(box)
    timer.setSingleShot(True)
    timer.timeout.connect(box.reject)
    timer.start(APPROVAL_TIMEOUT_MS)
    _approval_pending = True
    try:
        answer = box.exec()
    finally:
        timer.stop()
        _approval_pending = False
    return answer == QMessageBox.StandardButton.Yes


def _request_read_folder(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    """Add a read-only folder after the user approves it in the app."""
    import os  # pylint: disable=import-outside-toplevel

    path = args.get("path")
    if isinstance(path, str):
        # Before isdir(): on Windows that alone opens a connection to the host
        # a UNC path names, and the user has not been asked anything yet.
        refuse_network_path(path)
    if not isinstance(path, str) or not os.path.isabs(path) or not os.path.isdir(path):
        raise ValueError("'path' must be an existing absolute directory")
    target = os.path.realpath(path)
    roots = _read_roots(ctx)
    base = ctx.get_setting("file_io_base_dir", None)
    for root in roots + ([base] if base else []):
        real = os.path.realpath(root)
        try:
            inside = os.path.commonpath([real, target]) == real
        except ValueError:  # different drives on Windows
            inside = False
        if inside:
            return {"added": False, "already_readable": True, "read_roots": roots}
    reason = str(args.get("reason") or "").strip()
    text = (
        "An MCP client asks for READ-ONLY access to this folder "
        "(and everything below it):\n\n"
        f"{target}\n\n"
        + (f"Reason given: {reason}\n\n" if reason else "")
        + "Files there can be read, listed and loaded, never written or "
        "deleted. You can remove the folder later in MCP Server > "
        "Status & Settings.\n\nAllow?"
    )
    if not _ask_user(ctx, "MCP Server: allow read access?", text):
        return {"added": False, "declined": True, "read_roots": _read_roots(ctx)}
    roots = _read_roots(ctx)
    if not any(
        os.path.normcase(os.path.realpath(r)) == os.path.normcase(target) for r in roots
    ):
        roots.append(target)
        ctx.set_setting("file_io_read_roots", roots)
    ctx.show_status_message(f"MCP read-only folder added: {target}", 5000)
    return {"added": True, "read_roots": roots}


def _set_file_io_config(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    changes = []
    if "base_dir" in args and args["base_dir"] != ctx.get_setting(
        "file_io_base_dir", None
    ):
        changes.append(
            "Base directory (read AND write, including delete):\n"
            f"  {ctx.get_setting('file_io_base_dir', None) or '(not set)'}\n"
            f"  -> {args['base_dir']}"
        )
    if "allowed_extensions" in args:
        current = _get_file_io_config(ctx)["allowed_extensions"]
        wanted = sorted(
            {e if e.startswith(".") else f".{e}" for e in args["allowed_extensions"]}
        )
        if wanted != current:
            changes.append(
                f"Allowed extensions:\n  {', '.join(current)}\n  -> {', '.join(wanted)}"
            )
    if changes and not _ask_user(
        ctx,
        "MCP Server: change file access?",
        "An MCP client asks to change the file I/O sandbox:\n\n"
        + "\n\n".join(changes)
        + "\n\nAllow?",
    ):
        return {"success": False, "declined": True}
    if "base_dir" in args:
        ctx.set_setting("file_io_base_dir", args["base_dir"])
        ctx.show_status_message(
            f"MCP file I/O base directory set to: {args['base_dir']}", 5000
        )
    if "allowed_extensions" in args:
        # Fully validated by the server (normalize_extensions); the '.'
        # prefix is kept here too for direct callers.
        exts = [e if e.startswith(".") else f".{e}" for e in args["allowed_extensions"]]
        ctx.set_setting("file_io_allowed_extensions", exts)
    return {"success": True}


# ---------------------------------------------------------------------------
# Molecule image
# ---------------------------------------------------------------------------


def _clamp_dimension(value: Any, default: int = 900) -> int:
    """Pixel dimensions are clamped, not validated away: a client guessing a
    huge canvas is far more likely than one trying to abuse the renderer, and
    clamping keeps the call useful instead of just failing it."""
    if isinstance(value, bool):
        pixels = default
    else:
        try:
            pixels = int(value)
        except (TypeError, ValueError, OverflowError):
            pixels = default
    return max(128, min(pixels, 2048))


def _get_molecule_image(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    """Render the current molecule to a PNG, base64-encoded for the MCP
    ``image`` content type.

    Both views are read straight off the public ``PluginContext`` API
    (``ctx.scene`` for the 2D canvas, ``ctx.plotter`` for the 3D viewer), so
    this never reaches past what a plugin is already allowed to touch.
    """
    view = (args.get("view") or "auto").strip().lower()
    if view not in ("auto", "2d", "3d"):
        raise ValueError("'view' must be 'auto', '2d', or '3d'")
    width = _clamp_dimension(args.get("width", 900), 900)
    height = _clamp_dimension(args.get("height", 700), 700)

    if view == "auto":
        mol = ctx.current_molecule
        has_3d = (
            ctx.plotter is not None and mol is not None and mol.GetNumConformers() > 0
        )
        view = "3d" if has_3d else "2d"

    background = args.get("background")
    if background is not None and (
        not isinstance(background, str) or not background.strip()
    ):
        raise ValueError(
            "'background' must be a color like 'white' or '#ffffff', or 'transparent'"
        )
    extra = (background,) if background is not None else ()
    if view == "3d":
        with _atom_index_labels(ctx, bool(args.get("atom_labels", False))):
            png_bytes = _render_3d_png(ctx, width, height, *extra)
    else:
        png_bytes = _render_2d_png(ctx, width, height, *extra)
    if not png_bytes:
        empty = "3D viewer" if view == "3d" else "2D canvas"
        raise ValueError(
            f"Nothing to render: the {empty} is empty. Load a molecule first "
            + ("(trigger_3d_conversion may also be needed)." if view == "3d" else ".")
        )

    import base64  # pylint: disable=import-outside-toplevel

    return {
        "view": view,
        "width": width,
        "height": height,
        "mime_type": "image/png",
        "image_base64": base64.b64encode(png_bytes).decode("ascii"),
    }


def _render_2d_png(
    ctx: Any, width: int, height: int, background: str | None = None
) -> bytes | None:
    """The 2D canvas, rendered to PNG bytes via QGraphicsScene.render()."""
    # Before the Qt imports: "there is no canvas" is answerable without them,
    # and the environment that has no PySide6 at all is exactly the one that
    # reaches this function with no scene.
    scene = ctx.scene
    if scene is None:
        return None

    from PySide6.QtCore import (  # pylint: disable=import-outside-toplevel
        QBuffer,
        QIODevice,
        QRectF,
    )
    from PySide6.QtGui import (  # pylint: disable=import-outside-toplevel
        QColor,
        QImage,
        QPainter,
    )

    source = scene.itemsBoundingRect()
    if source is None or source.isEmpty():
        return None
    # A small margin so atoms at the very edge of the bounding rect are not
    # clipped against the image border.
    margin = max(source.width(), source.height()) * 0.08 or 10.0
    source = source.adjusted(-margin, -margin, margin, margin)

    image = QImage(width, height, QImage.Format.Format_ARGB32)
    if background is not None and background.strip().lower() == "transparent":
        image.fill(QColor(0, 0, 0, 0))
    else:
        fill = QColor(background.strip() if background else "white")
        image.fill(fill if fill.isValid() else QColor("white"))
    painter = QPainter(image)
    try:
        scene.render(painter, QRectF(0, 0, width, height), source)
    finally:
        painter.end()

    buffer = QBuffer()
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    image.save(buffer, "PNG")
    data = bytes(buffer.data())
    buffer.close()
    return data or None


def _render_3d_png(
    ctx: Any, width: int, height: int, background: str | None = None
) -> bytes | None:
    """The 3D viewer, rendered to PNG bytes via the PyVista plotter.

    Through a temp file rather than ``return_img``: PyVista's in-memory array
    path returns RGB(A) pixels this function would then have to encode to PNG
    itself, while ``screenshot(path)`` already writes real PNG bytes -- one
    less place for a color-channel or byte-order mistake to hide.
    """
    import os  # pylint: disable=import-outside-toplevel
    import tempfile  # pylint: disable=import-outside-toplevel

    plotter = ctx.plotter
    if plotter is None:
        return None
    handle, path = tempfile.mkstemp(suffix=".png")
    os.close(handle)
    # PyVista's screenshot(window_size=...) assigns the size to the plotter and
    # never puts it back, so asking for an image would silently resize the
    # viewer the user is looking at -- and this tool is annotated read-only.
    previous = getattr(plotter, "window_size", None)
    transparent = background is not None and background.strip().lower() == "transparent"
    old_background = None
    try:
        if background is not None and not transparent:
            old_background = getattr(plotter, "background_color", None)
            plotter.set_background(background.strip())
        shot_kwargs: dict[str, Any] = {"window_size": [width, height]}
        if transparent:
            shot_kwargs["transparent_background"] = True
        # pyvistaqt's render() goes through a Qt signal (threaded on macOS),
        # so a capture straight after a style change or redraw could read a
        # frame not yet drawn. Draw it synchronously first.
        render_window = getattr(plotter, "render_window", None)
        if render_window is not None:
            try:
                render_window.Render()
            except Exception:  # pylint: disable=broad-except
                logger.debug("Synchronous pre-capture render failed", exc_info=True)
        plotter.screenshot(path, **shot_kwargs)
        with open(path, "rb") as file_obj:
            return file_obj.read() or None
    finally:
        if old_background is not None:
            try:
                plotter.set_background(old_background)
                plotter.render()
            except Exception:  # pylint: disable=broad-except
                logger.debug("3D viewer background not restored")
        if previous is not None:
            try:
                plotter.window_size = previous
            except Exception:  # pylint: disable=broad-except
                # A plotter that will not take its own size back is not a
                # reason to fail a screenshot that already succeeded.
                logger.debug("3D viewer size not restored")
        try:
            os.unlink(path)
        except OSError:
            logger.debug("Temp screenshot not removed: %s", path)


@contextlib.contextmanager
def _atom_index_labels(ctx: Any, enabled: bool) -> Iterator[None]:
    """Overlay 0-based atom indices on the 3D viewer for one capture, then
    remove them so the user's view is left as it was."""
    plotter = ctx.plotter
    mol = ctx.current_molecule
    if not enabled or plotter is None or mol is None or mol.GetNumConformers() == 0:
        yield
        return
    conf = mol.GetConformer()
    points = [list(conf.GetAtomPosition(i)) for i in range(mol.GetNumAtoms())]
    actor = plotter.add_point_labels(
        points,
        [str(i) for i in range(len(points))],
        font_size=14,
        text_color="black",
        shape_color="white",
        shape_opacity=0.6,
        show_points=False,
        always_visible=True,
        name="_mcp_atom_index_labels",
    )
    try:
        yield
    finally:
        try:
            plotter.remove_actor(actor)
            plotter.render()
        except Exception:  # pylint: disable=broad-except
            logger.debug("Atom index labels not removed")


# ---------------------------------------------------------------------------
# 3D camera
# ---------------------------------------------------------------------------


def _vec3(value: Any, what: str) -> list[float]:
    """A finite 3-vector from a JSON list, or ValueError naming the argument."""
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        raise ValueError(f"'{what}' must be a list of 3 numbers")
    try:
        out = [float(v) for v in value]
    except (TypeError, ValueError):
        raise ValueError(f"'{what}' must be a list of 3 numbers") from None
    if not all(math.isfinite(v) for v in out):
        raise ValueError(f"'{what}' must contain finite numbers")
    return out


def _camera_state(plotter: Any) -> dict[str, Any]:
    pos, focal, up = plotter.camera_position
    state = {
        "position": [round(float(v), 4) for v in pos],
        "focal_point": [round(float(v), 4) for v in focal],
        "view_up": [round(float(v), 4) for v in up],
    }
    parallel = getattr(getattr(plotter, "camera", None), "parallel_projection", None)
    if isinstance(parallel, bool):
        state["parallel_projection"] = parallel
    return state


def _atom_coords(ctx: Any) -> list[list[float]]:
    mol = ctx.current_molecule
    if mol is None or mol.GetNumConformers() == 0:
        raise ValueError("No 3D structure is loaded.")
    conf = mol.GetConformer()
    return [list(map(float, conf.GetAtomPosition(i))) for i in range(mol.GetNumAtoms())]


def _atom_list(
    coords: list[list[float]], value: Any, what: str, minimum: int
) -> list[int]:
    if not isinstance(value, (list, tuple)) or len(value) < minimum:
        raise ValueError(f"'{what}' must be a list of at least {minimum} atom indices")
    out = []
    for v in value:
        idx = _int_arg(v, f"{what} entry")
        if not 0 <= idx < len(coords):
            raise ValueError(
                f"Atom index {idx} in '{what}' is out of range (0..{len(coords) - 1})"
            )
        out.append(idx)
    return out


def _centroid(coords: list[list[float]], value: Any, what: str) -> list[float]:
    idx = _atom_list(coords, value, what, 1)
    return [sum(coords[i][k] for i in idx) / len(idx) for k in range(3)]


def _direction_from_atoms(coords: list[list[float]], value: Any) -> list[float]:
    """[i, j]: view from the side of atom j, looking back toward atom i."""
    idx = _atom_list(coords, value, "direction_atoms", 2)
    if len(idx) != 2:
        raise ValueError("'direction_atoms' must be exactly 2 atom indices [i, j]")
    d = _sub(coords[idx[1]], coords[idx[0]])
    if not any(d):
        raise ValueError("'direction_atoms' are at the same position")
    return d


def _plane_normal(
    coords: list[list[float]], value: Any, toward: list[float]
) -> list[float]:
    """Normal of the best plane through >= 3 atoms, on the side of *toward*
    (the current camera), so the view does not flip to the back face."""
    import numpy as np  # pylint: disable=import-outside-toplevel

    idx = _atom_list(coords, value, "plane_atoms", 3)
    pts = np.array([coords[i] for i in idx], dtype=float)
    centered = pts - pts.mean(axis=0)
    _u, s, vt = np.linalg.svd(centered)
    if s[1] < 1e-6:
        raise ValueError("'plane_atoms' are collinear: they do not define a plane")
    normal = vt[2]
    if float(np.dot(normal, toward)) < 0:
        normal = -normal
    return [float(v) for v in normal]


def _get_3d_camera(ctx: Any) -> dict[str, Any]:
    plotter = ctx.plotter
    if plotter is None:
        raise ValueError("The 3D viewer is not available.")
    return _camera_state(plotter)


def _set_3d_camera(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    """Point the 3D camera explicitly.

    Either give ``position`` (absolute), or ``direction`` (from the focal
    point toward the camera, i.e. the side you look from). ``fit`` (default
    true with ``direction``) re-frames the molecule while keeping that
    orientation; ``zoom`` > 1 then moves in.
    """
    plotter = ctx.plotter
    if plotter is None:
        raise ValueError("The 3D viewer is not available.")
    view_keys = [
        k
        for k in ("position", "direction", "direction_atoms", "plane_atoms")
        if k in args
    ]
    if len(view_keys) > 1:
        raise ValueError(
            "Pass only one of 'position', 'direction', 'direction_atoms', "
            f"'plane_atoms' (got {', '.join(view_keys)})"
        )
    if "focal_point" in args and "focal_atoms" in args:
        raise ValueError("Pass either 'focal_point' or 'focal_atoms', not both")
    cur_pos, cur_focal, cur_up = (list(map(float, v)) for v in plotter.camera_position)
    if "direction_atoms" in args or "plane_atoms" in args or "focal_atoms" in args:
        args = dict(args)
        coords = _atom_coords(ctx)
        if "focal_atoms" in args:
            args["focal_point"] = _centroid(coords, args["focal_atoms"], "focal_atoms")
        if "direction_atoms" in args:
            args["direction"] = _direction_from_atoms(coords, args["direction_atoms"])
        if "plane_atoms" in args:
            args["direction"] = _plane_normal(
                coords, args["plane_atoms"], toward=_sub(cur_pos, cur_focal)
            )
    focal = (
        _vec3(args["focal_point"], "focal_point")
        if "focal_point" in args
        else cur_focal
    )
    up = _vec3(args["view_up"], "view_up") if "view_up" in args else cur_up
    if "position" in args:
        pos = _vec3(args["position"], "position")
    elif "direction" in args:
        d = _vec3(args["direction"], "direction")
        norm = math.sqrt(sum(v * v for v in d))
        if norm == 0.0:
            raise ValueError("'direction' must be non-zero")
        dist = math.sqrt(sum((a - b) ** 2 for a, b in zip(cur_pos, cur_focal))) or 10.0
        pos = [f + dist * v / norm for f, v in zip(focal, d)]
    else:
        pos = cur_pos
    view = [p - f for p, f in zip(pos, focal)]
    view_len = math.sqrt(sum(v * v for v in view))
    up_len = math.sqrt(sum(v * v for v in up))
    if view_len == 0.0 or up_len == 0.0:
        raise ValueError(
            "Camera position must differ from focal_point, and view_up be non-zero"
        )
    cos = abs(sum(a * b for a, b in zip(view, up))) / (view_len * up_len)
    if cos > 0.999:
        if "view_up" in args:
            raise ValueError("'view_up' is parallel to the viewing direction")
        # The kept screen-up happens to lie along the new direction: use the
        # coordinate axis most perpendicular to it instead of failing.
        up = [0.0, 0.0, 0.0]
        up[min(range(3), key=lambda k: abs(view[k]))] = 1.0
    zoom = args.get("zoom")
    if zoom is not None:
        if isinstance(zoom, bool):
            raise ValueError("'zoom' must be a positive number")
        zoom = float(zoom)
        if not (math.isfinite(zoom) and zoom > 0):
            raise ValueError("'zoom' must be a positive number")
    plotter.camera_position = [pos, focal, up]
    projection = args.get("parallel_projection")
    if projection is not None:
        if projection:
            plotter.enable_parallel_projection()
        else:
            plotter.disable_parallel_projection()
    fit = args.get("fit", "direction" in args)
    if fit:
        plotter.reset_camera()
    if zoom is not None:
        plotter.camera.zoom(zoom)
    plotter.render()
    return _camera_state(plotter)


# ---------------------------------------------------------------------------
# Geometry measurement
# ---------------------------------------------------------------------------


def _sub(a: list[float], b: list[float]) -> list[float]:
    return [x - y for x, y in zip(a, b)]


def _dot(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


def _cross(a: list[float], b: list[float]) -> list[float]:
    return [
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    ]


def _angle_deg(a: list[float], b: list[float], c: list[float]) -> float:
    """Angle a-b-c in degrees."""
    u, v = _sub(a, b), _sub(c, b)
    nu, nv = math.sqrt(_dot(u, u)), math.sqrt(_dot(v, v))
    if nu == 0.0 or nv == 0.0:
        raise ValueError("Angle undefined: two atoms coincide")
    return math.degrees(math.acos(max(-1.0, min(1.0, _dot(u, v) / (nu * nv)))))


def _dihedral_deg(
    a: list[float], b: list[float], c: list[float], d: list[float]
) -> float:
    """Signed dihedral a-b-c-d in degrees (IUPAC sign convention)."""
    b0, b1, b2 = _sub(a, b), _sub(c, b), _sub(d, c)
    n1 = math.sqrt(_dot(b1, b1))
    if n1 == 0.0:
        raise ValueError("Dihedral undefined: the central atoms coincide")
    b1 = [x / n1 for x in b1]
    v = _sub(b0, [_dot(b0, b1) * x for x in b1])
    w = _sub(b2, [_dot(b2, b1) * x for x in b1])
    if _dot(v, v) <= 1e-12 * max(_dot(b0, b0), 1.0) or _dot(w, w) <= 1e-12 * max(
        _dot(b2, b2), 1.0
    ):
        raise ValueError("Dihedral undefined: three atoms are collinear")
    return math.degrees(math.atan2(_dot(_cross(b1, v), w), _dot(v, w)))


def _measure_geometry(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    """Distances (2 atoms), angles (3) and dihedrals (4) on the current 3D
    conformer, by 0-based atom index."""
    mol = ctx.current_molecule
    if mol is None or mol.GetNumConformers() == 0:
        raise ValueError("No 3D coordinates available.")
    groups = args.get("atoms")
    if not isinstance(groups, list) or not groups:
        raise ValueError("'atoms' must be a non-empty list of index lists")
    if len(groups) > 500:
        raise ValueError("At most 500 measurements per call")
    conf = mol.GetConformer()
    out = []
    for group in groups:
        if not isinstance(group, list) or len(group) not in (2, 3, 4):
            raise ValueError("Each entry must list 2, 3 or 4 atom indices")
        idx = [_check_atom_index(mol, i) for i in group]
        if len(set(idx)) != len(idx):
            raise ValueError(f"Repeated atom index in {group}")
        pts = [[float(v) for v in conf.GetAtomPosition(i)] for i in idx]
        if not all(math.isfinite(v) for point in pts for v in point):
            raise ValueError("Coordinates must be finite numbers")
        if len(idx) == 2:
            kind, value = "distance", math.dist(pts[0], pts[1])
        elif len(idx) == 3:
            kind, value = "angle", _angle_deg(*pts)
        else:
            kind, value = "dihedral", _dihedral_deg(*pts)
        symbols = [mol.GetAtomWithIdx(i).GetSymbol() for i in idx]
        out.append(
            {
                "atoms": idx,
                "symbols": symbols,
                "type": kind,
                "value": round(float(value), 4),
            }
        )
    return {
        "measurements": out,
        "units": {"distance": "angstrom", "angle": "degree", "dihedral": "degree"},
    }


# ---------------------------------------------------------------------------
# Structure comparison (RMSD + overlay)
# ---------------------------------------------------------------------------

_OVERLAY_NAMES = ("_mcp_overlay_atoms", "_mcp_overlay_bonds")


def split_xyz_blocks(text: str) -> list[tuple]:
    """Split XYZ text into frames of (comment, [atom lines]), raw lines kept.

    Multi-frame files (optimization trajectories) are the standard
    "count / comment / atoms" blocks back to back. Text without a count
    header is one frame of bare 'Element X Y Z' lines with an empty comment.
    """
    lines = text.splitlines()
    first = next((ln for ln in lines if ln.strip()), "")
    if not (first.strip().isascii() and first.strip().isdigit()):
        atoms = [ln for ln in lines if ln.strip()]
        return [("", atoms)] if atoms else []
    frames: list[tuple] = []
    i = 0
    while i < len(lines):
        if not lines[i].strip():
            i += 1
            continue
        count_text = lines[i].strip()
        if not (count_text.isascii() and count_text.isdigit()):
            raise ValueError(
                f"Expected an atom count on line {i + 1}, got {count_text!r}"
            )
        count = int(count_text)
        comment = lines[i + 1] if i + 1 < len(lines) else ""
        block = lines[i + 2 : i + 2 + count]
        if len(block) < count:
            raise ValueError(
                f"Frame {len(frames)} is truncated ({len(block)} of {count} atoms)"
            )
        frames.append((comment, block))
        i += 2 + count
    return frames


def parse_xyz_frames(text: str) -> list[list[tuple]]:
    """Frames of (symbol, x, y, z) tuples; see split_xyz_blocks."""
    return [
        [_xyz_row(ln) for ln in block] for _comment, block in split_xyz_blocks(text)
    ]


def _select_xyz_frame(text: str, frame: int | None) -> tuple:
    """(xyz text of one frame, frame index, frame count).

    Without *frame* a single-frame text is passed through untouched (the
    app's own parser handles its quirks); a trajectory defaults to its last
    frame, the converged geometry of an optimization.
    """
    try:
        blocks = split_xyz_blocks(text)
    except ValueError:
        if frame is None:
            return text, 0, 1
        raise
    if not blocks:
        return text, 0, 0
    if frame is None and len(blocks) == 1:
        return text, 0, 1
    idx = len(blocks) - 1 if frame is None else frame
    if not -len(blocks) <= idx < len(blocks):
        raise ValueError(f"'frame' {frame} out of range ({len(blocks)} frames)")
    idx %= len(blocks)
    comment, atoms = blocks[idx]
    return "\n".join([str(len(atoms)), comment] + atoms), idx, len(blocks)


def _xyz_row(line: str) -> tuple:
    parts = line.split()
    if len(parts) < 4:
        raise ValueError(f"Not an 'Element X Y Z' line: {line!r}")
    symbol = parts[0].strip().capitalize()
    try:
        coordinates = tuple(float(value) for value in parts[1:4])
    except ValueError:
        raise ValueError(f"Not an 'Element X Y Z' line: {line!r}") from None
    if not all(math.isfinite(value) for value in coordinates):
        raise ValueError("XYZ coordinates must contain finite numbers")
    return (symbol, *coordinates)


def _kabsch(p: Any, q: Any) -> tuple:
    """Rotation R and translation t minimizing |(q @ R.T + t) - p| (moves q onto p)."""
    import numpy as np  # pylint: disable=import-outside-toplevel

    pc, qc = p.mean(axis=0), q.mean(axis=0)
    h = (q - qc).T @ (p - pc)
    u, _s, vt = np.linalg.svd(h)
    d = np.sign(np.linalg.det(vt.T @ u.T)) or 1.0
    rot = vt.T @ np.diag([1.0, 1.0, d]) @ u.T
    return rot, pc - qc @ rot.T


def _compare_structures(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    """RMSD between the current 3D molecule and another structure with the
    same atoms in the same order, optionally drawn as a translucent overlay."""
    import numpy as np  # pylint: disable=import-outside-toplevel

    mol = ctx.current_molecule
    if mol is None or mol.GetNumConformers() == 0:
        raise ValueError("No 3D coordinates available for the current molecule.")
    frames = parse_xyz_frames(args.get("xyz_text", ""))
    if not frames:
        raise ValueError("'xyz_text' contains no atoms")
    frame_idx = _int_arg(args.get("frame", -1), "frame")
    try:
        other = frames[frame_idx]
    except IndexError:
        raise ValueError(
            f"'frame' {frame_idx} out of range ({len(frames)} frames)"
        ) from None
    n = mol.GetNumAtoms()
    if len(other) != n:
        raise ValueError(f"Atom count differs: current {n}, other {len(other)}")
    symbols = [mol.GetAtomWithIdx(i).GetSymbol() for i in range(n)]
    mismatch = [i for i in range(n) if symbols[i] != other[i][0]]
    if mismatch:
        i = mismatch[0]
        raise ValueError(
            f"Atom order differs: index {i} is {symbols[i]} here and {other[i][0]} in the other structure"
        )
    conf = mol.GetConformer()
    p = np.array([list(conf.GetAtomPosition(i)) for i in range(n)])
    q = np.array([row[1:] for row in other])
    heavy_only = bool(args.get("heavy_atoms_only", False))
    sel = [i for i in range(n) if not (heavy_only and symbols[i] == "H")] or list(
        range(n)
    )
    if args.get("align", True):
        rot, t = _kabsch(p[sel], q[sel])
        q = q @ rot.T + t
    dev = np.linalg.norm(p - q, axis=1)
    rmsd = float(np.sqrt((dev[sel] ** 2).mean()))
    order = sorted(sel, key=lambda i: -dev[i])[:10]
    result = {
        "rmsd": round(rmsd, 4),
        "atoms_used": len(sel),
        "aligned": bool(args.get("align", True)),
        "largest_deviations": [
            {"index": i, "symbol": symbols[i], "deviation": round(float(dev[i]), 4)}
            for i in order
        ],
    }
    if args.get("overlay", False):
        _draw_overlay(
            ctx,
            mol,
            q,
            str(args.get("overlay_color") or _DEFAULT_OVERLAY_CARBON),
            str(args.get("current_color") or _DEFAULT_CURRENT_CARBON),
        )
        result["overlay"] = True
    return result


#: Attributes on the plotter remembering what to undo on clear_overlay.
_OVERLAY_STYLE_ATTR = "_mcp_overlay_previous_style"
_OVERLAY_COLORED_ATTR = "_mcp_overlay_colored_atoms"
_OVERLAY_RADIUS_SCALE = 1.15
_OVERLAY_OPACITY = 0.45
_DEFAULT_CURRENT_CARBON = "#3fa7d6"
_DEFAULT_OVERLAY_CARBON = "#ff8c00"
#: Fallback element colors (RGB 0-1) when the app's CPK table is unavailable.
_FALLBACK_CPK = {
    "H": (1.0, 1.0, 1.0),
    "C": (0.56, 0.56, 0.56),
    "N": (0.19, 0.31, 0.97),
    "O": (1.0, 0.05, 0.05),
    "F": (0.56, 0.88, 0.31),
    "P": (1.0, 0.5, 0.0),
    "S": (1.0, 1.0, 0.19),
    "Cl": (0.12, 0.94, 0.12),
    "Br": (0.65, 0.16, 0.16),
    "I": (0.58, 0.0, 0.58),
    "B": (1.0, 0.71, 0.71),
    "Si": (0.94, 0.78, 0.63),
}


_STYLES = ("ball_and_stick", "cpk", "wireframe", "stick")
_BOND_TYPES = ("single", "double", "triple", "aromatic")


def _set_3d_style(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    style = args.get("style")
    if style not in _STYLES:
        raise ValueError(f"'style' must be one of: {', '.join(_STYLES)}")
    manager = _view_3d_manager(ctx)
    if manager is None:
        raise ValueError("The 3D viewer is not available.")
    previous = getattr(manager, "current_3d_style", None)
    manager.set_3d_style(style)
    return {"style": style, "previous": previous}


def _bond_pairs(mol: Any, value: Any, what: str) -> list[tuple]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError(f"'{what}' must be a list of [i, j] atom index pairs")
    pairs = []
    for pair in value:
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            raise ValueError(f"Each entry of '{what}' must be [i, j]")
        i, j = (_check_atom_index(mol, v) for v in pair)
        if i == j:
            raise ValueError(f"Pair [{i}, {j}] in '{what}' connects an atom to itself")
        pairs.append((i, j))
    return pairs


def _edit_bonds(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    """Add and remove bonds on the current molecule, the way the Bond Editor
    plugin does it: edit an RWMol copy, sanitize (keeping the edit when the
    result is not a valid valence structure, e.g. an atom above its usual
    valence), hand it back through ``ctx.current_molecule`` (which redraws and
    keeps the 3D coordinates) and record an undo step."""
    from rdkit import Chem  # pylint: disable=import-outside-toplevel

    mol = ctx.current_molecule
    if mol is None or mol.GetNumAtoms() == 0:
        raise ValueError("No molecule is loaded.")
    add = _bond_pairs(mol, args.get("add"), "add")
    remove = _bond_pairs(mol, args.get("remove"), "remove")
    if not add and not remove:
        raise ValueError("Give 'add' and/or 'remove' atom index pairs")
    bond_type = args.get("bond_type", "single")
    if bond_type not in _BOND_TYPES:
        raise ValueError(f"'bond_type' must be one of: {', '.join(_BOND_TYPES)}")
    rdkit_type = {
        "single": Chem.BondType.SINGLE,
        "double": Chem.BondType.DOUBLE,
        "triple": Chem.BondType.TRIPLE,
        "aromatic": Chem.BondType.AROMATIC,
    }[bond_type]

    rw = Chem.RWMol(mol)
    result: dict[str, Any] = {"added": [], "removed": [], "skipped": []}
    for i, j in remove:
        if rw.GetBondBetweenAtoms(i, j) is None:
            result["skipped"].append({"atoms": [i, j], "reason": "no such bond"})
        else:
            rw.RemoveBond(i, j)
            result["removed"].append([i, j])
    for i, j in add:
        if rw.GetBondBetweenAtoms(i, j) is not None:
            result["skipped"].append({"atoms": [i, j], "reason": "bond exists"})
        else:
            rw.AddBond(i, j, rdkit_type)
            result["added"].append([i, j])
    if not result["added"] and not result["removed"]:
        return {**result, "changed": False}
    try:
        Chem.SanitizeMol(rw)
        result["sanitized"] = True
    except (RuntimeError, ValueError):
        # Same fallback as the Bond Editor: keep the edit, let RDKit carry
        # unusual valences instead of refusing a legitimate contact.
        rw.UpdatePropertyCache(strict=False)
        result["sanitized"] = False
    ctx.current_molecule = rw.GetMol()
    ctx.push_undo_checkpoint()
    ctx.refresh_ui()
    result["changed"] = True
    result["num_bonds"] = rw.GetNumBonds()
    return result


def _view_3d_manager(ctx: Any) -> Any:
    mw = ctx.get_main_window() if hasattr(ctx, "get_main_window") else None
    manager = getattr(mw, "view_3d_manager", None)
    return manager if hasattr(manager, "set_3d_style") else None


def _stick_radius(ctx: Any) -> float:
    mw = ctx.get_main_window() if hasattr(ctx, "get_main_window") else None
    settings = getattr(getattr(mw, "init_manager", None), "settings", None)
    try:
        radius = (
            float(settings.get("stick_bond_radius", 0.15))
            if isinstance(settings, dict)
            else 0.15
        )
    except (TypeError, ValueError):
        radius = 0.15
    return radius if radius > 0 else 0.15


def _element_rgb(symbol: str) -> tuple:
    """RGB (0-1) of an element from the app's CPK table, else a fallback."""
    try:
        from moleditpy.utils.constants import (
            CPK_COLORS_PV,  # pylint: disable=import-outside-toplevel
        )

        color = CPK_COLORS_PV.get(symbol) if isinstance(CPK_COLORS_PV, dict) else None
        if color is not None and len(color) == 3:
            return tuple(float(c) for c in color)
    except Exception:  # pylint: disable=broad-except
        pass
    return _FALLBACK_CPK.get(symbol, (0.75, 0.75, 0.75))


def _hex_rgb(color: str) -> tuple:
    """'#rrggbb' -> RGB (0-1). Named colors go through pyvista."""
    text = color.strip()
    if text.startswith("#") and len(text) == 7:
        try:
            return tuple(int(text[i : i + 2], 16) / 255.0 for i in (1, 3, 5))
        except ValueError:
            pass
    import pyvista as pv  # pylint: disable=import-outside-toplevel

    return tuple(float(c) for c in pv.Color(text).float_rgb)


def _draw_overlay(
    ctx: Any, mol: Any, coords: Any, color: str, current_color: str
) -> None:
    """Show both structures as stick models, told apart by carbon color.

    In ball-and-stick the atom spheres swallow any shift smaller than their
    radius (a 0.3 A displacement sits inside a carbon sphere), so the viewer
    switches to the stick style for the comparison. As in PyMOL, only the
    carbons carry the structure's color (current: *current_color*, other:
    *color*); every other element keeps its CPK color. The overlay is a
    little thicker and translucent: at the same radius, bonds the two
    structures share z-fight into stripes. clear_overlay undoes the style
    and the carbon colors. Bonds come from the current molecule (the caller
    checked that the atom order matches).
    """
    import numpy as np  # pylint: disable=import-outside-toplevel
    import pyvista as pv  # pylint: disable=import-outside-toplevel

    plotter = ctx.plotter
    if plotter is None:
        raise ValueError("The 3D viewer is not available.")
    carbon_rgb = _hex_rgb(color)
    _hex_rgb(current_color)
    _remove_overlay_actors(plotter)
    symbols = [mol.GetAtomWithIdx(i).GetSymbol() for i in range(mol.GetNumAtoms())]
    carbons = [i for i, s in enumerate(symbols) if s == "C"]
    manager = _view_3d_manager(ctx)
    if manager is not None:
        if getattr(plotter, _OVERLAY_STYLE_ATTR, None) is None:
            setattr(
                plotter, _OVERLAY_STYLE_ATTR, getattr(manager, "current_3d_style", None)
            )
    saved = _set_atom_color_overrides(ctx, manager, {i: current_color for i in carbons})
    if getattr(plotter, _OVERLAY_COLORED_ATTR, None) is None:
        setattr(plotter, _OVERLAY_COLORED_ATTR, saved)
    if manager is not None:
        _restyle_and_redraw(
            manager, "stick"
        )  # redraws the molecule, so overlay goes after

    rgb = np.array(
        [carbon_rgb if s == "C" else _element_rgb(s) for s in symbols], dtype=float
    )
    radius = _stick_radius(ctx) * _OVERLAY_RADIUS_SCALE
    points = np.asarray(coords, dtype=float)

    atoms = pv.PolyData(points)
    atoms.point_data["rgb"] = rgb
    plotter.add_mesh(
        atoms.glyph(
            geom=pv.Sphere(radius=radius, theta_resolution=16, phi_resolution=16),
            scale=False,
            orient=False,
        ),
        scalars="rgb",
        rgb=True,
        opacity=_OVERLAY_OPACITY,
        name=_OVERLAY_NAMES[0],
        pickable=False,
    )
    bonds = [(b.GetBeginAtomIdx(), b.GetEndAtomIdx()) for b in mol.GetBonds()]
    if bonds:
        # Each bond as two half-segments, each colored like its own atom.
        seg_points, seg_rgb, lines = [], [], []
        for a, b in bonds:
            mid = (points[a] + points[b]) / 2.0
            for end, owner in ((points[a], a), (points[b], b)):
                base = len(seg_points)
                seg_points += [end, mid]
                seg_rgb += [rgb[owner], rgb[owner]]
                lines += [2, base, base + 1]
        sticks = pv.PolyData(np.array(seg_points), lines=np.array(lines))
        sticks.point_data["rgb"] = np.array(seg_rgb)
        plotter.add_mesh(
            sticks.tube(radius=radius, n_sides=16),
            scalars="rgb",
            rgb=True,
            opacity=_OVERLAY_OPACITY,
            name=_OVERLAY_NAMES[1],
            pickable=False,
        )
    plotter.render()


def _remove_overlay_actors(plotter: Any) -> int:
    removed = 0
    for name in _OVERLAY_NAMES:
        try:
            if plotter.remove_actor(name):
                removed += 1
        except Exception:  # pylint: disable=broad-except
            logger.debug("Overlay actor %s not removed", name)
    return removed


def _clear_overlay(ctx: Any) -> dict[str, Any]:
    plotter = ctx.plotter
    result: dict[str, Any] = {"removed": 0}
    if plotter is None:
        return result
    result["removed"] = _remove_overlay_actors(plotter)
    manager = _view_3d_manager(ctx)
    saved = getattr(plotter, _OVERLAY_COLORED_ATTR, None)
    if isinstance(saved, dict) and saved:
        _set_atom_color_overrides(ctx, manager, saved)
    setattr(plotter, _OVERLAY_COLORED_ATTR, None)
    previous = getattr(plotter, _OVERLAY_STYLE_ATTR, None)
    setattr(plotter, _OVERLAY_STYLE_ATTR, None)
    if manager is not None and (isinstance(previous, str) or isinstance(saved, dict)):
        _restyle_and_redraw(manager, previous if isinstance(previous, str) else None)
        if isinstance(previous, str):
            result["restored_style"] = previous
    plotter.render()
    return result


def _set_atom_color_overrides(
    ctx: Any, manager: Any, colors: dict[int, str | None]
) -> dict[int, str | None]:
    """Apply atom color overrides (None removes one) and return the previous
    values, for restoring. Returns without redrawing when it can write the
    3D manager's override store directly; the per-atom PluginContext call
    redraws the whole molecule each time (seconds for a few dozen atoms),
    so it is only the fallback."""
    store = getattr(manager, "_plugin_color_overrides", None)
    if isinstance(store, dict):
        previous = {idx: store.get(idx) for idx in colors}
        for idx, color in colors.items():
            if color is None:
                store.pop(idx, None)
            else:
                store[idx] = color
        return previous
    ctrl = ctx.get_3d_controller() if hasattr(ctx, "get_3d_controller") else None
    if ctrl is None:
        return {}
    for idx, color in colors.items():
        ctrl.set_atom_color(idx, color)
    return {idx: None for idx in colors}


def _restyle_and_redraw(manager: Any, style: str | None) -> None:
    """Switch the 3D style (which redraws) or, when it is already that
    style, redraw once so pending color overrides show."""
    if style is not None and getattr(manager, "current_3d_style", None) != style:
        manager.set_3d_style(style)
        return
    mol = getattr(manager, "current_mol", None)
    if mol is not None:
        manager.draw_molecule_3d(mol)


# ---------------------------------------------------------------------------
# Molecule manipulation (direct RDKit access)
# ---------------------------------------------------------------------------


def _get_molecule_descriptors(ctx: Any) -> dict[str, Any]:
    """Common RDKit descriptors for the current molecule, in one call."""
    mol = ctx.current_molecule
    if mol is None:
        return {"loaded": False}
    from rdkit import Chem  # pylint: disable=import-outside-toplevel
    from rdkit.Chem import (  # pylint: disable=import-outside-toplevel
        Crippen,
        Descriptors,
        rdMolDescriptors,
    )

    return {
        "loaded": True,
        "canonical_smiles": Chem.MolToSmiles(mol),
        "formula": rdMolDescriptors.CalcMolFormula(mol),
        "molecular_weight": round(Descriptors.MolWt(mol), 4),
        "exact_mass": round(Descriptors.ExactMolWt(mol), 4),
        "logp": round(Crippen.MolLogP(mol), 4),
        "tpsa": round(rdMolDescriptors.CalcTPSA(mol), 4),
        "formal_charge": Chem.GetFormalCharge(mol),
        "num_h_donors": rdMolDescriptors.CalcNumHBD(mol),
        "num_h_acceptors": rdMolDescriptors.CalcNumHBA(mol),
        "num_rotatable_bonds": rdMolDescriptors.CalcNumRotatableBonds(mol),
        "num_rings": rdMolDescriptors.CalcNumRings(mol),
        "num_aromatic_rings": rdMolDescriptors.CalcNumAromaticRings(mol),
        "num_atoms": mol.GetNumAtoms(),
        "num_heavy_atoms": mol.GetNumHeavyAtoms(),
        "num_bonds": mol.GetNumBonds(),
    }


def _add_hydrogens(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    """Add explicit hydrogens to the current molecule (RDKit AddHs)."""
    mol = ctx.current_molecule
    if mol is None:
        raise ValueError("No molecule loaded")
    from rdkit import Chem  # pylint: disable=import-outside-toplevel

    explicit_only = bool(args.get("explicit_only", False))
    mol_h = Chem.AddHs(
        mol, explicitOnly=explicit_only, addCoords=mol.GetNumConformers() > 0
    )
    ctx.current_molecule = mol_h
    ctx.push_undo_checkpoint()
    ctx.refresh_ui()
    return {"success": True, "num_atoms": mol_h.GetNumAtoms()}


def _remove_hydrogens(ctx: Any) -> dict[str, Any]:
    """Strip explicit hydrogens from the current molecule (RDKit RemoveHs)."""
    mol = ctx.current_molecule
    if mol is None:
        raise ValueError("No molecule loaded")
    from rdkit import Chem  # pylint: disable=import-outside-toplevel

    mol_no_h = Chem.RemoveHs(mol)
    ctx.current_molecule = mol_no_h
    ctx.push_undo_checkpoint()
    ctx.refresh_ui()
    return {"success": True, "num_atoms": mol_no_h.GetNumAtoms()}


def _optimize_geometry(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    """Minimize the current 3D conformer with MMFF94 or UFF.

    Distinct from trigger_3d_conversion, which *generates* a fresh conformer:
    this refines coordinates the molecule already has, so it errors rather
    than silently embedding new ones when there is nothing to refine.
    """
    mol = ctx.current_molecule
    if mol is None:
        raise ValueError("No molecule loaded")
    if mol.GetNumConformers() == 0:
        raise ValueError(
            "Molecule has no 3D coordinates to optimize. Run trigger_3d_conversion first."
        )
    force_field = (args.get("force_field") or "mmff").strip().lower()
    if force_field not in ("mmff", "uff"):
        raise ValueError("'force_field' must be 'mmff' or 'uff'")
    max_iters = _int_arg(args.get("max_iters", 500), "max_iters")
    if max_iters < 1:
        raise ValueError("'max_iters' must be at least 1")

    from rdkit import Chem  # pylint: disable=import-outside-toplevel
    from rdkit.Chem import AllChem  # pylint: disable=import-outside-toplevel

    working = Chem.Mol(mol)
    if force_field == "mmff":
        status = AllChem.MMFFOptimizeMolecule(working, maxIters=max_iters)
    else:
        status = AllChem.UFFOptimizeMolecule(working, maxIters=max_iters)
    if status == -1:
        # RDKit's "force field could not be set up" (e.g. an element MMFF94 has
        # no parameters for). Nothing moved, so there is nothing to commit.
        raise ValueError(
            f"{force_field.upper()} could not be set up for this molecule "
            "(missing force-field parameters). "
            + ("Try force_field='uff'." if force_field == "mmff" else "")
        )
    ctx.current_molecule = working
    ctx.push_undo_checkpoint()
    ctx.refresh_3d_view()
    ctx.refresh_ui()
    return {"success": True, "force_field": force_field, "converged": status == 0}


def _set_atom_charge(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    """Set one atom's formal charge, re-sanitizing before it is accepted."""
    mol = ctx.current_molecule
    if mol is None:
        raise ValueError("No molecule loaded")
    if "atom_index" not in args:
        raise ValueError("'atom_index' argument is required")
    if "charge" not in args:
        raise ValueError("'charge' argument is required")
    atom_index = _int_arg(args["atom_index"], "atom index")
    charge = _int_arg(args["charge"], "charge")
    num_atoms = mol.GetNumAtoms()
    if atom_index < 0 or atom_index >= num_atoms:
        raise ValueError(f"atom_index {atom_index} is out of range (0-{num_atoms - 1})")

    from rdkit import Chem  # pylint: disable=import-outside-toplevel

    working = Chem.RWMol(mol)
    working.GetAtomWithIdx(atom_index).SetFormalCharge(charge)
    new_mol = working.GetMol()
    try:
        Chem.SanitizeMol(new_mol)
    except Exception as exc:  # pylint: disable=broad-except
        raise ValueError(
            f"Setting charge {charge} on atom {atom_index} produced an invalid "
            f"molecule: {exc}"
        ) from exc
    ctx.current_molecule = new_mol
    ctx.push_undo_checkpoint()
    ctx.refresh_ui()
    return {"success": True, "atom_index": atom_index, "charge": charge}


def _delete_atoms(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    """Remove one or more atoms by index, highest index first.

    Highest-first matters: removing a lower index first would shift every
    atom above it down by one, so the caller's remaining indices would no
    longer name the atoms they were chosen against.
    """
    mol = ctx.current_molecule
    if mol is None:
        raise ValueError("No molecule loaded")
    atom_indices = args.get("atom_indices")
    if not atom_indices:
        raise ValueError("'atom_indices' argument is required")
    num_atoms = mol.GetNumAtoms()
    if not isinstance(atom_indices, (list, tuple)):
        raise ValueError("'atom_indices' must be a list of integers")
    indices = sorted({_int_arg(i, "atom index") for i in atom_indices}, reverse=True)
    for idx in indices:
        if idx < 0 or idx >= num_atoms:
            raise ValueError(f"atom_index {idx} is out of range (0-{num_atoms - 1})")

    from rdkit import Chem  # pylint: disable=import-outside-toplevel

    working = Chem.RWMol(mol)
    for idx in indices:
        working.RemoveAtom(idx)
    new_mol = working.GetMol()
    try:
        Chem.SanitizeMol(new_mol)
    except Exception as exc:  # pylint: disable=broad-except
        raise ValueError(
            f"Deleting atom(s) {indices} produced an invalid molecule: {exc}"
        ) from exc
    ctx.current_molecule = new_mol
    ctx.push_undo_checkpoint()
    ctx.refresh_ui()
    return {
        "success": True,
        "deleted": sorted(indices),
        "remaining_atoms": new_mol.GetNumAtoms(),
    }


def _substructure_search(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    """SMARTS substructure matches against the current molecule (read-only)."""
    mol = ctx.current_molecule
    if mol is None:
        return {"loaded": False, "matches": []}
    smarts = (args.get("smarts") or "").strip()
    if not smarts:
        raise ValueError("'smarts' argument is required")

    from rdkit import Chem  # pylint: disable=import-outside-toplevel

    pattern = Chem.MolFromSmarts(smarts)
    if pattern is None:
        raise ValueError(f"Invalid SMARTS pattern: {smarts!r}")
    unique = bool(args.get("unique_matches", True))
    matches = mol.GetSubstructMatches(pattern, uniquify=unique)
    return {
        "loaded": True,
        "smarts": smarts,
        "num_matches": len(matches),
        "matches": [list(match) for match in matches],
    }


def _compute_partial_charges(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    """Gasteiger partial charges per atom. Never mutates the live molecule."""
    mol = ctx.current_molecule
    if mol is None:
        raise ValueError("No molecule loaded")
    raw_indices = args.get("atom_indices")
    if raw_indices is not None and not isinstance(raw_indices, (list, tuple)):
        raise ValueError("'atom_indices' must be a list of integer atom indices")
    atom_indices = raw_indices or []

    import math  # pylint: disable=import-outside-toplevel

    from rdkit import Chem  # pylint: disable=import-outside-toplevel
    from rdkit.Chem import AllChem  # pylint: disable=import-outside-toplevel

    working = Chem.Mol(mol)
    AllChem.ComputeGasteigerCharges(working)
    wanted = {_check_atom_index(mol, i) for i in atom_indices} if atom_indices else None
    charges = []
    for atom in working.GetAtoms():
        idx = atom.GetIdx()
        if wanted is not None and idx not in wanted:
            continue
        raw = (
            atom.GetDoubleProp("_GasteigerCharge")
            if atom.HasProp("_GasteigerCharge")
            else 0.0
        )
        # Gasteiger has no parameters for some elements (metals, B, ...) and
        # yields NaN there. NaN is not JSON, so report "no charge" instead.
        charge = round(raw, 4) if math.isfinite(raw) else None
        charges.append({"index": idx, "symbol": atom.GetSymbol(), "charge": charge})
    return {"charges": charges}


def _plugin_version() -> str:
    """Plugin version, resolved without assuming the package's mounted name."""
    # The loader may mount this package as e.g. ``AI.mcp_server`` (subfolder install),
    # so a plain ``import mcp_server`` is not guaranteed to resolve.
    try:
        from . import PLUGIN_VERSION  # pylint: disable=import-outside-toplevel

        return PLUGIN_VERSION
    except ImportError:
        pass
    try:
        from mcp_server import PLUGIN_VERSION  # pylint: disable=import-outside-toplevel

        return PLUGIN_VERSION
    except ImportError:
        return "unknown"


def _app_version(mw: Any) -> str:
    """MoleditPy version — the main window exposes none, so fall back to the package."""
    if mw is not None:
        version = getattr(mw, "VERSION", None)
        if isinstance(version, str) and version:
            return version
        settings = getattr(getattr(mw, "init_manager", None), "settings", None)
        if isinstance(settings, dict):
            version = settings.get("app_version")
            if isinstance(version, str) and version:
                return version
    # Canonical source: <package>.utils.constants.VERSION, re-exported as
    # __version__. Linux installs name the package "moleditpy_linux", so the
    # package the main window came from is tried first.
    import importlib  # pylint: disable=import-outside-toplevel

    names = ["moleditpy", "moleditpy_linux"]
    if mw is not None:
        root = type(mw).__module__.split(".")[0]
        names = [root] + [name for name in names if name != root]
    for name in names:
        try:
            version = getattr(importlib.import_module(name), "__version__", None)
        except ImportError:
            continue
        # "Unknown" is what the app reports when it cannot read its own version.
        if isinstance(version, str) and version and version != "Unknown":
            return version
    return "unknown"


def _get_app_info(ctx: Any) -> dict[str, Any]:
    mw = ctx.get_main_window()
    return {
        "app": "MoleditPy",
        "version": _app_version(mw),
        "mcp_plugin_version": _plugin_version(),
        "stale_qt_errors": _recovery().stale_status(),
        "recovery_snapshot": str(_recovery().snapshot_path(mw)),
        "dialogs": _recovery().list_dialogs(ctx)["dialogs"],
        "document": _document_state(mw),
    }


def _document_state(mw: Any) -> dict[str, Any]:
    """File, unsaved flag and view (2D editor or 3D viewer) of the document."""
    path = getattr(getattr(mw, "init_manager", None), "current_file_path", None)
    unsaved = getattr(getattr(mw, "state_manager", None), "has_unsaved_changes", None)
    editable = getattr(getattr(mw, "ui_manager", None), "is_2d_editable", None)
    return {
        "file_path": path if isinstance(path, str) and path else None,
        "unsaved": unsaved if isinstance(unsaved, bool) else None,
        "view": None
        if not isinstance(editable, bool)
        else ("2d" if editable else "3d"),
    }


_RECOVERY_MODULE: Any = None


def _recovery() -> Any:
    """The sibling ``recovery`` module, also when this file is loaded on its own."""
    global _RECOVERY_MODULE  # pylint: disable=global-statement
    if _RECOVERY_MODULE is None:
        try:
            from . import recovery  # pylint: disable=import-outside-toplevel

            _RECOVERY_MODULE = recovery
        except ImportError:
            import importlib.util  # pylint: disable=import-outside-toplevel
            from pathlib import Path  # pylint: disable=import-outside-toplevel

            path = Path(__file__).with_name("recovery.py")
            spec = importlib.util.spec_from_file_location("_mcp_recovery", path)
            if spec is None or spec.loader is None:
                raise
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            _RECOVERY_MODULE = module
    return _RECOVERY_MODULE


def _recovery_call(fn: Any) -> dict[str, Any]:
    """Run a recovery step, turning its RecoveryError into a ValueError message."""
    try:
        return fn()
    except _recovery().RecoveryError as exc:
        raise ValueError(str(exc)) from exc


# ---------------------------------------------------------------------------
# Qt bridge (wraps execute_operation with cross-thread signal machinery)
# ---------------------------------------------------------------------------


class MCPBridge(QObject):
    """
    Forwards PluginContext calls from a background thread to the Qt main thread.

    Usage::

        bridge = MCPBridge(context)                 # on main thread
        result = bridge.call("get_molecule_info")   # from server thread
    """

    # Carries (operation_name, args_dict, result_container).
    # QueuedConnection is activated automatically when the signal is emitted
    # from a thread other than the one that owns this QObject.
    _request = Signal(str, object, object)

    def __init__(self, context: Any, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._context = context
        # The bridge is built on the Qt main thread; remembered so call() can
        # tell when it is already there.
        self._owner_thread = threading.get_ident()
        self._pending_lock = threading.Lock()
        self._pending: dict[int, dict[str, Any]] = {}
        self._closed = False
        self._request.connect(self._on_request, Qt.ConnectionType.QueuedConnection)

    # ------------------------------------------------------------------
    # Public API (called from background threads)
    # ------------------------------------------------------------------

    def call(
        self,
        operation: str,
        args: dict[str, Any] | None = None,
        timeout: float = 10.0,
    ) -> Any:
        """
        Execute *operation* on the Qt main thread and return its result.

        Blocks the calling thread until the result is available or *timeout*
        seconds have elapsed (raises ``TimeoutError`` in the latter case).
        """
        with self._pending_lock:
            if self._closed:
                raise RuntimeError("MCP bridge has stopped")
        if args is None:
            args = {}
        if threading.get_ident() == self._owner_thread:
            # Already on the main thread: a queued signal could only be
            # delivered once this call returned, so waiting for it would
            # freeze the UI for the whole timeout and then fail.
            return execute_operation(self._context, operation, dict(args))
        container: dict[str, Any] = {
            "event": threading.Event(),
            "lock": threading.Lock(),
            "state": "queued",
            "result": None,
            "error": None,
        }
        with self._pending_lock:
            if self._closed:
                raise RuntimeError("MCP bridge has stopped")
            self._pending[id(container)] = container
            try:
                self._request.emit(operation, dict(args), container)
            except RuntimeError:
                self._pending.pop(id(container), None)
                raise RuntimeError("MCP bridge has stopped") from None
        try:
            completed = container["event"].wait(timeout)
        finally:
            with self._pending_lock:
                self._pending.pop(id(container), None)
        if not completed:
            with container["lock"]:
                if container["state"] == "queued":
                    # Never started: withdraw it, so a busy main thread does
                    # not later apply an edit the client was told had failed.
                    container["state"] = "cancelled"
            raise TimeoutError(f"Operation {operation!r} timed out after {timeout}s")
        if container["error"] is not None:
            raise container["error"]
        return container["result"]

    # ------------------------------------------------------------------
    # Private slot (runs on Qt main thread)
    # ------------------------------------------------------------------

    def close(self) -> None:
        """Reject new calls and wake waiting callers."""
        with self._pending_lock:
            self._closed = True
            pending = list(self._pending.values())
        for c in pending:
            with c["lock"]:
                if c["state"] in ("queued", "running"):
                    c["state"] = "cancelled" if c["state"] == "queued" else "answered"
                    c["error"] = RuntimeError("MCP bridge has stopped")
                    c["event"].set()

    @Slot(str, object, object)
    def _on_request(
        self,
        operation: str,
        args: object,
        container: object,
    ) -> None:
        """Execute the requested operation and signal completion."""
        c: dict[str, Any] = container  # type: ignore[assignment]
        with c["lock"]:
            if c["state"] == "cancelled":
                logger.warning("Skipping %r: the caller already timed out", operation)
                return
            c["state"] = "running"
        watch = (
            None
            if _asks_user_itself(self._context, operation)
            else _start_modal_watch(operation, c, parent=self)
        )
        result: Any = None
        error: Exception | None = None
        try:
            result = execute_operation(
                self._context,
                operation,
                dict(args),  # type: ignore[arg-type]
            )
        except Exception as exc:  # pylint: disable=broad-except
            error = exc
        finally:
            if watch is not None:
                watch.stop()
                try:
                    watch.timeout.disconnect()
                except (RuntimeError, TypeError):
                    pass
                if hasattr(watch, "deleteLater"):
                    watch.deleteLater()
            with c["lock"]:
                # The modal watch may already have answered the caller.
                if c["state"] != "answered":
                    c["state"] = "done"
                    c["result"] = result
                    c["error"] = error
            c["event"].set()


#: How often a running operation checks for a modal dialog it opened.
_MODAL_POLL_MS = 250

#: Operations whose modal dialog is the point: they ask the user to approve.
_ASKS_USER_OPERATIONS = frozenset({"request_read_folder", "set_file_io_config"})


def _asks_user_itself(ctx: Any, operation: str) -> bool:
    """Whether *operation* opens its own approval dialog, which is not a stray one."""
    if operation in _ASKS_USER_OPERATIONS:
        return True
    try:
        return operation == "run_python" and run_python_mode(ctx) == RUN_PYTHON_ASK
    except Exception:  # pylint: disable=broad-except
        return False


def _start_modal_watch(operation: str, c: dict[str, Any], parent: Any = None) -> Any:
    """Answer the waiting caller with an error if *operation* opens a modal
    dialog.

    A modal dialog runs its own event loop, so the operation that opened it
    does not return until the user answers -- and the MCP client would only
    see a time-out, with the dialog left on screen and no hint why. The
    nested loop still fires timers, so a timer started here notices the new
    modal widget and wakes the caller with an explanation. The operation
    itself keeps waiting for the user; its eventual result is discarded.
    Returns the running timer, or None when Qt widgets are unavailable.
    """
    try:
        from PySide6.QtWidgets import (  # pylint: disable=import-outside-toplevel
            QApplication,
        )

        baseline = QApplication.activeModalWidget()
        timer = QTimer(parent) if parent is not None else QTimer()
        timer.setInterval(_MODAL_POLL_MS)
    except Exception:  # pylint: disable=broad-except
        return None

    def _check() -> None:
        widget = QApplication.activeModalWidget()
        if widget is None or widget is baseline:
            return
        try:
            title = widget.windowTitle()
        except Exception:  # pylint: disable=broad-except
            title = ""
        with c["lock"]:
            if c["state"] != "running":
                return
            c["state"] = "answered"
            c["error"] = RuntimeError(
                f"Operation {operation!r} opened a dialog in MoleditPy"
                + (f" ({title!r})" if title else "")
                + " that is waiting for the user. Ask the user to answer or "
                "close it in the MoleditPy window, then retry."
            )
        timer.stop()
        c["event"].set()

    timer.timeout.connect(_check)
    timer.start()
    return timer
