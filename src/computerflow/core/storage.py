"""Session RAM history and opt-in bounded persistent history & snapshot inspection."""

from __future__ import annotations

import json
import os
import re
import time
import unicodedata
from collections import deque
from pathlib import Path
from typing import TYPE_CHECKING

from computerflow.core.config import Config
from computerflow.core.errors import ComputerFlowError
from computerflow.runtime.manager import runtime_root

if TYPE_CHECKING:
    from computerflow.app import HistoryEntry
    from computerflow.platform.contracts import ScreenSnapshot

SNAPSHOT_ID_RE = re.compile(r"^[a-f0-9]{16,64}$")


def _clean_text(value: str, limit: int = 300) -> str:
    stripped = "".join(c if unicodedata.category(c)[0] != "C" else " " for c in value).strip()
    return stripped[:limit]


class SessionStore:
    def __init__(self, config: Config):
        self.config = config
        self._session: deque[dict] = deque(maxlen=50)
        self._root = runtime_root(config)

    @property
    def history_file(self) -> Path:
        return self._root / "history" / "history.jsonl"

    @property
    def snapshot_dir(self) -> Path:
        return self._root / "debug" / "snapshots"

    def update_config(self, config: Config) -> None:
        self.config = config
        self._root = runtime_root(config)

    def record_job(
        self,
        entry: HistoryEntry,
        *,
        command_preview: str = "",
        target_summary: dict | None = None,
        snapshot_id: str | None = None,
    ) -> dict:
        record = {
            "job_id": entry.job_id,
            "state": str(entry.state),
            "message": _clean_text(entry.message, 400),
            "executed": list(entry.executed),
            "elapsed_seconds": entry.elapsed_seconds,
            "command_preview": _clean_text(command_preview, 200),
            "target_summary": target_summary,
            "snapshot_id": snapshot_id,
            "created_at": time.time(),
        }
        self._session.append(record)
        if self.config.privacy.persistent_history:
            self.history_file.parent.mkdir(parents=True, exist_ok=True)
            with self.history_file.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(record, ensure_ascii=True) + "\n")
            self.prune_history()
        return record

    def _read_persistent_history(self) -> list[dict]:
        if not self.history_file.is_file():
            return []
        entries: list[dict] = []
        try:
            for line in self.history_file.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                item = json.loads(line)
                if isinstance(item, dict) and "job_id" in item:
                    entries.append(item)
        except (OSError, ValueError):
            return []
        return entries

    def _write_persistent_history(self, entries: list[dict]) -> None:
        if not entries:
            self.history_file.unlink(missing_ok=True)
            return
        self.history_file.parent.mkdir(parents=True, exist_ok=True)
        temp = self.history_file.with_suffix(".jsonl.tmp")
        content = "\n".join(json.dumps(item, ensure_ascii=True) for item in entries) + "\n"
        temp.write_text(content, encoding="utf-8")
        os.replace(temp, self.history_file)

    def prune_history(self) -> int:
        entries = self._read_persistent_history()
        if not entries:
            return 0
        before = len(entries)
        cutoff = time.time() - self.config.privacy.history_retention_hours * 3600
        kept = [item for item in entries if float(item.get("created_at", 0)) >= cutoff]
        max_entries = self.config.privacy.history_max_entries
        if len(kept) > max_entries:
            kept = kept[-max_entries:]
        max_bytes = self.config.privacy.history_max_mb * 1024 * 1024
        encoded = [json.dumps(item, ensure_ascii=True) for item in kept]
        total = sum(len(line.encode("utf-8")) + 1 for line in encoded)
        while kept and total > max_bytes:
            removed = encoded.pop(0)
            kept.pop(0)
            total -= len(removed.encode("utf-8")) + 1
        if len(kept) != before:
            self._write_persistent_history(kept)
        return before - len(kept)

    def list_history(self, limit: int = 50) -> list[dict]:
        if self.config.privacy.persistent_history:
            self.prune_history()
            items = [item | {"persisted": True} for item in self._read_persistent_history()]
        else:
            items = [item | {"persisted": False} for item in self._session]
        ordered = sorted(items, key=lambda x: float(x.get("created_at", 0)), reverse=True)
        return ordered[:limit]

    def clear_history(self) -> dict:
        cleared_session = len(self._session)
        self._session.clear()
        deleted_bytes = 0
        if self.history_file.is_file():
            deleted_bytes = self.history_file.stat().st_size
            self.history_file.unlink(missing_ok=True)
        return {"cleared_session": cleared_session, "deleted_bytes": deleted_bytes}

    def record_snapshot(
        self,
        snapshot: ScreenSnapshot,
        *,
        job_id: str,
        target_point: tuple[int, int] | None = None,
        target_label: str | None = None,
        action_type: str | None = None,
    ) -> dict | None:
        if not self.config.privacy.debug_snapshots:
            return None
        if not SNAPSHOT_ID_RE.fullmatch(snapshot.id):
            raise ComputerFlowError("Ungültige Snapshot-ID")
        self.snapshot_dir.mkdir(parents=True, exist_ok=True)
        png_path = self.snapshot_dir / f"{snapshot.id}.png"
        meta_path = self.snapshot_dir / f"{snapshot.id}.json"
        meta = {
            "id": snapshot.id,
            "job_id": job_id,
            "window_id": snapshot.window_id,
            "monitor_id": snapshot.monitor_id,
            "monitor_bounds": [
                snapshot.monitor_bounds.left,
                snapshot.monitor_bounds.top,
                snapshot.monitor_bounds.right,
                snapshot.monitor_bounds.bottom,
            ],
            "crop": [
                snapshot.crop.left,
                snapshot.crop.top,
                snapshot.crop.right,
                snapshot.crop.bottom,
            ],
            "image_size": list(snapshot.image_size),
            "cursor": list(snapshot.cursor),
            "target_point": list(target_point) if target_point else None,
            "target_label": _clean_text(target_label, 150) if target_label else None,
            "action_type": action_type,
            "marks": [
                {
                    "number": number,
                    "id": element.id,
                    "label": _clean_text(element.label, 120),
                    "role": _clean_text(element.role, 60),
                    "rect": [
                        element.rect.left,
                        element.rect.top,
                        element.rect.right,
                        element.rect.bottom,
                    ],
                }
                for number, element in snapshot.marks
            ],
            "created_at": time.time(),
        }
        tmp_png = png_path.with_suffix(".png.tmp")
        tmp_meta = meta_path.with_suffix(".json.tmp")
        tmp_png.write_bytes(snapshot.png)
        os.replace(tmp_png, png_path)
        tmp_meta.write_text(json.dumps(meta, indent=2, ensure_ascii=True), encoding="utf-8")
        os.replace(tmp_meta, meta_path)
        self.prune_snapshots()
        return meta

    def _snapshot_entries(self) -> list[tuple[dict, Path, Path]]:
        if not self.snapshot_dir.is_dir():
            return []
        items: list[tuple[dict, Path, Path]] = []
        for meta_path in self.snapshot_dir.glob("*.json"):
            sid = meta_path.stem
            if not SNAPSHOT_ID_RE.fullmatch(sid):
                continue
            png_path = self.snapshot_dir / f"{sid}.png"
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                if not isinstance(meta, dict):
                    continue
            except (OSError, ValueError):
                continue
            items.append((meta, meta_path, png_path))
        items.sort(key=lambda item: float(item[0].get("created_at", 0)))
        return items

    def prune_snapshots(self) -> int:
        items = self._snapshot_entries()
        if not items:
            return 0
        removed = 0
        cutoff = time.time() - self.config.privacy.debug_retention_hours * 3600
        kept: list[tuple[dict, Path, Path]] = []
        for meta, meta_path, png_path in items:
            if float(meta.get("created_at", 0)) < cutoff or not png_path.is_file():
                meta_path.unlink(missing_ok=True)
                png_path.unlink(missing_ok=True)
                removed += 1
            else:
                kept.append((meta, meta_path, png_path))

        max_count = self.config.privacy.debug_max_snapshots
        while len(kept) > max_count:
            _, meta_path, png_path = kept.pop(0)
            meta_path.unlink(missing_ok=True)
            png_path.unlink(missing_ok=True)
            removed += 1

        max_bytes = self.config.privacy.debug_max_mb * 1024 * 1024
        total_bytes = sum(
            (m.stat().st_size if m.is_file() else 0) + (p.stat().st_size if p.is_file() else 0)
            for _, m, p in kept
        )
        while kept and total_bytes > max_bytes:
            _, meta_path, png_path = kept.pop(0)
            total_bytes -= (meta_path.stat().st_size if meta_path.is_file() else 0) + (
                png_path.stat().st_size if png_path.is_file() else 0
            )
            meta_path.unlink(missing_ok=True)
            png_path.unlink(missing_ok=True)
            removed += 1
        return removed

    def list_snapshots(self) -> list[dict]:
        if not self.config.privacy.debug_snapshots:
            raise ComputerFlowError("Snapshot-Inspektion erfordert aktivierte Datenschutzfreigabe")
        self.prune_snapshots()
        items = self._snapshot_entries()
        return [meta for meta, _, _ in reversed(items)]

    def get_snapshot_image(self, snapshot_id: str) -> bytes:
        if not self.config.privacy.debug_snapshots:
            raise ComputerFlowError("Snapshot-Inspektion erfordert aktivierte Datenschutzfreigabe")
        if not SNAPSHOT_ID_RE.fullmatch(snapshot_id):
            raise ComputerFlowError("Ungültige Snapshot-ID")
        png_path = self.snapshot_dir / f"{snapshot_id}.png"
        if not png_path.is_file():
            raise ComputerFlowError("Snapshot nicht gefunden")
        return png_path.read_bytes()

    def clear_snapshots(self) -> dict:
        deleted_count = 0
        deleted_bytes = 0
        if self.snapshot_dir.is_dir():
            for file in self.snapshot_dir.iterdir():
                if file.is_file() and file.suffix in {".png", ".json", ".tmp"}:
                    deleted_bytes += file.stat().st_size
                    if file.suffix == ".png":
                        deleted_count += 1
                    file.unlink(missing_ok=True)
        return {"deleted_count": deleted_count, "deleted_bytes": deleted_bytes}

    def storage_usage(self) -> dict:
        history_bytes = self.history_file.stat().st_size if self.history_file.is_file() else 0
        history_entries = (
            len(self._read_persistent_history()) if self.config.privacy.persistent_history else 0
        )
        snapshot_items = self._snapshot_entries()
        snapshot_bytes = sum(
            (m.stat().st_size if m.is_file() else 0) + (p.stat().st_size if p.is_file() else 0)
            for _, m, p in snapshot_items
        )
        return {
            "persistent_history_enabled": self.config.privacy.persistent_history,
            "history_entries": history_entries,
            "session_entries": len(self._session),
            "history_bytes": history_bytes,
            "debug_snapshots_enabled": self.config.privacy.debug_snapshots,
            "snapshot_count": len(snapshot_items),
            "snapshot_bytes": snapshot_bytes,
            "limits": {
                "history_retention_hours": self.config.privacy.history_retention_hours,
                "history_max_entries": self.config.privacy.history_max_entries,
                "history_max_mb": self.config.privacy.history_max_mb,
                "debug_retention_hours": self.config.privacy.debug_retention_hours,
                "debug_max_snapshots": self.config.privacy.debug_max_snapshots,
                "debug_max_mb": self.config.privacy.debug_max_mb,
            },
        }
