"""Guided setup checks, installation progress tracking, and volatile mic level test."""

from __future__ import annotations

import math
import re
import sys
import threading
from array import array
from collections.abc import Callable
from copy import deepcopy
from importlib import import_module
from pathlib import Path

from computerflow.audio.devices import input_settings, selected_input, sounddevice
from computerflow.audio.wake import audio_model_ready, install_audio
from computerflow.core.config import Config, models_root
from computerflow.core.errors import ComputerFlowError
from computerflow.runtime.artifacts import (
    MODEL,
    PROJECTOR,
    SPEAKER_MODEL,
    WAKE_MODEL,
    artifact_status,
    runtime_artifact,
)
from computerflow.runtime.manager import (
    hardware_recommendation,
    install,
    lifecycle_lock,
    read_json,
    runtime_root,
    save_setup,
)


def _importable(module_name: str) -> bool:
    try:
        import_module(module_name)
        return True
    except (ImportError, OSError):
        return False


def check_permissions(config: Config) -> list[dict]:
    checks: list[dict] = []

    try:
        device = selected_input(config.trigger)
        checks.append(
            {
                "id": "microphone",
                "title": "Mikrofon & Aufnahmeformat",
                "status": "ok",
                "detail": f"{device.name} ({device.hostapi}), 16 kHz mono bereit.",
                "remediation": None,
            }
        )
    except ComputerFlowError as exc:
        checks.append(
            {
                "id": "microphone",
                "title": "Mikrofon & Aufnahmeformat",
                "status": "error",
                "detail": str(exc),
                "remediation": (
                    "Mikrofon in Schritt 2 auswählen oder in den Windows-Datenschutzeinstellungen "
                    "den Mikrofonzugriff für Desktop-Apps freigeben."
                ),
            }
        )

    if _importable("pynput"):
        checks.append(
            {
                "id": "trigger",
                "title": "Tastatur-/Maus-Trigger & Not-Aus",
                "status": "ok",
                "detail": (
                    f"PTT: {config.trigger.key} ({config.trigger.mode}), "
                    f"Not-Aus: {config.execution.emergency_hotkey}."
                ),
                "remediation": None,
            }
        )
    else:
        checks.append(
            {
                "id": "trigger",
                "title": "Tastatur-/Maus-Trigger & Not-Aus",
                "status": "error",
                "detail": "pynput ist nicht installiert.",
                "remediation": "Abhängigkeiten mit `uv sync --extra desktop` installieren.",
            }
        )

    if sys.platform != "win32":
        checks.append(
            {
                "id": "desktop",
                "title": "Windows-Desktopbedienung",
                "status": "warning",
                "detail": f"Aktuelles System ({sys.platform}) ist kein Windows.",
                "remediation": "Reale Desktopaktionen erfordern Windows x64.",
            }
        )
    else:
        missing_desktop = [
            pkg
            for pkg, mod in (
                ("pillow", "PIL"),
                ("pycaw", "pycaw.pycaw"),
                ("winrt", "winrt.windows.media.control"),
            )
            if not _importable(mod)
        ]
        if missing_desktop:
            checks.append(
                {
                    "id": "desktop",
                    "title": "Windows-Desktopbedienung",
                    "status": "error",
                    "detail": f"Fehlende Pakete: {', '.join(missing_desktop)}.",
                    "remediation": "Desktop-Extras mit `uv sync --extra desktop` installieren.",
                }
            )
        else:
            checks.append(
                {
                    "id": "desktop",
                    "title": "Windows-Desktopbedienung",
                    "status": "ok",
                    "detail": "UI Automation, Core Audio, SMTC und Bildschirmaufnahme verfügbar.",
                    "remediation": None,
                }
            )

    if config.wake.enabled or config.wake.speech_stop:
        has_vosk = _importable("vosk")
        has_model = audio_model_ready(config)
        if has_vosk and has_model:
            checks.append(
                {
                    "id": "voice_model",
                    "title": "Lokales Wake-/Stopp-Modell",
                    "status": "ok",
                    "detail": "Vosk und deutsches Sprachmodell sind eingerichtet.",
                    "remediation": None,
                }
            )
        else:
            checks.append(
                {
                    "id": "voice_model",
                    "title": "Lokales Wake-/Stopp-Modell",
                    "status": "warning",
                    "detail": (
                        "Vosk-Paket fehlt." if not has_vosk else "Deutsches Vosk-Modell fehlt noch."
                    ),
                    "remediation": "Schritt 3 (Laufzeit & Modelle einrichten) ausführen.",
                }
            )
    else:
        checks.append(
            {
                "id": "voice_model",
                "title": "Lokales Wake-/Stopp-Modell",
                "status": "ok",
                "detail": "Wake Word und Sprachstopp sind deaktiviert.",
                "remediation": None,
            }
        )

    if config.runtime.managed:
        model_dir = models_root(config)
        model_ok = artifact_status(MODEL, model_dir)["verified"]
        proj_ok = artifact_status(PROJECTOR, model_dir)["verified"]
        prof_ok = (runtime_root(config) / "installation.json").is_file()
        if model_ok and proj_ok and prof_ok:
            checks.append(
                {
                    "id": "runtime_models",
                    "title": "Verwalteter Modellserver & Gewichte",
                    "status": "ok",
                    "detail": "llama.cpp, LFM3-Omni-2B und Projektor sind SHA-256-geprüft.",
                    "remediation": None,
                }
            )
        else:
            checks.append(
                {
                    "id": "runtime_models",
                    "title": "Verwalteter Modellserver & Gewichte",
                    "status": "warning",
                    "detail": (
                        "Lokale Laufzeit oder Modellgewichte sind noch nicht vollständig "
                        "eingerichtet."
                    ),
                    "remediation": (
                        "Schritt 3 (Einrichtung starten) herunterladen und prüfen lassen."
                    ),
                }
            )
    else:
        checks.append(
            {
                "id": "runtime_models",
                "title": "Externer Modellserver",
                "status": "ok",
                "detail": f"Eigenverwalteter Endpunkt: {config.model.endpoint}.",
                "remediation": None,
            }
        )

    return checks


