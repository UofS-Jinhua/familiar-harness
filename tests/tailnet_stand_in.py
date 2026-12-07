"""A stand-in for the ``tailscale`` command (``FAMILIAR_TAILSCALE``), answering from a JSON file a test writes.

It answers ``status --json`` (this device, its account, and the peers listed in ``world["peers"]``) and
``whois --json <ip>`` (from ``world["nodes"]``) the way the real command does; ``world["down"]`` makes
it fail like a stopped tailscaled.
"""

import json
import sys

import pytest

from familiar import tailnet

ME, OTHER = "1111", "2222"
LAPTOP, DESKTOP, TAGGED, STRANGER = "100.64.0.5", "100.64.0.6", "100.64.0.7", "100.64.0.8"

STAND_IN = r'''
import json, sys
world = json.load(open(sys.argv[1], encoding="utf-8"))
args = sys.argv[2:]
if world.get("down"):
    print("failed to connect to local tailscaled", file=sys.stderr); sys.exit(1)
if args[:2] == ["status", "--json"]:
    print(json.dumps({"BackendState": "Running",
                      "Self": {"UserID": int(world["me"]), "HostName": "this-pc", "TailscaleIPs": world["self_ips"]},
                      "User": {world["me"]: {"LoginName": "owner@example"}},
                      "Peer": {str(i): {"HostName": p["name"], "TailscaleIPs": [p["address"]], "UserID": int(p["user"]),
                                        "Online": p.get("online", True), "OS": "windows", "Tags": p.get("tags")}
                               for i, p in enumerate(world.get("peers", []))}}))
elif args[:2] == ["whois", "--json"]:
    node = world["nodes"].get(args[2].rsplit(":", 1)[0] if args[2].count(":") == 1 else args[2])
    if node is None:
        print("no match for IP", file=sys.stderr); sys.exit(1)
    print(json.dumps({"Node": {"Name": node["name"] + ".tailnet-name.ts.net.", "User": int(node["user"]),
                               "Tags": node.get("tags")}}))
else:
    sys.exit(2)
'''


@pytest.fixture
def world(tmp_path, monkeypatch):
    """The tailnet the stand-in describes; change it and call ``save``."""
    script = tmp_path / "tailscale_stand_in.py"
    script.write_text(STAND_IN, encoding="utf-8")
    state = {"me": ME, "self_ips": [LAPTOP], "peers": [], "nodes": {
        LAPTOP: {"name": "laptop", "user": ME},
        DESKTOP: {"name": "desktop", "user": ME},
        TAGGED: {"name": "server", "user": ME, "tags": ["tag:server"]},
        STRANGER: {"name": "someone", "user": OTHER},
    }}
    path = tmp_path / "world.json"

    class World(dict):
        def save(self):
            path.write_text(json.dumps(self), encoding="utf-8")

    w = World(state)
    w.save()
    monkeypatch.setenv(tailnet.TAILSCALE_ENV, f'"{sys.executable}" "{script}" "{path}"')
    return w


