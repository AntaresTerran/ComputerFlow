import argparse
import asyncio
import importlib.metadata
import json
import os
import platform
import sys
import tempfile
import unicodedata
from dataclasses import asdict
from pathlib import Path

from computerflow import __version__
from computerflow.app import Assistant
from computerflow.audio.devices import selected_input
from computerflow.audio.selection import configure_microphone
from computerflow.audio.session import VoiceSession
from computerflow.audio.speaker import manage_speaker, profile_path
from computerflow.audio.trigger import KeyboardTrigger
from computerflow.audio.wake import audio_model_ready, install_audio
from computerflow.brain.llama_cpp import LlamaCppBackend
from computerflow.core.config import Config, load_config, models_root, profiles_root, program_root
from computerflow.core.errors import ComputerFlowError
from computerflow.core.jobs import Job, State
from computerflow.core.profiles import (
    activate_profile,
    delete_profile,
    export_profile,
    import_profile,
    list_profiles,
    save_profile,
)
from computerflow.core.storage import SessionStore
from computerflow.panel.controller import PanelController
from computerflow.panel.server import PanelServer
from computerflow.panel.tray import TraySnapshot, create_tray
from computerflow.runtime.manager import (
    ManagedRuntime,
    hardware_recommendation,
    install,
    lifecycle_lock,
    runtime_root,
    save_setup,
)


def console(message: str) -> None:
    # Window titles and model text cannot inject terminal control sequences.
    safe = "".join(c if unicodedata.category(c)[0] != "C" else " " for c in message)
    print(safe, flush=True)


def run_cli(coroutine):
    if sys.platform != "win32":
        return asyncio.run(coroutine)
    # The CLI uses sockets and worker threads. The selector avoids the Windows
    # proactor's shutdown callback, which can raise after a TCP reset on cleanup.
    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
        return runner.run(coroutine)


def desktop_platform(config: Config):
    from computerflow.platform.windows import WindowsPlatform

    return WindowsPlatform(config.vision)


def package_versions() -> dict:
    result = {"computerflow": __version__, "python": platform.python_version(), "os": sys.platform}
    for package in ("httpx", "pydantic", "sounddevice", "pynput", "pycaw", "vosk", "winrt-runtime"):
        try:
            result[package] = importlib.metadata.version(package)
        except importlib.metadata.PackageNotFoundError:
            result[package] = "nicht installiert"
    return result


