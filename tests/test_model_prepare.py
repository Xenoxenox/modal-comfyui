from __future__ import annotations

import ast
import base64
import hashlib
import json
import re
import shutil
import socket
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from time import sleep
from types import ModuleType, SimpleNamespace
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

import pytest

from server.model_manifest import link_cached_path, manifest_item, write_model_link_manifest


@pytest.fixture
def prepare_models(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("config.loader.COMFY_ROOT", str(tmp_path / "comfy"))
    # Load real preparation functions without building a Modal image or probing secrets.
    app_path = Path(__file__).parents[1] / "server" / "app.py"
    tree = ast.parse(app_path.read_text(encoding="utf-8"))
    functions = ast.Module(
        body=[node for node in tree.body if isinstance(node, ast.FunctionDef) and not node.decorator_list],
        type_ignores=[],
    )
    namespace = {
        "Path": Path,
        "Any": object,
        "COMFY_ROOT": str(tmp_path / "comfy"),
        "CACHE_MOUNT": str(tmp_path / "cache"),
        "CONFIG_PATH": str(tmp_path / "config.toml"),
        "MANIFEST_PATH": tmp_path / "manifest.json",
        "link_cached_path": link_cached_path,
        "manifest_item": manifest_item,
        "write_model_link_manifest": write_model_link_manifest,
    }
    exec(compile(functions, str(app_path), "exec", flags=__import__("__future__").annotations.compiler_flag), namespace)
    return namespace["prepare_model_links"]


@pytest.mark.parametrize("source", ["huggingface", "huggingface_snapshot", "local"])
def test_prepare_persists_loadable_cached_model(tmp_path: Path, monkeypatch, prepare_models, source) -> None:
    cached = tmp_path / "cache" / "weight.safetensors"
    cached.parent.mkdir()
    cached.write_bytes(b"cached-model-content")
    if source == "huggingface_snapshot":
        cached = cached.parent
    hub = ModuleType("huggingface_hub")
    hub.hf_hub_download = lambda **kwargs: str(cached)
    hub.snapshot_download = lambda **kwargs: str(cached)
    monkeypatch.setitem(sys.modules, "huggingface_hub", hub)
    if source == "huggingface_snapshot":
        fields = f'repo_id = "owner/model"\ntarget_dir = "{(tmp_path / "diffusers/model").as_posix()}"'
    elif source == "local":
        fields = 'filename = "weight.safetensors"\nmodel_dir = "diffusion_models"'
    elif source == "huggingface":
        fields = 'repo_id = "owner/model"\nfilename = "weight.safetensors"\nmodel_dir = "diffusion_models"'
    (tmp_path / "config.toml").write_text(f'[models.example]\nsource = "{source}"\n{fields}\n', encoding="utf-8")
    result = prepare_models()
    assert result["linked"] == 1
    manifest = json.loads((tmp_path / "manifest.json").read_text())
    target = Path(result["links"][0]["target_path"])
    assert target.is_symlink()
    model_file = target / "weight.safetensors" if target.is_dir() else target
    assert model_file.read_bytes() == b"cached-model-content"
    assert manifest[0]["cache_path"] == str(cached)


@pytest.fixture
def delivery():
    if shutil.which("aria2c") is None:
        pytest.skip("aria2c is required for external download integration tests")
    state = SimpleNamespace(
        payload=b"complete model" * (512 * 1024), ranges=True, cut=False, bad_digest=False,
        rejected=False, expired=False, resolutions=0, transfers=[], requests=[],
    )

    class ModelHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            state.requests.append((self.path, self.headers.get("Authorization")))
            if self.path.startswith("/api/download/models/"):
                if state.rejected:
                    self.send_error(401)
                    return
                state.resolutions += 1
                self.send_response(302)
                self.send_header("Location", f"/model?signature=signed-secret-{state.resolutions}")
                self.end_headers()
                return
            if self.path.startswith("/api/v1/model-versions/"):
                self.send_error(404)
                return
            request_range = self.headers.get("Range")
            if state.expired and "signature=signed-secret-1" in self.path and (request_range != "bytes=0-0" or state.transfers):
                state.transfers.append(request_range)
                self.send_error(403)
                return
            size = len(state.payload)
            start, end = 0, size - 1
            if state.ranges and request_range:
                match = re.fullmatch(r"bytes=(\d+)-(\d*)", request_range)
                assert match is not None
                start = int(match[1])
                end = int(match[2]) if match[2] else end
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            else:
                self.send_response(200)
            self.send_header("Content-Length", str(end - start + 1))
            digest = bytes(32) if state.bad_digest else hashlib.sha256(state.payload).digest()
            self.send_header("Repr-Digest", f"sha-256=:{base64.b64encode(digest).decode()}:")
            self.send_header("ETag", '"stable"')
            self.end_headers()
            interrupted = state.cut and request_range != "bytes=0-0"
            if request_range != "bytes=0-0":
                state.transfers.append(request_range)
            try:
                if interrupted:
                    end = min(end, 4 * 1024**2 - 1)
                self.wfile.write(state.payload[start:end + 1])
                if interrupted and end >= start:
                    # Give aria2's one-second checkpoint a chance to record the bytes.
                    sleep(1.25)
                    self.connection.shutdown(socket.SHUT_WR)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), ModelHandler) as server:
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        worker.start()
        try:
            state.url = f"http://127.0.0.1:{server.server_port}"
            yield state
        finally:
            server.shutdown()
            worker.join()


