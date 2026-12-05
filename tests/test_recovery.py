"""Tests for mcp_server/recovery.py — reset, restart, stale-error counter, dialogs."""

from __future__ import annotations

import json
import logging
import sys
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from conftest import load_module, mock_optional_imports


@pytest.fixture()
def rec(monkeypatch):
    with mock_optional_imports():
        mod = load_module("recovery.py")
    monkeypatch.setattr(mod, "_active_modal_title", lambda: None)
    return mod


class FakeState:
    """Minimal state manager: serializes and restores a dict document."""

    def __init__(self, doc: dict, unsaved: bool = True) -> None:
        self.doc = dict(doc)
        self.has_unsaved_changes = unsaved
        self.loaded: list[dict] = []
        self.undo_resets = 0

    def create_json_data(self) -> dict:
        return {"format": "PME Project", "created": time.time(), **self.doc}

    def load_from_json_data(self, data: dict) -> None:
        self.loaded.append(data)
        self.doc = {k: v for k, v in data.items() if k not in ("format", "created")}

    def reset_undo_stack(self) -> None:
        self.undo_resets += 1


def make_mw(doc=None, unsaved=True, path="C:/work/mol.pmeprj", handlers=None):
    state = FakeState(doc or {"atoms": [1, 2, 3]}, unsaved)
    mw = SimpleNamespace()
    mw.state_manager = state
    mw.init_manager = SimpleNamespace(current_file_path=path)
    mw.plugin_manager = SimpleNamespace(plugin_dir=None, save_handlers=handlers or {})
    mw.ui_manager = SimpleNamespace(restore_ui_for_editing=MagicMock())

    def clear_all(skip_check=False):
        assert skip_check is True
        state.doc = {}
        mw.init_manager.current_file_path = None
        state.has_unsaved_changes = False
        return True

    mw.edit_actions_manager = SimpleNamespace(clear_all=clear_all)
    mw.set_current_file_path = lambda p: setattr(
        mw.init_manager, "current_file_path", p
    )
    mw.set_has_unsaved_changes = lambda v: setattr(state, "has_unsaved_changes", v)
    mw.update_window_title = MagicMock()
    return mw


def make_ctx(mw):
    ctx = MagicMock()
    ctx.get_main_window.return_value = mw
    return ctx


# ---------------------------------------------------------------------------
# Snapshot and reset
# ---------------------------------------------------------------------------


def test_snapshot_written_to_recovery_dir(rec, _recovery_dir_in_tmp):
    mw = make_mw()
    snap = rec.take_snapshot(mw)
    path = _recovery_dir_in_tmp / rec.SNAPSHOT_NAME
    assert snap["path"] == str(path)
    assert json.loads(path.read_text(encoding="utf-8"))["atoms"] == [1, 2, 3]
    assert snap["file_path"] == "C:/work/mol.pmeprj"
    assert snap["unsaved"] is True


def test_snapshot_refuses_when_a_plugin_save_handler_failed(rec):
    # The app's serializer only logs a failing handler and leaves its key out.
    mw = make_mw(handlers={"Job Manager": lambda: {}})
    with pytest.raises(rec.RecoveryError, match="Job Manager"):
        rec.take_snapshot(mw)


def test_snapshot_refuses_when_serializing_fails(rec):
    mw = make_mw()
    mw.state_manager.create_json_data = MagicMock(side_effect=RuntimeError("boom"))
    with pytest.raises(rec.RecoveryError, match="Nothing was changed"):
        rec.take_snapshot(mw)


def test_missing_host_api_is_reported_not_crashed(rec):
    mw = make_mw()
    mw.state_manager = SimpleNamespace(
        create_json_data=dict, reset_undo_stack=lambda: None
    )
    with pytest.raises(rec.RecoveryError, match="load_from_json_data"):
        rec.reset_document(make_ctx(mw))


def test_reset_rebuilds_and_keeps_file_and_unsaved_flag(rec):
    mw = make_mw(unsaved=True)
    ctx = make_ctx(mw)
    result = rec.reset_document(ctx)
    assert result["success"] is True
    assert result["verified"] is True
    assert mw.state_manager.loaded, "the snapshot was loaded back"
    assert mw.state_manager.doc == {"atoms": [1, 2, 3]}
    assert mw.state_manager.undo_resets == 1
    # clear_all reset these; the reset must put them back.
    assert mw.init_manager.current_file_path == "C:/work/mol.pmeprj"
    assert mw.state_manager.has_unsaved_changes is True
    ctx.refresh_3d_view.assert_called_once()


def test_reset_reports_a_document_that_came_back_different(rec):
    mw = make_mw()
    original_load = mw.state_manager.load_from_json_data

    def lossy_load(data):
        original_load({**data, "atoms": [1]})

    mw.state_manager.load_from_json_data = lossy_load
    result = rec.reset_document(make_ctx(mw))
    assert result["verified"] is False
    assert result["mismatch"] == ["atoms"]


