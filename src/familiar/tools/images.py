"""GenerateImage: pictures from a text prompt, made by an image service the user configured.

``data/images.yaml`` names the service. Three kinds:

- ``openai``: an OpenAI-compatible ``POST <base_url>/images/generations`` (OpenAI, Gemini's compatible
  endpoint, a local server that offers it). The address and key come from ``base_url`` and
  ``api_key_env``, or from a ``provider`` of the model registry.
- ``url``: an address with ``{prompt}`` (and optionally ``{width}``, ``{height}``) that answers a GET with
  the image itself.
- ``comfyui``: the user's own ComfyUI at ``base_url``, running the preset workflows in ``data/comfyui/``
  (``tools/comfyui.py``). The user can fix a preset or let the tool route by style and references.
  The machine's GPU is the user's, so the first picture of a task asks first.

Without either the tool still exists (the tool list stays the same whatever the settings) and says
plainly that nothing was made, so the model tells the user instead of describing a picture it never got.
"""

import base64
import hashlib
import threading
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

import httpx
import yaml

from familiar.config import get_secret, home_dir
from familiar.tools import comfyui
from familiar.tools.base import Tool, ToolError, ToolOutput
from familiar.tools.chart import _slug, free_path
from familiar.tools.fs import _writable
from familiar.tools.image_assets import SIZE, convert, dimensions, icon_dimensions
from familiar.tools.shell import Approver
from familiar.tools.workspace import Workspace

IMAGE_DIR = "images"
SERVICES = ("off", "openai", "url", "comfyui")
AUTO_WORKFLOW = "auto"
ANIMA_WORKFLOW = "anima"
QWEN_WORKFLOW = "qwen-image"
REFERENCE_ROLES = {"character", "pose", "background", "style"}
GPU = "gpu"  # the approval kind: the first picture of a task on the user's ComfyUI machine
MAX_REFERENCE_BYTES = 20_000_000
TIMEOUT = 300.0  # seconds: a large picture on a busy service takes a minute or two
MAX_BYTES = 30_000_000

NOT_CONFIGURED = (
    "No image generation service is configured, so no image was made. Tell the user so plainly, and that "
    "they can set one up under Settings > Images (an OpenAI-compatible /images/generations service, or an "
    "address that returns an image). Never describe a picture as if it had been made. You may offer a "
    "written description, or a simple drawing as an SVG file written with Write."
)


def images_path() -> Path:
    return home_dir() / "images.yaml"


def comfyui_dir() -> Path:
    """The preset workflows for a ``comfyui`` service: ``<name>.json`` (ComfyUI's page format) and ``<name>.yaml``."""
    return home_dir() / "comfyui"


PAUSED = (
    "Pictures are paused. No picture was made. Tell the user they can resume image generation "
    "from Image Gen in the status bar or Settings > Images; do not retry."
)


