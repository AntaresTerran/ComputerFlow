import asyncio
import base64
import json
import os
import struct
import time

import httpx

from computerflow.app import Assistant
from computerflow.core.config import (
    Config,
    ExecutionConfig,
    PanelConfig,
    PrivacyConfig,
    RuntimeConfig,
)
from computerflow.core.contracts import Act, SetVolume
from computerflow.core.storage import SessionStore
from computerflow.panel.controller import PanelController
from computerflow.panel.server import PanelServer
from computerflow.platform.contracts import ScreenSnapshot
from computerflow.platform.geometry import Rect
from computerflow.runtime.manager import hardware_recommendation


class ScriptedBackend:
    def __init__(self, decision):
        self.decision = decision

    async def plan(self, command, context, job, clarification=None):
        return self.decision


def _make_server(monkeypatch, tmp_path, *, assistant=None, privacy=None):
    monkeypatch.setenv("COMPUTERFLOW_HOME", str(tmp_path))
    cfg = Config(
        runtime=RuntimeConfig(data_dir=str(tmp_path / "data"), managed=False),
        panel=PanelConfig(host="127.0.0.1", port=47832, tray=False),
        privacy=privacy or PrivacyConfig(),
    )
    store = SessionStore(cfg)
    if assistant is not None:
        assistant.store = store
    controller = PanelController(cfg, tmp_path / "config.yaml", store, assistant=assistant)
    if assistant is not None:
        assistant.on_event = controller.publish
    server = PanelServer(controller, port=0)
    return cfg, store, controller, server


async def test_panel_security_headers_host_origin_csrf_and_url_tokens(monkeypatch, tmp_path):
    _, _, _, server = _make_server(monkeypatch, tmp_path)
    url = await server.start()
    try:
        async with httpx.AsyncClient(base_url=url, trust_env=False) as client:
            # Unauthenticated access to API is denied, static UI is allowed with strict headers.
            root = await client.get("/")
            assert root.status_code == 200
            assert root.headers["x-frame-options"] == "DENY"
            assert root.headers["x-content-type-options"] == "nosniff"
            assert "frame-ancestors 'none'" in root.headers["content-security-policy"]
            assert "access-control-allow-origin" not in {k.lower() for k in root.headers}

            denied = await client.get("/api/status")
            assert denied.status_code == 401

            # URL query tokens are strictly rejected.
            for param in ("token", "session", "auth", "code"):
                resp = await client.get(f"/api/status?{param}=secret")
                assert resp.status_code == 400

            # Host spoofing is rejected.
            bad_host = await client.get("/api/status", headers={"Host": "evil.example:1234"})
            assert bad_host.status_code == 403

            # Cross-origin requests are rejected.
            bad_origin = await client.post(
                "/api/auth/session",
                json={"credential": server.auth.pairing_code},
                headers={"Origin": "http://evil.example"},
            )
            assert bad_origin.status_code == 403

            # Valid login with pairing code sets HttpOnly SameSite=Strict cookie.
            login = await client.post(
                "/api/auth/session",
                json={"credential": server.auth.pairing_code},
                headers={"Origin": url},
            )
            assert login.status_code == 200
            set_cookie = login.headers["set-cookie"]
            assert "HttpOnly" in set_cookie and "SameSite=Strict" in set_cookie
            csrf = login.json()["csrf_token"]

            # Mutation without CSRF fails with 403.
            no_csrf = await client.post("/api/control/cancel", headers={"Origin": url})
            assert no_csrf.status_code == 403

            # Mutation with CSRF succeeds.
            ok_cancel = await client.post(
                "/api/control/cancel",
                headers={"Origin": url, "X-ComputerFlow-CSRF": csrf},
            )
            assert ok_cancel.status_code == 200

            # Ephemeral single-use handoff works without token in URL and expires after one use.
            opened = []
            monkeypatch.setattr(
                "computerflow.panel.server.webbrowser.open", lambda uri: opened.append(uri)
            )
            handoff_path = server.open_in_browser(view="setup")
            assert handoff_path.is_file() and opened
            handoff_html = handoff_path.read_text(encoding="utf-8")
            assert server.auth.session_token not in handoff_html
            # Disable actual browser popup in future calls; clean file.
            handoff = server.auth.create_handoff()
            handoff_res = await client.post(
                "/api/auth/handoff",
                data={"handoff": handoff, "view": "#setup"},
                headers={"Origin": "null"},
                follow_redirects=False,
            )
            assert handoff_res.status_code == 303
            assert handoff_res.headers["location"] == "/#setup"
            reused = await client.post(
                "/api/auth/handoff",
                data={"handoff": handoff},
                headers={"Origin": "null"},
            )
            assert reused.status_code == 401
    finally:
        await server.close()


