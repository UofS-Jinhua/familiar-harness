"""ComfyUI presets for GenerateImage (tools/comfyui.py, tools/images.py), against a real HTTP stand-in."""

import copy
import hashlib
import json
import threading
import time

import pytest
from fastapi.testclient import TestClient

from comfy_stand_in import OBJECT_INFO, ComfyStandIn
from image_stand_in import tiny_png
from test_workspace_ui import BROWSER, browser_page, ui_server
from familiar.server import create_app
from familiar.store import Store
from familiar.tools.base import ToolError
from familiar.tools.comfyui import apply_choices, build, load_presets, to_api
from familiar.tools.images import GPU, PAUSED, ImageSettings, comfyui_dir, make_image_tool
from familiar.tools.workspace import Workspace

TOKEN = "test-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def _workflow() -> dict:
    """A small workflow in ComfyUI's page format with what the real presets have: a reference group (LoadImage and
    the sentence that names it), an upscale group, a reroute, a note, a preview, a muted node, an rgthree LoRA loader,
    a seed with its page control, an upload widget and an autogrow input."""
    nodes, links = [], []

    def node(node_id, kind, pos=(0, 0), inputs=(), outputs=(), widgets=None, mode=0):
        nodes.append({"id": node_id, "type": kind, "pos": list(pos), "mode": mode,
                      "inputs": [{"name": n, "type": t, "link": None, **({"widget": {"name": n}} if w else {})}
                                 for n, t, w in inputs],
                      "outputs": [{"name": t, "type": t, "links": []} for t in outputs],
                      **({"widgets_values": widgets} if widgets is not None else {})})

    def link(src, slot, dst, name):
        link_id = len(links) + 1
        target = next(n for n in nodes if n["id"] == dst)
        given = next(i for i in target["inputs"] if i["name"] == name)
        given["link"] = link_id
        source = next(n for n in nodes if n["id"] == src)
        source["outputs"][slot]["links"].append(link_id)
        links.append([link_id, src, slot, dst, target["inputs"].index(given), source["outputs"][slot]["type"]])

    node(1, "UNETLoader", inputs=[("unet_name", "COMBO", True), ("weight_dtype", "COMBO", True)], outputs=["MODEL"],
         widgets=["m.safetensors", "default"])
    node(2, "Power Lora Loader (rgthree)", inputs=[("model", "MODEL", False), ("clip", "CLIP", False)],
         outputs=["MODEL", "CLIP"], widgets=[{}, {"type": "PowerLoraLoaderHeaderWidget"},
                                             {"on": True, "lora": "a.safetensors", "strength": 0.8}, {}, ""])
    node(3, "PrimitiveStringMultiline", inputs=[("value", "STRING", True)], outputs=["STRING"], widgets=["old"])
    node(4, "LoadImage", pos=(50, 1100), inputs=[("image", "COMBO", True), ("upload", "IMAGEUPLOAD", True)],
         outputs=["IMAGE", "MASK"], widgets=["old.png", "image"], mode=4)
    node(5, "StringConcatenate", pos=(50, 1200), outputs=["STRING"], mode=4, widgets=["", "follow 【图】", "\n"],
         inputs=[("string_a", "STRING", True), ("string_b", "STRING", True), ("delimiter", "STRING", True)])
    node(6, "Reroute", inputs=[("", "*", False)], outputs=["STRING"])
    node(7, "TextEncodeQwenImage21", outputs=["CONDITIONING", "CONDITIONING", "LATENT"], widgets=["", "", 1024],
         inputs=[("clip", "CLIP", False), ("images.image_1", "IMAGE", False), ("images.image_2", "IMAGE", False),
                 ("prompt", "STRING", True), ("negative_prompt", "STRING", True), ("resolution", "INT", True)])
    node(8, "KSampler", outputs=["LATENT"], widgets=[5, "randomize", 20, 1, "euler", "simple", 1],
         inputs=[("model", "MODEL", False), ("positive", "CONDITIONING", False), ("negative", "CONDITIONING", False),
                 ("latent_image", "LATENT", False), ("seed", "INT", True), ("steps", "INT", True), ("cfg", "FLOAT", True),
                 ("sampler_name", "COMBO", True), ("scheduler", "COMBO", True), ("denoise", "FLOAT", True)])
    node(9, "VAEDecode", inputs=[("samples", "LATENT", False), ("vae", "VAE", False)], outputs=["IMAGE"])
    node(10, "VAELoader", inputs=[("vae_name", "COMBO", True)], outputs=["VAE"], widgets=["v.safetensors"])
    node(11, "ImageScaleToMaxDimension", pos=(1100, 100), outputs=["IMAGE"], widgets=["lanczos", 3840],
         inputs=[("image", "IMAGE", False), ("upscale_method", "COMBO", True), ("largest_size", "INT", True)])
    node(12, "SaveImage", inputs=[("images", "IMAGE", False), ("filename_prefix", "STRING", True)], widgets=["mine"])
    node(13, "Note", widgets=["how to use this"])
    node(14, "PreviewAny", inputs=[("source", "*", False)])
    node(15, "VAELoader", inputs=[("vae_name", "COMBO", True)], outputs=["VAE"], widgets=["v.safetensors"], mode=2)
    link(1, 0, 2, "model")
    link(3, 0, 5, "string_a")
    link(5, 0, 6, "")
    link(6, 0, 7, "prompt")
    link(4, 0, 7, "images.image_1")
    link(2, 1, 7, "clip")
    link(2, 0, 8, "model")
    link(7, 0, 8, "positive")
    link(7, 1, 8, "negative")
    link(7, 2, 8, "latent_image")
    link(8, 0, 9, "samples")
    link(10, 0, 9, "vae")
    link(9, 0, 11, "image")
    link(11, 0, 12, "images")
    link(6, 0, 14, "source")
    return {"nodes": nodes, "links": links, "groups": [{"title": "Ref", "bounding": [0, 1000, 400, 400]},
                                                       {"title": "Upscale", "bounding": [1000, 0, 300, 300]}]}


