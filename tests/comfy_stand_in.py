"""A real HTTP stand-in for ComfyUI: the endpoints Familiar uses, and a record of what it was sent."""

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from image_stand_in import tiny_png

# Just the node types of tests/test_comfyui.py's workflow, as /object_info describes them.
OBJECT_INFO: dict[str, Any] = {
    "UNETLoader": {"input": {"required": {"unet_name": [["m.safetensors"], {}], "weight_dtype": [["default"], {}]}},
                   "input_order": {"required": ["unet_name", "weight_dtype"]}, "output": ["MODEL"]},
    "Power Lora Loader (rgthree)": {"input": {"required": {}, "optional": {"model": ["MODEL", {}], "clip": ["CLIP", {}]}},
                                    "output": ["MODEL", "CLIP"]},
    "PrimitiveStringMultiline": {"input": {"required": {"value": ["STRING", {"multiline": True}]}}, "output": ["STRING"]},
    "LoadImage": {"input": {"required": {"image": [["old.png"], {"image_upload": True}]}}, "output": ["IMAGE", "MASK"]},
    "StringConcatenate": {"input": {"required": {"string_a": ["STRING", {}], "string_b": ["STRING", {}],
                                                 "delimiter": ["STRING", {}]}}, "output": ["STRING"]},
    "TextEncodeQwenImage21": {"input": {"required": {"clip": ["CLIP", {}], "prompt": ["STRING", {}],
                                                     "negative_prompt": ["STRING", {}], "resolution": ["INT", {}],
                                                     "images": ["COMFY_AUTOGROW_V3", {}]}},
                              "output": ["CONDITIONING", "CONDITIONING", "LATENT"]},
    "KSampler": {"input": {"required": {
        "model": ["MODEL", {}], "seed": ["INT", {"control_after_generate": True}], "steps": ["INT", {}],
        "cfg": ["FLOAT", {}], "sampler_name": [["euler", "er_sde"], {}], "scheduler": [["simple"], {}],
        "positive": ["CONDITIONING", {}], "negative": ["CONDITIONING", {}], "latent_image": ["LATENT", {}],
        "denoise": ["FLOAT", {}]}}, "output": ["LATENT"]},
    "VAELoader": {"input": {"required": {"vae_name": [["v.safetensors"], {}]}}, "output": ["VAE"]},
    "VAEDecode": {"input": {"required": {"samples": ["LATENT", {}], "vae": ["VAE", {}]}}, "output": ["IMAGE"]},
    "ImageScaleToMaxDimension": {"input": {"required": {"image": ["IMAGE", {}],
                                                        "upscale_method": ["COMBO", {"options": ["lanczos"]}],
                                                        "largest_size": ["INT", {}]}}, "output": ["IMAGE"]},
    "SaveImage": {"input": {"required": {"images": ["IMAGE", {}], "filename_prefix": ["STRING", {}]}}, "output": []},
    "PreviewImage": {"input": {"required": {"images": ["IMAGE", {}]}}, "output": []},
    "PreviewAny": {"input": {"required": {"source": ["*", {}]}}, "output": []},
}


class ComfyStandIn:
    """``outcome`` decides what a queued prompt does: ``ok`` (a picture after ``polls`` history polls),
    ``error`` (fails while running), ``refuse`` (400 with node errors) or ``hang`` (never finishes)."""

    def __init__(self, outcome: str = "ok", polls: int = 1):
        self.outcome = outcome
        self.polls = polls
        self.prompts: list[dict[str, Any]] = []
        self.uploads: list[dict[str, Any]] = []
        self.cancels: list[tuple[str, Any]] = []
        self.picture = tiny_png(6, 4, (20, 120, 220))
        self._history_polls: dict[str, int] = {}
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def __enter__(self) -> "ComfyStandIn":
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        stand_in = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:
                pass

            def _send(self, status: int, body: Any, kind: str = "application/json") -> None:
                data = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _body(self) -> bytes:
                return self.rfile.read(int(self.headers.get("Content-Length") or 0))

            def do_GET(self) -> None:
                url = urlparse(self.path)
                if url.path == "/system_stats":
                    self._send(200, {"system": {"comfyui_version": "test"}, "devices": []})
                elif url.path == "/object_info":
                    self._send(200, OBJECT_INFO)
                elif url.path.startswith("/history/"):
                    prompt_id = url.path.rsplit("/", 1)[1]
                    seen = stand_in._history_polls[prompt_id] = stand_in._history_polls.get(prompt_id, 0) + 1
                    if stand_in.outcome == "hang" or seen < stand_in.polls:
                        self._send(200, {})
                    elif stand_in.outcome == "error":
                        self._send(200, {prompt_id: {"status": {"status_str": "error", "completed": False, "messages": [
                            ["execution_error", {"node_type": "KSampler", "exception_message": "CUDA out of memory"}]]},
                            "outputs": {}}})
                    else:
                        self._send(200, {prompt_id: {"status": {"status_str": "success", "completed": True},
                                                     "outputs": {"12": {"images": [{"filename": "pic_00001_.png",
                                                                                    "subfolder": "", "type": "temp"}]}}}})
                elif url.path == "/view":
                    query = parse_qs(url.query)
                    ok = query.get("filename") == ["pic_00001_.png"] and query.get("type") == ["temp"]
                    self._send(200 if ok else 404, stand_in.picture if ok else b"no", "image/png")
                else:
                    self._send(404, {"error": "no such endpoint"})

            def do_POST(self) -> None:
                body = self._body()
                if self.path == "/upload/image":
                    name = re.search(rb'name="image"; filename="([^"]+)"', body).group(1).decode()
                    subfolder = re.search(rb'name="subfolder"\r\n\r\n([^\r]*)', body).group(1).decode()
                    stand_in.uploads.append({"name": name, "subfolder": subfolder, "size": len(body),
                                             "png": tiny_png() in body})
                    self._send(200, {"name": name, "subfolder": subfolder, "type": "input"})
                elif self.path == "/prompt":
                    sent = json.loads(body)
                    stand_in.prompts.append(sent["prompt"])
                    if stand_in.outcome == "refuse":
                        self._send(400, {"error": {"message": "Prompt outputs failed validation"}, "node_errors": {
                            "1": {"class_type": "UNETLoader", "errors": [
                                {"message": "Value not in list", "details": "unet_name: 'x' not in []"}]}}})
                    else:
                        self._send(200, {"prompt_id": f"p{len(stand_in.prompts)}", "number": 0})
                elif self.path in ("/queue", "/interrupt"):
                    stand_in.cancels.append((self.path, json.loads(body or b"{}")))
                    self._send(200, {})
                else:
                    self._send(404, {"error": "no such endpoint"})

        return Handler
