from kvstore import KVStore


def test_set_get_delete_keys():
    store = KVStore()
    store.set("b", 2)
    store.set("a", [1])
    assert store.get("a") == [1] and store.get("zz", "none") == "none"
    assert store.keys() == ["a", "b"]
    assert store.delete("a") is True and store.delete("a") is False


def test_save_and_load(tmp_path):
    store = KVStore()
    store.set("x", {"y": 1})
    path = tmp_path / "data.json"
    store.save(path)
    assert KVStore.load(path).get("x") == {"y": 1}