async def diagnose(config: Config, offline: bool) -> int:
    report = {"versions": package_versions(), "desktop": "nur Windows implementiert"}
    okay = sys.platform == "win32"
    report["data_directory"] = str(runtime_root(config))
    report["profile"] = config.profile
    report["paths"] = {
        "models": str(models_root(config)),
        "profiles": str(profiles_root(config)),
    }
    report["panel"] = {
        "enabled": config.panel.enabled,
        "endpoint": f"http://{config.panel.host}:{config.panel.port}",
        "tray": config.panel.tray,
        "setup_completed": config.panel.setup_completed,
    }
    report["hardware"] = hardware_recommendation(config)
    report["privacy"] = SessionStore(config).storage_usage()
    needs_voice = config.wake.enabled or config.wake.speech_stop
    installed = needs_voice and audio_model_ready(config)
    report["voice"] = {
        "ptt": config.trigger.key if config.trigger.enabled else False,
        "wake_word": "Computer" if config.wake.enabled else False,
        "speech_stop": config.wake.speech_stop,
        "local_model_installed": installed,
        "speaker_verifier": config.wake.verify_speaker,
        "speaker_profile_present": profile_path(config).is_file(),
        "feedback": config.feedback.mode,
    }
    if needs_voice and (not installed or report["versions"]["vosk"] == "nicht installiert"):
        okay = False
    if config.wake.verify_speaker and not profile_path(config).is_file():
        okay = False
    if report["versions"]["pynput"] == "nicht installiert":
        report["trigger"] = "Tastaturhook fehlt; Desktop-Extra installieren"
        okay = False
    else:
        report["trigger"] = "pynput installiert; Hook wird erst bei listen/command geöffnet"
    if sys.platform == "win32":
        desktop = desktop_platform(config)
        context = await desktop.snapshot()
        report["desktop"] = {
            "windows_available": bool(context.windows),
            "volume_available": context.volume is not None,
            "media_sessions_available": len(context.media_sessions),
            "app_volume_sessions": len(context.audio_sessions),
            "monitors": len(desktop.ui.screen.monitors()),
            "capture": config.vision.timing if config.vision.enabled else False,
            "unavailable": context.unavailable,
        }
    try:
        device = selected_input(config.trigger)
        report["microphone"] = {
            "name": device.name,
            "hostapi": device.hostapi,
            "status": "16 kHz mono int16 unterstützt; keine Aufnahme durchgeführt",
        }
    except Exception:
        report["microphone"] = "nicht bereit; devices und Windows-Mikrofonfreigabe prüfen"
        okay = False
    if not offline:
        backend = None
        try:
            managed = ManagedRuntime(config)
            state = managed.connection() if config.runtime.managed else None
            backend = LlamaCppBackend(
                config.model,
                api_key=state["api_key"] if state else None,
                runtime_info=managed.public_status() if state else None,
            )
            report["inference"] = await Job(10).guard(backend.probe())
            if report["inference"]["audio_input_reported"] is not True:
                okay = False
        except ComputerFlowError as exc:
            report["inference"] = str(exc)
            okay = False
        finally:
            if backend is not None:
                await backend.close()
    else:
        report["inference"] = "nicht geprüft (--offline)"
    print(json.dumps(report, indent=2, ensure_ascii=True))
    return 0 if okay else 1


def _tray_controller_for(controller: PanelController, server: PanelServer, *, enabled: bool, loop):
    def snapshot() -> TraySnapshot:
        s = controller.get_status()
        return TraySnapshot(
            version=s["version"],
            state_label=s["state_label"],
            paused=s["paused"],
            practice_mode=s["practice_mode"],
            has_confirmation=s["pending_confirmation"] is not None,
            panel_url=server.url,
        )

    def handle_action(action_id: str) -> None:
        if action_id == "open_panel":
            server.open_in_browser()
        elif action_id == "open_setup":
            server.open_in_browser(view="setup")
        elif action_id == "toggle_pause":
            controller.set_paused(not controller.get_status()["paused"])
        elif action_id == "toggle_practice":
            controller.toggle_practice_mode()
        elif action_id == "confirm":
            try:
                controller.confirm_pending()
            except ComputerFlowError as exc:
                console(f"Freigabe: {exc}")
        elif action_id == "cancel":
            controller.cancel_current()
        elif action_id == "quit":
            controller.request_quit()

    return create_tray(snapshot, handle_action, enabled=enabled, loop=loop)


