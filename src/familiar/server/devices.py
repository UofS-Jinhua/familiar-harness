"""The viewing side of docs/devices.md: find the owner's other devices that share, and fetch from them.

The page never talks to another device; this server does, on its behalf (invariant 51). It only ever
connects to an address Tailscale lists as one of this account's untagged devices -- never to an address
the page made up -- and sends what the tailnet listener over there asks of a Familiar: the
``X-Familiar-Peer`` header and no ``Origin``.

``FAMILIAR_DEVICES_SELF=1`` also lists this device itself when it shares (to try the whole path on
one machine).
"""

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import httpx

from familiar import __version__, tailnet
from familiar.config import env
from familiar.server.peer import LEGACY_PEER_HEADER, PEER_HEADER, PEER_PORT

SELF_ENV = "FAMILIAR_DEVICES_SELF"
PROBE_TIMEOUT = 2.0  # seconds a device has to answer /peer/hello
FETCH_TIMEOUT = 20.0
CACHE_FOR = 5.0  # seconds a device list is reused (the side bar asks every 10)
# Both names, so a device still on a version from before the rename accepts our requests too.
HEADERS = {PEER_HEADER: "1", LEGACY_PEER_HEADER: "1", "User-Agent": f"Familiar/{__version__}"}


class DeviceError(Exception):
    """The device is not one of this account's, or it did not answer."""


class Devices:
    def __init__(self, port: int | None = None):
        self.port = port or PEER_PORT  # the port the other devices' listeners use (the same everywhere)
        self._lock = threading.Lock()
        self._cache: tuple[float, dict[str, Any]] | None = None
        self._addresses: set[str] = set()

    def _candidates(self) -> list[tuple[str, str, str]]:
        """``(name, address, os)`` of the devices worth asking: online, this account's, untagged."""
        me = tailnet.status()
        found = [(p.name, p.address, p.os) for p in me.mine() if p.online and p.address]
        if env(SELF_ENV) == "1" and me.ipv4:
            found.append((me.name, me.ipv4, "this device"))
        with self._lock:
            self._addresses = {address for _, address, _ in found}
        return found

    def listing(self) -> dict[str, Any]:
        """Every candidate device, with whether its Familiar shares and what it says about itself."""
        with self._lock:
            if self._cache and time.monotonic() - self._cache[0] < CACHE_FOR:
                return self._cache[1]
        try:
            candidates = self._candidates()
        except tailnet.TailscaleError as e:
            return {"devices": [], "error": str(e)}

        def probe(candidate: tuple[str, str, str]) -> dict[str, Any]:
            name, address, system = candidate
            entry = {"name": name, "address": address, "os": system, "sharing": False}
            try:
                hello = httpx.get(self._url(address, "/peer/hello"), headers=HEADERS, timeout=PROBE_TIMEOUT,
                                  trust_env=False)
            except httpx.HTTPError:
                return entry  # nothing listens: Familiar is not running there, or it does not share
            if hello.status_code == 200:
                data = hello.json()
                entry.update(sharing=True, name=data.get("device") or name, version=data.get("version", ""),
                             busy=bool((data.get("state") or {}).get("busy")))
            elif hello.status_code == 403:
                entry["refused"] = (hello.json() or {}).get("detail", "refused")
            return entry

        with ThreadPoolExecutor(max_workers=8) as pool:
            devices = list(pool.map(probe, candidates))
        result = {"devices": sorted(devices, key=lambda d: (not d["sharing"], d["name"].lower())), "error": ""}
        with self._lock:
            self._cache = (time.monotonic(), result)
        return result

    def check(self, address: str) -> None:
        """Only an address Tailscale listed as one of this account's devices; never one the page made up."""
        with self._lock:
            known = address in self._addresses
        if not known:
            self._candidates()
            with self._lock:
                known = address in self._addresses
        if not known:
            raise DeviceError(f"{address} is not one of your Tailscale devices")

    def _url(self, address: str, path: str) -> str:
        host = f"[{address}]" if ":" in address else address
        return f"http://{host}:{self.port}{path}"

    def socket_url(self, address: str) -> str:
        self.check(address)
        return self._url(address, "/peer/ws").replace("http://", "ws://", 1)

    def send(self, address: str, path: str, body: dict[str, Any]) -> Any:
        """POST *body* to *path* (under /peer/) on the device; its refusal comes back as a DeviceError."""
        self.check(address)
        try:
            response = httpx.post(self._url(address, path), headers=HEADERS, json=body, timeout=FETCH_TIMEOUT,
                                  trust_env=False)
        except httpx.HTTPError as e:
            raise DeviceError(f"the device did not answer: {e}") from None
        if response.status_code != 200:
            try:
                detail = response.json().get("detail", response.text)
            except ValueError:
                detail = response.text
            raise DeviceError(f"{detail}"[:300])
        return response.json()

    def fetch(self, address: str, path: str) -> Any:
        """GET *path* (under /peer/) from the device at *address*."""
        self.check(address)
        try:
            response = httpx.get(self._url(address, path), headers=HEADERS, timeout=FETCH_TIMEOUT, trust_env=False)
        except httpx.HTTPError as e:
            raise DeviceError(f"the device did not answer: {e}") from None
        if response.status_code == 404:
            raise DeviceError("not found on that device")
        if response.status_code != 200:
            raise DeviceError(f"the device refused: HTTP {response.status_code} {response.text[:200]}")
        return response.json()
