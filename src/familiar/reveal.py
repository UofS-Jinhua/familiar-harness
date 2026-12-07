"""Open an existing local path in the system file manager, without running a shell."""

import shlex
import subprocess
import sys
import threading
from pathlib import Path

from familiar.config import env
from familiar.procutil import quiet


class RevealError(ValueError):
    """A path or file-manager command cannot be opened."""


def command(path: Path, platform: str = sys.platform) -> list[str]:
    """Platform arguments; an override replaces the executable and its fixed arguments."""
    override = env("FAMILIAR_FILE_MANAGER").strip()
    try:
        prefix = ([part.strip('"') for part in shlex.split(override, posix=platform != "win32")]
                  if override else ["explorer.exe" if platform == "win32" else "open" if platform == "darwin" else "xdg-open"])
    except ValueError as e:
        raise RevealError(f"Invalid FAMILIAR_FILE_MANAGER: {e}") from None
    if path.is_dir():
        return [*prefix, str(path)]
    if platform == "win32":
        return [*prefix, f"/select,{path}"]
    if platform == "darwin":
        return [*prefix, "-R", str(path)]
    return [*prefix, str(path.parent)]


def reveal(path: Path) -> None:
    """Launch a file manager, reporting immediate failures and reaping a long-lived process later."""
    if not (path.is_dir() or path.is_file()):
        raise RevealError("The path is not an existing file or directory")
    args = command(path)
    try:
        process = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, **quiet())
        try:
            code = process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            threading.Thread(target=process.wait, name="file-manager-wait", daemon=True).start()
            return
    except OSError as e:
        raise RevealError(f"Could not start the file manager: {e}") from None
    # Explorer also returns 1 when handing a request to the already-running shell.
    if code and not (sys.platform == "win32" and not env("FAMILIAR_FILE_MANAGER") and code == 1):
        raise RevealError(f"The file manager exited with code {code}")