async def run_panel(config: Config, args: argparse.Namespace) -> int:
    panel_cfg = config.panel
    if getattr(args, "host", None):
        panel_cfg = panel_cfg.model_copy(update={"host": args.host})
    if getattr(args, "port", None):
        panel_cfg = panel_cfg.model_copy(update={"port": args.port})
    if panel_cfg is not config.panel:
        config = config.model_copy(update={"panel": panel_cfg})

    loop = asyncio.get_running_loop()
    stop_event = asyncio.Event()
    store = SessionStore(config)
    voice_lock = asyncio.Lock()
    voice_state: dict = {"task": None, "backend": None}

    async def stop_voice() -> None:
        async with voice_lock:
            task = voice_state["task"]
            backend = voice_state["backend"]
            voice_state["task"] = None
            voice_state["backend"] = None
            controller.voice_session = None
            controller.assistant = None
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            if backend is not None:
                await backend.close()

    async def start_voice() -> None:
        async with voice_lock:
            if voice_state["task"] is not None and not voice_state["task"].done():
                return
            current_cfg = controller.config
            await asyncio.to_thread(install_audio, current_cfg, console)
            desktop = desktop_platform(current_cfg)
            managed = ManagedRuntime(current_cfg, console)
            state = await asyncio.to_thread(managed.start) if current_cfg.runtime.managed else None
            assistant = None
            backend = LlamaCppBackend(
                current_cfg.model,
                api_key=state["api_key"] if state else None,
                runtime_info=managed.public_status() if state else None,
                on_transcript=lambda text: (
                    console(f"Erkannt: {text}"),
                    assistant.note_transcript(text) if assistant is not None else None,
                ),
            )
            ready_event = asyncio.Event()
            try:
                runtime = await Job(10).guard(backend.probe())
                if runtime.get("audio_input_reported") is not True:
                    raise ComputerFlowError(
                        "Server bestätigt keine Audioeingabe. Omni-Modell/Projektor und "
                        "llama.cpp prüfen."
                    )
                assistant = Assistant(
                    current_cfg,
                    backend,
                    desktop,
                    console,
                    store=store,
                    on_event=controller.publish,
                )
                session = VoiceSession(
                    current_cfg,
                    assistant,
                    console,
                    on_ready=lambda: (
                        ready_event.set(),
                        controller._sync_tray(),
                        controller.publish({"type": "status", "status": controller.get_status()}),
                    ),
                )
                controller.assistant = assistant
                controller.voice_session = session
                task = asyncio.create_task(session.run())
                voice_state["task"] = task
                voice_state["backend"] = backend

                def _cleanup_done(done_task: asyncio.Task) -> None:
                    if voice_state["task"] is done_task:
                        voice_state["task"] = None
                        voice_state["backend"] = None
                        controller.voice_session = None
                        controller.assistant = None
                        loop.create_task(backend.close())
                        controller._sync_tray()
                        controller.publish({"type": "status", "status": controller.get_status()})

                task.add_done_callback(_cleanup_done)
                ready_task = asyncio.create_task(ready_event.wait())
                done, pending = await asyncio.wait(
                    {task, ready_task}, return_when=asyncio.FIRST_COMPLETED
                )
                for p in pending:
                    if p is ready_task:
                        p.cancel()
                if task in done:
                    await task
            except Exception:
                controller.voice_session = None
                controller.assistant = None
                voice_state["task"] = None
                voice_state["backend"] = None
                await backend.close()
                raise

    controller = PanelController(
        config,
        args.config,
        store,
        on_quit=stop_event.set,
        start_voice_fn=start_voice,
        stop_voice_fn=stop_voice,
    )
    server = PanelServer(controller)
    url = await server.start()
    tray = _tray_controller_for(
        controller, server, enabled=config.panel.tray and not args.no_tray, loop=loop
    )
    controller.attach_tray(tray)
    tray.start()
    console(f"Web-Panel bereit: {url}")
    console(f"Kopplungscode: {server.auth.pairing_code}")
    if args.open or config.panel.open_browser:
        server.open_in_browser(view=None if config.panel.setup_completed else "setup")
    try:
        await stop_event.wait()
        return 0
    finally:
        await stop_voice()
        tray.close()
        await server.close()


