import asyncio
import json
import time
from types import SimpleNamespace

from computerflow import cli
from computerflow.app import Assistant
from computerflow.core.config import Config, ExecutionConfig, ModelConfig, RuntimeConfig
from computerflow.core.contracts import Act, Ask, SetVolume, VisualClick
from computerflow.core.jobs import State
from computerflow.platform.contracts import ScreenSnapshot
from computerflow.platform.geometry import Rect


class ScriptedBackend:
    def __init__(self, decisions):
        self.decisions = iter(decisions)
        self.questions = []

    async def plan(self, command, context, job, clarification=None):
        self.questions.append(clarification)
        return next(self.decisions)


async def test_doctor_keeps_json_report_if_backend_cannot_be_created(desktop, monkeypatch, capsys):
    monkeypatch.delenv("CF_TEST_MISSING_API_KEY", raising=False)
    monkeypatch.setattr(cli, "desktop_platform", lambda _: desktop)
    desktop.ui = SimpleNamespace(screen=SimpleNamespace(monitors=lambda: ()))
    config = Config(
        runtime=RuntimeConfig(managed=False),
        model=ModelConfig(api_key_env="CF_TEST_MISSING_API_KEY"),
    )
    assert await cli.diagnose(config, offline=False) == 1
    report = json.loads(capsys.readouterr().out)
    assert "API-Schlüssel" in report["inference"]


async def test_clarification_does_not_execute_and_is_passed_to_followup(context, desktop):
    model = ScriptedBackend(
        [
            Ask(kind="ask", question="Welche Lautstärke?"),
            Act(
                kind="act",
                action=SetVolume(
                    type="set_volume",
                    context_id=context.id,
                    device_id="speakers",
                    level=20,
                ),
            ),
        ]
    )
    assistant = Assistant(Config(), model, desktop, lambda _: None)
    first = await assistant.run("Lautstärke ändern")
    assert first.state == State.WAITING
    assert not desktop.calls
    second = await assistant.run("20 Prozent")
    assert second.state == State.DONE
    assert model.questions == [None, Ask(kind="ask", question="Welche Lautstärke?")]


async def test_practice_requires_explicit_f6_path(context, desktop):
    action = SetVolume(type="set_volume", context_id=context.id, device_id="speakers", level=20)
    model = ScriptedBackend([Act(kind="act", action=action)])
    config = Config(execution=ExecutionConfig(practice_mode=True))
    waiting = asyncio.Event()
    assistant = Assistant(
        config,
        model,
        desktop,
        lambda message: waiting.set() if "Übungsfreigabe" in message else None,
    )
    task = asyncio.create_task(assistant.run("20 Prozent"))
    await waiting.wait()
    assert not desktop.calls
    assistant.confirm()
    assert (await task).state == State.DONE
    assert len(desktop.calls) == 1


async def test_visual_confirmation_can_arrive_while_preview_is_visible(context, desktop):
    area = Rect(0, 0, 400, 300)
    screen = ScreenSnapshot(
        "preview",
        context.foreground_id,
        "monitor",
        area,
        area,
        (400, 300),
        (0, 0),
        time.monotonic(),
        b"test",
    )
    desktop.context = context.model_copy(update={"screen": screen})
    action = VisualClick(
        type="visual_click",
        context_id=context.id,
        window_id=context.foreground_id,
        snapshot_id=screen.id,
        x=500,
        y=500,
        label="Testziel",
    )
    model = ScriptedBackend([Act(kind="act", action=action)])
    assistant = Assistant(Config(), model, desktop, lambda _: None)

    async def preview(action, context, job, *, on_ready):
        assistant.confirm()
        assert not assistant._confirm_event.is_set()
        on_ready()
        assistant.confirm()
        await asyncio.sleep(0)
        assert not desktop.calls

    desktop.preview_action = preview
    entry = await asyncio.wait_for(assistant.run("Klick auf Testziel"), 1)
    assert entry.executed == ("visual_click",) and entry.state == State.DONE


async def test_cancel_while_awaiting_confirmation_cannot_be_revived(context, desktop):
    action = SetVolume(type="set_volume", context_id=context.id, device_id="speakers", level=20)
    model = ScriptedBackend([Act(kind="act", action=action)])
    waiting = asyncio.Event()
    assistant = Assistant(
        Config(execution=ExecutionConfig(practice_mode=True)),
        model,
        desktop,
        lambda message: waiting.set() if "Übungsfreigabe" in message else None,
    )
    task = asyncio.create_task(assistant.run("20 Prozent"))
    await waiting.wait()
    assistant.cancel()
    assistant.confirm()
    assert (await task).state == State.CANCELLED
    assert not desktop.calls
