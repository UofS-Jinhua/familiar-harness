"""ComfyUI: preset workflows run on the user's own ComfyUI (GenerateImage's ``comfyui`` service).

A preset is a workflow in ComfyUI's own (UI) format, as the user saves it, plus a small YAML file that says
where the prompt, seeds, size, quality switches and reference images go. The UI format is kept, not
ComfyUI's "API" export, because optional parts are *groups switched by bypass*: a reference image or an
upscale stage is on or off per call, which an export freezes. ``to_api`` does what ComfyUI's page does
when it queues a workflow: drops what only the page uses, follows reroutes and bypassed nodes, and turns
widget values into named inputs (with ``/object_info`` for the input types).

Nothing is saved on the ComfyUI machine's output folder: SaveImage is queued as PreviewImage (its temp
folder) and the picture is downloaded at once. Reference images are uploaded to ``input/familiar/``.
"""

import copy
import json
import random
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import yaml

from familiar.tools.base import ToolError

UI_ONLY = {"Note", "MarkdownNote", "PrimitiveNode", "Reroute", "Fast Groups Bypasser (rgthree)",
           "Fast Groups Muter (rgthree)", "Fast Bypasser (rgthree)", "Fast Muter (rgthree)", "Bookmark (rgthree)",
           "Label (rgthree)", "PreviewAny", "PreviewImage"}  # display-only nodes need not run either
CONTROL_VALUES = {"fixed", "increment", "decrement", "randomize"}
VALUE_TYPES = {"INT", "FLOAT", "STRING", "BOOLEAN", "COMBO", "COMFY_DYNAMICCOMBO_V3", "BOUNDING_BOXES"}
MODE_ALWAYS, MODE_NEVER, MODE_BYPASS = 0, 2, 4
UPLOAD_FOLDER = "familiar"
REACH_TIMEOUT = 2.0  # seconds: a machine that is off answers nothing, and the user should hear so at once
RUN_TIMEOUT = 900.0  # seconds: a 4K picture behind someone else's queue on a 12 GB card
POLL = 1.0


# ----- presets ------------------------------------------------------------------------------------------

Setting = tuple[int, str, Any]  # node id, input name, value


def _settings(raw: Any, where: str) -> list[Setting]:
    found = []
    for item in raw or []:
        if not (isinstance(item, (list, tuple)) and len(item) == 3):
            raise ValueError(f"{where}: each setting is [node, input, value], not {item!r}")
        found.append((int(item[0]), str(item[1]), item[2]))
    return found


@dataclass
class Option:
    """One choice of a preset's aspect or quality: groups switched on or off, and inputs set."""

    groups: dict[str, bool] = field(default_factory=dict)
    set: list[Setting] = field(default_factory=list)


