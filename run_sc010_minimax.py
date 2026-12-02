"""Headless MiniMax H3 r2v run for the SC_010 reference package."""

from __future__ import annotations

import argparse
import base64
import json
from pathlib import Path

from server.app import app, run_headless_inference

PROJECT = Path("/mnt/f/modal-goo/workplaces/风笛")
PACKAGE = PROJECT / "exports" / "SC_010_reference_r0001" / "minimax"

parser = argparse.ArgumentParser()
parser.add_argument("--workflow", type=Path, default=PACKAGE / "minimax_h3_r2v_api.json")
parser.add_argument("--inputs", type=Path, default=PACKAGE / "inputs")
parser.add_argument("--output", type=Path, default=PACKAGE / "output")
parser.add_argument("--session", default="sc010-minimax-r0001")
parser.add_argument("--gpu", default="A100-80GB")
parser.add_argument("--timeout", type=int, default=3600)
args = parser.parse_args()

workflow = json.loads(args.workflow.read_text(encoding="utf-8"))
input_files = {
    p.name: base64.b64encode(p.read_bytes()).decode("ascii")
    for p in sorted(args.inputs.iterdir())
    if p.is_file()
}
args.output.mkdir(parents=True, exist_ok=True)
print(f"workflow={args.workflow} inputs={len(input_files)} session={args.session} gpu={args.gpu}")

remote = run_headless_inference.with_options(gpu=args.gpu, timeout=args.timeout)

with app.run(name="comfyui-sc010"):
    call = remote.spawn(workflow, args.session, input_files)
    print(f"function_call={call.object_id}", flush=True)
    result = call.get()

for name, payload in result.get("created_files", {}).items():
    path = args.output / Path(name).name
    path.write_bytes(base64.b64decode(payload))
    print(f"wrote {path} {path.stat().st_size} bytes")
print("@@MINIMAX_DONE@@", flush=True)
