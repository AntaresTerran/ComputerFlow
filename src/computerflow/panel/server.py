"""Pure-Python asyncio HTTP/1.1 + RFC 6455 WebSocket server for the local Web Panel."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import html
import json
import os
import struct
import webbrowser
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from computerflow.core.errors import ComputerFlowError
from computerflow.panel.controller import PanelController
from computerflow.panel.security import PanelAuth
from computerflow.runtime.manager import runtime_root

_STATIC_DIR = Path(__file__).resolve().parent / "static"
_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_REASONS = {
    101: "Switching Protocols",
    200: "OK",
    303: "See Other",
    400: "Bad Request",
    401: "Unauthorized",
    403: "Forbidden",
    404: "Not Found",
    405: "Method Not Allowed",
    413: "Payload Too Large",
    500: "Internal Server Error",
}
_STATIC_ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "application/javascript; charset=utf-8"),
}


def _encode_ws_text(text: str) -> bytes:
    payload = text.encode("utf-8")
    length = len(payload)
    if length < 126:
        header = bytes([0x81, length])
    elif length < 65536:
        header = struct.pack("!BBH", 0x81, 126, length)
    else:
        header = struct.pack("!BBQ", 0x81, 127, length)
    return header + payload


def _encode_ws_frame(opcode: int, payload: bytes = b"") -> bytes:
    length = len(payload)
    if length < 126:
        return bytes([0x80 | opcode, length]) + payload
    return struct.pack("!BBH", 0x80 | opcode, 126, length) + payload


class PanelServer:
    def __init__(
        self,
        controller: PanelController,
        auth: PanelAuth | None = None,
        *,
        port: int | None = None,
    ):
        self.controller = controller
        self.host = controller.config.panel.host
        self.port = controller.config.panel.port if port is None else port
        self.auth = auth or PanelAuth(self.host, self.port)
        self._server: asyncio.AbstractServer | None = None
        self._ws_tasks: set[asyncio.Task] = set()

    @property
    def url(self) -> str:
        return self.auth.base_url

    async def start(self) -> str:
        loop = asyncio.get_running_loop()
        self.controller.attach_loop(loop)
        self._server = await asyncio.start_server(
            self._handle_client,
            host=self.host,
            port=self.port,
            limit=32768,
        )
        sockname = self._server.sockets[0].getsockname()
        self.port = int(sockname[1])
        self.auth.bind(self.host, self.port)
        self.controller.panel_url = self.auth.base_url
        return self.url

    async def close(self) -> None:
        for task in tuple(self._ws_tasks):
            task.cancel()
        if self._ws_tasks:
            await asyncio.gather(*self._ws_tasks, return_exceptions=True)
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    def open_in_browser(self, *, view: str | None = None) -> Path:
        handoff = self.auth.create_handoff()
        target = self.auth.base_url + "/api/auth/handoff"
        temp_dir = runtime_root(self.controller.config) / "temp"
        temp_dir.mkdir(parents=True, exist_ok=True)
        handoff_file = temp_dir / "panel-open.tmp.html"
        next_hash = f"#{html.escape(view, quote=True)}" if view else ""
        content = (
            "<!doctype html><html lang='de'><head><meta charset='utf-8'>"
            "<title>ComputerFlow Panel</title></head><body>"
            f"<form id='f' method='POST' action='{html.escape(target, quote=True)}'>"
            f"<input type='hidden' name='handoff' value='{html.escape(handoff, quote=True)}'>"
            f"<input type='hidden' name='view' value='{html.escape(next_hash, quote=True)}'>"
            "</form><script>document.getElementById('f').submit();</script>"
            "</body></html>"
        )
        handoff_file.write_text(content, encoding="utf-8")
        try:
            os.chmod(handoff_file, 0o600)
        except OSError:
            pass
        webbrowser.open(handoff_file.as_uri())
        return handoff_file

    async def _send_response(
        self,
        writer: asyncio.StreamWriter,
        status: int,
        body: bytes,
        *,
        content_type: str,
        extra_headers: dict[str, str] | None = None,
        no_store: bool = True,
    ) -> None:
        reason = _REASONS.get(status, "OK")
        headers = self.auth.security_headers(content_type=content_type, no_store=no_store)
        headers["Content-Length"] = str(len(body))
        headers["Connection"] = "close"
        if extra_headers:
            headers.update(extra_headers)
        head = f"HTTP/1.1 {status} {reason}\r\n" + "".join(
            f"{k}: {v}\r\n" for k, v in headers.items()
        )
        writer.write((head + "\r\n").encode("ascii") + body)
        await writer.drain()

    async def _send_json(
        self,
        writer: asyncio.StreamWriter,
        status: int,
        payload: dict,
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        body = json.dumps(payload, ensure_ascii=True).encode("utf-8")
        await self._send_response(
            writer,
            status,
            body,
            content_type="application/json; charset=utf-8",
            extra_headers=extra_headers,
        )

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        keep_open = False
        try:
            raw_head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=10)
            if len(raw_head) > 16384:
                await self._send_json(writer, 400, {"error": "Header zu groß"})
                return
            lines = raw_head.decode("iso-8859-1").split("\r\n")
            parts = lines[0].split(" ")
            if len(parts) != 3:
                await self._send_json(writer, 400, {"error": "Ungültige HTTP-Anfrage"})
                return
            method, target, _ = parts
            headers: dict[str, str] = {}
            for line in lines[1:]:
                if not line:
                    continue
                key, sep, value = line.partition(":")
                if not sep:
                    await self._send_json(writer, 400, {"error": "Ungültiger Header"})
                    return
                headers[key.strip().lower()] = value.strip()

            if not self.auth.validate_host(headers):
                await self._send_json(writer, 403, {"error": "Ungültiger Host-Header"})
                return

            parsed = urlsplit(target)
            if self.auth.query_has_forbidden_tokens(parsed.query):
                await self._send_json(
                    writer, 400, {"error": "Authentifizierungsdaten in URLs sind verboten"}
                )
                return

            content_length = 0
            if "content-length" in headers:
                try:
                    content_length = int(headers["content-length"])
                except ValueError:
                    await self._send_json(writer, 400, {"error": "Ungültige Content-Length"})
                    return
                if content_length < 0 or content_length > 262144:
                    await self._send_json(writer, 413, {"error": "Anfragekörper zu groß"})
                    return
            body = (
                await asyncio.wait_for(reader.readexactly(content_length), timeout=10)
                if content_length
                else b""
            )

            if parsed.path == "/ws" and headers.get("upgrade", "").lower() == "websocket":
                keep_open = await self._handle_websocket(reader, writer, headers)
                return

            await self._dispatch_http(
                writer, method.upper(), parsed.path, parsed.query, headers, body
            )
        except (
            asyncio.IncompleteReadError,
            asyncio.LimitOverrunError,
            TimeoutError,
            ConnectionError,
        ):
            pass
        finally:
            if not keep_open:
                try:
                    writer.close()
                    await writer.wait_closed()
                except OSError:
                    pass

    async def _handle_websocket(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        headers: dict[str, str],
    ) -> bool:
        if not self.auth.validate_origin(headers, required=True):
            await self._send_json(writer, 403, {"error": "Ungültiger WebSocket-Origin"})
            return False
        if not self.auth.is_authenticated(headers):
            await self._send_json(writer, 401, {"error": "Nicht angemeldet"})
            return False
        ws_key = headers.get("sec-websocket-key", "").strip()
        if not ws_key or headers.get("sec-websocket-version", "").strip() != "13":
            await self._send_json(writer, 400, {"error": "Ungültiger WebSocket-Handshake"})
            return False

        accept = base64.b64encode(
            hashlib.sha1((ws_key + _WS_GUID).encode("ascii")).digest()
        ).decode("ascii")
        handshake = (
            "HTTP/1.1 101 Switching Protocols\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
        )
        writer.write(handshake.encode("ascii"))
        await writer.drain()

        queue = self.controller.subscribe()
        task = asyncio.current_task()
        if task is not None:
            self._ws_tasks.add(task)

        async def _sender() -> None:
            initial = {"type": "status", "status": self.controller.get_status()}
            writer.write(_encode_ws_text(json.dumps(initial, ensure_ascii=True)))
            await writer.drain()
            while True:
                event = await queue.get()
                writer.write(_encode_ws_text(json.dumps(event, ensure_ascii=True)))
                await writer.drain()

        sender_task = asyncio.create_task(_sender())
        try:
            while True:
                header = await reader.readexactly(2)
                opcode = header[0] & 0x0F
                masked = bool(header[1] & 0x80)
                length = header[1] & 0x7F
                if length == 126:
                    length = struct.unpack("!H", await reader.readexactly(2))[0]
                elif length == 127:
                    length = struct.unpack("!Q", await reader.readexactly(8))[0]
                if length > 65536:
                    break
                mask = await reader.readexactly(4) if masked else b""
                payload = await reader.readexactly(length) if length else b""
                if masked and payload:
                    payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
                if opcode == 0x8:  # Close
                    writer.write(_encode_ws_frame(0x8))
                    await writer.drain()
                    break
                if opcode == 0x9:  # Ping
                    writer.write(_encode_ws_frame(0xA, payload))
                    await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError, asyncio.CancelledError):
            pass
        finally:
            sender_task.cancel()
            await asyncio.gather(sender_task, return_exceptions=True)
            self.controller.unsubscribe(queue)
            if task is not None:
                self._ws_tasks.discard(task)
            try:
                writer.close()
                await writer.wait_closed()
            except OSError:
                pass
        return True

    async def _dispatch_http(
        self,
        writer: asyncio.StreamWriter,
        method: str,
        path: str,
        query: str,
        headers: dict[str, str],
        body: bytes,
    ) -> None:
        if method == "GET" and path in _STATIC_ASSETS:
            filename, content_type = _STATIC_ASSETS[path]
            asset = (_STATIC_DIR / filename).read_bytes()
            await self._send_response(
                writer,
                200,
                asset,
                content_type=content_type,
                no_store=(filename == "index.html"),
            )
            return

        if path == "/api/auth/handoff":
            if method != "POST":
                await self._send_json(writer, 405, {"error": "Methode nicht erlaubt"})
                return
            if not self.auth.validate_origin(headers, required=False, allow_null=True):
                await self._send_json(writer, 403, {"error": "Ungültiger Origin"})
                return
            form = parse_qs(body.decode("utf-8", errors="replace"), keep_blank_values=False)
            handoff = (form.get("handoff") or [""])[0]
            view = (form.get("view") or [""])[0]
            if not self.auth.consume_handoff(handoff):
                await self._send_json(
                    writer, 401, {"error": "Anmelde-Link abgelaufen oder ungültig"}
                )
                return
            location = "/" + (
                view
                if view.startswith("#") and all(c.isalnum() or c in "#-_" for c in view)
                else ""
            )
            await self._send_response(
                writer,
                303,
                b"",
                content_type="text/plain; charset=utf-8",
                extra_headers={
                    "Set-Cookie": self.auth.session_cookie_header(),
                    "Location": location,
                },
            )
            return

        if not self.auth.validate_origin(headers, required=False, allow_null=False):
            await self._send_json(writer, 403, {"error": "Ungültiger Origin-Header"})
            return

        if path == "/api/auth/check" and method == "GET":
            ok = self.auth.is_authenticated(headers)
            await self._send_json(
                writer,
                200,
                {"authenticated": ok, "csrf_token": self.auth.csrf_token if ok else None},
            )
            return

        if path == "/api/auth/session":
            if method != "POST":
                await self._send_json(writer, 405, {"error": "Methode nicht erlaubt"})
                return
            try:
                payload = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                await self._send_json(writer, 400, {"error": "Ungültiges JSON"})
                return
            credential = str(payload.get("credential", "")) if isinstance(payload, dict) else ""
            if not self.auth.authenticate_credential(credential):
                await self._send_json(writer, 401, {"error": "Ungültiger Kopplungscode oder Token"})
                return
            await self._send_json(
                writer,
                200,
                {"authenticated": True, "csrf_token": self.auth.csrf_token},
                extra_headers={"Set-Cookie": self.auth.session_cookie_header()},
            )
            return

        if not self.auth.is_authenticated(headers):
            await self._send_json(writer, 401, {"error": "Anmeldung erforderlich"})
            return

        if method in {"POST", "PUT", "DELETE"} and not self.auth.validate_csrf(headers):
            await self._send_json(writer, 403, {"error": "Fehlendes oder ungültiges CSRF-Token"})
            return

        try:
            await self._dispatch_authenticated(writer, method, path, query, body)
        except ComputerFlowError as exc:
            status = 403 if "Datenschutzfreigabe" in str(exc) else 400
            await self._send_json(writer, status, {"error": str(exc)})

    async def _dispatch_authenticated(
        self,
        writer: asyncio.StreamWriter,
        method: str,
        path: str,
        query: str,
        body: bytes,
    ) -> None:
        def json_body() -> dict:
            if not body:
                return {}
            try:
                parsed = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                raise ComputerFlowError("Ungültige JSON-Nutzdaten") from exc
            if not isinstance(parsed, dict):
                raise ComputerFlowError("Erwarte ein JSON-Objekt")
            return parsed

        if path == "/api/auth/logout" and method == "POST":
            await self._send_json(
                writer,
                200,
                {"authenticated": False},
                extra_headers={"Set-Cookie": self.auth.clear_cookie_header()},
            )
            return
        if path == "/api/status" and method == "GET":
            await self._send_json(writer, 200, self.controller.get_status())
            return
        if path == "/api/control/pause" and method == "POST":
            payload = json_body()
            await self._send_json(
                writer, 200, self.controller.set_paused(bool(payload.get("paused")))
            )
            return
        if path == "/api/control/voice" and method == "POST":
            payload = json_body()
            await self._send_json(
                writer, 200, await self.controller.set_voice_active(bool(payload.get("active")))
            )
            return
        if path == "/api/control/confirm" and method == "POST":
            payload = json_body()
            await self._send_json(
                writer, 200, self.controller.confirm_pending(payload.get("token"))
            )
            return
        if path == "/api/control/cancel" and method == "POST":
            await self._send_json(writer, 200, self.controller.cancel_current())
            return
        if path == "/api/control/command" and method == "POST":
            payload = json_body()
            result = await self.controller.run_test_command(str(payload.get("text", "")))
            await self._send_json(writer, 200, result)
            return
        if path == "/api/server/start" and method == "POST":
            await self._send_json(writer, 200, await self.controller.start_server())
            return
        if path == "/api/server/stop" and method == "POST":
            await self._send_json(writer, 200, await self.controller.stop_server())
            return
        if path == "/api/setup/status" and method == "GET":
            await self._send_json(writer, 200, self.controller.get_setup_status())
            return
        if path == "/api/setup/microphones" and method == "GET":
            await self._send_json(writer, 200, self.controller.list_microphones())
            return
        if path == "/api/setup/microphone" and method == "POST":
            payload = json_body()
            await self._send_json(
                writer, 200, self.controller.select_microphone(str(payload.get("selection", "")))
            )
            return
        if path == "/api/setup/mic-test" and method == "POST":
            result = await asyncio.to_thread(self.controller.test_microphone)
            await self._send_json(writer, 200, result)
            return
        if path == "/api/setup/install" and method == "POST":
            await self._send_json(writer, 200, self.controller.start_setup_install())
            return
        if path == "/api/setup/complete" and method == "POST":
            await self._send_json(writer, 200, self.controller.complete_setup())
            return
        if path == "/api/settings" and method == "GET":
            await self._send_json(writer, 200, self.controller.get_settings())
            return
        if path == "/api/settings" and method == "PUT":
            await self._send_json(writer, 200, self.controller.update_settings(json_body()))
            return
        if path == "/api/profiles" and method == "GET":
            await self._send_json(writer, 200, self.controller.get_profiles())
            return
        if path == "/api/profiles" and method == "POST":
            payload = json_body()
            await self._send_json(
                writer, 200, self.controller.create_profile(str(payload.get("name", "")))
            )
            return
        if path == "/api/profiles/import/preview" and method == "POST":
            payload = json_body()
            await self._send_json(
                writer,
                200,
                self.controller.preview_profile_import(
                    str(payload.get("raw", "")), payload.get("name")
                ),
            )
            return
        if path == "/api/profiles/import" and method == "POST":
            payload = json_body()
            await self._send_json(
                writer,
                200,
                self.controller.commit_profile_import(
                    str(payload.get("raw", "")),
                    payload.get("name"),
                    activate=bool(payload.get("activate")),
                ),
            )
            return
        if path.startswith("/api/profiles/"):
            rest = path.removeprefix("/api/profiles/")
            parts = rest.split("/")
            name = unquote(parts[0])
            if len(parts) == 2 and parts[1] == "activate" and method == "POST":
                await self._send_json(writer, 200, self.controller.activate_profile_named(name))
                return
            if len(parts) == 2 and parts[1] == "export" and method == "GET":
                await self._send_json(writer, 200, self.controller.export_profile_named(name))
                return
            if len(parts) == 1 and method == "DELETE":
                await self._send_json(writer, 200, self.controller.delete_profile_named(name))
                return
        if path == "/api/history" and method == "GET":
            params = parse_qs(query)
            raw_limit = (params.get("limit") or ["50"])[0]
            try:
                limit = min(200, max(1, int(raw_limit)))
            except ValueError as exc:
                raise ComputerFlowError("Ungültiger limit-Parameter") from exc
            await self._send_json(writer, 200, self.controller.get_history(limit))
            return
        if path == "/api/history" and method == "DELETE":
            await self._send_json(writer, 200, self.controller.clear_history())
            return
        if path == "/api/snapshots" and method == "GET":
            await self._send_json(writer, 200, self.controller.get_snapshots())
            return
        if path == "/api/snapshots" and method == "DELETE":
            await self._send_json(writer, 200, self.controller.clear_snapshots())
            return
        if path.startswith("/api/snapshots/") and path.endswith("/image") and method == "GET":
            snapshot_id = unquote(path.removeprefix("/api/snapshots/").removesuffix("/image"))
            png = self.controller.get_snapshot_image(snapshot_id)
            await self._send_response(writer, 200, png, content_type="image/png")
            return

        await self._send_json(writer, 404, {"error": "Unbekannter API-Endpunkt"})
