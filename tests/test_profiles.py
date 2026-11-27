import json
from pathlib import Path

import pytest

from computerflow.core.config import Config, PathsConfig, models_root, profiles_root
from computerflow.core.errors import ComputerFlowError
from computerflow.core.profiles import (
    activate_profile,
    delete_profile,
    export_profile,
    import_profile,
    list_profiles,
    preview_import,
    save_profile,
)


def _setup_home(monkeypatch, tmp_path: Path) -> Path:
    home = tmp_path / "cf_home"
    home.mkdir()
    monkeypatch.setenv("COMPUTERFLOW_HOME", str(home))
    return home


def test_custom_model_and_profile_dirs_stay_inside_program_root(monkeypatch, tmp_path):
    home = _setup_home(monkeypatch, tmp_path)
    cfg = Config(paths=PathsConfig(model_dir="custom/models", profile_dir="custom/profiles"))
    assert models_root(cfg) == (home / "custom" / "models").resolve()
    assert profiles_root(cfg) == (home / "custom" / "profiles").resolve()


def test_profile_lifecycle_create_list_activate_delete(monkeypatch, tmp_path):
    home = _setup_home(monkeypatch, tmp_path)
    cfg = Config()
    save_profile(
        cfg.model_copy(update={"feedback": cfg.feedback.model_copy(update={"mode": "silent"})}),
        "studio",
    )
    names = [p["name"] for p in list_profiles(cfg)]
    assert "default" in names and "studio" in names

    cfg_path = home / "config.yaml"
    loaded, warnings = activate_profile(cfg, "studio", cfg_path)
    assert loaded.profile == "studio"
    assert loaded.feedback.mode == "silent"
    assert warnings == []
    assert cfg_path.is_file()

    with pytest.raises(ComputerFlowError, match="default"):
        delete_profile(loaded, "default")
    with pytest.raises(ComputerFlowError, match="aktive"):
        delete_profile(loaded, "studio")

    save_profile(loaded, "other")
    assert delete_profile(loaded, "other") is True
    assert delete_profile(loaded, "other") is False


def test_export_strips_secrets_and_speaker_verification(monkeypatch, tmp_path):
    _setup_home(monkeypatch, tmp_path)
    cfg = Config(
        profile="work",
        wake=Config().wake.model_copy(update={"verify_speaker": True}),
    )
    bundle = export_profile(cfg)
    assert bundle["format"] == "computerflow-profile"
    assert bundle["config"]["wake"]["verify_speaker"] is False
    serialized = json.dumps(bundle)
    assert "protected_key" not in serialized
    assert "api_key" not in serialized or "excluded_secrets" in serialized


def test_import_preview_remaps_missing_hardware_and_unsafe_paths(monkeypatch, tmp_path):
    _setup_home(monkeypatch, tmp_path)
    current = Config()
    foreign = {
        "format": "computerflow-profile",
        "schema_version": 1,
        "profile": "other-pc",
        "config": {
            "profile": "other-pc",
            "trigger": {
                "device": "Fremdes Mikrofon",
                "device_hostapi": "Windows WASAPI",
                "device_selected": True,
            },
            "wake": {"verify_speaker": True},
            "runtime": {"acceleration": "vulkan", "device": "Vulkan9"},
            "vision": {"monitor": 3},
        },
    }
    report = preview_import(
        json.dumps(foreign),
        current,
        available_mics=[{"name": "Lokales Mic", "hostapi": "Windows WASAPI"}],
        available_gpus=[{"id": "Vulkan0", "name": "GPU"}],
        monitor_count=1,
    )
    assert report.profile_name == "other-pc"
    assert report.config.trigger.device is None
    assert report.config.trigger.device_selected is False
    assert report.config.runtime.device is None
    assert report.config.runtime.acceleration == "auto"
    assert report.config.vision.monitor is None
    assert report.config.wake.verify_speaker is False
    assert len(report.remappings) == 4
    assert len(report.warnings) == 4


def test_import_rejects_oversized_or_duplicate_yaml(monkeypatch, tmp_path):
    _setup_home(monkeypatch, tmp_path)
    current = Config()
    with pytest.raises(ComputerFlowError, match="64 KiB"):
        preview_import("a" * 70000, current)
    with pytest.raises(ComputerFlowError, match="geparst"):
        preview_import("profile: a\nprofile: b\n", current)


def test_import_commits_and_activates(monkeypatch, tmp_path):
    home = _setup_home(monkeypatch, tmp_path)
    cfg = Config()
    raw = json.dumps({"profile": "imported-one", "feedback": {"mode": "conversational"}})
    report = import_profile(raw, cfg, activate=True, config_path=home / "config.yaml")
    assert report.config.profile == "imported-one"
    assert (profiles_root(cfg) / "imported-one.yaml").is_file()
    assert (home / "config.yaml").is_file()
