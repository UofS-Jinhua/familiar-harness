"""Who is on the tailnet, asked of the local Tailscale client (the identity behind docs/devices.md).

Everything goes through the ``tailscale`` command line: ``status --json`` for this device's account,
addresses and peers, ``whois --json <ip>`` for the device behind an address. ``FAMILIAR_TAILSCALE``
replaces the command (tests point it at a stand-in that prints the same JSON). A device may talk to the
tailnet listener only if Tailscale says it belongs to this device's own account and carries no tags.
"""

import ipaddress
import json
import os
import shlex
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from familiar.config import env
from familiar.procutil import quiet

TAILSCALE_ENV = "FAMILIAR_TAILSCALE"
TAILNET_V4 = ipaddress.ip_network("100.64.0.0/10")
TAILNET_V6 = ipaddress.ip_network("fd7a:115c:a1e0::/48")
WHOIS_TTL = 60.0  # seconds a device's identity is remembered
TIMEOUT = 10.0


class TailscaleError(Exception):
    """Tailscale is not installed, not running, not logged in, or did not answer."""


def command() -> list[str]:
    """The tailscale command line (``$FAMILIAR_TAILSCALE`` may hold a whole command with arguments)."""
    override = env(TAILSCALE_ENV).strip()
    if override:
        # Windows' rules keep the quotes in each part ("C:\Program Files\..."), so they are taken off here.
        return [part.strip('"') for part in shlex.split(override, posix=sys.platform != "win32")]
    found = shutil.which("tailscale")
    if not found and sys.platform == "win32":
        default = Path(os.environ.get("PROGRAMFILES", r"C:\Program Files"), "Tailscale", "tailscale.exe")
        found = str(default) if default.is_file() else None
    if not found:
        raise TailscaleError("Tailscale is not installed (no tailscale command)")
    return [found]


def _run(*args: str) -> dict:
    try:
        done = subprocess.run([*command(), *args], capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=TIMEOUT, **quiet())
    except (OSError, subprocess.TimeoutExpired) as e:
        raise TailscaleError(f"tailscale {args[0]} failed: {e}") from None
    if done.returncode != 0:
        raise TailscaleError(f"tailscale {args[0]}: {(done.stderr or done.stdout).strip()[:300]}")
    try:
        return json.loads(done.stdout)
    except ValueError:
        raise TailscaleError(f"tailscale {args[0]} did not answer with JSON") from None


@dataclass
class Peer:
    """Another device on the tailnet."""

    name: str
    address: str  # its first Tailscale IPv4 address
    user: str
    online: bool
    os: str
    tags: list[str] = field(default_factory=list)


@dataclass
class Status:
    """This device on the tailnet, and the others."""

    user: str  # the account's numeric id, as a string
    login: str  # e.g. someone@github: shown to the user only
    name: str
    addresses: list[str]
    peers: list[Peer]

    @property
    def ipv4(self) -> str:
        return next((a for a in self.addresses if "." in a), "")

    def mine(self) -> list[Peer]:
        """The other devices of this account: no tagged ones, nobody else's."""
        return [p for p in self.peers if p.user == self.user and not p.tags]


def status() -> Status:
    """This device's account, name and addresses, and the peers; raises TailscaleError when it is not up."""
    data = _run("status", "--json")
    me = data.get("Self") or {}
    if data.get("BackendState") not in (None, "Running") or not me.get("TailscaleIPs"):
        raise TailscaleError(f"Tailscale is not running here (state {data.get('BackendState') or 'unknown'})")
    users = data.get("User") or {}
    user = str(me.get("UserID", ""))
    peers = [Peer(name=p.get("HostName", ""), address=next((a for a in p.get("TailscaleIPs") or [] if "." in a), ""),
                  user=str(p.get("UserID", "")), online=bool(p.get("Online")), os=p.get("OS", ""),
                  tags=list(p.get("Tags") or []))
             for p in (data.get("Peer") or {}).values()]
    return Status(user=user, login=(users.get(user) or {}).get("LoginName", ""), name=me.get("HostName", ""),
                  addresses=list(me.get("TailscaleIPs") or []), peers=peers)


def on_tailnet(address: str) -> bool:
    """Whether *address* is a Tailscale address (100.64.0.0/10 or fd7a:115c:a1e0::/48)."""
    try:
        ip = ipaddress.ip_address(address.split("%")[0])
    except ValueError:
        return False
    return ip in (TAILNET_V4 if ip.version == 4 else TAILNET_V6)


@dataclass
class Device:
    """Who an address belongs to, as Tailscale says."""

    name: str
    user: str
    tags: list[str]


class Identities:
    """``whois`` answers per address, remembered for ``WHOIS_TTL`` seconds, and the check built on them."""

    def __init__(self, ttl: float = WHOIS_TTL):
        self.ttl = ttl
        self._lock = threading.Lock()
        self._seen: dict[str, tuple[float, Device | None]] = {}
        self._me: tuple[float, str] | None = None

    def own_user(self) -> str:
        with self._lock:
            if self._me and time.monotonic() - self._me[0] < self.ttl:
                return self._me[1]
        user = status().user
        with self._lock:
            self._me = (time.monotonic(), user)
        return user

    def device(self, address: str) -> Device | None:
        """The device behind *address*, or None when Tailscale does not know it."""
        with self._lock:
            hit = self._seen.get(address)
            if hit and time.monotonic() - hit[0] < self.ttl:
                return hit[1]
        try:
            data = _run("whois", "--json", address)
            node = data.get("Node") or {}
            found = Device(name=(node.get("ComputedName") or node.get("Name") or "").split(".")[0] or address,
                           user=str(node.get("User", "")), tags=list(node.get("Tags") or []))
        except TailscaleError:
            found = None
        with self._lock:
            self._seen[address] = (time.monotonic(), found)
        return found

    def allowed(self, address: str) -> tuple[Device | None, str]:
        """``(device, "")`` when *address* is one of this account's untagged devices; else ``(None, why)``."""
        if not on_tailnet(address):
            return None, "not a Tailscale address"
        try:
            own = self.own_user()
        except TailscaleError as e:
            return None, str(e)
        found = self.device(address)
        if found is None:
            return None, "Tailscale does not know this address"
        if found.tags:
            return None, "a tagged device belongs to no one"
        if not own or found.user != own:
            return None, "a device of another account"
        return found, ""

    def forget(self) -> None:
        with self._lock:
            self._seen.clear()
            self._me = None