PRESET_YAML = """\
title: Test preset
use: tests
prompt_style: plain words
prompt: [3, value]
prompt_prefix: "best, "
seeds: [[8, seed]]
aspect:
  default: square
  options:
    square: {set: [[7, resolution, 1024]]}
    wide: {set: [[7, resolution, 1280]]}
quality:
  default: fast
  options:
    fast: {groups: {Upscale: false}}
    big: {groups: {Upscale: true}, set: [[11, largest_size, 2048]]}
references:
  character: {group: Ref, node: 4}
"""


@pytest.fixture
def preset_dir(isolated_home):
    folder = comfyui_dir()
    folder.mkdir(parents=True)
    (folder / "test.json").write_text(json.dumps(_workflow(), ensure_ascii=False), encoding="utf-8")
    (folder / "test.yaml").write_text(PRESET_YAML, encoding="utf-8")
    return folder


@pytest.fixture
def routing_presets(preset_dir):
    graph = (preset_dir / "test.json").read_text(encoding="utf-8")
    for name, title in (("anima", "Anima"), ("qwen-image", "Qwen Image 2.1")):
        spec = PRESET_YAML.replace("Test preset", title)
        if name == "anima":
            spec = spec.split("\nreferences:")[0] + "\n"
        (preset_dir / f"{name}.json").write_text(graph, encoding="utf-8")
        (preset_dir / f"{name}.yaml").write_text(spec, encoding="utf-8")
    return preset_dir


# ----- the page's format -> the API --------------------------------------------------------------------

