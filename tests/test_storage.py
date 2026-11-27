import json
import time

import pytest

from computerflow.app import HistoryEntry
from computerflow.core.config import Config, PrivacyConfig, RuntimeConfig
from computerflow.core.errors import ComputerFlowError
from computerflow.core.jobs import State
from computerflow.core.storage import SessionStore
from computerflow.platform.contracts import Element, ScreenSnapshot
from computerflow.platform.geometry import Rect


def _entry(job_id: str, msg: str = "OK") -> HistoryEntry:
    return HistoryEntry(
        job_id=job_id,
        state=State.DONE,
        message=msg,
        executed=("set_volume",),
        elapsed_seconds=0.25,
    )


def _snapshot(sid: str, payload: bytes = b"png-bytes") -> ScreenSnapshot:
    rect = Rect(0, 0, 200, 100)
    element = Element("e1", (1, 2), "Speichern", "Schaltfläche", Rect(10, 10, 50, 30), "invoke")
    return ScreenSnapshot(
        id=sid,
        window_id="10:1",
        monitor_id="m1",
        monitor_bounds=rect,
        crop=rect,
        image_size=(200, 100),
        cursor=(25, 20),
        captured_at=time.monotonic(),
        png=payload,
        marks=((1, element),),
    )


def test_history_and_snapshots_stay_ram_only_by_default(tmp_path):
    cfg = Config(runtime=RuntimeConfig(data_dir=str(tmp_path)))
    store = SessionStore(cfg)
    store.record_job(_entry("a" * 16), command_preview="Setze Lautstärke auf 20 Prozent")
    assert len(store.list_history()) == 1
    assert not store.history_file.exists()

    assert store.record_snapshot(_snapshot("b" * 16), job_id="a" * 16) is None
    assert not store.snapshot_dir.exists()
    with pytest.raises(ComputerFlowError, match="Datenschutzfreigabe"):
        store.list_snapshots()
    with pytest.raises(ComputerFlowError, match="Datenschutzfreigabe"):
        store.get_snapshot_image("b" * 16)


def test_persistent_history_prunes_by_count_age_and_clears(tmp_path):
    cfg = Config(
        runtime=RuntimeConfig(data_dir=str(tmp_path)),
        privacy=PrivacyConfig(
            persistent_history=True,
            history_max_entries=10,
            history_retention_hours=1,
            history_max_mb=1,
        ),
    )
    store = SessionStore(cfg)
    for i in range(15):
        store.record_job(_entry(f"{i:016x}"), command_preview=f"Befehl {i}")

    items = store.list_history(limit=50)
    assert len(items) == 10
    assert items[0]["command_preview"] == "Befehl 14"

    # Inject an expired line directly to verify retention_hours pruning.
    old_line = json.dumps(
        {
            "job_id": "0" * 16,
            "state": "Abgeschlossen",
            "message": "Alt",
            "executed": [],
            "elapsed_seconds": 0.1,
            "command_preview": "Alt",
            "created_at": time.time() - 7200,
        }
    )
    store.history_file.write_text(
        old_line + "\n" + store.history_file.read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    assert store.prune_history() == 1

    cleared = store.clear_history()
    assert cleared["deleted_bytes"] > 0
    assert not store.history_file.exists()
    assert store.list_history() == []


def test_debug_snapshots_store_marks_prune_and_clear(tmp_path):
    cfg = Config(
        runtime=RuntimeConfig(data_dir=str(tmp_path)),
        privacy=PrivacyConfig(
            debug_snapshots=True,
            debug_max_snapshots=2,
            debug_retention_hours=1,
            debug_max_mb=1,
        ),
    )
    store = SessionStore(cfg)
    for idx in range(3):
        sid = f"{idx + 1:016x}"
        store.record_snapshot(
            _snapshot(sid, payload=b"PNG" * 20),
            job_id="f" * 16,
            target_point=(25, 20),
            target_label="Speichern",
            action_type="visual_click",
        )

    snaps = store.list_snapshots()
    assert len(snaps) == 2
    assert snaps[0]["id"] == f"{3:016x}"
    assert snaps[0]["target_label"] == "Speichern"
    assert snaps[0]["marks"][0]["number"] == 1
    assert store.get_snapshot_image(snaps[0]["id"]) == b"PNG" * 20

    usage = store.storage_usage()
    assert usage["snapshot_count"] == 2
    assert usage["snapshot_bytes"] > 0

    deleted = store.clear_snapshots()
    assert deleted["deleted_count"] == 2
    assert store.list_snapshots() == []
