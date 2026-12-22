#!/usr/bin/env python
"""Kimodo generation and runtime helpers used by the QuickServer supervisor.

TCP routing, Session state, and process lifecycle live in ``quickserver_cli``.
This module owns model provisioning, Kimodo generation, output conversion, and
the shared runtime checks that those services call.
"""

import json
import math
import os
import copy
from pathlib import Path
import shutil
import sys
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, replace
from typing import Any

import numpy as np
from tqdm.auto import tqdm

from core import quickserver_assets as assets
from core.protocol.kmb_motion import KmbClipMask, KmbMotion, clip_source_frame_indices, encode_kmb1, parse_constraints, parse_kmb1, parse_kmb_clip
from core.protocol.timeline_segments import parse_timeline_segments
from core.height_constraints import normalize_height_targets, apply_height_targets
from kimodo.frame_time import seconds_to_frame_count, seconds_to_protocol_frame_index


class GenerateCancelledError(Exception):
    pass


@dataclass
class GenerationArtifact:
    """One backend-owned generation result kept for the lifetime of a request.

    The motion dictionary is deliberately retained instead of being written to a
    temporary file.  Later stages can consume it directly, while the finalizer
    can choose either the final cropped artifact or the complete debug sequence.
    Frame ranges are always absolute request-frame ranges.
    """

    name: str
    start_frame: int
    end_frame_exclusive: int
    output: dict
    constraints_json: str
    purpose: str = ""
    debug_constraints_json: str = ""

    @property
    def frame_count(self) -> int:
        return max(0, self.end_frame_exclusive - self.start_frame)


def _motion_output_frame_count(output: dict | None) -> int:
    if not isinstance(output, dict):
        return 0
    value = output.get("posed_joints")
    try:
        array = np.asarray(value)
        return int(array.shape[1]) if array.ndim >= 2 else 0
    except Exception:
        return 0


def _crop_motion_output(output: dict, start_frame: int, frame_count: int) -> dict:
    """Crop common model time-series fields without mutating the source artifact."""
    if not isinstance(output, dict):
        return output
    total = _motion_output_frame_count(output)
    if total <= 0:
        return dict(output)
    start = max(0, min(int(start_frame), total))
    end = max(start, min(total, start + max(0, int(frame_count))))
    cropped = dict(output)
    for key, value in output.items():
        if key.startswith("_") or not isinstance(value, np.ndarray):
            continue
        if value.ndim >= 2 and value.shape[1] == total:
            cropped[key] = value[:, start:end].copy()
    return cropped


def _concatenate_motion_outputs(outputs: list[dict]) -> dict:
    """Join time-series fields from real stage outputs in call order."""
    valid = [output for output in outputs if _motion_output_frame_count(output) > 0]
    if not valid:
        raise ValueError("Debug generation has no motion artifacts to concatenate.")
    keys = set.intersection(*({
        key for key, value in output.items()
        if not key.startswith("_") and isinstance(value, np.ndarray)
        and value.ndim >= 2 and value.shape[1] == _motion_output_frame_count(output)
    } for output in valid))
    joined = {}
    for key in keys:
        arrays = [output[key] for output in valid]
        if any(array.shape[:1] + array.shape[2:] != arrays[0].shape[:1] + arrays[0].shape[2:] for array in arrays[1:]):
            continue
        joined[key] = np.concatenate(arrays, axis=1)
    if "posed_joints" not in joined:
        raise ValueError("Debug generation artifacts do not share a compatible posed_joints layout.")
    return joined


def _output_walking_distance(output: dict | None) -> float | None:
    """Measure planar travel distance from a generated root trajectory."""
    if not isinstance(output, dict):
        return None
    positions = output.get("smooth_root_pos")
    if positions is None:
        positions = output.get("smooth_root_2d")
    if positions is None:
        positions = output.get("root_positions")
    if positions is None:
        return None
    points = np.asarray(positions)
    if points.ndim == 3:
        points = points[0]
    if points.ndim != 2 or points.shape[0] < 2 or points.shape[1] < 2:
        return None
    if points.shape[1] >= 3:
        points = points[:, [0, 2]]
    distance = float(np.linalg.norm(np.diff(points.astype(np.float32), axis=0), axis=1).sum())
    return distance if math.isfinite(distance) else None


def _default_bridge_log_path(root: str) -> str:
    if not root:
        return ""
    return os.path.join(root, "log", "bridge_server.log")


