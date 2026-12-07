"""The desktop pet's window on Windows: a layered popup with per-pixel alpha (docs/architecture.md 7.14).

WebView2 composites its page over an opaque background, so a "transparent" pywebview window shows a
dark box around the pet here. This window is plain Win32 instead: its own thread and message loop,
WS_EX_LAYERED, always on top, never activated, not on the taskbar. Each frame is drawn with GDI+
(System.Drawing, which pywebview already loads through pythonnet) and handed to UpdateLayeredWindow.
Dragging is the system's (the whole window answers as a caption); double-click opens the app,
right-click turns the pet off (the same switch as the status bar's).
"""

import ctypes
import logging
import threading
from ctypes import wintypes
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger(__name__)

SCALE = 0.8  # a 192x208 cell at 100% display scaling shows at 154x166
BUBBLE = 26  # the label's band above the pet, at 100%
LABELS = {"thinking": "Thinking…", "coding": "Coding…", "waiting": "Needs you", "done": "Done!", "failed": "Failed"}
BUBBLE_COLORS = {"done": (46, 139, 87), "failed": (192, 57, 43), "waiting": (185, 119, 14)}
ICON = Path(__file__).resolve().parent / "static" / "icon.png"  # stands in when there is no pet
POLL_MS = 300

WM_DESTROY, WM_CLOSE, WM_TIMER, WM_NCHITTEST = 0x0002, 0x0010, 0x0113, 0x0084
WM_MOUSEACTIVATE, WM_NCLBUTTONDBLCLK, WM_NCRBUTTONUP = 0x0021, 0x00A3, 0x00A5
WM_SHOW_PET, WM_HIDE_PET = 0x8001, 0x8002  # WM_APP + n
HTCAPTION, MA_NOACTIVATE = 2, 3
WS_POPUP = 0x80000000
WS_EX_LAYERED, WS_EX_TOPMOST, WS_EX_TOOLWINDOW, WS_EX_NOACTIVATE = 0x80000, 0x8, 0x80, 0x08000000
SW_HIDE, SW_SHOWNOACTIVATE, ULW_ALPHA, AC_SRC_ALPHA = 0, 4, 2, 1
TIMER_FRAME, TIMER_POLL = 1, 2

LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("style", wintypes.UINT), ("lpfnWndProc", WNDPROC),
                ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int), ("hInstance", wintypes.HINSTANCE),
                ("hIcon", wintypes.HICON), ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HBRUSH),
                ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR), ("hIconSm", wintypes.HICON)]


class BLENDFUNCTION(ctypes.Structure):
    _fields_ = [("BlendOp", ctypes.c_byte), ("BlendFlags", ctypes.c_byte), ("SourceConstantAlpha", ctypes.c_ubyte),
                ("AlphaFormat", ctypes.c_byte)]


def _api() -> tuple[Any, Any]:
    user32, gdi32 = ctypes.WinDLL("user32", use_last_error=True), ctypes.WinDLL("gdi32")
    user32.DefWindowProcW.restype = LRESULT
    user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                                       ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.HWND,
                                       wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID]
    user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
    user32.UpdateLayeredWindow.argtypes = [wintypes.HWND, wintypes.HDC, ctypes.POINTER(wintypes.POINT),
                                           ctypes.POINTER(wintypes.SIZE), wintypes.HDC, ctypes.POINTER(wintypes.POINT),
                                           wintypes.COLORREF, ctypes.POINTER(BLENDFUNCTION), wintypes.DWORD]
    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.SetTimer.argtypes = [wintypes.HWND, ctypes.c_size_t, wintypes.UINT, wintypes.LPVOID]
    user32.KillTimer.argtypes = [wintypes.HWND, ctypes.c_size_t]
    user32.GetDC.restype = wintypes.HDC
    user32.GetDC.argtypes = [wintypes.HWND]
    user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    user32.GetDpiForWindow.argtypes = [wintypes.HWND]
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.DestroyWindow.argtypes = [wintypes.HWND]
    user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
    gdi32.CreateCompatibleDC.restype = wintypes.HDC
    gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
    gdi32.SelectObject.restype = wintypes.HGDIOBJ
    gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    gdi32.DeleteDC.argtypes = [wintypes.HDC]
    return user32, gdi32