def inspect_installation(config: Config) -> dict:
    root = runtime_root(config)
    model_dir = models_root(config)
    download_dir = root / "downloads"
    profile_path = root / "installation.json"
    installed_profile = None
    if profile_path.is_file():
        try:
            installed_profile = read_json(profile_path)
        except ComputerFlowError:
            installed_profile = None

    artifacts = [
        artifact_status(MODEL, model_dir) | {"role": "Modell (GGUF)"},
        artifact_status(PROJECTOR, model_dir) | {"role": "Audio-/Vision-Projektor"},
        artifact_status(runtime_artifact("vulkan"), download_dir) | {"role": "llama.cpp (Vulkan)"},
        artifact_status(runtime_artifact("cpu"), download_dir) | {"role": "llama.cpp (CPU)"},
    ]
    if config.wake.enabled or config.wake.speech_stop:
        artifacts.append(
            artifact_status(WAKE_MODEL, download_dir)
            | {"role": "Wake-/Stopp-Modell (Vosk)", "verified": audio_model_ready(config)}
        )
    if config.wake.verify_speaker:
        artifacts.append(
            artifact_status(SPEAKER_MODEL, download_dir)
            | {
                "role": "Sprecherprüfung (Vosk)",
                "verified": audio_model_ready(config, speaker=True),
            }
        )

    return {
        "runtime_root": str(root),
        "model_dir": str(model_dir),
        "installed_profile_present": installed_profile is not None,
        "installed_profile": installed_profile,
        "artifacts": artifacts,
        "all_ready": installed_profile is not None and all(item["verified"] for item in artifacts),
        "hardware": hardware_recommendation(config),
    }


