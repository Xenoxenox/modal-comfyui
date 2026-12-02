"""Headless ComfyUI inference — runs inside a Modal container.

This module defines the ``generate`` function used by ``client/infer.py``
to execute a ComfyUI workflow on a remote GPU. It is NOT registered on
a global ``app``; instead, the client creates a *per-invocation* App
with the user's chosen GPU and registers a function that calls
``run_generate`` via ``serialized=True``.
"""

from __future__ import annotations

import base64
from pathlib import Path

from server.app import cache_vol, sync_prepared_model_links
from server.comfy_runtime import ensure_runtime_dirs
from server.comfy_wrapper import ComfyExecutor

OUTPUT_MOUNT = "/output"


def run_generate(
    workflow_json: dict,
    session_id: str,
    input_files: dict[str, str] | None = None,
) -> dict:
    """Execute a workflow headlessly and return base64-encoded outputs.

    Called inside a Modal container (serialized=True). ``input_files`` maps
    safe file names to base64 payloads and is written to ComfyUI's input dir
    before the server starts, so LoadImage / Director timeline refs resolve.
    """
    cache_vol.reload()
    ensure_runtime_dirs()
    sync_prepared_model_links()

    if input_files:
        input_dir = Path("/root/comfy/ComfyUI/input")
        input_dir.mkdir(parents=True, exist_ok=True)
        for raw_name, payload in input_files.items():
            safe_name = Path(str(raw_name)).name
            if not safe_name or safe_name in {".", ".."}:
                continue
            (input_dir / safe_name).write_bytes(base64.b64decode(payload))

    executor = ComfyExecutor()
    output_files = executor.run(
        workflow_json,
        Path(f"{OUTPUT_MOUNT}/{session_id}"),
        ready_timeout=300,
        poll_timeout=3300,
    )

    created_files: dict[str, str] = {}
    for f in output_files:
        created_files[f.name] = base64.b64encode(f.read_bytes()).decode()

    return {"created_files": created_files, "session_id": session_id}