@dataclass
class Preset:
    """A workflow (UI format) and where Familiar puts its parameters (``<name>.yaml`` beside ``<name>.json``)."""

    name: str
    title: str
    use: str  # one line for the model: what this preset is good at
    prompt_style: str  # how to write its prompt
    workflow: dict[str, Any]
    prompt: tuple[int, str]
    prompt_prefix: str = ""
    negative: tuple[int, str] | None = None
    negative_text: str = ""
    seeds: list[tuple[int, str]] = field(default_factory=list)
    aspects: dict[str, Option] = field(default_factory=dict)
    aspect_default: str = ""
    qualities: dict[str, Option] = field(default_factory=dict)
    quality_default: str = ""
    references: dict[str, tuple[str, int]] = field(default_factory=dict)  # role -> (group title, LoadImage node)
    fixed: list[Setting] = field(default_factory=list)  # ``set``: switches a saved workflow leaves on for its demo
    with_references: list[Setting] = field(default_factory=list)  # set only when a reference image is given

    @classmethod
    def load(cls, path: Path) -> "Preset":
        """Read ``<name>.yaml`` and the workflow beside it; raise ``ValueError`` saying what is wrong."""
        try:
            spec = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            workflow = json.loads(path.with_suffix(".json").read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError, json.JSONDecodeError) as e:
            raise ValueError(f"{path.name}: {e}") from None
        where = path.name

        def target(key: str) -> tuple[int, str] | None:
            value = spec.get(key)
            if value is None:
                return None
            if not (isinstance(value, (list, tuple)) and len(value) == 2):
                raise ValueError(f"{where}: {key} is [node, input]")
            return int(value[0]), str(value[1])

        def options(key: str) -> tuple[dict[str, Option], str]:
            block = spec.get(key) or {}
            found = {str(name): Option({str(g): bool(on) for g, on in (o.get("groups") or {}).items()},
                                       _settings(o.get("set"), f"{where}: {key} {name}"))
                     for name, o in (block.get("options") or {}).items()}
            default = str(block.get("default") or next(iter(found), ""))
            if found and default not in found:
                raise ValueError(f"{where}: {key} default {default!r} is not one of its options")
            return found, default

        prompt = target("prompt")
        if prompt is None:
            raise ValueError(f"{where}: says nothing about where the prompt goes (prompt: [node, input])")
        aspects, aspect_default = options("aspect")
        qualities, quality_default = options("quality")
        references = {}
        for role, ref in (spec.get("references") or {}).items():
            references[str(role)] = (str(ref["group"]), int(ref["node"]))
        preset = cls(
            name=path.stem, title=str(spec.get("title") or path.stem), use=str(spec.get("use") or ""),
            prompt_style=str(spec.get("prompt_style") or ""), workflow=workflow, prompt=prompt,
            prompt_prefix=str(spec.get("prompt_prefix") or ""), negative=target("negative"),
            negative_text=str(spec.get("negative_text") or ""),
            seeds=[(int(n), str(i)) for n, i in spec.get("seeds") or []],
            aspects=aspects, aspect_default=aspect_default, qualities=qualities, quality_default=quality_default,
            references=references, fixed=_settings(spec.get("set"), f"{where}: set"),
            with_references=_settings(spec.get("with_references"), f"{where}: with_references"),
        )
        preset.check()
        return preset

    def check(self) -> None:
        """Every node and group the YAML names must exist in the workflow."""
        nodes = {n["id"] for n in self.workflow.get("nodes", [])}
        groups = {g.get("title") for g in self.workflow.get("groups", [])}
        named = [self.prompt[0], *(n for n, _ in self.seeds), *(n for _, n in self.references.values()),
                 *(n for n, _, _ in [*self.fixed, *self.with_references])]
        if self.negative:
            named.append(self.negative[0])
        for option in [*self.aspects.values(), *self.qualities.values()]:
            named += [n for n, _, _ in option.set]
            missing = set(option.groups) - groups
            if missing:
                raise ValueError(f"{self.name}: no group {sorted(missing)[0]!r} in the workflow")
        missing_groups = {g for g, _ in self.references.values()} - groups
        if missing_groups:
            raise ValueError(f"{self.name}: no group {sorted(missing_groups)[0]!r} in the workflow")
        absent = sorted(set(named) - nodes)
        if absent:
            raise ValueError(f"{self.name}: the workflow has no node {absent[0]}")

    def describe(self) -> str:
        """Its line in GenerateImage's description."""
        parts = [f"{self.name}: {self.use}".rstrip(": ")]
        if self.prompt_style:
            parts.append(f"Prompt: {self.prompt_style}")
        if self.aspects:
            parts.append(f"aspect {'/'.join(self.aspects)} (default {self.aspect_default})")
        if self.qualities:
            parts.append(f"quality {'/'.join(self.qualities)} (default {self.quality_default})")
        if self.references:
            parts.append(f"reference images: {', '.join(self.references)}")
        return "; ".join(parts) + "."


def load_presets(folder: Path) -> tuple[dict[str, Preset], list[str]]:
    """The presets in *folder* (every ``*.yaml`` with its ``.json``), and what was wrong with the others."""
    presets, problems = {}, []
    for path in sorted(folder.glob("*.yaml")) if folder.is_dir() else []:
        try:
            presets[path.stem] = Preset.load(path)
        except (ValueError, KeyError, TypeError) as e:
            problems.append(str(e))
    return presets, problems


