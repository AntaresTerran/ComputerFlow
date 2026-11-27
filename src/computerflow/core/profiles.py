"""Named device profiles and safe export/import with hardware & path remapping."""

from __future__ import annotations

import re
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import yaml
from pydantic import ValidationError

from computerflow.core.config import (
    Config,
    ConfigLoader,
    default_config_path,
    load_config,
    profiles_root,
    program_root,
    save_config,
)
from computerflow.core.errors import ComputerFlowError

PROFILE_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,47}$")


@dataclass(frozen=True)
class ImportReport:
    profile_name: str
    config: Config
    remappings: tuple[str, ...]
    warnings: tuple[str, ...]

    def to_dict(self) -> dict:
        return {
            "profile_name": self.profile_name,
            "config": self.config.model_dump(mode="json"),
            "remappings": list(self.remappings),
            "warnings": list(self.warnings),
        }


def validate_profile_name(name: str) -> str:
    cleaned = name.strip()
    if not PROFILE_NAME_RE.fullmatch(cleaned):
        raise ComputerFlowError(
            "Profilname darf nur Buchstaben, Ziffern, - und _ enthalten (max. 48 Zeichen)"
        )
    return cleaned


def profile_file(config: Config, name: str) -> Path:
    valid = validate_profile_name(name)
    return profiles_root(config) / f"{valid}.yaml"


def list_profiles(config: Config) -> list[dict]:
    root = profiles_root(config)
    names = {"default"}
    if root.is_dir():
        for item in sorted(root.glob("*.yaml")):
            if PROFILE_NAME_RE.fullmatch(item.stem):
                names.add(item.stem)
    names.add(config.profile)
    ordered = ["default", *sorted(n for n in names if n != "default")]
    return [
        {
            "name": name,
            "active": name == config.profile,
            "exists_on_disk": (root / f"{name}.yaml").is_file(),
        }
        for name in ordered
    ]


def save_profile(config: Config, name: str, active_config_path: Path | None = None) -> Path:
    valid = validate_profile_name(name)
    updated = config.model_copy(update={"profile": valid})
    target = profile_file(updated, valid)
    saved = save_config(updated, target)
    if active_config_path is not None and config.profile == valid:
        save_config(updated, active_config_path)
    return saved


def load_profile(config: Config, name: str) -> Config:
    valid = validate_profile_name(name)
    target = profile_file(config, valid)
    if not target.is_file():
        if valid == "default":
            return config.model_copy(update={"profile": "default"})
        raise ComputerFlowError(f"Geräteprofil nicht gefunden: {valid}")
    loaded = load_config(target)
    return loaded.model_copy(update={"profile": valid})


def _compatibility_check(
    data: dict,
    current: Config,
    *,
    available_mics: list[dict] | None = None,
    available_gpus: list[dict] | None = None,
    monitor_count: int | None = None,
    remap: bool,
) -> tuple[list[str], list[str]]:
    remappings: list[str] = []
    warnings: list[str] = []

    trigger = data.get("trigger")
    if (
        isinstance(trigger, dict)
        and trigger.get("device") is not None
        and available_mics is not None
    ):
        dev_name = str(trigger["device"]).casefold()
        hostapi = (trigger.get("device_hostapi") or "").casefold()
        matched = any(
            str(m.get("name", "")).casefold() == dev_name
            and (not hostapi or str(m.get("hostapi", "")).casefold() == hostapi)
            for m in available_mics
        )
        if not matched:
            if remap:
                trigger["device"] = None
                trigger["device_hostapi"] = None
                trigger["device_selected"] = False
                remappings.append("trigger.device -> Standardmikrofon (Neuauswahl nötig)")
            warnings.append(
                f"Gespeichertes Mikrofon „{data['trigger'].get('device')}“ "
                "ist auf diesem Gerät nicht vorhanden."
            )

    runtime = data.get("runtime")
    if isinstance(runtime, dict) and runtime.get("device") and available_gpus is not None:
        gpu_ids = {g.get("id") for g in available_gpus}
        if runtime["device"] not in gpu_ids:
            old_gpu = runtime["device"]
            if remap:
                runtime["device"] = None
                runtime["acceleration"] = "auto"
                remappings.append(f"runtime.device ({old_gpu}) -> auto")
            warnings.append(f"Vulkan-Gerät „{old_gpu}“ wurde lokal nicht gefunden.")

    root = program_root()
    if isinstance(runtime, dict) and runtime.get("data_dir"):
        candidate = Path(str(runtime["data_dir"]))
        resolved = (root / candidate).resolve()
        if candidate.is_absolute() or not resolved.is_relative_to(root):
            if remap:
                runtime["data_dir"] = None
                remappings.append("runtime.data_dir -> .computerflow")
            warnings.append("Externer data_dir-Pfad wurde auf den Programmordner zurückgesetzt.")

    paths = data.get("paths")
    if isinstance(paths, dict):
        for field in ("model_dir", "profile_dir"):
            value = paths.get(field)
            if not value:
                continue
            candidate = Path(str(value))
            if (
                candidate.is_absolute()
                or candidate.drive
                or not (root / candidate).resolve().is_relative_to(root)
            ):
                if remap:
                    paths[field] = None
                    remappings.append(f"paths.{field} -> Standardordner")
                warnings.append(f"Unzulässiger Pfad paths.{field} wurde zurückgesetzt.")

    wake = data.get("wake")
    if isinstance(wake, dict):
        if wake.get("model"):
            candidate = Path(str(wake["model"]))
            if (
                candidate.is_absolute()
                or candidate.drive
                or not (root / candidate).resolve().is_relative_to(root)
            ):
                if remap:
                    wake["model"] = None
                    remappings.append("wake.model -> Standardmodell")
                warnings.append("Externer wake.model-Pfad wurde zurückgesetzt.")
        if wake.get("verify_speaker") and not (profiles_root(current) / "speaker.tmp").is_file():
            if remap:
                wake["verify_speaker"] = False
                remappings.append("wake.verify_speaker -> false (Stimmprofil fehlt)")
            warnings.append(
                "Stimmprüfung war aktiv, wurde aber ohne lokales Stimmprofil deaktiviert."
            )

    vision = data.get("vision")
    if (
        isinstance(vision, dict)
        and vision.get("monitor") is not None
        and monitor_count is not None
        and int(vision["monitor"]) > monitor_count
    ):
        old_mon = vision["monitor"]
        if remap:
            vision["monitor"] = None
            remappings.append(f"vision.monitor ({old_mon}) -> automatisch")
        warnings.append(f"Monitor {old_mon} ist auf diesem Gerät nicht angeschlossen.")

    return remappings, warnings


