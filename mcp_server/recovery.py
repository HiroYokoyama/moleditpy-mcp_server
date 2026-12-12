#!/usr/bin/env python3
"""
Recovering a MoleditPy session that has gone stale: document reset and app
restart, plus a counter for the "already deleted" errors that signal it.

Nothing here changes the host. Both recoveries first save the document the
way the app saves a project (``state_manager.create_json_data``, which also
asks every plugin's save handler) to a snapshot file, and give up before
touching anything when that fails.

* ``reset_document`` clears the document and loads the snapshot back through
  the app's own project loader, so every 2D/3D item is rebuilt from data.
  Stale references held by the host's document go with it; references held
  by other plugins or by signal connections do not.
* ``schedule_restart`` closes the app and starts a new process. The new
  process's MCP plugin finds ``restart.json``, loads the snapshot, restores
  the file path and unsaved flag, and brings the server back once the old
  process has released the port.

The snapshot stays on disk (``last_snapshot.pmeprj``), so a user or an agent
with a shell can still open it with ``moleditpy <path>`` if the app hangs.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

SNAPSHOT_NAME = "last_snapshot.pmeprj"
RESTART_NAME = "restart.json"

#: A pending restart older than this is ignored (and removed) on startup.
RESTART_MAX_AGE_S = 600.0

#: Delay before the restart, so the MCP reply leaves before the app closes.
RESTART_DELAY_MS = 500

_STALE_MARKER = "already deleted"
_RECENT_LIMIT = 5


class RecoveryError(RuntimeError):
    """A recovery step failed; the message says what to do."""


# ---------------------------------------------------------------------------
# Locations
# ---------------------------------------------------------------------------


def recovery_dir(mw: Any = None) -> Path:
    """Folder for the snapshot and the pending-restart record.

    Beside the host's plugin folder (``~/.moleditpy/mcp_recovery``), not in
    this package, so reinstalling the plugin keeps it.
    MOLEDITPY_MCP_RECOVERY_DIR overrides it (the tests use a temp folder).
    """
    override = os.environ.get("MOLEDITPY_MCP_RECOVERY_DIR")
    if override:
        return Path(override)
    plugin_dir = getattr(getattr(mw, "plugin_manager", None), "plugin_dir", None)
    if isinstance(plugin_dir, (str, os.PathLike)) and str(plugin_dir):
        return Path(plugin_dir).parent / "mcp_recovery"
    return Path.home() / ".moleditpy" / "mcp_recovery"


def snapshot_path(mw: Any = None) -> Path:
    """Path of the latest snapshot."""
    return recovery_dir(mw) / SNAPSHOT_NAME


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name, suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


# ---------------------------------------------------------------------------
# Host access
# ---------------------------------------------------------------------------


def _main_window(ctx: Any) -> Any:
    mw = ctx.get_main_window() if hasattr(ctx, "get_main_window") else None
    if mw is None:
        raise RecoveryError("The MoleditPy main window is not available.")
    return mw


def _require(obj: Any, *names: str) -> None:
    missing = [n for n in names if not hasattr(obj, n)]
    if missing:
        raise RecoveryError(
            "This MoleditPy version does not provide "
            + ", ".join(missing)
            + "; reset and restart are unavailable. Nothing was changed."
        )


def _state_manager(mw: Any) -> Any:
    state = getattr(mw, "state_manager", None)
    if state is None:
        raise RecoveryError("The MoleditPy state manager is not available.")
    _require(state, "create_json_data", "load_from_json_data", "reset_undo_stack")
    return state


def _current_file_path(mw: Any) -> str | None:
    path = getattr(getattr(mw, "init_manager", None), "current_file_path", None)
    return path if isinstance(path, str) and path else None


def _active_modal_title() -> str | None:
    """Title of an open modal dialog, '' when untitled, None when there is none."""
    try:
        from PySide6.QtWidgets import (  # pylint: disable=import-outside-toplevel
            QApplication,
        )

        widget = QApplication.activeModalWidget()
    except Exception:  # pylint: disable=broad-except
        return None
    if widget is None:
        return None
    try:
        return str(widget.windowTitle())
    except RuntimeError:
        return ""


def _refuse_if_modal() -> None:
    title = _active_modal_title()
    if title is not None:
        raise RecoveryError(
            "A dialog is open in MoleditPy"
            + (f" ({title!r})" if title else "")
            + ". Ask the user to answer it, or close it with close_dialogs, "
            "then retry. Nothing was changed."
        )


# ---------------------------------------------------------------------------
# Snapshot
# ---------------------------------------------------------------------------


def take_snapshot(mw: Any) -> dict[str, Any]:
    """Serialize the document as a PME Project and write it to the snapshot file.

    Returns ``{"data", "path", "file_path", "unsaved"}``. Raises RecoveryError,
    with nothing changed, when the app cannot serialize the document, a
    plugin's save handler failed (the app only logs that), or the file
    cannot be written.
    """
    state = _state_manager(mw)
    try:
        data = state.create_json_data()
    except Exception as exc:  # pylint: disable=broad-except
        raise RecoveryError(
            f"Saving the document failed ({exc}). Nothing was changed."
        ) from exc
    if not isinstance(data, dict):
        raise RecoveryError("The app returned no project data. Nothing was changed.")

    handlers = getattr(getattr(mw, "plugin_manager", None), "save_handlers", None)
    saved_plugins = data.get("plugins") or {}
    failed = sorted(
        name
        for name, cb in (handlers or {}).items()
        if callable(cb) and name not in saved_plugins
    )
    if failed:
        raise RecoveryError(
            "Plugin state could not be saved for: "
            + ", ".join(failed)
            + ". Nothing was changed; the app log has the error."
        )

    path = snapshot_path(mw)
    try:
        _write_atomic(path, json.dumps(data, ensure_ascii=False))
    except (OSError, TypeError, ValueError) as exc:
        raise RecoveryError(
            f"Writing the snapshot to {path} failed ({exc}). Nothing was changed."
        ) from exc
    return {
        "data": data,
        "path": str(path),
        "file_path": _current_file_path(mw),
        "unsaved": bool(getattr(state, "has_unsaved_changes", False)),
    }


def _comparable(data: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in data.items() if k not in ("created", "plugins")}


#: Coordinates come back through single precision (as when a saved project is
#: reopened), so 0.117 returns as 0.11699999868869781.
_FLOAT_TOLERANCE = 1e-6

#: Binary copies of data that is also compared field by field.
_SKIPPED_KEYS = frozenset({"mol_binary_base64"})


def _same(a: Any, b: Any) -> bool:
    """Equal, allowing single-precision rounding and skipping binary copies."""
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) is type(b) and a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return abs(a - b) <= _FLOAT_TOLERANCE * max(1.0, abs(a), abs(b))
    if isinstance(a, dict) and isinstance(b, dict):
        keys = (set(a) | set(b)) - _SKIPPED_KEYS
        return all(_same(a.get(k), b.get(k)) for k in keys)
    if isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)):
        return len(a) == len(b) and all(_same(x, y) for x, y in zip(a, b))
    return a == b


def restore_document(
    ctx: Any,
    mw: Any,
    data: dict[str, Any],
    file_path: str | None,
    unsaved: bool,
) -> dict[str, Any]:
    """Load *data* as the document through the app's project loader.

    Mirrors the app's own "Open Project" sequence without its file dialog and
    unsaved-changes question, then puts back the file path and unsaved flag
    (which the loader would reset) and checks the result against *data*.
    """
    state = _state_manager(mw)
    edit = getattr(mw, "edit_actions_manager", None)
    if edit is None or not hasattr(edit, "clear_all"):
        raise RecoveryError("The MoleditPy edit manager is not available.")

    if not edit.clear_all(skip_check=True):
        raise RecoveryError("MoleditPy refused to clear the document.")
    ui = getattr(mw, "ui_manager", None)
    if ui is not None and hasattr(ui, "restore_ui_for_editing"):
        ui.restore_ui_for_editing()
    state.load_from_json_data(data)
    state.reset_undo_stack()

    if hasattr(mw, "set_current_file_path"):
        mw.set_current_file_path(file_path)
    if hasattr(mw, "set_has_unsaved_changes"):
        mw.set_has_unsaved_changes(bool(unsaved))
    if hasattr(mw, "update_window_title"):
        mw.update_window_title()
    for refresh in ("refresh_ui", "refresh_3d_view"):
        fn = getattr(ctx, refresh, None)
        if callable(fn):
            try:
                fn()
            except Exception:  # pylint: disable=broad-except
                logger.warning("MCP recovery: %s after restoring failed", refresh)

    try:
        after = state.create_json_data()
    except Exception as exc:  # pylint: disable=broad-except
        return {"verified": False, "mismatch": [f"re-serializing failed: {exc}"]}
    before_c, after_c = _comparable(data), _comparable(after)
    mismatch = sorted(
        k
        for k in set(before_c) | set(after_c)
        if not _same(before_c.get(k), after_c.get(k))
    )
    return {"verified": not mismatch, "mismatch": mismatch}


def _close_error_dialogs() -> int:
    """Close the host's open error dialogs and forget their dedup times.

    They describe the state that is being thrown away, and a dedup entry
    would hide the same error should it come back after the reset.
    """
    closed = 0
    for handler in list(logging.getLogger().handlers):
        boxes = getattr(handler, "_open_boxes", None)
        if not isinstance(boxes, set):
            continue
        for box in list(boxes):
            try:
                box.close()
                closed += 1
            except RuntimeError:
                pass
            boxes.discard(box)
        last = getattr(handler, "_last_shown", None)
        if isinstance(last, dict):
            last.clear()
    return closed


def reset_document(ctx: Any) -> dict[str, Any]:
    """Snapshot the document, clear it, and load the snapshot back."""
    mw = _main_window(ctx)
    _refuse_if_modal()
    snap = take_snapshot(mw)
    try:
        check = restore_document(
            ctx, mw, snap["data"], snap["file_path"], snap["unsaved"]
        )
    except Exception as exc:  # pylint: disable=broad-except
        logger.exception("MCP recovery: restoring the snapshot %s failed", snap["path"])
        raise RecoveryError(
            f"Restoring the document failed ({exc}). It is saved in "
            f"{snap['path']}: open it with File > Open Project, or restart_app."
        ) from exc
    dialogs = _close_error_dialogs()
    stale = reset_stale_counter()
    return {
        "success": True,
        "snapshot": snap["path"],
        "file_path": snap["file_path"],
        "unsaved": snap["unsaved"],
        "closed_error_dialogs": dialogs,
        "stale_errors_cleared": stale,
        **check,
    }


# ---------------------------------------------------------------------------
# Restart
# ---------------------------------------------------------------------------


def launch_command() -> list[str]:
    """Command that starts a new MoleditPy like the running one."""
    if getattr(sys, "frozen", False):
        return [sys.executable]
    return [sys.executable, "-m", "moleditpy"]


def _single_shot(ms: int, fn: Any) -> None:
    from PySide6.QtCore import QTimer  # pylint: disable=import-outside-toplevel

    QTimer.singleShot(ms, fn)


def _quit_app() -> None:
    from PySide6.QtWidgets import (  # pylint: disable=import-outside-toplevel
        QApplication,
    )

    app = QApplication.instance()
    if app is not None:
        app.quit()


def _spawn(cmd: list[str]) -> None:
    """Start *cmd* detached, so it outlives this process."""
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
        "cwd": str(Path.home()),
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0
        )
    else:
        kwargs["start_new_session"] = True
    subprocess.Popen(cmd, **kwargs)  # pylint: disable=consider-using-with


def schedule_restart(
    ctx: Any, resume_server: bool, plugin: Any = None
) -> dict[str, Any]:
    """Snapshot the document, record the restart, and restart shortly after.

    The restart runs after RESTART_DELAY_MS so the reply reaches the client
    first. If the app's close is cancelled (a running calculation, another
    plugin's question), the record is removed and the app stays as it was.
    """
    mw = _main_window(ctx)
    _refuse_if_modal()
    _require(mw, "close", "set_has_unsaved_changes")
    snap = take_snapshot(mw)
    record = {
        "snapshot": snap["path"],
        "file_path": snap["file_path"],
        "unsaved": snap["unsaved"],
        "resume_server": bool(resume_server),
        "pid": os.getpid(),
        "created": time.time(),
    }
    restart_file = recovery_dir(mw) / RESTART_NAME
    try:
        _write_atomic(restart_file, json.dumps(record))
    except OSError as exc:
        raise RecoveryError(
            f"Writing {restart_file} failed ({exc}). Nothing was changed."
        ) from exc

    _single_shot(
        RESTART_DELAY_MS,
        lambda: _restart_now(mw, restart_file, snap["unsaved"], plugin),
    )
    return {
        "scheduled": True,
        "snapshot": snap["path"],
        "file_path": snap["file_path"],
        "unsaved": snap["unsaved"],
        "command": launch_command(),
    }


def _restart_now(mw: Any, restart_file: Path, unsaved: bool, plugin: Any) -> None:
    """Close the app and start the new process; undo everything if close is refused."""
    try:
        # The snapshot holds the work; the app's "save changes?" box must not stop us.
        mw.set_has_unsaved_changes(False)
        if not mw.close():
            mw.set_has_unsaved_changes(unsaved)
            with contextlib.suppress(OSError):
                restart_file.unlink()
            _status(mw, "Restart cancelled: MoleditPy did not close.")
            return
        if plugin is not None and hasattr(plugin, "stop"):
            plugin.stop()
        _spawn(launch_command())
        _quit_app()
    except Exception:  # pylint: disable=broad-except
        # Runs from a timer: nothing above would see the error.
        logger.exception("MCP recovery: restarting MoleditPy failed")
        with contextlib.suppress(OSError):
            restart_file.unlink()


def _status(mw: Any, message: str) -> None:
    try:
        mw.statusBar().showMessage(message, 8000)
    except Exception:  # pylint: disable=broad-except
        logger.warning("MCP recovery: %s", message)


def read_pending_restart(mw: Any = None) -> dict[str, Any] | None:
    """Take the pending-restart record, if one is fresh; always remove the file."""
    path = recovery_dir(mw) / RESTART_NAME
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        logger.warning("MCP recovery: unreadable restart record %s ignored", path)
        record = None
    with contextlib.suppress(OSError):
        path.unlink()
    if not isinstance(record, dict):
        return None
    try:
        created = float(record.get("created", 0) or 0)
    except (TypeError, ValueError):
        logger.warning("MCP recovery: invalid restart timestamp in %s ignored", path)
        return None
    age = time.time() - created
    if not 0 <= age <= RESTART_MAX_AGE_S:
        logger.info("MCP recovery: stale restart record (%.0fs old) ignored", age)
        return None
    return record


def apply_pending_restart(ctx: Any, record: dict[str, Any]) -> dict[str, Any]:
    """In the new process: load the snapshot named by *record*."""
    mw = _main_window(ctx)
    path = Path(str(record.get("snapshot", "")))
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RecoveryError(f"Reading the snapshot {path} failed ({exc}).") from exc
    return restore_document(
        ctx, mw, data, record.get("file_path"), bool(record.get("unsaved"))
    )


# ---------------------------------------------------------------------------
# "already deleted" counter
# ---------------------------------------------------------------------------


class StaleObjectCounter(logging.Handler):
    """Counts ERROR records caused by a deleted Qt/C++ object.

    Such an error ("Internal C++ object (...) already deleted") means some
    code still holds a wrapper whose Qt object is gone -- the state that
    reset_document or restart_app clears. Records are only counted.
    """

    marker = "_mcp_stale_counter"

    def __init__(self, count: int = 0, recent: list[str] | None = None) -> None:
        super().__init__(level=logging.ERROR)
        self.count = count
        self.recent: list[str] = list(recent or [])
        setattr(self, self.marker, True)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            exc = record.exc_info[1] if record.exc_info else None
            text = str(exc) if exc is not None else record.getMessage()
            if _STALE_MARKER not in text:
                return
            self.count += 1
            where = ""
            if record.exc_info and record.exc_info[2] is not None:
                frame = traceback.extract_tb(record.exc_info[2])[-1]
                where = f"{frame.filename}:{frame.lineno} in {frame.name}: "
            self.recent.append(where + text.strip())
            del self.recent[:-_RECENT_LIMIT]
        except Exception:  # pylint: disable=broad-except
            # A logging handler must never raise.
            self.handleError(record)


def install_stale_counter() -> StaleObjectCounter:
    """Attach the counter to the root logger, replacing a previous load's."""
    root = logging.getLogger()
    count, recent = 0, []
    for handler in list(root.handlers):
        if getattr(handler, StaleObjectCounter.marker, False):
            count = getattr(handler, "count", 0)
            recent = getattr(handler, "recent", [])
            root.removeHandler(handler)
    counter = StaleObjectCounter(count, recent)
    root.addHandler(counter)
    return counter