@dataclass
class ImageSettings:
    """``data/images.yaml``: which service GenerateImage asks."""

    service: str = "off"
    base_url: str = ""  # openai: the API root, e.g. https://api.openai.com/v1; comfyui: e.g. http://host:8188
    provider: str = ""  # openai: take the address and key from this provider of models.yaml instead
    api_key_env: str = ""  # openai: the variable in secrets.env holding the key
    model: str = ""  # openai: e.g. gpt-image-1; comfyui: a fixed preset, "auto", or empty for legacy selection
    size: str = ""  # the default size, e.g. 1024x1024; empty: the service's own default
    url: str = ""  # url: https://.../{prompt}?width={width}&height={height}
    paused: bool = False  # pause new requests while keeping the service and its settings

    @classmethod
    def load(cls) -> "ImageSettings":
        try:
            data = yaml.safe_load(images_path().read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        settings = cls(**{k: str(data.get(k) or "") for k in cls.__dataclass_fields__ if k != "paused"},
                       paused=bool(data.get("paused")))
        if settings.service not in SERVICES:
            settings.service = "off"
        return settings

    def check(self) -> None:
        """Raise ``ValueError`` for settings that cannot work."""
        if self.service not in SERVICES:
            raise ValueError(f"service must be one of {', '.join(SERVICES)}")
        if self.size and not SIZE.match(self.size):
            raise ValueError("size must look like 1024x1024")
        if self.service == "comfyui" and not self.base_url.startswith(("http://", "https://")):
            raise ValueError("ComfyUI needs its address, e.g. http://192.168.1.20:8188")
        if self.service == "openai" and not (self.base_url or self.provider):
            raise ValueError("an OpenAI-compatible service needs its address (or a provider from the model list)")
        if self.service == "url":
            if "{prompt}" not in self.url:
                raise ValueError("the address must contain {prompt}, where the prompt goes")
            if not self.url.startswith(("http://", "https://")):
                raise ValueError("the address must start with http:// or https://")

    def save(self) -> None:
        self.check()
        path = images_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        data = {k: getattr(self, k) for k in self.__dataclass_fields__}
        handle = NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
        temporary = Path(handle.name)
        try:
            with handle:
                yaml.safe_dump(data, handle, sort_keys=False, allow_unicode=True)
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)

    @property
    def configured(self) -> bool:
        try:
            self.check()
        except ValueError:
            return False
        return self.service != "off"

    def endpoint(self, providers: dict[str, Any] | None = None) -> tuple[str, str, str]:
        """``(base_url, key_env, key)`` of an ``openai`` service; a named provider supplies what is not set."""
        base, key_env = self.base_url, self.api_key_env
        key = get_secret(key_env) if key_env else ""
        if self.provider:
            provider = (providers or {}).get(self.provider)
            if provider is None:
                raise ToolError(f"the image service names provider {self.provider!r}, which is not in the model "
                                f"list any more; fix it under Settings > Images")
            base = base or provider.base_url
            if not key_env:
                key_env, key = provider.api_key_env, provider.resolve_api_key()
        return base.rstrip("/"), key_env, key or ""


def suffix_of(data: bytes) -> str:
    """The picture's file suffix, from its first bytes."""
    if data.startswith(b"\x89PNG"):
        return ".png"
    if data.startswith(b"\xff\xd8"):
        return ".jpg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    raise ToolError("the image service sent something that is not a PNG, JPEG, WebP or GIF picture")