def test_the_page_format_becomes_what_comfyui_queues():
    api = to_api(_workflow(), OBJECT_INFO)
    # Notes, previews, reroutes and the muted node are gone; bypassed nodes too, wired through.
    assert sorted(api, key=int) == ["1", "2", "3", "7", "8", "9", "10", "11", "12"]
    assert api["2"]["inputs"] == {"lora_1": {"on": True, "lora": "a.safetensors", "strength": 0.8}, "model": ["1", 0]}
    assert api["7"]["inputs"] == {"prompt": ["3", 0], "negative_prompt": "", "resolution": 1024, "clip": ["2", 1]}
    # The seed's "randomize" is the page's control, not an input; the next values land on the right names.
    assert api["8"]["inputs"] == {"seed": 5, "steps": 20, "cfg": 1, "sampler_name": "euler", "scheduler": "simple",
                                  "denoise": 1, "model": ["2", 0], "positive": ["7", 0], "negative": ["7", 1],
                                  "latent_image": ["7", 2]}
    # Nothing is saved on the ComfyUI machine: the picture is fetched from its temp folder.
    assert api["12"] == {"class_type": "PreviewImage", "inputs": {"images": ["11", 0]}}


def test_groups_and_settings_switch_parts_on_and_off():
    on = to_api(apply_choices(_workflow(), {"Ref": True, "Upscale": False},
                              [(4, "image", "familiar/x.png"), (3, "value", "a fox")]), OBJECT_INFO)
    assert on["4"]["inputs"] == {"image": "familiar/x.png"}  # the upload button's value is not an input
    assert on["5"]["inputs"] == {"string_a": ["3", 0], "string_b": "follow 【图】", "delimiter": "\n"}
    assert on["7"]["inputs"]["prompt"] == ["5", 0] and on["7"]["inputs"]["images.image_1"] == ["4", 0]
    assert "11" not in on and on["12"]["inputs"]["images"] == ["9", 0] and on["3"]["inputs"]["value"] == "a fox"


def test_newer_widgets_keep_their_places_and_list_values_are_not_links():
    """A dynamic combo, a bounding-box editor and a branch's name list save values too (MOSS Image workflow)."""
    info = {
        "TextGenerateV2": {"input": {"required": {
            "prompt": ["STRING", {}], "max_length": ["INT", {}],
            "sampling_mode": ["COMFY_DYNAMICCOMBO_V3", {"options": [
                {"key": "on", "inputs": {"required": {"temperature": ["FLOAT", {}]}}}, {"key": "off", "inputs": {}}]}]},
            "optional": {"thinking": ["BOOLEAN", {}], "mtp": [["auto", "off"], {}]}}},
        "CreateBoundingBoxes": {"input": {"required": {"width": ["INT", {}], "editor_state": ["BOUNDING_BOXES", {}]}}},
        "BranchNode": {"input": {"required": {"autogrow": ["COMFY_AUTOGROW_V3", {}], "branch": ["STRING", {}],
                                              "branch_names": ["ARRAY", {"socketless": True}]}},
                       "input_order": {"required": ["autogrow", "branch", "branch_names"]}},
    }
    widget = lambda *names: [{"name": n, "type": "X", "link": None, "widget": {"name": n}} for n in names]  # noqa: E731
    boxes = [{"x": 1, "y": 2, "width": 3, "height": 4}]
    workflow = {"links": [], "nodes": [
        {"id": 1, "type": "TextGenerateV2", "widgets_values": ["hi", 320, "on", 0.7, False, "auto"],
         "inputs": widget("prompt", "max_length", "sampling_mode", "sampling_mode.temperature", "thinking", "mtp")},
        {"id": 2, "type": "CreateBoundingBoxes", "widgets_values": [512, boxes],
         "inputs": widget("width", "editor_state", "last_incoming")},
        {"id": 3, "type": "BranchNode", "widgets_values": ["big", ["small", "big"]], "inputs": []},
    ]}
    api = to_api(workflow, info)
    assert api["1"]["inputs"] == {"prompt": "hi", "max_length": 320, "sampling_mode": "on",
                                  "sampling_mode.temperature": 0.7, "thinking": False, "mtp": "auto"}
    assert api["2"]["inputs"] == {"width": 512, "editor_state": {"__value__": boxes}}
    assert api["3"]["inputs"] == {"branch": "big", "branch_names": {"__value__": ["small", "big"]}}


