"""The home page's own background pictures: the last five chosen, stored, served, picked again, removed."""

import base64
import struct
import zlib

from fastapi.testclient import TestClient

from familiar.server.app import create_app
from familiar.store import Store

AUTH = {"Authorization": "Bearer t0ken"}


def png(shade: int) -> bytes:
    """A 1×1 grey PNG: a different picture for each shade."""
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 0, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes([0, shade]))) + chunk(b"IEND", b""))


def put(client, data: bytes) -> dict:
    response = client.put("/api/home-backgrounds", content=data, headers={**AUTH, "Content-Type": "image/png"})
    assert response.status_code == 200, response.text
    return response.json()


def settings(client) -> dict:
    return client.get("/api/settings", headers=AUTH).json()


def test_the_last_five_pictures_are_kept_and_the_one_unused_longest_goes(tmp_path, isolated_home):
    store = Store(tmp_path / "m.db")
    folder = isolated_home / "home-backgrounds"
    with TestClient(create_app("t0ken", store=store, static_dir=None)) as client:
        refused = client.put("/api/home-backgrounds", content=b"not a picture", headers={**AUTH, "Content-Type": "image/png"})
        assert refused.status_code == 400

        first = put(client, png(0))["home_background"]
        assert settings(client)["home_scene"] == "custom" and settings(client)["home_backgrounds"] == [first]
        served = client.get(f"/api/home-backgrounds/{first}", headers=AUTH)
        assert served.content == png(0) and served.headers["content-type"] == "image/png"
        assert client.get(f"/api/home-backgrounds/{first}").status_code == 401  # the token is needed, like any file
        # The same picture again is the same file.
        assert put(client, png(0))["home_backgrounds"] == [first] and len(list(folder.iterdir())) == 1

        names = [first] + [put(client, png(shade))["home_background"] for shade in (1, 2, 3, 4)]
        assert settings(client)["home_backgrounds"] == names[::-1]
        # Picking the first one again makes it the one used last, so the sixth picture drops the second.
        shown = client.post(f"/api/home-backgrounds/{first}/show", headers=AUTH).json()
        assert shown["home_background"] == first and shown["home_backgrounds"][0] == first
        sixth = put(client, png(5))["home_background"]
        assert settings(client)["home_backgrounds"] == [sixth, first, names[4], names[3], names[2]]
        assert sorted(p.name for p in folder.iterdir()) == sorted(settings(client)["home_backgrounds"])
        assert client.get(f"/api/home-backgrounds/{names[1]}", headers=AUTH).status_code == 404

        # Blank keeps the pictures; removing the one shown falls back to blank as well.
        client.put("/api/settings", json={"home_background": None}, headers=AUTH)
        assert len(settings(client)["home_backgrounds"]) == 5
        client.post(f"/api/home-backgrounds/{first}/show", headers=AUTH)
        client.delete(f"/api/home-backgrounds/{first}", headers=AUTH)
        now = settings(client)
        assert "home_background" not in now and first not in now["home_backgrounds"] and len(now["home_backgrounds"]) == 4
        assert not (folder / first).exists()
        assert client.post("/api/home-backgrounds/../m.db/show", headers=AUTH).status_code == 404
    store.close()


def test_the_old_single_picture_and_old_scenes_move_into_the_history(tmp_path, isolated_home):
    store = Store(tmp_path / "m.db")
    picture = png(7)
    isolated_home.mkdir(parents=True, exist_ok=True)
    (isolated_home / "home-background.png").write_bytes(picture)
    store.save_settings({"home_scene": "image", "home_background": 1764000000000})
    with TestClient(create_app("t0ken", store=store, static_dir=None)) as client:
        now = settings(client)
        assert now["home_scene"] == "custom" and now["home_backgrounds"] == [now["home_background"]]
        assert client.get(f"/api/home-backgrounds/{now['home_background']}", headers=AUTH).content == picture
    assert not (isolated_home / "home-background.png").exists()

    # The old way to say blank, too.
    store.save_settings({"home_scene": None, "home_background": None, "home_wallpaper": "off"})
    with TestClient(create_app("t0ken", store=store, static_dir=None)) as client:
        now = settings(client)
        assert now["home_scene"] == "custom" and "home_background" not in now and "home_wallpaper" not in now
    store.close()
