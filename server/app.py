from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import modal
from modal.exception import NotFoundError

from server.model_manifest import (
    MANIFEST_PATH,
    link_cached_path,
    manifest_item,
    sync_prepared_model_links as _sync_model_links,
    write_model_link_manifest,
)

# ── Volumes ──
cache_vol = modal.Volume.from_name("comfy-cache", create_if_missing=True)
output_vol = modal.Volume.from_name("comfy-output", create_if_missing=True)

CACHE_MOUNT = "/cache"
OUTPUT_MOUNT = "/output"
COMFY_ROOT = "/root/comfy/ComfyUI"
WORKFLOW_SEED_DIR = "/root/comfy/workflow-seed"
CONFIG_PATH = "/root/config.toml"
DEFAULT_HF_SECRET_NAME = "ComfyUI"
DEFAULT_CIVITAI_SECRET_NAME = "civitai-api-key"
DISABLED_SECRET_NAMES = {"", "none", "false"}
MODAL_HF_SECRET_NAME_ENV = "MODAL_HF_SECRET_NAME"
MODAL_CIVITAI_SECRET_NAME_ENV = "MODAL_CIVITAI_SECRET_NAME"
CONFIG_PROFILE_ENV = "COMFYUI_CONFIG_PROFILE"
DEFAULT_CONFIG_PROFILE = "default"
EMPTY_CONFIG_PROFILE = "empty"

root_dir = Path(__file__).parent.parent
_secret_exists_cache: dict[str, bool] = {}
_missing_secret_warnings: set[str] = set()


# ── Config Profile Selection ──


def _config_profile() -> str:
    return os.environ.get(CONFIG_PROFILE_ENV, DEFAULT_CONFIG_PROFILE).strip().lower()


def _local_config_path() -> Path:
    profile = _config_profile()
    if profile == EMPTY_CONFIG_PROFILE:
        return root_dir / "config.empty.toml"
    if profile in {"", DEFAULT_CONFIG_PROFILE}:
        return root_dir / "config.toml"
    raise ValueError(
        f"Unsupported {CONFIG_PROFILE_ENV}={profile!r}. "
        f"Supported profiles: {DEFAULT_CONFIG_PROFILE}, {EMPTY_CONFIG_PROFILE}."
    )


# ── Model Download Functions ──


def _prepare_secret_env() -> dict[str, str]:
    if _config_profile() == EMPTY_CONFIG_PROFILE:
        return {
            MODAL_HF_SECRET_NAME_ENV: "none",
            MODAL_CIVITAI_SECRET_NAME_ENV: "none",
        }
    return {
        MODAL_HF_SECRET_NAME_ENV: _configured_secret_name(
            MODAL_HF_SECRET_NAME_ENV,
            DEFAULT_HF_SECRET_NAME,
        )
        or "none",
        MODAL_CIVITAI_SECRET_NAME_ENV: _configured_secret_name(
            MODAL_CIVITAI_SECRET_NAME_ENV,
            DEFAULT_CIVITAI_SECRET_NAME,
        )
        or "none",
    }


def _configured_secret_name(env_var: str, default: str) -> str | None:
    secret_name = os.environ.get(env_var)
    if secret_name is None:
        secret_name = _configured_secret_name_from_config(env_var) or default
    secret_name = secret_name.strip()
    if secret_name.lower() in DISABLED_SECRET_NAMES:
        return None
    return secret_name


def _configured_secret_name_from_config(env_var: str) -> str | None:
    try:
        from config.loader import load_config

        modal_secrets = load_config(_local_config_path()).modal_secrets
    except Exception:
        return None
    if env_var == MODAL_HF_SECRET_NAME_ENV:
        return modal_secrets.hf_secret_name
    if env_var == MODAL_CIVITAI_SECRET_NAME_ENV:
        return modal_secrets.civitai_secret_name
    return None


def _modal_secret_exists(secret_name: str) -> bool:
    if secret_name not in _secret_exists_cache:
        try:
            modal.Secret.from_name(secret_name).info()
        except NotFoundError:
            _secret_exists_cache[secret_name] = False
        else:
            _secret_exists_cache[secret_name] = True
    return _secret_exists_cache[secret_name]


def get_model_prepare_secrets() -> list[modal.Secret]:
    if _config_profile() == EMPTY_CONFIG_PROFILE:
        return []

    secret_names = [
        _configured_secret_name(MODAL_HF_SECRET_NAME_ENV, DEFAULT_HF_SECRET_NAME),
        _configured_secret_name(
            MODAL_CIVITAI_SECRET_NAME_ENV,
            DEFAULT_CIVITAI_SECRET_NAME,
        ),
    ]
    secrets: list[modal.Secret] = []
    seen: set[str] = set()
    for secret_name in secret_names:
        if secret_name is None or secret_name in seen:
            continue
        if not _modal_secret_exists(secret_name):
            if secret_name not in _missing_secret_warnings:
                print(
                    f"Warning: Modal Secret {secret_name!r} not found; "
                    "prepare will run without injecting it.",
                    flush=True,
                )
                _missing_secret_warnings.add(secret_name)
            seen.add(secret_name)
            continue
        secrets.append(modal.Secret.from_name(secret_name))
        seen.add(secret_name)
    return secrets


