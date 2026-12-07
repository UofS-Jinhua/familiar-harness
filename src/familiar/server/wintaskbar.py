"""The desktop window's taskbar identity on Windows: its own button, icon and pinning.

The window belongs to pythonw.exe. Without an AppUserModelID of its own Windows groups it with
Python and shows Python's icon on the taskbar. With one, the taskbar shows the window's icon; the
window's relaunch properties then say what a pinned button starts, under which name and icon.
"""

import ctypes
import logging
import sys
from ctypes import wintypes
from pathlib import Path

logger = logging.getLogger(__name__)

APP_ID = "Familiar.Desktop"
_APP_USER_MODEL = "{9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3}"
PKEY_RELAUNCH_COMMAND, PKEY_RELAUNCH_ICON, PKEY_RELAUNCH_NAME, PKEY_ID = 2, 3, 4, 5
VT_LPWSTR = 31


def set_app_id() -> None:
    """Give this process its own taskbar group (call before the window is created)."""
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_ID)
    except (AttributeError, OSError):
        pass


class GUID(ctypes.Structure):
    _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD), ("Data3", wintypes.WORD),
                ("Data4", ctypes.c_ubyte * 8)]


class PROPERTYKEY(ctypes.Structure):
    _fields_ = [("fmtid", GUID), ("pid", wintypes.DWORD)]


class PROPVARIANT(ctypes.Structure):
    _fields_ = [("vt", wintypes.USHORT), ("reserved", wintypes.USHORT * 3), ("value", ctypes.c_void_p),
                ("padding", ctypes.c_void_p)]


def _guid(text: str) -> GUID:
    guid = GUID()
    ctypes.windll.ole32.CLSIDFromString(ctypes.c_wchar_p(text), ctypes.byref(guid))
    return guid


def relaunch_command() -> str:
    """What a pinned button runs: this interpreter, windowless, opening the UI."""
    exe = Path(sys.executable)
    windowless = exe.with_name("pythonw.exe")
    return f'"{windowless if windowless.is_file() else exe}" -m familiar.cli.main ui'


def _write(store: ctypes.c_void_p, values: dict[int, str]) -> None:
    """Set string properties of the AppUserModel family on an IPropertyStore, commit, release it."""
    vtable = ctypes.cast(ctypes.cast(store, ctypes.POINTER(ctypes.c_void_p))[0], ctypes.POINTER(ctypes.c_void_p))
    set_value = ctypes.WINFUNCTYPE(ctypes.HRESULT, ctypes.c_void_p, ctypes.POINTER(PROPERTYKEY),
                                   ctypes.POINTER(PROPVARIANT))(vtable[6])
    commit = ctypes.WINFUNCTYPE(ctypes.HRESULT, ctypes.c_void_p)(vtable[7])
    release = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vtable[2])
    try:
        # The relaunch command and its name and icon are read together with the ID, so the ID goes last.
        for pid in sorted(values, key=lambda p: p == PKEY_ID):
            text = ctypes.create_unicode_buffer(values[pid])
            variant = PROPVARIANT(vt=VT_LPWSTR, value=ctypes.cast(text, ctypes.c_void_p).value)
            set_value(store, ctypes.byref(PROPERTYKEY(_guid(_APP_USER_MODEL), pid)), ctypes.byref(variant))
        commit(store)
    finally:
        release(store)


IID_PROPERTY_STORE = "{886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99}"


def describe_window(hwnd: int, icon: Path | None) -> None:
    """Set the window's AppUserModelID and what pinning it starts; call it on the window's thread."""
    store = ctypes.c_void_p()
    shell32 = ctypes.windll.shell32
    shell32.SHGetPropertyStoreForWindow.argtypes = [wintypes.HWND, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)]
    if shell32.SHGetPropertyStoreForWindow(hwnd, ctypes.byref(_guid(IID_PROPERTY_STORE)), ctypes.byref(store)) or not store:
        raise OSError("no property store for the window")
    values = {PKEY_ID: APP_ID, PKEY_RELAUNCH_COMMAND: relaunch_command(), PKEY_RELAUNCH_NAME: "Familiar"}
    if icon is not None and icon.is_file():
        values[PKEY_RELAUNCH_ICON] = str(icon)
    _write(store, values)


def tag_shortcut(path: str | Path) -> None:
    """Give a shortcut the window's AppUserModelID, so a pinned shortcut and the window share a button."""
    ole32, shell32 = ctypes.windll.ole32, ctypes.windll.shell32
    ole32.CoInitialize(None)
    store = ctypes.c_void_p()
    shell32.SHGetPropertyStoreFromParsingName.argtypes = [ctypes.c_wchar_p, ctypes.c_void_p, ctypes.c_int,
                                                         ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)]
    GPS_READWRITE = 2
    result = shell32.SHGetPropertyStoreFromParsingName(str(Path(path).resolve()), None, GPS_READWRITE,
                                                       ctypes.byref(_guid(IID_PROPERTY_STORE)), ctypes.byref(store))
    if result or not store:
        raise OSError(f"cannot open the properties of {path} ({result:#x})")
    _write(store, {PKEY_ID: APP_ID})


def label(window, icon: Path | None) -> None:
    """``describe_window`` for a pywebview window on the WinForms backend; failures only get logged."""
    form = getattr(window, "native", None)
    if form is None:
        return
    from System import Action  # pythonnet, which pywebview's Windows backend runs on

    def on_ui_thread() -> None:
        try:
            describe_window(form.Handle.ToInt64(), icon)
        except Exception:
            logger.exception("taskbar properties")

    try:
        form.Invoke(Action(on_ui_thread))
    except Exception:
        logger.exception("taskbar properties")
