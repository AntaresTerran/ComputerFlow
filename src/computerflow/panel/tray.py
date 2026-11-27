"""Windows System Tray menu specification and native ctypes NotifyIcon integration."""

from __future__ import annotations

import asyncio
import ctypes
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass


@dataclass(frozen=True)
class TraySnapshot:
    version: str
    state_label: str
    paused: bool
    practice_mode: bool
    has_confirmation: bool
    panel_url: str


def build_tray_menu(snapshot: TraySnapshot) -> list[dict]:
    return [
        {
            "id": "status",
            "label": f"ComputerFlow {snapshot.version} – {snapshot.state_label}",
            "enabled": False,
        },
        {"separator": True},
        {"id": "open_panel", "label": "Web-Panel öffnen", "enabled": True},
        {"id": "open_setup", "label": "Einrichtung öffnen", "enabled": True},
        {"separator": True},
        {
            "id": "toggle_pause",
            "label": "Aufnahme fortsetzen" if snapshot.paused else "Aufnahme pausieren",
            "enabled": True,
            "checked": snapshot.paused,
        },
        {
            "id": "toggle_practice",
            "label": "Übungsmodus aktiv",
            "enabled": True,
            "checked": snapshot.practice_mode,
        },
        {
            "id": "confirm",
            "label": "Aktuelle Freigabe erteilen",
            "enabled": snapshot.has_confirmation,
        },
        {"id": "cancel", "label": "Laufenden Auftrag abbrechen", "enabled": True},
        {"separator": True},
        {"id": "quit", "label": "ComputerFlow beenden", "enabled": True},
    ]


class NullTray:
    def start(self) -> None:
        return None

    def refresh(self) -> None:
        return None

    def close(self) -> None:
        return None