def _error_text(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return response.text.strip()[:300]
    error = body.get("error") if isinstance(body, dict) else None
    if isinstance(error, dict):
        return str(error.get("message") or error)[:300]
    return str(error or body)[:300]


def generate(settings: ImageSettings, prompt: str, size: str = "", providers: dict[str, Any] | None = None,
             client: httpx.Client | None = None, *, transparent_background: bool = False) -> tuple[bytes, str]:
    """Ask the configured service for one picture of *prompt*; return its bytes and what the service said."""
    if not settings.configured:
        raise ToolError(NOT_CONFIGURED)
    if settings.paused:
        raise ToolError(PAUSED)
    if transparent_background and settings.service != "openai":
        raise ToolError("This image service has no transparent-background parameter. No picture was made. "
                        "Offer an opaque picture for later background removal, or draw a simple SVG with Write.")
    if settings.service == "comfyui":
        return generate_comfyui(settings, prompt)
    size = size or settings.size
    width, height = (SIZE.match(size).groups() if size and SIZE.match(size) else ("1024", "1024"))
    own = client is None
    client = client or httpx.Client(timeout=TIMEOUT, follow_redirects=True)
    try:
        if settings.service == "url":
            address = (settings.url.replace("{prompt}", urllib.parse.quote(prompt, safe=""))
                       .replace("{width}", width).replace("{height}", height))
            response = client.get(address)
            if response.status_code >= 400:
                raise ToolError(f"the image service answered {response.status_code}: {_error_text(response)}")
            return _picture(response), ""
        base, key_env, key = settings.endpoint(providers)
        if key_env and not key:
            raise ToolError(f"the image service's key ({key_env}) is not stored; add it under Settings > Images")
        body: dict[str, Any] = {"prompt": prompt, "n": 1}
        if transparent_background:
            body["background"] = "transparent"
        if settings.model:
            body["model"] = settings.model
        if size:
            body["size"] = f"{width}x{height}"
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        response = client.post(f"{base}/images/generations", json=body, headers=headers)
        if response.status_code >= 400:
            raise ToolError(f"the image service answered {response.status_code}: {_error_text(response)}")
        if response.headers.get("content-type", "").startswith("image/"):
            return _picture(response), ""
        try:
            payload = response.json()
        except ValueError:
            raise ToolError("the image service's answer is neither JSON nor a picture") from None
        # LM Studio and others answer an endpoint they do not have with 200 and {"error": ...}.
        if isinstance(payload, dict) and payload.get("error"):
            raise ToolError(f"the image service refused: {_error_text(response)}")
        items = payload.get("data") if isinstance(payload, dict) else None
        if not items or not isinstance(items[0], dict):
            raise ToolError("the image service's answer has no picture in it")
        item = items[0]
        said = str(item.get("revised_prompt") or "")
        if item.get("b64_json"):
            data = base64.b64decode(item["b64_json"])
        elif item.get("url"):
            fetched = client.get(item["url"])
            if fetched.status_code >= 400:
                raise ToolError(f"could not download the picture ({fetched.status_code})")
            data = _picture(fetched)
        else:
            raise ToolError("the image service's answer has neither b64_json nor url")
        suffix_of(data)
        return data, said
    except httpx.HTTPError as e:
        raise ToolError(f"could not reach the image service: {type(e).__name__}: {e}") from None
    finally:
        if own:
            client.close()


def _picture(response: httpx.Response) -> bytes:
    data = response.content
    if len(data) > MAX_BYTES:
        raise ToolError(f"the picture is {len(data):,} bytes, more than {MAX_BYTES:,}")
    suffix_of(data)
    return data


@dataclass(frozen=True)
class ReferenceImage:
    file_name: str
    data: bytes
    description: str


def generate_comfyui(settings: ImageSettings, prompt: str, *, workflow: str = "", style: str = "",
                     aspect: str = "", quality: str = "", references: dict[str, ReferenceImage] | None = None,
                     stop: threading.Event | None = None, approver: Approver | None = None) -> tuple[bytes, str]:
    """One picture from a preset on the user's ComfyUI; *references* maps a role to a workspace image.

    Returns the picture and a note on what ran (preset, aspect, quality).
    """
    if settings.paused:
        raise ToolError(PAUSED)
    presets, problems = comfyui.load_presets(comfyui_dir())
    if not presets:
        raise ToolError("no ComfyUI preset workflows are set up (data/comfyui/<name>.json and .yaml)"
                        + (f": {problems[0]}" if problems else ""))
    references = references or {}
    if settings.model == AUTO_WORKFLOW:
        name = workflow or (ANIMA_WORKFLOW if style == "anime" and not references else QWEN_WORKFLOW)
    else:
        name = settings.model or workflow or next(iter(presets))
    preset = presets.get(name)
    if preset is None:
        raise ToolError(f"No ComfyUI preset {name!r}. Available presets: {', '.join(presets)}. "
                        "Choose an available workflow in Image Gen or Settings > Images.")
    reference_note = ""
    if name == ANIMA_WORKFLOW and references:
        missing = [f"{role} ({ref.file_name})" for role, ref in references.items() if not ref.description]
        if missing:
            raise ToolError("Anima is selected and uses references as text. Read or inspect each image, then retry "
                            "with a short English description of the requested features in each reference's "
                            f"description field. Still needed: {', '.join(missing)}. If you cannot view the images, "
                            "tell the user. Keep Anima unless the user chooses another workflow.")
        prompt = ", ".join([prompt.rstrip(", "), *(ref.description for ref in references.values())])
        reference_note = f", references described in the prompt: {', '.join(references)}"
        references = {}
    if references:
        unsupported = references.keys() - preset.references.keys()
        if unsupported:
            raise ToolError(f"{preset.title} does not accept these reference roles: {', '.join(sorted(unsupported))}.")
        reference_note = f", references: {', '.join(references)}"
    if approver is not None:
        host = settings.base_url.split("//", 1)[-1].rstrip("/")
        if not approver(f"GenerateImage on ComfyUI at {host}",
                        "runs on that machine's graphics card for a minute or more (a 4K picture longer); "
                        "you are asked once per task", kind=GPU):
            raise ToolError("The user did not allow pictures on the ComfyUI machine for this task (it is busy). "
                            "Tell them; do not try again in this task.")
    server = comfyui.ComfyUI(settings.base_url)
    try:
        server.stats()  # an absent machine is reported in two seconds, not after a long timeout
        uploaded = {}
        for role, ref in references.items():
            digest = hashlib.sha1(ref.data).hexdigest()[:16]
            uploaded[role] = server.upload(ref.data, f"{digest}{Path(ref.file_name).suffix.lower() or '.png'}")
        api = comfyui.build(preset, server.object_info(), prompt, aspect=aspect, quality=quality, references=uploaded)
        entry = server.wait(server.queue(api), stop)
        data = server.picture(entry)
    finally:
        server.close()
    suffix_of(data)
    used = f"{preset.title}, aspect {aspect or preset.aspect_default}, quality {quality or preset.quality_default}"
    return data, used + reference_note


def make_image_tool(ws: Workspace, providers: dict[str, Any] | None = None, approver: Approver | None = None,
                    stop_event: threading.Event | None = None, *, writable_dirs: tuple[str, ...] = ()) -> Tool:
    """GenerateImage: a picture saved under images/ and shown to the user with the call.

    The settings are read at each call, so a service set up while a chat is open works from the next call; the
    tool's parameters follow the service the settings name when the task starts (a ComfyUI service adds the
    preset, aspect, quality and reference images), which changes the cached prefix only when the settings do.
    """
    settings = ImageSettings.load()
    presets = comfyui.load_presets(comfyui_dir())[0] if settings.service == "comfyui" else {}

    directory = "report/images" if writable_dirs else IMAGE_DIR

    def saved(data: bytes, name: str, prompt: str, note: str, target: str, size: str,
              icons: list[int], transparent: bool, caption: str = "") -> ToolOutput:
        suffix = Path(target).suffix.lower() if target else suffix_of(data)
        if suffix == ".ico":
            target, suffix = str(Path(target).with_suffix(".png")), ".png"
        variants: dict[str, bytes] = {}
        if target or size or icons or transparent:
            data, variants, conversion_note = convert(data, suffix, dimensions(size), icons, transparent)
            note += conversion_note
        path = free_path(ws, directory, _slug(name or prompt[:40]), suffix,
                         path=target, writable_dirs=writable_dirs)
        # Reserve a basename for the whole family; an earlier icon set must never be overwritten.
        while any(path.with_name(path.stem + ext).exists() for ext in variants):
            path = free_path(ws, str(path.parent), path.stem + "-new", suffix, writable_dirs=writable_dirs)
        outputs = {path: data}
        for ext, variant in variants.items():
            out = _writable(ws, str(path.with_name(path.stem + ext)), writable_dirs)
            outputs[out] = variant
        for out, content in outputs.items():
            out.write_bytes(content)
        shown = ws.display(path)
        # Measured: a free service drew a fox-eared girl for "a red fox reading", and the model, never having seen
        # it, told the user it was a red fox.
        return ToolOutput(f"Made the picture and saved it as {shown} ({len(data):,} bytes); the user sees it under "
                          f"this call.{note} You have not seen it, and services often draw something other than "
                          f"the prompt: Read {shown} before you say what it shows, or only say what you asked for.",
                          files=[out.relative_to(ws.root).as_posix() for out in outputs], caption=caption)

    def reference_files(given: Any) -> dict[str, ReferenceImage]:
        found: dict[str, ReferenceImage] = {}
        for item in given or []:
            if not isinstance(item, dict) or not item.get("role") or not item.get("file"):
                raise ToolError('each reference is {"role": ..., "file": "path of an image in this folder"}')
            path = ws.resolve(str(item["file"]))
            if not ws.contains(path):
                raise ToolError("reference images must be inside the working directory")
            if not path.is_file():
                raise ToolError(f"no file {item['file']} for the {item['role']} reference")
            if path.stat().st_size > MAX_REFERENCE_BYTES:
                raise ToolError(f"{item['file']} is too large for a reference image")
            data = path.read_bytes()
            if len(data) > MAX_REFERENCE_BYTES:
                raise ToolError(f"{item['file']} is too large for a reference image")
            suffix_of(data)  # a picture, not some other file
            role = str(item["role"])
            if role in found:
                raise ToolError(f"Give one reference image for each role; {role!r} was given twice.")
            found[role] = ReferenceImage(str(item["file"]), data, str(item.get("description") or "").strip())
        return found

    def generate_image(prompt: str, size: str = "", name: str = "", workflow: str = "", style: str = "", aspect: str = "",
                       quality: str = "", references: Any = None, path: str = "",
                       transparent_background: bool = False, icon_sizes: list[int] | None = None) -> ToolOutput:
        if not prompt.strip():
            raise ToolError("prompt is empty: describe the picture")
        dimensions(size)
        icons = icon_dimensions(icon_sizes)
        if path and Path(path).suffix.lower() not in (".png", ".jpg", ".jpeg", ".webp", ".gif", ".ico"):
            raise ToolError("path must name a PNG, JPEG, WebP, GIF or ICO file inside the workspace")
        if transparent_background and Path(path).suffix.lower() in (".jpg", ".jpeg"):
            raise ToolError("JPEG cannot preserve a transparent background; choose a PNG path")
        if path.lower().endswith(".ico") and not icons:
            icons = [16, 32, 48, 64, 128, 256]
        target = _writable(ws, path or f"{directory}/{_slug(name or prompt[:40])}.png", writable_dirs)
        for ext in [".ico", *(f"-{n}.png" for n in icons)] if icons else []:
            _writable(ws, str(target.with_name(target.stem + ext)), writable_dirs)
        current = ImageSettings.load()
        if current.service != "comfyui":
            # Favicon sizes are conversion targets, not resolutions most generators accept.
            box = dimensions(size)
            generation_size = size.strip() if current.service == "url" or (box and min(box) >= 256 and not icons) else ""
            data, said = generate(current, prompt.strip(), generation_size, providers,
                                  transparent_background=transparent_background)
            return saved(data, name, prompt, f" The service rewrote the prompt as: {said}" if said else "",
                         path, size, icons, transparent_background)
        if current.paused:
            raise ToolError(PAUSED)
        if transparent_background:
            raise ToolError("ComfyUI presets have no transparent-background parameter. No picture was made. "
                            "Offer an opaque picture for later background removal, or draw a simple SVG with Write.")
        refs = reference_files(references)
        data, used = generate_comfyui(current, prompt.strip(), workflow=workflow, style=style,
                                      aspect=aspect, quality=quality, references=refs, stop=stop_event,
                                      approver=approver)
        return saved(data, name, prompt, f" Made with {used}.", path, size, icons, False, caption=used)

    properties: dict[str, Any] = {
        "prompt": {"type": "string", "description": "What to draw, in detail."},
        "name": {"type": "string", "description": "A short file name, e.g. lighthouse-at-dusk."},
        "path": {"type": "string", "description": "Optional output path inside the workspace, e.g. assets/icon.png or public/favicon.ico. Existing names are numbered; ICO also saves PNGs."},
        "size": {"type": "string", "description": "Exact output WIDTHxHEIGHT, e.g. 512x512; aspect ratio is preserved with padding. ComfyUI generates at its preset resolution then resizes locally."},
        "transparent_background": {"type": "boolean", "description": "Request transparency (OpenAI-compatible services only). ComfyUI/URL services report unsupported; opaque responses are labelled honestly. No automatic background removal."},
        "icon_sizes": {"type": "array", "items": {"type": "integer", "enum": [16, 24, 32, 48, 64, 128, 256]},
                       "description": "Generate PNG variants at these square sizes and a multi-size .ico alongside the main image, e.g. [16, 32, 48, 256]."},
    }
    if presets:
        aspects = sorted({a for p in presets.values() for a in p.aspects})
        qualities = sorted({q for p in presets.values() for q in p.qualities})
        roles = {r for p in presets.values() for r in p.references}
        if ANIMA_WORKFLOW in presets:
            roles.update(REFERENCE_ROLES)
        properties.update({
            "workflow": {"type": "string", "enum": list(presets),
                         "description": "Set only when the user names a preset for this request. Leave out to use "
                                        "the configured preset or Auto routing."},
            "style": {"type": "string", "enum": ["anime", "general"],
                      "description": "For Auto: anime only for an explicit anime or manga look without a need for "
                                     "rendered lettering; general for photos, posters, other art, or unspecified style."},
            "aspect": {"type": "string", "enum": aspects, "description": "Width:height; leave out for the default."},
            "quality": {"type": "string", "enum": qualities,
                        "description": "Leave out for the default (1080p). A higher one only when the user asks "
                                       "for a large, high-resolution or 4K picture: it takes two to four times as "
                                       "long."},
        })
        if roles:
            properties["references"] = {
                "type": "array", "description": "The images the user wants you to follow, one per role.",
                "items": {"type": "object", "properties": {
                    "role": {"type": "string", "enum": sorted(roles)},
                    "file": {"type": "string", "description": "An image in this folder, e.g. an attachment."},
                    "description": {"type": "string", "description": "For Anima: short English tags or phrases "
                                    "describing the features to carry over from this image for this role."}},
                    "required": ["role", "file"]}}
        description = (
            f"Make a picture with the user's own ComfyUI and show it to the user (default {directory}/). Presets:\n"
            + "\n".join(f"- {p.describe()}" for p in presets.values())
            + f"\nCurrent selection at task start: {settings.model or 'first available preset'}. "
            "A fixed preset is used as selected; change it in Image Gen to use another. In Auto, the user's explicit workflow wins, then references "
            "use qwen-image, then anime uses anima; general or unspecified uses qwen-image. "
            "Write the prompt in the selected preset's style. For Anima with references, inspect every requested "
            "image (Read if needed), then supply its role and description; the tool appends the descriptions to "
            "the Anima prompt. If you cannot see a reference, say so. If the user requires exact reference "
            "fidelity with Anima, explain its text-only reference path and ask before switching to Qwen Image. "
            "If they choose Anima, use the text descriptions. If the machine is off, busy or paused, tell the user."
        )
    else:
        description = (
            f"Make a picture from a text prompt with the user's image service and show it to the user (default "
            f"{directory}/). Write the prompt in English, concrete about subject, style, composition, light "
            "and colour. If no service is configured it says so: then tell the user, never pretend."
        )
    return Tool(name="GenerateImage", description=description,
                parameters={"type": "object", "properties": properties, "required": ["prompt"]}, fn=generate_image)


def describe_settings(settings: ImageSettings, providers: dict[str, Any] | None = None) -> dict[str, Any]:
    """The settings for the page: never the key, only whether one is stored."""
    has_key = False
    if settings.service == "openai":
        try:
            _, key_env, key = settings.endpoint(providers)
            has_key = bool(key) or not key_env
        except ToolError:
            has_key = False
    described = {**{k: getattr(settings, k) for k in ImageSettings.__dataclass_fields__},
                 "configured": settings.configured, "has_key": has_key, "services": list(SERVICES),
                 "providers": sorted((providers or {}).keys())}
    if settings.service == "comfyui":
        presets, problems = comfyui.load_presets(comfyui_dir())
        described["presets"] = [{"name": p.name, "title": p.title, "use": p.use,
                                 "qualities": list(p.qualities), "references": list(p.references)}
                                for p in presets.values()]
        described["preset_problems"] = problems
        described["presets_folder"] = str(comfyui_dir())
    return described


def reachable(settings: ImageSettings) -> str:
    """"" when the ComfyUI machine answers, else why not (asked with a two-second timeout)."""
    if settings.service != "comfyui":
        return ""
    server = comfyui.ComfyUI(settings.base_url)
    try:
        server.stats()
        return ""
    except ToolError as e:
        return str(e)
    finally:
        server.close()
