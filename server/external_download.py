"""Download and validate external model weights in the Modal Volume.

File Name: external_download.py
Description: Resumes staged transfers and promotes verified model weights.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import subprocess
from dataclasses import dataclass
from http.client import HTTPException, HTTPResponse
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen


# ============================================================================
# 1. SOURCE METADATA
# ============================================================================

_CIVITAI_HOSTS = {"civitai.com", "www.civitai.com", "civitai.red", "www.civitai.red"}
_LARGE_FILE = 256 * 1024**2
_PROBE_TIMEOUT = 10


class ExternalDownloadError(RuntimeError):
    """Report a transfer failure without request URLs or downloader output."""


class _HTTPFailure(ExternalDownloadError):
    def __init__(self, status: int) -> None:
        super().__init__(f"source returned HTTP {status}")
        self.status = status


@dataclass(frozen=True)
class _Source:
    url: str
    size: int | None
    etag: str | None
    sha256: str | None
    ranges: bool


def _open(url: str, *, key: str | None = None, probe: bool = False) -> HTTPResponse:
    try:
        if urlsplit(url).scheme not in {"http", "https"} or any(ord(char) <= 32 for char in url):
            raise ExternalDownloadError("expected an HTTP(S) URL")
        # Civitai rejects urllib's default User-Agent on its model API.
        headers = {"User-Agent": "Wget/1.21.3"}
        if probe:
            headers.update({"Range": "bytes=0-0", "Accept-Encoding": "identity"})
        request = Request(url, headers=headers)
        if key:
            # urllib never forwards an unredirected header to the delivery host.
            request.add_unredirected_header("Authorization", f"Bearer {key}")
        return urlopen(request, timeout=_PROBE_TIMEOUT)
    except HTTPError as error:
        error.close()
        raise _HTTPFailure(error.code) from None
    except (OSError, HTTPException, ValueError):
        raise ExternalDownloadError("source request failed") from None


def _civitai_metadata_url(url: str) -> str | None:
    origin = urlsplit(url)
    version = re.fullmatch(r"/api/download/models/(\d+)/?", origin.path)
    if origin.scheme == "https" and origin.hostname in _CIVITAI_HOSTS and version:
        return f"https://{origin.hostname}/api/v1/model-versions/{version[1]}"
    return None


def _civitai_hash(url: str, key: str | None, filename: str | None, size: int | None) -> str | None:
    try:
        with _open(url, key=key) as response:
            metadata = json.loads(response.read(1024 * 1024))
    except (ExternalDownloadError, OSError, HTTPException, ValueError):
        return None
    files = metadata.get("files", []) if isinstance(metadata, dict) else []
    if not isinstance(files, list):
        return None
    candidates = [file for file in files if isinstance(file, dict) and file.get("name") == filename]
    if not candidates and size is not None:
        candidates = [
            file for file in files
            if isinstance(file, dict) and isinstance(file.get("sizeKB"), (int, float))
            and abs(file["sizeKB"] * 1024 - size) < 1024
        ]
    if len(candidates) == 1:
        hashes = candidates[0].get("hashes")
        sha256 = hashes.get("SHA256") if isinstance(hashes, dict) else None
        if isinstance(sha256, str) and re.fullmatch(r"[a-fA-F0-9]{64}", sha256):
            return sha256.lower()
    return None


def _probe(url: str, key: str | None = None, metadata_url: str | None = None) -> _Source:
    with _open(url, key=key, probe=True) as response:
        if response.status == 206:
            content_range = re.fullmatch(r"bytes 0-0/([1-9]\d*)", response.headers.get("Content-Range", ""))
            if content_range is None:
                raise ExternalDownloadError("source returned an invalid Content-Range")
            size = int(content_range[1])
        elif response.status == 200:
            content_length = response.headers.get("Content-Length", "")
            size = int(content_length) if content_length.isdecimal() else None
        else:
            raise ExternalDownloadError(f"unexpected source response HTTP {response.status}")
        if size == 0 or response.headers.get_content_type() in {"text/html", "application/json"}:
            raise ExternalDownloadError("source returned no model data")
        name = response.headers.get_filename()
        delivery_url = response.geturl()
        ranges = response.status == 206
        etag = response.headers.get("ETag", "")
        etag = etag if re.fullmatch(r'"[\x21\x23-\x7e]*"', etag) else None
        # A partial response's Content-Digest can describe just the one-byte probe.
        digest = response.headers.get("Repr-Digest", "")
        if not digest and not ranges:
            digest = response.headers.get("Content-Digest", "")
    if key and urlsplit(delivery_url).netloc == urlsplit(url).netloc and delivery_url == url:
        raise ExternalDownloadError("authenticated source did not return a delivery URL")
    sha256 = None
    match = re.search(r"(?:^|,\s*)sha-256=:([A-Za-z0-9+/]{43}=):", digest, re.I)
    if match:
        sha256 = base64.b64decode(match[1]).hex()
    if sha256 is None and metadata_url:
        sha256 = _civitai_hash(metadata_url, key, name, size)
    return _Source(delivery_url, size, etag, sha256, ranges)


# ============================================================================
# 2. CACHE AND TRANSFER
# ============================================================================


def _read_state(path: Path) -> object:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return None


def _write_state(path: Path, state: list) -> None:
    pending = path.with_suffix(".tmp")
    pending.write_text(json.dumps(state), encoding="utf-8")
    pending.replace(path)


def _receipt(path: Path, identity: str) -> list | None:
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    return [identity, info.st_size, info.st_mtime_ns] if info.st_size else None


def _valid(path: Path, source: _Source, *, downloaded: bool = False) -> bool:
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        return False
    if not size or (source.size is not None and size != source.size):
        return False
    if source.sha256:
        with path.open("rb") as file:
            return hashlib.file_digest(file, "sha256").hexdigest() == source.sha256
    return downloaded or source.size is not None


def _transfer(source: _Source, staged: Path, connections: int, *, resume: bool) -> int:
    command = [
        "aria2c", "--no-conf", "--input-file=-", "--quiet=true", "--download-result=hide",
        "--auto-file-renaming=false", "--allow-overwrite=true", "--file-allocation=none",
        "--connect-timeout=10", "--timeout=30", "--max-tries=2", "--retry-wait=1",
        "--max-file-not-found=1", "--auto-save-interval=1", "--min-split-size=8M",
        f"--split={connections}", f"--max-connection-per-server={connections}",
        f"--continue={'true' if resume else 'false'}",
        f"--always-resume={'true' if resume else 'false'}",
        f"--dir={staged.parent}",
    ]
    if any(ord(char) <= 32 for char in source.url):
        raise ExternalDownloadError("invalid delivery URL")
    inputs = f"{source.url}\n  out={staged.name}\n"
    if source.etag and (resume or connections > 1):
        inputs += f"  header=If-Match: {source.etag}\n"
    try:
        env = {key: value for key, value in os.environ.items() if key not in {"CIVITAI_API_KEY", "HF_TOKEN"}}
        subprocess.run(
            command, input=inputs, text=True, env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True,
        )
    except subprocess.CalledProcessError as error:
        return error.returncode
    except OSError:
        raise ExternalDownloadError("could not start aria2c") from None
    return 0


def cache_external_model(url: str, target: Path, workspace: Path, *, force: bool = False) -> bool:
    """Prepare an external weight at its final cache path.

    Args:
        url: Configured HTTP(S) model URL, without runtime credentials.
        target: Final file in the Modal Volume.
        workspace: Private staging directory on the same Volume as target.
        force: Transfer to a fresh staging file before replacing a cached weight.

    Returns:
        True when a weight was downloaded, or False when a verified cache file was reused.

    Raises:
        ExternalDownloadError: A source, transfer, or integrity check failed.
        OSError: Cache state could not be written or promoted.
    """
    identity = hashlib.sha256(url.encode()).hexdigest()
    workspace = workspace / hashlib.sha256(str(target).encode()).hexdigest()
    workspace.mkdir(parents=True, exist_ok=True)
    staged = workspace / "weight.part"
    receipt_path = workspace / "verified.json"
    resume_path = workspace / "resume.json"
    control = staged.with_name(staged.name + ".aria2")
    receipt = _receipt(target, identity)
    if not force and receipt is not None and _read_state(receipt_path) == receipt:
        return False

    def discard_partial() -> None:
        for path in (staged, control, resume_path):
            path.unlink(missing_ok=True)

    if force:
        discard_partial()
    try:
        metadata_url = _civitai_metadata_url(url)
    except ValueError:
        raise ExternalDownloadError("invalid source URL") from None
    key = os.environ.get("CIVITAI_API_KEY") if metadata_url else None
    source = _probe(url, key, metadata_url)
    if not force and _valid(target, source):
        _write_state(receipt_path, _receipt(target, identity))
        discard_partial()
        return False

    for attempt in range(2):
        version = source.sha256 or source.etag
        can_resume = source.ranges and source.size is not None and version is not None
        connections = 4 if source.ranges and source.size is not None and source.size >= _LARGE_FILE else 1
        resume_state = [identity, source.size, version, connections]
        partial = _receipt(staged, identity)
        # A single stream writes a contiguous prefix that aria2 can resume without a control file.
        has_progress = partial is not None and (
            control.is_file() or (connections == 1 and source.size is not None and partial[1] < source.size)
        )
        if not can_resume or _read_state(resume_path) != resume_state or not has_progress:
            discard_partial()
        if can_resume:
            _write_state(resume_path, resume_state)
        status = _transfer(source, staged, connections, resume=can_resume)
        if status == 8 and (can_resume or connections > 1):
            discard_partial()
            status = _transfer(source, staged, 1, resume=False)
        if status == 0:
            break
        if attempt == 0 and metadata_url and source.url != url:
            try:
                _probe(source.url)
            except _HTTPFailure as error:
                if error.status in {401, 403, 410}:
                    source = _probe(url, key, metadata_url)
                    continue
            except ExternalDownloadError:
                pass
        raise ExternalDownloadError(f"aria2c failed (exit {status})")

    if not _valid(staged, source, downloaded=True):
        discard_partial()
        raise ExternalDownloadError("downloaded model failed size or SHA-256 verification")
    target.parent.mkdir(parents=True, exist_ok=True)
    staged.replace(target)
    _write_state(receipt_path, _receipt(target, identity))
    discard_partial()
    return True