def measure_microphone_level(config: Config, duration_ms: int = 400, sd=None) -> dict:
    sd = sd or sounddevice()
    device, kwargs = input_settings(config.trigger, sd)
    frames = max(1, min(15, round(duration_ms / 100)))
    blocksize = max(160, config.trigger.sample_rate // 10)
    peak = 0
    rms_values: list[int] = []
    try:
        with sd.InputStream(blocksize=blocksize, **kwargs) as stream:
            for _ in range(frames):
                data, _ = stream.read(blocksize)
                raw = bytes(data)
                samples = array("h", raw)
                if not samples:
                    continue
                block_peak = max(abs(sample) for sample in samples)
                peak = max(peak, block_peak)
                rms = math.isqrt(sum(sample * sample for sample in samples) // len(samples))
                rms_values.append(rms)
    except Exception as exc:
        raise ComputerFlowError("Mikrofonpegel konnte nicht gemessen werden") from exc

    avg_rms = sum(rms_values) // len(rms_values) if rms_values else 0
    rms_percent = min(100, round(avg_rms / 32767 * 100))
    peak_percent = min(100, round(peak / 32767 * 100))
    return {
        "device": device.name,
        "hostapi": device.hostapi,
        "rms_percent": rms_percent,
        "peak_percent": peak_percent,
        "signal_detected": peak_percent >= 2,
    }


_PERCENT_RE = re.compile(r"^(.+?):\s*(\d+)\s*%$")


class SetupJobManager:
    """Runs guided runtime/model setup in a background thread and reports progress."""

    def __init__(self, on_progress: Callable[[dict], None] | None = None):
        self._lock = threading.Lock()
        self._on_progress = on_progress
        self._state: dict = {
            "status": "idle",
            "stage": None,
            "artifact": None,
            "percent": 0,
            "reused_existing": [],
            "messages": [],
            "error": None,
            "profile": None,
        }

    def status(self) -> dict:
        with self._lock:
            return deepcopy(self._state)

    def _emit(self) -> None:
        if self._on_progress:
            self._on_progress(self.status())

    def _record_message(self, message: str) -> None:
        with self._lock:
            messages = self._state["messages"]
            if len(messages) >= 80:
                del messages[:20]
            messages.append(message)
            if message.startswith("Geprüft: "):
                name = message.removeprefix("Geprüft: ").strip()
                if name not in self._state["reused_existing"]:
                    self._state["reused_existing"].append(name)
                self._state["artifact"] = name
                self._state["percent"] = 100
            elif message.startswith("Download "):
                self._state["artifact"] = message.removeprefix("Download ").split(":")[0].strip()
                self._state["percent"] = 0
            elif message.startswith("SHA-256 bestätigt: "):
                self._state["artifact"] = message.removeprefix("SHA-256 bestätigt: ").strip()
                self._state["percent"] = 100
            else:
                match = _PERCENT_RE.match(message)
                if match:
                    self._state["artifact"] = match.group(1).strip()
                    self._state["percent"] = int(match.group(2))
        self._emit()

    def start(
        self,
        config: Config,
        config_path: Path | None,
        *,
        on_complete: Callable[[Config, dict | None], None] | None = None,
    ) -> dict:
        with self._lock:
            if self._state["status"] == "running":
                raise ComputerFlowError("Einrichtung läuft bereits")
            self._state = {
                "status": "running",
                "stage": "audio",
                "artifact": None,
                "percent": 0,
                "reused_existing": [],
                "messages": [],
                "error": None,
                "profile": None,
            }
        self._emit()

        def worker() -> None:
            try:
                install_audio(config, self._record_message)
                profile = None
                if config.runtime.managed:
                    with self._lock:
                        self._state["stage"] = "runtime"
                    self._emit()
                    with lifecycle_lock(runtime_root(config)):
                        profile = install(config, self._record_message)
                        save_setup(config, profile, config_path)
                if on_complete:
                    on_complete(config, profile)
                with self._lock:
                    self._state["status"] = "completed"
                    self._state["stage"] = "done"
                    self._state["percent"] = 100
                    self._state["profile"] = profile
            except ComputerFlowError as exc:
                with self._lock:
                    self._state["status"] = "failed"
                    self._state["error"] = str(exc)
            except Exception:
                with self._lock:
                    self._state["status"] = "failed"
                    self._state["error"] = "Einrichtung unerwartet fehlgeschlagen"
            self._emit()

        thread = threading.Thread(target=worker, daemon=True, name="computerflow-setup")
        thread.start()
        return self.status()