def test_a_preset_sets_switches_always_and_others_only_with_references(preset_dir):
    (preset_dir / "test.yaml").write_text(
        PRESET_YAML + "set: [[8, steps, 4]]\nwith_references: [[8, cfg, 3]]\n", encoding="utf-8")
    preset = load_presets(preset_dir)[0]["test"]
    plain = build(preset, OBJECT_INFO, "a fox")["8"]["inputs"]
    assert (plain["steps"], plain["cfg"]) == (4, 1)
    given = build(preset, OBJECT_INFO, "a fox", references={"character": "familiar/c.png"})["8"]["inputs"]
    assert (given["steps"], given["cfg"]) == (4, 3)
    (preset_dir / "test.yaml").write_text(PRESET_YAML + "set: [[99, steps, 4]]\n", encoding="utf-8")
    assert "the workflow has no node 99" in load_presets(preset_dir)[1][0]


def test_a_preset_builds_one_picture_with_its_choices(preset_dir):
    presets, problems = load_presets(preset_dir)
    preset = presets["test"]
    assert not problems and preset.describe() == (
        "test: tests; Prompt: plain words; aspect square/wide (default square); quality fast/big (default fast); "
        "reference images: character.")
    plain = build(preset, OBJECT_INFO, "a fox", seed=42)
    assert plain["3"]["inputs"]["value"] == "best, a fox" and plain["8"]["inputs"]["seed"] == 42
    assert "4" not in plain and "11" not in plain and plain["7"]["inputs"]["resolution"] == 1024
    full = build(preset, OBJECT_INFO, "a fox", aspect="wide", quality="big", references={"character": "familiar/c.png"})
    assert full["4"]["inputs"]["image"] == "familiar/c.png" and full["11"]["inputs"]["largest_size"] == 2048
    assert full["7"]["inputs"]["resolution"] == 1280 and isinstance(full["8"]["inputs"]["seed"], int)
    for wrong, message in (({"aspect": "tall"}, "aspect must be one of square, wide"),
                           ({"quality": "8k"}, "quality must be one of fast, big"),
                           ({"references": {"pose": "x.png"}}, "takes reference images for character, not pose")):
        with pytest.raises(ToolError, match=message):
            build(preset, OBJECT_INFO, "a fox", **wrong)


def test_a_workflow_that_does_not_fit_this_comfyui_is_refused_before_queueing(preset_dir):
    preset = load_presets(preset_dir)[0]["test"]
    info = copy.deepcopy(OBJECT_INFO)
    info["KSampler"]["input"]["required"]["sampler_name"] = [["dpmpp_2m"], {}]
    with pytest.raises(ToolError, match="'euler' is not one of ComfyUI's choices"):
        build(preset, info, "a fox")
    del info["VAEDecode"]
    with pytest.raises(ToolError, match="no node type 'VAEDecode'"):
        build(preset, info, "a fox")


@pytest.mark.parametrize("change, message", [
    (lambda y: y.replace("[3, value]", "[99, value]"), "the workflow has no node 99"),
    (lambda y: y.replace("Upscale: true", "Hires: true"), "no group 'Hires'"),
    (lambda y: y.replace("default: square", "default: tall"), "default 'tall' is not one of its options"),
    (lambda y: y.replace("prompt: [3, value]\n", ""), "where the prompt goes"),
])
def test_a_broken_preset_is_reported_not_loaded(preset_dir, change, message):
    (preset_dir / "test.yaml").write_text(change(PRESET_YAML), encoding="utf-8")
    presets, problems = load_presets(preset_dir)
    assert not presets and message in problems[0]


# ----- GenerateImage on ComfyUI -------------------------------------------------------------------------

def _comfy(url: str, **extra) -> None:
    ImageSettings(service="comfyui", base_url=url, **extra).save()


