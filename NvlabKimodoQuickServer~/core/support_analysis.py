"""Motion-only support evidence, Y-up meters and native sample-frame timestamps.

Adapted from the inspected Walk prototype. Scores are uncalibrated evidence,
not physical load fractions. No root trajectory or cyclic seam is fabricated.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from functools import lru_cache
from typing import Any

import numpy as np


def unavailable(fps, frame_count, reason):
    return {"status": "unavailable", "reason": str(reason), "fps": float(fps),
            "sample_count": int(frame_count), "segments": [], "transitions": []}


def analyze_positions(joints, joint_names, fps, *, heading_xz=None, vertical_motion_preserved=True):
    """Return the compact public support result; no diagnostic arrays by default.

    Foot is an ankle, Toes/ToeBase/ToeEnd are bone markers, not sole contacts.
    Explicit Heel/ToeContact names identify calibrated markers. Custom adapters
    can also call infer() with explicit per-foot capabilities.
    """
    points = np.asarray(joints, dtype=float)
    if points.ndim != 3 or points.shape[-1] != 3 or len(joint_names) != points.shape[1]:
        raise ValueError("Support joints must match joint_names and have shape [frames,joints,3]")
    if not np.isfinite(points).all() or not np.isfinite(fps) or fps <= 0:
        raise ValueError("Support positions and fps must be finite; fps must be positive")
    if len(points) < 7:
        return unavailable(fps, len(points), "At least seven samples are required")
    names = {}
    for i, name in enumerate(joint_names):
        normalized = ''.join(c for c in str(name).split(':')[-1].lower() if c.isalnum())
        if normalized in names:
            raise ValueError("Ambiguous normalized support joint names")
        names[normalized] = i

    def find(*aliases):
        return next((names[name] for name in aliases if name in names), None)

    pelvis = find("hips", "pelvis")
    if pelvis is None:
        return unavailable(fps, len(points), "Pelvis/Hips joint is missing")
    data = {"fps": fps, "pelvis": points[:, pelvis],
            "vertical_motion_preserved": vertical_motion_preserved}
    if heading_xz is not None:
        data["heading_xz"] = heading_xz
    for side in ("left", "right"):
        heel = find(side+"heel", side+"heelcontact")
        ankle = find(side+"foot", side+"ankle")
        base = heel if heel is not None else ankle
        if base is None:
            return unavailable(fps, len(points), f"{side} Heel/Foot/Ankle joint is missing")
        data[side] = {"kind": "heel" if heel is not None else "ankle", "point": points[:, base]}
        contact = find(side+"toecontact")
        toe = contact if contact is not None else find(side+"toebase", side+"toes", side+"toe", side+"toeend")
        # Malformed/degenerate optional Toes should not invalidate usable ankles.
        if toe is not None and np.quantile(np.linalg.norm(points[:, toe]-points[:, base], axis=1), .9) >= .005:
            data[side].update(toe=points[:, toe], toe_kind="contact" if contact is not None else "bone")
    # Keep temporal windows comparable at model-native 20/30/60 FPS. Do not retime samples.
    scale = float(fps)/60
    config = Config(smoothing_radius=max(1, round(2*scale)), context_radius=max(3, round(18*scale)),
                    minimum_state_frames=max(1, round(3*scale)))
    result = infer(data, config)
    return {"status": "estimated", "method": "kinematic_support_v1", "fps": float(fps),
            "sample_count": len(points), "capabilities": result["capabilities"],
            "segments": result["support_track"],
            "transitions": [{k: event[k] for k in ("frame", "from", "to", "confidence")}
                            for event in result["transitions"]]}


@lru_cache(maxsize=8)
def _known_skeleton(joint_names, joint_parents):
    """Load only packaged skeleton assets, never inference weights or a network model."""
    from kimodo.skeleton import build_skeleton

    skeleton = build_skeleton(len(joint_names))
    parents = tuple(int(x) for x in skeleton.joint_parents.tolist())
    if tuple(skeleton.bone_order_names) != joint_names or parents != joint_parents:
        raise ValueError("KMB hierarchy does not match a packaged reference skeleton")
    return skeleton


def analyze_kmb_clip(clip):
    """KMB has no bone offsets: exact reference hierarchy is required for FK."""
    fps = float(clip.get("fps", 30.))
    roots = np.asarray(clip["root_positions"], dtype=float)
    if "posed_joints" in clip:
        return analyze_positions(clip["posed_joints"], clip.get("joint_names", ()), fps)
    names = tuple(clip.get("joint_names", ()))
    parents = tuple(clip.get("joint_parents", ()))
    if len(roots) < 7 or not names or not parents:
        return unavailable(fps, len(roots), "Insufficient samples or missing reference hierarchy")
    try:
        skeleton = _known_skeleton(names, parents)
    except (ValueError, OSError, ImportError) as exc:
        return unavailable(fps, len(roots), exc)
    import torch
    from core.retargeting import _quat_wxyz_to_matrix

    rotations = _quat_wxyz_to_matrix(np.asarray(clip["local_rot_quats"], dtype=float))
    with torch.no_grad():
        global_rotations, joints, _ = skeleton.fk(torch.as_tensor(rotations, dtype=torch.float32),
                                                 torch.as_tensor(roots, dtype=torch.float32))
    root_index = int(skeleton.root_idx)
    heading = global_rotations[:, root_index, [0, 2], 2].numpy()
    if np.any(np.linalg.norm(heading, axis=1) < 1e-6):
        heading = None
    return analyze_positions(joints.numpy(), names, fps, heading_xz=heading)

@dataclass(frozen=True)
class Config:
    smoothing_radius: int = 2
    context_radius: int = 18
    minimum_state_frames: int = 3
    switch_cost: float = 0.12
    continuity_weight: float = 0.25
    correction_velocity_scale: float = 0.20
    double_support_velocity_scale: float = 0.30
    unknown_cost: float = 0.72
    temperature: float = 0.20
    minimum_report_confidence: float = 0.08


def smooth_and_derivative(values, fps, radius):
    """Local quadratic least squares; shortened, one-sided endpoint windows."""
    values = np.asarray(values, dtype=float)
    smoothed, velocity = np.empty_like(values), np.empty_like(values)
    for f in range(len(values)):
        ids = np.arange(max(0, f-radius), min(len(values), f+radius+1))
        t = (ids-f)/fps
        coefficients = np.polynomial.polynomial.polyfit(t, values[ids], min(2, len(ids)-1))
        smoothed[f] = coefficients[0]
        velocity[f] = coefficients[1] if len(coefficients) > 1 else 0
    return smoothed, velocity


def rolling_quantile(values, radius, quantile):
    return np.array([np.quantile(values[max(0, i-radius):i+radius+1], quantile)
                     for i in range(len(values))])


def huber(value):
    value = np.abs(value)
    return np.where(value <= 1, 0.5*value*value, value-0.5)


def validate(data):
    pelvis = np.asarray(data["pelvis"], dtype=float)
    if pelvis.ndim != 2 or pelvis.shape[1] != 3 or len(pelvis) < 7 or not np.isfinite(pelvis).all():
        raise ValueError("pelvis must contain at least seven finite XYZ samples")
    if not np.isfinite(data["fps"]) or data["fps"] <= 0:
        raise ValueError("fps must be positive")
    for side in ("left", "right"):
        foot = data[side]
        if foot["kind"] not in ("heel", "ankle"):
            raise ValueError("Foot kind must explicitly be heel or ankle")
        if "toe" in foot and foot.get("toe_kind") not in ("contact", "bone"):
            raise ValueError("toe_kind must distinguish calibrated contact point from toe bone")
        for key in ("point", "toe"):
            if key in foot:
                a = np.asarray(foot[key], dtype=float)
                if a.shape != pelvis.shape or not np.isfinite(a).all():
                    raise ValueError(f"{side}.{key} must match pelvis shape and contain finite samples")
        if "toe" in foot:
            lengths = np.linalg.norm(np.asarray(foot["toe"])-np.asarray(foot["point"]), axis=1)
            if np.quantile(lengths, .9) < .005:
                raise ValueError("Toe and foot points are degenerate; do not manufacture a second contact point")
    if "heading_xz" in data:
        heading = np.asarray(data["heading_xz"], dtype=float)
        if heading.shape != (len(pelvis), 2) or not np.isfinite(heading).all() or np.any(np.linalg.norm(heading, axis=1)<1e-6):
            raise ValueError("heading_xz must contain one nonzero finite XZ vector per frame")


def relative_coordinates(points, pelvis, heading):
    relative = points-pelvis
    if heading is None:
        return relative
    forward = heading/np.linalg.norm(heading, axis=1, keepdims=True)
    right = np.column_stack((forward[:, 1], -forward[:, 0]))
    horizontal = relative[:, [0, 2]]
    return np.column_stack((np.sum(horizontal*right, axis=1), relative[:, 1],
                            np.sum(horizontal*forward, axis=1)))


def direction_reversals(relative, fps, config):
    """Local PCA swing axis, then signed velocity crossing. Sign has no gait meaning."""
    positions, velocity = smooth_and_derivative(relative[:, [0, 2]], fps, config.smoothing_radius)
    projected = np.zeros(len(positions))
    anisotropy = np.zeros(len(positions))
    previous_axis = None
    for i in range(len(positions)):
        window = positions[max(0, i-config.context_radius):i+config.context_radius+1]
        centered = window-window.mean(axis=0)
        eigenvalues, axes = np.linalg.eigh(centered.T@centered/max(1, len(window)-1))
        axis = axes[:, -1]
        if previous_axis is not None and axis@previous_axis < 0:
            axis = -axis
        previous_axis = axis
        projected[i] = velocity[i]@axis
        anisotropy[i] = float((eigenvalues[-1]-eigenvalues[0])/(eigenvalues.sum()+1e-12))
    threshold = max(.025, .06*float(np.quantile(np.abs(projected), .8)))
    events, previous_sign, previous_index = [], 0, None
    for i, value in enumerate(projected):
        sign = 1 if value > threshold else -1 if value < -threshold else 0
        if sign and previous_sign and sign != previous_sign:
            region = np.arange(previous_index, i+1)
            f = int(region[np.argmin(np.abs(projected[region]))])
            # Reject a one-frame sign excursion; endpoints without future evidence are left unconfirmed.
            future = projected[i:min(len(projected), i+3)]
            if len(future) >= 2 and np.count_nonzero(future*sign > threshold*.5) >= 2 and anisotropy[f] > .3:
                events.append({"frame": f, "axis_confidence": round(float(anisotropy[f]), 3)})
        if sign:
            previous_sign, previous_index = sign, i
    return events, projected, anisotropy


def make_point_features(points, pelvis, heading, fps, vertical_preserved, config):
    relative = relative_coordinates(points, pelvis, heading)
    rel, _ = smooth_and_derivative(relative, fps, config.smoothing_radius)
    _, world_velocity = smooth_and_derivative(points, fps, config.smoothing_radius)
    y = rel[:, 1]
    low = rolling_quantile(y, config.context_radius, .15)
    high = rolling_quantile(y, config.context_radius, .90)
    extension = np.exp(-np.maximum(0, y-low)/(np.maximum(high-low, .04)*.45+.008))
    # This is local extension, not distance to the ground or a fixed floor height.
    if vertical_preserved:
        # Use a body-size scale shared in meaning across feet. Normalizing each
        # foot by its own swing peak can incorrectly reward the moving foot.
        scale = max(.08, .20*float(np.median(np.linalg.norm(points-pelvis, axis=1))))
        vertical_quiet = np.exp(-.5*(world_velocity[:, 1]/scale)**2)
        evidence = .35*extension+.65*vertical_quiet
    else:
        vertical_quiet = np.full(len(points), np.nan)
        evidence = extension
    correction = -np.diff(points, axis=0)*fps
    correction[:, 1] = 0  # This prototype reconstructs missing planar translation only.
    return {"relative": relative, "extension": extension, "quiet": vertical_quiet,
            "evidence": .5*(evidence[:-1]+evidence[1:]), "correction": correction}


def infer(data, config=Config()):
    validate(data)
    fps, pelvis = float(data["fps"]), np.asarray(data["pelvis"], dtype=float)
    n = len(pelvis)-1
    heading = np.asarray(data["heading_xz"], dtype=float) if "heading_xz" in data else None
    vertical_preserved = bool(data.get("vertical_motion_preserved", False))
    models, capabilities, reversals, debug_features = [], {}, [], {}
    activity = []
    for side in ("left", "right"):
        foot = data[side]
        points = np.asarray(foot["point"], dtype=float)
        features = make_point_features(points, pelvis, heading, fps, vertical_preserved, config)
        events, projection, anisotropy = direction_reversals(features["relative"], fps, config)
        reversals.extend(dict(side=side, **event) for event in events)
        debug_features[side] = {"extension": features["extension"].tolist(),
                                "vertical_quiet": [None if np.isnan(x) else float(x) for x in features["quiet"]],
                                "projected_velocity": projection.tolist()}
        capability = "ankle_only" if foot["kind"] == "ankle" else "heel_only"
        reliability = .58 if foot["kind"] == "ankle" else .70
        # Presence of a toe BONE adds motion information, but is not a calibrated sole point.
        if "toe" in foot:
            toes = np.asarray(foot["toe"], dtype=float)
            capability += "_with_toe_"+foot["toe_kind"]
            reliability += .05 if foot["toe_kind"] == "bone" else .12
        relative_velocity = np.diff(features["relative"], axis=0)*fps
        activity.append(np.linalg.norm(relative_velocity, axis=1))
        models.append({"name": side+"_"+foot["kind"], "state": side,
                       "cost": 1-features["evidence"], "velocity": features["correction"],
                       "reliability": reliability})
        if "toe" in foot:
            toe_features = make_point_features(toes, pelvis, heading, fps, vertical_preserved, config)
            if foot["toe_kind"] == "contact":
                models.append({"name": side+"_toe", "state": side,
                               "cost": 1-toe_features["evidence"], "velocity": toe_features["correction"],
                               "reliability": reliability})
                # Both points stationary is an additional hypothesis, not a requirement during rolling.
                disagreement = np.linalg.norm(features["correction"]-toe_features["correction"], axis=1)
                models.append({"name": side+"_flat", "state": side,
                               "cost": 1-.5*(features["evidence"]+toe_features["evidence"])+.20*huber(disagreement/.2),
                               "velocity": .5*(features["correction"]+toe_features["correction"]),
                               "reliability": reliability})
            else:
                # A toe-base marker cannot be fixed as if it were a sole contact point.
                models[-1]["cost"] = .8*models[-1]["cost"]+.2*(1-toe_features["evidence"])
        capabilities[side] = capability

    movement = np.clip(np.maximum(*activity)/.15, 0, 1)
    for model in models:
        model["cost"] = model["cost"]+.65*(1-movement)
    left_models = [m for m in models if m["state"] == "left"]
    right_models = [m for m in models if m["state"] == "right"]
    for left in left_models:
        for right in right_models:
            mismatch = np.linalg.norm(left["velocity"]-right["velocity"], axis=1)
            models.append({"name": "both:"+left["name"]+"+"+right["name"], "state": "both",
                           "cost": .5*(left["cost"]+right["cost"])+.12+.65*huber(mismatch/config.double_support_velocity_scale),
                           "velocity": .5*(left["velocity"]+right["velocity"]),
                           "reliability": min(left["reliability"], right["reliability"])*.85})
    models.append({"name": "unknown", "state": "unknown", "cost": .04+(config.unknown_cost-.04)*movement,
                   "velocity": None, "reliability": 0})
    # Without calibrated sole points plus a known floor, absence of contact is unobservable.
    if "ground_y" in data and all(data[s].get("kind") == "heel" and data[s].get("toe_kind") == "contact" for s in ("left", "right")):
        ground = float(data["ground_y"])
        heights = np.array([np.asarray(data[s][k])[:, 1]-ground for s in ("left", "right") for k in ("point", "toe")])
        clear = np.min(heights, axis=0) > .04
        airborne = clear[:-1] & clear[1:]
        models.append({"name": "airborne", "state": "airborne", "cost": np.where(airborne, .08, 3.),
                       "velocity": None, "reliability": .7})

    count, dwell = len(models), config.minimum_state_frames
    states = [m["state"] for m in models]
    emission = np.stack([m["cost"] for m in models], axis=1)
    # Expanded duration states implement minimum dwell without imposing an alternating gait.
    expanded = [(m, d) for m in range(count) for d in range(dwell)]
    size = len(expanded)
    forward = np.full((n, size), np.inf)
    predecessor = np.full((n, size), -1, dtype=int)
    # The clip can begin midway through a support phase.
    for m in range(count):
        forward[0, m*dwell+dwell-1] = emission[0, m]
    def transition_matrix(f):
        matrix = np.full((size, size), np.inf)
        for old, (a, duration) in enumerate(expanded):
            for b in range(count):
                if a == b:
                    next_duration = min(dwell-1, duration+1)
                elif states[a] == states[b]:
                    next_duration = min(dwell-1, duration+1)
                elif duration == dwell-1:
                    next_duration = 0
                else:
                    continue
                new = b*dwell+next_duration
                changed = states[a] != states[b]
                cost = config.switch_cost if changed else (.015 if a != b else 0.)
                va, vb = models[a]["velocity"], models[b]["velocity"]
                if va is not None and vb is not None:
                    delta = np.linalg.norm(vb[f]-va[f-1])/config.correction_velocity_scale
                    cost += config.continuity_weight*float(huber(delta))
                matrix[old, new] = cost
        return matrix

    for f in range(1, n):
        total = forward[f-1, :, None]+transition_matrix(f)
        predecessor[f] = np.argmin(total, axis=0)
        forward[f] = np.min(total, axis=0)+emission[f, np.repeat(np.arange(count), dwell)]
    # The clip may also end midway through a phase. Do not force a seam.
    end = int(np.argmin(forward[-1]))
    path = [end]
    for f in range(n-1, 0, -1):
        path.append(int(predecessor[f, path[-1]]))
    path.reverse()
    chosen = np.array([expanded[x][0] for x in path])
    backward = np.zeros((n, size))
    for f in range(n-2, -1, -1):
        future = emission[f+1, np.repeat(np.arange(count), dwell)]+backward[f+1]
        backward[f] = np.min(transition_matrix(f+1)+future[None, :], axis=1)
    marginal = forward+backward
    total_cost = float(np.min(forward[-1]))
    confidences, interval_rows = [], []
    for f, m in enumerate(chosen):
        alternatives = [marginal[f, j] for j, (other, _) in enumerate(expanded) if states[other] != states[m]]
        gap = max(0, float(min(alternatives)-total_cost)) if alternatives else 0
        advantage = 1-np.exp(-gap/config.temperature)
        boundary_factor = .65+.35*min(1., min(f+1, n-f)/5)
        confidence = float(models[m]["reliability"]*advantage*np.clip(1-emission[f, m], 0, 1)*boundary_factor)
        if not vertical_preserved:
            confidence *= .7
        confidences.append(confidence)
        reported_state = states[m] if confidence >= config.minimum_report_confidence else "unknown"
        row = {"frame": f, "state": reported_state, "hypothesis": states[m], "contact_model": models[m]["name"], "confidence": confidence,
               "alternative_cost_gap": gap}
        for label in ("left", "right", "both", "unknown"):
            costs = [emission[f, j] for j in range(count) if states[j] == label]
            row[label+"_evidence"] = float(np.clip(1-min(costs), 0, 1))
        interval_rows.append(row)

    reported_states = [row["state"] for row in interval_rows]
    track, start = [], 0
    for end in range(1, n+1):
        if end == n or reported_states[end] != reported_states[start]:
            track.append({"start_frame": start, "end_frame_exclusive": end,
                          "state": reported_states[start],
                          "confidence": round(float(np.mean(confidences[start:end])), 3)})
            start = end
    transitions = []
    for a, b in zip(track, track[1:]):
        frame = b["start_frame"]
        # A profile of root-handoff mismatch is a timing diagnostic, not ground-truth error.
        old_candidates = [m for m in models if m["state"] == a["state"] and m["velocity"] is not None]
        new_candidates = [m for m in models if m["state"] == b["state"] and m["velocity"] is not None]
        profile = []
        for f in range(max(1, frame-6), min(n, frame+7)):
            if old_candidates and new_candidates:
                gap = min(float(np.linalg.norm(x["velocity"][f-1]-y["velocity"][f])) for x in old_candidates for y in new_candidates)
                profile.append((f, gap))
        if profile:
            best = min(x[1] for x in profile)
            acceptable = [f for f, gap in profile if gap <= best+.15]
            timing_range = [min(acceptable), max(acceptable)]
        else:
            timing_range = [max(0, frame-3), min(n, frame+3)]
        transitions.append({"frame": frame, "from": a["state"], "to": b["state"],
                            "handoff_compatible_frame_range": timing_range,
                            "confidence": round(min(a["confidence"], b["confidence"]), 3),
                            "handoff_velocity_profile_mps": [{"frame": f, "mismatch": round(gap, 5)} for f, gap in profile]})
    return {"method": "support-prototype-v1", "fps": fps, "sample_count": n+1,
            "interval_convention": "frame f describes sample f -> f+1; final sample has no outgoing interval",
            "capabilities": capabilities, "support_track": track, "transitions": transitions,
            "direction_reversals": sorted(reversals, key=lambda x: (x["frame"], x["side"])),
            "terminal_sample_frame": n, "loop_seam_evaluated": False,
            "config": asdict(config), "path_cost": total_cost,
            "confidence_meaning": "uncalibrated evidence score, not load fraction or correctness probability",
            "limitations": ["No force/pressure truth; inferred support is not verified weight transfer",
                            "Root yaw must be retained or supplied; missing yaw is not reconstructed",
                            "No fixed-floor or lowest-foot assumption; stairs not yet validated",
                            "No seam wrapping; endpoint transitions can lie outside the observation window"],
            "debug": {"intervals": interval_rows, "features": debug_features}}