def _target_name(filename: str, save_as: str | None = None) -> str:
    return save_as if save_as else Path(filename).name


def sync_prepared_model_links() -> dict[str, Any]:
    return _sync_model_links(MANIFEST_PATH)


def hf_download(
    repo_id: str,
    filename: str,
    model_dir: str = f"{COMFY_ROOT}/models/checkpoints",
    save_as: str | None = None,
    force: bool = False,
) -> dict[str, str]:
    import os

    from huggingface_hub import hf_hub_download

    print(f"START huggingface {repo_id}/{filename}", flush=True)
    cached = hf_hub_download(
        repo_id=repo_id,
        filename=filename,
        cache_dir=CACHE_MOUNT,
        token=os.environ.get("HF_TOKEN"),
        force_download=force,
    )

    target = Path(model_dir) / _target_name(filename, save_as)
    link_cached_path(Path(cached), target)
    print(f"DONE huggingface {repo_id}/{filename} -> {target}", flush=True)
    return manifest_item(Path(cached), target, "huggingface")


def download_external_model(
    url: str,
    filename: str,
    model_dir: str,
    force: bool = False,
) -> dict[str, str]:
    """Cache an external weight and link it into ComfyUI's model directory.

    Args:
        url: External model endpoint.
        filename: Configured cache and symlink filename.
        model_dir: ComfyUI model directory.
        force: Refresh the weight before replacing a verified cache file.

    Returns:
        The manifest entry for the completed weight.

    Raises:
        RuntimeError: Download, verification, or linking failed.
    """
    from time import monotonic

    from server.external_download import ExternalDownloadError, cache_external_model

    cache_dir = Path(CACHE_MOUNT)
    cached_path = cache_dir / filename
    started = monotonic()
    print(f"START external {filename}", flush=True)
    try:
        downloaded = cache_external_model(url, cached_path, cache_dir / ".external-downloads", force=force)
        target_path = Path(model_dir) / filename
        link_cached_path(cached_path, target_path)
    except (ExternalDownloadError, OSError) as error:
        reason = str(error) if isinstance(error, ExternalDownloadError) else "cache filesystem error"
        raise RuntimeError(f"external model {filename}: {reason}") from None

    outcome = "downloaded" if downloaded else "cached"
    print(f"DONE external {filename} {outcome} bytes={cached_path.stat().st_size} seconds={monotonic() - started:.2f}", flush=True)
    return manifest_item(cached_path, target_path, "external")


def link_local_model(
    filename: str,
    model_dir: str,
    save_as: str | None = None,
) -> dict[str, str]:
    cached_path = Path(CACHE_MOUNT) / filename
    if not cached_path.exists():
        raise FileNotFoundError(
            f"Local model is not uploaded in comfy-cache: {cached_path}"
        )

    print(f"START local {filename}", flush=True)
    target_path = Path(model_dir) / _target_name(filename, save_as)
    link_cached_path(cached_path, target_path)
    print(f"DONE local {filename} -> {target_path}", flush=True)
    return manifest_item(cached_path, target_path, "local")


def hf_snapshot_download(
    repo_id: str,
    target_dir: str,
    force: bool = False,
) -> dict[str, str]:
    import os

    from huggingface_hub import snapshot_download

    print(f"START huggingface_snapshot {repo_id}", flush=True)
    local_dir = snapshot_download(
        repo_id=repo_id,
        cache_dir=CACHE_MOUNT,
        token=os.environ.get("HF_TOKEN"),
        force_download=force,
    )

    target_path = Path(target_dir)
    link_cached_path(Path(local_dir), target_path)
    print(f"DONE huggingface_snapshot {repo_id} -> {target_dir}", flush=True)
    return manifest_item(Path(local_dir), target_path, "huggingface_snapshot")


def _model_plan_summary(
    models: list[dict],
    models_snapshot: list[dict],
    models_ext: list[dict],
    models_local: list[dict],
) -> dict[str, Any]:
    return {
        "huggingface": [
            {
                "repo_id": model["repo_id"],
                "filename": model["filename"],
                "model_dir": model["model_dir"],
                "save_as": model.get("save_as"),
            }
            for model in models
        ],
        "huggingface_snapshot": [
            {
                "repo_id": model["repo_id"],
                "target_dir": model["target_dir"],
            }
            for model in models_snapshot
        ],
        "external": [
            {
                "filename": model["filename"],
                "model_dir": model["model_dir"],
            }
            for model in models_ext
        ],
        "local": [
            {
                "filename": model["filename"],
                "model_dir": model["model_dir"],
                "save_as": model.get("save_as"),
            }
            for model in models_local
        ],
    }


