"""``fam ui``: serve the UI locally and show it in a desktop window (pywebview) or a browser."""

import logging
import os
import socket
import sys
import threading
import time
import webbrowser
from pathlib import Path
from urllib.parse import quote

import uvicorn

from familiar import processes
from familiar.server.app import create_app

logger = logging.getLogger(__name__)

# The repository's icon (the shortcut uses it too); absent when the package is installed some other way.
ICON = Path(__file__).resolve().parents[3] / "assets" / "familiar.ico"


def free_port(host: str) -> int:
    with socket.socket() as s:
        s.bind((host, 0))
        return s.getsockname()[1]


class DesktopBridge:
    """Methods the page can call as ``window.pywebview.api.<name>()`` inside the desktop window.

    pywebview leaves out names that start with "_", so the attributes below stay private.
    """

    def __init__(self) -> None:
        self._window = None
        self._custom_frame = False
        self._shell = None

    def pick_folder(self) -> str | None:
        import webview

        chosen = webview.windows[0].create_file_dialog(webview.FileDialog.FOLDER)
        return chosen[0] if chosen else None

    def window_frame(self) -> bool:
        """Whether the system title bar is gone, so the page must draw the window's buttons."""
        return self._custom_frame

    def window_maximized(self) -> bool:
        form = getattr(self._window, "native", None)
        return form is not None and str(form.WindowState) == "Maximized"

    def window_minimize(self) -> None:
        self._window.minimize()

    def window_toggle_maximize(self) -> bool:
        """Maximize or restore; returns whether the window is now maximized."""
        if self.window_maximized():
            self._window.restore()
        else:
            self._window.maximize()
        return self.window_maximized()

    def window_close(self) -> None:
        """Use the same close policy as the system's window controls."""
        self._window.destroy()

    def window_quit(self) -> None:
        """Quit Familiar for real (the command palette's "Quit")."""
        if self._shell is not None:
            self._shell.quit()
        else:
            self._window.destroy()


class PetBridge:
    """Methods the pet page can call (``window.pywebview.api``), where the pet is a web page."""

    def __init__(self, open_main) -> None:
        self._open_main = open_main

    def show_main(self) -> None:
        """Bring the main window back (double-click on the pet)."""
        self._open_main()


class DesktopPet:
    """The desktop pet (server/pet.py), shown whenever the setting ``pet_enabled`` is on (the default),
    whether the main window is in front, behind, minimized or hidden in the tray; off, it never shows.
    The switch is in the status bar, the tray menu and Settings; a change from any of them reaches
    ``apply`` (create_app's settings listeners). Where the pet was dragged is kept (``pet_position``).

    On Windows it is a native layered window (petwin.py): a WebView2 page cannot be transparent there.
    Elsewhere it is pet.html in a frameless, transparent, always-on-top pywebview window.
    """

    SIZE = (176, 206)  # the web page's window

    def __init__(self, main, url: str, store, tracker, open_main, change_settings) -> None:
        self._store, self._tracker, self._change = store, tracker, change_settings
        self._shown = False
        self._lock = threading.Lock()
        self._pets: tuple[float, list] = (0.0, [])
        saved = store.settings().get("pet_position")
        position = [int(v) for v in saved] if isinstance(saved, list) and len(saved) == 2 else None
        if sys.platform == "win32":
            from familiar.server.petwin import NativePet

            self._native = NativePet(self._now, open_main, position,
                                     on_dismiss=lambda: self._change({"pet_enabled": False}), on_poke=tracker.poke)
            self.window = None
        else:
            import webview

            self._native = None
            x, y = position or (None, None)
            self.window = webview.create_window("Familiar pet", url.replace("/#", "/pet.html#", 1),
                                                js_api=PetBridge(open_main), width=self.SIZE[0],
                                                height=self.SIZE[1], x=x, y=y, resizable=False, frameless=True,
                                                easy_drag=True, transparent=True, on_top=True, shadow=False,
                                                focus=False, hidden=True)
            main.events.shown += self.apply

    def _now(self):
        """What the native window shows: the tracker's state and the pet for its model (pets re-listed every 5 s)."""
        from familiar.server.pet import choose, find_pets

        settings = self._store.settings()
        if time.monotonic() - self._pets[0] > 5:
            self._pets = (time.monotonic(), find_pets(settings.get("pet_dir") or None))
        state = self._tracker.snapshot()
        return state, choose(self._pets[1], state["family"], settings.get("pet_default"))

    def enabled(self) -> bool:
        return self._store.settings().get("pet_enabled", True) is not False

    def toggle(self) -> None:
        """Flip the switch (the tray menu): the same setting the status bar and Settings change."""
        self._change({"pet_enabled": not self.enabled()})  # reaches apply() through the settings listeners

    def apply(self, *_args) -> None:
        """Show or hide the pet to match the setting."""
        with self._lock:
            want = self.enabled()
            if want == self._shown:
                return
            self._shown = want
            if want:
                self._pets = (0.0, [])  # the user may have changed the pets folder meanwhile
                self._native.show() if self._native else self.window.show()
                return
            position = self._native.position() if self._native else [self.window.x, self.window.y]
            self._native.hide() if self._native else self.window.hide()
        if position:
            self._store.save_settings({"pet_position": position})

    def close(self) -> None:
        """The app quits: the pet goes too (a hidden pywebview window would keep the app running)."""
        position = self._native.position() if self._native and self._shown else None
        if position:
            self._store.save_settings({"pet_position": position})
        try:
            self._native.close() if self._native else self.window.destroy()
        except Exception:  # already gone
            pass


