import json

from computerflow import cli
from computerflow.audio.session import VoiceSession
from computerflow.core.config import Config
from computerflow.panel.tray import TraySnapshot, build_tray_menu


def test_tray_menu_reflects_state_and_confirmation():
    idle = TraySnapshot(
        version="0.0.4",
        state_label="Bereit",
        paused=False,
        practice_mode=False,
        has_confirmation=False,
        panel_url="http://127.0.0.1:47832",
    )
    items = {item["id"]: item for item in build_tray_menu(idle) if "id" in item}
    assert items["confirm"]["enabled"] is False
    assert items["toggle_pause"]["label"] == "Aufnahme pausieren"
    assert items["toggle_practice"]["checked"] is False

    waiting = TraySnapshot(
        version="0.0.4",
        state_label="Rückfrage/Freigabe",
        paused=True,
        practice_mode=True,
        has_confirmation=True,
        panel_url="http://127.0.0.1:47832",
    )
    items2 = {item["id"]: item for item in build_tray_menu(waiting) if "id" in item}
    assert items2["confirm"]["enabled"] is True
    assert items2["toggle_pause"]["label"] == "Aufnahme fortsetzen"
    assert items2["toggle_pause"]["checked"] is True
    assert items2["toggle_practice"]["checked"] is True


async def test_voice_session_pause_blocks_new_recordings(monkeypatch):
    class DummyAssistant:
        confirmation_started = 0.0
        pending_confirmation = None

        def capture_at(self, stage, job):
            pass

        def cancel(self):
            pass

    monkeypatch.setattr(
        "computerflow.audio.session.KeyboardTrigger",
        lambda *a, **kw: type(
            "T",
            (),
            {
                "recording_finished": lambda self: None,
                "open": lambda self: None,
                "close": lambda self: None,
            },
        )(),
    )
    monkeypatch.setattr(
        "computerflow.audio.session.Recorder",
        lambda *a, **kw: type(
            "R",
            (),
            {
                "begin": lambda *a, **kw: (_ for _ in ()).throw(
                    AssertionError("should not record while paused")
                ),
                "discard": lambda self: None,
                "close": lambda self: None,
            },
        )(),
    )

    session = VoiceSession(Config(), DummyAssistant(), lambda _: None)
    session.set_paused(True)
    session.start()  # Must return early without calling Recorder.begin
    assert session.recording is None
    assert session.paused is True


def test_cli_profile_and_privacy_commands(monkeypatch, tmp_path, capsys):
    home = tmp_path / "cf"
    home.mkdir()
    monkeypatch.setenv("COMPUTERFLOW_HOME", str(home))
    cfg_file = home / "config.yaml"

    assert cli.main(["--config", str(cfg_file), "profile", "create", "gaming"]) == 0
    capsys.readouterr()

    assert cli.main(["--config", str(cfg_file), "profile", "list"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert any(p["name"] == "gaming" for p in listed)

    export_file = home / "gaming.json"
    assert (
        cli.main(
            ["--config", str(cfg_file), "profile", "export", "gaming", "--out", str(export_file)]
        )
        == 0
    )
    capsys.readouterr()
    assert export_file.is_file()

    assert cli.main(["--config", str(cfg_file), "privacy", "status"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["persistent_history_enabled"] is False
    assert status["debug_snapshots_enabled"] is False


async def test_voice_session_fires_on_ready_when_opened(monkeypatch):
    class DummyAssistant:
        confirmation_started = 0.0
        pending_confirmation = None

        def capture_at(self, stage, job):
            pass

        def cancel(self):
            pass

    monkeypatch.setattr(
        "computerflow.audio.session.KeyboardTrigger",
        lambda *a, **kw: type(
            "T",
            (),
            {
                "recording_finished": lambda self: None,
                "open": lambda self: None,
                "close": lambda self: None,
            },
        )(),
    )
    monkeypatch.setattr(
        "computerflow.audio.session.Recorder",
        lambda *a, **kw: type(
            "R",
            (),
            {
                "device_name": "TestMic",
                "open": lambda self: None,
                "discard": lambda self: None,
                "close": lambda self: None,
            },
        )(),
    )

    ready_calls = []
    cfg = Config(wake=Config().wake.model_copy(update={"enabled": False, "speech_stop": False}))
    session = VoiceSession(
        cfg, DummyAssistant(), lambda _: None, on_ready=lambda: ready_calls.append(True)
    )
    task = __import__("asyncio").create_task(session.run())
    for _ in range(30):
        if session.ready:
            break
        await __import__("asyncio").sleep(0.01)
    assert session.ready is True
    assert ready_calls == [True]
    task.cancel()
    await __import__("asyncio").gather(task, return_exceptions=True)
    assert session.ready is False