class WindowsTray:
    """Native Windows notification-area icon and context menu without external GUI packages."""

    def __init__(
        self,
        snapshot_fn: Callable[[], TraySnapshot],
        on_action: Callable[[str], None],
        loop: asyncio.AbstractEventLoop | None = None,
    ):
        self._snapshot_fn = snapshot_fn
        self._on_action = on_action
        self._loop = loop
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._hwnd = None
        self._nid = None
        self._wndproc_ref = None
        self._closed = False

    def start(self) -> None:
        if sys.platform != "win32" or self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, daemon=True, name="computerflow-tray")
        self._thread.start()
        self._ready.wait(timeout=3.0)

    def refresh(self) -> None:
        if sys.platform == "win32" and self._hwnd and not self._closed:
            try:
                ctypes.WinDLL("user32", use_last_error=True).PostMessageW(
                    self._hwnd, 0x8002, 0, 0
                )  # WM_APP + 2
            except OSError:
                pass

    def close(self) -> None:
        self._closed = True
        if sys.platform == "win32" and self._hwnd:
            try:
                ctypes.WinDLL("user32", use_last_error=True).PostMessageW(
                    self._hwnd, 0x0010, 0, 0
                )  # WM_CLOSE
            except OSError:
                pass
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def _dispatch(self, action_id: str) -> None:
        if self._loop is not None and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._on_action, action_id)
        else:
            self._on_action(action_id)

    def _run(self) -> None:
        from ctypes import wintypes as w

        u = ctypes.WinDLL("user32", use_last_error=True)
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        s = ctypes.WinDLL("shell32", use_last_error=True)

        lresult = ctypes.c_ssize_t
        wndproc_t = ctypes.WINFUNCTYPE(lresult, w.HWND, w.UINT, w.WPARAM, w.LPARAM)

        class WNDCLASSEXW(ctypes.Structure):
            _fields_ = [
                ("cbSize", w.UINT),
                ("style", w.UINT),
                ("lpfnWndProc", wndproc_t),
                ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int),
                ("hInstance", w.HINSTANCE),
                ("hIcon", w.HICON),
                ("hCursor", w.HANDLE),
                ("hbrBackground", w.HBRUSH),
                ("lpszMenuName", w.LPCWSTR),
                ("lpszClassName", w.LPCWSTR),
                ("hIconSm", w.HICON),
            ]

        class NOTIFYICONDATAW(ctypes.Structure):
            _fields_ = [
                ("cbSize", w.DWORD),
                ("hWnd", w.HWND),
                ("uID", w.UINT),
                ("uFlags", w.UINT),
                ("uCallbackMessage", w.UINT),
                ("hIcon", w.HICON),
                ("szTip", ctypes.c_wchar * 128),
                ("dwState", w.DWORD),
                ("dwStateMask", w.DWORD),
                ("szInfo", ctypes.c_wchar * 256),
                ("uTimeoutOrVersion", w.UINT),
                ("szInfoTitle", ctypes.c_wchar * 64),
                ("dwInfoFlags", w.DWORD),
            ]

        u.DefWindowProcW.argtypes = [w.HWND, w.UINT, w.WPARAM, w.LPARAM]
        u.DefWindowProcW.restype = lresult
        u.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
        u.RegisterClassExW.restype = w.ATOM
        u.CreateWindowExW.argtypes = [
            w.DWORD,
            w.LPCWSTR,
            w.LPCWSTR,
            w.DWORD,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            w.HWND,
            w.HMENU,
            w.HINSTANCE,
            w.LPVOID,
        ]
        u.CreateWindowExW.restype = w.HWND
        u.CreatePopupMenu.restype = w.HMENU
        u.AppendMenuW.argtypes = [w.HMENU, w.UINT, ctypes.c_size_t, w.LPCWSTR]
        u.AppendMenuW.restype = w.BOOL
        u.TrackPopupMenu.argtypes = [
            w.HMENU,
            w.UINT,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            w.HWND,
            ctypes.c_void_p,
        ]
        u.TrackPopupMenu.restype = w.BOOL
        u.DestroyMenu.argtypes = [w.HMENU]
        u.DestroyMenu.restype = w.BOOL
        u.SetForegroundWindow.argtypes = [w.HWND]
        u.SetForegroundWindow.restype = w.BOOL
        u.GetCursorPos.argtypes = [ctypes.POINTER(w.POINT)]
        u.GetCursorPos.restype = w.BOOL
        u.LoadIconW.argtypes = [w.HINSTANCE, w.LPCWSTR]
        u.LoadIconW.restype = w.HICON
        u.GetMessageW.argtypes = [ctypes.POINTER(w.MSG), w.HWND, w.UINT, w.UINT]
        u.GetMessageW.restype = w.BOOL
        u.DestroyWindow.argtypes = [w.HWND]
        u.DestroyWindow.restype = w.BOOL
        u.PostQuitMessage.argtypes = [ctypes.c_int]
        s.Shell_NotifyIconW.argtypes = [w.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
        s.Shell_NotifyIconW.restype = w.BOOL
        k.GetModuleHandleW.argtypes = [w.LPCWSTR]
        k.GetModuleHandleW.restype = w.HINSTANCE

        wm_tray = 0x8001
        wm_refresh = 0x8002
        nid = NOTIFYICONDATAW()

        def update_tip() -> None:
            snap = self._snapshot_fn()
            tip = f"ComputerFlow {snap.version} – {snap.state_label}"[:127]
            nid.szTip = tip
            s.Shell_NotifyIconW(0x00000001, ctypes.byref(nid))  # NIM_MODIFY

        def show_menu(hwnd) -> None:
            snap = self._snapshot_fn()
            items = build_tray_menu(snap)
            menu = u.CreatePopupMenu()
            if not menu:
                return
            action_map: dict[int, str] = {}
            cmd_id = 100
            try:
                for item in items:
                    if item.get("separator"):
                        u.AppendMenuW(menu, 0x0800, 0, None)  # MF_SEPARATOR
                        continue
                    cmd_id += 1
                    flags = 0x0000  # MF_STRING
                    if not item.get("enabled", True):
                        flags |= 0x0001  # MF_GRAYED
                    if item.get("checked"):
                        flags |= 0x0008  # MF_CHECKED
                    action_map[cmd_id] = item["id"]
                    u.AppendMenuW(menu, flags, cmd_id, item["label"])
                pt = w.POINT()
                u.GetCursorPos(ctypes.byref(pt))
                u.SetForegroundWindow(hwnd)
                selected = u.TrackPopupMenu(menu, 0x0102, pt.x, pt.y, 0, hwnd, None)
                if selected in action_map:
                    self._dispatch(action_map[selected])
            finally:
                u.DestroyMenu(menu)

        def wndproc(hwnd, msg, wparam, lparam):
            if msg == wm_tray:
                event = lparam & 0xFFFF
                if event in {0x0202, 0x0203}:  # WM_LBUTTONUP / WM_LBUTTONDBLCLK
                    self._dispatch("open_panel")
                elif event in {0x0205, 0x007B}:  # WM_RBUTTONUP / WM_CONTEXTMENU
                    show_menu(hwnd)
                return 0
            if msg == wm_refresh:
                update_tip()
                return 0
            if msg == 0x0010:  # WM_CLOSE
                s.Shell_NotifyIconW(0x00000002, ctypes.byref(nid))  # NIM_DELETE
                u.DestroyWindow(hwnd)
                return 0
            if msg == 0x0002:  # WM_DESTROY
                u.PostQuitMessage(0)
                return 0
            return u.DefWindowProcW(hwnd, msg, wparam, lparam)

        self._wndproc_ref = wndproc_t(wndproc)
        hinst = k.GetModuleHandleW(None)
        cls_name = f"ComputerFlowTrayClass_{id(self)}"
        wc = WNDCLASSEXW(
            cbSize=ctypes.sizeof(WNDCLASSEXW),
            lpfnWndProc=self._wndproc_ref,
            hInstance=hinst,
            lpszClassName=cls_name,
        )
        u.RegisterClassExW(ctypes.byref(wc))
        hwnd = u.CreateWindowExW(
            0, cls_name, "ComputerFlowTray", 0, 0, 0, 0, 0, None, None, hinst, None
        )
        self._hwnd = hwnd
        if not hwnd:
            self._ready.set()
            return

        snap = self._snapshot_fn()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = hwnd
        nid.uID = 1
        nid.uFlags = 0x00000007  # NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid.uCallbackMessage = wm_tray
        nid.hIcon = u.LoadIconW(None, ctypes.cast(32512, w.LPCWSTR))
        nid.szTip = f"ComputerFlow {snap.version} – {snap.state_label}"[:127]
        self._nid = nid
        s.Shell_NotifyIconW(0x00000000, ctypes.byref(nid))  # NIM_ADD
        self._ready.set()

        msg = w.MSG()
        while u.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            u.TranslateMessage(ctypes.byref(msg))
            u.DispatchMessageW(ctypes.byref(msg))
        s.Shell_NotifyIconW(0x00000002, ctypes.byref(nid))  # NIM_DELETE safety


def create_tray(
    snapshot_fn: Callable[[], TraySnapshot],
    on_action: Callable[[str], None],
    *,
    enabled: bool = True,
    loop: asyncio.AbstractEventLoop | None = None,
):
    if sys.platform == "win32" and enabled:
        return WindowsTray(snapshot_fn, on_action, loop=loop)
    return NullTray()