def activate_profile(
    current: Config,
    name: str,
    config_path: Path | None = None,
    *,
    available_mics: list[dict] | None = None,
    available_gpus: list[dict] | None = None,
    monitor_count: int | None = None,
) -> tuple[Config, list[str]]:
    loaded = load_profile(current, name)
    data = loaded.model_dump(mode="json")
    _, warnings = _compatibility_check(
        data,
        current,
        available_mics=available_mics,
        available_gpus=available_gpus,
        monitor_count=monitor_count,
        remap=False,
    )
    save_config(loaded, config_path or default_config_path())
    return loaded, warnings


def delete_profile(config: Config, name: str) -> bool:
    valid = validate_profile_name(name)
    if valid == "default":
        raise ComputerFlowError("Das Standardprofil „default“ kann nicht gelöscht werden")
    if valid == config.profile:
        raise ComputerFlowError("Das aktuell aktive Geräteprofil kann nicht gelöscht werden")
    target = profile_file(config, valid)
    if not target.is_file():
        return False
    target.unlink()
    return True


def export_profile(config: Config, name: str | None = None) -> dict:
    target = load_profile(config, name) if name and name != config.profile else config
    data = deepcopy(target.model_dump(mode="json"))
    # Never export DPAPI secrets, server keys, or local speaker embeddings.
    data["wake"]["verify_speaker"] = False
    return {
        "format": "computerflow-profile",
        "schema_version": 1,
        "profile": target.profile,
        "exported_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "excluded_secrets": ["api_keys", "speaker_profile", "server_state"],
        "config": data,
    }


def preview_import(
    raw_text: str,
    current: Config,
    *,
    target_name: str | None = None,
    available_mics: list[dict] | None = None,
    available_gpus: list[dict] | None = None,
    monitor_count: int | None = None,
) -> ImportReport:
    if len(raw_text.encode("utf-8")) > 65536:
        raise ComputerFlowError("Importdatei ist größer als 64 KiB")
    try:
        parsed = yaml.load(raw_text, Loader=ConfigLoader)
    except yaml.YAMLError as exc:
        raise ComputerFlowError("Profildatei konnte nicht sicher geparst werden") from exc
    if not isinstance(parsed, dict):
        raise ComputerFlowError("Profildatei enthält kein gültiges Konfigurationsobjekt")
    if parsed.get("format") == "computerflow-profile":
        raw_config = parsed.get("config")
        suggested_name = parsed.get("profile")
    else:
        raw_config = parsed
        suggested_name = parsed.get("profile")
    if not isinstance(raw_config, dict):
        raise ComputerFlowError("Profildatei enthält keinen gültigen config-Bereich")

    data = deepcopy(raw_config)
    chosen_name = validate_profile_name(
        target_name if target_name else str(suggested_name or "imported")
    )
    data["profile"] = chosen_name

    remappings, warnings = _compatibility_check(
        data,
        current,
        available_mics=available_mics,
        available_gpus=available_gpus,
        monitor_count=monitor_count,
        remap=True,
    )
    try:
        validated = Config.model_validate(data)
    except ValidationError as exc:
        fields = ", ".join(".".join(map(str, err["loc"])) for err in exc.errors())
        raise ComputerFlowError(f"Ungültiges Profil: {fields}") from exc

    return ImportReport(
        profile_name=chosen_name,
        config=validated,
        remappings=tuple(remappings),
        warnings=tuple(warnings),
    )


def import_profile(
    raw_text: str,
    current: Config,
    *,
    target_name: str | None = None,
    activate: bool = False,
    config_path: Path | None = None,
    available_mics: list[dict] | None = None,
    available_gpus: list[dict] | None = None,
    monitor_count: int | None = None,
) -> ImportReport:
    report = preview_import(
        raw_text,
        current,
        target_name=target_name,
        available_mics=available_mics,
        available_gpus=available_gpus,
        monitor_count=monitor_count,
    )
    save_profile(report.config, report.profile_name)
    if activate:
        save_config(report.config, config_path or default_config_path())
    return report
