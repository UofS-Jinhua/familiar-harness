"""The notification-area (tray) icon of the Windows desktop app (docs/architecture.md 7.14).

Closing the window does not quit Familiar: the window goes to the taskbar and keeps running (tasks,
the desktop pet). The tray icon is how it is reached and ended: click it to bring the window back; its
menu opens the window, turns the desktop pet on or off, and quits for real.

Plain Win32 through ctypes, like the pet window: a hidden window on its own thread receives the icon's
messages; other threads only post to it.
"""

import ctypes
import logging
import threading
from ctypes import wintypes
from pathlib import Path
from typing import Callable

from familiar.server.petwin import WNDCLASSEXW, WNDPROC, _api, per_monitor_dpi

logger = logging.getLogger(__name__)

WM_CLOSE, WM_DESTROY, WM_NULL = 0x0010, 0x0002, 0x0000
WM_TRAY = 0x8010  # WM_APP + 16: the icon's mouse messages arrive as this
WM_LBUTTONUP, WM_LBUTTONDBLCLK, WM_RBUTTONUP, WM_CONTEXTMENU = 0x0202, 0x0203, 0x0205, 0x007B
NIM_ADD, NIM_DELETE = 0, 2
NIF_MESSAGE, NIF_ICON, NIF_TIP = 1, 2, 4
MF_STRING, MF_CHECKED, MF_SEPARATOR = 0x0, 0x8, 0x800
TPM_RIGHTBUTTON, TPM_RETURNCMD = 0x2, 0x100
MENU_OPEN, MENU_PET, MENU_QUIT = 1, 2, 3


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("hWnd", wintypes.HWND), ("uID", wintypes.UINT),
                ("uFlags", wintypes.UINT), ("uCallbackMessage", wintypes.UINT), ("hIcon", wintypes.HICON),
                ("szTip", wintypes.WCHAR * 128), ("dwState", wintypes.DWORD), ("dwStateMask", wintypes.DWORD),
                ("szInfo", wintypes.WCHAR * 256), ("uVersion", wintypes.UINT), ("szInfoTitle", wintypes.WCHAR * 64),
                ("dwInfoFlags", wintypes.DWORD), ("guidItem", ctypes.c_byte * 16), ("hBalloonIcon", wintypes.HICON)]