def _set_external_config(path: Path, url: str) -> None:
    (path / "config.toml").write_text(
        '[models.example]\nsource = "external"\nfilename = "weight.safetensors"\n'
        f'model_dir = "diffusion_models"\nurl = "{url}"\n', encoding="utf-8",
    )


@pytest.mark.parametrize("cached", [b"short", b""])
def test_prepare_replaces_truncated_external_cache(tmp_path, prepare_models, delivery, cached) -> None:
    delivery.ranges = False
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / "weight.safetensors").write_bytes(cached)
    _set_external_config(tmp_path, delivery.url + "/model")
    result = prepare_models()
    target = Path(result["links"][0]["target_path"])
    assert target.is_symlink()
    assert target.read_bytes() == delivery.payload
    assert delivery.transfers == [None]


@pytest.mark.parametrize("remove_control_file", [False, True])
def test_prepare_resumes_without_replacing_manifest_on_failure(tmp_path, prepare_models, delivery, remove_control_file) -> None:
    manifest = tmp_path / "manifest.json"
    manifest.write_text('[{"source": "last-success"}]', encoding="utf-8")
    _set_external_config(tmp_path, delivery.url + "/model")
    delivery.cut = True
    with pytest.raises(RuntimeError, match="aria2c failed"):
        prepare_models()
    assert json.loads(manifest.read_text()) == [{"source": "last-success"}]
    assert not (tmp_path / "cache" / "weight.safetensors").exists()
    staging_files = list((tmp_path / "cache").rglob("weight.part*"))
    before_retry = {path.name: path.stat().st_size for path in staging_files}
    if remove_control_file:
        for path in staging_files:
            if path.suffix == ".aria2":
                path.unlink()

    delivery.cut = False
    delivery.transfers.clear()
    result = prepare_models()
    assert any(r and re.match(r"bytes=[1-9]\d*-", r) for r in delivery.transfers), (
        before_retry, delivery.transfers
    )
    assert Path(result["links"][0]["target_path"]).read_bytes() == delivery.payload
    assert json.loads(manifest.read_text()) == result["links"]


def test_prepare_dry_run_and_verified_cache_hit_need_no_network(tmp_path, prepare_models, delivery) -> None:
    _set_external_config(tmp_path, delivery.url + "/model?token=private-url-token")
    preview = prepare_models(dry_run=True)
    assert not delivery.requests and not (tmp_path / "cache").exists()
    assert "private-url-token" not in json.dumps(preview)
    prepare_models()
    delivery.requests.clear()
    prepare_models()
    assert not delivery.requests


def test_failed_forced_refresh_preserves_verified_weight(tmp_path, prepare_models, delivery) -> None:
    _set_external_config(tmp_path, delivery.url + "/model")
    initial = prepare_models()
    original = delivery.payload
    delivery.payload = b"new binary contents" * (200 * 1024)
    delivery.bad_digest = True
    with pytest.raises(RuntimeError, match="verification"):
        prepare_models(force=True)
    assert Path(initial["links"][0]["target_path"]).read_bytes() == original
    assert json.loads((tmp_path / "manifest.json").read_text()) == initial["links"]


def test_large_external_weight_uses_segmented_ranges(tmp_path, prepare_models, delivery, monkeypatch) -> None:
    from server import external_download

    monkeypatch.setattr(external_download, "_LARGE_FILE", 16 * 1024**2)
    delivery.payload = b"segment payload " * (2 * 1024**2)
    _set_external_config(tmp_path, delivery.url + "/model")
    result = prepare_models()
    assert Path(result["links"][0]["target_path"]).read_bytes() == delivery.payload
    assert any(r and not r.startswith("bytes=0-") for r in delivery.transfers)


@pytest.mark.parametrize("rejected", [False, True])
def test_civitai_auth_and_delivery_urls_are_private(tmp_path, prepare_models, delivery, monkeypatch, capsys, rejected) -> None:
    from server import external_download

    def route_civitai(request, **kwargs):
        url = urlsplit(request.full_url)
        if url.hostname == "civitai.com":
            local = Request(delivery.url + url.path, headers=request.headers)
            local.unredirected_hdrs.update(request.unredirected_hdrs)
            request = local
        return urlopen(request, **kwargs)

    monkeypatch.setattr(external_download, "urlopen", route_civitai)
    monkeypatch.setenv("CIVITAI_API_KEY", "api-key-secret")
    _set_external_config(tmp_path, "https://civitai.com/api/download/models/42")
    delivery.expired = True
    delivery.rejected = rejected
    if rejected:
        with pytest.raises(RuntimeError, match="HTTP 401") as error:
            prepare_models()
        assert delivery.requests == [("/api/download/models/42", "Bearer api-key-secret")]
        assert "api-key-secret" not in str(error.value)
    else:
        result = prepare_models()
        assert delivery.resolutions == 2
        assert all(auth is None for path, auth in delivery.requests if path.startswith("/model"))
        assert Path(result["links"][0]["target_path"]).read_bytes() == delivery.payload
    output = capsys.readouterr()
    for secret in ("api-key-secret", "signed-secret-"):
        assert secret not in output.out + output.err