def _detect_nvidia_smi_free_vram_gb(index: int) -> float | None:
    executable = shutil.which("nvidia-smi")
    if not executable:
        return None
    try:
        result = subprocess.run(
            [executable, "--id", str(index), "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
            check=True,
            capture_output=True,
            text=True,
            timeout=3,
        )
        free_mib = float(result.stdout.strip().splitlines()[0].strip())
        return free_mib / 1024.0 if math.isfinite(free_mib) and free_mib >= 0.0 else None
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return None


def _detect_free_vram_gb(device: str | None = None) -> float:
    """Best-effort currently free accelerator memory in GiB."""
    try:
        import torch

        target = str(device or "").strip().lower()
        if target.startswith("cuda") and torch.cuda.is_available() and torch.cuda.device_count() > 0:
            index = int(target.split(":", 1)[1]) if ":" in target else 0
            if sys.platform == "win32" and "nvidia" in torch.cuda.get_device_name(index).lower():
                # Under Windows WDDM, PyTorch's free-memory view can miss VRAM
                # already committed by other processes; use the adapter-wide reading.
                nvidia_free = _detect_nvidia_smi_free_vram_gb(index)
                if nvidia_free is not None:
                    return nvidia_free
            free, _ = torch.cuda.mem_get_info(index)
            return float(free) / (1024 ** 3)
        if target.startswith("mps") and torch.backends.mps.is_available():
            recommended = getattr(torch.mps, "recommended_max_memory", None)
            if callable(recommended):
                allocated = getattr(torch.mps, "current_allocated_memory", lambda: 0)()
                return max(0.0, float(recommended() - allocated) / (1024 ** 3))
            return assets.KIMODO_ACCELERATOR_MIN_GB
        if target.startswith("xpu") and hasattr(torch, "xpu") and torch.xpu.is_available():
            index = int(target.split(":", 1)[1]) if ":" in target else 0
            props = torch.xpu.get_device_properties(index)
            total = getattr(props, "total_memory", 0)
            return float(total) / (1024 ** 3) if total else assets.KIMODO_ACCELERATOR_MIN_GB
    except Exception:
        pass
    return 0.0


def _detect_mps_available() -> bool:
    try:
        import torch

        return bool(torch.backends.mps.is_available())
    except Exception:
        return False


def _write_text_atomic(path: str, content: str) -> None:
    dir_path = os.path.dirname(path)
    if dir_path:
        os.makedirs(dir_path, exist_ok=True)
    tmp_path = f"{path}.tmp.{os.getpid()}"
    with open(tmp_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(content)
        f.flush()
        os.fsync(f.fileno())
    for _ in range(30):
        try:
            os.replace(tmp_path, path)
            return
        except PermissionError:
            time.sleep(0.05)
    # Fallback for Windows file sharing edge-cases: overwrite directly.
    for _ in range(30):
        try:
            with open(path, "w", encoding="utf-8", newline="\n") as f:
                f.write(content)
                f.flush()
                os.fsync(f.fileno())
            try:
                os.remove(tmp_path)
            except Exception:
                pass
            return
        except PermissionError:
            time.sleep(0.05)
    raise PermissionError(f"Failed to write file after retries: {path}")


def _out(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def _log(msg: str):
    line = str(msg)
    verbose_network_log = os.environ.get("KIMODO_BRIDGE_VERBOSE_NETWORK_LOG", "").strip() == "1"
    if not verbose_network_log:
        if line.startswith("[bridge] accept "):
            return
    log_path = os.environ.get("KIMODO_BRIDGE_LOG", "")
    direct_only = os.environ.get("KIMODO_BRIDGE_LOG_DIRECT_ONLY", "").strip() == "1"
    sys.stderr.write(line + "\n")
    sys.stderr.flush()
    if direct_only:
        return
    if not log_path:
        root = os.environ.get("KIMODO_ROOT_PATH", "")
        if root:
            log_path = _default_bridge_log_path(root)
    if not log_path:
        return
    try:
        log_dir = os.path.dirname(log_path)
        if log_dir:
            os.makedirs(log_dir, exist_ok=True)
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


class _BridgeAssetLogger:
    def log(self, message: str) -> None:
        _log(message)


@dataclass(frozen=True)
class _BridgeProvisionPlan:
    resolved_model: assets.ResolvedModel
    models_root: Path
    using_external_models: bool
    runtime_decision: assets.TextEncoderRuntimeDecision
    text_encoder_layout: assets.TextEncoderLayoutSpec

    @property
    def encoder_route(self) -> str:
        return self.runtime_decision.encoder_route


@dataclass(frozen=True)
class _RuntimeSelfCheckResult:
    backend_profile: str
    runtime_device: str
    kernel_ok: bool
    bnb_present: bool
    bnb_ok: bool
    nf4_available: bool
    int8_accelerator_available: bool
    fp16_accelerator_available: bool
    free_vram_gb: float

def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return bool(default)
    return raw not in ("0", "false", "no", "off")


def _ensure_asset_ready(
    asset: assets.AssetSpec,
    target_dir: Path,
    logger: _BridgeAssetLogger,
    recovery_flag_dir: Path,
    download_counter: list[int],
    *,
    force_site: assets.DownloadSite | None,
    allow_download: bool,
    cancel_event: threading.Event | None = None,
) -> None:
    assets.raise_if_download_cancelled(cancel_event)
    if assets.asset_is_ready(asset, target_dir):
        logger.log(f"[SKIP] {asset.label} ready: {target_dir}")
        return
    if target_dir.exists():
        logger.log(f"[INFO] {asset.label} exists but looks incomplete, refreshing: {target_dir}")
    assets.ensure_asset_present(
        asset,
        target_dir,
        logger,
        recovery_flag_dir,
        download_counter,
        force_site=force_site,
        allow_download=allow_download,
        cancel_event=cancel_event,
    )


def _build_bridge_provision_plan(
    kimodo_root: str,
    requested_model: str,
    *,
    runtime_profile: _RuntimeSelfCheckResult,
    encoder_free_vram_gb: float | None = None,
) -> _BridgeProvisionPlan:
    root_path = Path(kimodo_root).resolve()
    requested_path = Path(str(requested_model or "")).expanduser()
    if requested_path.is_file() and requested_path.name.lower() == "config.yaml":
        requested_path = requested_path.parent
    if requested_path.is_dir() and (requested_path / "config.yaml").is_file():
        resolved_model = assets.ResolvedModel(
            requested_name=str(requested_model),
            local_name=requested_path.name,
            modelscope_repo="",
            huggingface_repo="",
        )
        models_root, using_external_models = requested_path.parent.resolve(), True
    else:
        resolved_model = assets.resolve_main_model(requested_model)
        models_root, using_external_models = assets.resolve_models_root(
            root_path,
            os.environ.get("KIMODO_MODELS_ROOT"),
        )
    if encoder_free_vram_gb is None:
        motion_required_gb = assets.motion_model_min_free_vram_gb(resolved_model.local_name)
        free_vram_gb = runtime_profile.free_vram_gb
        if runtime_profile.runtime_device != "cpu" and free_vram_gb < motion_required_gb:
            raise RuntimeError(
                "GPU out of memory before model load: "
                f"{resolved_model.local_name} needs at least {motion_required_gb:g}GB free, "
                f"but only {free_vram_gb:.2f}GB is available."
            )
        encoder_free_vram_gb = max(0.0, free_vram_gb - motion_required_gb)
    runtime_decision = assets.resolve_text_encoder_runtime(
        os.environ.get("KIMODO_TEXT_ENCODER_MODE"),
        runtime_profile.runtime_device,
        encoder_free_vram_gb,
        nf4_available=runtime_profile.nf4_available,
        int8_accelerator_available=runtime_profile.int8_accelerator_available,
        fp16_accelerator_available=runtime_profile.fp16_accelerator_available,
    )
    if _env_flag("KIMODO_TEXT_ENCODER_FORCE_CPU", False):
        runtime_decision = assets.force_text_encoder_cpu(runtime_decision)
    text_encoder_layout = assets.select_text_encoder_layout_for_route(
        runtime_decision.encoder_route,
        models_root,
        runtime_decision.encoder_device,
    )
    return _BridgeProvisionPlan(
        resolved_model=resolved_model,
        models_root=models_root,
        using_external_models=using_external_models,
        runtime_decision=runtime_decision,
        text_encoder_layout=text_encoder_layout,
    )


def _apply_bridge_runtime_env(kimodo_root: str, plan: _BridgeProvisionPlan) -> None:
    root_path = Path(kimodo_root).resolve()
    source_root = root_path / "kimodo"
    if not (source_root / "pyproject.toml").is_file():
        source_root = root_path
    runtime_env = assets.build_runtime_env(
        root_dir=root_path,
        source_root=source_root,
        models_root=plan.models_root,
        text_encoder_mode=plan.runtime_decision.mode,
        encoder_device=plan.runtime_decision.encoder_device,
        encoder_route=plan.encoder_route,
        encoder_layout_id=plan.text_encoder_layout.layout_id,
    )
    assets.scrub_removed_runtime_env(os.environ)
    os.environ.update(runtime_env)


def _provision_bridge_assets(
    kimodo_root: str,
    requested_model: str,
    *,
    runtime_profile: _RuntimeSelfCheckResult,
    force_download_site: assets.DownloadSite | None = None,
    encoder_free_vram_gb: float | None = None,
    cancel_event: threading.Event | None = None,
) -> _BridgeProvisionPlan:
    assets.raise_if_download_cancelled(cancel_event)
    plan = _build_bridge_provision_plan(
        kimodo_root,
        requested_model,
        runtime_profile=runtime_profile,
        encoder_free_vram_gb=encoder_free_vram_gb,
    )
    logger = _BridgeAssetLogger()
    recovery_flag_dir = Path(kimodo_root).resolve() / "archive" / "recovery_flags"
    recycle_dir = Path(kimodo_root).resolve() / "archive" / "recycle"
    allow_download = True
    download_counter = [0]

    _apply_bridge_runtime_env(kimodo_root, plan)
    if allow_download:
        plan.models_root.mkdir(parents=True, exist_ok=True)

    logger.log(
        f"[PHASE] download begin action=asset_provision model={plan.resolved_model.local_name} "
        f"models_root={plan.models_root}"
    )
    logger.log(
        f"[bridge] asset plan: model={plan.resolved_model.local_name} "
        f"models_root={plan.models_root} encoder_route={plan.encoder_route} "
        f"encoder_device={plan.runtime_decision.encoder_device} "
        f"encoder_layout={plan.text_encoder_layout.layout_id} "
        f"external_models_root={plan.using_external_models}"
    )
    encoder_primary_dir, encoder_peft_dir = assets.resolve_text_encoder_layout_paths(
        plan.text_encoder_layout,
        plan.models_root,
    )
    logger.log(
        f"[INFO] Text encoder layout selected: {plan.text_encoder_layout.layout_id} "
        f"label={plan.text_encoder_layout.label} primary={encoder_primary_dir}"
        + (f" peft={encoder_peft_dir}" if encoder_peft_dir is not None else "")
    )

    main_asset = assets.AssetSpec(
        label="main model",
        local_dir_name=plan.resolved_model.local_name,
        modelscope_repo=plan.resolved_model.modelscope_repo,
        huggingface_repo=plan.resolved_model.huggingface_repo,
    )
    main_dir = assets.local_model_dir(plan.models_root, plan.resolved_model)
    _ensure_asset_ready(
        main_asset,
        main_dir,
        logger,
        recovery_flag_dir,
        download_counter,
        force_site=force_download_site,
        allow_download=allow_download,
        cancel_event=cancel_event,
    )

    encoder_assets = list(plan.text_encoder_layout.download_assets)

    for encoder_asset in encoder_assets:
        _ensure_asset_ready(
            encoder_asset,
            plan.models_root / encoder_asset.local_dir_name,
            logger,
            recovery_flag_dir,
            download_counter,
            force_site=force_download_site,
            allow_download=allow_download,
            cancel_event=cancel_event,
        )

    if assets.should_inject_once(
        recovery_flag_dir,
        "model_missing_after_download",
        "KIMODO_TEST_INJECT_MODEL_MISSING_AFTER_DOWNLOAD_ONCE",
    ):
        logger.log(f"[TEST] Injected model-missing-once by archiving downloaded asset dir: {main_dir}")
        assets.archive_path(main_dir, recycle_dir)

    logger.log(
        f"[bridge] asset plan complete: model={plan.resolved_model.local_name} "
        f"encoder_route={plan.encoder_route} encoder_layout={plan.text_encoder_layout.layout_id} "
        f"downloads={download_counter[0]}"
    )
    logger.log(
        f"[PHASE] download complete action=asset_provision downloads={download_counter[0]}"
    )
    return plan


def _rotation_mats_to_quat_wxyz(rot_mats: np.ndarray) -> np.ndarray:
    m = rot_mats.astype(np.float32, copy=False).reshape(-1, 3, 3)
    q = np.zeros((m.shape[0], 4), dtype=np.float32)

    tr = m[:, 0, 0] + m[:, 1, 1] + m[:, 2, 2]
    mask_t = tr > 0.0
    if np.any(mask_t):
        s = np.sqrt(tr[mask_t] + 1.0) * 2.0
        q[mask_t, 0] = 0.25 * s
        q[mask_t, 1] = (m[mask_t, 2, 1] - m[mask_t, 1, 2]) / s
        q[mask_t, 2] = (m[mask_t, 0, 2] - m[mask_t, 2, 0]) / s
        q[mask_t, 3] = (m[mask_t, 1, 0] - m[mask_t, 0, 1]) / s

    mask_x = (~mask_t) & (m[:, 0, 0] > m[:, 1, 1]) & (m[:, 0, 0] > m[:, 2, 2])
    if np.any(mask_x):
        s = np.sqrt(1.0 + m[mask_x, 0, 0] - m[mask_x, 1, 1] - m[mask_x, 2, 2]) * 2.0
        q[mask_x, 0] = (m[mask_x, 2, 1] - m[mask_x, 1, 2]) / s
        q[mask_x, 1] = 0.25 * s
        q[mask_x, 2] = (m[mask_x, 0, 1] + m[mask_x, 1, 0]) / s
        q[mask_x, 3] = (m[mask_x, 0, 2] + m[mask_x, 2, 0]) / s

    mask_y = (~mask_t) & (~mask_x) & (m[:, 1, 1] > m[:, 2, 2])
    if np.any(mask_y):
        s = np.sqrt(1.0 + m[mask_y, 1, 1] - m[mask_y, 0, 0] - m[mask_y, 2, 2]) * 2.0
        q[mask_y, 0] = (m[mask_y, 0, 2] - m[mask_y, 2, 0]) / s
        q[mask_y, 1] = (m[mask_y, 0, 1] + m[mask_y, 1, 0]) / s
        q[mask_y, 2] = 0.25 * s
        q[mask_y, 3] = (m[mask_y, 1, 2] + m[mask_y, 2, 1]) / s

    mask_z = (~mask_t) & (~mask_x) & (~mask_y)
    if np.any(mask_z):
        s = np.sqrt(1.0 + m[mask_z, 2, 2] - m[mask_z, 0, 0] - m[mask_z, 1, 1]) * 2.0
        q[mask_z, 0] = (m[mask_z, 1, 0] - m[mask_z, 0, 1]) / s
        q[mask_z, 1] = (m[mask_z, 0, 2] + m[mask_z, 2, 0]) / s
        q[mask_z, 2] = (m[mask_z, 1, 2] + m[mask_z, 2, 1]) / s
        q[mask_z, 3] = 0.25 * s

    norm = np.linalg.norm(q, axis=1, keepdims=True)
    norm[norm < 1e-8] = 1.0
    q = q / norm
    return q.reshape(*rot_mats.shape[:-2], 4)


def _resolve_skeleton_for_joint_count(skeleton, num_joints: int):
    if skeleton is None:
        return None
    if hasattr(skeleton, "somaskel77") and int(num_joints) == 77:
        return skeleton.somaskel77
    if hasattr(skeleton, "somaskel30") and int(num_joints) == 30:
        return skeleton.somaskel30
    return skeleton


def _extract_local_rot_mats(model, output, sample_index: int):
    local_rot = None

    if output.get("local_rot_mats") is not None:
        candidate = output["local_rot_mats"][sample_index]
        if candidate is not None:
            local_rot = np.asarray(candidate, dtype=np.float32)

    if local_rot is None and output.get("global_rot_mats") is not None:
        try:
            from kimodo.skeleton import global_rots_to_local_rots
            import torch

            global_rot = np.asarray(output["global_rot_mats"][sample_index], dtype=np.float32)
            num_joints = int(np.asarray(output["posed_joints"]).shape[2])
            skeleton = _resolve_skeleton_for_joint_count(model.skeleton, num_joints)
            if skeleton is not None:
                global_rot_t = torch.from_numpy(global_rot)
                if hasattr(skeleton, "joint_parents") and isinstance(skeleton.joint_parents, torch.Tensor):
                    global_rot_t = global_rot_t.to(skeleton.joint_parents.device)
                local_rot_t = global_rots_to_local_rots(global_rot_t, skeleton)
                local_rot = local_rot_t.detach().cpu().numpy().astype(np.float32, copy=False)
        except Exception as exc:
            _out({"status": "progress", "message": f"rotation fallback failed: {exc}"})

    return local_rot


def _extract_flat_local_rot_quats(model, output, sample_index: int):
    local_rot = _extract_local_rot_mats(model, output, sample_index)
    if local_rot is None:
        return None

    q_wxyz = _rotation_mats_to_quat_wxyz(local_rot)
    return q_wxyz.reshape(-1).tolist()


def _extract_local_rot_quats_array(model, output, sample_index: int):
    local_rot = _extract_local_rot_mats(model, output, sample_index)
    if local_rot is None:
        return None

    q_wxyz = _rotation_mats_to_quat_wxyz(local_rot).astype(np.float32, copy=False)
    return q_wxyz.reshape(-1)


def _parents_and_names(model, num_joints: int):
    parents = None
    names = None
    skel = _resolve_skeleton_for_joint_count(getattr(model, "skeleton", None), num_joints)
    if skel is not None:
        if hasattr(skel, "joint_parents"):
            try:
                jp = skel.joint_parents
                if hasattr(jp, "detach"):
                    jp = jp.detach().cpu().tolist()
                elif hasattr(jp, "cpu"):
                    jp = jp.cpu().tolist()
                parents = [int(x) for x in jp]
            except Exception:
                parents = None
        if hasattr(skel, "bone_order_names"):
            try:
                names = [str(x) for x in list(skel.bone_order_names)]
            except Exception:
                names = None

    if not parents or len(parents) != num_joints:
        parents = [-1] + [i for i in range(num_joints - 1)]
    if not names or len(names) != num_joints:
        names = [f"joint_{i}" for i in range(num_joints)]
    return parents, names


def _clip_constraint_mask(values: KmbClipMask, skeleton, joint_names: list[str]) -> tuple[list[bool], bool, list[list[bool]], list[int]]:
    position_axes = [[False, False, False] for _ in joint_names]
    rotation_joints: list[int] = []
    root_index = int(getattr(skeleton, "root_idx", 0))
    by_name = {str(name).lower(): index for index, name in enumerate(joint_names)}
    if values.root_rotation:
        rotation_joints.append(root_index)
    for joint in values.joints:
        # Clip masks may use the 77-joint SOMA rig while the active Kimodo
        # model uses the 30-joint subset.  The protocol parser has already
        # validated the source rig; joints absent from the target rig are
        # intentionally not representable and must be projected away.
        joint_index = by_name.get(joint.joint_name.lower())
        if joint_index is None:
            continue
        position_axes[joint_index] = list(joint.position)
        if joint.rotation:
            rotation_joints.append(joint_index)
    return list(values.root_position), values.root_heading, position_axes, rotation_joints


def _load_clip_constraint(item: dict, model, attachments: tuple[bytes, ...]):
    import torch

    from kimodo.constraints import ClipConstraintSet, _convert_constraint_local_rots_to_skeleton
    from kimodo.geometry import quaternion_to_matrix

    parsed_clip = parse_kmb_clip(item, attachments, float(model.fps))
    motion = parsed_clip.motion
    skeleton = model.skeleton
    motion_joint_count = len(motion.joint_names)
    expected_joint_count = int(skeleton.nbjoints)
    if motion_joint_count != expected_joint_count and {motion_joint_count, expected_joint_count} != {30, 77}:
        raise ValueError(
            f"ClipConstraint joint count ({motion_joint_count}) does not match model skeleton ({expected_joint_count})."
        )
    expected_names = tuple(str(name) for name in skeleton.bone_order_names)
    expected_parents = tuple(int(value) for value in skeleton.joint_parents.detach().cpu().tolist())
    if motion_joint_count == expected_joint_count:
        if motion.joint_names != expected_names or motion.joint_parents != expected_parents:
            raise ValueError("ClipConstraint rig metadata does not match the selected Kimodo model.")
    else:
        from kimodo.skeleton import SOMASkeleton30, SOMASkeleton77

        source_skeleton_type = SOMASkeleton77 if motion_joint_count == 77 else SOMASkeleton30
        source_skeleton = source_skeleton_type(load=False)
        source_names = tuple(str(name) for name in source_skeleton.bone_order_names)
        source_parents = tuple(int(value) for value in source_skeleton.joint_parents.detach().cpu().tolist())
        if motion.joint_names != source_names or motion.joint_parents != source_parents:
            raise ValueError("ClipConstraint SOMA rig metadata is invalid for 30↔77 conversion.")
    if not math.isclose(float(motion.fps), float(model.fps), rel_tol=0.0, abs_tol=1e-5):
        raise ValueError(f"ClipConstraint FPS mismatch: expected {model.fps}, got {motion.fps}.")

    if parsed_clip.target_frame_indices is None:
        target_indices = parsed_clip.target_start_frame + np.arange(motion.num_frames, dtype=np.int64)
    else:
        target_indices = np.asarray(parsed_clip.target_frame_indices, dtype=np.int64)
    selected = np.asarray(clip_source_frame_indices(item, motion.num_frames), dtype=np.int64)
    source_indices = selected[target_indices[selected] >= 0]
    if source_indices.size == 0:
        raise ValueError("Normal Kimodo cannot consume a ClipConstraint entirely before generation time zero.")
    device = getattr(model, "device", getattr(skeleton, "device", "cpu"))
    quats = torch.as_tensor(motion.local_rot_quats[source_indices], dtype=torch.float32, device=device)
    norms = torch.linalg.vector_norm(quats, dim=-1, keepdim=True)
    if bool((norms < 1e-6).any()):
        raise ValueError("ClipConstraint contains a zero-length local rotation quaternion.")
    local_rots = quaternion_to_matrix(quats / norms)
    local_rots = _convert_constraint_local_rots_to_skeleton(local_rots, skeleton)
    roots = torch.as_tensor(motion.root_positions[source_indices], dtype=torch.float32, device=device)
    global_rots, positions, _ = skeleton.fk(local_rots, roots)
    if parsed_clip.mask is None:
        raise ValueError("Clip constraint mask must be an object.")
    root_position, root_heading, position_axes, rotation_joints = _clip_constraint_mask(
        parsed_clip.mask, skeleton, list(skeleton.bone_order_names))
    frame_indices = torch.as_tensor(target_indices[source_indices], device=device, dtype=torch.long)
    return ClipConstraintSet(
        skeleton,
        frame_indices,
        positions,
        global_rots,
        torch.as_tensor(position_axes, device=device, dtype=torch.bool),
        torch.as_tensor(rotation_joints, device=device, dtype=torch.long),
        root_position_axes=torch.as_tensor(root_position, device=device, dtype=torch.bool),
        root_heading=root_heading,
    )


def _load_constraints(
    constraints_json: str,
    model,
    horizon_frames: int | None = None,
    attachments: tuple[bytes, ...] = (),
):
    if not constraints_json:
        return []

    from kimodo.constraints import load_constraints_lst

    text = constraints_json.strip() if isinstance(constraints_json, str) else constraints_json
    if not isinstance(text, str) or not text:
        return []
    if text[0] not in ("[", "{"):
        raise ValueError(
            "constraints_json must be inline JSON (array/object). File path input is no longer supported."
        )

    parsed = parse_constraints(text)
    if any(isinstance(item, dict) and item.get("type") == "root2d_target" for item in parsed):
        raise ValueError("root2d_target is an automatic ARDY-only navigation constraint.")
    plain = [item for item in parsed if not (isinstance(item, dict) and item.get("type") == "clip")]
    clips = [item for item in parsed if isinstance(item, dict) and item.get("type") == "clip"]
    constraints = load_constraints_lst(plain, model.skeleton, device=getattr(model, "device", None))
    constraints.extend(_load_clip_constraint(item, model, attachments) for item in clips)
    return constraints


def _restore_kimodo_output_origin(output: dict, transform, model) -> dict:
    if transform is None:
        return output

    translation, yaw = transform
    x, z = (float(value) for value in translation.detach().cpu())
    angle = float(yaw.detach().cpu())
    cos, sin = np.cos(angle), np.sin(angle)
    rotation_3d = np.asarray(((cos, 0.0, sin), (0.0, 1.0, 0.0), (-sin, 0.0, cos)), dtype=np.float32)
    rotation_2d = np.asarray(((cos, sin), (-sin, cos)), dtype=np.float32)
    offset = np.asarray((x, 0.0, z), dtype=np.float32)

    for name in ("posed_joints", "root_positions", "smooth_root_pos"):
        if output.get(name) is not None:
            output[name] = np.asarray(output[name]) @ rotation_3d.T + offset
    if output.get("global_root_heading") is not None:
        output["global_root_heading"] = np.asarray(output["global_root_heading"]) @ rotation_2d
    if output.get("global_rot_mats") is not None:
        output["global_rot_mats"] = rotation_3d @ np.asarray(output["global_rot_mats"])
    if output.get("local_rot_mats") is not None:
        local_rotations = np.asarray(output["local_rot_mats"]).copy()
        root_index = int(getattr(getattr(model, "skeleton", None), "root_idx", 0))
        local_rotations[..., root_index, :, :] = rotation_3d @ local_rotations[..., root_index, :, :]
        output["local_rot_mats"] = local_rotations
    return output


@dataclass
class UnityMotionJsonResult:
    num_frames: int
    num_joints: int
    fps: int
    joint_names: list[str]
    joint_parents: list[int]
    joints: list[float]
    local_rot_quats: list[float] | None
    texts: list[str]
    skeleton: str

    @classmethod
    def from_model_output(cls, model: Any, output: dict, prompt: str, sample_index: int = 0):
        sample_joints = np.asarray(output["posed_joints"][sample_index], dtype=np.float32)
        flat_joints = sample_joints.reshape(-1).tolist()
        joint_count = int(sample_joints.shape[1])
        parents, joint_names = _parents_and_names(model, joint_count)
        local_rot_quats = _extract_flat_local_rot_quats(model, output, sample_index)
        return cls(
            num_frames=int(sample_joints.shape[0]),
            num_joints=joint_count,
            fps=int(model.fps),
            joint_names=joint_names,
            joint_parents=parents,
            joints=flat_joints,
            local_rot_quats=local_rot_quats,
            texts=[prompt],
            skeleton=getattr(getattr(model, "skeleton", None), "name", "unknown"),
        )

    def to_compact_json(self) -> str:
        payload = {
            "num_frames": self.num_frames,
            "num_joints": self.num_joints,
            "fps": self.fps,
            "joint_names": self.joint_names,
            "joint_parents": self.joint_parents,
            "joints": self.joints,
            "local_rot_quats": self.local_rot_quats,
            "texts": self.texts,
            "skeleton": self.skeleton,
        }
        return json.dumps(payload, separators=(",", ":"))


def _resolve_bridge_output_format() -> str:
    raw = os.environ.get("KIMODO_BRIDGE_OUTPUT_FORMAT", "json_compact").strip().lower()
    return raw if raw in ("json_compact", "bvh", "kmb_v1") else "json_compact"


def _resolve_requested_output_format(req: dict | None = None) -> str:
    if isinstance(req, dict):
        raw = str(req.get("output_format", "") or "").strip().lower()
        if raw in ("json_compact", "bvh", "kmb_v1"):
            return raw
    return _resolve_bridge_output_format()


def _resolve_bridge_bvh_standard_tpose() -> bool:
    return _env_flag("KIMODO_BRIDGE_BVH_STANDARD_TPOSE", False)


def _detect_xpu_available() -> bool:
    try:
        import torch

        return bool(hasattr(torch, "xpu") and torch.xpu.is_available())
    except Exception:
        return False


def _probe_device_kernel(device: str) -> bool:
    try:
        import torch

        target = torch.device(device)
        value = torch.zeros(8, device=target, dtype=torch.float32)
        (value + 1).sum().item()
        if target.type == "cuda":
            torch.cuda.synchronize(target)
        elif target.type == "xpu" and hasattr(torch, "xpu") and hasattr(torch.xpu, "synchronize"):
            torch.xpu.synchronize()
        return True
    except Exception:
        return False


def _probe_bitsandbytes(device: str) -> tuple[bool, bool, bool]:
    try:
        import importlib.util

        if importlib.util.find_spec("bitsandbytes") is None:
            return False, False, False

        import bitsandbytes as bnb  # type: ignore
        _ = getattr(bnb, "__version__", "")
    except Exception:
        return True, False, False

    if not str(device or "").lower().startswith("cuda"):
        return True, False, False

    nf4_ok = False
    int8_ok = False
    try:
        import torch
        from bitsandbytes.nn import Linear4bit  # type: ignore

        layer = Linear4bit(8, 8, bias=False, compute_dtype=torch.float16, quant_type="nf4").to(device)
        layer(torch.ones((1, 8), device=device, dtype=torch.float16)).sum().item()
        nf4_ok = True
    except Exception:
        nf4_ok = False

    try:
        import torch
        from bitsandbytes.nn import Linear8bitLt  # type: ignore

        layer = Linear8bitLt(8, 8, bias=False, has_fp16_weights=False).to(device)
        layer(torch.ones((1, 8), device=device, dtype=torch.float16)).sum().item()
        int8_ok = True
    except Exception:
        int8_ok = False
    return True, nf4_ok, int8_ok


def _probe_fp16_kernel(device: str) -> bool:
    try:
        import torch

        target = torch.device(device)
        left = torch.ones((8, 8), device=target, dtype=torch.float16)
        right = torch.ones((8, 8), device=target, dtype=torch.float16)
        (left @ right).sum().item()
        if target.type == "cuda":
            torch.cuda.synchronize(target)
        elif target.type == "xpu" and hasattr(torch, "xpu") and hasattr(torch.xpu, "synchronize"):
            torch.xpu.synchronize()
        return True
    except Exception:
        return False


def _runtime_self_check(requested_device: str | None) -> _RuntimeSelfCheckResult:
    requested = str(requested_device or "").strip().lower()
    simulated_vram_gb: float | None = None
    raw_simulated_vram = (
        os.environ.get("KIMODO_SIMULATE_FREE_VRAM_GB", "").strip()
        or os.environ.get("KIMODO_SIMULATE_VRAM_GB", "").strip()
    )
    if raw_simulated_vram:
        try:
            simulated_vram_gb = max(0.0, float(raw_simulated_vram))
        except Exception:
            pass

    candidates: list[tuple[str, str]] = []
    if requested:
        if requested == "cpu":
            candidates = [("cpu", "cpu")]
        elif requested.startswith("cuda"):
            candidates = [("cuda", requested if ":" in requested else "cuda:0")]
        elif requested.startswith("mps"):
            candidates = [("mps", "mps")]
        elif requested.startswith("xpu"):
            candidates = [("xpu", requested if ":" in requested else "xpu:0")]
        else:
            candidates = [("generic_gpu", requested)]
    else:
        candidates = [
            ("cuda", "cuda:0"),
            ("mps", "mps"),
            ("xpu", "xpu:0"),
        ]

    selected_profile = "cpu"
    selected_device = "cpu"
    kernel_ok = False

    for profile, device in candidates:
        if profile == "cuda":
            try:
                import torch

                if not torch.cuda.is_available():
                    continue
            except Exception:
                continue
        elif profile == "mps" and not _detect_mps_available():
            continue
        elif profile == "xpu" and not _detect_xpu_available():
            continue

        if _probe_device_kernel(device):
            selected_profile = profile
            selected_device = device
            kernel_ok = True
            break

    free_vram_gb = (
        simulated_vram_gb
        if simulated_vram_gb is not None
        else _detect_free_vram_gb(selected_device)
    )
    if simulated_vram_gb == 0.0:
        selected_profile = "cpu"
        selected_device = "cpu"
        kernel_ok = False
    bnb_present, nf4_bnb_ok, int8_bnb_ok = _probe_bitsandbytes(selected_device)
    nf4_available = selected_profile == "cuda" and kernel_ok and bnb_present and nf4_bnb_ok
    int8_accelerator_available = (
        selected_profile == "cuda" and kernel_ok and bnb_present and int8_bnb_ok
    )
    fp16_accelerator_available = kernel_ok and selected_profile != "cpu" and _probe_fp16_kernel(selected_device)
    return _RuntimeSelfCheckResult(
        backend_profile=selected_profile,
        runtime_device=selected_device,
        kernel_ok=kernel_ok,
        bnb_present=bnb_present,
        bnb_ok=nf4_bnb_ok,
        nf4_available=nf4_available,
        int8_accelerator_available=int8_accelerator_available,
        fp16_accelerator_available=fp16_accelerator_available,
        free_vram_gb=free_vram_gb,
    )


def _build_generate_response(
    model: Any,
    output: dict,
    prompt: str,
    sample_index: int = 0,
    output_format: str | None = None,
) -> dict:
    output_format = output_format or _resolve_bridge_output_format()
    motion_data = UnityMotionJsonResult.from_model_output(model, output, prompt, sample_index=sample_index)
    if output_format != "bvh":
        return {
            "status": "done",
            "output_format": "json_compact",
            "motion_json_compact": motion_data.to_compact_json(),
        }

    from kimodo.exports.bvh import motion_to_bvh

    sample_joints = np.asarray(output["posed_joints"][sample_index], dtype=np.float32)
    num_joints = int(sample_joints.shape[1])
    skeleton = _resolve_skeleton_for_joint_count(getattr(model, "skeleton", None), num_joints)
    if skeleton is None:
        raise ValueError(f"Cannot resolve skeleton for BVH export with joint_count={num_joints}.")

    local_rot_mats = _extract_local_rot_mats(model, output, sample_index)
    if local_rot_mats is None:
        raise ValueError("BVH export requires local rotations, but none were available in model output.")

    import torch

    root_idx = int(getattr(skeleton, "root_idx", 0))
    local_rot_mats_t = torch.as_tensor(local_rot_mats, dtype=torch.float32)
    root_positions = torch.as_tensor(sample_joints[:, root_idx, :], dtype=torch.float32)
    bvh_text = motion_to_bvh(
        local_rot_mats_t,
        root_positions,
        skeleton=skeleton,
        fps=float(model.fps),
        standard_tpose=_resolve_bridge_bvh_standard_tpose(),
    )
    return {
        "status": "done",
        "output_format": "bvh",
        "motion_bvh": bvh_text,
    }


def _build_generate_mp4_file(
    model: Any,
    output: dict,
    prompt: str,
    sample_index: int = 0,
) -> str:
    from core.motion_rendering import render_skeleton_mp4

    sample_joints = np.asarray(output["posed_joints"][sample_index], dtype=np.float32)
    parents, _ = _parents_and_names(model, int(sample_joints.shape[1]))
    payload = render_skeleton_mp4(
        sample_joints,
        parents,
        float(model.fps),
        title=prompt or None,
    )
    mp4_path = Path(__file__).resolve().parent.parent / f"generated_animation_{uuid.uuid4().hex}.mp4"
    mp4_path.write_bytes(payload)
    return str(mp4_path)


def _build_generate_flatbuffer_payload(model: Any, output: dict, sample_index: int = 0) -> bytes:
    import flatbuffers

    from core.protocol.generated import MotionPacket

    sample_joints = np.asarray(output["posed_joints"][sample_index], dtype=np.float32)
    if sample_joints.ndim != 3 or sample_joints.shape[2] < 3:
        raise ValueError(f"Unexpected posed_joints shape for flatbuffer export: {sample_joints.shape!r}")
    if not np.isfinite(sample_joints).all():
        raise ValueError("FlatBuffer posed_joints contains NaN or Infinity.")

    num_frames = int(sample_joints.shape[0])
    num_joints = int(sample_joints.shape[1])
    joint_parents, joint_names = _parents_and_names(model, num_joints)
    root_joint_index = 0
    for index, parent in enumerate(joint_parents):
        if int(parent) < 0:
            root_joint_index = index
            break

    root_positions = np.asarray(sample_joints[:, root_joint_index, :], dtype=np.float32).reshape(-1)
    local_rot_quats = _extract_local_rot_quats_array(model, output, sample_index)
    if local_rot_quats is None or int(local_rot_quats.size) == 0:
        raise ValueError("FlatBuffer export requires local_rot_quats, but none were available in model output.")
    if not np.isfinite(local_rot_quats).all():
        raise ValueError("FlatBuffer local_rot_quats contains NaN or Infinity.")
    quat_norms = np.linalg.norm(local_rot_quats.reshape(-1, 4), axis=1)
    if np.any(quat_norms < 1e-6):
        raise ValueError("FlatBuffer local_rot_quats contains a zero-length quaternion.")

    foot_contacts = np.asarray(output.get("foot_contacts", []))
    if foot_contacts.ndim == 3:
        foot_contacts = foot_contacts[sample_index]
    if foot_contacts.size:
        if foot_contacts.ndim != 2:
            raise ValueError(
                f"FlatBuffer foot_contacts must have shape ({num_frames}, 4); got {foot_contacts.shape!r}."
            )
        if foot_contacts.shape[1] == 6:
            foot_contacts = foot_contacts[:, [0, 1, 3, 4]]
        if foot_contacts.shape != (num_frames, 4):
            raise ValueError(
                f"FlatBuffer foot_contacts must have shape ({num_frames}, 4); got {foot_contacts.shape!r}."
            )
        foot_contacts = np.ascontiguousarray((foot_contacts >= 0.5).astype(np.uint8)).reshape(-1)

    builder = flatbuffers.Builder(
        max(1024, int(local_rot_quats.size * 4 + root_positions.size * 4 + foot_contacts.size + 512))
    )

    model_name_offset = builder.CreateString(str(getattr(model, "name", "") or ""))
    joint_name_offsets = [builder.CreateString(str(name or "")) for name in joint_names]
    MotionPacket.StartJointNamesVector(builder, len(joint_name_offsets))
    for joint_name_offset in reversed(joint_name_offsets):
        builder.PrependUOffsetTRelative(joint_name_offset)
    joint_names_offset = builder.EndVector()
    joint_parents_offset = builder.CreateNumpyVector(np.asarray(joint_parents, dtype=np.int32))
    root_positions_offset = builder.CreateNumpyVector(root_positions)
    local_rot_quats_offset = builder.CreateNumpyVector(local_rot_quats)
    foot_contacts_offset = builder.CreateNumpyVector(foot_contacts) if foot_contacts.size else None

    MotionPacket.Start(builder)
    MotionPacket.AddVersion(builder, 1)
    MotionPacket.AddFps(builder, float(model.fps))
    MotionPacket.AddNumFrames(builder, num_frames)
    MotionPacket.AddNumJoints(builder, num_joints)
    MotionPacket.AddJointNames(builder, joint_names_offset)
    MotionPacket.AddJointParents(builder, joint_parents_offset)
    MotionPacket.AddRootPositions(builder, root_positions_offset)
    MotionPacket.AddLocalRotQuats(builder, local_rot_quats_offset)
    MotionPacket.AddModelName(builder, model_name_offset)
    if foot_contacts_offset is not None:
        MotionPacket.AddFootContacts(builder, foot_contacts_offset)
    packet = MotionPacket.End(builder)
    builder.Finish(packet, file_identifier=b"KMB1")
    return bytes(builder.Output())


def _finalize_generation_result(
    request: dict[str, Any],
    model: Any,
    output: dict | None,
    prompt: str = "",
    *,
    output_format: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], bytes | None]:
    from core import animation_analysis

    resolved_format = output_format or _resolve_requested_output_format(request)
    response_metadata = dict(metadata or {})
    output, generated_metadata = _prepare_generation_output(request, output)
    response_metadata.update(generated_metadata)
    debug_output = response_metadata.pop("_debug_motion_output", None)
    analysis = animation_analysis.build_generation_analysis(request, model, output) if output else None
    payload = None
    if resolved_format == "kmb_v1" and isinstance(debug_output, dict):
        final_payload = _build_generate_flatbuffer_payload(model, output, sample_index=0) if output else b""
        debug_payload = _build_generate_flatbuffer_payload(model, debug_output, sample_index=0)
        payload = final_payload + debug_payload
        final_frames = _motion_output_frame_count(output)
        debug_frames = _motion_output_frame_count(debug_output)
        response = {
            "status": "done",
            "output_format": "kmb_attachments_v1",
            "byte_length": len(payload),
            "kmb_attachments": [
                {"index": 0, "offset": 0, "byte_length": len(final_payload),
                 "start_frame": 0, "end_frame_exclusive": final_frames, "purpose": "final"},
                {"index": 1, "offset": len(final_payload), "byte_length": len(debug_payload),
                 "start_frame": 0, "end_frame_exclusive": debug_frames, "purpose": "debug"},
            ],
        }
    elif resolved_format == "kmb_v1":
        payload = _build_generate_flatbuffer_payload(model, output, sample_index=0) if output else None
        response = {
            "status": "done",
            "output_format": "kmb_v1",
            "byte_length": len(payload or b""),
        }
    else:
        if not output:
            raise ValueError(f"{resolved_format} output requires generated motion.")
        response = _build_generate_response(
            model,
            output,
            prompt,
            sample_index=0,
            output_format=resolved_format,
        )
    if request.get("output_mp4") is True:
        if not output:
            raise ValueError("output_mp4 requires generated motion.")
        response["mp4_path"] = _build_generate_mp4_file(model, output, prompt, sample_index=0)
    if response_metadata:
        response.update(response_metadata)
    if analysis is not None:
        response["analysis"] = analysis
    return response, payload


def _write_json_line(file, payload: dict) -> None:
    file.write((json.dumps(payload) + "\n").encode("utf-8"))
    file.flush()


def _make_cancelable_progress_bar(cancel_event: threading.Event, progress_callback=None):
    def _progress_bar(iterable):
        progress = tqdm(iterable, ascii=" =O")
        try:
            for item in progress:
                if cancel_event.is_set():
                    raise GenerateCancelledError("Generation canceled.")
                if progress_callback is not None:
                    details = progress.format_dict
                    rate = float(details.get("rate") or 0.0)
                    total = int(details.get("total") or 0)
                    current = int(details.get("n") or 0)
                    eta = (total - current) / rate if total > current and rate > 0 else None
                    progress_callback(
                        f"Generation progress: {current}/{total} @ {rate:.2f} it/s"
                        + (f", ETA {eta:.1f}s" if eta is not None else "")
                    )
                yield item
            if cancel_event.is_set():
                raise GenerateCancelledError("Generation canceled.")
        finally:
            progress.close()

    return _progress_bar


def _generation_segment_frames(num_frames: int, fps: float, max_duration_seconds: float = 10.0) -> list[int]:
    """Split long Kimodo requests into equal, transition-connected model segments."""
    if num_frames < 1:
        raise ValueError(f"num_frames must be positive, got {num_frames}.")
    max_frames = max(1, seconds_to_frame_count(max_duration_seconds, fps))
    segment_count = math.ceil(num_frames / max_frames)
    base_frames, extra_frames = divmod(num_frames, segment_count)
    return [base_frames + (1 if index < extra_frames else 0) for index in range(segment_count)]


def _normalize_stage_plan(request: dict[str, Any]) -> dict[str, Any] | None:
    """Validate the backend orchestration settings carried by a fixed-length request."""
    value = request.get("stage_plan")
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("stage_plan must be an object.")
    if value.get("version", 1) != 1:
        raise ValueError("stage_plan.version must be 1.")
    trajectory = value.get("trajectory", {})
    loop = value.get("loop", {})
    post_apply = value.get("post_apply", {})
    sections = (
        ("trajectory", trajectory),
        ("loop", loop),
        ("post_apply", post_apply),
    )
    if any(not isinstance(section, dict) for _, section in sections):
        raise ValueError("stage_plan trajectory, loop, and post_apply sections must be objects.")
    for section_name, section in sections:
        for key, item in section.items():
            if key.startswith(("override_", "lock_")) or key in ("enabled", "root_trajectory", "inside", "outside", "fullbody_effector"):
                if not isinstance(item, bool):
                    raise ValueError(f"stage_plan.{section_name}.{key} must be a boolean.")
    normalized = {
        "version": 1,
        "trajectory": dict(trajectory),
        "loop": dict(loop),
        "post_apply": dict(post_apply),
    }
    inside_start_reference = value.get("inside_start_reference", False)
    if not isinstance(inside_start_reference, bool):
        raise ValueError("stage_plan.inside_start_reference must be a boolean.")
    normalized["inside_start_reference"] = inside_start_reference
    for key in ("inside_source_frames", "inside_cycle_frames"):
        item = value.get(key, 0)
        if isinstance(item, bool) or not isinstance(item, int) or item < 0:
            raise ValueError(f"stage_plan.{key} must be a non-negative integer.")
        normalized[key] = item
    for key in ("target_frame_count", "output_start_frame", "output_frame_count"):
        item = value.get(key)
        if item is not None and (isinstance(item, bool) or not isinstance(item, int) or item < 0):
            raise ValueError(f"stage_plan.{key} must be a non-negative integer.")
        normalized[key] = item
    if normalized["target_frame_count"] is not None and normalized["target_frame_count"] < 1:
        raise ValueError("stage_plan.target_frame_count must be positive.")
    normalized["height_targets"] = normalize_height_targets(
        value.get("height_targets", []), normalized["output_start_frame"] or 0,
        normalized["output_frame_count"] if normalized["output_frame_count"] is not None else
        (normalized["target_frame_count"] - (normalized["output_start_frame"] or 0)
         if normalized["target_frame_count"] is not None else None))
    distance = trajectory.get("distance")
    if distance is not None and (isinstance(distance, bool) or not isinstance(distance, (int, float)) or not math.isfinite(float(distance)) or distance < 0):
        raise ValueError("stage_plan.trajectory.distance must be a finite non-negative number.")
    for key in ("path_begin_angle_degrees", "path_end_angle_degrees", "heading_degrees"):
        item = trajectory.get(key)
        if item is not None and (isinstance(item, bool) or not isinstance(item, (int, float)) or not math.isfinite(float(item))):
            raise ValueError(f"stage_plan.trajectory.{key} must be finite.")
    for key in ("window_frames", "sample_count"):
        item = loop.get(key)
        if item is not None and (isinstance(item, bool) or not isinstance(item, int) or item < 1):
            raise ValueError(f"stage_plan.loop.{key} must be a positive integer.")
    seam_channels = loop.get("seam_channels")
    if seam_channels is not None:
        if (not isinstance(seam_channels, list) or not seam_channels or
                len(set(seam_channels)) != len(seam_channels) or
                any(value not in ("positionX", "positionY", "positionZ", "RotationY") for value in seam_channels)):
            raise ValueError("stage_plan.loop.seam_channels must contain unique positionX, positionY, positionZ, or RotationY values. Body pose continuity is always enabled for loops.")
    if loop.get("enabled") and loop.get("sample_count", 2) > loop.get("window_frames", 0):
        raise ValueError("stage_plan.loop.sample_count cannot exceed window_frames.")
    records = parse_constraints(request.get("constraints_json"))
    trajectory_enabled = bool(trajectory.get("enabled", False))
    if trajectory_enabled and any(item.get("type") == "clip" and item.get("purpose") == "inside" and item.get("post_apply") is not True for item in records):
        raise ValueError("Inside with an additional trajectory requires post_apply=true.")
    normalized["post_apply"]["inside"] = any(
        item.get("type") == "clip" and item.get("purpose") == "inside" and item.get("post_apply") is True
        for item in records
    )
    normalized["post_apply"]["outside"] = any(
        item.get("type") == "clip" and item.get("purpose") in ("outside_in", "outside_out") and item.get("post_apply") is True
        for item in records
    )
    normalized["post_apply"]["fullbody_effector"] = trajectory_enabled and any(
        item.get("type") in ("fullbody", "end-effector", "left-hand", "right-hand", "left-foot", "right-foot")
        for item in records
    )
    if any(item.get("type") == "clip" and item.get("purpose") == "outside_out" for item in records):
        normalized["loop"]["enabled"] = False
    measure_distance = trajectory_enabled and bool(trajectory.get("override_path_angle")) and not trajectory.get("override_distance", False)
    normalized["trajectory"]["scale_to_measured_distance"] = measure_distance
    normalized["stage1"] = {"enabled": measure_distance}
    normalized["stage2"] = {"enabled": bool(normalized["height_targets"]) or trajectory_enabled or bool(normalized["loop"].get("enabled")) or any(normalized["post_apply"].get(key, False) for key in ("inside", "outside", "fullbody_effector"))}
    normalized["stage3"] = {"enabled": True}
    return normalized


def _foot_exchange_midpoints(contacts) -> list[int]:
    if contacts is None:
        return []
    values = np.asarray(contacts) > 0.5
    if values.ndim != 2 or values.shape[1] != 4 or len(values) < 2:
        return []
    result = set()
    for channels, opposite in ((slice(0, 2), slice(2, 4)), (slice(2, 4), slice(0, 2))):
        lifted = ~values[:, channels].any(axis=1)
        landed = values[:, opposite].all(axis=1)
        lifts = np.flatnonzero(lifted[1:] & ~lifted[:-1]) + 1
        landings = np.flatnonzero(landed[1:] & ~landed[:-1]) + 1
        for lift in lifts:
            following = landings[landings > lift]
            if len(following):
                result.add((int(lift) + int(following[0])) // 2)
    return sorted(result)


def _loop_reference_window_frames(plan: dict[str, Any], has_inside: bool) -> int:
    inside_frames = int(plan.get("inside_source_frames") or 0) if has_inside else 0
    return max(1, inside_frames or int(plan.get("loop", {}).get("window_frames", 1)))


def _sample_reference_keyframes(base_json, attachments, fps, plan, warnings):
    records = parse_constraints(base_json)
    for item in records:
        if item.get("type") != "clip" or item.get("purpose") not in ("inside", "outside_in", "outside_out"):
            continue
        mode = item.get("sampling_mode", "uniform")
        count = item.get("sample_count", 2)
        if mode not in ("uniform", "foot_exchange", "mixed"):
            raise ValueError("Inside sampling_mode must be uniform, foot_exchange, or mixed.")
        if isinstance(count, bool) or not isinstance(count, int) or count < 1:
            raise ValueError("Inside sample_count must be a positive integer.")
        parsed = parse_kmb_clip(item, tuple(attachments), fps)
        motion = parsed.motion
        if item.get("purpose") != "inside":
            if isinstance(count, bool) or not isinstance(count, int) or count < 1:
                raise ValueError("Outside sample_count must be a positive integer.")
            indices = (np.asarray([motion.num_frames - 1 if item["purpose"] == "outside_in" else 0]) if count == 1 else
                       np.rint(np.linspace(0, motion.num_frames - 1, min(count, motion.num_frames))).astype(np.int64))
            item["source_frame_indices"] = [int(index) for index in indices]
            continue
        targets = np.asarray(parsed.target_frame_indices if parsed.target_frame_indices is not None else
                             parsed.target_start_frame + np.arange(motion.num_frames), dtype=np.int64)
        start = int(plan.get("output_start_frame") or 0)
        end = start + int(plan.get("output_frame_count") or plan.get("target_frame_count") or motion.num_frames)
        if plan.get("loop", {}).get("enabled"):
            end = start + _loop_reference_window_frames(plan, has_inside=True)
        available = np.flatnonzero((targets >= start) & (targets < end))
        if len(available) == 0:
            raise ValueError("Inside reference has no frames overlapping the generation range.")
        cycle_frames = int(plan.get("inside_cycle_frames") or 0)
        cycle_ranges = []
        if cycle_frames > 0:
            first_cycle = max(0, int((int(targets[available].min()) - start) // cycle_frames))
            last_cycle = max(0, int((int(targets[available].max()) - start) // cycle_frames))
            cycle_ranges = [
                (start + cycle * cycle_frames, start + (cycle + 1) * cycle_frames)
                for cycle in range(first_cycle, last_cycle + 1)
            ]
        else:
            cycle_ranges = [(int(targets[available].min()), int(targets[available].max()) + 1)]

        foot_exchange_indices = set(_foot_exchange_midpoints(motion.foot_contacts))
        selected_indices = set()
        missing_foot_events = False
        for cycle_start, cycle_end in cycle_ranges:
            cycle_available = np.asarray([
                index for index in available
                if cycle_start <= int(targets[index]) < cycle_end
            ], dtype=np.int64)
            if len(cycle_available) == 0:
                continue
            uniform = cycle_available[
                np.rint(np.linspace(0, len(cycle_available) - 1, min(count, len(cycle_available)))).astype(np.int64)
            ]
            foot_frames = [
                index for index in foot_exchange_indices
                if index in set(cycle_available.tolist())
            ]
            if mode != "uniform" and not foot_frames:
                missing_foot_events = True
            selected_indices.update(
                foot_frames if mode == "foot_exchange" and foot_frames else uniform.tolist()
            )
            if mode == "mixed":
                selected_indices.update(foot_frames)
        if missing_foot_events:
            message = "Inside foot-exchange events could not be resolved; using uniform reference keyframes."
            warnings.append(message)
            _out({"status": "progress", "message": "Warning: " + message})
        selected = sorted(int(index) for index in selected_indices)
        # Keep dense source motion for velocity encoding; only conditioning is sparse.
        item["source_frame_indices"] = selected
    return json.dumps(records, separators=(",", ":"))


def _root2d_keyframe_indices(root: dict, authored_frames: set[int]) -> list[int]:
    """Keep geometric waypoints without preserving per-frame movement speed."""
    frames = root["frame_indices"]
    if len(frames) <= 2:
        return list(range(len(frames)))
    points = np.asarray(root["smooth_root_2d"], dtype=np.float64)
    if "global_root_heading" in root:
        # A 25 cm heading lever arm also retains sparse anchors for turns in place.
        points = np.column_stack((points, 0.25 * np.asarray(root["global_root_heading"])))
    selected = {0, len(frames) - 1}
    selected.update(index for index, frame in enumerate(frames) if frame in authored_frames)
    for index in range(1, len(frames)):
        if frames[index] > frames[index - 1] + 1:
            selected.update((index - 1, index))
    anchors = sorted(selected)
    pending = list(zip(anchors, anchors[1:]))
    while pending:
        start, end = pending.pop()
        if end <= start + 1:
            continue
        direction = points[end] - points[start]
        offsets = points[start + 1:end] - points[start]
        length_squared = float(direction @ direction)
        progress = np.clip(offsets @ direction / length_squared, 0, 1) if length_squared > 1e-12 else np.zeros(len(offsets))
        distances = np.linalg.norm(offsets - progress[:, None] * direction, axis=1)
        furthest = int(np.argmax(distances))
        if distances[furthest] > 0.05:
            middle = start + 1 + furthest
            selected.add(middle)
            pending.extend(((start, middle), (middle, end)))
    return sorted(selected)


def _replace_root2d_constraints(base_json: str, replacement: dict, plan: dict, fps: float) -> str:
    """Apply sparse trajectory anchors within the output range, outside reference windows."""
    try:
        base = parse_constraints(base_json) if base_json else []
    except Exception as exc:
        raise ValueError(f"constraints_json cannot replace Root2D constraints: {exc}") from exc
    authored_frames = {frame for item in base if str(item.get("type", "")).lower() == "root2d"
                       for frame in item.get("frame_indices", [])}
    kept = [item for item in base if str(item.get("type", "")).lower() != "root2d"]
    windows = []
    for item in kept:
        if item.get("type") != "clip" or item.get("purpose") not in ("outside_in", "outside_out"):
            continue
        targets = item.get("target_frame_indices")
        if targets is not None:
            windows.append(range(targets[0], targets[-1] + 1))
        else:
            start = seconds_to_protocol_frame_index(item["start_time"], fps)
            windows.append(range(start, start + seconds_to_frame_count(item["duration"], fps)))
    start = plan.get("output_start_frame") or 0
    count = plan.get("output_frame_count")
    end = None if count is None else start + count
    # The whole reference window keeps its own root motion, including between pose samples.
    indices = [i for i, frame in enumerate(replacement["frame_indices"])
               if start <= frame and (end is None or frame < end)
               and not any(frame in window for window in windows)]
    replacement = dict(replacement)
    for key in ("frame_indices", "smooth_root_2d", "global_root_heading"):
        if key in replacement:
            replacement[key] = [replacement[key][i] for i in indices]
    indices = _root2d_keyframe_indices(replacement, authored_frames)
    for key in ("frame_indices", "smooth_root_2d", "global_root_heading"):
        if key in replacement:
            replacement[key] = [replacement[key][i] for i in indices]
    if replacement["frame_indices"]:
        kept.append(replacement)
    return json.dumps(kept, separators=(",", ":"))


def _replace_root_yaw(source_quats, target_quats):
    """Replace only yaw; retain the source root's pitch and roll."""
    from scipy.spatial.transform import Rotation

    source = Rotation.from_quat(np.asarray(source_quats)[..., [1, 2, 3, 0]])
    target = Rotation.from_quat(np.asarray(target_quats)[..., [1, 2, 3, 0]])
    source_matrix, target_matrix = source.as_matrix(), target.as_matrix()
    source_yaw = np.arctan2(source_matrix[..., 0, 2], source_matrix[..., 2, 2])
    target_yaw = np.arctan2(target_matrix[..., 0, 2], target_matrix[..., 2, 2])
    updated = (Rotation.from_euler("y", target_yaw - source_yaw) * source).as_quat()
    return updated[..., [3, 0, 1, 2]].astype(np.float32)


def _override_reference_heading(motion: KmbMotion, trajectory: dict) -> KmbMotion:
    if not trajectory.get("enabled") or not trajectory.get("override_heading"):
        return motion
    angle = -math.radians(float(trajectory.get("heading_degrees", 0.0)))
    root_index = next(index for index, parent in enumerate(motion.joint_parents) if parent < 0)
    rotations = motion.local_rot_quats.copy()
    rotations[:, root_index] = _replace_root_yaw(
        rotations[:, root_index], [math.cos(angle / 2), 0, math.sin(angle / 2), 0])
    return replace(motion, payload=b"", local_rot_quats=rotations)


def _replace_fullbody_root_tracks(base_json: str, trajectory_motion) -> str:
    """Take Stage 2 XZ and yaw, retaining authored height and body pose."""
    from scipy.spatial.transform import Rotation

    records = parse_constraints(base_json) if base_json else []
    roots = np.asarray(trajectory_motion.root_positions, dtype=np.float32)
    root_index = next(index for index, parent in enumerate(trajectory_motion.joint_parents) if parent < 0)
    for item in records:
        if item.get("type") not in ("fullbody", "end-effector", "left-hand", "right-hand", "left-foot", "right-foot"):
            continue
        frames = item.get("frame_indices")
        positions = item.get("root_positions")
        if not isinstance(frames, list) or not isinstance(positions, list) or len(frames) != len(positions):
            continue
        for index, frame in enumerate(frames):
            if isinstance(frame, int) and 0 <= frame < len(roots):
                positions[index][0], positions[index][2] = float(roots[frame, 0]), float(roots[frame, 2])
                for key in ("smooth_root_2d", "root_2d"):
                    if isinstance(item.get(key), list) and index < len(item[key]):
                        item[key][index] = roots[frame, [0, 2]].tolist()
                rotations = item.get("local_joints_rot")
                if isinstance(rotations, list) and index < len(rotations):
                    source = Rotation.from_rotvec(rotations[index][root_index]).as_quat()
                    updated = _replace_root_yaw(source[[3, 0, 1, 2]], trajectory_motion.local_rot_quats[frame, root_index])
                    rotations[index][root_index] = Rotation.from_quat(updated[[1, 2, 3, 0]]).as_rotvec().tolist()
    return json.dumps(records, separators=(",", ":"))


def _transform_kmb_motion(motion: KmbMotion, rotation: np.ndarray, offset: np.ndarray) -> KmbMotion:
    """Apply one rigid transform to the entire reference, preserving local body pose."""
    from scipy.spatial.transform import Rotation

    root_index = next(index for index, parent in enumerate(motion.joint_parents) if parent < 0)
    quats = motion.local_rot_quats.copy()
    root_rotation = Rotation.from_quat(quats[:, root_index, [1, 2, 3, 0]])
    transformed = (Rotation.from_matrix(rotation) * root_rotation).as_quat()
    quats[:, root_index] = transformed[:, [3, 0, 1, 2]]
    return KmbMotion(
        payload=b"", model_name=motion.model_name, fps=motion.fps,
        joint_names=motion.joint_names, joint_parents=motion.joint_parents,
        root_positions=(motion.root_positions @ rotation.T + offset).astype(np.float32),
        local_rot_quats=quats, foot_contacts=motion.foot_contacts,
    )


def _replace_inside_clip_root_tracks(base_json: str, attachments: list[bytes], trajectory_motion, fps: float) -> str:
    """Retain Inside body poses and height; apply Stage 2 XZ and yaw at matching frames."""
    records = parse_constraints(base_json) if base_json else []
    trajectory_roots = np.asarray(trajectory_motion.root_positions, dtype=np.float32)
    for item in records:
        if item.get("type") != "clip" or str(item.get("purpose", "")).lower() != "inside" or item.get("post_apply") is not True:
            continue
        parsed = parse_kmb_clip(item, tuple(attachments), fps)
        source = parsed.motion
        if parsed.target_frame_indices is None:
            target_indices = parsed.target_start_frame + np.arange(source.num_frames, dtype=np.int64)
        else:
            target_indices = np.asarray(parsed.target_frame_indices, dtype=np.int64)
        roots = source.root_positions.copy()
        quats = source.local_rot_quats.copy()
        root_index = next(index for index, parent in enumerate(source.joint_parents) if parent < 0)
        updated = False
        for source_index, target_frame in enumerate(target_indices):
            if 0 <= int(target_frame) < len(trajectory_roots):
                roots[source_index, [0, 2]] = trajectory_roots[int(target_frame), [0, 2]]
                quats[source_index, root_index] = _replace_root_yaw(
                    quats[source_index, root_index], trajectory_motion.local_rot_quats[int(target_frame), root_index])
                updated = True
        if not updated:
            continue
        rewritten = KmbMotion(
            payload=b"",
            model_name=source.model_name,
            fps=source.fps,
            joint_names=source.joint_names,
            joint_parents=source.joint_parents,
            root_positions=roots,
            local_rot_quats=quats,
            foot_contacts=source.foot_contacts,
        )
        item["attachment"] = len(attachments)
        attachments.append(encode_kmb1(rewritten))
    return json.dumps(records, separators=(",", ":"))


def _apply_outside_clip_anchor_offsets(
    base_json: str,
    attachments: list[bytes],
    trajectory_motion,
    fps: float,
) -> str:
    """Apply one planar anchor rotation and XZ offset to each Outside window."""
    records = parse_constraints(base_json) if base_json else []
    trajectory_roots = np.asarray(trajectory_motion.root_positions, dtype=np.float32)
    for item in records:
        if (
            item.get("type") != "clip"
            or str(item.get("purpose", "")).lower() not in ("outside_in", "outside_out")
            or item.get("post_apply") is not True
        ):
            continue
        parsed = parse_kmb_clip(item, tuple(attachments), fps)
        source = parsed.motion
        if parsed.target_frame_indices is None:
            target_indices = parsed.target_start_frame + np.arange(source.num_frames, dtype=np.int64)
        else:
            target_indices = np.asarray(parsed.target_frame_indices, dtype=np.int64)
        valid_source_indices = np.flatnonzero(
            (target_indices >= 0) & (target_indices < len(trajectory_roots))
        )
        if valid_source_indices.size == 0:
            continue
        if str(item.get("purpose", "")).lower() == "outside_in":
            source_anchor_index = int(valid_source_indices[-1])
        else:
            source_anchor_index = int(valid_source_indices[0])
        target_anchor_frame = int(target_indices[source_anchor_index])
        from scipy.spatial.transform import Rotation

        source_root_index = next(index for index, parent in enumerate(source.joint_parents) if parent < 0)
        target_root_index = next(index for index, parent in enumerate(trajectory_motion.joint_parents) if parent < 0)
        source_rotation = Rotation.from_quat(source.local_rot_quats[source_anchor_index, source_root_index, [1, 2, 3, 0]]).as_matrix()
        target_rotation = Rotation.from_quat(trajectory_motion.local_rot_quats[target_anchor_frame, target_root_index, [1, 2, 3, 0]]).as_matrix()
        source_yaw = math.atan2(source_rotation[0, 2], source_rotation[2, 2])
        target_yaw = math.atan2(target_rotation[0, 2], target_rotation[2, 2])
        rotation = Rotation.from_euler("y", target_yaw - source_yaw).as_matrix().astype(np.float32)
        offset = trajectory_roots[target_anchor_frame] - rotation @ source.root_positions[source_anchor_index]
        offset[1] = 0.0
        rewritten = _transform_kmb_motion(source, rotation, offset)
        item["attachment"] = len(attachments)
        attachments.append(encode_kmb1(rewritten))
    return json.dumps(records, separators=(",", ":"))


def _root_yaw(motion: KmbMotion, frame: int) -> float:
    from scipy.spatial.transform import Rotation

    root_index = next((index for index, parent in enumerate(motion.joint_parents) if parent < 0), 0)
    rotation = Rotation.from_quat(motion.local_rot_quats[frame, root_index, [1, 2, 3, 0]])
    matrix = rotation.as_matrix()
    return math.atan2(matrix[0, 2], matrix[2, 2])


def _loop_tile_transform(
    stage2_motion: KmbMotion,
    source_anchor: np.ndarray,
    source_yaw: float,
    destination_frame: int,
    loop: dict,
):
    from scipy.spatial.transform import Rotation

    destination_frame = min(max(0, int(destination_frame)), stage2_motion.num_frames - 1)
    destination_yaw = _root_yaw(stage2_motion, destination_frame)
    seam_channels = loop.get("seam_channels")
    position_axes = (
        [bool(loop.get(f"lock_position_{axis}", False)) for axis in "xyz"]
        if seam_channels is None else [f"position{axis.upper()}" in seam_channels for axis in "xyz"]
    )
    lock_heading = bool(loop.get("lock_rotation_y", False)) if seam_channels is None else "RotationY" in seam_channels
    destination_anchor = stage2_motion.root_positions[destination_frame].copy()
    for axis, locked in enumerate(position_axes):
        if locked:
            destination_anchor[axis] = source_anchor[axis]
    if lock_heading:
        destination_yaw = source_yaw
    delta_yaw = destination_yaw - source_yaw
    rotation = Rotation.from_euler("y", delta_yaw).as_matrix().astype(np.float32)
    offset = destination_anchor - rotation @ source_anchor
    return rotation, offset.astype(np.float32), delta_yaw


def _build_stage2_loop_window(stage2_motion: KmbMotion, plan: dict[str, Any], attachments: list[bytes], fps: float):
    loop = plan.get("loop", {})
    source_start = int(plan.get("output_start_frame") or 0)
    requested_window = int(loop.get("window_frames", 1))
    window_count = min(requested_window, max(0, stage2_motion.num_frames - source_start))
    if window_count <= 0:
        return None
    requested_samples = min(int(loop.get("sample_count", 2)), window_count)
    sample_indices = _uniform_window_sample_indices(
        window_count, requested_samples, single_index=window_count - 1)
    indices = np.arange(source_start, source_start + window_count)
    window = KmbMotion(
        payload=b"", model_name=stage2_motion.model_name, fps=stage2_motion.fps,
        joint_names=stage2_motion.joint_names, joint_parents=stage2_motion.joint_parents,
        root_positions=stage2_motion.root_positions[indices].copy(),
        local_rot_quats=stage2_motion.local_rot_quats[indices].copy(),
        foot_contacts=stage2_motion.foot_contacts[indices].copy() if stage2_motion.foot_contacts is not None else None,
    )
    seam_channels = loop.get("seam_channels")
    if seam_channels is None:
        position_axes = [bool(loop.get(f"lock_position_{axis}", False)) for axis in "xyz"]
        lock_heading = bool(loop.get("lock_rotation_y", False))
    else:
        position_axes = [f"position{axis.upper()}" in seam_channels for axis in "xyz"]
        lock_heading = "RotationY" in seam_channels
    root_index = next((index for index, parent in enumerate(stage2_motion.joint_parents) if parent < 0), 0)
    mask = {
        "root_position": position_axes,
        "root_heading": lock_heading,
        "root_rotation": False,
        "joints": [
            {"joint_name": name, "position": [False, False, False], "rotation": True}
            for index, name in enumerate(stage2_motion.joint_names) if index != root_index
        ],
    }
    attachment = len(attachments)
    attachments.append(encode_kmb1(window))
    return {
        "type": "clip", "format": "kmb_attachment_v1", "attachment": attachment,
        "start_time": source_start / fps, "duration": window_count / fps,
        "purpose": "loop_window", "mask": mask,
        "source_frame_indices": [int(index) for index in sample_indices],
        "target_frame_indices": list(range(source_start, source_start + window_count)),
    }


def _transform_constraint_values(item: dict, rotation: np.ndarray, offset: np.ndarray, delta_yaw: float, frame_count: int):
    from scipy.spatial.transform import Rotation

    rotation_2d = rotation[np.ix_([0, 2], [0, 2])]
    for key in ("root_positions", "target_positions"):
        values = item.get(key)
        if isinstance(values, list) and len(values) == frame_count:
            points = np.asarray(values, dtype=np.float32)
            if points.ndim == 2 and points.shape[1] == 3:
                item[key] = (points @ rotation.T + offset).tolist()
    values = item.get("smooth_root_2d")
    if isinstance(values, list) and len(values) == frame_count:
        points = np.asarray(values, dtype=np.float32)
        if points.ndim == 2 and points.shape[1] == 2:
            item["smooth_root_2d"] = (points @ rotation_2d.T + offset[[0, 2]]).tolist()
    values = item.get("global_root_heading")
    if isinstance(values, list) and len(values) == frame_count:
        headings = np.asarray(values, dtype=np.float32)
        if headings.ndim == 2 and headings.shape[1] == 2:
            item["global_root_heading"] = (headings @ rotation_2d.T).tolist()
    values = item.get("local_joints_rot")
    if isinstance(values, list) and len(values) == frame_count:
        local_rotations = np.asarray(values, dtype=np.float32)
        if local_rotations.ndim == 3 and local_rotations.shape[2] == 3 and local_rotations.shape[1] > 0:
            yaw_rotation = Rotation.from_euler("y", delta_yaw)
            root_rotations = Rotation.from_rotvec(local_rotations[:, 0, :])
            local_rotations[:, 0, :] = (yaw_rotation * root_rotations).as_rotvec()
            item["local_joints_rot"] = local_rotations.tolist()


def _rewrite_constraint_window(
    item: dict,
    source_start: int,
    source_end: int,
    target_start: int,
    attachments: list[bytes],
    fps: float,
    transform: tuple[np.ndarray, np.ndarray, float] | None = None,
):
    frames = item.get("frame_indices")
    if item.get("type") == "clip":
        parsed = parse_kmb_clip(item, tuple(attachments), fps)
        motion = parsed.motion
        target_frames = np.asarray(
            parsed.target_frame_indices if parsed.target_frame_indices is not None else
            parsed.target_start_frame + np.arange(motion.num_frames), dtype=np.int64)
        rows = np.flatnonzero((target_frames >= source_start) & (target_frames < source_end))
        if rows.size == 0:
            return None
        selected = clip_source_frame_indices(item, motion.num_frames)
        row_map = {int(old): index for index, old in enumerate(rows.tolist())}
        selected_rows = [row_map[index] for index in selected if index in row_map]
        if not selected_rows:
            return None
        target_indices = target_start + target_frames[rows] - source_start
        subset = KmbMotion(
            payload=b"", model_name=motion.model_name, fps=motion.fps,
            joint_names=motion.joint_names, joint_parents=motion.joint_parents,
            root_positions=motion.root_positions[rows].copy(),
            local_rot_quats=motion.local_rot_quats[rows].copy(),
            foot_contacts=motion.foot_contacts[rows].copy() if motion.foot_contacts is not None else None,
        )
        if transform is not None:
            subset = _transform_kmb_motion(subset, transform[0], transform[1])
        result = dict(item)
        result["attachment"] = len(attachments)
        attachments.append(encode_kmb1(subset))
        result["start_time"] = int(target_indices[0]) / fps
        result["duration"] = len(rows) / fps
        result["target_frame_indices"] = target_indices.tolist()
        result["source_frame_indices"] = selected_rows
        if "source_start_frame" in result:
            result["source_start_frame"] = int(target_indices[0])
        if "source_end_frame_exclusive" in result:
            result["source_end_frame_exclusive"] = int(target_indices[-1]) + 1
        return result

    if not isinstance(frames, list):
        return None
    rows = [index for index, frame in enumerate(frames) if source_start <= int(frame) < source_end]
    if not rows:
        return None
    target_frames = [target_start + int(frames[index]) - source_start for index in rows]
    result = copy.deepcopy(item)
    for key, values in item.items():
        if key == "frame_indices":
            continue
        if isinstance(values, list) and len(values) == len(frames):
            result[key] = [copy.deepcopy(values[index]) for index in rows]
    result["frame_indices"] = target_frames
    if transform is not None:
        _transform_constraint_values(result, transform[0], transform[1], transform[2], len(rows))
    return result


def _rewrite_constraint_outside_window(item: dict, window_start: int, window_end: int, attachments: list[bytes], fps: float):
    if item.get("purpose") in ("outside_in", "outside_out"):
        return item
    frames = item.get("frame_indices")
    if item.get("type") == "clip":
        parsed = parse_kmb_clip(item, tuple(attachments), fps)
        target_frames = parsed.target_frame_indices if parsed.target_frame_indices is not None else tuple(
            parsed.target_start_frame + index for index in range(parsed.motion.num_frames))
        selected_rows = [index for index, frame in enumerate(target_frames) if frame < window_start or frame >= window_end]
        if not selected_rows:
            return None
        result = _rewrite_constraint_rows(item, selected_rows, list(target_frames), attachments, fps)
        return result
    if not isinstance(frames, list):
        return item
    rows = [index for index, frame in enumerate(frames) if int(frame) < window_start or int(frame) >= window_end]
    if not rows:
        return None
    result = copy.deepcopy(item)
    for key, values in item.items():
        if key == "frame_indices":
            continue
        if isinstance(values, list) and len(values) == len(frames):
            result[key] = [copy.deepcopy(values[index]) for index in rows]
    result["frame_indices"] = [int(frames[index]) for index in rows]
    return result


def _rewrite_constraint_rows(item: dict, rows: list[int], target_frames: list[int], attachments: list[bytes], fps: float):
    parsed = parse_kmb_clip(item, tuple(attachments), fps)
    motion = parsed.motion
    subset = KmbMotion(
        payload=b"", model_name=motion.model_name, fps=motion.fps,
        joint_names=motion.joint_names, joint_parents=motion.joint_parents,
        root_positions=motion.root_positions[rows].copy(),
        local_rot_quats=motion.local_rot_quats[rows].copy(),
        foot_contacts=motion.foot_contacts[rows].copy() if motion.foot_contacts is not None else None,
    )
    result = dict(item)
    result["attachment"] = len(attachments)
    attachments.append(encode_kmb1(subset))
    result["start_time"] = int(target_frames[rows[0]]) / fps
    result["duration"] = len(rows) / fps
    result["target_frame_indices"] = [int(target_frames[index]) for index in rows]
    selected = clip_source_frame_indices(item, motion.num_frames)
    row_map = {old: index for index, old in enumerate(rows)}
    result["source_frame_indices"] = [row_map[index] for index in selected if index in row_map]
    if not result["source_frame_indices"]:
        return None
    return result


def _repeat_loop_window_constraints(
    base_json: str,
    stage2_motion: KmbMotion,
    plan: dict[str, Any],
    attachments: list[bytes],
    fps: float,
    horizon_frames: int,
) -> str:
    """Repeat the first Inside or Stage 2 constraint window through the loop horizon."""
    loop = plan.get("loop", {})
    source_start = int(plan.get("output_start_frame") or 0)
    source_records = parse_constraints(base_json) if base_json else []
    has_inside = any(item.get("type") == "clip" and item.get("purpose") == "inside" for item in source_records)
    window_frames = _loop_reference_window_frames(plan, has_inside)
    window_frames = max(1, min(window_frames, horizon_frames))
    window_end = source_start + window_frames

    if not has_inside:
        loop_window = _build_stage2_loop_window(stage2_motion, plan, attachments, fps)
        if loop_window is not None:
            # Explicit body poses own their frames. A Stage 2 fallback at the
            # same frame can disagree in both height and joint rotations.
            authored_body_frames = {
                int(frame) for item in source_records if item.get("type") == "fullbody"
                for frame in item.get("frame_indices", [])
            }
            loop_window["source_frame_indices"] = [
                index for index in loop_window["source_frame_indices"]
                if source_start + index not in authored_body_frames
            ]
            if loop_window["source_frame_indices"]:
                source_records.append(loop_window)

    templates = [
        item for item in source_records
        if item.get("purpose") not in ("outside_in", "outside_out") and
        _constraint_has_frames_in_window(item, source_start, window_end, attachments, fps)
    ]
    if not templates:
        raise ValueError("Loop generation could not build a constraint window from Inside or Stage 2.")

    anchor_motion = None
    anchor_row = 0
    for item in templates:
        if item.get("type") != "clip" or item.get("purpose") != "inside":
            continue
        parsed = parse_kmb_clip(item, tuple(attachments), fps)
        targets = parsed.target_frame_indices if parsed.target_frame_indices is not None else tuple(
            parsed.target_start_frame + index for index in range(parsed.motion.num_frames))
        if source_start in targets:
            anchor_motion = parsed.motion
            anchor_row = list(targets).index(source_start)
            break
    if anchor_motion is None:
        anchor_motion = stage2_motion
        anchor_row = min(source_start, stage2_motion.num_frames - 1)
        source_anchor = stage2_motion.root_positions[anchor_row]
        source_yaw = _root_yaw(stage2_motion, anchor_row)
    else:
        source_anchor = anchor_motion.root_positions[anchor_row]
        source_yaw = _root_yaw(anchor_motion, anchor_row)

    window_end_target = source_start + max(int(horizon_frames), int(plan.get("output_frame_count") or horizon_frames))
    tiled_records = []
    for item in source_records:
        preserved = _rewrite_constraint_outside_window(item, source_start, window_end_target, attachments, fps)
        if preserved is not None:
            tiled_records.append(preserved)

    tile_starts = range(source_start, window_end_target, window_frames)
    for destination_start in tile_starts:
        tile_count = min(window_frames, window_end_target - destination_start)
        destination_frame = min(destination_start, stage2_motion.num_frames - 1)
        transform = _loop_tile_transform(stage2_motion, source_anchor, source_yaw, destination_frame, loop)
        for item in templates:
            rewritten = _rewrite_constraint_window(
                item, source_start, source_start + tile_count, destination_start,
                attachments, fps, transform)
            if rewritten is not None:
                tiled_records.append(rewritten)
    return json.dumps(tiled_records, separators=(",", ":"))


def _loop_motion_from_authored_fullbody(
    stage2_motion: KmbMotion,
    constraints_json: str,
    plan: dict[str, Any],
) -> KmbMotion:
    """Use authored FullBody XZ displacement for loop re-anchoring.

    Loop-only requests still need Stage 2 to solve a horizon, but Stage 2's
    model path is not an authored planar trajectory. Reusing that path for tile
    transforms can amplify model drift into the final Clip. When FullBody root
    anchors exist, use their first-to-last XZ delta per cycle and retain Stage
    2's Y and root orientation samples.
    """
    records = parse_constraints(constraints_json) if constraints_json else []
    points = []
    for item in records:
        if item.get("type") != "fullbody":
            continue
        frames = item.get("frame_indices")
        roots = item.get("root_positions")
        if not isinstance(frames, list) or not isinstance(roots, list) or len(frames) != len(roots):
            continue
        for frame, root in zip(frames, roots):
            if isinstance(root, list) and len(root) >= 3:
                try:
                    points.append((int(frame), np.asarray(root[:3], dtype=np.float32)))
                except (TypeError, ValueError):
                    continue
    if len(points) < 2:
        return stage2_motion
    points.sort(key=lambda item: item[0])
    first, last = points[0][1], points[-1][1]
    delta_xz = last[[0, 2]] - first[[0, 2]]
    cycle_frames = max(1, _loop_reference_window_frames(plan, any(
        item.get("type") == "clip" and item.get("purpose") == "inside"
        for item in records
    )))
    roots = np.asarray(stage2_motion.root_positions, dtype=np.float32).copy()
    base_xz = roots[0, [0, 2]].copy()
    for frame in range(len(roots)):
        cycle, offset = divmod(frame, cycle_frames)
        phase = offset / float(max(1, cycle_frames - 1))
        roots[frame, [0, 2]] = base_xz + (cycle + phase) * delta_xz
    return KmbMotion(
        payload=b"",
        model_name=stage2_motion.model_name,
        fps=stage2_motion.fps,
        joint_names=stage2_motion.joint_names,
        joint_parents=stage2_motion.joint_parents,
        root_positions=roots,
        local_rot_quats=stage2_motion.local_rot_quats,
        foot_contacts=stage2_motion.foot_contacts,
    )


def _suppress_inside_root_xz_when_fullbody(base_json: str) -> str:
    """Give authored FullBody root anchors priority over Inside root XZ."""
    records = parse_constraints(base_json) if base_json else []
    if not any(item.get("type") == "fullbody" for item in records):
        return base_json
    changed = False
    for item in records:
        if item.get("type") != "clip" or item.get("purpose") != "inside":
            continue
        mask = item.get("mask")
        if not isinstance(mask, dict):
            continue
        root_position = list(mask.get("root_position", [True, True, True]))
        if len(root_position) != 3:
            continue
        if root_position[0] or root_position[2]:
            root_position[0] = False
            root_position[2] = False
            mask["root_position"] = root_position
            changed = True
    return json.dumps(records, separators=(",", ":")) if changed else base_json


def _constraint_has_frames_in_window(item: dict, start: int, end: int, attachments: list[bytes], fps: float) -> bool:
    if item.get("type") == "clip":
        parsed = parse_kmb_clip(item, tuple(attachments), fps)
        target_frames = parsed.target_frame_indices if parsed.target_frame_indices is not None else tuple(
            parsed.target_start_frame + index for index in range(parsed.motion.num_frames))
    else:
        target_frames = item.get("frame_indices", [])
    return any(start <= int(frame) < end for frame in target_frames)


def _uniform_window_sample_indices(
    window_count: int,
    sample_count: int,
    *,
    single_index: int,
) -> np.ndarray:
    """Return distinct uniform offsets for a finite constraint window.

    A window with at least two uniform samples includes both endpoints.  A
    single sample cannot cover both ends, so callers provide the semantic
    anchor appropriate to their window (Loop uses the terminal seam frame;
    other windows may use their incoming or outgoing boundary).
    """
    if window_count < 1:
        raise ValueError("window_count must be positive")
    if sample_count < 1:
        raise ValueError("sample_count must be positive")
    count = min(int(sample_count), int(window_count))
    if count == 1:
        return np.asarray([int(np.clip(single_index, 0, window_count - 1))], dtype=np.int64)
    return np.rint(np.linspace(0, window_count - 1, count)).astype(np.int64)


def _output_root2d_constraint(output: dict, frame_start: int = 0, frame_count: int | None = None) -> dict | None:
    """Convert a generated artifact trajectory into protocol Root2D samples."""
    if not isinstance(output, dict):
        return None
    positions = output.get("smooth_root_pos")
    if positions is None:
        positions = output.get("smooth_root_2d")
    if positions is None:
        positions = output.get("root_positions")
    if positions is None:
        return None
    positions = np.asarray(positions)
    if positions.ndim == 3:
        positions = positions[0]
    if positions.ndim != 2 or positions.shape[1] < 2:
        return None
    if positions.shape[1] >= 3:
        positions = positions[:, [0, 2]]
    total = len(positions)
    start = max(0, int(frame_start))
    end = total if frame_count is None else min(total, start + max(0, int(frame_count)))
    if end <= start:
        return None
    positions = positions[start:end]
    frame_indices = list(range(start, end))
    headings = output.get("global_root_heading")
    if headings is not None:
        headings = np.asarray(headings)
        if headings.ndim == 3:
            headings = headings[0]
        headings = headings[start:end]
        if headings.ndim != 2 or headings.shape[1] < 2:
            headings = None
    item = {
        "type": "root2d",
        "frame_indices": frame_indices,
        "smooth_root_2d": np.asarray(positions, dtype=np.float32).tolist(),
    }
    if headings is not None:
        item["global_root_heading"] = np.asarray(headings[:, :2], dtype=np.float32).tolist()
    return item


def _artifact_metadata(artifact: GenerationArtifact, debug_start: int) -> dict[str, Any]:
    return {
        "name": artifact.name,
        "start_frame": artifact.start_frame,
        "end_frame_exclusive": artifact.end_frame_exclusive,
        "debug_start_frame": debug_start,
        "debug_end_frame_exclusive": debug_start + artifact.frame_count,
        "purpose": artifact.purpose,
        "constraint_count": len(parse_constraints(artifact.debug_constraints_json or artifact.constraints_json)),
    }


def _debug_constraint_records(constraints_json, attachments, fps):
    """Make reference poses self-contained so Unity can show timed debug markers."""
    from scipy.spatial.transform import Rotation

    result = []
    for item in parse_constraints(constraints_json):
        if item.get("type") != "clip":
            result.append(item)
            continue
        parsed = parse_kmb_clip(item, tuple(attachments), fps)
        motion = parsed.motion
        selected = list(clip_source_frame_indices(item, motion.num_frames))
        targets = list(parsed.target_frame_indices) if parsed.target_frame_indices is not None else list(range(parsed.target_start_frame, parsed.target_start_frame + motion.num_frames))
        rotations = Rotation.from_quat(motion.local_rot_quats[selected][..., [1, 2, 3, 0]].reshape(-1, 4))
        result.append({
            "type": "fullbody",
            "frame_indices": [targets[index] for index in selected],
            "root_positions": motion.root_positions[selected].tolist(),
            "local_joints_rot": rotations.as_rotvec().reshape(len(selected), len(motion.joint_names), 3).tolist(),
            "reference": item,
        })
    return json.dumps(result, separators=(",", ":"))


def _inside_start_reference_constraint(records, attachments, fps, output_start_frame):
    """Build a one-frame FullBody reference from the first Inside source frame."""
    from scipy.spatial.transform import Rotation

    for item in records:
        if item.get("type") != "clip" or item.get("purpose") != "inside":
            continue
        parsed = parse_kmb_clip(item, tuple(attachments), fps)
        motion = parsed.motion
        if motion.num_frames <= 0:
            continue
        targets = parsed.target_frame_indices
        first_target = int(targets[0]) if targets is not None and len(targets) else int(parsed.target_start_frame)
        if first_target != int(output_start_frame):
            raise ValueError(
                "Inside first-frame reference must begin at stage_plan.output_start_frame."
            )
        rotations = Rotation.from_quat(motion.local_rot_quats[0][..., [1, 2, 3, 0]])
        return {
            "type": "fullbody",
            "frame_indices": [int(output_start_frame)],
            "root_positions": [np.asarray(motion.root_positions[0], dtype=np.float32).tolist()],
            "local_joints_rot": [rotations.as_rotvec().astype(np.float32).tolist()],
            "purpose": "inside_start_reference",
        }
    return None


def _slice_debug_constraints(records_json, start_frame, frame_count):
    result = []
    for item in parse_constraints(records_json):
        frames = item.get("frame_indices", [])
        selected = [index for index, frame in enumerate(frames) if start_frame <= frame < start_frame + frame_count]
        if not selected:
            continue
        copied = dict(item)
        for key, values in item.items():
            if isinstance(values, list) and len(values) == len(frames):
                copied[key] = [values[index] for index in selected]
        copied["frame_indices"] = [frames[index] - start_frame for index in selected]
        result.append(copied)
    return json.dumps(result, separators=(",", ":"))


def _debug_transition_constraints(constraints, origin, model):
    from scipy.spatial.transform import Rotation
    from kimodo.tools import to_numpy

    result = []
    for constraint in constraints:
        item = to_numpy(constraint.get_save_info())
        rotations = np.asarray(item["local_joints_rot"])
        smooth = np.asarray(item["smooth_root_2d"])
        restored = _restore_kimodo_output_origin({
            "root_positions": item["root_positions"],
            "local_rot_mats": Rotation.from_rotvec(rotations.reshape(-1, 3)).as_matrix().reshape(*rotations.shape[:2], 3, 3),
            "smooth_root_pos": np.stack((smooth[:, 0], np.zeros(len(smooth)), smooth[:, 1]), axis=1),
        }, origin, model)
        item["root_positions"] = restored["root_positions"]
        item["local_joints_rot"] = Rotation.from_matrix(restored["local_rot_mats"].reshape(-1, 3, 3)).as_rotvec().reshape(rotations.shape)
        item["smooth_root_2d"] = restored["smooth_root_pos"][:, [0, 2]]
        item = {key: value.tolist() if isinstance(value, np.ndarray) else value for key, value in item.items()}
        item["purpose"] = "window_transition"
        result.append(item)
    return result


def _crop_planned_output(plan: dict[str, Any], output: dict) -> dict:
    total_frames = _motion_output_frame_count(output)
    start_frame = int(plan.get('output_start_frame') or 0)
    frame_count = plan.get('output_frame_count')
    if frame_count is None:
        frame_count = plan.get('target_frame_count')
    if frame_count is None:
        frame_count = total_frames - start_frame
    frame_count = int(frame_count)
    if start_frame + frame_count > total_frames:
        raise ValueError(
            f'stage_plan output range [{start_frame},{start_frame + frame_count}) exceeds '
            f'the final artifact length of {total_frames} frames.'
        )
    return _crop_motion_output(output, start_frame, frame_count)


def _execute_generation_plan(
    request: dict[str, Any],
    model: Any,
    base_constraints_json: str,
    invoke,
    cancel_event: threading.Event | None = None,
    stage_attachments: list[bytes] | None = None,
) -> tuple[dict, list[GenerationArtifact], float | None]:
    """Run the request's backend-owned stages through a model-specific invoker."""
    plan = _normalize_stage_plan({**request, "constraints_json": base_constraints_json})
    if plan is None:
        raise ValueError("stage_plan is required for backend stage orchestration.")
    if stage_attachments is None:
        stage_attachments = []
    warnings = []
    base_constraints_json = _sample_reference_keyframes(base_constraints_json, stage_attachments, float(model.fps), plan, warnings)

    artifacts: list[GenerationArtifact] = []

    base_frame_count = int(plan.get("target_frame_count") or seconds_to_frame_count(float(request.get("duration", 5.0)), float(model.fps)))
    output_start_frame = int(plan.get("output_start_frame") or 0)
    output_frame_count = int(plan.get("output_frame_count") or max(1, base_frame_count - output_start_frame))
    loop_enabled = bool(plan.get("loop", {}).get("enabled", False))
    records = parse_constraints(base_constraints_json)
    has_inside = any(item.get("type") == "clip" and item.get("purpose") == "inside" for item in records)
    if loop_enabled:
        minimum_loop_frames = seconds_to_frame_count(3.0, float(model.fps)) + 1
        reference_window_frames = _loop_reference_window_frames(plan, has_inside)
        minimum_horizon_frames = max(output_frame_count, minimum_loop_frames)
        loop_horizon_frames = math.ceil(minimum_horizon_frames / reference_window_frames) * reference_window_frames
    else:
        loop_horizon_frames = output_frame_count
    generation_horizon_frame_count = max(base_frame_count, output_start_frame + loop_horizon_frames)

    def run(name: str, constraints_json: str, purpose: str, frame_count: int = base_frame_count) -> dict:
        if cancel_event is not None and cancel_event.is_set():
            raise GenerateCancelledError("Generation canceled.")
        output = invoke(name, constraints_json, purpose, frame_count)
        actual_frames = _motion_output_frame_count(output)
        if actual_frames <= 0:
            raise ValueError(f"{name} returned no motion frames.")
        windows = output.pop("_generation_windows", [])
        artifacts.extend(windows or [GenerationArtifact(
            name=name,
            start_frame=0,
            end_frame_exclusive=actual_frames,
            output=output,
            constraints_json=constraints_json,
            purpose=purpose,
            debug_constraints_json=_debug_constraint_records(constraints_json, stage_attachments, float(model.fps))
                if request.get("debug") is True else "",
        )])
        return output

    stage1 = plan["stage1"]
    stage2 = plan["stage2"]
    trajectory = plan["trajectory"]
    post_apply = plan["post_apply"]

    stage1_enabled = bool(stage1["enabled"])
    stage2_enabled = bool(stage2.get("enabled", True))
    walking_distance: float | None = None
    stage1_output = None
    deferred_types = ("fullbody", "end-effector", "left-hand", "right-hand", "left-foot", "right-foot")
    immediate_records = [
        item for item in records
        if not (item.get("type") == "clip" and item.get("post_apply") is True)
        and not (post_apply.get("fullbody_effector") and item.get("type") in deferred_types)
    ]
    if plan.get("inside_start_reference") and has_inside:
        inside_anchor = _inside_start_reference_constraint(
            records,
            stage_attachments,
            float(model.fps),
            output_start_frame,
        )
        if inside_anchor is not None:
            immediate_records.append(inside_anchor)
    immediate_json = json.dumps(immediate_records, separators=(",", ":"))
    if stage1_enabled:
        stage1_output = run(
            "Stage 1", immediate_json, "walking_distance",
            generation_horizon_frame_count if loop_enabled else base_frame_count)
        walking_distance = _output_walking_distance(_crop_planned_output(plan, stage1_output))

    stage2_json = immediate_json
    trajectory_enabled = bool(trajectory.get("enabled", False))
    if stage2_enabled and trajectory_enabled and (
        stage1_output is not None or trajectory.get("override_distance", False)
    ):
        root_constraint = _apply_stage2_trajectory(
            plan,
            stage1_output,
            int(plan.get("target_frame_count") or _motion_output_frame_count(stage1_output)),
            walking_distance,
            immediate_json,
        )
        if root_constraint is not None:
            stage2_json = _replace_root2d_constraints(stage2_json, root_constraint, plan, model.fps)

    stage2_output = None
    if stage2_enabled:
        stage2_output = run(
            "Stage 2", stage2_json, "trajectory_loop",
            generation_horizon_frame_count if loop_enabled else base_frame_count)

    # Deferred references join the measured trajectory only for the final pass.
    final_json = base_constraints_json
    trajectory_output = stage2_output or stage1_output
    stage2_kmb_motion = None
    if stage2_output is not None and any((
        post_apply.get("inside", False),
        post_apply.get("outside", False),
        post_apply.get("fullbody_effector", False),
        plan.get("loop", {}).get("enabled", False),
    )):
        stage2_kmb_motion = parse_kmb1(_build_generate_flatbuffer_payload(model, stage2_output, sample_index=0))
        stage2_kmb_motion = _override_reference_heading(stage2_kmb_motion, trajectory)
    # A loop requires Stage 2 to solve/repeat a horizon, but loop-only requests
    # do not thereby request a new Root2D path.  Replacing authored Root2D with
    # the model's Stage 2 path here made a curved/generated path become a final
    # position constraint even when the caller supplied no trajectory.  Keep
    # Root2D owned by an explicit trajectory; authored Root2D records remain in
    # final_json and are handled by the normal loop-window repetition below.
    if trajectory_output is not None and trajectory_enabled:
        root_constraint = _output_root2d_constraint(trajectory_output)
        if root_constraint is not None and trajectory.get("override_heading"):
            angle = math.radians(float(trajectory.get("heading_degrees", 0.0)))
            root_constraint["global_root_heading"] = [[math.cos(angle), -math.sin(angle)] for _ in root_constraint["frame_indices"]]
        if root_constraint is not None:
            final_json = _replace_root2d_constraints(final_json, root_constraint, plan, model.fps)
    if stage2_kmb_motion is not None and stage_attachments is not None:
        if post_apply.get("inside", False):
            final_json = _replace_inside_clip_root_tracks(
                final_json, stage_attachments, stage2_kmb_motion, float(model.fps)
            )
        if post_apply.get("outside", False):
            final_json = _apply_outside_clip_anchor_offsets(
                final_json, stage_attachments, stage2_kmb_motion, float(model.fps)
            )
        if post_apply.get("fullbody_effector", False):
            final_json = _replace_fullbody_root_tracks(final_json, stage2_kmb_motion)
    if not trajectory_enabled:
        final_json = _suppress_inside_root_xz_when_fullbody(final_json)
    if stage2_output is not None and loop_enabled:
        stage2_loop_motion = parse_kmb1(_build_generate_flatbuffer_payload(model, stage2_output, sample_index=0))
        stage2_loop_motion = _override_reference_heading(stage2_loop_motion, trajectory)
        if not trajectory_enabled:
            stage2_loop_motion = _loop_motion_from_authored_fullbody(
                stage2_loop_motion, final_json, plan
            )
        final_json = _repeat_loop_window_constraints(
            final_json, stage2_loop_motion, plan, stage_attachments,
            float(model.fps), loop_horizon_frames)

    if plan["height_targets"]:
        if stage2_output is None:
            raise ValueError("Height constraints require Stage 2 output.")
        height_motion = parse_kmb1(_build_generate_flatbuffer_payload(model, stage2_output, sample_index=0))
        final_json = apply_height_targets(final_json, height_motion, plan["height_targets"],
                                          stage_attachments, float(model.fps))

    output = run(
        "Stage 3", final_json, "final",
        generation_horizon_frame_count if loop_enabled else base_frame_count)

    output = dict(output)
    output["_generation_artifacts"] = artifacts
    output["_walking_distance"] = walking_distance
    output["_generation_warnings"] = warnings
    if loop_enabled and generation_horizon_frame_count > base_frame_count:
        output["_output_range"] = (
            output_start_frame,
            output_frame_count,
        )
    return output, artifacts, walking_distance


def _path_angle_bezier(distance: float, angle: float, times: np.ndarray) -> np.ndarray:
    """Match the existing piecewise circular Bezier, including context outside [0,1]."""
    if distance <= 1e-6:
        return np.zeros((len(times), 2))
    if abs(angle) <= 1e-5:
        return np.stack((np.zeros_like(times), distance * times), axis=1)
    radius = distance / angle
    step = min(1.0, math.pi * 0.5 / abs(angle))
    start = np.floor(times / step) * step
    end = start + step
    u = np.clip((times - start) / step, 0.0, 1.0)[:, None]
    a0, a1 = angle * start, angle * end
    p0 = radius * np.stack((1 - np.cos(a0), np.sin(a0)), axis=1)
    p3 = radius * np.stack((1 - np.cos(a1), np.sin(a1)), axis=1)
    handle = 4 / 3 * np.tan(np.abs(a1 - a0) / 4) * abs(radius)
    p1 = p0 + handle[:, None] * np.stack((np.sin(a0), np.cos(a0)), axis=1)
    p2 = p3 - handle[:, None] * np.stack((np.sin(a1), np.cos(a1)), axis=1)
    return (1 - u) ** 3 * p0 + 3 * (1 - u) ** 2 * u * p1 + 3 * (1 - u) * u ** 2 * p2 + u ** 3 * p3


def _apply_stage2_trajectory(plan: dict[str, Any], output: dict | None, target_frame_count: int,
                             walking_distance: float | None, constraints_json: str = "[]") -> dict | None:
    trajectory = plan.get("trajectory", {})
    root = _output_root2d_constraint(output)
    frames = np.arange(target_frame_count)
    start = int(plan.get("output_start_frame") or 0)
    if root is None:
        authored = {}
        for item in parse_constraints(constraints_json):
            if item.get("type") == "root2d":
                for frame, point in zip(item["frame_indices"], item["smooth_root_2d"]):
                    authored.setdefault(frame, point)
        if authored:
            indices = sorted(authored)
            points = np.asarray([authored[frame] for frame in indices])
            root = {"type": "root2d", "frame_indices": frames.tolist(),
                    "smooth_root_2d": np.stack([np.interp(frames, indices, points[:, axis]) for axis in (0, 1)], axis=1).tolist()}
        elif trajectory.get("override_distance"):
            root = {"type": "root2d", "frame_indices": frames.tolist(),
                    "smooth_root_2d": np.stack((np.zeros_like(frames), frames - start), axis=1).tolist()}
        else:
            return None
    points = np.asarray(root["smooth_root_2d"], dtype=np.float64)
    count = int(plan.get("output_frame_count") or target_frame_count - start)
    end = min(len(points), start + count)
    if start >= end:
        raise ValueError("Trajectory output range has no model frames.")
    origin = points[start].copy()
    distance = trajectory.get("distance") if trajectory.get("override_distance") else walking_distance
    measured = float(np.linalg.norm(np.diff(points[start:end], axis=0), axis=1).sum())
    if distance is None:
        distance = measured
    if trajectory.get("override_path_angle"):
        begin = float(trajectory.get("path_begin_angle_degrees", 0.0))
        delta = (float(trajectory.get("path_end_angle_degrees", 0.0)) - begin) % 360
        if delta > 180:
            delta -= 360
        times = (frames - start) / max(1, count - 1)
        local = _path_angle_bezier(float(distance), math.radians(delta), times)
        local[:, 0] *= -1  # Unity +X is model -X.
        angle = math.radians(begin)
        rotation = np.asarray([[math.cos(angle), -math.sin(angle)], [math.sin(angle), math.cos(angle)]])
        points = origin + local @ rotation.T
    elif trajectory.get("override_distance") and measured > 1e-6:
        points = origin + (points - origin) * (float(distance) / measured)
    root["smooth_root_2d"] = points.astype(np.float32).tolist()
    if trajectory.get("override_heading"):
        angle = math.radians(float(trajectory.get("heading_degrees", 0.0)))
        root["global_root_heading"] = [[math.cos(angle), -math.sin(angle)] for _ in points]
    return root


def _prepare_generation_output(request: dict[str, Any], output: dict | None) -> tuple[dict | None, dict[str, Any]]:
    if not isinstance(output, dict) or not isinstance(output.get("_generation_artifacts"), list):
        return output, {}
    output = dict(output)
    artifacts = output.pop("_generation_artifacts")
    output.pop("_walking_distance", None)
    output_range = output.pop("_output_range", None)
    generation_warnings = output.pop("_generation_warnings", [])
    metadata = {"warnings": generation_warnings} if generation_warnings else {}
    plan = _normalize_stage_plan(request) or {}
    if output_range is not None:
        plan.update(output_start_frame=output_range[0], output_frame_count=output_range[1])
    if not artifacts:
        return output, {}
    if request.get("debug") is True or request.get("debug_generation") is True:
        joined = _concatenate_motion_outputs([artifact.output for artifact in artifacts])
        segments = []
        constraints = []
        debug_start = 0
        for artifact in artifacts:
            segment = _artifact_metadata(artifact, debug_start)
            segments.append(segment)
            constraints.append({
                "artifact": artifact.name,
                "start_frame": debug_start,
                "end_frame_exclusive": debug_start + artifact.frame_count,
                "constraints": parse_constraints(artifact.debug_constraints_json or artifact.constraints_json),
            })
            debug_start += artifact.frame_count
        final_output = output
        return _crop_planned_output(plan, final_output), {
            **metadata,
            "debug_segments": segments,
            "debug_constraints": constraints,
            "_debug_motion_output": joined,
        }

    final_output = output
    return _crop_planned_output(plan, final_output), metadata


def _run_generate(
    req: dict,
    model,
    cancel_event: threading.Event | None = None,
    emit_progress: bool = True,
    attachments: tuple[bytes, ...] = (),
    progress_callback=None,
):
    from kimodo.tools import seed_everything

    prompt = str(req.get("prompt", "A person walks forward.")).strip()

    def normalize_prompt(value: str) -> str:
        value = value.strip()
        return value if value.endswith(".") else value + "."

    prompt = normalize_prompt(prompt)

    duration = float(req.get("duration", 5.0))
    seed = req.get("seed", None)
    diffusion_steps = int(req.get("diffusion_steps", 100))
    cfg_text_weight = 2.0
    if seed is not None:
        seed_everything(int(seed))

    plan = _normalize_stage_plan(req)
    num_frames = max(1, int(plan["target_frame_count"]) if plan and plan.get("target_frame_count") is not None
                     else seconds_to_frame_count(duration, model.fps))
    window_constraints = req.get("window_constraints") or {}
    if not isinstance(window_constraints, dict):
        raise ValueError("window_constraints must be an object.")
    transition_frames = window_constraints.get("window_frames", window_constraints.get("num_transition_frames", 5))
    if isinstance(transition_frames, bool) or not isinstance(transition_frames, int) or transition_frames < 1:
        raise ValueError("window_constraints.window_frames must be a positive integer.")
    sample_count = window_constraints.get("sample_count", min(2, transition_frames))
    if isinstance(sample_count, bool) or not isinstance(sample_count, int) or sample_count < 1:
        raise ValueError("window_constraints.sample_count must be a positive integer.")
    if sample_count > transition_frames:
        raise ValueError("window_constraints.sample_count cannot exceed window_frames.")
    timeline_segments = parse_timeline_segments(req.get("timeline_segments"), model.fps, num_frames)
    segment_frames: list[int] = []
    prompts: list[str] = []
    if timeline_segments:
        for segment in timeline_segments:
            pieces = _generation_segment_frames(segment.frame_count, model.fps)
            segment_frames.extend(pieces)
            prompts.extend([normalize_prompt(segment.prompt)] * len(pieces))
    else:
        segment_frames = _generation_segment_frames(num_frames, model.fps)
        prompts = [prompt] * len(segment_frames)
    progress_bar = _make_cancelable_progress_bar(
        cancel_event or threading.Event(), progress_callback
    )
    base_constraints_json = req.get("constraints_json", "") or "[]"
    stage_attachments = list(attachments)

    def invoke(name: str, constraints_json: str, purpose: str, frame_count: int = num_frames) -> dict:
        """Run one independent model call with a fresh, anchor-normalized list."""
        from kimodo.constraints import normalize_constraints_to_anchor

        constraints = _load_constraints(
            constraints_json,
            model,
            horizon_frames=frame_count,
            attachments=tuple(stage_attachments),
        )
        # Do not normalize when a stage has no real constraints; the model
        # origin must remain untouched in that case.
        constraint_origin = normalize_constraints_to_anchor(constraints) if constraints else None
        generated_windows = []
        debug_records = _debug_constraint_records(constraints_json, stage_attachments, float(model.fps)) if req.get("debug") is True else ""

        def retain_window(index, start_frame, motion, transition_constraints):
            from kimodo.skeleton import SOMASkeleton30
            from kimodo.tools import to_numpy

            window = model.motion_rep.inverse(motion, is_normalized=False, return_numpy=False)
            if isinstance(model.skeleton, SOMASkeleton30):
                window = model.skeleton.output_to_SOMASkeleton77(window)
            window = _restore_kimodo_output_origin(to_numpy(window), constraint_origin, model)
            count = _motion_output_frame_count(window)
            window_records = _slice_debug_constraints(debug_records, start_frame, count) if debug_records else ""
            if req.get("debug") is True:
                window_records = json.dumps(parse_constraints(window_records) + _debug_transition_constraints(
                    transition_constraints, constraint_origin, model), separators=(",", ":"))
            generated_windows.append(GenerationArtifact(
                name=f"{name} / Window {index + 1}", start_frame=start_frame,
                end_frame_exclusive=start_frame + count, output=window,
                constraints_json=constraints_json, purpose=purpose, debug_constraints_json=window_records,
            ))
        if emit_progress:
            _out({"status": "progress", "message": f"{name}: Running diffusion ({diffusion_steps} steps)..."})
        stage_prompts, stage_frames = prompts, segment_frames
        if frame_count != num_frames:
            if timeline_segments:
                stage_prompts, stage_frames = [], []
                for index, segment in enumerate(timeline_segments):
                    count = segment.frame_count + (frame_count - num_frames if index == len(timeline_segments) - 1 else 0)
                    pieces = _generation_segment_frames(count, model.fps)
                    stage_frames.extend(pieces)
                    stage_prompts.extend([normalize_prompt(segment.prompt)] * len(pieces))
            else:
                stage_frames = _generation_segment_frames(frame_count, model.fps)
                stage_prompts = [prompt] * len(stage_frames)
        output = model(
            stage_prompts,
            stage_frames,
            constraint_lst=constraints,
            num_denoising_steps=diffusion_steps,
            cfg_weight=[cfg_text_weight, 2.0],
            num_samples=1,
            multi_prompt=True,
            num_transition_frames=transition_frames,
            num_transition_samples=sample_count,
            post_processing=True,
            return_numpy=True,
            progress_bar=progress_bar,
            generation_callback=retain_window if plan is not None else None,
        )
        output = _restore_kimodo_output_origin(output, constraint_origin, model)
        if generated_windows:
            output["_generation_windows"] = generated_windows
        return output

    if emit_progress and len(segment_frames) > 1:
        _out({"status": "progress", "message": f"Generating {len(segment_frames)} continuous segments..."})

    # A missing plan is deliberately the original one-call protocol.  The
    # server only owns orchestration after Unity opts into stage_plan.
    if plan is None:
        output = invoke("Generation", base_constraints_json, "single")
        return output, prompt

    output, _, _ = _execute_generation_plan(
        req,
        model,
        base_constraints_json,
        invoke,
        cancel_event,
        stage_attachments,
    )
    return output, prompt