class Tray:
    """The tray icon. *pet_on* says whether the menu shows the pet as on; the callbacks run on their own thread."""

    def __init__(self, icon: Path, on_open: Callable[[], None], on_pet: Callable[[], None],
                 pet_on: Callable[[], bool], on_quit: Callable[[], None]) -> None:
        self._icon_path = icon
        self._on_open, self._on_pet, self._pet_on, self._on_quit = on_open, on_pet, pet_on, on_quit
        self._hwnd = None
        self._ready = threading.Event()
        threading.Thread(target=self._run, name="tray", daemon=True).start()
        self._ready.wait(10)

    @property
    def active(self) -> bool:
        return self._hwnd is not None

    def close(self) -> None:
        """Remove the icon (a dead process would otherwise leave it until the mouse passes over it)."""
        if self._hwnd:
            self._user32.PostMessageW(self._hwnd, WM_CLOSE, 0, 0)

    def _run(self) -> None:
        try:
            self._user32, _ = _api()
            per_monitor_dpi(self._user32)
            self._shell32 = ctypes.WinDLL("shell32")
            self._shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
            self._user32.LoadImageW.restype = wintypes.HANDLE
            self._user32.LoadImageW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT, ctypes.c_int,
                                                ctypes.c_int, wintypes.UINT]
            self._user32.CreatePopupMenu.restype = wintypes.HMENU
            self._user32.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]
            self._user32.TrackPopupMenu.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_int, ctypes.c_int,
                                                    ctypes.c_int, wintypes.HWND, wintypes.LPVOID]
            self._user32.DestroyMenu.argtypes = [wintypes.HMENU]
            self._user32.SetForegroundWindow.argtypes = [wintypes.HWND]
            self._taskbar_created = self._user32.RegisterWindowMessageW("TaskbarCreated")
            self._proc = WNDPROC(self._wndproc)  # kept: the window calls it for as long as it lives
            cls = WNDCLASSEXW(cbSize=ctypes.sizeof(WNDCLASSEXW), lpfnWndProc=self._proc, lpszClassName="FamiliarTray")
            self._user32.RegisterClassExW(ctypes.byref(cls))  # fails harmlessly if already registered
            hwnd = self._user32.CreateWindowExW(0, "FamiliarTray", "Familiar", 0, 0, 0, 0, 0, None, None, None, None)
            size = self._user32.GetSystemMetrics(49)  # SM_CXSMICON
            self._icon = self._user32.LoadImageW(None, str(self._icon_path), 1, size, size, 0x10)  # LR_LOADFROMFILE
            self._hwnd = hwnd
            if not self._add():
                raise OSError("Shell_NotifyIcon refused the icon")
        except Exception:  # no tray: closing the window then quits, as before
            logger.exception("could not create the tray icon")
            if self._hwnd:
                self._user32.DestroyWindow(self._hwnd)
            self._hwnd = None
            self._ready.set()
            return
        self._ready.set()
        message = wintypes.MSG()
        while self._user32.GetMessageW(ctypes.byref(message), None, 0, 0) > 0:
            self._user32.TranslateMessage(ctypes.byref(message))
            self._user32.DispatchMessageW(ctypes.byref(message))

    def _data(self) -> NOTIFYICONDATAW:
        data = NOTIFYICONDATAW(cbSize=ctypes.sizeof(NOTIFYICONDATAW), hWnd=self._hwnd, uID=1,
                               uFlags=NIF_MESSAGE | NIF_ICON | NIF_TIP, uCallbackMessage=WM_TRAY, hIcon=self._icon)
        data.szTip = "Familiar"
        return data

    def _add(self) -> bool:
        return bool(self._shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(self._data())))

    def _menu(self) -> None:
        user32 = self._user32
        menu = user32.CreatePopupMenu()
        user32.AppendMenuW(menu, MF_STRING, MENU_OPEN, "Open Familiar")
        user32.AppendMenuW(menu, MF_STRING | (MF_CHECKED if self._pet_on() else 0), MENU_PET, "Desktop pet")
        user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
        user32.AppendMenuW(menu, MF_STRING, MENU_QUIT, "Quit Familiar")
        point = wintypes.POINT()
        user32.GetCursorPos(ctypes.byref(point))
        user32.SetForegroundWindow(self._hwnd)  # or the menu does not close when clicking elsewhere
        chosen = user32.TrackPopupMenu(menu, TPM_RIGHTBUTTON | TPM_RETURNCMD, point.x, point.y, 0, self._hwnd, None)
        user32.PostMessageW(self._hwnd, WM_NULL, 0, 0)
        user32.DestroyMenu(menu)
        action = {MENU_OPEN: self._on_open, MENU_PET: self._on_pet, MENU_QUIT: self._on_quit}.get(chosen)
        if action:
            threading.Thread(target=action, daemon=True).start()

    def _wndproc(self, hwnd, msg, wparam, lparam):  # noqa: ANN001 — Win32 callback
        try:
            if msg == WM_TRAY:
                event = lparam & 0xFFFF
                if event in (WM_LBUTTONUP, WM_LBUTTONDBLCLK):
                    threading.Thread(target=self._on_open, daemon=True).start()
                elif event in (WM_RBUTTONUP, WM_CONTEXTMENU):
                    self._menu()
                return 0
            if msg == self._taskbar_created:  # Explorer restarted: the icon has to be added again
                self._add()
                return 0
            if msg == WM_CLOSE:
                self._shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(self._data()))
                self._user32.DestroyWindow(hwnd)
                return 0
            if msg == WM_DESTROY:
                self._hwnd = None
                self._user32.PostQuitMessage(0)
                return 0
        except Exception:
            logger.exception("tray icon")
            return 0
        return self._user32.DefWindowProcW(hwnd, msg, wparam, lparam)