# ----- UI workflow -> API prompt ------------------------------------------------------------------------

def _inside(node: dict[str, Any], group: dict[str, Any]) -> bool:
    x, y = (node.get("pos") or [0, 0])[:2]
    gx, gy, gw, gh = (group.get("bounding") or [0, 0, 0, 0])[:4]
    return gx <= x <= gx + gw and gy <= y <= gy + gh


def apply_choices(workflow: dict[str, Any], groups: dict[str, bool], settings: list[Setting]) -> dict[str, Any]:
    """A copy of *workflow* with *groups* switched on or off (every node inside a group's box: always or bypass)
    and widget *settings* applied (``[node, input, value]``; the input's link, if any, is cut)."""
    workflow = copy.deepcopy(workflow)
    nodes = {n["id"]: n for n in workflow.get("nodes", [])}
    for group in workflow.get("groups", []):
        if group.get("title") in groups:
            for node in nodes.values():
                if node.get("type") not in UI_ONLY and _inside(node, group):
                    node["mode"] = MODE_ALWAYS if groups[group["title"]] else MODE_BYPASS
    for node_id, name, value in settings:
        node = nodes.get(node_id)
        if node is None:
            raise ToolError(f"the workflow has no node {node_id}")
        node.setdefault("familiar_set", {})[name] = value
    return workflow


def _widget_values(node: dict[str, Any], info: dict[str, Any]) -> dict[str, Any]:
    """The node's widget values by input name, the way ComfyUI's page serializes them."""
    values = list(node.get("widgets_values") or [])
    if isinstance(node.get("widgets_values"), dict):  # some custom nodes save a dict already
        return dict(node["widgets_values"])
    specs = {**(info.get("input", {}).get("required") or {}), **(info.get("input", {}).get("optional") or {})}
    if node.get("type") == "Power Lora Loader (rgthree)":
        loras = [v for v in values if isinstance(v, dict) and v.get("lora")]
        return {f"lora_{i}": v for i, v in enumerate(loras, 1)}
    order = [i["name"] for i in node.get("inputs", []) if i.get("widget")]
    if not order:  # an older save keeps no widget inputs: the node definition's order
        order = [*(info.get("input_order", {}).get("required") or []), *(info.get("input_order", {}).get("optional") or [])]
    found: dict[str, Any] = {}
    index = 0
    for name in order:
        spec = specs.get(name) or _dynamic_spec(specs, name)
        kind = spec[0] if spec else None
        options = spec[1] if spec and len(spec) > 1 and isinstance(spec[1], dict) else {}
        if not (isinstance(kind, list) or kind in VALUE_TYPES or (kind == "ARRAY" and options.get("socketless"))):
            continue  # a widget that saves nothing (a preview), or a socket
        if index >= len(values):
            break
        # A list would be read as a link [node, slot]; the page wraps list values the same way.
        found[name] = {"__value__": values[index]} if isinstance(values[index], list) else values[index]
        index += 1
        if index < len(values) and (options.get("control_after_generate") or name in ("seed", "noise_seed")) \
                and values[index] in CONTROL_VALUES:
            index += 1  # "randomize" after a seed is the page's own control, not an input
        if options.get("image_upload") or options.get("upload"):
            index += 1  # the upload button saves a value too
    return found


def _dynamic_spec(specs: dict[str, Any], name: str) -> list[Any] | None:
    """The spec of ``combo.input``, a widget a dynamic combo adds for one of its choices."""
    parent, _, child = name.partition(".")
    spec = specs.get(parent)
    if not (child and spec and spec[0] == "COMFY_DYNAMICCOMBO_V3" and len(spec) > 1):
        return None
    for choice in spec[1].get("options") or []:
        given = choice.get("inputs") or {}
        found = {**(given.get("required") or {}), **(given.get("optional") or {})}.get(child)
        if found:
            return found
    return None