def per_monitor_dpi(user32: Any) -> None:
    """Make this thread's windows DPI-aware, whatever the process is yet: the pet starts before pywebview
    sets the process's awareness, and an unaware window gets scaled, blurry pixels and logical coordinates."""
    try:
        user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))  # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2
    except AttributeError:  # before Windows 10 1607
        pass


def load_image(path: Path) -> Any:
    """A System.Drawing bitmap of *path*. GDI+ reads PNG. Windows' own WebP decoder drops the alpha
    channel, so a WebP sheet (Codex pets come as WebP) is converted with Pillow, when it is installed."""
    import clr  # pythonnet, which pywebview brings on Windows

    clr.AddReference("System.Drawing")
    from System.Drawing import Bitmap

    if path.suffix.lower() != ".webp":
        return Bitmap(str(path))
    import io

    from PIL import Image  # not a dependency: without it a WebP pet cannot be shown here
    from System.IO import MemoryStream

    data = io.BytesIO()
    with Image.open(path) as image:
        image.convert("RGBA").save(data, format="PNG")
    return Bitmap(MemoryStream(data.getvalue()))


class NativePet:
    """The pet window. *source* says what to show: (snapshot from PetTracker, pet from find_pets or None).
    *on_open* runs on a double-click, *on_dismiss* on a right-click. show / hide / close may be called from any thread."""

    def __init__(self, source: Callable[[], tuple[dict[str, Any], dict[str, Any] | None]],
                 on_open: Callable[[], None], position: list[int] | None = None,
                 on_dismiss: Callable[[], None] | None = None) -> None:
        self._source, self._on_open, self._position = source, on_open, position
        self._on_dismiss = on_dismiss
        self._hwnd = None
        self._ready = threading.Event()
        self._images: dict[tuple[str, float], Any] = {}
        self._shown = ("", "", "")  # pet, state, label being animated
        self._frame = 0
        self._pet: dict[str, Any] | None = None
        self._state: dict[str, Any] = {"state": "idle"}
        threading.Thread(target=self._run, name="desktop-pet", daemon=True).start()
        self._ready.wait(10)

    # Called from other threads: the window's own thread does the work.
    def show(self) -> None:
        if self._hwnd:
            self._user32.PostMessageW(self._hwnd, WM_SHOW_PET, 0, 0)

    def hide(self) -> None:
        if self._hwnd:
            self._user32.PostMessageW(self._hwnd, WM_HIDE_PET, 0, 0)

    def close(self) -> None:
        if self._hwnd:
            self._user32.PostMessageW(self._hwnd, WM_CLOSE, 0, 0)

    def position(self) -> list[int] | None:
        rect = wintypes.RECT()
        if self._hwnd and self._user32.GetWindowRect(self._hwnd, ctypes.byref(rect)):
            return [rect.left, rect.top]
        return None

    # The window's thread.
    def _run(self) -> None:
        try:
            import clr  # pythonnet, which pywebview brings on Windows

            clr.AddReference("System.Drawing")
            self._user32, self._gdi32 = _api()
            per_monitor_dpi(self._user32)
            self._proc = WNDPROC(self._wndproc)  # kept: the window calls it for as long as it lives
            cls = WNDCLASSEXW(cbSize=ctypes.sizeof(WNDCLASSEXW), lpfnWndProc=self._proc,
                              lpszClassName="FamiliarPet")
            self._user32.RegisterClassExW(ctypes.byref(cls))  # fails harmlessly if already registered
            self._hwnd = self._user32.CreateWindowExW(
                WS_EX_LAYERED | WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE, "FamiliarPet",
                "Familiar pet", WS_POPUP, 0, 0, 1, 1, None, None, None, None)
        except Exception:  # no window: the pet just never shows
            logger.exception("could not create the desktop pet window")
            self._ready.set()
            return
        self._ready.set()
        message = wintypes.MSG()
        while self._user32.GetMessageW(ctypes.byref(message), None, 0, 0) > 0:
            self._user32.TranslateMessage(ctypes.byref(message))
            self._user32.DispatchMessageW(ctypes.byref(message))

    def _wndproc(self, hwnd, msg, wparam, lparam):  # noqa: ANN001 — Win32 callback
        try:
            if msg == WM_NCHITTEST:
                return HTCAPTION  # drag it anywhere
            if msg == WM_MOUSEACTIVATE:
                return MA_NOACTIVATE
            if msg == WM_NCLBUTTONDBLCLK:
                threading.Thread(target=self._on_open, daemon=True).start()
                return 0
            if msg == WM_NCRBUTTONUP:
                if self._on_dismiss:
                    threading.Thread(target=self._on_dismiss, daemon=True).start()
                return 0
            if msg == WM_SHOW_PET:
                self._place()
                self._poll(force=True)
                self._user32.ShowWindow(hwnd, SW_SHOWNOACTIVATE)
                self._user32.SetTimer(hwnd, TIMER_POLL, POLL_MS, None)
                return 0
            if msg == WM_HIDE_PET:
                self._put_away()
                return 0
            if msg == WM_TIMER:
                if wparam == TIMER_POLL:
                    self._poll()
                elif wparam == TIMER_FRAME:
                    self._next_frame()
                return 0
            if msg == WM_CLOSE:
                self._user32.DestroyWindow(hwnd)
                return 0
            if msg == WM_DESTROY:
                self._hwnd = None
                self._user32.PostQuitMessage(0)
                return 0
        except Exception:  # a drawing error must not take the message loop down
            logger.exception("desktop pet")
            return 0
        return self._user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _put_away(self) -> None:
        self._user32.KillTimer(self._hwnd, TIMER_POLL)
        self._user32.KillTimer(self._hwnd, TIMER_FRAME)
        self._user32.ShowWindow(self._hwnd, SW_HIDE)
        self._shown = ("", "", "")

    def _scale(self) -> float:
        dpi = self._user32.GetDpiForWindow(self._hwnd) or 96
        return dpi / 96

    def _size(self) -> tuple[int, int, int]:
        """Window width, height and the bubble band's height, in pixels."""
        scale = self._scale()
        cell = self._pet["cell"] if self._pet else (192, 208)
        return round(cell[0] * SCALE * scale), round((cell[1] * SCALE + BUBBLE) * scale), round(BUBBLE * scale)

    def _place(self) -> None:
        """Where it was left (if that is still on a screen), or the bottom right of the main screen's work area."""
        width, height, _ = self._size()
        metric = self._user32.GetSystemMetrics
        left, top = metric(76), metric(77)  # SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN: all screens together
        right, bottom = left + metric(78), top + metric(79)
        if self._position is not None:
            x, y = self._position
            if not (left <= x <= right - width // 2 and top <= y <= bottom - height // 2):
                self._position = None  # that screen is gone
        if self._position is None:
            area = wintypes.RECT()
            self._user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(area), 0)  # SPI_GETWORKAREA
            self._position = [area.right - width - 16, area.bottom - height - 8]

    def _poll(self, force: bool = False) -> None:
        self._state, self._pet = self._source()
        label = LABELS.get(self._state["state"], "")
        if label and self._state.get("tool"):
            label = f"{label} {self._state['tool']}"
        shown = ((self._pet or {}).get("id", ""), self._state["state"], label)
        if force or shown != self._shown:
            self._shown, self._frame = shown, 0
            self._user32.KillTimer(self._hwnd, TIMER_FRAME)
            self._next_frame()

    def _row(self) -> dict[str, Any]:
        if self._pet is None:  # the icon: bob gently, faster while working
            fast = self._state["state"] in ("coding", "waiting", "done")
            return {"row": 0, "durations": [90 if fast else 180] * 8}
        rows = self._pet["rows"]
        return rows.get(self._state["state"]) or rows["idle"]

    def _next_frame(self) -> None:
        row = self._row()
        self._frame %= len(row["durations"])
        self._draw()
        self._user32.SetTimer(self._hwnd, TIMER_FRAME, row["durations"][self._frame], None)
        self._frame += 1

    def _image(self, path: Path) -> Any:
        """The decoded image, or None when it cannot be read (then the icon stands in)."""
        key = (str(path), path.stat().st_mtime)
        if key not in self._images:
            try:
                image = load_image(path)
            except Exception as e:
                logger.warning("desktop pet: cannot read %s (%s)", path, e)
                image = None
            self._images = {**({k: v for k, v in self._images.items() if v is not None and k[0] == str(ICON)}),
                            key: image}  # the icon and one sheet
        return self._images[key]

    def _draw(self) -> None:
        from System.Drawing import Bitmap, Color, Font, FontStyle, Graphics, GraphicsUnit, Rectangle, RectangleF
        from System.Drawing import SolidBrush, StringAlignment, StringFormat, StringTrimming
        from System.Drawing.Drawing2D import GraphicsPath, InterpolationMode, PixelOffsetMode, SmoothingMode
        from System.Drawing.Imaging import PixelFormat
        from System.Drawing.Text import TextRenderingHint

        width, height, band = self._size()
        canvas = Bitmap(width, height, PixelFormat.Format32bppPArgb)
        g = Graphics.FromImage(canvas)
        g.Clear(Color.Transparent)
        g.InterpolationMode = InterpolationMode.HighQualityBicubic
        g.PixelOffsetMode = PixelOffsetMode.HighQuality
        g.SmoothingMode = SmoothingMode.AntiAlias
        g.TextRenderingHint = TextRenderingHint.AntiAliasGridFit  # ClearType needs an opaque background
        sheet = self._image(self._pet["sheet"]) if self._pet is not None else None
        if sheet is not None:
            cell_w, cell_h = self._pet["cell"]
            row = self._row()
            column = self._frame % len(row["durations"])
            g.DrawImage(sheet, Rectangle(0, band, width, height - band),
                        column * cell_w, row["row"] * cell_h, cell_w, cell_h, GraphicsUnit.Pixel)
        elif ICON.is_file() and (icon := self._image(ICON)) is not None:
            side = round(width * 0.62)
            lift = round(abs(4 - self._frame % 8) * self._scale() * 1.5)
            g.DrawImage(icon, Rectangle((width - side) // 2, height - side - 8 - lift, side, side))
        label = self._shown[2]
        if label:
            scale = self._scale()
            font = Font("Segoe UI", 12.0 * scale, FontStyle.Regular, GraphicsUnit.Pixel)
            size = g.MeasureString(label, font)
            box_w = min(width - 2, int(size.Width + 18 * scale))
            box_h = int(20 * scale)
            left, top, radius = (width - box_w) // 2, band - box_h - int(3 * scale), box_h // 2
            path = GraphicsPath()
            path.AddArc(left, top, box_h, box_h, 90, 180)
            path.AddArc(left + box_w - box_h, top, box_h, box_h, 270, 180)
            path.CloseFigure()
            r, gr, b = BUBBLE_COLORS.get(self._state["state"], (40, 40, 48))
            g.FillPath(SolidBrush(Color.FromArgb(232, r, gr, b)), path)
            centered = StringFormat()
            centered.Alignment = centered.LineAlignment = StringAlignment.Center
            centered.Trimming = StringTrimming.EllipsisCharacter
            g.DrawString(label, font, SolidBrush(Color.White), RectangleF(left + 4, top, box_w - 8, box_h), centered)
            path.Dispose()
            font.Dispose()
        g.Dispose()
        self._present(canvas, width, height)
        canvas.Dispose()

    def _present(self, canvas: Any, width: int, height: int) -> None:
        from System.Drawing import Color

        user32, gdi32 = self._user32, self._gdi32
        bitmap = wintypes.HBITMAP(canvas.GetHbitmap(Color.FromArgb(0)).ToInt64())
        screen = user32.GetDC(None)
        memory = gdi32.CreateCompatibleDC(screen)
        old = gdi32.SelectObject(memory, bitmap)
        rect = wintypes.RECT()
        if user32.IsWindowVisible(self._hwnd) and user32.GetWindowRect(self._hwnd, ctypes.byref(rect)):
            self._position = [rect.left, rect.top]  # where the user dragged it
        point = wintypes.POINT(*self._position)
        blend = BLENDFUNCTION(0, 0, 255, AC_SRC_ALPHA)
        user32.UpdateLayeredWindow(self._hwnd, screen, ctypes.byref(point), ctypes.byref(wintypes.SIZE(width, height)),
                                   memory, ctypes.byref(wintypes.POINT(0, 0)), 0, ctypes.byref(blend), ULW_ALPHA)
        gdi32.SelectObject(memory, old)
        gdi32.DeleteDC(memory)
        user32.ReleaseDC(None, screen)
        gdi32.DeleteObject(bitmap)