def test_reset_refused_while_a_dialog_is_open(rec, monkeypatch):
    monkeypatch.setattr(rec, "_active_modal_title", lambda: "Unsaved Changes")
    mw = make_mw()
    with pytest.raises(rec.RecoveryError, match="Unsaved Changes"):
        rec.reset_document(make_ctx(mw))
    assert not mw.state_manager.loaded


def test_failed_restore_names_the_snapshot(rec):
    mw = make_mw()
    mw.state_manager.load_from_json_data = MagicMock(side_effect=KeyError("x"))
    with pytest.raises(rec.RecoveryError, match=rec.SNAPSHOT_NAME):
        rec.reset_document(make_ctx(mw))


def test_reset_closes_host_error_dialogs(rec):
    box = MagicMock()
    handler = logging.Handler()
    handler._open_boxes = {box}
    handler._last_shown = {"sig": 1.0}
    logging.getLogger().addHandler(handler)
    try:
        result = rec.reset_document(make_ctx(make_mw()))
    finally:
        logging.getLogger().removeHandler(handler)
    assert result["closed_error_dialogs"] == 1
    box.close.assert_called_once()
    assert handler._last_shown == {}


# ---------------------------------------------------------------------------
# Restart
# ---------------------------------------------------------------------------


def test_launch_command(rec, monkeypatch):
    monkeypatch.delattr(sys, "frozen", raising=False)
    assert rec.launch_command() == [sys.executable, "-m", "moleditpy"]
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert rec.launch_command() == [sys.executable]


def test_schedule_restart_records_and_defers(rec, monkeypatch, _recovery_dir_in_tmp):
    timers = []
    monkeypatch.setattr(rec, "_single_shot", lambda ms, fn: timers.append((ms, fn)))
    mw = make_mw()
    mw.close = MagicMock(return_value=True)
    result = rec.schedule_restart(make_ctx(mw), resume_server=True)
    assert result["scheduled"] is True
    record = json.loads((_recovery_dir_in_tmp / rec.RESTART_NAME).read_text())
    assert record["resume_server"] is True
    assert record["file_path"] == "C:/work/mol.pmeprj"
    assert record["unsaved"] is True
    # Nothing closes until the timer fires, so the MCP reply can go out first.
    assert timers and timers[0][0] == rec.RESTART_DELAY_MS
    mw.close.assert_not_called()


def test_restart_closes_then_spawns(rec, monkeypatch, _recovery_dir_in_tmp):
    timers, spawned, quits = [], [], []
    monkeypatch.setattr(rec, "_single_shot", lambda ms, fn: timers.append(fn))
    monkeypatch.setattr(rec, "_spawn", spawned.append)
    monkeypatch.setattr(rec, "_quit_app", lambda: quits.append(1))
    mw = make_mw(unsaved=True)
    seen_unsaved = []
    mw.close = lambda: seen_unsaved.append(mw.state_manager.has_unsaved_changes) or True
    plugin = MagicMock()
    rec.schedule_restart(make_ctx(mw), resume_server=True, plugin=plugin)
    timers[0]()
    # The app's own "save changes?" box must not appear: the snapshot holds them.
    assert seen_unsaved == [False]
    plugin.stop.assert_called_once()
    assert spawned == [rec.launch_command()]
    assert quits == [1]
    assert (_recovery_dir_in_tmp / rec.RESTART_NAME).exists()


def test_refused_close_leaves_the_app_as_it_was(rec, monkeypatch, _recovery_dir_in_tmp):
    timers, spawned = [], []
    monkeypatch.setattr(rec, "_single_shot", lambda ms, fn: timers.append(fn))
    monkeypatch.setattr(rec, "_spawn", spawned.append)
    mw = make_mw(unsaved=True)
    mw.close = MagicMock(return_value=False)
    mw.statusBar = MagicMock()
    rec.schedule_restart(make_ctx(mw), resume_server=True)
    timers[0]()
    assert spawned == []
    assert mw.state_manager.has_unsaved_changes is True
    assert not (_recovery_dir_in_tmp / rec.RESTART_NAME).exists()


def test_pending_restart_is_taken_once(rec, _recovery_dir_in_tmp):
    path = _recovery_dir_in_tmp / rec.RESTART_NAME
    path.write_text(json.dumps({"snapshot": "s", "created": time.time()}))
    assert rec.read_pending_restart()["snapshot"] == "s"
    assert not path.exists()
    assert rec.read_pending_restart() is None


def test_stale_or_broken_restart_record_is_ignored(rec, _recovery_dir_in_tmp):
    path = _recovery_dir_in_tmp / rec.RESTART_NAME
    path.write_text(json.dumps({"snapshot": "s", "created": time.time() - 3600}))
    assert rec.read_pending_restart() is None
    assert not path.exists()
    path.write_text("{not json")
    assert rec.read_pending_restart() is None
    assert not path.exists()