def to_api(workflow: dict[str, Any], object_info: dict[str, Any]) -> dict[str, Any]:
    """The API prompt ComfyUI's ``/prompt`` takes, from a workflow in the page's format."""
    nodes = {n["id"]: n for n in workflow.get("nodes", [])}
    links = {link[0]: link for link in workflow.get("links", [])}  # id, from node, from slot, to node, to slot, type

    def runs(node: dict[str, Any]) -> bool:
        return node.get("mode", MODE_ALWAYS) not in (MODE_NEVER, MODE_BYPASS) and node.get("type") not in UI_ONLY

    def source(link_id: int | None, seen: frozenset = frozenset()) -> list[Any] | None:
        """``[node id, output slot]`` feeding a link, through reroutes and bypassed nodes; None if nothing."""
        link = links.get(link_id) if link_id is not None else None
        if link is None:
            return None
        node = nodes.get(link[1])
        if node is None or link[1] in seen:
            return None
        seen = seen | {link[1]}
        if node.get("type") == "Reroute":
            return source((node.get("inputs") or [{}])[0].get("link"), seen)
        if node.get("mode", MODE_ALWAYS) == MODE_BYPASS:
            outputs = node.get("outputs") or []
            kind = outputs[link[2]]["type"] if link[2] < len(outputs) else None
            inputs = [i for i in node.get("inputs") or [] if not i.get("widget") or i.get("link") is not None]
            same = [i for i in inputs if i.get("type") == kind and i.get("link") is not None]
            exact = inputs[link[2]] if link[2] < len(inputs) else None
            chosen = exact if exact in same else (same[0] if same else None)
            return source(chosen["link"], seen) if chosen else None
        if node.get("mode", MODE_ALWAYS) == MODE_NEVER:
            return None
        return [str(link[1]), link[2]]

    prompt: dict[str, Any] = {}
    for node_id, node in nodes.items():
        if not runs(node):
            continue
        kind = node["type"]
        info = object_info.get(kind)
        if info is None:
            raise ToolError(f"ComfyUI has no node type {kind!r} (node {node_id}); is a custom node missing?")
        inputs = _widget_values(node, info)
        for given in node.get("inputs") or []:
            if given.get("link") is not None:
                fed = source(given["link"])
                if fed is not None:
                    inputs[given["name"]] = fed
                else:
                    inputs.pop(given["name"], None)
        inputs.update(node.get("familiar_set") or {})
        if kind == "SaveImage":  # keep the user's output folder clean: the picture is downloaded at once
            kind, inputs = "PreviewImage", {"images": inputs.get("images")}
        prompt[str(node_id)] = {"class_type": kind, "inputs": inputs,
                                **({"_meta": {"title": node["title"]}} if node.get("title") else {})}
    # Only what leads to a picture runs (ComfyUI does the same); a dropped preview may leave loaders unused.
    return prompt


def check_prompt(prompt: dict[str, Any], object_info: dict[str, Any]) -> list[str]:
    """What ComfyUI would refuse, found before anything is queued: missing inputs, unknown choices."""
    problems = []
    for node_id, node in prompt.items():
        info = object_info.get(node["class_type"], {})
        required = (info.get("input") or {}).get("required") or {}
        for name, spec in required.items():
            kind = spec[0]
            if kind == "COMFY_AUTOGROW_V3":
                continue
            if name not in node["inputs"]:
                problems.append(f"node {node_id} ({node['class_type']}) has nothing for {name}")
                continue
            value = node["inputs"][name]
            options = spec[1] if len(spec) > 1 and isinstance(spec[1], dict) else {}
            if options.get("image_upload") or options.get("upload"):
                continue  # an image uploaded just now is not in the list ComfyUI gave earlier
            choices = kind if isinstance(kind, list) else (spec[1].get("options") if kind == "COMBO" and len(spec) > 1
                                                            else None)
            if choices and not isinstance(value, list) and value not in choices:
                problems.append(f"node {node_id} ({node['class_type']}): {name} {value!r} is not one of ComfyUI's "
                                f"choices")
    return problems