async def test_panel_websocket_origin_auth_and_live_events(monkeypatch, tmp_path):
    _, _, controller, server = _make_server(monkeypatch, tmp_path)
    url = await server.start()
    try:
        # 1. Cross-origin WebSocket rejected.
        reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
        ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            "GET /ws HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{server.port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {ws_key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "Origin: http://evil.test\r\n"
            f"Cookie: cf_session={server.auth.session_token}\r\n\r\n"
        )
        writer.write(req.encode("ascii"))
        await writer.drain()
        first_line = await reader.readline()
        assert b"403" in first_line
        writer.close()
        await writer.wait_closed()

        # 2. Valid same-origin authenticated WebSocket receives initial status & live events.
        reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
        req = (
            "GET /ws HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{server.port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {ws_key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            f"Origin: {url}\r\n"
            f"Cookie: cf_session={server.auth.session_token}\r\n\r\n"
        )
        writer.write(req.encode("ascii"))
        await writer.drain()
        head = await reader.readuntil(b"\r\n\r\n")
        assert b"101 Switching Protocols" in head

        async def read_frame():
            hdr = await asyncio.wait_for(reader.readexactly(2), timeout=2)
            length = hdr[1] & 0x7F
            if length == 126:
                length = struct.unpack("!H", await reader.readexactly(2))[0]
            payload = await reader.readexactly(length)
            return json.loads(payload.decode("utf-8"))

        first_msg = await read_frame()
        assert first_msg["type"] == "status"

        controller.publish({"type": "test_event", "value": 42})
        second_msg = await read_frame()
        assert second_msg == {"type": "test_event", "value": 42}
        writer.close()
        await writer.wait_closed()
    finally:
        await server.close()


async def test_panel_confirmation_probe_command_and_snapshot_gating(
    monkeypatch, tmp_path, context, desktop
):
    action = SetVolume(type="set_volume", context_id=context.id, device_id="speakers", level=30)
    assistant = Assistant(
        Config(execution=ExecutionConfig(practice_mode=True)),
        ScriptedBackend(Act(kind="act", action=action)),
        desktop,
        lambda _: None,
    )
    cfg, store, controller, server = _make_server(monkeypatch, tmp_path, assistant=assistant)
    # Give the desktop context a screen snapshot to verify opt-in snapshot storage & inspection.
    area = Rect(0, 0, 200, 100)
    desktop.context = context.model_copy(
        update={
            "screen": ScreenSnapshot(
                id="a" * 16,
                window_id=context.foreground_id,
                monitor_id="m1",
                monitor_bounds=area,
                crop=area,
                image_size=(200, 100),
                cursor=(10, 10),
                captured_at=time.monotonic(),
                png=b"\x89PNG\r\n\x1a\ntest",
            )
        }
    )
    url = await server.start()
    try:
        async with httpx.AsyncClient(base_url=url, trust_env=False) as client:
            login = await client.post(
                "/api/auth/session",
                json={"credential": server.auth.session_token},
                headers={"Origin": url},
            )
            csrf = login.json()["csrf_token"]
            hdrs = {"Origin": url, "X-ComputerFlow-CSRF": csrf}

            # Snapshots blocked until privacy flag is enabled.
            snap_blocked = await client.get("/api/snapshots")
            assert snap_blocked.status_code == 403

            # Enable debug snapshots and practice mode via settings API.
            upd = await client.put(
                "/api/settings",
                json={
                    "execution": {"practice_mode": True},
                    "privacy": {"debug_snapshots": True, "persistent_history": True},
                },
                headers=hdrs,
            )
            assert upd.status_code == 200

            # Start Probebefehl and approve via panel confirmation token.
            probe_task = asyncio.create_task(
                client.post(
                    "/api/control/command",
                    json={"text": "Setze die Systemlautstärke auf 30 Prozent"},
                    headers=hdrs,
                )
            )
            confirmation = None
            for _ in range(40):
                status = (await client.get("/api/status")).json()
                if status["pending_confirmation"]:
                    confirmation = status["pending_confirmation"]
                    break
                await asyncio.sleep(0.02)
            assert confirmation is not None

            # Wrong confirmation token is rejected.
            bad_confirm = await client.post(
                "/api/control/confirm", json={"token": "wrong"}, headers=hdrs
            )
            assert bad_confirm.status_code == 400

            ok_confirm = await client.post(
                "/api/control/confirm",
                json={"token": confirmation["token"]},
                headers=hdrs,
            )
            assert ok_confirm.status_code == 200
            probe_res = await probe_task
            assert probe_res.status_code == 200
            assert probe_res.json()["executed"] == ["set_volume"]

            # History & snapshot inspection are now populated and deletable.
            hist = (await client.get("/api/history")).json()
            assert len(hist["entries"]) == 1
            snaps = (await client.get("/api/snapshots")).json()
            assert len(snaps["snapshots"]) == 1
            sid = snaps["snapshots"][0]["id"]
            img = await client.get(f"/api/snapshots/{sid}/image")
            assert img.status_code == 200 and img.headers["content-type"] == "image/png"

            assert (await client.delete("/api/snapshots", headers=hdrs)).status_code == 200
            assert (await client.get("/api/snapshots")).json()["snapshots"] == []
            assert (await client.delete("/api/history", headers=hdrs)).status_code == 200
            assert (await client.get("/api/history")).json()["entries"] == []

            # Setup completion flag works.
            done = await client.post("/api/setup/complete", headers=hdrs)
            assert done.status_code == 200
            assert done.json()["config"]["panel"]["setup_completed"] is True
    finally:
        await server.close()