async def run_assistant(config: Config, args: argparse.Namespace) -> int:
    desktop = desktop_platform(config)
    managed = ManagedRuntime(config, console)
    state = await asyncio.to_thread(managed.start) if config.runtime.managed else None
    store = SessionStore(config)
    assistant = None
    backend = LlamaCppBackend(
        config.model,
        api_key=state["api_key"] if state else None,
        runtime_info=managed.public_status() if state else None,
        on_transcript=lambda text: (
            console(f"Erkannt: {text}"),
            assistant.note_transcript(text) if assistant is not None else None,
        ),
    )
    trigger = None
    panel_server = None
    tray = None
    try:
        runtime = await Job(10).guard(backend.probe())
        console("ComputerFlow " + __version__ + " | " + json.dumps(runtime, ensure_ascii=True))
        assistant = Assistant(config, backend, desktop, console, store=store)
        if args.action == "listen":
            if runtime["audio_input_reported"] is not True:
                raise ComputerFlowError(
                    "Server bestätigt keine Audioeingabe. Omni-Modell/Projektor und llama.cpp "
                    "prüfen; computerflow doctor zeigt den gemeldeten Zustand."
                )
            session = VoiceSession(config, assistant, console)
            loop = asyncio.get_running_loop()
            stop_event = asyncio.Event()
            use_panel = (
                config.panel.enabled or getattr(args, "open_panel", False)
            ) and not getattr(args, "no_panel", False)
            if use_panel:
                controller = PanelController(
                    config,
                    args.config,
                    store,
                    assistant=assistant,
                    voice_session=session,
                    on_quit=stop_event.set,
                )
                assistant.on_event = controller.publish
                session.on_ready = lambda: (
                    controller._sync_tray(),
                    controller.publish({"type": "status", "status": controller.get_status()}),
                )
                panel_server = PanelServer(controller)
                url = await panel_server.start()
                tray = _tray_controller_for(
                    controller,
                    panel_server,
                    enabled=config.panel.tray and not getattr(args, "no_tray", False),
                    loop=loop,
                )
                controller.attach_tray(tray)
                tray.start()
                console(f"Web-Panel bereit: {url}")
                console(f"Kopplungscode: {panel_server.auth.pairing_code}")
                if getattr(args, "open_panel", False) or config.panel.open_browser:
                    panel_server.open_in_browser(
                        view=None if config.panel.setup_completed else "setup"
                    )
            voice_task = asyncio.create_task(session.run())
            quit_task = asyncio.create_task(stop_event.wait())
            done, pending = await asyncio.wait(
                {voice_task, quit_task}, return_when=asyncio.FIRST_COMPLETED
            )
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            for task in done:
                if task is voice_task:
                    task.result()
            return 0
        loop = asyncio.get_running_loop()
        trigger = KeyboardTrigger(
            config.trigger.model_copy(update={"enabled": False}),
            config.execution,
            lambda: None,
            lambda: None,
            lambda: loop.call_soon_threadsafe(assistant.cancel),
            lambda: loop.call_soon_threadsafe(assistant.confirm),
        )
        trigger.open()
        console(f"Not-Aus {config.execution.emergency_hotkey}; F6 Freigabe")
        entry = await assistant.run(args.text)
        if args.json:
            print(json.dumps(asdict(entry), ensure_ascii=True))
        return 0 if entry.state in {State.DONE, State.WAITING} else 1
    finally:
        if tray is not None:
            tray.close()
        if panel_server is not None:
            await panel_server.close()
        if trigger:
            trigger.close()
        await backend.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=f"ComputerFlow {__version__} – lokaler Windows-Assistent"
    )
    parser.add_argument("--version", action="version", version=f"ComputerFlow {__version__}")
    parser.add_argument("--config", type=Path, help="Lokale YAML-Konfiguration")
    sub = parser.add_subparsers(dest="action", required=True)
    doctor = sub.add_parser("doctor", help="Laufzeit und Fähigkeiten prüfen, keine Aufnahme/Aktion")
    doctor.add_argument("--offline", action="store_true", help="Modellserver nicht kontaktieren")
    sub.add_parser("devices", help="Verfügbare Audiogeräte auflisten")
    microphone = sub.add_parser("microphone", help="Mikrofon auswählen und dauerhaft speichern")
    microphone.add_argument("--list", action="store_true", help="Nur Aufnahmegeräte anzeigen")
    microphone.add_argument(
        "--select", help="Geräte-ID oder standard; ohne Angabe interaktive Auswahl"
    )
    listen = sub.add_parser("listen", help="Wake Word, PTT und Ausführung starten (Windows)")
    listen.add_argument("--no-panel", action="store_true", help="Lokales Web-Panel nicht starten")
    listen.add_argument("--no-tray", action="store_true", help="Windows-Tray nicht starten")
    listen.add_argument("--open-panel", action="store_true", help="Web-Panel im Browser öffnen")
    panel = sub.add_parser("panel", help="Geschütztes lokales Web-Panel und Einrichtung starten")
    panel.add_argument("--no-tray", action="store_true", help="Windows-Tray nicht starten")
    panel.add_argument("--open", action="store_true", help="Panel im Browser öffnen")
    panel.add_argument("--host", choices=["127.0.0.1", "::1"], help="Loopback-Adresse")
    panel.add_argument("--port", type=int, help="Lokaler Port")
    profile_cmd = sub.add_parser(
        "profile", help="Geräteprofile verwalten, exportieren, importieren"
    )
    profile_sub = profile_cmd.add_subparsers(dest="profile_op", required=True)
    profile_sub.add_parser("list", help="Gespeicherte Geräteprofile anzeigen")
    p_create = profile_sub.add_parser("create", help="Aktuelle Konfiguration als Profil speichern")
    p_create.add_argument("name")
    p_activate = profile_sub.add_parser("activate", help="Gespeichertes Profil aktivieren")
    p_activate.add_argument("name")
    p_delete = profile_sub.add_parser("delete", help="Gespeichertes Profil löschen")
    p_delete.add_argument("name")
    p_export = profile_sub.add_parser("export", help="Profil ohne Geheimnisse exportieren")
    p_export.add_argument("name", nargs="?")
    p_export.add_argument("--out", type=Path, help="Zieldatei für den Export")
    p_import = profile_sub.add_parser("import", help="Profil prüfen und importieren")
    p_import.add_argument("file", type=Path)
    p_import.add_argument("--name", help="Optionaler Ziel-Profilname")
    p_import.add_argument("--activate", action="store_true", help="Nach Import aktivieren")
    privacy_cmd = sub.add_parser("privacy", help="Datenschutzstatus und Löschfunktionen")
    privacy_sub = privacy_cmd.add_subparsers(dest="privacy_op", required=True)
    privacy_sub.add_parser("status", help="Speichernutzung und Grenzen anzeigen")
    privacy_sub.add_parser("clear-history", help="Gespeicherten Verlauf löschen")
    privacy_sub.add_parser("clear-snapshots", help="Gespeicherte Debug-Snapshots löschen")
    sub.add_parser("setup", help="Geprüfte lokale Laufzeit, Modell und Projektor einrichten")
    sub.add_parser("audio-setup", help="Lokales Modell für Wake Word und Sprachstopp einrichten")
    speaker = sub.add_parser("speaker", help="Freiwillige lokale Stimmprüfung verwalten")
    speaker.add_argument("operation", choices=["enroll", "status", "delete"])
    server = sub.add_parser("server", help="Lokalen Modellserver verwalten")
    server.add_argument("operation", choices=["start", "status", "stop"])
    command = sub.add_parser(
        "command", help="Einen Textauftrag lokal planen und ausführen (Windows)"
    )
    command.add_argument("text", help="Zum Beispiel: Setze die Systemlautstärke auf 30 Prozent")
    command.add_argument("--json", action="store_true", help="Zusätzlich strukturiertes Ergebnis")
    args = parser.parse_args(argv)
    try:
        if args.config and not args.config.resolve().is_relative_to(program_root()):
            raise ComputerFlowError("Konfiguration muss im ComputerFlow-Ordner liegen")
        config = (
            Config()
            if args.action in {"setup", "microphone", "panel", "profile", "privacy"}
            and args.config
            and not args.config.exists()
            else load_config(args.config)
        )
        if not runtime_root(config).is_relative_to(program_root()):
            raise ComputerFlowError(
                "Datenordner liegt außerhalb von ComputerFlow. Für den Umstieg von 0.0.1 "
                "siehe README, Abschnitt Datenordner."
            )
        temporary = runtime_root(config) / "temp"
        temporary.mkdir(parents=True, exist_ok=True)
        for name in ("TEMP", "TMP", "TMPDIR"):
            os.environ[name] = str(temporary)
        tempfile.tempdir = str(temporary)
        if args.action == "microphone":
            configure_microphone(
                config, args.config, args.select, output=console, list_only=args.list
            )
            return 0
        if args.action == "speaker":
            manage_speaker(config, args.config, args.operation, console)
            return 0
        if args.action == "audio-setup":
            install_audio(config, console)
            return 0
        if (
            args.action in {"setup", "listen"}
            and not config.trigger.device_selected
            and config.trigger.device is None
            and sys.stdin.isatty()
        ):
            config = configure_microphone(config, args.config, output=console)
        if args.action == "setup":
            install_audio(config, console)
            if config.runtime.managed:
                with lifecycle_lock(runtime_root(config)):
                    profile = install(config, console)
                    target = save_setup(config, profile, args.config)
                console(f"Konfiguration gespeichert: {target}")
            return 0
        if args.action == "server":
            managed = ManagedRuntime(config, console)
            if args.operation == "start":
                managed.start()
            elif args.operation == "stop":
                console("Modellserver beendet" if managed.stop() else "Kein eigener Server aktiv")
            print(json.dumps(managed.public_status(), ensure_ascii=True, indent=2))
            return 0
        if args.action == "devices":
            try:
                import sounddevice as sd

                console(str(sd.query_devices()))
                return 0
            except Exception as exc:
                raise ComputerFlowError(
                    "Audiogeräte nicht lesbar; Desktop-Extra installieren"
                ) from exc
        if args.action == "profile":
            if args.profile_op == "list":
                print(json.dumps(list_profiles(config), indent=2, ensure_ascii=True))
            elif args.profile_op == "create":
                saved = save_profile(config, args.name)
                console(f"Geräteprofil gespeichert: {saved}")
            elif args.profile_op == "activate":
                loaded, warnings = activate_profile(config, args.name, args.config)
                console(f"Geräteprofil aktiviert: {loaded.profile}")
                for warning in warnings:
                    console(f"Hinweis: {warning}")
            elif args.profile_op == "delete":
                deleted = delete_profile(config, args.name)
                console("Geräteprofil gelöscht" if deleted else "Geräteprofil nicht vorhanden")
            elif args.profile_op == "export":
                exported = json.dumps(
                    export_profile(config, args.name), indent=2, ensure_ascii=True
                )
                if args.out:
                    args.out.write_text(exported + "\n", encoding="utf-8")
                    console(f"Profil exportiert (ohne Geheimnisse): {args.out}")
                else:
                    print(exported)
            elif args.profile_op == "import":
                raw = args.file.read_text(encoding="utf-8")
                report = import_profile(
                    raw,
                    config,
                    target_name=args.name,
                    activate=args.activate,
                    config_path=args.config,
                )
                print(json.dumps(report.to_dict(), indent=2, ensure_ascii=True))
            return 0
        if args.action == "privacy":
            store = SessionStore(config)
            if args.privacy_op == "status":
                print(json.dumps(store.storage_usage(), indent=2, ensure_ascii=True))
            elif args.privacy_op == "clear-history":
                print(json.dumps(store.clear_history(), indent=2, ensure_ascii=True))
            elif args.privacy_op == "clear-snapshots":
                print(json.dumps(store.clear_snapshots(), indent=2, ensure_ascii=True))
            return 0
        if args.action == "panel":
            return run_cli(run_panel(config, args))
        if args.action == "doctor":
            return run_cli(diagnose(config, args.offline))
        return run_cli(run_assistant(config, args))
    except ComputerFlowError as exc:
        console(f"Fehler: {exc}")
        return 1
    except OSError:
        console(
            "Fehler: Lokale Datei/Gerät nicht verfügbar. Pfade und Schreibrechte prüfen; "
            "gegebenenfalls computerflow setup erneut ausführen."
        )
        return 1
    except (KeyboardInterrupt, EOFError):
        console("ComputerFlow beendet")
        return 130
