"""Controller mediating Web Panel / Tray requests with ComputerFlow state."""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Awaitable, Callable
from copy import deepcopy
from pathlib import Path

from pydantic import ValidationError

from computerflow import __version__
from computerflow.app import Assistant
from computerflow.audio.devices import input_devices, sounddevice
from computerflow.audio.selection import configure_microphone
from computerflow.brain.llama_cpp import LlamaCppBackend
from computerflow.core.config import Config, default_config_path, save_config
from computerflow.core.errors import ComputerFlowError
from computerflow.core.jobs import Job
from computerflow.core.profiles import (
    activate_profile,
    delete_profile,
    export_profile,
    import_profile,
    list_profiles,
    preview_import,
    save_profile,
)
from computerflow.core.storage import SessionStore
from computerflow.panel.setup_service import (
    SetupJobManager,
    check_permissions,
    inspect_installation,
    measure_microphone_level,
)
from computerflow.runtime.manager import ManagedRuntime, hardware_recommendation


def _deep_merge(base: dict, patch: dict) -> dict:
    result = deepcopy(base)
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result


class PanelController:
    def __init__(
        self,
        config: Config,
        config_path: Path | None,
        store: SessionStore,
        *,
        assistant: Assistant | None = None,
        voice_session=None,
        on_quit: Callable[[], None] | None = None,
        start_voice_fn: Callable[[], Awaitable[None]] | None = None,
        stop_voice_fn: Callable[[], Awaitable[None]] | None = None,
    ):
        self.config = config
        self.config_path = config_path or default_config_path()
        self.store = store
        self.assistant = assistant
        self.voice_session = voice_session
        self.on_quit = on_quit
        self._start_voice_fn = start_voice_fn
        self._stop_voice_fn = stop_voice_fn
        self.panel_url = ""
        self._loop: asyncio.AbstractEventLoop | None = None
        self._subscribers: set[asyncio.Queue[dict]] = set()
        self._standalone_assistant: Assistant | None = None
        self._tray = None
        self.setup_manager = SetupJobManager(on_progress=self._on_setup_progress)

    def attach_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def attach_tray(self, tray) -> None:
        self._tray = tray
        self._sync_tray()

    def _on_setup_progress(self, state: dict) -> None:
        self.publish({"type": "setup_progress", "setup": state})
        if state.get("status") == "completed":
            self._sync_tray()

    def publish(self, event: dict) -> None:
        if self._loop is None or self._loop.is_closed():
            return

        def _dispatch() -> None:
            for queue in tuple(self._subscribers):
                if queue.full():
                    try:
                        queue.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                queue.put_nowait(event)

        self._loop.call_soon_threadsafe(_dispatch)

    def subscribe(self) -> asyncio.Queue[dict]:
        queue: asyncio.Queue[dict] = asyncio.Queue(maxsize=64)
        self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[dict]) -> None:
        self._subscribers.discard(queue)

    def _active_assistant(self) -> Assistant | None:
        return self.assistant or self._standalone_assistant

    def _sync_tray(self) -> None:
        if self._tray is not None:
            self._tray.refresh()

    def apply_config(self, updated: Config) -> None:
        self.config = updated
        self.store.update_config(updated)
        if self.assistant is not None:
            self.assistant.update_config(updated)
        if self.voice_session is not None:
            self.voice_session.apply_config(updated)
        self._sync_tray()
        self.publish({"type": "status", "status": self.get_status()})

    def get_status(self) -> dict:
        active = self._active_assistant()
        paused = bool(self.voice_session.paused) if self.voice_session is not None else False
        voice_ready = (
            bool(getattr(self.voice_session, "ready", False)) if self.voice_session else False
        )
        if active is not None and active.current is not None:
            state_label = str(active.current.state)
        elif paused:
            state_label = "Pausiert"
        elif self.voice_session is not None:
            state_label = "Bereit (Sprache/PTT aktiv)" if voice_ready else "Spracheingabe startet…"
        else:
            state_label = "Panel aktiv (Spracheingabe aus)"

        try:
            server_status = (
                ManagedRuntime(self.config).public_status()
                if self.config.runtime.managed
                else {"running": None, "managed": False, "endpoint": self.config.model.endpoint}
            )
        except ComputerFlowError as exc:
            server_status = {"running": False, "error": str(exc)}

        return {
            "version": __version__,
            "profile": self.config.profile,
            "setup_completed": self.config.panel.setup_completed,
            "paused": paused,
            "practice_mode": self.config.execution.practice_mode,
            "voice_active": self.voice_session is not None,
            "voice_ready": voice_ready,
            "can_start_voice": self._start_voice_fn is not None,
            "can_stop_voice": self._stop_voice_fn is not None,
            "state_label": state_label,
            "pending_confirmation": active.pending_confirmation_info() if active else None,
            "server": server_status,
            "hardware": hardware_recommendation(self.config),
            "storage": self.store.storage_usage(),
            "panel_url": self.panel_url,
        }

    def set_paused(self, paused: bool) -> dict:
        if self.voice_session is not None:
            self.voice_session.set_paused(paused)
        self._sync_tray()
        status = self.get_status()
        self.publish({"type": "status", "status": status})
        return status

    async def set_voice_active(self, active: bool) -> dict:
        if active:
            if self.voice_session is None:
                if self._start_voice_fn is None:
                    raise ComputerFlowError(
                        "Spracheingabe kann in diesem Modus nicht gestartet werden"
                    )
                await self._start_voice_fn()
        else:
            if self.voice_session is not None:
                if self._stop_voice_fn is None:
                    raise ComputerFlowError(
                        "Spracheingabe kann in diesem Modus nicht getrennt beendet werden; "
                        "nutze Pausieren"
                    )
                await self._stop_voice_fn()
        self._sync_tray()
        status = self.get_status()
        self.publish({"type": "status", "status": status})
        return status

    def confirm_pending(self, token: str | None = None) -> dict:
        active = self._active_assistant()
        if active is None:
            raise ComputerFlowError("Keine offene Freigabe aktiv")
        if token is not None:
            if not active.confirm_token(token):
                raise ComputerFlowError("Ungültiges oder abgelaufenes Freigabe-Token")
        else:
            if active.pending_confirmation is None:
                raise ComputerFlowError("Keine offene Freigabe aktiv")
            active.confirm()
        self._sync_tray()
        return {"confirmed": True}

    def cancel_current(self) -> dict:
        if self.voice_session is not None:
            self.voice_session.cancel()
        else:
            active = self._active_assistant()
            if active is not None:
                active.cancel()
        self._sync_tray()
        return {"cancelled": True}

    def toggle_practice_mode(self) -> dict:
        return self.update_settings(
            {"execution": {"practice_mode": not self.config.execution.practice_mode}}
        )

    async def run_test_command(self, text: str) -> dict:
        cleaned = text.strip()
        if not cleaned or len(cleaned) > 500:
            raise ComputerFlowError("Bitte einen gültigen Probebefehl (1–500 Zeichen) eingeben")
        if self.assistant is not None:
            if self.assistant.current is not None:
                raise ComputerFlowError("Ein Auftrag läuft bereits")
            entry = await self.assistant.run(cleaned)
            self._sync_tray()
            return {
                "job_id": entry.job_id,
                "state": str(entry.state),
                "message": entry.message,
                "executed": list(entry.executed),
                "elapsed_seconds": entry.elapsed_seconds,
            }

        if self._standalone_assistant is not None:
            raise ComputerFlowError("Ein Probebefehl läuft bereits")
        if sys.platform != "win32":
            raise ComputerFlowError("Reale Probebefehle erfordern Windows")

        from computerflow.platform.windows import WindowsPlatform

        desktop = WindowsPlatform(self.config.vision)
        managed = ManagedRuntime(
            self.config, lambda msg: self.publish({"type": "log", "text": msg})
        )
        state = await asyncio.to_thread(managed.start) if self.config.runtime.managed else None
        backend = LlamaCppBackend(
            self.config.model,
            api_key=state["api_key"] if state else None,
            runtime_info=managed.public_status() if state else None,
        )
        try:
            runtime = await Job(10).guard(backend.probe())
            if runtime.get("audio_input_reported") is not True:
                raise ComputerFlowError("Modellserver bestätigt die Omni-Eingabe noch nicht")
            assistant = Assistant(
                self.config,
                backend,
                desktop,
                lambda msg: self.publish({"type": "log", "text": msg}),
                store=self.store,
                on_event=self.publish,
            )
            self._standalone_assistant = assistant
            entry = await assistant.run(cleaned)
            return {
                "job_id": entry.job_id,
                "state": str(entry.state),
                "message": entry.message,
                "executed": list(entry.executed),
                "elapsed_seconds": entry.elapsed_seconds,
            }
        finally:
            self._standalone_assistant = None
            await backend.close()
            self._sync_tray()

    async def start_server(self) -> dict:
        if not self.config.runtime.managed:
            raise ComputerFlowError("Bei runtime.managed: false wird der Server extern verwaltet")
        managed = ManagedRuntime(
            self.config, lambda msg: self.publish({"type": "log", "text": msg})
        )
        await asyncio.to_thread(managed.start)
        status = self.get_status()
        self.publish({"type": "status", "status": status})
        return status

    async def stop_server(self) -> dict:
        if not self.config.runtime.managed:
            raise ComputerFlowError("Bei runtime.managed: false wird der Server extern verwaltet")
        managed = ManagedRuntime(
            self.config, lambda msg: self.publish({"type": "log", "text": msg})
        )
        stopped = await asyncio.to_thread(managed.stop)
        status = self.get_status()
        self.publish({"type": "status", "status": status})
        return {"stopped": stopped, "status": status}

    def get_settings(self) -> dict:
        return {
            "config": self.config.model_dump(mode="json"),
            "hardware": hardware_recommendation(self.config),
        }

    def update_settings(self, patch: dict) -> dict:
        if not isinstance(patch, dict):
            raise ComputerFlowError("Ungültiges Einstellungsformat")
        current_data = self.config.model_dump(mode="json")
        merged = _deep_merge(current_data, patch)
        try:
            updated = Config.model_validate(merged)
        except ValidationError as exc:
            fields = ", ".join(".".join(map(str, err["loc"])) for err in exc.errors())
            raise ComputerFlowError(f"Ungültige Einstellung: {fields}") from exc

        restart_fields: list[str] = []
        if (updated.panel.host, updated.panel.port) != (
            self.config.panel.host,
            self.config.panel.port,
        ):
            restart_fields.append("Panel-Adresse/-Port")
        if (
            updated.runtime.acceleration,
            updated.runtime.device,
            updated.runtime.quantization,
            updated.runtime.data_dir,
            updated.model.endpoint,
        ) != (
            self.config.runtime.acceleration,
            self.config.runtime.device,
            self.config.runtime.quantization,
            self.config.runtime.data_dir,
            self.config.model.endpoint,
        ):
            restart_fields.append("Modellserver")
        if self.voice_session is not None and (
            updated.trigger.enabled != self.config.trigger.enabled
            or updated.trigger.key != self.config.trigger.key
            or updated.trigger.mode != self.config.trigger.mode
            or updated.trigger.device != self.config.trigger.device
            or updated.wake.enabled != self.config.wake.enabled
            or updated.wake.speech_stop != self.config.wake.speech_stop
            or updated.wake.model != self.config.wake.model
        ):
            restart_fields.append("Sprach-/Tastatursitzung")

        save_config(updated, self.config_path)
        save_profile(updated, updated.profile)
        self.apply_config(updated)
        return {
            "config": updated.model_dump(mode="json"),
            "restart_required": restart_fields,
            "hardware": hardware_recommendation(updated),
        }

    def get_setup_status(self) -> dict:
        return {
            "installation": inspect_installation(self.config),
            "permissions": check_permissions(self.config),
            "job": self.setup_manager.status(),
            "setup_completed": self.config.panel.setup_completed,
        }

    def list_microphones(self) -> dict:
        try:
            sd = sounddevice()
            devices = input_devices(sd, preferred=True)
            return {
                "available": True,
                "devices": [
                    {"id": d.id, "name": d.name, "hostapi": d.hostapi, "default": d.default}
                    for d in devices
                ],
                "selected": {
                    "device": self.config.trigger.device,
                    "hostapi": self.config.trigger.device_hostapi,
                    "device_selected": self.config.trigger.device_selected,
                },
            }
        except ComputerFlowError as exc:
            return {
                "available": False,
                "error": str(exc),
                "devices": [],
                "selected": {
                    "device": self.config.trigger.device,
                    "hostapi": self.config.trigger.device_hostapi,
                    "device_selected": self.config.trigger.device_selected,
                },
            }

    def select_microphone(self, selection: str) -> dict:
        updated = configure_microphone(
            self.config, self.config_path, selection, output=lambda _: None
        )
        save_profile(updated, updated.profile)
        self.apply_config(updated)
        return self.list_microphones()

    def test_microphone(self) -> dict:
        return measure_microphone_level(self.config)

    def start_setup_install(self) -> dict:
        def _after(cfg: Config, _profile: dict | None) -> None:
            if self.config_path.is_file():
                from computerflow.core.config import load_config

                reloaded = load_config(self.config_path)
                self.apply_config(reloaded)

        return self.setup_manager.start(self.config, self.config_path, on_complete=_after)

    def complete_setup(self) -> dict:
        return self.update_settings({"panel": {"setup_completed": True}})

    def _local_hardware_inventory(self) -> tuple[list[dict] | None, list[dict] | None, int | None]:
        mics_info = self.list_microphones()
        mics = mics_info["devices"] if mics_info["available"] else None
        gpus = hardware_recommendation(self.config)["available_devices"]
        monitors = None
        if sys.platform == "win32":
            try:
                from computerflow.platform.windows import WindowsPlatform

                monitors = len(WindowsPlatform(self.config.vision).ui.screen.monitors())
            except Exception:
                monitors = None
        return mics, gpus, monitors

    def get_profiles(self) -> dict:
        return {
            "active": self.config.profile,
            "profiles": list_profiles(self.config),
        }

    def create_profile(self, name: str) -> dict:
        save_profile(self.config, name)
        return self.get_profiles()

    def activate_profile_named(self, name: str) -> dict:
        mics, gpus, monitors = self._local_hardware_inventory()
        loaded, warnings = activate_profile(
            self.config,
            name,
            self.config_path,
            available_mics=mics,
            available_gpus=gpus,
            monitor_count=monitors,
        )
        self.apply_config(loaded)
        return {
            "active": loaded.profile,
            "warnings": warnings,
            "profiles": list_profiles(loaded),
            "config": loaded.model_dump(mode="json"),
        }

    def delete_profile_named(self, name: str) -> dict:
        deleted = delete_profile(self.config, name)
        return {"deleted": deleted, "profiles": list_profiles(self.config)}

    def export_profile_named(self, name: str | None = None) -> dict:
        return export_profile(self.config, name)

    def preview_profile_import(self, raw_text: str, name: str | None = None) -> dict:
        mics, gpus, monitors = self._local_hardware_inventory()
        report = preview_import(
            raw_text,
            self.config,
            target_name=name,
            available_mics=mics,
            available_gpus=gpus,
            monitor_count=monitors,
        )
        return report.to_dict()

    def commit_profile_import(
        self, raw_text: str, name: str | None = None, *, activate: bool = False
    ) -> dict:
        mics, gpus, monitors = self._local_hardware_inventory()
        report = import_profile(
            raw_text,
            self.config,
            target_name=name,
            activate=activate,
            config_path=self.config_path,
            available_mics=mics,
            available_gpus=gpus,
            monitor_count=monitors,
        )
        if activate:
            self.apply_config(report.config)
        return report.to_dict() | {"profiles": list_profiles(self.config)}

    def get_history(self, limit: int = 50) -> dict:
        return {
            "entries": self.store.list_history(limit),
            "storage": self.store.storage_usage(),
        }

    def clear_history(self) -> dict:
        result = self.store.clear_history()
        self.publish({"type": "history_cleared"})
        return result | {"storage": self.store.storage_usage()}

    def get_snapshots(self) -> dict:
        return {
            "snapshots": self.store.list_snapshots(),
            "storage": self.store.storage_usage(),
        }

    def get_snapshot_image(self, snapshot_id: str) -> bytes:
        return self.store.get_snapshot_image(snapshot_id)

    def clear_snapshots(self) -> dict:
        result = self.store.clear_snapshots()
        self.publish({"type": "snapshots_cleared"})
        return result | {"storage": self.store.storage_usage()}

    def request_quit(self) -> None:
        if self.on_quit:
            self.on_quit()