# ----- the ComfyUI server -------------------------------------------------------------------------------

_info_cache: dict[str, tuple[float, dict[str, Any]]] = {}
_cache_lock = threading.Lock()
INFO_TTL = 600.0


class ComfyUI:
    """One ComfyUI server: is it there, what nodes it has, upload, queue, wait, download."""

    def __init__(self, base_url: str, client: httpx.Client | None = None):
        self.base = base_url.rstrip("/")
        self.client = client or httpx.Client(timeout=30.0)
        self.client_id = uuid.uuid4().hex

    def close(self) -> None:
        self.client.close()

    def _get(self, path: str, **kwargs: Any) -> httpx.Response:
        try:
            response = self.client.get(f"{self.base}{path}", **kwargs)
        except httpx.HTTPError as e:
            raise ToolError(f"ComfyUI at {self.base} cannot be reached ({type(e).__name__}): is the machine on "
                            f"and ComfyUI running with --listen?") from None
        if response.status_code >= 400:
            raise ToolError(f"ComfyUI answered {response.status_code} for {path}")
        return response

    def stats(self) -> dict[str, Any]:
        """``/system_stats``, asked with a short timeout: an absent machine is reported at once."""
        return self._get("/system_stats", timeout=REACH_TIMEOUT).json()

    def object_info(self) -> dict[str, Any]:
        with _cache_lock:
            cached = _info_cache.get(self.base)
            if cached and time.monotonic() - cached[0] < INFO_TTL:
                return cached[1]
        info = self._get("/object_info", timeout=60.0).json()
        with _cache_lock:
            _info_cache[self.base] = (time.monotonic(), info)
        return info

    def upload(self, data: bytes, name: str) -> str:
        """Put a reference image in ComfyUI's ``input/familiar/``; returns the value a LoadImage takes."""
        try:
            response = self.client.post(f"{self.base}/upload/image",
                                        files={"image": (name, data, "application/octet-stream")},
                                        data={"subfolder": UPLOAD_FOLDER, "type": "input", "overwrite": "true"})
        except httpx.HTTPError as e:
            raise ToolError(f"could not upload {name} to ComfyUI: {type(e).__name__}") from None
        if response.status_code >= 400:
            raise ToolError(f"ComfyUI refused the reference image {name} ({response.status_code})")
        saved = response.json()
        return f"{saved.get('subfolder') or UPLOAD_FOLDER}/{saved.get('name') or name}"

    def queue(self, prompt: dict[str, Any]) -> str:
        try:
            response = self.client.post(f"{self.base}/prompt", json={"prompt": prompt, "client_id": self.client_id})
        except httpx.HTTPError as e:
            raise ToolError(f"could not queue the workflow on ComfyUI: {type(e).__name__}") from None
        body = response.json() if response.headers.get("content-type", "").startswith("application/json") else {}
        if response.status_code >= 400 or not body.get("prompt_id"):
            raise ToolError("ComfyUI refused the workflow: " + _refusal(body or response.text))
        return str(body["prompt_id"])

    def wait(self, prompt_id: str, stop: threading.Event | None = None,
             timeout: float = RUN_TIMEOUT) -> dict[str, Any]:
        """The finished prompt's history entry; interrupts it when *stop* is set or the time is up."""
        deadline = time.monotonic() + timeout
        while True:
            entry = self._get(f"/history/{prompt_id}").json().get(prompt_id)
            if entry:
                status = entry.get("status") or {}
                if status.get("status_str") == "error":
                    raise ToolError("ComfyUI failed while running the workflow: " + _run_error(status))
                if status.get("completed", True):
                    return entry
            if stop is not None and stop.is_set():
                self.cancel(prompt_id)
                raise ToolError("stopped: the picture was cancelled on ComfyUI")
            if time.monotonic() > deadline:
                self.cancel(prompt_id)
                raise ToolError(f"ComfyUI did not finish within {int(timeout)} seconds; the job was cancelled")
            if stop is not None:
                stop.wait(POLL)
            else:
                time.sleep(POLL)

    def cancel(self, prompt_id: str) -> None:
        """Take the prompt out of the queue, or interrupt it if it is the one running."""
        for path, body in (("/queue", {"delete": [prompt_id]}), ("/interrupt", {"prompt_id": prompt_id})):
            try:
                self.client.post(f"{self.base}{path}", json=body, timeout=REACH_TIMEOUT)
            except httpx.HTTPError:
                pass

    def picture(self, entry: dict[str, Any]) -> bytes:
        """The last picture the run produced (downloaded from wherever ComfyUI put it)."""
        images = [image for output in (entry.get("outputs") or {}).values() for image in output.get("images") or []]
        if not images:
            raise ToolError("ComfyUI finished but produced no picture")
        image = images[-1]
        return self._get("/view", params={"filename": image["filename"], "subfolder": image.get("subfolder", ""),
                                          "type": image.get("type", "output")}, timeout=60.0).content


