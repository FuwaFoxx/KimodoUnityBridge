"""Deferred vertical placement targets, independent from planar Root2D."""

import json
import math
from dataclasses import replace

import numpy as np

from core.protocol.kmb_motion import encode_kmb1, parse_constraints, parse_kmb_clip


def normalize_height_targets(value, start, count):
    if not isinstance(value, list):
        raise ValueError("stage_plan.height_targets must be an array.")
    targets = {}
    for item in value:
        if not isinstance(item, dict):
            raise ValueError("Height targets must be objects.")
        frame, offset = item.get("frame"), item.get("offset_y")
        if isinstance(frame, bool) or not isinstance(frame, int) or frame < start or (count is not None and frame >= start + count):
            raise ValueError("Height target frame is outside the output range.")
        if isinstance(offset, bool) or not isinstance(offset, (int, float)) or not math.isfinite(offset):
            raise ValueError("Height offset_y must be finite.")
        if frame in targets and targets[frame] != offset:
            raise ValueError(f"Conflicting height targets at frame {frame}.")
        targets[frame] = float(offset)
    return [{"frame": frame, "offset_y": targets[frame]} for frame in sorted(targets)]


def apply_height_targets(constraints_json, motion, targets, attachments, fps):
    """Sample Stage 2, translate its pose, and condition only the vertical root.

    Unity already projected World placement deltas into profile-space offsets.
    Pelvis bob/pose height stays in the Stage 2 sample. Authored references on
    the same frame receive the same absolute pelvis Y, so conditioning cannot
    silently select a stale value via first-duplicate-wins.
    """
    if not targets:
        return constraints_json
    rows = [item["frame"] for item in targets]
    if not rows or min(rows) < 0 or max(rows) >= motion.num_frames:
        raise ValueError("Height target is outside Stage 2 motion.")
    roots = motion.root_positions[rows].copy()
    roots[:, 1] += np.asarray([item["offset_y"] for item in targets])
    heights = dict(zip(rows, roots[:, 1].tolist()))
    records = parse_constraints(constraints_json)
    for item in records:
        positions = item.get("root_positions")
        if positions is not None:
            for index, frame in enumerate(item.get("frame_indices", [])):
                if frame in heights:
                    positions[index][1] = heights[frame]
        if item.get("type") != "clip":
            continue
        parsed = parse_kmb_clip(item, tuple(attachments), fps)
        reference = parsed.motion
        frames = parsed.target_frame_indices
        if frames is None:
            frames = range(parsed.target_start_frame, parsed.target_start_frame + reference.num_frames)
        changed = reference.root_positions.copy()
        touched = False
        for index, frame in enumerate(frames):
            if frame in heights:
                changed[index, 1] = heights[frame]
                touched = True
        if touched:
            item["attachment"] = len(attachments)
            attachments.append(encode_kmb1(replace(reference, payload=b"", root_positions=changed)))

    sample = replace(motion, payload=b"", root_positions=roots,
                     local_rot_quats=motion.local_rot_quats[rows].copy(),
                     foot_contacts=motion.foot_contacts[rows].copy() if motion.foot_contacts is not None else None)
    attachment = len(attachments)
    attachments.append(encode_kmb1(sample))
    records.append({
        "type": "clip", "format": "kmb_attachment_v1", "attachment": attachment,
        "purpose": "height", "start_time": rows[0] / fps, "duration": len(rows) / fps,
        "target_frame_indices": rows,
        "mask": {"root_position": [False, True, False], "root_heading": False,
                 "root_rotation": False, "joints": []},
    })
    return json.dumps(records, separators=(",", ":"))