def test_generate_image_runs_a_preset_with_a_reference(preset_dir, tmp_path):
    ws = Workspace(tmp_path / "chat")
    ws.root.mkdir()
    (ws.root / "hero.png").write_bytes(tiny_png())
    asked = []
    with ComfyStandIn(polls=3) as comfy:
        _comfy(comfy.url, model="test")
        tool = make_image_tool(ws, approver=lambda what, why, kind="command": asked.append((what, kind)) or True)
        props = tool.parameters["properties"]
        assert props["workflow"]["enum"] == ["test"] and props["quality"]["enum"] == ["big", "fast"]
        assert props["references"]["items"]["properties"]["role"]["enum"] == ["character"]
        assert "- test: tests; Prompt: plain words" in tool.description
        out = tool.call({"prompt": "a knight", "quality": "big", "aspect": "wide", "name": "knight",
                         "references": [{"role": "character", "file": "hero.png"}]})
    assert asked == [(f"GenerateImage on ComfyUI at {comfy.url.split('//')[1]}", GPU)]
    digest = hashlib.sha1(tiny_png()).hexdigest()[:16]
    assert comfy.uploads == [{"name": f"{digest}.png", "subfolder": "familiar", "size": comfy.uploads[0]["size"],
                              "png": True}]
    [queued] = comfy.prompts
    assert queued["4"]["inputs"]["image"] == f"familiar/{digest}.png" and queued["3"]["inputs"]["value"] == "best, a knight"
    assert queued["11"]["inputs"]["largest_size"] == 2048 and queued["12"]["class_type"] == "PreviewImage"
    assert out.files == ["images/knight.png"] and (ws.root / "images" / "knight.png").read_bytes() == comfy.picture
    assert "Made with Test preset, aspect wide, quality big, references: character" in out.text


@pytest.mark.parametrize("arguments, expected", [
    ({"style": "anime"}, "Anima"),
    ({"style": "general"}, "Qwen Image 2.1"),
    ({}, "Qwen Image 2.1"),
    ({"style": "anime", "references": [{"role": "character", "file": "hero.png"}]}, "Qwen Image 2.1"),
    ({"style": "anime", "workflow": "qwen-image"}, "Qwen Image 2.1"),
])
def test_auto_routes_by_requested_workflow_references_and_style(routing_presets, tmp_path, arguments, expected):
    (tmp_path / "hero.png").write_bytes(tiny_png())
    with ComfyStandIn() as comfy:
        _comfy(comfy.url, model="auto")
        out = make_image_tool(Workspace(tmp_path)).call({"prompt": "a fox", **arguments})
    assert out.caption.startswith(expected + ",")
    [queued] = comfy.prompts
    assert ("4" in queued) == bool(arguments.get("references"))
    assert bool(comfy.uploads) == bool(arguments.get("references"))


@pytest.mark.parametrize("selection, requested", [("auto", "anima"), ("anima", "qwen-image")])
def test_anima_uses_all_reference_descriptions_without_uploading(routing_presets, tmp_path, selection, requested):
    (tmp_path / "pose.png").write_bytes(tiny_png())
    (tmp_path / "place.png").write_bytes(tiny_png())
    with ComfyStandIn() as comfy:
        _comfy(comfy.url, model=selection)
        tool = make_image_tool(Workspace(tmp_path))
        references = [{"role": "pose", "file": "pose.png"}, {"role": "background", "file": "place.png"}]
        args = {"prompt": "1girl, solo", "workflow": requested, "references": references}
        with pytest.raises(ToolError, match=r"Still needed: pose \(pose.png\), background \(place.png\)"):
            tool.call(args)
        assert not comfy.uploads and not comfy.prompts
        references[0]["description"] = "crouching, right arm raised"
        references[1]["description"] = "garden pavilion, pale morning light"
        out = tool.call(args)
    assert not comfy.uploads
    [queued] = comfy.prompts
    assert "4" not in queued
    assert queued["3"]["inputs"]["value"] == "best, 1girl, solo, crouching, right arm raised, garden pavilion, pale morning light"
    assert out.caption.startswith("Anima,") and "references described in the prompt: pose, background" in out.caption