def _refusal(body: Any) -> str:
    if not isinstance(body, dict):
        return str(body)[:400]
    error = body.get("error") or {}
    parts = [str(error.get("message") or error) if error else ""]
    for node_id, problem in (body.get("node_errors") or {}).items():
        for item in problem.get("errors") or []:
            parts.append(f"node {node_id} ({problem.get('class_type', '?')}): {item.get('message')} "
                         f"{item.get('details', '')}".strip())
    return "; ".join(p for p in parts if p)[:800]


def _run_error(status: dict[str, Any]) -> str:
    for kind, data in status.get("messages") or []:
        if kind == "execution_error":
            return f"{data.get('node_type', '?')}: {data.get('exception_message', '').strip()}"[:600]
    return "unknown error"


def build(preset: Preset, object_info: dict[str, Any], prompt: str, *, aspect: str = "", quality: str = "",
          references: dict[str, str] | None = None, seed: int | None = None) -> dict[str, Any]:
    """The API prompt for one picture: *references* maps a role to an uploaded image (``familiar/x.png``)."""
    references = references or {}
    unknown = set(references) - set(preset.references)
    if unknown:
        raise ToolError(f"{preset.name} takes reference images for {', '.join(preset.references) or 'nothing'}, "
                        f"not {', '.join(sorted(unknown))}")
    aspect = aspect or preset.aspect_default
    quality = quality or preset.quality_default
    if preset.aspects and aspect not in preset.aspects:
        raise ToolError(f"aspect must be one of {', '.join(preset.aspects)} for {preset.name}")
    if preset.qualities and quality not in preset.qualities:
        raise ToolError(f"quality must be one of {', '.join(preset.qualities)} for {preset.name}")
    groups: dict[str, bool] = {}
    settings: list[Setting] = [*preset.fixed, *(preset.with_references if references else [])]
    for option in (preset.aspects.get(aspect), preset.qualities.get(quality)):
        if option is not None:
            groups.update(option.groups)
            settings += option.set
    for role, (group, node) in preset.references.items():
        groups[group] = role in references
        if role in references:
            settings.append((node, "image", references[role]))
    text = f"{preset.prompt_prefix}{prompt}" if preset.prompt_prefix else prompt
    settings.append((preset.prompt[0], preset.prompt[1], text))
    if preset.negative and preset.negative_text:
        settings.append((preset.negative[0], preset.negative[1], preset.negative_text))
    seed = random.randint(1, 2**48) if seed is None else seed
    settings += [(node, name, seed) for node, name in preset.seeds]
    api = to_api(apply_choices(preset.workflow, groups, settings), object_info)
    problems = check_prompt(api, object_info)
    if problems:
        raise ToolError(f"the {preset.name} workflow does not fit this ComfyUI: " + "; ".join(problems[:5]))
    return api