def _find_counter() -> StaleObjectCounter | None:
    for handler in logging.getLogger().handlers:
        if getattr(handler, StaleObjectCounter.marker, False):
            return handler  # type: ignore[return-value]
    return None


def stale_status() -> dict[str, Any]:
    """Count and latest locations of "already deleted" errors."""
    counter = _find_counter()
    if counter is None:
        return {"count": 0, "recent": []}
    return {"count": counter.count, "recent": list(counter.recent)}


def reset_stale_counter() -> int:
    """Zero the counter; returns the count it had."""
    counter = _find_counter()
    if counter is None:
        return 0
    previous = counter.count
    counter.count = 0
    counter.recent.clear()
    return previous


# ---------------------------------------------------------------------------
# Open dialogs
# ---------------------------------------------------------------------------


def _error_boxes() -> set[Any]:
    """The host's non-blocking error dialogs (its ERROR log handler keeps them)."""
    boxes: set[Any] = set()
    for handler in logging.getLogger().handlers:
        held = getattr(handler, "_open_boxes", None)
        if isinstance(held, set):
            boxes.update(held)
    return boxes


def _describe(widget: Any, error_boxes: set[Any]) -> dict[str, Any]:
    try:
        modal = bool(widget.isModal())
    except (AttributeError, RuntimeError):
        modal = False
    try:
        title = str(widget.windowTitle())
    except RuntimeError:
        title = ""
    text = ""
    try:
        text = str(widget.text()) if hasattr(widget, "text") else ""
    except (RuntimeError, TypeError):
        text = ""
    return {
        "title": title,
        "kind": type(widget).__name__,
        "modal": modal,
        "error_dialog": widget in error_boxes,
        "text": text[:300],
    }


