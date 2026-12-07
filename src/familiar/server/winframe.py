"""One title bar on Windows: the system caption goes, the page's title bar takes its place.

The window keeps its normal style (resize borders, shadow, snapping, rounded corners on Windows 11);
only the caption is folded into the client area by answering ``WM_NCCALCSIZE``. The page marks its
title bar with the CSS ``app-region: drag``, which WebView2 turns into a real caption (drag, double
click to maximize, Aero snap, right-click system menu) once its non-client region support is on.
Without that support (an old WebView2 runtime) nothing is changed and the system title bar stays.
"""

import ctypes
import logging
from ctypes import wintypes

logger = logging.getLogger(__name__)

WM_NCCALCSIZE = 0x0083
WM_NCHITTEST = 0x0084
HTCLIENT, HTCAPTION, HTSYSMENU, HTMINBUTTON, HTMAXBUTTON, HTTOP, HTCLOSE, HTHELP = 1, 2, 3, 8, 9, 12, 20, 21
SWP_NOSIZE, SWP_NOMOVE, SWP_NOZORDER, SWP_NOACTIVATE, SWP_FRAMECHANGED = 0x1, 0x2, 0x4, 0x10, 0x20
SUBCLASS_ID = 0x4C41  # "LA"
TITLEBAR_CSS_PX = 35  # .titlebar's height in styles.css
RESIZE_EDGE = 5  # pixels at the top that still resize, as the bottom and sides do


class NCCALCSIZE_PARAMS(ctypes.Structure):
    _fields_ = [("rgrc", wintypes.RECT * 3), ("lppos", ctypes.c_void_p)]


LRESULT = ctypes.c_ssize_t
SUBCLASSPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
                                  ctypes.c_size_t, ctypes.c_size_t)

_procs: list = []  # the callbacks must outlive the windows that call them


def _api():
    user32, comctl32 = ctypes.windll.user32, ctypes.windll.comctl32
    comctl32.SetWindowSubclass.argtypes = [wintypes.HWND, SUBCLASSPROC, ctypes.c_size_t, ctypes.c_size_t]
    comctl32.SetWindowSubclass.restype = wintypes.BOOL
    comctl32.DefSubclassProc.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    comctl32.DefSubclassProc.restype = LRESULT
    user32.IsZoomed.argtypes = [wintypes.HWND]
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.GetDpiForWindow.argtypes = [wintypes.HWND]
    user32.GetDpiForWindow.restype = wintypes.UINT
    user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                    ctypes.c_int, wintypes.UINT]
    return user32, comctl32


def _signed16(value: int) -> int:
    value &= 0xFFFF
    return value - 0x10000 if value & 0x8000 else value


def _subclass(hwnd: int) -> None:
    user32, comctl32 = _api()

    def proc(hwnd, msg, wparam, lparam, _id, _data):
        try:
            if msg == WM_NCCALCSIZE and wparam:
                params = NCCALCSIZE_PARAMS.from_address(lparam)
                top, left = params.rgrc[0].top, params.rgrc[0].left
                result = comctl32.DefSubclassProc(hwnd, msg, wparam, lparam)
                # Keep the side and bottom borders the system computed; drop the caption. A maximized
                # window hangs its border off the screen, so its top is inset by the same amount.
                params.rgrc[0].top = top + (params.rgrc[0].left - left if user32.IsZoomed(hwnd) else 0)
                return result
            if msg == WM_NCHITTEST:
                hit = comctl32.DefSubclassProc(hwnd, msg, wparam, lparam)
                if hit in (HTSYSMENU, HTMINBUTTON, HTMAXBUTTON, HTCLOSE, HTHELP):
                    return HTCAPTION  # the system's buttons are hidden under the page's own
                if hit == HTCLIENT:
                    rect = wintypes.RECT()
                    user32.GetWindowRect(hwnd, ctypes.byref(rect))
                    y = _signed16(lparam >> 16) - rect.top
                    scale = user32.GetDpiForWindow(hwnd) / 96
                    if y < RESIZE_EDGE * scale and not user32.IsZoomed(hwnd):
                        return HTTOP
                    if y < TITLEBAR_CSS_PX * scale:
                        return HTCAPTION
                return hit
        except Exception:  # never let an exception cross into the window procedure
            logger.exception("window frame")
        return comctl32.DefSubclassProc(hwnd, msg, wparam, lparam)

    callback = SUBCLASSPROC(proc)
    _procs.append(callback)
    if not comctl32.SetWindowSubclass(hwnd, callback, SUBCLASS_ID, 0):
        raise OSError("SetWindowSubclass failed")
    user32.SetWindowPos(hwnd, None, 0, 0, 0, 0,
                        SWP_FRAMECHANGED | SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE)


def install(window) -> bool:
    """Fold *window*'s caption into the page; ``True`` when done (call it before the page loads).

    *window* is a pywebview window on the WinForms/WebView2 backend, already shown.
    """
    form = getattr(window, "native", None)
    if form is None or getattr(form, "webview", None) is None:
        return False
    from System import Action  # pythonnet, which pywebview's Windows backend runs on

    done: list[bool] = []

    def on_ui_thread() -> None:
        try:
            # Turns `app-region: drag` on; takes effect from the next navigation.
            form.webview.CoreWebView2.Settings.IsNonClientRegionSupportEnabled = True
        except Exception as e:  # a WebView2 runtime without it: keep the system title bar
            logger.info("no custom title bar: %s", e, exc_info=True)
            return
        _subclass(form.Handle.ToInt64())
        done.append(True)

    try:
        form.Invoke(Action(on_ui_thread))
    except Exception:
        logger.exception("no custom title bar")
        return False
    return bool(done)