def test_apply_pending_restart_restores_snapshot(rec, _recovery_dir_in_tmp):
    snap = _recovery_dir_in_tmp / "snap.pmeprj"
    snap.write_text(json.dumps({"format": "PME Project", "atoms": [7, 8]}))
    mw = make_mw(doc={}, unsaved=False, path=None)
    record = {"snapshot": str(snap), "file_path": "C:/w/x.pmeprj", "unsaved": True}
    check = rec.apply_pending_restart(make_ctx(mw), record)
    assert check["verified"] is True
    assert mw.state_manager.doc == {"atoms": [7, 8]}
    assert mw.init_manager.current_file_path == "C:/w/x.pmeprj"
    assert mw.state_manager.has_unsaved_changes is True


# ---------------------------------------------------------------------------
# "already deleted" counter
# ---------------------------------------------------------------------------


@pytest.fixture()
def counter(rec):
    c = rec.install_stale_counter()
    yield c
    logging.getLogger().removeHandler(c)


def _log_error(exc: BaseException) -> None:
    try:
        raise exc
    except BaseException:
        logging.getLogger("host").error("Uncaught exception", exc_info=True)


def test_counter_counts_only_deleted_object_errors(rec, counter):
    _log_error(RuntimeError("Internal C++ object (AtomItem) already deleted."))
    _log_error(ValueError("something else"))
    status = rec.stale_status()
    assert status["count"] == 1
    assert "already deleted" in status["recent"][0]
    assert "test_recovery.py" in status["recent"][0]


def test_counter_survives_a_plugin_reload(rec, counter):
    _log_error(RuntimeError("Internal C++ object already deleted."))
    again = rec.install_stale_counter()
    try:
        handlers = [
            h for h in logging.getLogger().handlers if getattr(h, again.marker, False)
        ]
        assert handlers == [again]
        assert rec.stale_status()["count"] == 1
    finally:
        logging.getLogger().removeHandler(again)


def test_counter_reset(rec, counter):
    _log_error(RuntimeError("Internal C++ object already deleted."))
    assert rec.reset_stale_counter() == 1
    assert rec.stale_status() == {"count": 0, "recent": []}


# ---------------------------------------------------------------------------
# Dialogs
# ---------------------------------------------------------------------------


class FakeDialog:
    def __init__(self, title, modal, closes=True):
        self.title, self.modal, self.closes = title, modal, closes
        self.visible = True
        self.rejected = False

    def windowTitle(self):
        return self.title

    def isModal(self):
        return self.modal

    def isVisible(self):
        return self.visible

    def reject(self):
        self.rejected = True
        if self.closes:
            self.visible = False

    def close(self):
        if self.closes:
            self.visible = False


def _with_dialogs(rec, monkeypatch, dialogs, error=()):
    def fake_open(mw=None):
        return [
            (
                d,
                {
                    "title": d.title,
                    "kind": "QDialog",
                    "modal": d.modal,
                    "error_dialog": d in error,
                    "text": "",
                },
            )
            for d in dialogs
            if d.visible
        ]

    monkeypatch.setattr(rec, "open_dialogs", fake_open)


def test_close_dialogs_rejects_modal_and_error_only(rec, monkeypatch):
    modal = FakeDialog("Unsaved Changes", True)
    err = FakeDialog("Error", False)
    analysis = FakeDialog("NMR Analysis", False)
    _with_dialogs(rec, monkeypatch, [modal, err, analysis], error=(err,))
    result = rec.close_dialogs(make_ctx(None))
    assert [d["title"] for d in result["closed"]] == ["Unsaved Changes", "Error"]
    assert modal.rejected and err.rejected
    assert analysis.visible and not analysis.rejected


def test_close_dialogs_modeless_and_title_filter(rec, monkeypatch):
    a = FakeDialog("NMR Analysis", False)
    b = FakeDialog("MO Analysis", False)
    _with_dialogs(rec, monkeypatch, [a, b])
    result = rec.close_dialogs(make_ctx(None), title="nmr", include_modeless=True)
    assert [d["title"] for d in result["closed"]] == ["NMR Analysis"]
    assert b.visible


def test_close_dialogs_reports_one_that_stays(rec, monkeypatch):
    stubborn = FakeDialog("Busy", True, closes=False)
    _with_dialogs(rec, monkeypatch, [stubborn])
    result = rec.close_dialogs(make_ctx(None))
    assert result["closed"] == []
    assert [d["title"] for d in result["still_open"]] == ["Busy"]


def test_check_tolerates_single_precision_and_binary_copies(rec):
    a = {"3d": {"atoms": [{"z": 0.117}], "mol_binary_base64": "AAA"}, "n": 3}
    b = {
        "3d": {"atoms": [{"z": 0.11699999868869781}], "mol_binary_base64": "BBB"},
        "n": 3,
    }
    assert rec._same(a, b)
    assert not rec._same(a, {**b, "n": 4})
    assert not rec._same({"z": 0.117}, {"z": 0.118})
    assert not rec._same({"flag": True}, {"flag": 1})