def test_without_choices_the_preset_defaults_apply_and_no_reference_is_uploaded(preset_dir, tmp_path):
    with ComfyStandIn() as comfy:
        _comfy(comfy.url)
        make_image_tool(Workspace(tmp_path)).call({"prompt": "a fox"})  # unattended: nobody to ask
    [queued] = comfy.prompts
    assert not comfy.uploads and "4" not in queued and "11" not in queued


def test_paused_or_refused_makes_nothing(preset_dir, tmp_path):
    with ComfyStandIn() as comfy:
        _comfy(comfy.url, paused=True)
        with pytest.raises(ToolError) as caught:
            make_image_tool(Workspace(tmp_path)).call({"prompt": "a fox"})
        assert str(caught.value) == PAUSED
        _comfy(comfy.url)
        with pytest.raises(ToolError, match="did not allow pictures"):
            make_image_tool(Workspace(tmp_path), approver=lambda *a, **k: False).call({"prompt": "a fox"})
    assert not comfy.prompts and not comfy.uploads


def test_an_absent_machine_is_reported_at_once(preset_dir, tmp_path):
    with ComfyStandIn() as comfy:
        address = comfy.url
    _comfy(address)  # the stand-in has stopped: nothing listens there now
    start = time.monotonic()
    with pytest.raises(ToolError, match="cannot be reached"):
        make_image_tool(Workspace(tmp_path)).call({"prompt": "a fox"})
    assert time.monotonic() - start < 5


@pytest.mark.parametrize("outcome, message", [
    ("error", "failed while running the workflow: KSampler: CUDA out of memory"),
    ("refuse", "refused the workflow: Prompt outputs failed validation; node 1 (UNETLoader): Value not in list"),
])
def test_comfyui_failures_reach_the_model(preset_dir, tmp_path, outcome, message):
    with ComfyStandIn(outcome) as comfy:
        _comfy(comfy.url)
        with pytest.raises(ToolError, match=message.replace("(", r"\(").replace(")", r"\)")):
            make_image_tool(Workspace(tmp_path)).call({"prompt": "a fox"})
    assert not (tmp_path / "images").exists()


def test_stopping_the_task_cancels_the_job_on_comfyui(preset_dir, tmp_path):
    stop = threading.Event()
    with ComfyStandIn("hang") as comfy:
        _comfy(comfy.url)
        threading.Timer(0.5, stop.set).start()
        with pytest.raises(ToolError, match="stopped"):
            make_image_tool(Workspace(tmp_path), stop_event=stop).call({"prompt": "a fox"})
    assert ("/queue", {"delete": ["p1"]}) in comfy.cancels and ("/interrupt", {"prompt_id": "p1"}) in comfy.cancels


def test_a_reference_must_be_a_picture_in_the_folder(preset_dir, tmp_path):
    (tmp_path / "notes.txt").write_text("not a picture", encoding="utf-8")
    with ComfyStandIn() as comfy:
        _comfy(comfy.url)
        tool = make_image_tool(Workspace(tmp_path))
        with pytest.raises(ToolError, match="no file missing.png"):
            tool.call({"prompt": "x", "references": [{"role": "character", "file": "missing.png"}]})
        with pytest.raises(ToolError, match="not a PNG"):
            tool.call({"prompt": "x", "references": [{"role": "character", "file": "notes.txt"}]})
    assert not comfy.prompts