def test_hardware_recommendation_reports_cpu_fallback_and_override(tmp_path):
    cfg = Config(runtime=RuntimeConfig(data_dir=str(tmp_path), acceleration="auto"))
    cpu_only = hardware_recommendation(cfg, devices=[])
    assert cpu_only["recommended_acceleration"] == "cpu"
    assert cpu_only["cpu_fallback_active"] is True
    assert "CPU-Fallback" in cpu_only["cpu_fallback_reason"]

    gpu_rec = hardware_recommendation(
        cfg,
        devices=[{"id": "Vulkan0", "name": "Test GPU", "memory_mib": 16384, "free_mib": 12000}],
    )
    assert gpu_rec["recommended_acceleration"] == "vulkan"
    assert gpu_rec["recommended_device"]["id"] == "Vulkan0"
    assert gpu_rec["cpu_fallback_active"] is False

    override = hardware_recommendation(
        Config(runtime=RuntimeConfig(data_dir=str(tmp_path), acceleration="cpu")),
        devices=[{"id": "Vulkan0", "name": "Test GPU", "memory_mib": 16384, "free_mib": 12000}],
    )
    assert override["manual_override"] is True
    assert override["effective_acceleration"] == "cpu"
    assert override["cpu_fallback_active"] is True


async def test_panel_voice_toggle_endpoint_starts_and_stops_voice(monkeypatch, tmp_path):
    cfg, store, controller, server = _make_server(monkeypatch, tmp_path)
    fake_session = type("VS", (), {"paused": False, "ready": True})()

    async def start_voice():
        controller.voice_session = fake_session

    async def stop_voice():
        controller.voice_session = None

    controller._start_voice_fn = start_voice
    controller._stop_voice_fn = stop_voice
    url = await server.start()
    try:
        async with httpx.AsyncClient(base_url=url, trust_env=False) as client:
            login = await client.post(
                "/api/auth/session",
                json={"credential": server.auth.pairing_code},
                headers={"Origin": url},
            )
            csrf = login.json()["csrf_token"]
            hdrs = {"Origin": url, "X-ComputerFlow-CSRF": csrf}

            initial = (await client.get("/api/status")).json()
            assert initial["voice_active"] is False
            assert initial["can_start_voice"] is True

            # CSRF required
            assert (
                await client.post(
                    "/api/control/voice", json={"active": True}, headers={"Origin": url}
                )
            ).status_code == 403

            started = await client.post("/api/control/voice", json={"active": True}, headers=hdrs)
            assert started.status_code == 200
            assert started.json()["voice_active"] is True
            assert started.json()["voice_ready"] is True

            stopped = await client.post("/api/control/voice", json={"active": False}, headers=hdrs)
            assert stopped.status_code == 200
            assert stopped.json()["voice_active"] is False
    finally:
        await server.close()