class DesktopShell:
    """The Windows close policy, tray, and desktop pet."""

    def __init__(self, main, url: str, app) -> None:
        self._main = main
        self._store, self._runner = app.state.store, app.state.runner
        self._quitting = False
        self._close_pending = threading.Lock()
        self.pet = DesktopPet(main, url, app.state.store, app.state.pet, self.open_main, app.state.change_settings)
        app.state.settings_listeners.append(lambda values: "pet_enabled" in values and self.pet.apply())
        self.tray = None
        if sys.platform == "win32":
            from familiar.server.tray import Tray

            tray = Tray(ICON, self.open_main, self.pet.toggle, self.pet.enabled, self.quit)
            self.tray = tray if tray.active else None
            main.events.before_show += self._bind_close
        main.events.closed += self.on_closed
        if sys.platform == "win32":  # the native pet needs no GUI loop; the web one shows with the main window
            self.pet.apply()

    def open_main(self) -> None:
        form = self._main.native
        if sys.platform != "win32" or (form is not None and str(form.WindowState) == "Minimized"):
            self._main.restore()
        self._main.show()

    def _bind_close(self) -> None:
        self._main.native.FormClosing += self._on_closing

    def _on_closing(self, sender, event) -> None:
        # A direct WM_CLOSE can arrive without a reason. System shutdown and logoff have their own reason.
        if self._quitting or str(event.CloseReason) not in ("UserClosing", "None"):
            return
        event.Cancel = True
        if self._close_pending.acquire(blocking=False):
            threading.Thread(target=self._close_window, name="window-close", daemon=True).start()

    def _close_window(self) -> None:
        try:
            settings = self._store.settings()
            behavior = settings.get("window_close_behavior")
            can_hide = self.tray is not None and self.tray.active
            if behavior == "tray" and can_hide:
                self._main.hide()
                return
            background = len(processes.running(owner_pid=os.getpid()))
            busy = self._runner.running_chat() is not None
            if behavior != "ask" and not (busy or background):
                self._exit()
                return

            from familiar.server.winclose import confirm_close

            self.open_main()
            choice = confirm_close(self._main.native, busy, background, can_hide, settings.get("language") == "zh-Hans")
            if choice == "tray" and self.tray is not None and self.tray.active:
                self._main.hide()
            elif choice == "quit":
                self._exit()
        except Exception:
            logger.exception("could not close the desktop window")
        finally:
            self._close_pending.release()

    def quit(self) -> None:
        if not self._close_pending.acquire(blocking=False):
            return  # The existing close dialog owns this decision.
        try:
            self._exit()
        finally:
            self._close_pending.release()

    def _exit(self) -> None:
        self._quitting = True
        try:
            self._main.destroy()
        except Exception:
            self._quitting = False
            raise

    def on_closed(self) -> None:
        self.pet.close()
        if self.tray:
            self.tray.close()