def prepare_model_links(dry_run: bool = False, force: bool = False) -> dict[str, Any]:
    from config.loader import load_config, to_legacy
    from pathlib import Path

    cfg = load_config(Path(CONFIG_PATH))
    models, models_snapshot, models_ext, models_local, _ = to_legacy(cfg)
    plan = _model_plan_summary(models, models_snapshot, models_ext, models_local)
    counts = {key: len(value) for key, value in plan.items()}
    summary: dict[str, Any] = {
        "dry_run": dry_run,
        "force": force,
        "counts": counts,
        "items": plan,
        "links": [],
    }

    print(f"START prepare_models dry_run={dry_run} force={force} counts={counts}", flush=True)
    if dry_run:
        print("DONE prepare_models dry_run", flush=True)
        return summary

    links: list[dict[str, str]] = []
    for model in models:
        links.append(
            hf_download(
                model["repo_id"],
                model["filename"],
                model["model_dir"],
                model.get("save_as"),
                force=force,
            )
        )
    for model in models_snapshot:
        links.append(
            hf_snapshot_download(
                model["repo_id"],
                model["target_dir"],
                force=force,
            )
        )
    for model in models_ext:
        links.append(
            download_external_model(
                model["url"],
                model["filename"],
                model["model_dir"],
                force=force,
            )
        )
    for model in models_local:
        links.append(
            link_local_model(
                model["filename"],
                model["model_dir"],
                model.get("save_as"),
            )
        )

    write_model_link_manifest(MANIFEST_PATH, links)
    summary["links"] = links
    summary["linked"] = len(links)
    return summary


def download_all() -> None:
    prepare_model_links(dry_run=False, force=False)


# ── Read config for build-time plugin list ──
def _get_plugins() -> list[str]:
    try:
        from config.loader import load_config, to_legacy
        cfg = load_config(_local_config_path())
        _, _, _, _, plugins = to_legacy(cfg)
        return plugins
    except Exception:
        return []


# ── Image Build ──

image = (
    modal.Image.debian_slim(python_version="3.11")
    .apt_install(
        "git",
        "git-lfs",
        "libgl1-mesa-dev",
        "libglib2.0-0",
        "aria2",
        "nginx",
    )
    .pip_install_from_requirements(str(root_dir / "requirements_comfy.txt"))
    .run_commands("comfy --skip-prompt install --nvidia")
    .run_commands("git lfs install")
    .add_local_python_source("config", copy=True)
    .add_local_python_source("server", copy=True)
    .add_local_file(str(_local_config_path()), CONFIG_PATH, copy=True)
    .add_local_file(
        str(root_dir / "server" / "nginx.conf"),
        "/root/nginx.conf",
        copy=True,
    )
    .add_local_file(
        str(root_dir / "extra_model_paths.yaml"),
        "/root/comfy/ComfyUI/extra_model_paths.yaml",
        copy=True,
    )
    .env({
        "HF_XET_HIGH_PERFORMANCE": "1",
        **_prepare_secret_env(),
    })
)

# Install custom nodes from config
for _plugin_id in _get_plugins():
    image = image.run_commands(f"comfy node install {_plugin_id}")

# Setup custom nodes from workflow deps
workflow_file_path = root_dir / "workflow_api.json"
if workflow_file_path.exists():
    image = (
        image.add_local_file(workflow_file_path, "/root/workflow_api.json", copy=True)
        .run_commands("comfy node install-deps --workflow=/root/workflow_api.json")
    )
else:
    print(
        f"Warning: {workflow_file_path} not found. "
        "API endpoint might not work without a workflow."
    )

# Copy workflows into image so they appear in ComfyUI's workflow browser
workflows_dir = root_dir / "workflows"
if workflows_dir.exists():
    image = image.add_local_dir(
        str(workflows_dir),
        str(WORKFLOW_SEED_DIR),
        copy=True,
    )


app = modal.App(name="modal-comfyui", image=image)


@app.function(
    volumes={CACHE_MOUNT: cache_vol},
    secrets=get_model_prepare_secrets(),
    timeout=60 * 60,
)
def prepare_models(dry_run: bool = False, force: bool = False) -> dict[str, Any]:
    cache_vol.reload()
    try:
        summary = prepare_model_links(dry_run=dry_run, force=force)
    finally:
        if not dry_run:
            cache_vol.commit()
    if not dry_run:
        print(f"DONE prepare_models linked={summary['linked']} manifest={MANIFEST_PATH}", flush=True)
    return summary


@app.local_entrypoint()
def prepare(dry_run: bool = False, force: bool = False) -> None:
    result = prepare_models.remote(dry_run=dry_run, force=force)
    print(json.dumps(result, indent=2))


@app.function(
    volumes={
        CACHE_MOUNT: cache_vol,
        OUTPUT_MOUNT: output_vol,
    },
    timeout=10 * 60,
)
def run_headless_inference(
    workflow_json: dict,
    session_id: str,
    input_files: dict[str, str] | None = None,
) -> dict[str, Any]:
    from server.generate import run_generate

    return run_generate(workflow_json, session_id, input_files)