def test_project_references_cannot_read_outside_the_workspace(preset_dir, tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    outside = tmp_path / "reference.png"
    outside.write_bytes(tiny_png())
    with ComfyStandIn() as comfy:
        _comfy(comfy.url)
        with pytest.raises(ToolError, match="reference images must be inside"):
            make_image_tool(Workspace(root)).call(
                {"prompt": "icon", "references": [{"role": "character", "file": str(outside)}]})
        assert not comfy.uploads and not comfy.prompts


# ----- the settings page --------------------------------------------------------------------------------

def test_the_settings_page_sees_the_machine_and_its_presets(llm, registry, preset_dir, tmp_path):
    registry.save()
    store = Store(tmp_path / "ui.db")
    with ComfyStandIn() as comfy, TestClient(create_app(TOKEN, store=store, static_dir=None)) as client:
        saved = client.put("/api/images", headers=AUTH, json={"service": "comfyui", "base_url": comfy.url,
                                                               "model": "test"}).json()
        assert saved["configured"] and not saved["paused"] and saved["presets"][0]["name"] == "test"
        probed = client.get("/api/images", params={"probe": "true"}, headers=AUTH).json()
        assert probed["unreachable"] == "" and probed["presets"][0]["references"] == ["character"]
        tried = client.post("/api/images/try", headers=AUTH, json={})
        assert tried.status_code == 200 and tried.content == comfy.picture
        assert "11" not in comfy.prompts[-1]  # Try it is the quick picture: no upscaling
        paused = client.patch("/api/images", headers=AUTH, json={"paused": True, "model": "auto"}).json()
        assert paused["paused"] and paused["model"] == "auto" and paused["base_url"] == comfy.url
        assert ImageSettings.load().paused
        assert client.post("/api/images/try", headers=AUTH, json={}).status_code == 502
        assert len(comfy.prompts) == 1
        resumed = client.patch("/api/images", headers=AUTH, json={"paused": False, "model": "test"}).json()
        assert not resumed["paused"] and resumed["model"] == "test"
        bad = client.put("/api/images", headers=AUTH, json={"service": "comfyui", "base_url": "pc:8188"})
        assert bad.status_code == 400 and "needs its address" in bad.json()["detail"]
    store.close()


@pytest.mark.skipif(BROWSER is None, reason="no Chrome, Edge or Chromium")
def test_image_gen_status_bar_and_settings_share_the_selection(registry, routing_presets, tmp_path):
    registry.save()
    button = ".statusbar .image-gen"
    state = button + " .image-gen-state"
    menu = ".image-gen-menu"
    with ComfyStandIn() as comfy:
        _comfy(comfy.url, model="qwen-image")
        with ui_server(tmp_path) as url, browser_page(url) as page:
            page.wait(f"document.querySelector('{state}')?.textContent === 'Qwen Image'")
            page.click(button)
            page.click(f'{menu} button[title^="A named workflow wins"]')
            page.wait(f"document.querySelector('{state}')?.textContent === 'Auto'")
            page.click(f'{menu} [role="menuitemcheckbox"]')
            page.wait(f"document.querySelector('{state}')?.textContent === 'Paused'")
            assert ImageSettings.load().model == "auto" and ImageSettings.load().paused
            page.click(f'{menu} [role="menuitemcheckbox"]')
            page.wait(f"document.querySelector('{state}')?.textContent === 'Auto'")
            page.click(f'{menu} [role="menuitem"]')
            workflow = '.settings-page select:has(option[value="qwen-image"])'
            page.wait(f"document.querySelector({json.dumps(workflow)})?.value === 'auto'")
            page.js(f"""(() => {{ const select = document.querySelector({json.dumps(workflow)});
                select.value = 'anima'; select.dispatchEvent(new Event('change', {{bubbles: true}})); }})()""")
            page.js("[...document.querySelectorAll('.settings-page button')].find(b => b.textContent === 'Save').click()")
            page.wait(f"document.querySelector('{state}')?.textContent === 'Anima'")
            page.click('.settings-dialog [aria-label="Close"]')
            page.workspace("Chat")
            page.wait("!!document.querySelector('.chat-welcome')")
            assert not page.js("document.querySelector('.sidebar').innerText.includes('Pictures:')")
            assert not page.js("document.querySelector('.chat-welcome').innerText.includes('image service')")
            page.shot("image-gen-chat", width=390, theme="dark")
            assert page.js(f"document.querySelector('{button}').getBoundingClientRect().right <= innerWidth")
            assert page.js(f"getComputedStyle(document.querySelector('{button} .image-gen-label')).display === 'none'")
            page.click(button)
            assert page.js(f"document.querySelector('{menu}').getBoundingClientRect().left >= 0")
    assert not comfy.prompts