def start_server(host: str, port: int, token: str, desktop: bool = False) -> tuple[uvicorn.Server, threading.Thread]:
    """Run the server in a background thread and wait until it accepts connections."""
    server = uvicorn.Server(uvicorn.Config(create_app(token, desktop=desktop), host=host, port=port,
                                           log_level="warning"))
    thread = threading.Thread(target=server.run, name="familiar-server", daemon=True)
    thread.start()
    deadline = time.monotonic() + 20
    while not server.started:
        if not thread.is_alive() or time.monotonic() > deadline:
            raise RuntimeError(f"the server did not start on {host}:{port}")
        time.sleep(0.05)
    return server, thread


def open_window(url: str, debug: bool, app=None) -> None:
    """Show *url* in a desktop window until it is closed.

    On Windows the page's title bar replaces the system one (winframe.py). That needs a setting
    which only applies from the next navigation, so the window opens on a blank page and goes to
    *url* once the frame is in place.
    """
    import webview

    bridge = DesktopBridge()
    custom = sys.platform == "win32"
    if custom:
        from familiar.server import wintaskbar

        wintaskbar.set_app_id()
    theme = app.state.store.settings().get("theme") if app is not None else None
    dark = theme == "dark" or (theme != "light" and custom and system_dark())
    background = "#1f1f1f" if dark else "#f6f1e7"
    blank = (f'<!doctype html><meta name="color-scheme" content="{"dark" if dark else "light"}">'
             f'<style>html{{background:{background}}}</style><title>Familiar</title>')
    # text_select: pywebview turns selection off by default, and then nothing on the page can be copied.
    window = webview.create_window("Familiar", None if custom else url,
                                   html=blank if custom else None, js_api=bridge, width=1440, height=920,
                                   min_size=(960, 620), text_select=True,
                                   background_color=background)
    bridge._window = window
    if app is not None:
        bridge._shell = DesktopShell(window, url, app)

    def first_load() -> None:
        if bridge._custom_frame or window.real_url:  # only the blank page's load
            return
        from familiar.server import winframe, wintaskbar

        wintaskbar.label(window, ICON)
        bridge._custom_frame = winframe.install(window)
        window.load_url(url)

    if custom:
        window.events.loaded += first_load
    webview.start(debug=debug, icon=str(ICON) if ICON.is_file() else None)


def system_dark() -> bool:
    """Whether Windows apps are set to dark mode."""
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as key:
            return winreg.QueryValueEx(key, "AppsUseLightTheme")[0] == 0
    except OSError:
        return False


def run_ui(work_dir: str | None = None, browser: bool = False, host: str = "127.0.0.1", port: int = 0,
           debug: bool = False, open_browser: bool = True) -> int:
    """Start the server and open the UI; returns when the window closes (or on Ctrl+C in browser mode).

    Without *work_dir* the page opens the folder used last (the server keeps the recent list: the
    window's port, and with it the page's local storage, is new on every start).
    """
    import secrets

    token = secrets.token_urlsafe(24)
    port = port or free_port(host)
    server, thread = start_server(host, port, token, desktop=not browser)
    url = f"http://{host}:{port}/#token={token}"
    if work_dir:
        url += f"&dir={quote(str(Path(work_dir).resolve()))}"
    # Only the window/browser opened on this computer gets the file-manager capability. The printed
    # URL (also parsed by SSH clients) must never contain it: a forwarded request also looks loopback.
    local_url = url + f"&local={server.config.app.state.local_token}"
    try:
        if browser:
            print(f"Familiar UI: {url}\nPress Ctrl+C to stop.", flush=True)
            if open_browser:
                webbrowser.open(local_url)
            while thread.is_alive():
                thread.join(0.5)
        else:
            open_window(local_url, debug, server.config.app)
    except KeyboardInterrupt:
        pass
    finally:
        server.should_exit = True
        thread.join(10)
    return 0