def open_dialogs(mw: Any = None) -> list[tuple[Any, dict[str, Any]]]:
    """Visible dialogs other than the main window, with a description of each."""
    try:
        from PySide6.QtWidgets import (  # pylint: disable=import-outside-toplevel
            QApplication,
            QDialog,
        )
    except ImportError:
        return []

    error_boxes = _error_boxes()
    found = []
    for widget in QApplication.topLevelWidgets():
        try:
            if widget is mw or not widget.isVisible():
                continue
            if not isinstance(widget, QDialog):
                continue
        except RuntimeError:
            continue
        found.append((widget, _describe(widget, error_boxes)))
    return found


def list_dialogs(ctx: Any) -> dict[str, Any]:
    """Describe the open dialogs."""
    mw = ctx.get_main_window() if hasattr(ctx, "get_main_window") else None
    return {"dialogs": [info for _, info in open_dialogs(mw)]}


def close_dialogs(
    ctx: Any, title: str | None = None, include_modeless: bool = False
) -> dict[str, Any]:
    """Reject open dialogs: the Cancel/No answer, never an acceptance.

    By default only modal dialogs and the app's error dialogs; analysis and
    other modeless windows only with *include_modeless*. *title* limits it to
    dialogs whose title contains that text (case-insensitive).
    """
    mw = ctx.get_main_window() if hasattr(ctx, "get_main_window") else None
    closed, left = [], []
    needle = (title or "").casefold()
    for widget, info in open_dialogs(mw):
        if needle and needle not in info["title"].casefold():
            continue
        if not (info["modal"] or info["error_dialog"] or include_modeless):
            continue
        try:
            widget.reject()
            if widget.isVisible():
                widget.close()
            still = widget.isVisible()
        except RuntimeError:
            still = False
        (left if still else closed).append(info)
    for handler in logging.getLogger().handlers:
        last = getattr(handler, "_last_shown", None)
        if closed and isinstance(last, dict):
            last.clear()
    return {"closed": closed, "still_open": left}
