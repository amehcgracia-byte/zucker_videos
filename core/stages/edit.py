"""Beat-aligned edit decision generation."""

from __future__ import annotations

import bisect
import json
import logging
import math
import random
import hashlib
import re
from pathlib import Path
from typing import Any

from core.music_direction import VERSION as MUSIC_DIRECTION_VERSION, direction_at, energy_timeline
from core.fixed_camera_moves import CATALOG, ZOOM_MOVES, HORIZONTAL_MOVES, VERTICAL_MOVES, FIXED_MOTION_VERSION, fixed_camera_motion
from core.camera_moves import load_camera_moves, recorded_move_covering, recorded_shot_for_segment
from core.messages import t
from core.operator_avoidance import OPERATOR_AVOIDANCE_VERSION, avoidance_for_segment, load_cached_operator_presence
from core.reel_framing import REEL_FRAMING_VERSION, subject_box_for_window, targeted_subject_box
from core.non_music import NON_MUSIC_VERSION, analyze_non_music_sources
from core import fillers as filler_library
from core import scene_tags
from core.project import Project
from core.spherical_view import effective_fov, effective_pitch, effective_projection_control, effective_roll, normalize_projection_preset
from core.shot_quality import DIRECTOR_SCORE_THRESHOLD, SHOT_QUALITY_VERSION, analyze_handheld_director_quality, director_quality_for_segment
from core.stages.base import ProgressCallback, ProgressDetail, Stage, artifact_path, stable_fingerprint, write_artifact_json
from core.stages.cut import _clip_master_ranges, load_coverage
from core import stage_sequence_a10
from core import geometry_a10


LOGGER = logging.getLogger(__name__)

MIN_SEGMENT_SEC = 2.0
MAX_SEGMENT_SEC = 7.0
MAX_BARS_PER_SEGMENT = 2
EDIT_FPS = 30.0
DEFAULT_CAMERA_ROLE_WEIGHTS = {"360": 50.0, "handheld": 30.0, "fixed_rear": 20.0}
SPHERICAL_PAN_SEC = 0.45  # legacy plan field; sweep timing is angular-speed based
SPHERICAL_MOTION_PLAN_VERSION = 17
# Reel has its own pacing contract.  Keep this independent from the
# YouTube/360 segment limits so a Reel change cannot invalidate or alter their
# edit cadence accidentally.
# Reel pacing is intentionally independent from the long-form edit cadence.
# The slot count is also source-aware: a project with more usable sources must
# get more visual decisions, while still allowing very short slots when the
# user asks for a short Reel containing many sources.
REEL_MIN_CUT_SEC = 0.5
REEL_MAX_CUT_SEC = 2.0
REEL_DEFAULT_CUT_TARGET_SEC = 1.75
REEL_DEFAULT_CUTS_PER_SOURCE = 1.0
REEL_SINGLE_SOURCE_MIX_INTERVAL_SEC = 5.0
REEL_PLAN_VERSION = 11  # A12.2: typed still shots; v8: subject rotation, never the same person in consecutive shots (v7: avoid unreadable stretches)
MOTION_CATALOG = CATALOG
MOTION_WEIGHTS = {name: 1.0 for name in MOTION_CATALOG}
# The previous 1.32x fast setting was too abrupt.  Normal is now the fastest
# authored speed, and a new very-slow option keeps close-ups composed.
MOTION_SPEEDS = (("very_slow", 0.50), ("slow", 0.72), ("fast", 1.0))
IPHONE_CROP_TOP_LIMIT = 0.80
YOUTUBE_CAMERA_SELECTION_VERSION = 27  # prefer usable smiling moments without overriding coverage and camera balance
# Legacy diagnostic threshold retained in project settings/manifests. The
# production policy now stops close-up filler as soon as one alternative
# physical camera covers the same synced window.
DEFAULT_FIXED_CAMERA_ZOOM_COVERAGE_THRESHOLD = 2
# A fixed camera is a gap filler only when it is the sole usable source for
# the interval.  With any alternative available its movement is deliberately
# tiny: the full frame is the editorial baseline, not a 3x crop.
FIXED_CAMERA_GENTLE_ZOOM_FRACTION = 0.15
FIXED_CAMERA_GENTLE_ZOOM_MIN = 1.10
FIXED_CAMERA_GENTLE_ZOOM_MAX = 1.20
# Automatic fixed-camera framing must stay recognisable: the wide source is a
# safety camera, not a licence to manufacture a 3x close-up of a corner. These
# bounds are also mirrored by the renderer as a last line of defence for stale
# plans.
FIXED_CAMERA_SAFE_ZOOM_MIN = 1.04
FIXED_CAMERA_SAFE_ZOOM_MAX = 1.38
FIXED_CAMERA_SAFE_TARGET_X = (0.25, 0.75)
FIXED_CAMERA_SAFE_TARGET_Y = (0.35, 0.65)
MAX_CONSECUTIVE_CAMERA_SEGMENTS = 2
# Retained as a versioned emergency switch for diagnostics; normal builds use
# the shared gentle hold/sweep motion below.
FORCE_STATIC_360_ISOLATION = False
SPHERICAL_SWEEP_SPEED_DEG_PER_SEC = 5.0
SPHERICAL_MIN_SWEEP_SPEED_DEG_PER_SEC = 3.0
SPHERICAL_MAX_SWEEP_SPEED_DEG_PER_SEC = 8.0
# Automatic 360 motion budget, expressed as a fraction of the shot's visible
# field (h_fov) rather than in absolute degrees -- see
# _spherical_motion_profile for why absolute degrees was the bug. The target
# is motion a viewer barely registers as movement but which keeps the shot
# alive: a few percent of frame width across the WHOLE segment.
SPHERICAL_PRIMARY_DRIFT_FRACTION = (0.01, 0.03)
# Hard ceiling enforced at render time, in fraction of h_fov per second. Any
# automatic motion (drift, tiny-planet spin, inter-shot reframe) is clamped
# to this, so a short segment can never turn a whole-segment drift budget
# into a fast pan. Guarded by a regression test.
SPHERICAL_MAX_MOTION_FRACTION_PER_SEC = 0.06
# Planet is a special effect, not the default visual language of a normal
# 360 edit. Keep its optional rotation at a deliberately gentle absolute rate.
PLANET_SPIN_DEG_PER_SEC = 5.0
SPHERICAL_HOLD_MOTION_RATES_DEG_PER_SEC = (-0.8, 0.0, 0.6, 1.0, -0.5, 0.8)
SPHERICAL_MIN_LANDMARK_HOLD_SEC = 6.0
SPHERICAL_TARGET_LANDMARK_HOLD_SEC = 8.0
SPHERICAL_MAX_LANDMARK_HOLD_SEC = 12.0
SPHERICAL_DEFAULT_FOV = 95.0
SPHERICAL_WIDE_FOV = 120.0
SPHERICAL_AUDIENCE_STAGE_FOV = 125.0
SPHERICAL_NORMAL_FOV_MIN = 82.0
SPHERICAL_NORMAL_FOV_MAX = 165.0
SPHERICAL_SHOT_ORDER = ("full_stage", "singer", "drummer", "pianist", "left", "right", "audience", "audience_stage_wide", "planet")
SPHERICAL_LANDMARKS = {
    "singer": ("singer_yaw", "Singer", SPHERICAL_DEFAULT_FOV),
    "drummer": ("drummer_yaw", "Drums", SPHERICAL_DEFAULT_FOV),
    "pianist": ("pianist_yaw", "Piano", SPHERICAL_DEFAULT_FOV),
    "left": ("left_yaw", "Stage left", SPHERICAL_DEFAULT_FOV),
    "right": ("right_yaw", "Stage right", SPHERICAL_DEFAULT_FOV),
    "audience": ("audience_yaw", "Publico", SPHERICAL_DEFAULT_FOV),
    "full_stage": ("full_stage_yaw", "Full stage", SPHERICAL_WIDE_FOV),
    "audience_stage_wide": ("audience_stage_wide_yaw", "Audience and stage", SPHERICAL_AUDIENCE_STAGE_FOV),
    "planet": ("planet_yaw", "Planeta", 150.0),
}
EDIT_PLAN_ALGORITHM_VERSION = 33
# Editorial targets for the measured 360 landmarks.  The remaining 20% is
# assigned to every other available landmark in equal relative shares.
DEFAULT_SPHERICAL_TARGET_WEIGHTS = {
    # Keep every authored stage landmark in rotation, with a small singer
    # preference. Audience-only views are never automatic editorial targets.
    "singer": 0.24,
    "full_stage": 0.16,
    "drummer": 0.16,
    "left": 0.16,
    "right": 0.16,
    "audience_stage_wide": 0.12,
}


class EditStage(Stage):
    """Build wizard edit decisions from coverage.

    YouTube uses a first-pass real multicam plan with beat-aligned cuts.
    Instagram, TikTok, and 360 still use the simple cut-stage segment until the
    short-form creative logic is implemented.
    """

    name = "edit"
    dependencies = ["cut"]

    def inputs_fingerprint(self, project: Project) -> str:
        """Fingerprint cut output and edit settings."""
        coverage_payload: dict[str, Any] | None = None
        try:
            coverage_payload = load_coverage(project)
        except (FileNotFoundError, json.JSONDecodeError):
            pass
        platform = str(
            (coverage_payload or {}).get("platform")
            or project.data.get("settings", {}).get("wizard", {}).get("platform")
            or "youtube"
        ).lower()
        return stable_fingerprint(
            {
                # Follow coverage.json itself so Edit cannot reuse a plan
                # built from a previous sync/cut pass.
                "cut": coverage_payload,
                "settings": project.data["settings"].get(self.name, {}),
                # A rerun is intentionally a new creative pass.  The seed is
                # stored by the wizard and must invalidate edit_plan.json;
                # otherwise the engine can truthfully report a cache hit while
                # returning the previous camera sequence.
                "music_direction_version": MUSIC_DIRECTION_VERSION,
                "instrument_highlights": project.data.get("settings", {}).get("wizard", {}).get("instrument_highlights", False),
                "variation_seed": (
                    project.data.get("settings", {}).get("wizard", {}).get("variation_seed")
                    or project.data.get("settings", {}).get("edit", {}).get("variation_seed")
                    or ""
                ),
                "spherical_landmarks": project.data["settings"].get("spherical_landmarks", {}),
                "spherical_landmarks_by_source": project.data["settings"].get("spherical_landmarks_by_source", {}),
                "camera_moves": _camera_moves_fingerprint(project),
                "shot_quality_version": SHOT_QUALITY_VERSION,
                "director_score_threshold": DIRECTOR_SCORE_THRESHOLD,
                "operator_avoidance_version": OPERATOR_AVOIDANCE_VERSION,
                # Mode-specific recipes must not invalidate unrelated edit
                # plans.  A Reel pacing change is not a YouTube camera-choice
                # change, and a 360 spherical recipe change is not a Reel one.
                "mode_algorithm_versions": {
                    "reel": {
                        "plan": REEL_PLAN_VERSION,
                        "framing": REEL_FRAMING_VERSION,
                    } if platform == "reel" else None,
                    "fixed_motion_library": FIXED_MOTION_VERSION,
                    "youtube": YOUTUBE_CAMERA_SELECTION_VERSION if platform == "youtube" else None,
                    "360": SPHERICAL_MOTION_PLAN_VERSION if platform == "360" else None,
                },
                "non_music_version": NON_MUSIC_VERSION,
                # Filler choice depends on the tagger as well as on settings.
                "filler_version": filler_library.FILLER_VERSION,
                "scene_tags": [scene_tags.SCENE_TAGS_VERSION, scene_tags.prompts_fingerprint(), scene_tags.available()]
                if filler_library.filler_paths(project) - filler_library.cutaway_paths(project) else None,
                "algorithm_version": EDIT_PLAN_ALGORITHM_VERSION,
            }
        )

    def outputs(self, project: Project) -> dict[str, str]:
        """Return edit decision artifacts."""
        return {
            "edit_plan": str(artifact_path(project, "edit_plan.json")),
            "beats": str(artifact_path(project, "beats.json")),
        }

    def run(self, project: Project, progress_callback: ProgressCallback) -> dict[str, Any]:
        """Write the edit plan consumed by export."""
        progress_callback(10, t("analyzing_rhythm"))
        coverage = _with_camera_roles(load_coverage(project), project.data.get("settings", {}).get(self.name, {}))
        platform = str(coverage.get("platform") or "youtube")
        # 360 direction is fixed automatic configuration. Director takes are
        # no longer part of the product and must never affect a new plan.
        recorded_moves: list[dict[str, Any]] = []
        # Reel reuses the exact same real multicam logic as YouTube (bar-aligned
        # cuts, camera weights, operator avoidance, motion on static shots) --
        # only the window (narrowed to a short energetic highlight by cut.py)
        # and the render target size/framing differ.
        real_multicam = platform == "youtube"
        if real_multicam:
            coverage = _with_director_quality(project, coverage, progress_callback)
        if platform == "reel":
            progress_callback(40, "Scoring Reel source shots (cached when available)")
            coverage = {**coverage, "sources": analyze_handheld_director_quality(
                project, coverage.get("sources") or [],
                lambda fraction, detail: progress_callback(40 + int(14 * fraction), f"Scoring Reel source shots {detail}"))}
            beats = _load_or_analyze_beats(project, coverage, progress_callback)
            progress_callback(55, t("choosing_cameras"))
            plan = _reel_promo_plan(coverage, beats, project.data.get("settings", {}), shot_ready=getattr(self, "shot_ready", None),
                                    progress_callback=progress_callback)
        elif not real_multicam:
            plan = _simple_plan(coverage, project.data.get("settings", {}), recorded_moves=recorded_moves)
            beats = {"stage": self.name, "platform": platform, "beats_sec": [], "bars_sec": [], "sections_sec": [], "tempo": None, "placeholder_short_form": platform != "360"}
        else:
            if project.data.get('settings', {}).get('edit', {}).get('performer_rotation'):
                from core.stage_performers import detect
                configured = project.data['settings']['edit'].get('performers_by_source') or {}
                for source in coverage.get('sources') or []:
                    if _source_role(source) != 'fixed_rear':
                        continue
                    def checkpoint(sample):
                        progress_callback(46 + sample, 'Finding musicians in the fixed camera')
                    people = (project.data['settings']['edit'].get('performer_regions') or {}).get(str(source.get('source_path') or source.get('path'))) or detect(project, source, coverage.get('window') or {}, checkpoint)
                    roles = configured.get(str(source.get('source_path') or source.get('path'))) or {}
                    source['stage_performers'] = [{**p, 'role': roles.get(p['id'], 'unknown')} for p in people]
            beats = _load_or_analyze_beats(project, coverage, progress_callback)
            progress_callback(55, t("choosing_cameras"))
            events = beats.get("instrument_highlights") or []
            filler_bank = None
            if filler_library.filler_paths(project):
                progress_callback(52, "Analysing filler footage")
                filler_bank = filler_library.build_filler_bank(project, coverage.get("sources") or [])
            coverage = {**coverage, "musical_highlights": beats.get("musical_highlights") or [], "instrument_highlights": events, "singing_segments": [event for event in events if event.get("instrument") == "singer"]}
            plan = _youtube_multicam_plan(coverage, beats, project.data.get("settings", {}), recorded_moves=recorded_moves, progress_callback=progress_callback, shot_ready=getattr(self, "shot_ready", None), filler_bank=filler_bank)
        write_artifact_json(artifact_path(project, "beats.json"), beats)
        plan["edit_plan_algorithm_version"] = EDIT_PLAN_ALGORITHM_VERSION
        if plan.get("platform") == "reel":
            validate_plan_camera_source_consistency(plan, sources=registered_video_sources(project))
        else:
            validate_plan_camera_source_consistency(plan)
        plan["review_omitted_photos"] = []
        write_artifact_json(artifact_path(project, "edit_plan.json"), plan)
        progress_callback(100, t("edit_plan_ready"))
        return self.outputs(project)


def load_edit_plan(project: Project) -> dict[str, Any]:
    """Load edit_plan.json."""
    with artifact_path(project, "edit_plan.json").open("r", encoding="utf-8") as fh:
        plan = json.load(fh)
    sources = registered_video_sources(project) if plan.get("platform") == "reel" else None
    recover_legacy_reel_identities(plan, sources or [])
    if sources is not None:
        validate_plan_camera_source_consistency(plan, sources=sources)
    else:
        validate_plan_camera_source_consistency(plan)
    return plan


def _load_or_analyze_beats(project: Project, coverage: dict[str, Any], progress_callback: ProgressCallback) -> dict[str, Any]:
    path = artifact_path(project, "beats.json")
    if path.exists():
        with path.open("r", encoding="utf-8") as fh:
            cached = json.load(fh)
        if cached.get("fingerprint") == _beat_fingerprint(project, coverage):
            progress_callback(45, t("rhythm_cached"))
            return cached
    master = project.data.get("inputs", {}).get("master")
    audio_path = str((master or {}).get("path") or "")
    if not audio_path:
        videos = project.data.get("inputs", {}).get("videos") or []
        if coverage.get("platform") == "reel" and len(videos) == 1:
            source = videos[0]
            if (source.get("probe") or {}).get("audio_codec"):
                audio_path = str(source.get("path") or "")
    if not audio_path:
        raise ValueError(t("missing_master_for_edit"))
    window = coverage.get("window") or {}
    start = float(window.get("start_sec") or 0.0)
    duration = max(1.0, float(window.get("duration_sec") or 1.0))
    loop_candidate = None
    scan_duration = duration
    if coverage.get("platform") == "reel" and project.data.get("settings", {}).get("wizard", {}).get("smart_loop", True):
        scan_duration = min(float(window.get("loop_available_end_sec") or start+duration)-start,
                            180.)
        scan_duration = max(duration,scan_duration)
    try:
        import librosa

        y, sr = librosa.load(audio_path, sr=22050, mono=True, offset=start, duration=scan_duration)
        tempo, beat_frames = librosa.beat.beat_track(y=y, sr=sr, units="frames")
        local_beats = [float(value) for value in librosa.frames_to_time(beat_frames, sr=sr)]
        beat_times = [round(start + value, 3) for value in local_beats]
        section_times = [round(start + value, 3) for value in estimate_section_changes(y, sr, local_beats)]
        tempo_value = float(tempo[0] if hasattr(tempo, "__len__") else tempo)
        if coverage.get("platform") == "reel" and tempo_value>0 and project.data.get("settings", {}).get("wizard", {}).get("smart_loop", True):
            from core.smart_loop import musical_candidate
            loop_candidate = musical_candidate(y, sr, start, duration, local_beats)

    except Exception:
        beat_times = _fallback_beats(start, duration)
        section_times = []
        tempo_value = None
    if len(beat_times) < 2:
        beat_times = _fallback_beats(start, duration)
    bars = estimate_bar_starts(beat_times, start, duration)
    energy_by_bar = _bar_energy_profile(y, sr, bars, start) if "y" in locals() and "sr" in locals() else []
    from core.highlights import analyze_samples, analyze_instruments
    musical_highlights = analyze_samples(y, sr, start) if "y" in locals() else []
    instrument_highlights = []
    if project.data.get("settings", {}).get("wizard", {}).get("instrument_highlights"):
        from server.inbox import app_home
        instrument_highlights = analyze_instruments(audio_path, project.cache_dir / "instrument-highlights.json", app_home() / "Cache" / "Models" / "Demucs", start, duration,
            lambda value, detail: progress_callback(30 + int(value * .15), ProgressDetail(detail, task_id="instrument-highlights", label="Vocal and instrumental highlights", percent=value)))
    progress_callback(45, t("rhythm_ready"))
    return {
        "stage": "edit",
        "platform": coverage.get("platform") or "youtube",
        "fingerprint": _beat_fingerprint(project, coverage),
        "window_start_sec": start,
        "window_duration_sec": duration,
        "tempo": tempo_value,
        **({"loop_candidate":loop_candidate} if coverage.get("platform")=="reel" else {}),
        "beats_sec": beat_times,
        "bars_sec": bars,
        "sections_sec": section_times,
        "energy_by_bar": energy_by_bar,
        "musical_highlights": musical_highlights,
        "instrument_highlights": instrument_highlights,
    }



def _bar_energy_profile(y: Any, sr: int, bars: list[float], start: float) -> list[float]:
    """Return normalized RMS energy for each authored bar."""
    try:
        values: list[float] = []
        for left, right in zip(bars, bars[1:]):
            begin = max(0, int((float(left) - start) * sr))
            end = min(len(y), int((float(right) - start) * sr))
            chunk = y[begin:end]
            if len(chunk) == 0:
                values.append(0.0)
            else:
                import numpy as np
                values.append(float(np.sqrt(np.mean(np.asarray(chunk, dtype=np.float64) ** 2))))
        if not values:
            return []
        low, high = min(values), max(values)
        if high - low < 1e-9:
            return [0.5] * len(values)
        return [round(max(0.0, min(1.0, (value - low) / (high - low))), 4) for value in values]
    except Exception:
        return []


def _detect_singing_segments(project: Project, coverage: dict[str, Any]) -> list[dict[str, Any]]:
    """Only separated vocal evidence is labelled as singing."""
    return [event for event in coverage.get("instrument_highlights", []) if event.get("instrument") == "singer"]


def _beat_fingerprint(project: Project, coverage: dict[str, Any]) -> str:
    inputs = project.data.get("inputs", {})
    master = inputs.get("master")
    audio = master
    if not audio and coverage.get("platform") == "reel" and len(inputs.get("videos") or []) == 1:
        source = inputs["videos"][0]
        if (source.get("probe") or {}).get("audio_codec"):
            audio = {"path": source.get("path"), "probe": source.get("probe")}
    return stable_fingerprint({"version": 5, "audio": audio, "window": coverage.get("window"), "instrument_highlights": project.data.get("settings", {}).get("wizard", {}).get("instrument_highlights", False)})


def _camera_moves_fingerprint(project: Project) -> str:
    path = project.artifacts_dir / "camera_moves"
    if not path.exists():
        return ""
    entries = []
    for item in sorted(path.glob("*.json")):
        try:
            stat = item.stat()
        except OSError:
            continue
        entries.append({"name": item.name, "size": stat.st_size, "mtime": stat.st_mtime})
    return stable_fingerprint(entries)


def _fallback_beats(start: float, duration: float) -> list[float]:
    step = 0.5
    count = int(duration / step) + 1
    return [round(start + index * step, 3) for index in range(count + 1)]


def _with_director_quality(project: Project, coverage: dict[str, Any], progress_callback: ProgressCallback) -> dict[str, Any]:
    sources = coverage.get("sources") or []
    if not sources:
        return coverage
    progress_callback(45, "Finding usable shots and smiles")
    scored = analyze_handheld_director_quality(
        project, sources, lambda fraction, detail: progress_callback(45 + int(5 * fraction), f"Finding usable shots and smiles {detail}"))
    scored = analyze_non_music_sources(project, scored)
    return {**coverage, "sources": scored}


def _reel_quality_start(source, duration, used, fallback, blocked=()):
    """Choose a complete source window; avoid reusing the same highlight.

    ``blocked`` spans (unreadable stretches) exclude any window that would
    decode through them, including the reference frames just before it.
    """
    limit = max(0.0, float(source.get("duration_sec") or duration) - duration)
    windows = (source.get("director_quality") or {}).get("windows") or []
    candidates = sorted({min(limit, max(0.0, float(w.get("clip_start_sec") or 0))) for w in windows})
    candidates = [start for start in candidates if not _overlaps_blocked(start, duration, blocked)]
    if not candidates:
        return min(limit, fallback)
    offset = float(source.get("offset_sec") or 0)
    def rank(start):
        # Unknown/unmeasured tails must not receive the default perfect score.
        measured = sum(max(0.0, min(start+duration, float(w.get("clip_end_sec") or 0)) - max(start, float(w.get("clip_start_sec") or 0))) for w in windows)
        quality = director_quality_for_segment(source, start+offset, start+duration+offset)
        overlap = max([0.0] + [max(0.0, min(start+duration, end)-max(start, begin))/duration for begin,end in used])
        return (measured >= duration * .95, float(quality["score"]) - .65*overlap, -abs(start-fallback))
    return max(candidates, key=rank)


def _overlaps_blocked(start: float, duration: float, blocked) -> bool:
    from core.media_integrity import REFERENCE_PREROLL_SEC
    return any(start - REFERENCE_PREROLL_SEC < end and start + duration > begin for begin, end in blocked)


def _readable_reel_start(source: dict[str, Any], duration: float, used: list, start: float,
                         blocked: list, attempts: int = 8) -> tuple[float, bool]:
    """Move a Reel shot off unreadable (zero-filled) stretches of its file.

    Returns the start and whether damage was found. A shot inside damage
    cannot be decoded: its review photo and its export segment would fail.
    """
    from core.media_integrity import damaged_spans
    path = str(source.get("source_path") or source.get("path") or "")
    limit = max(0.0, float(source.get("duration_sec") or duration) - duration)
    found = False
    for _ in range(attempts):
        spans = damaged_spans(path, start, start + duration)
        if not spans:
            return start, found
        found = True
        # Block from the first damaged frame through the next second: damage
        # comes in runs and the check above only reads this window.
        blocked.extend((begin, end + 1.0) for begin, end in spans)
        candidate = _reel_quality_start(source, duration, used, start, blocked)
        if _overlaps_blocked(candidate, duration, blocked):
            candidate = next((step / 2.0 for step in range(int(limit * 2) + 1)
                              if not _overlaps_blocked(step / 2.0, duration, blocked)), None)
        if candidate is None:
            return start, found
        start = candidate
    return start, found


def _with_camera_roles(coverage: dict[str, Any], edit_settings: dict[str, Any]) -> dict[str, Any]:
    """Apply camera roles the person declared (tripod = fixed_rear, handheld).

    Filenames cannot tell a phone on a tripod from a handheld camera; the
    declared role decides which cameras get steadiness scoring and motion."""
    if not isinstance(edit_settings, dict):
        return coverage
    # Montara saves generic camera types (fixed / moving / 360); older callers save roles.
    roles = {path: {"fixed": "fixed_rear", "moving": "handheld"}[kind]
             for path, kind in (edit_settings.get("camera_types") or {}).items() if kind in {"fixed", "moving"}}
    roles.update({path: role for path, role in (edit_settings.get("camera_roles") or {}).items()
                  if role in {"fixed_rear", "handheld"} and path not in roles})
    if not roles:
        return coverage
    sources = []
    for source in coverage.get("sources") or []:
        source = dict(source)
        if _source_role(source) != "360":
            for identity in (str(source.get("source_path") or ""), str(source.get("path") or ""), str(source.get("filename") or "")):
                role = roles.get(identity)
                if role in {"fixed_rear", "handheld"}:
                    source["camera_role"] = role
                    break
        sources.append(source)
    return {**coverage, "sources": sources}


def _with_camera_subjects(sources: list[dict[str, Any]], assignments: dict[str, str]) -> list[dict[str, Any]]:
    """Attach the person's camera subject assignments (keyed by path or camera id)."""
    result = []
    for source in sources:
        source = dict(source)
        for identity in (_camera_id(source), str(source.get("source_path") or ""),
                         str(source.get("path") or ""), str(source.get("filename") or "")):
            if identity in assignments:
                source["camera_subject"] = assignments[identity]
                break
        result.append(source)
    return result


def _reel_identity(source: dict[str, Any], shot: dict[str, Any] | None = None) -> str:
    """Who a Reel shot shows. Named performers keep one identity across all
    cameras and 360 views; wide shots share "general"; a clip without any
    subject information is its own identity (its source)."""
    subject = _editorial_subject(source, shot)
    if subject:
        return subject
    raw = str((shot or {}).get("subject") or (shot or {}).get("type") or source.get("camera_subject") or "").strip().lower()
    if raw in {"general", "full_stage", "audience_stage_wide", "planet", "recorded_move"}:
        return "general"
    return f"source:{_source_id(source)}"


def _reel_still(source: dict[str, Any]) -> bool:
    """A verified still image is a visual source, not a timed video."""
    return source.get("media_kind") == "photo"


def _reel_shot_options(sources: list[dict[str, Any]], spherical_shots: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Every distinct shot the Reel can cut to: one per flat camera, one per enabled 360 view."""
    options = []
    for order, source in enumerate(sources):
        if not _reel_still(source) and _source_role(source) == "360" and spherical_shots:
            for shot in spherical_shots:
                options.append({"source": source, "shot": shot, "order": order,
                                "identity": _reel_identity(source, shot), "key": f"{_source_id(source)}|{shot.get('type')}"})
        else:
            options.append({"source": source, "shot": None, "order": order,
                            "identity": _reel_identity(source), "key": _source_id(source)})
    return options


class _ReelSubjectRotation:
    """Deterministic shot picker for the unsynchronised Reel.

    1. every source is used once before any source repeats (keeps the old
       guarantee that each dropped camera contributes);
    2. the same identity never appears in two consecutive shots while any
       other identity is available;
    3. otherwise the identity with the least screen time goes next, so the
       whole band shares the Reel evenly; between equals, a different
       source than the previous shot wins.
    """

    def __init__(self, options: list[dict[str, Any]], variation_seed: str = "") -> None:
        self.options = options
        self.variation_seed = str(variation_seed or "")
        self.identity_seconds: dict[str, float] = {}
        self.source_uses: dict[str, int] = {}
        self.option_uses: dict[str, int] = {}
        self.previous: dict[str, Any] | None = None
        self.forced_repeats = 0

    def next(self, duration: float, quality=None) -> dict[str, Any]:
        previous = self.previous
        def repeats(option) -> bool:
            # A named person never twice in a row. Wide shots ("general") may
            # follow each other only from a different camera or 360 view.
            if previous is None or option["identity"] != previous["identity"]:
                return False
            return option["identity"] != "general" or option["key"] == previous["key"]
        pool = [o for o in self.options if not repeats(o)]
        if not pool:
            pool = self.options
            self.forced_repeats += 1
        previous_source = _source_id(previous["source"]) if previous else None
        # In a mixed Reel, the existing rotation must not starve stills
        # (or unscored video sources) merely because other clips have scores.
        if any(_reel_still(o["source"]) for o in self.options):
            unused = [o for o in pool if not self.source_uses.get(_source_id(o["source"]))]
            if unused:
                pool = unused

        def usable_seconds(option):
            source = option["source"]
            windows = (source.get("director_quality") or {}).get("windows") or []
            if not windows:
                return max(1.0, float(source.get("duration_sec") or duration))
            intervals = []
            for w in windows:
                signals = w.get("signals") or {}
                if signals:
                    from core.shot_quality import score_director_window
                    score, reasons = score_director_window(signals)
                else:
                    score = float(w.get("score") or 0)
                    reasons = w.get("reasons") or []
                if score >= .46 and not reasons:
                    a = float(w.get("clip_start_sec") or 0)
                    b = float(w.get("clip_end_sec") or a)
                    if b > a:
                        intervals.append((a, b))
            merged = []
            for a, b in sorted(intervals):
                if merged and a <= merged[-1][1]:
                    merged[-1][1] = max(merged[-1][1], b)
                else:
                    merged.append([a, b])
            return max(1.0, sum(b-a for a,b in merged))

        def rank(option):
            source_id = _source_id(option["source"])
            return (round(self.identity_seconds.get(option["identity"], 0.0), 6),
                    round(self.source_uses.get(source_id, 0) / usable_seconds(option), 6),
                    source_id == previous_source,
                    -round(quality_by_key.get(option["key"], 0.0), 4),
                    self.option_uses.get(option["key"], 0),
                    self.source_uses.get(source_id, 0),
                    hashlib.sha256((self.variation_seed + ":" + option["key"]).encode()).hexdigest() if self.variation_seed else str(option["order"]))
        quality_by_key = {}
        if quality:
            measured = [(quality(o), o) for o in pool]
            quality_by_key = {o["key"]: (q if q is not None else 0.0) for q, o in measured}
            good = [(q, o) for q, o in measured if q is not None and q >= .46]
            if good:
                pool = [o for q, o in measured if (q is not None and q >= .46) or _reel_still(o["source"])]

        chosen = min(pool, key=rank)
        source_id = _source_id(chosen["source"])
        self.identity_seconds[chosen["identity"]] = self.identity_seconds.get(chosen["identity"], 0.0) + duration
        self.source_uses[source_id] = self.source_uses.get(source_id, 0) + 1
        self.option_uses[chosen["key"]] = self.option_uses.get(chosen["key"], 0) + 1
        self.previous = chosen
        return chosen

    def seconds_by_identity(self) -> dict[str, float]:
        return {key: round(value, 3) for key, value in sorted(self.identity_seconds.items())}


def _reel_promo_plan(
    coverage: dict[str, Any],
    beats: dict[str, Any],
    settings: dict[str, Any] | None = None,
    shot_ready=None,
    progress_callback: ProgressCallback | None = None,
) -> dict[str, Any]:
    """Plan once, check every chosen window for damage in parallel, then plan
    again with those results cached. The plan is deterministic, so the second
    pass only differs (and only re-checks) where a window was unreadable.
    Checking 74 windows one by one on a USB disk took ~90 s; in parallel the
    whole Reel plan stays well under half a minute."""
    draft = _reel_promo_plan_pass(coverage, beats, settings, None, check_damage=False)
    _prefetch_damage_checks(draft.get("segments") or [], progress_callback)
    return _reel_promo_plan_pass(coverage, beats, settings, shot_ready, check_damage=True)


def _prefetch_damage_checks(segments: list[dict[str, Any]], progress_callback: ProgressCallback | None = None,
                            workers: int = 4) -> None:
    from concurrent.futures import ThreadPoolExecutor, as_completed
    from core.media_integrity import damaged_spans
    windows = sorted({(str(segment.get("source_path") or segment.get("clip_path") or ""),
                       float(segment.get("clip_start_sec") or 0.0),
                       float(segment.get("clip_start_sec") or 0.0) + float(segment.get("duration_sec") or 0.0))
                      for segment in segments if not segment.get("spherical_shot") and not _reel_still(segment)})
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="reel-integrity") as pool:
        futures = [pool.submit(damaged_spans, *window) for window in windows]
        try:
            for done, future in enumerate(as_completed(futures), 1):
                future.result()
                if progress_callback and (done % 10 == 0 or done == len(futures)):
                    progress_callback(55 + int(5 * done / max(1, len(futures))),
                                      f"Checking shots for damaged frames {done}/{len(futures)}")
        except BaseException:
            for future in futures:
                future.cancel()
            raise


def _reel_promo_plan_pass(
    coverage: dict[str, Any],
    beats: dict[str, Any],
    settings: dict[str, Any] | None,
    shot_ready,
    *,
    check_damage: bool,
) -> dict[str, Any]:
    """Build an unsynchronised, beat-cut promo plan.

    The master timeline is used only for the music bed. Each video segment is
    selected independently from the available camera material, so a source's
    clip time is deliberately unrelated to ``master_start_sec``.
    """
    settings = settings or {}
    wizard = settings.get("wizard") if isinstance(settings.get("wizard"), dict) else settings
    window = coverage.get("window") or {}
    start = float(window.get("start_sec") or 0.0)
    requested = max(20.0, min(60.0, float(wizard.get("reel_duration_sec") or 30.0)))
    duration = min(requested, float(window.get("duration_sec") or requested))
    smart_loop = None
    if window.get("locked_loop") is True:
        duration = float(window["duration_sec"])
        smart_loop = {"start_sec": start, "end_sec": start+duration,
                      "duration_sec": duration, "method": "musical_context_v2",
                      "selection": "explicit"}
    elif wizard.get("smart_loop", True):
        from core.smart_loop import select_loop_window
        smart_loop = beats.get("loop_candidate") if "loop_candidate" in beats else select_loop_window(start, duration, beats)
        if smart_loop:
            start = smart_loop["start_sec"]
            duration = smart_loop["duration_sec"]
    end = start + duration
    sources = list(coverage.get("sources") or [])
    if not sources and coverage.get("segments"):
        sources = list(coverage["segments"])
    if not sources:
        raise ValueError("Reel has no usable video sources")

    # One video is a continuous Reel source, not a one-camera multicam edit.
    # Keep the take intact and align its source position with the selected
    # audio window. Aspect ratio is applied later by the export renderer.
    if len(sources) == 1 and coverage.get("single_source_reel") is True and not _reel_still(sources[0]):
        source = sources[0]
        source_duration = max(0.0, float(source.get("duration_sec") or 0.0))
        warnings = list(coverage.get("warnings") or [])
        clip_start = start if source_duration >= start + duration else 0.0
        if clip_start == 0.0 and start > 0.0:
            warnings.append(
                f"The video is shorter than the selected audio offset ({start:.1f}s); "
                "the video starts at 0s while the audio keeps the requested offset."
            )
        if source_duration > 0 and clip_start + duration > source_duration:
            if window.get("locked_loop"):
                raise ValueError("The video does not cover the selected musical phrase. Add footage or select a shorter phrase.")
            duration = max(0.1, source_duration - clip_start)
            warnings.append(
                f"The video covers only {duration:.1f}s of the requested Reel window; "
                "the export was trimmed to the available video duration."
            )
        # Mix is still one continuous cut: split only the renderer's work into
        # adjacent, treatment-only intervals so the framing can alternate
        # inside the cut. The source and audio timeline remain contiguous.
        interval_count = 1
        if str(wizard.get("reel_aspect") or "9:16") == "mix_vertical_horizontal":
            interval_count = max(3, math.ceil(duration / REEL_SINGLE_SOURCE_MIX_INTERVAL_SEC))
        interval_duration = duration / interval_count
        segments = []
        for index in range(interval_count):
            segment_duration = interval_duration if index < interval_count - 1 else duration - interval_duration * index
            segment = {
                "title": window.get("title") or t("full_video"),
                "clip_path": source.get("path") or source.get("clip_path"),
                "source_path": source.get("source_path") or source.get("path") or source.get("clip_path"),
                "clip_start_sec": round(clip_start + interval_duration * index, 6),
                "master_start_sec": round(start + interval_duration * index, 6),
                "duration_sec": round(segment_duration, 6),
                "clip_offset_sec": 0.0,
                "filename": source.get("filename") or Path(str(source.get("path") or "video")).name,
                "projection": source.get("projection"),
                "camera_id": _camera_id(source),
                "source_id": _source_id(source),
                "single_source_continuous": True,
                "single_source_continuous_group": "single-source-reel",
            }
            if source.get("musician_evidence"):
                from core.musician_evidence_a10 import push_identity_for_window
                segment["musician_evidence"] = push_identity_for_window(source["musician_evidence"],
                    segment["clip_start_sec"], segment["clip_start_sec"] + segment["duration_sec"])
            segments.append(segment)
        _assign_reel_mix_treatments(segments, [source], wizard)
        return {
            "stage": "edit",
            "platform": "reel",
            "reel_plan_version": REEL_PLAN_VERSION,
            "reel_duration_sec": round(duration, 6),
            "smart_loop": smart_loop if smart_loop and abs(duration-smart_loop["duration_sec"])<.001 else None,
            "master_window_start_sec": round(start, 6),
            "master_window_end_sec": round(start+duration, 6),
            "reel_aspect": str(wizard.get("reel_aspect") or "9:16"),
            "reel_mix_vertical_ratio": wizard.get("reel_mix_vertical_ratio", "auto"),
            "reel_text_overlays": list(wizard.get("reel_text_overlays") or []),
            "reel_image_overlays": list(wizard.get("reel_image_overlays") or []),
            "title": window.get("title") or t("full_video"),
            "real_edit_logic": "single-source Reel: continuous video aligned to the selected audio offset",
            "warnings": warnings,
            "excluded_clips": coverage.get("excluded_clips") or [],
            "clip_diagnostics": coverage.get("clip_diagnostics") or [],
            "camera_usage": _camera_usage(segments),
            "cut_count": 0,
            "segments": segments,
        }

    # Preserve ingest order.  Reel is deliberately unsynchronised and its
    # visual rhythm comes from cycling through every available Drop box
    # source, rather than allowing quality sorting to starve quieter cameras.
    sources = [source for source in sources if source.get("path") or source.get("source_path")]
    # Use evenly sized slots.  The target is configurable, and the source
    # relation is a hard lower bound so every usable source contributes at
    # least one cut.  This deliberately permits sub-second cuts when a short
    # Reel contains more sources than can fit at the normal pacing target.
    try:
        target_cut_sec = float(wizard.get("reel_cut_target_sec") or REEL_DEFAULT_CUT_TARGET_SEC)
    except (TypeError, ValueError):
        target_cut_sec = REEL_DEFAULT_CUT_TARGET_SEC
    target_cut_sec = max(REEL_MIN_CUT_SEC, min(REEL_MAX_CUT_SEC, target_cut_sec))
    try:
        cuts_per_source = float(wizard.get("reel_cuts_per_source") or REEL_DEFAULT_CUTS_PER_SOURCE)
    except (TypeError, ValueError):
        cuts_per_source = REEL_DEFAULT_CUTS_PER_SOURCE
    cuts_per_source = max(1.0, min(5.0, cuts_per_source))
    duration_slots = max(
        1,
        math.ceil((end - start) / target_cut_sec),
        math.ceil(len(sources) * cuts_per_source),
        len(sources),
    )
    if len(sources) == 1 and _reel_still(sources[0]):
        duration_slots = 1
    slot_duration = (end - start) / duration_slots
    boundaries = [start + slot_duration * index for index in range(duration_slots + 1)]
    # Snap internal boundaries to measured beats without changing the slot count.
    if beats.get("tempo"):
        measured = sorted({float(b) for b in beats.get("beats_sec", []) if start < float(b) < end})
        for i in range(1, duration_slots):
            target = boundaries[i]
            lower = boundaries[i - 1] + slot_duration * 0.5
            upper = boundaries[i + 1] - slot_duration * 0.5
            eligible = [b for b in measured if lower <= b <= upper and abs(b - target) <= slot_duration * 0.35]
            if eligible:
                boundaries[i] = min(eligible, key=lambda b: abs(b - target))


    landmarks = migrate_spherical_landmarks(settings.get("spherical_landmarks") or {})
    spherical_shots = _available_spherical_shots(landmarks, sweep_enabled=False)
    edit_settings = settings.get("edit") if isinstance(settings.get("edit"), dict) else {}
    sources = _with_camera_subjects(sources, edit_settings.get("camera_subjects") or {})
    shot_options = _reel_shot_options(sources, spherical_shots)
    rotation = _ReelSubjectRotation(shot_options, str(wizard.get("variation_seed") or ""))
    segments: list[dict[str, Any]] = []
    used_highlights = {}
    # Unreadable stretches found per source while placing shots.
    damaged_by_source: dict[str, list] = {}
    damaged_sources: set[str] = set()
    fixed_index = 0
    for index, (master_start, master_end) in enumerate(zip(boundaries, boundaries[1:])):
        seg_duration = max(0.1, master_end - master_start)
        # Every source gets a turn first; after that the person (subject) with
        # the least screen time is next, and the same person is never shown in
        # two consecutive shots, even from different cameras or 360 views.
        def candidate_quality(option):
            candidate = option["source"]
            if _reel_still(candidate):
                return None
            windows = (candidate.get("director_quality") or {}).get("windows") or []
            if not windows:
                return None
            identity = _source_id(candidate)
            pos = _reel_quality_start(candidate, seg_duration, used_highlights.get(identity, []), 0.0,
                                      damaged_by_source.get(identity, []))
            offset = float(candidate.get("offset_sec") or 0)
            q = director_quality_for_segment(candidate, pos + offset, pos + offset + seg_duration)
            visual_windows = [
                w.get("signals") or {}
                for w in windows
                if float(w.get("clip_start_sec") or 0) < pos + seg_duration
                and float(w.get("clip_end_sec") or 0) > pos
            ]
            if any(
                max(float(v.get("visual_logo", 0)),
                    float(v.get("visual_unwanted", 0))) >= .85
                and float(v.get("visual_performance", 0)) <= .10
                for v in visual_windows
            ):
                return 0.0
            if q.get("reasons") and any(r in q["reasons"] for r in ("exposure", "blur", "no face")):
                return 0.0
            return float(q["score"])
        option = rotation.next(seg_duration, candidate_quality)
        source = option["source"]
        source_duration = max(seg_duration, float(source.get("duration_sec") or seg_duration))
        # Deterministic spread over each source, independent of master time.
        clip_start = max(0.0, ((index * 1.37) % max(0.1, source_duration - seg_duration))) if source_duration > seg_duration else 0.0
        used = used_highlights.setdefault(_source_id(source), [])
        blocked = damaged_by_source.setdefault(_source_id(source), [])
        is_still = _reel_still(source)
        # A photo has one source frame; its hold duration belongs to this
        # existing Reel slot, not to the input file or a second scheduler.
        clip_start = 0.0 if is_still else _reel_quality_start(source, seg_duration, used, clip_start, blocked)
        damage_found = False
        if check_damage and not is_still:
            clip_start, damage_found = _readable_reel_start(source, seg_duration, used, clip_start, blocked)
        if damage_found:
            damaged_sources.add(str(source.get("filename") or Path(str(source.get("path") or "video")).name))
        used.append((clip_start, clip_start + seg_duration))
        segment = {
            "title": window.get("title") or t("full_video"),
            "clip_path": source.get("path") or source.get("clip_path"),
            "source_path": source.get("source_path") or source.get("path") or source.get("clip_path"),
            "clip_start_sec": round(clip_start, 6),
            "master_start_sec": round(master_start, 6),
            "duration_sec": round(seg_duration, 6),
            "clip_offset_sec": 0.0,
            "filename": source.get("filename") or Path(str(source.get("path") or "video")).name,
            "projection": source.get("projection"),
            "camera_id": _camera_id(source),
                "source_id": _source_id(source),
        }
        if is_still:
            segment["media_kind"] = "photo"
        if not is_still and source.get("musician_evidence"):
            from core.musician_evidence_a10 import push_identity_for_window
            segment["musician_evidence"] = push_identity_for_window(source["musician_evidence"],
                segment["clip_start_sec"], segment["clip_start_sec"] + segment["duration_sec"])
        role = _source_role(source)
        segment["editorial_subject"] = option["identity"]
        if is_still:
            # Framing/rendering uses the same Reel segment contract; no
            # camera tracking or audio sync is meaningful for a still.
            segment["reel_subject_center"] = {"x": .5, "y": .5}
            segment["motion_enabled"] = True
        elif role == "360":
            shot = dict(option["shot"]) if option.get("shot") else {
                "type": "promo_360", "label": "360 promo", "yaw": 0.0, "pitch": 0.0, "fov": 95.0, "weight": 1.0,
            }
            segment["spherical_shot"] = _spherical_motion_profile(shot, index, enabled=False, hold_motion="none")
        elif _flat_motion_camera(source) and bool(wizard.get("fixed_rear_motion", True)):
            reel_samples: dict[str, list[dict[str, Any]]] = {}
            target_x, target_y = _tracked_flat_target(source, clip_start, seg_duration, reel_samples)
            subject_box = _visible_fixed_subject_box(source, clip_start, seg_duration, reel_samples, (target_x, target_y))
            auto_movement = _default_shot_motion_enabled(
                stable_fingerprint({"window": window, "sources": [_source_id(item) for item in sources]}),
                index, _source_id(source))
            segment["motion"] = _ken_burns_motion(
                fixed_index,
                target_x,
                target_y,
                allow_static=False,
                duration=seg_duration,
                variation_seed=stable_fingerprint({"window": window, "sources": [_source_id(item) for item in sources]}),
                previous_movement=next((item["motion"]["movement"] for item in reversed(segments) if item.get("motion")), ""),
                subject_confidence=_reel_framing_confidence(source, clip_start, seg_duration),
                subject_box=subject_box,
            )
            segment["motion_enabled"] = bool(auto_movement and _motion_active_axes(segment["motion"]))
            segment["camera_motion_target"] = {
                "x": round(target_x, 4),
                "y": round(target_y, 4),
                "tracking": True,
            }
            fixed_index += 1
        elif role == "handheld":
            target_x, target_y = _reel_target_for_source(source, clip_start, seg_duration)
            segment["reel_subject_center"] = {"x": target_x, "y": target_y}
        if not is_still and role == "fixed_rear" and not segment.get("motion"):
            target_x, target_y = _reel_target_for_source(source, clip_start, seg_duration)
            segment["reel_subject_center"] = {"x": target_x, "y": target_y}
        segments.append(segment)
        if shot_ready:
            shot_ready(len(segments) - 1, segment)
    _assign_reel_mix_treatments(segments, sources, wizard)
    from core.shot_continuity import continuous_views
    segments = continuous_views(segments)
    _validate_motion_segments(segments)
    return {
        "stage": "edit",
        "platform": "reel",
        "reel_plan_version": REEL_PLAN_VERSION,
        "reel_duration_sec": round(duration, 6),
        "smart_loop": smart_loop,
        "reel_aspect": str(wizard.get("reel_aspect") or "9:16"),
        "reel_mix_vertical_ratio": wizard.get("reel_mix_vertical_ratio", "auto"),
        "reel_text_overlays": list(wizard.get("reel_text_overlays") or []),
        "reel_image_overlays": list(wizard.get("reel_image_overlays") or []),
        "title": window.get("title") or t("full_video"),
        # Keep the user's master selection as an explicit timeline anchor;
        # export must not infer it from whichever segment happens to sort first.
        "master_window_start_sec": round(start, 6),
        "master_window_end_sec": round(end, 6),
        "real_edit_logic": "reel unsynchronised promo: independent dynamic source selection on master beats",
        "subject_distribution_seconds": rotation.seconds_by_identity(),
        "subject_unavoidable_repeats": rotation.forced_repeats,
        "warnings": list(coverage.get("warnings") or []) + [
            f"{name} has damaged (unreadable) stretches; its shots were taken from the readable parts."
            for name in sorted(damaged_sources)
        ],
        "damaged_sources": sorted(damaged_sources),
        "excluded_clips": coverage.get("excluded_clips") or [],
        "clip_diagnostics": coverage.get("clip_diagnostics") or [],
        "camera_usage": _camera_usage(segments),
        "cut_count": max(0, len(segments) - 1),
        "segments": segments,
    }


def _reel_framing_confidence(source: dict[str, Any], clip_start_sec: float, duration_sec: float) -> float:
    """Score whether the existing Reel framing analysis can hold a subject.

    This is deliberately a read-only consumer of the cached detector output.
    It never runs detection during edit or export.  A score of zero means the
    source has no usable subject evidence for this cut.
    """
    profile = source.get("reel_framing") or {}
    if not isinstance(profile, dict):
        return 0.0
    end = float(clip_start_sec) + max(0.0, float(duration_sec))
    samples = [
        sample for sample in profile.get("samples") or []
        if float(sample.get("t") or 0.0) >= float(clip_start_sec) - 0.35
        and float(sample.get("t") or 0.0) <= end + 0.35
    ]
    confidences = [
        float(box.get("confidence") or 0.0)
        for sample in samples
        for box in sample.get("boxes") or []
        if float(box.get("confidence") or 0.0) >= 0.20
    ]
    if not confidences:
        return 0.0
    # Two or more observations cover a normal 1.5–2s cut.  Sparse evidence is
    # still useful, but is weighted down so a wide/general shot prefers blur.
    coverage = min(1.0, len(samples) / 2.0)
    return round(sum(confidences) / len(confidences) * coverage, 4)


def _assign_reel_mix_treatments(
    segments: list[dict[str, Any]],
    sources: list[dict[str, Any]],
    wizard: dict[str, Any],
) -> None:
    """Assign the new editorial vertical/horizontal treatment per cut.

    ``mix`` remains the native-geometry mode and is intentionally untouched.
    The new mode uses the existing subject framing confidence by default, with
    a small deterministic alternation guard so a run of otherwise good
    detections does not become visually monotonous.
    """
    if str(wizard.get("reel_aspect") or "9:16") != "mix_vertical_horizontal":
        return
    source_by_path = {str(source.get("path") or source.get("source_path") or source.get("clip_path") or ""): source for source in sources}
    scored: list[float] = []
    for segment in segments:
        key = str(segment.get("clip_path") or segment.get("source_path") or "")
        source = source_by_path.get(key) or next(
            (item for item in sources if str(item.get("path") or item.get("source_path") or item.get("clip_path") or "") == key),
            {},
        )
        score = _reel_framing_confidence(source, float(segment.get("clip_start_sec") or 0.0), float(segment.get("duration_sec") or 0.0))
        scored.append(score)
        segment["reel_mix_confidence"] = score

    ratio = wizard.get("reel_mix_vertical_ratio", "auto")
    selected: set[int] = set()
    if str(ratio).lower() != "auto":
        try:
            target_count = max(0, min(len(segments), round(len(segments) * float(ratio))))
        except (TypeError, ValueError):
            target_count = round(len(segments) * 0.5)
        selected = {index for index, _ in sorted(enumerate(scored), key=lambda item: (-item[1], item[0]))[:target_count]}
    else:
        selected = {index for index, score in enumerate(scored) if score >= 0.45}
        # Confidence remains the first choice.  If all cuts have the same
        # confidence class, introduce a deterministic rhythmic change; this
        # is an editorial treatment, not a claim that the source geometry
        # changed.
        if len(segments) >= 3:
            if not selected:
                selected.update(index for index in range(0, len(segments), 2))
            elif len(selected) == len(segments):
                selected.difference_update(index for index in range(1, len(segments), 2))
            for index in range(2, len(segments)):
                previous = index - 1 in selected
                previous_previous = index - 2 in selected
                if previous and previous_previous:
                    selected.discard(index)
                elif not previous and not previous_previous:
                    selected.add(index)

    for index, segment in enumerate(segments):
        segment["reel_mix_treatment"] = "vertical" if index in selected else "horizontal"


def _youtube_multicam_plan(
    coverage: dict[str, Any],
    beats: dict[str, Any],
    settings: dict[str, Any] | None = None,
    recorded_moves: list[dict[str, Any]] | None = None,
    progress_callback: ProgressCallback | None = None,
    shot_ready=None,
    filler_bank: dict[str, Any] | None = None,
) -> dict[str, Any]:
    platform = str(coverage.get("platform") or "youtube")
    window = coverage.get("window") or {}
    start = float(window.get("start_sec") or 0.0)
    end = start + max(1.0, float(window.get("duration_sec") or 1.0))
    # The effective cut window is authoritative.  Keep a second explicit cap
    # here so a stale/overlong beat list can never select material after the
    # real song/trim end.
    trim_end = window.get("trim_end_sec")
    if trim_end is not None:
        try:
            end = min(end, float(trim_end))
        except (TypeError, ValueError):
            pass
    bar_times = [float(value) for value in (beats.get("bars_sec") or []) if start <= float(value) <= end]
    if not bar_times or bar_times[0] > start:
        bar_times.insert(0, start)
    if bar_times[-1] < end:
        bar_times.append(end)
    section_times = [float(value) for value in (beats.get("sections_sec") or []) if start < float(value) < end]

    sources = coverage.get("sources") or []
    if not sources and coverage.get("segments"):
        sources = coverage["segments"]
    segments: list[dict[str, Any]] = []
    non_music_fill_history: list[dict[str, Any]] = []
    filler_history: list[dict[str, Any]] = []
    last_cutaway_end = start
    cutaway_seconds = 0.0
    gaps: list[dict[str, float]] = []
    previous_source: str | None = None
    previous_camera: str | None = None
    consecutive_camera_segments = 0
    previous_framing: dict[str, Any] | None = None  # C: track framing for consecutive-duplicate detection
    previous_spherical_yaw: float | None = None
    previous_spherical_type: str | None = None
    recent_spherical_types: list[str] = []
    recent_subjects: list[str] = []
    subject_seconds: dict[str, float] = {}
    subject_fallbacks = 0
    fixed_rear_motion_index = 0
    performer_indices = {}
    performer_histories = {}
    usage_counts: dict[str, int] = {}
    operator_samples_cache: dict[str, list[dict[str, Any]]] = {}
    selection_stats = _selection_stats_template(sources, start, end)
    project_settings = settings or {}
    edit_settings = project_settings.get("edit") if "edit" in project_settings else project_settings
    a10_enabled = platform == "youtube" and str(edit_settings.get("director_policy") or "a10") == "a10"
    a10_config = stage_sequence_a10.configuration(edit_settings) if a10_enabled else {}
    decision_trace: list[dict[str, Any]] = []
    sequence_history: list[dict[str, Any]] = []
    subject_assignments = edit_settings.get("camera_subjects") or {}
    sources = [dict(source) for source in sources]
    for source in sources:
        for identity in (_camera_id(source), str(source.get("source_path") or ""),
                         str(source.get("path") or ""), str(source.get("filename") or "")):
            if identity in subject_assignments:
                source["camera_subject"] = subject_assignments[identity]
                break
    spherical_landmarks = migrate_spherical_landmarks(project_settings.get("spherical_landmarks") or {})
    spherical_landmark_profiles = project_settings.get("spherical_landmarks_by_source") or {}
    preferred_spherical_source = str(edit_settings.get("spherical_source_path") or (project_settings.get("wizard") or {}).get("spherical_source_path") or "").strip()
    spherical_mode = str(edit_settings.get("spherical_mode") or "automatic").lower()
    use_recorded_360 = spherical_mode == "directed"
    role_weights = _camera_role_weights(edit_settings)
    camera_target_weights = _camera_target_weights(sources, role_weights, edit_settings)
    spherical_target_weights = _spherical_target_weights(edit_settings)
    variation_seed = str(
        (project_settings.get("wizard") or {}).get("variation_seed")
        or edit_settings.get("variation_seed")
        or project_settings.get("variation_seed")
        or ""
    )
    fixed_rear_motion = bool(edit_settings.get("fixed_rear_motion", True))
    try:
        fixed_zoom_coverage_threshold = max(
            1,
            int(edit_settings.get(
                "fixed_camera_zoom_coverage_threshold",
                DEFAULT_FIXED_CAMERA_ZOOM_COVERAGE_THRESHOLD,
            )),
        )
    except (TypeError, ValueError):
        fixed_zoom_coverage_threshold = DEFAULT_FIXED_CAMERA_ZOOM_COVERAGE_THRESHOLD
    # Automatic 360 motion is enabled for new projects. Users can still turn
    # it off explicitly, while directed mode uses the recorded camera curve.
    spherical_motion = bool(edit_settings.get("spherical_motion", True))
    hold_motion = str(
        edit_settings.get("spherical_hold_motion")
        or ("subtle" if spherical_motion else "none")
    ).lower()
    if hold_motion not in {"none", "subtle"}:
        hold_motion = "subtle" if spherical_motion else "none"
    spherical_sweep = bool(edit_settings.get("spherical_sweep", False))
    sweep_speed = max(SPHERICAL_MIN_SWEEP_SPEED_DEG_PER_SEC, min(SPHERICAL_MAX_SWEEP_SPEED_DEG_PER_SEC, float(edit_settings.get("sweep_speed_deg_per_sec", SPHERICAL_SWEEP_SPEED_DEG_PER_SEC))))
    a10_pose_by_view = {}
    if a10_enabled:
        for pose in _available_spherical_shots(spherical_landmarks):
            a10_pose_by_view.setdefault(str(pose.get("type") or ""), pose)
    # Tempo is a deterministic pacing proxy when no intensity analysis exists.
    tempo = float(beats.get("tempo") or 110.0)
    intensity = str(beats.get("intensity") or "").lower()
    min_cut, max_cut = (5.0, 7.0) if intensity == "low" or tempo < 90 else (2.0, 4.0) if intensity == "high" or tempo >= 160 else (3.0, 5.0)
    music_timeline = energy_timeline(beats)
    previous_style = "tranquilo"
    last_planet_sec = start - 40.0
    bar_index = 0
    segment_index = 0
    while bar_index < len(bar_times) - 1:
        direction = direction_at(music_timeline, float(bar_times[bar_index]), variation_seed, segment_index, previous_style)
        previous_style = direction["group"]
        min_cut, max_cut = direction["min_sec"], direction["max_sec"]
        energy_here = direction["energy"]
        bar_duration = max(.25, bar_times[bar_index+1] - bar_times[bar_index])
        bar_budget = max(MAX_BARS_PER_SEGMENT, math.ceil(max_cut / bar_duration))
        bars_per_segment = max(1, min(bar_budget, round(direction["target_sec"] / bar_duration)))
        max_bar_index = min(len(bar_times) - 1, bar_index + bar_budget)
        next_index = min(max_bar_index, bar_index + bars_per_segment)
        section_index = _reachable_section_index(bar_times, section_times, bar_index, next_index)
        # A section marker is a useful boundary at high intensity, but it must
        # not turn a calm phrase into a chain of 1–2 second cuts. In quiet or
        # medium passages the duration policy remains authoritative.
        if section_index is not None and energy_here >= 0.86:
            next_index = min(section_index, max_bar_index)
        while next_index > bar_index + 1 and bar_times[next_index] - bar_times[bar_index] > max_cut:
            next_index -= 1
        while next_index < max_bar_index and bar_times[next_index] - bar_times[bar_index] < min_cut:
            next_index += 1
        if progress_callback:
            completed_fraction = (float(bar_times[bar_index]) - start) / max(.1, end - start)
            progress_callback(55 + int(40 * completed_fraction),
                              f"Edit: choosing shot {segment_index + 1}; {completed_fraction * 100:.0f}% of song covered")
        segment_start = float(bar_times[bar_index])
        segment_end = min(end, float(bar_times[next_index]))
        if variation_seed and segment_end - segment_start > direction["target_sec"]:
            # Subdivide on the beat grid, retaining every second of coverage.
            beat_sec = 60.0 / max(30., tempo)
            target = max(min_cut, min(max_cut, round(direction["target_sec"] / beat_sec) * beat_sec))
            segment_end = min(segment_end, segment_start + target)
            next_index = bisect.bisect_left(bar_times, segment_end)
            if next_index == len(bar_times) or abs(bar_times[next_index] - segment_end) > 1e-6:
                bar_times.insert(next_index, segment_end)
        # Quantize an overlong single bar instead of accepting a 1s cut or
        # a full slow bar. Retain the remainder as an explicit boundary.
        if segment_end - segment_start > max_cut:
            segment_end = segment_start + max_cut
            next_index = bisect.bisect_left(bar_times, segment_end)
            if next_index == len(bar_times) or bar_times[next_index] != segment_end:
                bar_times.insert(next_index, segment_end)
        if 0 < end - segment_end < (1.0 if direction["group"] == "frenetico" else 2.0):
            if end - segment_start <= 7.0:
                segment_end = end
                next_index = len(bar_times) - 1
            else:
                segment_end = end - 3.0
                next_index = bisect.bisect_left(bar_times, segment_end)
                if next_index == len(bar_times) or bar_times[next_index] != segment_end:
                    bar_times.insert(next_index, segment_end)
        if segment_end <= segment_start:
            break
        available = _quality_filtered_sources(_covering_sources(sources, segment_start, segment_end, platform=platform), segment_start, segment_end, selection_stats)
        # Authored B-roll may interrupt covered footage, after each available
        # camera has appeared. Keep the opening/ending and >=90% performance.
        explicit_windows = [w for w in (filler_bank or {}).get("windows", []) if w.get("user_selected")]
        seen_sources = {str(s.get("source_path") or s.get("clip_path")) for s in segments if not s.get("filler")}
        cutaway_due = bool(explicit_windows and available
                           and sum(bool(item.get("filler")) for item in segments) < 2
                           and segment_start - last_cutaway_end >= max(30, (end-start)/3)
                           and segment_end < end - 5 and segment_end - segment_start <= filler_library.MAX_WINDOW_SEC
                           and cutaway_seconds + segment_end - segment_start <= (end - start) * .1
                           and all(str(s.get("source_path") or s.get("path")) in seen_sources for s in available))
        if not available or cutaway_due:
            selection_bank = {"windows": explicit_windows} if cutaway_due else filler_bank
            filler = (filler_library.choose_filler(selection_bank, segment_start, segment_end - segment_start,
                                                   filler_history, variation_seed, segment_index)
                      if filler_bank and filler_bank.get("windows") else None)
            if filler is None and not available:
                gaps.append({"start_sec": round(segment_start, 3), "end_sec": round(segment_end, 3)})
                bar_index = next_index
                continue
            if filler is not None:
                usable = float(filler["end_sec"]) - float(filler["start_sec"])
                # Hand back to a camera as soon as one covers the song again.
                resume = _next_camera_start(sources, segment_start, segment_end, platform)
                if resume is not None and resume - segment_start >= filler_library.MIN_WINDOW_SEC:
                    usable = min(usable, resume - segment_start)
                if segment_end - segment_start > usable:
                    # Cut where the filler window ends; the next pass covers the rest.
                    segment_end = _round_to_frame(segment_start + usable)
                    next_index = bisect.bisect_left(bar_times, segment_end)
                    if next_index == len(bar_times) or bar_times[next_index] != segment_end:
                        bar_times.insert(next_index, segment_end)
                segment = _filler_plan_segment(filler, segment_start, segment_end, window.get("title") or t("full_video"))
                segment["variation_seed"] = variation_seed
                if a10_enabled:
                    filler_start = float(segment.get("clip_start_sec") or 0.0)
                    decision_trace.append({
                        "schema": 1, "director_version": stage_sequence_a10.VERSION,
                        "configuration": a10_config, "shot_id": f"stage-{segment_index:04d}",
                        "sequence_id": f"phrase-{sum(t <= segment_start for t in section_times):03d}",
                        "target_interval_sec": [round(segment_start, 6), round(segment_end, 6)],
                        "source": {"id": stage_sequence_a10.source_key(segment),
                                   "camera_id": str(segment.get("camera_id") or "filler"),
                                   "camera_type": "filler",
                                   "interval_sec": [round(filler_start, 6), round(filler_start + segment_end - segment_start, 6)]},
                        "candidates": [], "selection_reason": "authored_filler_or_coverage_gap",
                        "movement": {},
                    })
                segments.append(segment)
                if filler.get("user_selected"):
                    last_cutaway_end = segment_end
                    cutaway_seconds += segment_end - segment_start
                if shot_ready:
                    shot_ready(len(segments) - 1, segment)
                bar_index = next_index
                segment_index += 1
                continue
        for source in available:
            stats = selection_stats.setdefault(_source_id(source), _selection_stats_for_source(source, start, end))
            stats["eligible_segments"] += 1
            stats["eligible_seconds"] += segment_end - segment_start
        # The same musician can appear on several cameras. Apply a shared
        # four-shot cooldown before camera quotas; unknown/wide views remain
        # valid alternatives rather than inventing person identities.
        editorial_available = []
        for candidate in available:
            subject = _editorial_subject(candidate)
            if _source_role(candidate) == "360":
                path = str(candidate.get("source_path") or candidate.get("path") or "")
                landmarks = migrate_spherical_landmarks(spherical_landmark_profiles.get(path) or spherical_landmarks)
                poses = _available_spherical_shots(landmarks, spherical_sweep, sweep_speed, balanced_performers=not use_recorded_360)
                if not poses or any(not _editorial_subject({}, pose) or _editorial_subject({}, pose) not in recent_subjects[-4:] for pose in poses):
                    editorial_available.append(candidate)
            elif not subject or subject not in recent_subjects[-4:]:
                editorial_available.append(candidate)
        if editorial_available:
            available = editorial_available
        else:
            subject_fallbacks += 1
        available_camera_ids = {_camera_id(source) for source in available}
        forced_alternatives: set[str] = set()
        if (
            previous_camera is not None
            and consecutive_camera_segments >= MAX_CONSECUTIVE_CAMERA_SEGMENTS
            and len(available_camera_ids) > 1
        ):
            forced_alternatives = {camera_id for camera_id in available_camera_ids if camera_id != previous_camera}
        # C: try ranked candidates until we find one whose framing differs from previous,
        # preventing consecutive identical shots from the same source.
        a10_rows = []
        if a10_enabled:
            def a10_option(item: dict[str, Any], shot_start: float, shot_end: float) -> dict[str, Any]:
                role = _source_role(item)
                source_segment = _segment_from_source(item, shot_start, shot_end, "", platform=platform)
                source_start = float(source_segment.get("clip_start_sec") or 0.0)
                from core.musician_evidence_a10 import stage_identity_for_window
                identity = stage_identity_for_window(item.get("musician_evidence") or {},
                                                     source_start, source_start + shot_end - shot_start)
                predicted = _predict_framing(item, shot_start, shot_end, segment_index,
                                             spherical_landmarks, use_recorded_360, recorded_moves or [])
                composition: dict[str, Any] = {"view": str(predicted.get("shot") or predicted.get("type") or ""),
                                               "visual_hash": str(item.get("composition_hash") or "")}
                if role == "360":
                    pose = a10_pose_by_view.get(composition["view"])
                    if pose:
                        composition.update(x=(float(pose.get("yaw") or 0.0) % 360.0) / 360.0,
                                           y=(float(pose.get("pitch") or 0.0) + 90.0) / 180.0,
                                           scale=95.0 / max(1.0, float(pose.get("fov") or 95.0)))
                else:
                    box = subject_box_for_window(item.get("reel_framing") or {}, source_start, shot_end - shot_start)
                    if box:
                        composition.update(x=(float(box["x1"]) + float(box["x2"])) / 2.0,
                                           y=(float(box["y1"]) + float(box["y2"])) / 2.0,
                                           scale=1.0 / max(0.01, float(box["x2"]) - float(box["x1"])))
                return {
                    "source_id": stage_sequence_a10.source_key(item),
                    "camera_id": _camera_id(item), "camera_type": role,
                    "source_start_sec": source_start,
                    "source_end_sec": source_start + shot_end - shot_start,
                    "quality": director_quality_for_segment(item, shot_start, shot_end)["score"],
                    "identity_id": identity["identity_id"],
                    "identity_confidence": identity["confidence"],
                    "identity_reason": identity["reason"],
                    "composition": composition,
                    "movement_continues": bool(sequence_history
                                               and sequence_history[-1]["source_id"] == stage_sequence_a10.source_key(item)
                                               and abs(float(sequence_history[-1].get("source_end_sec") or 0) - source_start) < .04
                                               and sequence_history[-1]["composition"]["view"] == composition["view"]),
                }
            eligible = [item for item in available if camera_target_weights.get(_camera_id(item), 1.0) > 0] or available
            options = [a10_option(item, segment_start, segment_end) for item in eligible]
            next_start = segment_end
            next_end = min(end, float(bar_times[min(next_index + 1, len(bar_times) - 1)]))
            next_available = _covering_sources(sources, next_start, next_end, platform=platform) if next_end > next_start else []
            future_options = [a10_option(item, next_start, next_end) for item in next_available]
            camera_seconds = {camera: sum(float((selection_stats.get(_source_id(item)) or {}).get("chosen_seconds") or 0.0)
                                          for item in sources if _camera_id(item) == camera)
                              for camera in camera_target_weights}
            selected_option, a10_rows = stage_sequence_a10.choose(
                options, sequence_history, camera_seconds, camera_target_weights,
                segment_start, segment_end - segment_start, a10_config, future_options)
            source = next(item for item in eligible if stage_sequence_a10.source_key(item) == selected_option["source_id"])
        else:
            source = _choose_source_avoiding_identical_framing(
                available, previous_source, previous_framing, usage_counts, selection_stats, role_weights,
                segment_start, segment_end, segment_index, spherical_landmarks, use_recorded_360, recorded_moves or [],
                forced_alternatives=forced_alternatives,
                camera_target_weights=camera_target_weights,
                allocation_window_seconds=max(1.0, end - start),
                allocation_segment_seconds=max(1.0 / EDIT_FPS, segment_end - segment_start),
                variation_seed=variation_seed,
                prefer_battery_camera=segment_end >= end - 0.001,
                preferred_camera_ids=_preferred_highlight_camera_ids(available, coverage, segment_start, segment_end),
            )
        # Keep the same authored 360 camera as the preview/editor when it is
        # available for this interval; otherwise the normal camera scorer applies.
        if preferred_spherical_source:
            preferred = next(
                (
                    item for item in available
                    if _source_role(item) == "360"
                    and str(item.get("source_path") or item.get("path") or "").strip() == preferred_spherical_source
                ),
                None,
            )
            if preferred is not None and _source_role(source) == "360":
                source = preferred
        is_automatic_360 = _source_role(source) == "360" and not (
            use_recorded_360 and recorded_move_covering(recorded_moves or [], segment_start, segment_end)
        )
        if is_automatic_360 and len(available_camera_ids) == 1:
            next_index = _extend_360_hold_index(bar_times, next_index, segment_start, end, source)
            segment_end = min(end, float(bar_times[next_index]))
            # The source may not cover the longer phrase-aligned window. Keep
            # the original boundary in that case rather than inventing a gap.
        previous_source = _source_id(source)
        selected_camera = _camera_id(source)
        if selected_camera == previous_camera:
            consecutive_camera_segments += 1
        else:
            previous_camera = selected_camera
            consecutive_camera_segments = 1
        usage_counts[previous_source] = usage_counts.get(previous_source, 0) + 1
        chosen_stats = selection_stats.setdefault(previous_source, _selection_stats_for_source(source, start, end))
        chosen_stats["chosen_segments"] += 1
        chosen_stats["chosen_seconds"] += segment_end - segment_start
        segment = _segment_from_source(source, segment_start, segment_end, window.get("title") or t("full_video"), platform=platform)
        if a10_enabled:
            segment["director_policy"] = "a10"
        # Persist the music decision beside every shot so the edit is
        # explainable and downstream render/audit code cannot silently discard
        # the pacing choice that produced this cut.
        segment_music_target = _music_pacing_target_seconds(energy_here)
        segment["music_direction"] = dict(direction)
        segment["variation_seed"] = variation_seed
        segment["music_energy"] = round(energy_here, 4)
        segment["music_pacing_band"] = _music_pacing_band(energy_here)
        segment["music_pacing_target_sec"] = segment_music_target
        segment["camera_id"] = selected_camera
        segment["singing_detected"] = _is_singing_window(coverage, segment_start, segment_end)
        segment["musical_subject"] = _highlight_subject(coverage, segment_start, segment_end)
        segment["available_camera_ids"] = sorted(available_camera_ids)
        alternative_camera_ids = sorted(camera_id for camera_id in available_camera_ids if camera_id != selected_camera)
        segment["camera_alternative_available"] = bool(alternative_camera_ids)
        segment["fixed_camera_alternative_count"] = len(alternative_camera_ids)
        segment["fixed_camera_zoom_coverage_threshold"] = fixed_zoom_coverage_threshold
        _apply_non_music_insert(segment, source, segment_index)
        if (
            _source_role(source) == "fixed_rear"
            and available_camera_ids <= {_camera_id(source)}
            and not any(_source_role(item) == "handheld" for item in available)
        ):
            filler = _sony_non_music_filler(sources, segment, segment_index, non_music_fill_history)
            if filler is not None:
                filler["available_camera_ids"] = list(segment.get("available_camera_ids") or [])
                filler["camera_alternative_available"] = False
                filler["iphone_gap_original_camera"] = selected_camera
                segment = filler
        if _source_role(source) == "360":
            recorded = recorded_move_covering(recorded_moves or [], segment_start, segment_end) if use_recorded_360 else None
            if recorded:
                segment["spherical_shot"] = recorded_shot_for_segment(recorded, segment_start, segment_end)
            else:
                current_usage = _spherical_shot_usage(segments)
                source_path = str(source.get("source_path") or source.get("path") or source.get("clip_path") or "").strip()
                profile_raw = (
                    spherical_landmark_profiles.get(source_path)
                    or spherical_landmark_profiles.get(str(Path(source_path).expanduser().resolve()))
                    if source_path else None
                )
                source_landmarks = migrate_spherical_landmarks(profile_raw or spherical_landmarks)
                segment["spherical_source_path"] = source_path
                available_shots = _available_spherical_shots(source_landmarks, spherical_sweep, sweep_speed, balanced_performers=not use_recorded_360)
                LOGGER.info(
                    "360 framing source=%s authored=%s available=%s",
                    Path(source_path).name,
                    sorted(source_landmarks),
                    [shot.get("type") for shot in available_shots],
                )
                fresh_shots = [pose for pose in available_shots
                               if not _editorial_subject({}, pose) or _editorial_subject({}, pose) not in recent_subjects[-4:]]
                if fresh_shots:
                    available_shots = fresh_shots
                # Balanced musicians, rather than the old 60% singer prior.
                sphere_index = sum(1 for item in segments if item.get("spherical_shot"))
                wide_shots = [pose for pose in available_shots if pose.get("type") == "full_stage"
                              and "full_stage" in source_landmarks]
                scheduled_wide = bool(wide_shots and sphere_index % 5 == 4)
                musician_shots = [pose for pose in available_shots if _editorial_subject({}, pose)]
                if scheduled_wide:
                    available_shots = wide_shots
                elif musician_shots:
                    least_seconds = min(subject_seconds.get(_editorial_subject({}, pose), 0.0) for pose in musician_shots)
                    balanced = [pose for pose in musician_shots
                                if subject_seconds.get(_editorial_subject({}, pose), 0.0) <= least_seconds + .001]
                    if balanced:
                        available_shots = balanced
                musical_subject = _highlight_subject(coverage, segment_start, segment_end)
                musical_poses = [pose for pose in fresh_shots if _editorial_subject({}, pose) == musical_subject] if musical_subject else []
                if musical_poses and not scheduled_wide:
                    available_shots = musical_poses
                if not any(item.get("spherical_shot") for item in segments):
                    opening_singer = [pose for pose in available_shots if _editorial_subject({}, pose) == "singer"]
                    if opening_singer:
                        available_shots = opening_singer
                balanced_targets = {str(pose.get("type")): 1.0 for pose in available_shots}
                include_planet = bool(edit_settings.get("include_spherical_planet", False)) and sum(current_usage.values()) >= 5
                shot = _next_weighted_spherical_shot(
                    available_shots,
                    _spherical_type_usage(segments),
                    target_weights=balanced_targets,
                    include_planet=include_planet,
                    previous_yaw=previous_spherical_yaw,
                    previous_type=previous_spherical_type,
                    recent_types=recent_spherical_types,
                    selection_seed=f"{variation_seed}:{segment_index}",
                )
                if a10_enabled:
                    adjusted_shot, guard_reason = geometry_a10.soften_auto_concert_pose(
                        shot, musical_subject=musical_subject or "")
                    if guard_reason == "reduced_automatic_perspective":
                        segment["spherical_auto_guard"] = {
                            "reason": guard_reason,
                            "landmark_type": str((shot or {}).get("type") or ""),
                            "original_fov": float((shot or {}).get("fov") or 0),
                            "original_pitch": float((shot or {}).get("pitch") or 0),
                        }
                        shot = adjusted_shot
                # Always attach a shot with motion, even with no configured landmarks
                # (shot=None) — a 360 segment must never fall back to a frozen,
                # motionless equirect passthrough.
                if (direction["group"] == "frenetico" and spherical_motion
                        and "full_stage" in source_landmarks and segment_start - last_planet_sec >= 40.0
                        and segment_start - start >= 15.0):
                    # A brief wide effect anchored to a calibrated stage, never a musician close-up.
                    stage_shot = dict(next((pose for pose in _available_spherical_shots(source_landmarks)
                                      if pose.get("type") == "full_stage"), {}))
                    reveal_end = min(end, segment_start + 3.2)
                    if stage_shot and reveal_end-segment_start >= 2.5 and _covering_sources([source], segment_start, reveal_end, platform=platform):
                        shot = stage_shot
                        target = {key: shot.get(key, default) for key, default in (("yaw",0.),("pitch",0.),("fov",130.))}
                        chosen_stats["chosen_seconds"] += reveal_end-segment_end
                        segment_end = reveal_end
                        next_index = bisect.bisect_left(bar_times, segment_end)
                        if next_index == len(bar_times) or abs(bar_times[next_index]-segment_end) > 1e-6:
                            bar_times.insert(next_index, segment_end)
                        segment.update(_segment_from_source(source, segment_start, segment_end, window.get("title") or t("full_video"), platform=platform))
                        segment["music_direction"]["accent"] = "planet_to_stage"
                        shot.update(type="planet", label="Planet to stage", projection_preset="tiny_planet", pitch=-90., fov=270.,
                                    movement="planet_to_stage", reveal_target=target)
                        last_planet_sec = segment_start
                auto_movement = bool(spherical_motion) and _default_shot_motion_enabled(
                    variation_seed, segment_index, _source_id(source))
                segment["spherical_shot"] = _spherical_motion_profile(
                    shot or {}, sum(1 for item in segments if item.get("spherical_shot")),
                    enabled=auto_movement, hold_motion=hold_motion, style=direction["group"], seed=variation_seed)
                segment["motion_enabled"] = auto_movement
        elif fixed_rear_motion and _flat_motion_camera(source):
            # Every fixed-camera cut receives a crop motion. The source role,
            # not the filename, is authoritative: files such as ZZ24.7 .mov
            # are fixed cameras even when they are not named "iPhone".
            target_x, target_y = _visible_iphone_target(source, float(segment.get("clip_start_sec") or 0.0), segment_end - segment_start, operator_samples_cache)
            samples = operator_samples_cache.get(str(source.get("path") or source.get("source_path") or ""), [])
            confidence = _fixed_subject_confidence(source, samples, float(segment.get("clip_start_sec") or 0.0), segment_end - segment_start)
            previous_motion = next((item["motion"]["movement"] for item in reversed(segments) if (item.get("motion") or {}).get("type") == "ken_burns"), "")
            subject_box = _visible_fixed_subject_box(
                source, float(segment.get("clip_start_sec") or 0.0),
                segment_end - segment_start, operator_samples_cache, (target_x, target_y))
            auto_movement = _default_shot_motion_enabled(
                variation_seed, segment_index, _source_id(source))
            segment["motion"] = _ken_burns_motion(
                fixed_rear_motion_index, target_x, target_y,
                allow_static=False,
                duration=segment_end-segment_start,
                variation_seed=variation_seed,
                previous_movement=previous_motion, subject_confidence=confidence,
                gentle=bool(alternative_camera_ids), style=direction["group"],
                subject_box=subject_box,
            )
            segment["motion_enabled"] = bool(auto_movement and _motion_active_axes(segment["motion"]))
            segment["fixed_camera_zoom_policy"] = "gentle_subject_motion_sufficient_coverage" if alternative_camera_ids else "safe_subject_motion_low_coverage"
            fixed_rear_motion_index += 1
        _apply_operator_avoidance(segment, source, operator_samples_cache)
        if a10_enabled:
            probe = source.get("probe") or segment.get("probe") or {}
            if segment.get("spherical_shot"):
                segment["geometry_validation"] = geometry_a10.inspect_spherical(segment)
            else:
                # Only detector boxes actually used for this automatic fixed
                # camera move can constrain its composition. Unknown subjects
                # remain unknown; manual views are never rewritten.
                verified_box = subject_box if fixed_rear_motion and _flat_motion_camera(source) and not segment.get("filler") else None
                segment, segment["geometry_validation"] = geometry_a10.repair_auto_flat(
                    segment, source_width=int(probe.get("width") or 1920),
                    source_height=int(probe.get("height") or 1080),
                    margin=edit_settings.get("geometry_margin", geometry_a10.DEFAULT_MARGIN),
                    subject_box=verified_box,
                )
        previous_framing = _framing_descriptor(source, segment)
        if _source_role(source) == "360" and segment.get("spherical_shot"):
            previous_spherical_yaw = float(segment["spherical_shot"].get("yaw") or 0.0) % 360.0
            previous_spherical_type = str(segment["spherical_shot"].get("type") or "")
            recent_spherical_types.append(previous_spherical_type)
            del recent_spherical_types[:-4]
        subject = _editorial_subject(source, segment.get("spherical_shot"))
        segment["editorial_subject"] = subject or str((segment.get("spherical_shot") or {}).get("type") or source.get("camera_subject") or "unknown")
        segment["subject_cooldown_fallback"] = bool(subject and subject in recent_subjects[-4:])
        recent_subjects.append(subject)
        del recent_subjects[:-4]
        if subject:
            subject_seconds[subject] = subject_seconds.get(subject, 0.0) + segment_end - segment_start
        if edit_settings.get('performer_rotation') and _source_role(source) == 'fixed_rear' and source.get('stage_performers'):
            from core.stage_performers import apply as apply_performers
            identity = str(source.get('source_path') or source.get('path'))
            index = performer_indices.get(identity, 0)
            apply_performers(segment, source['stage_performers'], index,
                             performer_histories.setdefault(identity, []), edit_settings.get('instrument_activity'))
            performer_indices[identity] = index + 1
        if a10_enabled and a10_rows:
            option = next(row["candidate"] for row in a10_rows
                          if row["candidate"]["source_id"] == stage_sequence_a10.source_key(source))
            option = {**option, "target_start_sec": segment_start,
                      "composition": {**option["composition"],
                                      "view": str((segment.get("spherical_shot") or {}).get("type") or option["composition"]["view"])}}
            if segment.get("spherical_shot"):
                actual_shot = segment["spherical_shot"]
                option["composition"].update(x=(float(actual_shot.get("yaw") or 0.0) % 360.0) / 360.0,
                                             y=(float(actual_shot.get("pitch") or 0.0) + 90.0) / 180.0,
                                             scale=95.0 / max(1.0, float(actual_shot.get("fov") or 95.0)))
            sequence_history.append(option)
            source_start = float(segment.get("clip_start_sec") or 0.0)
            trace = stage_sequence_a10.trace_record(
                f"stage-{segment_index:04d}",
                f"phrase-{sum(t <= segment_start for t in section_times):03d}",
                segment_start, segment_end, a10_rows, option,
                source_start, source_start + segment_end - segment_start,
                {"motion_enabled": bool(segment.get("motion_enabled")),
                 "motion": segment.get("motion") or {},
                 "spherical_auto_guard": segment.get("spherical_auto_guard") or {},
                 "spherical_shot": {key: value for key, value in (segment.get("spherical_shot") or {}).items()
                                    if key not in {"source_path", "recorded_path"}}}, a10_config)
            if segment.get("filler"):
                filler_start = float(segment.get("clip_start_sec") or 0.0)
                trace["source"] = {"id": stage_sequence_a10.source_key(segment),
                                   "camera_id": str(segment.get("camera_id") or "filler"),
                                   "camera_type": "filler",
                                   "interval_sec": [round(filler_start, 6), round(filler_start + segment_end - segment_start, 6)]}
                trace["selection_reason"] = "non_music_filler_override"
            decision_trace.append(trace)
        segments.append(segment)
        if shot_ready:
            shot_ready(len(segments) - 1, segment)
        bar_index = next_index
        segment_index += 1

    from core.shot_continuity import continuous_views
    segments = continuous_views(segments)
    if a10_enabled:
        for segment, trace in zip(segments, decision_trace):
            trace["movement"] = stage_sequence_a10._public({
                "motion_enabled": bool(segment.get("motion_enabled")),
                "motion": segment.get("motion") or {},
                "spherical_auto_guard": segment.get("spherical_auto_guard") or {},
                "spherical_shot": segment.get("spherical_shot") or {},
            })
    _validate_motion_segments(segments)
    warnings = list(coverage.get("warnings") or [])
    if gaps:
        warnings.extend([t("no_video_between", start=_fmt_time(gap["start_sec"]), end=_fmt_time(gap["end_sec"])) for gap in gaps])
    usage: dict[str, int] = {}
    for segment in segments:
        usage[Path(str(segment.get("clip_path"))).name] = usage.get(Path(str(segment.get("clip_path"))).name, 0) + 1
    finalized_stats = _finalize_selection_stats(selection_stats, role_weights)
    for role, weight in role_weights.items():
        role_sources = [item for item in finalized_stats if item.get("role") == role]
        if weight > 0 and role_sources and not any(item.get("chosen_segments") for item in role_sources):
            warnings.append(
                f"Camera role {role} was requested at {weight * 100:.0f}% but contributed no segments: "
                + "; ".join(str(item.get("selection_reason") or "unusable") for item in role_sources)
            )
    return {
        "pacing": {"min_sec": min_cut, "max_sec": max_cut, "tempo": tempo, "intensity": intensity or "tempo_proxy"},
        "fixed_motion_library_version": FIXED_MOTION_VERSION,
        "stage": "edit",
        "platform": coverage.get("platform") or "youtube",
        "singing_segments": coverage.get("singing_segments") or [],
        "musical_highlights": coverage.get("musical_highlights") or [],
        "instrument_highlights": coverage.get("instrument_highlights") or [],
        "title": window.get("title") or t("full_video"),
        "master_window_start_sec": round(start, 6),
        "master_window_end_sec": round(end, 6),
        "real_edit_logic": "youtube beat-aligned multicam v1" if (coverage.get("platform") or "youtube") == "youtube" else "reel beat-aligned multicam (vertical highlight)",
        "warnings": warnings,
        "excluded_clips": coverage.get("excluded_clips") or [],
        "clip_diagnostics": coverage.get("clip_diagnostics") or [],
        "selection_diagnostics": finalized_stats,
        "camera_distribution": _camera_distribution(finalized_stats, camera_target_weights),
        "subject_distribution_seconds": subject_seconds,
        "subject_cooldown_shots": 4,
        "subject_unavoidable_repeat_windows": subject_fallbacks,
        "camera_target_weights": camera_target_weights,
        "singing_camera_assignments": _singing_camera_assignments(segments),
        "non_music_bank": {
            str(source.get("filename") or source.get("path") or "source"): source.get("non_music_windows") or []
            for source in sources
            if source.get("non_music_windows")
        },
        "non_music_audio_rejections": {
            str(source.get("filename") or source.get("path") or "source"): int(source.get("non_music_audio_rejected") or 0)
            for source in sources
            if int(source.get("non_music_audio_rejected") or 0) > 0
        },
        "gaps": gaps,
        "fillers": _filler_plan_summary(filler_bank, segments),
        "cut_count": max(0, len(segments) - 1),
        "camera_usage": usage,
        "spherical_shot_usage": _spherical_shot_usage(segments),
        "spherical_shot_distribution": _spherical_shot_distribution(segments, spherical_target_weights),
        "spherical_target_weights": spherical_target_weights,
        "spherical_landmark_weights": {
            shot_type: float(data.get("weight") or 0.0)
            for shot_type, data in spherical_landmarks.items()
            if isinstance(data, dict)
        },
        "spherical_recording_usage": _spherical_recording_usage(segments, spherical_mode, recorded_moves),
        "director_policy": "a10" if a10_enabled else "a09",
        "decision_trace": decision_trace,
        "decision_trace_digest": stage_sequence_a10.trace_digest(decision_trace) if a10_enabled else "",
        "segments": segments,
    }


def _simple_plan(
    coverage: dict[str, Any],
    project_settings: dict[str, Any] | None = None,
    recorded_moves: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    platform = coverage.get("platform") or "youtube"
    if platform == "360":
        # Passthrough mode: no camera selection, reprojection, motion, or any
        # other editing logic. The single segment cut.py already computed
        # (song window intersected with what the 360 camera covers) IS the
        # plan -- export.py trims/copies the original file directly.
        segments = coverage.get("segments") or []
        return {
            "stage": "edit",
            "platform": platform,
            "placeholder_logic": None,
            "real_edit_logic": "360 passthrough: original clip trimmed to the song range, untouched",
            "window": coverage.get("window") or {},
            "warnings": coverage.get("warnings") or [],
            "excluded_clips": coverage.get("excluded_clips") or [],
            "clip_diagnostics": coverage.get("clip_diagnostics") or [],
            "gaps": [],
            "cut_count": 0,
            "camera_usage": {},
            "spherical_shot_usage": {},
            "spherical_recording_usage": {},
            "segments": segments,
        }
    segments = _short_form_segments_from_best_coverage(coverage)
    edit_settings = ((project_settings or {}).get("edit") if "edit" in (project_settings or {}) else project_settings) or {}
    return {
        "stage": "edit",
        "platform": platform,
        "placeholder_logic": "short-form middle excerpt; multicam/highlight logic pending",
        "real_edit_logic": None,
        "warnings": coverage.get("warnings") or [],
        "excluded_clips": coverage.get("excluded_clips") or [],
        "clip_diagnostics": coverage.get("clip_diagnostics") or [],
        "gaps": [],
        "cut_count": max(0, len(segments) - 1),
        "camera_usage": _camera_usage(segments),
        "spherical_shot_usage": {},
        "spherical_recording_usage": _spherical_recording_usage(segments, edit_settings.get("spherical_mode"), recorded_moves),
        "segments": segments,
    }


def build_spherical_shot_segments(
    base_segments: list[dict[str, Any]],
    landmarks: dict[str, Any] | None,
    recorded_moves: list[dict[str, Any]] | None = None,
    spherical_motion: bool = False,
    spherical_hold_motion: str | None = None,
) -> list[dict[str, Any]]:
    """Split 360 source coverage into named virtual-camera holds."""
    if not base_segments:
        return []
    shots = _available_spherical_shots(migrate_spherical_landmarks(landmarks or {}))
    has_recordings = bool(recorded_moves) and not FORCE_STATIC_360_ISOLATION
    if not shots and not has_recordings:
        return list(base_segments)
    total_duration = sum(max(0.0, float(segment.get("duration_sec") or 0.0)) for segment in base_segments)
    planet_budget = 1 if total_duration >= 18.0 else 0
    planet_after = total_duration * 0.58
    elapsed = 0.0
    usage: dict[str, int] = {}
    output: list[dict[str, Any]] = []
    for base in base_segments:
        remaining = max(0.0, float(base.get("duration_sec") or 0.0))
        local = 0.0
        while remaining > 0.001:
            hold = min(MAX_SEGMENT_SEC, remaining)
            if remaining - hold > 0.001 and remaining - hold < MIN_SEGMENT_SEC:
                hold = max(MIN_SEGMENT_SEC, remaining / 2.0)
            master_start = float(base.get("master_start_sec") or 0.0) + local
            master_end = master_start + hold
            recorded = None if FORCE_STATIC_360_ISOLATION else recorded_move_covering(recorded_moves or [], master_start, master_end)
            shot = _next_weighted_spherical_shot(shots, usage, include_planet=False)
            if planet_budget > 0 and elapsed <= planet_after < elapsed + hold and any(item.get("type") == "planet" for item in shots):
                shot = dict(next(item for item in shots if item.get("type") == "planet"))
                # No "yaw_end" hint is written here: nothing ever read it, and
                # it encoded a spin in absolute deg/s, which is exactly the
                # FOV-blind magnitude this motion rework removes. The planet's
                # spin now comes solely from spin_fov_fraction_per_sec, applied
                # (and clamped) at render time.
                planet_budget -= 1
            if not shot and not recorded:
                break
            if shot:
                usage[str(shot.get("type"))] = usage.get(str(shot.get("type")), 0) + 1
            segment = {
                **base,
                "clip_start_sec": round(float(base.get("clip_start_sec") or 0.0) + local, 6),
                "master_start_sec": round(master_start, 6),
                "duration_sec": round(hold, 6),
                "spherical_shot": recorded_shot_for_segment(recorded, master_start, master_end) if recorded else _spherical_motion_profile(shot or {}, len(output), enabled=spherical_motion, hold_motion=spherical_hold_motion),
            }
            output.append(segment)
            elapsed += hold
            local += hold
            remaining -= hold
    return output


def migrate_spherical_landmarks(raw: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Normalize legacy yaw-only landmark settings to the current per-shot schema."""
    if not isinstance(raw, dict):
        return {}
    migrated: dict[str, dict[str, Any]] = {}
    slots = dict(SPHERICAL_LANDMARKS)
    for key in raw:
        if isinstance(key, str) and re.fullmatch(r"custom_([1-9]|1[0-6])", key):
            slots[key] = ("__unassigned__", str((raw.get(key) or {}).get("label") or key)[:40] if isinstance(raw.get(key), dict) else key, SPHERICAL_DEFAULT_FOV)
    for shot_type, (legacy_key, _label, default_fov) in slots.items():
        source = raw.get(shot_type)
        if source is None and legacy_key in raw:
            source = {"yaw": raw.get(legacy_key)}
        if not isinstance(source, dict):
            continue
        yaw = _landmark_yaw(source.get("yaw"), None)
        if yaw is None:
            continue
        projection_preset = normalize_projection_preset(source.get("projection_preset"), shot_type)
        migrated[shot_type] = {
            "yaw": yaw,
            "pitch": effective_pitch(_landmark_weight(source, "pitch", 0.0), shot_type),
            "fov": effective_fov(_landmark_weight(source, "fov", default_fov), shot_type, projection_preset),
            "roll": effective_roll(_landmark_weight(source, "roll", 0.0), shot_type),
            "projection_preset": projection_preset,
            "projection_control": effective_projection_control(source.get("projection_control")),
            "weight": max(0.0, _landmark_weight(source, "weight", 1.0)),
            "subject": str(source.get("subject") or shot_type),
            **({"label": str(source.get("label") or _label)[:40]} if shot_type.startswith("custom_") else {}),
            "enabled": source.get("enabled", True) is not False,
        }
    return migrated


def _available_spherical_shots(landmarks: dict[str, dict[str, Any]], sweep_enabled: bool = False, sweep_speed: float = SPHERICAL_SWEEP_SPEED_DEG_PER_SEC, *, balanced_performers: bool = False) -> list[dict[str, Any]]:
    shots: list[dict[str, Any]] = []
    prepared: list[tuple[str, str, float, dict[str, Any], float]] = []
    custom_slots = sorted(key for key in landmarks if isinstance(key, str) and re.fullmatch(r"custom_([1-9]|1[0-6])", key))
    for shot_type in (*SPHERICAL_SHOT_ORDER, *custom_slots):
        # Automatic editing should stay on the stage. A public-only landmark
        # is retained in project settings for manual review, but is never
        # offered as an automatic replacement candidate.
        if shot_type in {"audience", "audience_stage_wide"}:
            # Public-only landmarks are valid for manual review but are not
            # automatic editorial shots: every automatic 360 frame must retain
            # a stage/performer subject.
            continue
        key, label, default_fov = SPHERICAL_LANDMARKS.get(shot_type, ("__unassigned__", shot_type, SPHERICAL_DEFAULT_FOV))
        data = landmarks.get(shot_type)
        if data and shot_type in custom_slots:
            label = str(data.get("label") or shot_type)[:40]
        if data is None and shot_type == "full_stage" and not balanced_performers:
            data = {"yaw": 0.0, "pitch": 0.0, "fov": default_fov, "roll": 0.0, "projection_preset": "linear", "projection_control": 0.0, "weight": 1.0}
        if not data or data.get("enabled") is False:
            continue
        if balanced_performers and str(data.get("subject") or shot_type) == "audience":
            continue
        yaw = _landmark_yaw(data.get("yaw"), None)
        if yaw is None:
            continue
        weight = max(0.0, _landmark_weight(data, "weight", 1.0))
        prepared.append((shot_type, label, default_fov, data, weight))
    positive_count = sum(1 for _shot_type, _label, _default_fov, _data, weight in prepared if weight > 0.0 and _shot_type in landmarks)
    # Older projects could save one edited landmark with weight=5 and every
    # other saved yaw with weight=0. That made the whole 360 plan become
    # "Bateria" forever. Treat a single-positive profile as incomplete and
    # keep every authored yaw in rotation; an intentionally weighted profile
    # with two or more positive landmarks still keeps its explicit weights.
    recover_legacy_profile = len(prepared) >= 2 and positive_count <= 1
    for shot_type, label, default_fov, data, weight in prepared:
        yaw = _landmark_yaw(data.get("yaw"), None)
        if yaw is None:
            continue
        if balanced_performers and shot_type not in {"full_stage", "planet"}:
            weight = 1.0
        if weight <= 0.0 and not recover_legacy_profile:
            continue
        if recover_legacy_profile and weight <= 0.0:
            weight = 1.0
        shot = {
            "type": shot_type,
            "shot_id": shot_type,
            "subject": str(data.get("subject") or shot_type),
            "label": label,
            "yaw": yaw,
            # Use the authored canonical pose from preview/review; an extra
            # pitch clamp here silently changed the user's saved framing.
            "pitch": effective_pitch(_landmark_weight(data, "pitch", 0.0), shot_type),
            "fov": _landmark_weight(data, "fov", default_fov),
            "roll": effective_roll(_landmark_weight(data, "roll", 0.0), shot_type),
            "projection_preset": normalize_projection_preset(data.get("projection_preset"), shot_type),
            "projection_control": effective_projection_control(data.get("projection_control")),
            "weight": weight,
            "sweep_enabled": bool(sweep_enabled),
            # Inter-shot sweeps are an explicit opt-in. They are not the default
            # camera language because a 100°+ jump between landmarks looks like
            # a whip-pan even when each individual landmark is correct.
            "intershot_sweep": bool(sweep_enabled),
            "sweep_speed_deg_per_sec": max(SPHERICAL_MIN_SWEEP_SPEED_DEG_PER_SEC, min(SPHERICAL_MAX_SWEEP_SPEED_DEG_PER_SEC, float(sweep_speed))) if sweep_enabled else 0.0,
        }
        shot["fov"] = _plan_spherical_fov(shot)
        if shot_type == "planet":
            shot["spin_deg_per_sec"] = PLANET_SPIN_DEG_PER_SEC if sweep_enabled else 0.0
        shots.append(shot)
    return shots


def _spherical_motion_profile(shot: dict[str, Any], index: int, enabled: bool = False, hold_motion: str | None = None, *, style: str = "tranquilo", seed: str = "") -> dict[str, Any]:
    """Attach bounded, reproducible movement to an authored 360 landmark shot.

    Automatic motion is OPT-IN (``enabled``, default False). Unpredictable
    movement is worse than none: with the toggle off a landmark shot renders as
    a clean, completely still hold, and movement comes only from a recorded
    Director take or from deliberately switching this on.

    Normal landmark shots have optional near-static hold motion. ``none``
    locks the view; ``subtle`` adds a gentle, deterministic yaw drift capped at 1 degree/second.
    The project-level toggle remains backward-compatible.

    Magnitudes are stored as a FRACTION OF THE SHOT'S VISIBLE FIELD, not as
    absolute degrees. Absolute degrees were the bug: the same ±6° drift is a
    gentle nudge across a 140° wide shot but a big swing across a 73° one
    (the user's "singer"/"drummer" landmarks are both ~73°), because it
    covers nearly twice the fraction of what the viewer can actually see. The
    render side (``core.stages.export._v360_motion_at``) multiplies these
    fractions by the shot's real rendered h_fov and additionally clamps the
    result to a per-second ceiling, so motion reads as equally subtle at
    every zoom level and can never whip regardless of segment length. This is
    the same class of fix already applied to the Director's mouse
    sensitivity in 6fc6a61.
    """
    shot = dict(shot)
    shot["music_style"] = style
    shot_type = str(shot.get("type") or "")
    shot["fov"] = _plan_spherical_fov(shot)
    if shot_type == "planet":
        shot["pitch"] = -90.0
        shot["fov"] = max(240.0, float(shot.get("fov") or 240.0))
        shot["projection"] = "tiny_planet"
        shot["runtime_motion_enabled"] = bool(enabled)
        # The tiny-planet spin is a deliberate signature effect, but it is
        # still held to the same fraction-of-field budget so it reads as a
        # slow rotation rather than a carousel. With motion off it holds still
        # like every other shot.
        shot["spin_deg_per_sec"] = PLANET_SPIN_DEG_PER_SEC if enabled and shot.get("movement") != "planet_to_stage" else 0.0
        shot["spin_fov_fraction_per_sec"] = 0.0
        if style == "frenetico":
            shot.pop("spin_fov_fraction_per_sec", None)
        shot["sweep_enabled"] = bool(shot.get("sweep_enabled", False)) and enabled
        shot["hold_motion"] = "none"
        shot["hold_motion_rate_deg_per_sec"] = 0.0
        shot["drift_yaw_fraction"] = 0.0
        shot["drift_pitch_fraction"] = 0.0
        shot["fov_delta_fraction"] = 0.0
        return shot
    # Explicit zeros prevent legacy render fallbacks from reviving wandering
    # in a cached or hand-edited plan.
    mode = str(hold_motion or ("subtle" if enabled else "none")).lower()
    if mode not in {"none", "subtle"}:
        mode = "subtle" if enabled else "none"
    shot["intershot_sweep"] = bool(shot.get("intershot_sweep", False)) and enabled
    shot["sweep_enabled"] = bool(shot.get("sweep_enabled", False)) and shot["intershot_sweep"]
    # Keep runtime motion explicit in the plan so export can distinguish a
    # deliberate static hold from an enabled automatic or recorded movement.
    shot["runtime_motion_enabled"] = bool(enabled)
    shot["hold_motion"] = mode
    if enabled and mode == "subtle":
        from core.spherical_motion import MOVEMENTS
        offset = int(stable_fingerprint({"seed": seed})[:8], 16) if seed else 0
        shot["movement"] = MOVEMENTS[(int(index) + offset) % len(MOVEMENTS)]
        shot["motion_easing"] = "accelerate" if style != "tranquilo" and shot["movement"] in {"push_in", "pull_out"} else "smooth"
    rates = SPHERICAL_HOLD_MOTION_RATES_DEG_PER_SEC
    shot["hold_motion_rate_deg_per_sec"] = rates[int(index) % len(rates)] if mode == "subtle" and enabled else 0.0
    shot["drift_yaw_fraction"] = 0.0
    shot["drift_pitch_fraction"] = 0.0
    shot["fov_delta_fraction"] = 0.0
    return shot


def _plan_spherical_fov(shot: dict[str, Any]) -> float:
    """Return the FOV written into a generated plan for a spherical shot."""
    shot_type = str(shot.get("type") or "")
    try:
        fov = float(shot.get("fov") or SPHERICAL_DEFAULT_FOV)
    except (TypeError, ValueError):
        fov = SPHERICAL_DEFAULT_FOV
    projection_preset = normalize_projection_preset(shot.get("projection_preset"), shot_type)
    return effective_fov(fov, shot_type, projection_preset)


def _next_weighted_spherical_shot(
    shots: list[dict[str, Any]],
    usage: dict[str, int],
    target_weights: dict[str, float] | None = None,
    include_planet: bool = False,
    previous_yaw: float | None = None,
    previous_type: str | None = None,
    recent_types: list[str] | None = None,
    selection_seed: str | None = None,
) -> dict[str, Any] | None:
    candidates = [
        shot
        for shot in shots
        if float(shot.get("weight") or 0.0) > 0.0 and (include_planet or shot.get("type") != "planet")
    ]
    if not candidates:
        return None
    recent_types = recent_types or []

    def distance(shot: dict[str, Any]) -> float:
        if previous_yaw is None:
            return 0.0
        return abs(((float(shot.get("yaw") or 0.0) - previous_yaw + 180.0) % 360.0) - 180.0)

    target_weights = target_weights or {str(shot.get("type")): float(shot.get("weight") or 1.0) for shot in candidates}
    total_target = sum(max(0.0, float(target_weights.get(str(shot.get("type")), 0.0))) for shot in candidates) or 1.0

    def score(shot: dict[str, Any]) -> tuple[float, float, float, str, str]:
        shot_type = str(shot.get("type") or "")
        weight = max(0.001, float(target_weights.get(shot_type, 0.0)) / total_target)
        # Deficit from the configured weighted rotation is primary. A shot
        # below its target share beats a nearby shot that is already overused.
        # Start every landmark with one virtual slot. Without this prior all
        # counts are zero and the alphabetical tiebreaker starves the 60%
        # singer target before the weighted rotation has any evidence.
        weighted_deficit = (usage.get(shot_type, 0) + 1.0) / weight
        if shot_type == previous_type:
            weighted_deficit += 100.0
        elif shot_type in recent_types[-3:]:
            # Recency breaks ties without overpowering the configured weight:
            # a 40-point landmark must still catch up after being underused.
            weighted_deficit += 0.01 * (4 - recent_types[-3:].index(shot_type))
        # Yaw is only a soft tiebreaker. It can make equal-priority choices
        # gentler, but can never starve a configured landmark.
        seed_rank = stable_fingerprint({"seed": str(selection_seed or ""), "shot_type": shot_type})[:16]
        return (weighted_deficit, seed_rank if selection_seed else "", distance(shot), usage.get(shot_type, 0), shot_type)

    return dict(min(candidates, key=score))


def _spherical_target_weights(settings: dict[str, Any] | None) -> dict[str, float]:
    """Return normalized 360 shot targets, preserving the 60/10/10/20 rule.

    ``spherical_shot_target_weights`` is intentionally separate from the
    landmark ``weight`` field: the latter is a legacy per-landmark preference
    and cannot express the requested hierarchy reliably.
    """
    raw = (settings or {}).get("spherical_shot_target_weights") or {}
    targets = dict(DEFAULT_SPHERICAL_TARGET_WEIGHTS)
    for key in SPHERICAL_SHOT_ORDER:
        if key in raw:
            try:
                value = float(raw[key])
                targets[key] = max(0.0, value / 100.0 if value > 1.0 else value)
            except (TypeError, ValueError):
                continue
    explicit = sum(targets.get(key, 0.0) for key in ("singer", "full_stage", "audience"))
    remaining = max(0.0, 1.0 - explicit)
    others = [key for key in SPHERICAL_SHOT_ORDER if key not in {"singer", "full_stage", "audience", "planet"}]
    configured_other = {key for key in others if key in raw}
    if configured_other:
        configured_total = sum(targets.get(key, 0.0) for key in configured_other) or 1.0
        for key in others:
            targets[key] = remaining * targets.get(key, 0.0) / configured_total if key in configured_other else 0.0
    else:
        share = remaining / max(1, len(others))
        for key in others:
            targets[key] = share
    targets["planet"] = 0.0
    total = sum(targets.values()) or 1.0
    return {key: round(value / total, 6) for key, value in targets.items() if value > 0.0}


def _spherical_shot_distribution(segments: list[dict[str, Any]], targets: dict[str, float]) -> list[dict[str, Any]]:
    usage = _spherical_type_usage(segments)
    total = sum(usage.values()) or 1
    return [
        {
            "shot_type": shot_type,
            "cuts": int(usage.get(shot_type, 0)),
            "actual_percent": round(usage.get(shot_type, 0) / total * 100.0, 2),
            "target_percent": round(float(targets.get(shot_type, 0.0)) * 100.0, 2),
        }
        for shot_type in sorted(set(targets) | set(usage))
    ]


def _extend_360_hold_index(
    bar_times: list[float],
    next_index: int,
    start: float,
    end: float,
    source: dict[str, Any],
) -> int:
    """Extend an automatic 360 hold to a phrase-aligned 6–12 second window."""
    index = next_index
    duration = min(end, float(bar_times[index])) - start
    while index + 1 < len(bar_times) and duration < SPHERICAL_TARGET_LANDMARK_HOLD_SEC:
        proposed_end = min(end, float(bar_times[index + 1]))
        if proposed_end - start > SPHERICAL_MAX_LANDMARK_HOLD_SEC:
            break
        if not _covering_sources([source], start, proposed_end):
            break
        index += 1
        duration = proposed_end - start
    if duration < SPHERICAL_MIN_LANDMARK_HOLD_SEC:
        while index + 1 < len(bar_times):
            proposed_end = min(end, float(bar_times[index + 1]))
            if proposed_end - start > SPHERICAL_MAX_LANDMARK_HOLD_SEC:
                break
            if not _covering_sources([source], start, proposed_end):
                break
            index += 1
            duration = proposed_end - start
            if duration >= SPHERICAL_MIN_LANDMARK_HOLD_SEC:
                break
    return index

def _landmark_yaw(value: Any, fallback: float | None) -> float | None:
    number = _parse_float(value)
    return number % 360.0 if number is not None else fallback


def _landmark_weight(data: dict[str, Any], key: str, fallback: float) -> float:
    number = _parse_float(data.get(key, fallback))
    return number if number is not None else fallback


def _parse_float(value: Any) -> float | None:
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace(" ", "")
    if "," in text and "." in text:
        text = text.replace(".", "").replace(",", ".") if text.rfind(",") > text.rfind(".") else text.replace(",", "")
    elif "," in text:
        text = text.replace(",", ".")
    try:
        return float(text)
    except (TypeError, ValueError):
        return None


def _spherical_shot_usage(segments: list[dict[str, Any]]) -> dict[str, int]:
    usage: dict[str, int] = {}
    for segment in segments:
        shot = segment.get("spherical_shot") or {}
        label = str(shot.get("label") or shot.get("type") or "").strip()
        if label:
            usage[label] = usage.get(label, 0) + 1
    return usage


def _spherical_type_usage(segments: list[dict[str, Any]]) -> dict[str, int]:
    usage: dict[str, int] = {}
    for segment in segments:
        shot = segment.get("spherical_shot") or {}
        shot_type = str(shot.get("type") or "").strip()
        if shot_type:
            usage[shot_type] = usage.get(shot_type, 0) + 1
    return usage


def _spherical_recording_usage(
    segments: list[dict[str, Any]],
    spherical_mode: str | None = None,
    recorded_moves: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    recorded = 0
    landmark = 0
    by_take: dict[str, int] = {}
    for segment in segments:
        if _source_role(segment) != "360":
            continue
        shot = segment.get("spherical_shot") or {}
        if shot.get("type") == "recorded_move":
            recorded += 1
            take = str(shot.get("recorded_take") or "Take")
            by_take[take] = by_take.get(take, 0) + 1
        elif shot:
            landmark += 1
    mode = str(spherical_mode or "automatic").lower()
    takes_available = len(recorded_moves or [])
    return {
        "mode": mode,
        "recorded_segments": recorded,
        "landmark_segments": landmark,
        "takes": by_take,
        "recorded_takes_available": takes_available,
        "recorded_takes_ignored": mode == "automatic" and takes_available > 0,
    }


def estimate_bar_starts(beat_times: list[float], start: float, duration: float) -> list[float]:
    """Estimate downbeats by grouping beats in fours."""
    end = start + duration
    beats = [float(value) for value in beat_times if start <= float(value) <= end]
    if not beats:
        return [start, end]
    bars = [start]
    best_phase = 0
    if len(beats) >= 8:
        gaps = [beats[index + 4] - beats[index] for index in range(len(beats) - 4)]
        best_phase = min(range(4), key=lambda phase: abs((gaps[phase] if phase < len(gaps) else 2.0) - np_median(gaps)))
    for index, beat in enumerate(beats):
        if index % 4 == best_phase and beat > start + 0.05:
            bars.append(round(beat, 3))
    if bars[-1] < end:
        bars.append(end)
    return sorted(set(bars))


def estimate_section_changes(y: Any, sr: int, beat_times: list[float]) -> list[float]:
    """Estimate section boundaries from spectral novelty peaks."""
    if not beat_times:
        return []
    try:
        import librosa
        import numpy as np

        chroma = librosa.feature.chroma_cqt(y=y, sr=sr)
        novelty = np.linalg.norm(np.diff(chroma, axis=1), axis=0)
        if novelty.size == 0:
            return []
        threshold = float(np.percentile(novelty, 90))
        frame_times = librosa.frames_to_time(np.arange(novelty.size), sr=sr)
        candidates = [float(frame_times[index]) for index, value in enumerate(novelty) if float(value) >= threshold]
        sections = []
        for candidate in candidates:
            nearest = min(beat_times, key=lambda beat: abs(beat - candidate))
            if not sections or abs(nearest - sections[-1]) > 12:
                sections.append(round(nearest, 3))
        return sections
    except Exception:
        return []


def np_median(values: list[float]) -> float:
    ordered = sorted(values)
    if not ordered:
        return 0.0
    midpoint = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[midpoint]
    return (ordered[midpoint - 1] + ordered[midpoint]) / 2


def _reachable_section_index(bar_times: list[float], section_times: list[float], current_index: int, proposed_index: int) -> int | None:
    current = bar_times[current_index]
    proposed = bar_times[proposed_index]
    for section in section_times:
        if current + MIN_SEGMENT_SEC <= section <= min(proposed + 2.0, current + MAX_SEGMENT_SEC):
            nearest = min(range(current_index + 1, len(bar_times)), key=lambda index: abs(bar_times[index] - section))
            return nearest
    return None


def _music_pacing_target_seconds(energy: float) -> float:
    """Return the long-form shot target implied by measured music energy."""
    value = max(0.0, min(1.0, float(energy)))
    if value >= 0.92:
        return 2.0
    if value >= 0.82:
        return 3.0
    if value >= 0.70:
        return 4.0
    return 6.0


def _music_pacing_band(energy: float) -> str:
    value = max(0.0, min(1.0, float(energy)))
    if value >= 0.92:
        return "peak"
    if value >= 0.82:
        return "high"
    if value >= 0.70:
        return "rising"
    return "low"


def _bars_for_segment(
    segment_index: int,
    bar_times: list[float],
    section_times: list[float],
    bar_index: int,
    energy_by_bar: list[float] | None = None,
) -> int:
    current = float(bar_times[bar_index])
    next_bar = float(bar_times[min(bar_index + 1, len(bar_times) - 1)])
    bar_duration = max(0.25, next_bar - current)
    energy = 0.5
    if energy_by_bar and 0 <= bar_index < len(energy_by_bar):
        energy = max(0.0, min(1.0, float(energy_by_bar[bar_index])))
    # Musical pacing contract for long-form edits:
    # quiet phrases breathe for 5–6 seconds; rising energy moves to 4 seconds;
    # high energy moves to 3 seconds; only a clear peak may reach 2 seconds.
    # The global timeline floor prevents one-second cuts.
    target_seconds = _music_pacing_target_seconds(energy)
    bars = max(1, min(MAX_BARS_PER_SEGMENT, round(target_seconds / bar_duration)))
    if bars * bar_duration < target_seconds * 0.85:
        bars = min(MAX_BARS_PER_SEGMENT, bars + 1)
    near_section = any(current < section <= current + MAX_SEGMENT_SEC for section in section_times)
    # High-energy section changes may shorten the hold, but never below the
    # global two-second floor enforced by the timeline builder.
    if near_section and energy >= 0.92:
        bars = max(1, min(bars, round(2.0 / bar_duration)))
    return bars


def _short_form_segments_from_best_coverage(coverage: dict[str, Any]) -> list[dict[str, Any]]:
    segments = coverage.get("segments") or []
    sources = coverage.get("sources") or []
    if not segments:
        return []
    platform = str(coverage.get("platform") or "")
    target = 45.0 if platform == "instagram" else 20.0 if platform == "tiktok" else float(segments[0].get("duration_sec") or 1.0)
    best = max(sources or segments, key=lambda source: float(source.get("confidence") or 0.0) * max(1.0, float(source.get("duration_sec") or 0.0)))
    duration = min(target, float(best.get("duration_sec") or target))
    clip_duration = float(best.get("duration_sec") or duration)
    clip_start = max(0.0, (clip_duration - duration) / 2)
    offset = float(best.get("offset_sec") or best.get("clip_offset_sec") or 0.0)
    return [
        {
            "title": (coverage.get("window") or {}).get("title") or best.get("title") or t("video_title"),
            "clip_path": best["path"] if "path" in best else best["clip_path"],
            "source_path": best.get("source_path") or best.get("path") or best.get("clip_path"),
            "clip_start_sec": clip_start,
            "master_start_sec": offset + clip_start,
            "duration_sec": duration,
            "clip_offset_sec": offset,
            "confidence": float(best.get("confidence") or 0.0),
            "filename": best.get("filename") or Path(str(best.get("path") or best.get("clip_path"))).name,
            "projection": best.get("projection"),
        }
    ]


def _next_camera_start(sources: list[dict[str, Any]], start: float, end: float, platform: str = "youtube") -> float | None:
    """Earliest time inside (start, end) from which some camera covers up to ``end``."""
    starts = [
        range_start
        for source in sources
        for range_start, range_end, _offset in _clip_master_ranges(source, platform)
        if start < range_start < end and range_end >= end
    ]
    return min(starts) if starts else None


def _covering_sources(
    sources: list[dict[str, Any]], start: float, end: float, *, platform: str = "youtube"
) -> list[dict[str, Any]]:
    available = []
    for source in sources:
        if any(offset_start <= start and offset_end >= end for offset_start, offset_end, _offset in _clip_master_ranges(source, platform)):
            available.append(source)
    return available


def _quality_filtered_sources(
    sources: list[dict[str, Any]],
    start: float,
    end: float,
    selection_stats: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    filtered = []
    for source in sources:
        from core.shot_quality import smile_for_segment
        source = {**source, 'smile_segment_score': smile_for_segment(source, start, end)}
        if _source_role(source) != "handheld":
            filtered.append(source)
            continue
        source_start = start - float(source.get("offset_sec") or 0.0)
        source_end = source_start + max(0.0, end - start)
        if any(
            window.get("dominant_person")
            and float(window.get("start_sec") or 0.0) < source_end
            and float(window.get("end_sec") or 0.0) > source_start
            for window in (source.get("non_music_windows") or [])
        ):
            stats = selection_stats.setdefault(_source_id(source), _selection_stats_for_source(source, start, end))
            stats["audio_visual_rejected"] = int(stats.get("audio_visual_rejected") or 0) + 1
            continue
        quality = director_quality_for_segment(source, start, end)
        stats = selection_stats.setdefault(_source_id(source), _selection_stats_for_source(source, start, end))
        stats.setdefault("director_quality", (source.get("director_quality") or {}).get("summary") or {})
        stats["director_score_sum"] = float(stats.get("director_score_sum") or 0.0) + float(quality.get("score") or 0.0)
        stats["director_score_windows"] = int(stats.get("director_score_windows") or 0) + 1
        if not quality.get("eligible", True):
            stats["director_rejected_segments"] = int(stats.get("director_rejected_segments") or 0) + 1
            reasons = stats.setdefault("director_reject_reasons", {})
            for reason in quality.get("reasons") or ["low director score"]:
                reasons[str(reason)] = reasons.get(str(reason), 0) + 1
        # Quality is a soft preference, not a camera-wide veto. A dominant
        # camera must still participate when it has usable synced coverage;
        # its score and rejected-window reasons remain in diagnostics.
        filtered.append({**source, "director_segment_score": quality.get("score"),
                         "director_segment_moving": bool(quality.get("moving"))})
    # The one hard rule: never cut to a handheld camera while it is moving
    # (pans, re-framing, walking) when another camera covers the moment
    # steadily. Only this slot is skipped; the camera keeps its other slots.
    steady = [source for source in filtered if not source.get("director_segment_moving")]
    if steady and len(steady) < len(filtered):
        for source in filtered:
            if source.get("director_segment_moving"):
                stats = selection_stats.setdefault(_source_id(source), _selection_stats_for_source(source, start, end))
                stats["camera_moving_skipped"] = int(stats.get("camera_moving_skipped") or 0) + 1
        filtered = steady
    return filtered


def _choose_source(
    sources: list[dict[str, Any]],
    previous_source: str | None,
    usage_counts: dict[str, int] | None = None,
    selection_stats: dict[str, dict[str, Any]] | None = None,
    role_weights: dict[str, float] | None = None,
) -> dict[str, Any]:
    usage_counts = usage_counts or {}
    role_weights = role_weights or DEFAULT_CAMERA_ROLE_WEIGHTS
    usable_sources = [source for source in sources if float(role_weights.get(_source_role(source), role_weights.get("handheld", 0.3))) > 0.0]
    if not usable_sources:
        usable_sources = sources
    candidates = [source for source in usable_sources if _source_id(source) != previous_source] if len(usable_sources) > 1 else usable_sources
    if not candidates:
        candidates = usable_sources
    selection_stats = selection_stats or {}
    role_source_ids = {_source_id(source): _source_role(source) for source in usable_sources}

    def score(source: dict[str, Any]) -> tuple[float, float, int, float, float, str]:
        role = _source_role(source)
        target_share = max(0.001, float(role_weights.get(role, role_weights.get("handheld", 0.3))))
        chosen_seconds = float((selection_stats.get(_source_id(source)) or {}).get("chosen_seconds") or 0.0)
        role_chosen_seconds = sum(
            float((selection_stats.get(source_id) or {}).get("chosen_seconds") or 0.0)
            for source_id, source_role in role_source_ids.items() if source_role == role
        )
        covered_seconds = max(1.0, float((selection_stats.get(_source_id(source)) or {}).get("covered_seconds") or 0.0))
        director_bonus = float(source.get("director_segment_score") or 1.0) if role == "handheld" else 1.0
        camera_balance = role_chosen_seconds / target_share - _camera_preference_score(source) - 2*float(source.get('smile_segment_score') or 0)
        return (camera_balance, chosen_seconds / covered_seconds, usage_counts.get(_source_id(source), 0), -director_bonus, -float(source.get("confidence") or 0.0), _source_id(source))

    return sorted(candidates, key=score)[0]


def _choose_source_avoiding_identical_framing(
    sources: list[dict[str, Any]],
    previous_source: str | None,
    previous_framing: dict[str, Any] | None,
    usage_counts: dict[str, int],
    selection_stats: dict[str, dict[str, Any]],
    role_weights: dict[str, float],
    segment_start: float,
    segment_end: float,
    segment_index: int,
    spherical_landmarks: dict[str, dict[str, float]],
    use_recorded_360: bool,
    recorded_moves: list[dict[str, Any]],
    forced_alternatives: set[str] | None = None,
    variation_seed: str = "",
    prefer_battery_camera: bool = False,
    preferred_camera_ids: set[str] | None = None,
    camera_target_weights: dict[str, float] | None = None,
    allocation_window_seconds: float | None = None,
    allocation_segment_seconds: float | None = None,
) -> dict[str, Any]:
    """Pick the best source while avoiding consecutive near-identical framing (Issue C).

    Consecutive segments from the same source are only acceptable when their framing
    differs meaningfully: for 360 sources the shot type must differ; for non-360 sources
    the same source is already barred by _choose_source.  When the best candidate would
    produce near-identical framing to the previous segment, the next-best candidate that
    does not is preferred.  If no alternative exists the best candidate is kept.
    """
    # Build a ranked list of all candidates. The YouTube rule is strict:
    # whenever another covered camera exists, the immediately previous camera
    # is not eligible. Repeating it is allowed only when it is the sole
    # covered source for this interval. This applies equally to 360 sources;
    # passthrough and Reel use separate paths and are untouched.
    usage_counts_copy = dict(usage_counts)
    role_weights_copy = dict(role_weights)
    preferred_camera_ids = preferred_camera_ids or set()
    camera_target_weights = camera_target_weights or {}
    allocation_window_seconds = max(1.0, float(allocation_window_seconds or 1.0))
    allocation_segment_seconds = max(1.0 / EDIT_FPS, float(allocation_segment_seconds or 1.0 / EDIT_FPS))
    role_source_ids = {_source_id(source): _source_role(source) for source in sources}
    ranked: list[dict[str, Any]] = []
    # Produce a sorted list by calling _choose_source iteratively isn't clean; instead
    # replicate the sort key inline.
    def score(src: dict[str, Any]) -> tuple:
        role = _source_role(src)
        target_share = max(0.001, float(camera_target_weights.get(_camera_id(src), role_weights_copy.get(role, role_weights_copy.get("handheld", 0.3)))))
        chosen_seconds = float((selection_stats.get(_source_id(src)) or {}).get("chosen_seconds") or 0.0)
        role_chosen_seconds = sum(
            float((selection_stats.get(source_id) or {}).get("chosen_seconds") or 0.0)
            for source_id, source_role in role_source_ids.items() if source_role == role
        )
        camera_chosen_seconds = sum(
            float((selection_stats.get(source_id) or {}).get("chosen_seconds") or 0.0)
            for source_id in role_source_ids
            if _camera_id(next(item for item in sources if _source_id(item) == source_id)) == _camera_id(src)
        )
        covered_seconds = max(1.0, float((selection_stats.get(_source_id(src)) or {}).get("covered_seconds") or 0.0))
        director_bonus = float(src.get("director_segment_score") or 1.0) if role == "handheld" else 1.0
        battery_bonus = 1 if prefer_battery_camera and _is_battery_camera(src) else 0
        singing_bonus = 1 if _camera_id(src) in preferred_camera_ids else 0
        # Compare the projected camera share with the configured quota before
        # applying editorial tie-breakers. The previous score only compared
        # accumulated seconds, so a long 360 hold could overshoot its quota
        # and the next short cuts had no way to compensate cleanly.
        projected_share = (camera_chosen_seconds + allocation_segment_seconds) / allocation_window_seconds
        quota_ratio = projected_share / target_share
        return (
            quota_ratio - (.08*float(src.get('smile_segment_score') or 0) if not preferred_camera_ids or _camera_id(src) in preferred_camera_ids else 0) + (int(stable_fingerprint({"seed": variation_seed, "slot": segment_index, "camera": _camera_id(src)})[:8], 16) / 0xffffffff * .04 if variation_seed else 0),
            -singing_bonus,
            role_chosen_seconds / max(0.001, float(role_weights_copy.get(role, 0.3))),
            -battery_bonus,
            chosen_seconds / covered_seconds,
            usage_counts_copy.get(_source_id(src), 0),
            -director_bonus,
            -float(src.get("confidence") or 0.0),
            _source_id(src),
        )

    usable = [
        src for src in sources
        if float(role_weights_copy.get(_source_role(src), role_weights_copy.get("handheld", 0.3))) > 0.0
        and float(camera_target_weights.get(_camera_id(src), 1.0)) > 0.0
    ] or list(sources)
    if forced_alternatives:
        hard_alternatives = [src for src in usable if _camera_id(src) in forced_alternatives]
    else:
        hard_alternatives = usable
    alternatives = [src for src in hard_alternatives if _source_id(src) != previous_source]
    ranked = sorted(alternatives or hard_alternatives or usable, key=score)

    if not ranked:
        return _choose_source(sources, previous_source, usage_counts, selection_stats, role_weights)

    for candidate in ranked:
        framing = _predict_framing(candidate, segment_start, segment_end, segment_index, spherical_landmarks, use_recorded_360, recorded_moves)
        if previous_framing is None or not _framing_nearly_identical(framing, previous_framing):
            return candidate

    # All candidates produce identical framing — fall back to the best-ranked one.
    return ranked[0]


def _predict_framing(
    source: dict[str, Any],
    segment_start: float,
    segment_end: float,
    segment_index: int,
    spherical_landmarks: dict[str, dict[str, float]],
    use_recorded_360: bool,
    recorded_moves: list[dict[str, Any]],
) -> dict[str, Any]:
    """Return a framing descriptor for what this source would look like as the next segment."""
    role = _source_role(source)
    if role == "360":
        if use_recorded_360:
            recorded = recorded_move_covering(recorded_moves, segment_start, segment_end)
            if recorded:
                return {"source": _source_id(source), "type": "recorded_move", "take": recorded.get("name") or ""}
        shots = _available_spherical_shots(spherical_landmarks)
        # We cannot predict usage at this point without side-effects; use the shot order
        # position as a proxy (it will be weighted the same way).
        shot_type = str(shots[0].get("type") or "") if shots else "unknown"
        return {"source": _source_id(source), "type": "spherical", "shot": shot_type}
    # For non-360 sources, the source identity alone determines "sameness" since
    # ken_burns seeds differ by index and iPhone/Sony framing changes continuously.
    return {"source": _source_id(source), "type": role}


def _framing_descriptor(source: dict[str, Any], segment: dict[str, Any]) -> dict[str, Any]:
    """Return the actual framing descriptor for a segment that has been fully built."""
    role = _source_role(source)
    shot = segment.get("spherical_shot")
    if shot and role == "360":
        shot_type = str(shot.get("type") or "")
        if shot_type == "recorded_move":
            return {"source": _source_id(source), "type": "recorded_move", "take": shot.get("recorded_take") or ""}
        return {"source": _source_id(source), "type": "spherical", "shot": shot_type,
                "yaw": float(shot.get("yaw") or 0.0), "fov": float(shot.get("fov") or 100.0)}
    return {"source": _source_id(source), "type": role}


def _framing_nearly_identical(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """Return True when two framing descriptors represent consecutively identical shots.

    Rules:
    - Different source → never identical.
    - Same source, non-360 role → identical (same camera, same framing, no motion).
    - Same source, 360 recorded_move → never identical (curves are always different).
    - Same source, 360 spherical: identical when same shot type AND yaw within 5° AND fov within 10%.
    """
    if a.get("source") != b.get("source"):
        return False
    role_a = a.get("type")
    role_b = b.get("type")
    # recorded_move takes always differ (continuous curve changes)
    if role_a == "recorded_move" or role_b == "recorded_move":
        return False
    if role_a == "spherical" and role_b == "spherical":
        if a.get("shot") != b.get("shot"):
            return False
        yaw_a = float(a.get("yaw") or 0.0)
        yaw_b = float(b.get("yaw") or 0.0)
        yaw_delta = abs(((yaw_a - yaw_b + 180.0) % 360.0) - 180.0)
        fov_a = float(a.get("fov") or 100.0)
        fov_b = float(b.get("fov") or 100.0)
        fov_ratio = abs(fov_a - fov_b) / max(fov_a, fov_b, 1.0)
        return yaw_delta < 5.0 and fov_ratio < 0.10
    # Same non-360 source back-to-back (the _choose_source candidate filter already
    # mostly prevents this; this catches edge cases where only one source is available).
    return role_a == role_b


def _filler_plan_segment(window: dict[str, Any], start: float, end: float, title: str) -> dict[str, Any]:
    """A plan segment showing an unsynced filler window over the music."""
    start = _round_to_frame(start)
    end = max(start + 1.0 / EDIT_FPS, _round_to_frame(end))
    conditions = window.get("conditions") or {}
    return {
        "title": title,
        "clip_path": window["clip_path"],
        "source_path": window["source_path"],
        "clip_start_sec": float(window["start_sec"]),
        "master_start_sec": start,
        "duration_sec": max(1.0 / EDIT_FPS, end - start),
        "clip_offset_sec": start - float(window["start_sec"]),
        "confidence": 0.0,
        "filename": window["filename"],
        "projection": None,
        "camera_id": _camera_id({"source_path": window["source_path"], "filename": window["filename"], "projection": None}),
        "available_camera_ids": [],
        "camera_alternative_available": False,
        "editorial_subject": str(window.get("shot") or "filler"),
        "filler": True,
        "filler_shot": window.get("shot"),
        "filler_conditions": {key: conditions.get(key) for key in ("time", "place", "rain", "fire")},
        "filler_score": window.get("score"),
        "filler_key": window.get("key"),
    }


def _filler_plan_summary(bank: dict[str, Any] | None, segments: list[dict[str, Any]]) -> dict[str, Any]:
    if not bank:
        return {"enabled": False}
    return {
        "enabled": bool(bank.get("enabled")),
        "model": bool(bank.get("model")),
        "conditions": bank.get("conditions") or {},
        "compatible_windows": len(bank.get("windows") or []),
        "rejected_windows": bank.get("rejected") or {},
        "used_segments": sum(1 for segment in segments if segment.get("filler")),
        "used_seconds": round(sum(float(segment.get("duration_sec") or 0.0) for segment in segments if segment.get("filler")), 3),
    }


def _segment_from_source(
    source: dict[str, Any], start: float, end: float, title: str, *, platform: str = "youtube"
) -> dict[str, Any]:
    offset = float(source.get("offset_sec") or 0.0)
    if platform == "youtube" and source.get("offset_ranges"):
        matches = [
            item[2]
            for item in _clip_master_ranges(source, platform)
            if item[0] <= start and item[1] >= min(end, start + 1.0 / EDIT_FPS)
        ]
        if matches:
            offset = matches[0]
    start = _round_to_frame(start)
    end = max(start + 1.0 / EDIT_FPS, _round_to_frame(end))
    return {
        "title": title,
        "clip_path": source["path"],
        "source_path": source.get("source_path") or source["path"],
        "clip_start_sec": max(0.0, start - offset),
        "master_start_sec": start,
        "duration_sec": max(1.0 / EDIT_FPS, end - start),
        "clip_offset_sec": offset,
        "confidence": float(source.get("confidence") or 0.0),
        "filename": source.get("filename") or Path(str(source["path"])).name,
        "projection": source.get("projection"),
        # Store the identity next to the exact render path.  This prevents a
        # later plan transformation from carrying a camera label over to a
        # different source.
        "camera_id": _camera_id(source),
        "source_id": _source_id(source),
        "reel_framing": source.get("reel_framing"),
        "director_quality": source.get("director_quality"),
    }


def _camera_role_weights(settings: dict[str, Any] | None) -> dict[str, float]:
    raw = (settings or {}).get("camera_role_weights") or {}
    weights = {**DEFAULT_CAMERA_ROLE_WEIGHTS}
    for key in weights:
        try:
            weights[key] = max(0.0, float(raw.get(key, weights[key])))
        except (TypeError, ValueError):
            pass
    total = sum(weights.values()) or 1.0
    return {key: value / total for key, value in weights.items()}


def _camera_target_weights(sources: list[dict[str, Any]], role_weights: dict[str, float], settings: dict[str, Any] | None = None) -> dict[str, float]:
    """Expand configured role targets into physical-camera targets.

    The UI historically stores role weights, while a role can contain several
    physical cameras. Splitting a role target across its cameras prevents one
    camera from consuming the whole role allocation and makes the configured
    percentage auditable in the final manifest.
    """
    settings = settings or {}
    explicit = settings.get("camera_weights") or {}
    cameras: dict[str, str] = {}
    for source in sources:
        cameras[_camera_id(source)] = _source_role(source)
    if not cameras:
        return {}
    targets: dict[str, float] = {}
    for camera_id, role in cameras.items():
        raw = explicit.get(camera_id, explicit.get(str(camera_id).lower())) if isinstance(explicit, dict) else None
        try:
            if raw is not None:
                value = float(raw)
                targets[camera_id] = value / 100.0 if value > 1.0 else max(0.0, value)
                continue
        except (TypeError, ValueError):
            pass
        same_role = sum(1 for item in cameras.values() if item == role)
        targets[camera_id] = float(role_weights.get(role, 0.0)) / max(1, same_role)
    total = sum(targets.values()) or 1.0
    normalized = {camera_id: value / total for camera_id, value in targets.items()}
    # Dedicated percussion inputs share 8% when other cameras cover the song.
    # The cross-camera subject cooldown still applies to 360 drummer poses.
    drums = {_camera_id(source) for source in sources
             if _source_role(source) != "360" and _editorial_subject(source) == "drummer"}
    drum_total = sum(normalized.get(camera, 0) for camera in drums)
    other_total = sum(value for camera, value in normalized.items() if camera not in drums)
    if drum_total > .08 and other_total > 0:
        normalized = {camera: value * (.08 / drum_total if camera in drums else .92 / other_total)
                      for camera, value in normalized.items()}
    return normalized


def _editorial_subject(source: dict[str, Any], shot: dict[str, Any] | None = None) -> str:
    """Read authored identities, never infer a drummer from a camera role."""
    raw = str((shot or {}).get("subject") or (shot or {}).get("type")
              or source.get("camera_subject") or source.get("subject") or "").strip().lower()
    aliases = {"bateria": "drummer", "batería": "drummer", "drums": "drummer",
               "cantante": "singer", "voz": "singer", "pianista": "pianist",
               "keys": "pianist", "guitarrista": "guitarist", "bajista": "bassist",
               "drum": "drummer", "drummer": "drummer", "piano": "pianist", "keyboard": "pianist",
               "guitar": "guitarist", "bass": "bassist", "vocals": "singer", "vocal": "singer"}
    raw = aliases.get(raw, raw)
    return "" if raw in {"", "unknown", "general", "full_stage", "audience_stage_wide", "planet", "recorded_move"} else raw


def _flat_motion_camera(source: dict[str, Any]) -> bool:
    """Recognize flat fixed/phone inputs without changing quota roles.

    Older projects labelled phones handheld during ingest. Retain that saved
    role for quota accounting, but let these inputs use conservative motion.
    Filename hints only expand eligibility; absent subject evidence the
    solver still emits a full hold or tiny central zoom.
    """
    if _source_role(source) == "360":
        return False
    if _flat_camera_motion_enabled(source):
        return True
    model = " ".join(str(source.get(key) or "") for key in ("camera_make", "camera_model", "device_type", "camera_type" )).lower()
    if any(word in model for word in ("iphone", "phone", "mobile", "pixel", "samsung")):
        return True
    name = str(source.get("filename") or Path(str(source.get("source_path") or source.get("path") or "")).name)
    return bool(re.match(r"^(?:IMG_\d+|VID_\d{8}_\d{6})(?:-\d+)?\.(?:mov|mp4)$", name, re.IGNORECASE))


def _source_role(source: dict[str, Any]) -> str:
    """Classify a source without letting a phone filename become a 360 camera.

    Explicit authoring metadata wins. Projection is only an inferred 360
    signal, so a source explicitly marked as an iPhone/static phone remains a
    flat camera even when an ingest/proxy layer attached a 360-like extension.
    """
    explicit_role = str(source.get("camera_role") or "").strip().lower()
    if explicit_role in {"360", "fixed_rear", "handheld"}:
        return explicit_role
    if source.get("raw_360") is True:
        return "360"
    if source.get("is_static_camera") is True or source.get("static_camera") is True:
        return "fixed_rear"
    camera_type = str(source.get("camera_type") or source.get("device_type") or "").lower()
    if camera_type in {"iphone", "phone", "mobile", "smartphone", "static"}:
        return "fixed_rear"
    projection = str(source.get("projection") or "").lower()
    if projection in {"equirect", "raw_insv"}:
        return "360"
    return "handheld"


def _flat_camera_motion_enabled(source: dict[str, Any]) -> bool:
    """Return whether a source is eligible for 2D crop/pan motion."""
    if _source_role(source) == "360":
        return False
    if _source_role(source) == "fixed_rear":
        return True
    if source.get("is_static_camera") is True or source.get("static_camera") is True:
        return True
    camera_type = str(source.get("camera_type") or source.get("device_type") or "").lower()
    if camera_type in {"iphone", "phone", "mobile", "smartphone", "static"}:
        return True
    value = str(source.get("filename") or source.get("path") or source.get("source_path") or "").lower()
    return any(token in value for token in ("iphone", "img_", "phone", "mobile"))


def _tracked_flat_target(
    source: dict[str, Any],
    clip_start_sec: float,
    duration_sec: float,
    samples_cache: dict[str, list[dict[str, Any]]],
) -> tuple[float, float]:
    """Choose a musician-safe target for a flat camera motion recipe."""
    profile = source.get("reel_framing") or {}
    box = subject_box_for_window(profile, clip_start_sec, duration_sec) if profile else None
    if box:
        center_x = max(0.25, min(0.75, (float(box["x1"]) + float(box["x2"])) / 2.0))
        center_y = max(0.35, min(0.65, (float(box["y1"]) + float(box["y2"])) / 2.0))
        return center_x, center_y
    return _visible_iphone_target(source, clip_start_sec, duration_sec, samples_cache)


def _camera_distribution(selection_stats: list[dict[str, Any]], target_weights: dict[str, float] | None = None) -> list[dict[str, Any]]:
    total = sum(float(item.get("chosen_seconds") or 0.0) for item in selection_stats) or 1.0
    grouped: dict[str, dict[str, Any]] = {}
    for item in selection_stats:
        camera_id = _camera_id(item)
        entry = grouped.setdefault(camera_id, {"camera_id": camera_id, "filename": item.get("filename"), "role": item.get("role"), "chosen_seconds": 0.0})
        entry["chosen_seconds"] += float(item.get("chosen_seconds") or 0.0)
    rows = [
        {
            **entry,
            "configured_percent": round(float((target_weights or {}).get(camera_id, entry.get("configured_weight", 0.0))) * 100.0, 2),
            "chosen_seconds": round(float(entry["chosen_seconds"]), 3),
            "actual_percent": round(float(entry["chosen_seconds"]) / total * 100.0, 2),
            "quota_gap_percent": round(
                float(entry["chosen_seconds"]) / total * 100.0
                - float((target_weights or {}).get(camera_id, entry.get("configured_weight", 0.0))) * 100.0,
                2,
            ),
        }
        for camera_id, entry in grouped.items()
    ]
    if rows and any(row["chosen_seconds"] > 0 for row in rows):
        row = max(rows, key=lambda item: item["chosen_seconds"])
        row["actual_percent"] = round(row["actual_percent"] + 100.0 - sum(item["actual_percent"] for item in rows), 2)
        row["quota_gap_percent"] = round(row["actual_percent"] - row["configured_percent"], 2)
    return rows


def _singing_camera_assignments(segments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "start_sec": round(float(segment.get("master_start_sec") or 0.0), 3),
            "end_sec": round(float(segment.get("master_start_sec") or 0.0) + float(segment.get("duration_sec") or 0.0), 3),
            "camera_id": segment.get("camera_id"),
            "source": segment.get("filename") or Path(str(segment.get("clip_path") or "")).name,
            "sung": bool(segment.get("singing_detected")),
        }
        for segment in segments
        if segment.get("singing_detected")
    ]


def _is_singing_window(coverage: dict[str, Any], start: float, end: float) -> bool:
    return any(
        float(item.get("start_sec") or 0.0) < end and float(item.get("end_sec") or 0.0) > start
        for item in (coverage.get("singing_segments") or [])
    )


def _preferred_singing_camera_ids(sources: list[dict[str, Any]], singing: bool) -> set[str]:
    if not singing:
        return set()
    return {_camera_id(source) for source in sources if _editorial_subject(source) == "singer" or _source_role(source) == "360"}


def _highlight_subject(coverage, start, end):
    events = [event for event in coverage.get("instrument_highlights", []) if event["start_sec"] < end and event["end_sec"] > start]
    if not events:
        return None
    return max(events, key=lambda event: event.get("score", 0)).get("instrument")


def _preferred_highlight_camera_ids(sources, coverage, start, end):
    subject = _highlight_subject(coverage, start, end)
    if not subject:
        return set()
    return {_camera_id(source) for source in sources if _editorial_subject(source) == subject or _source_role(source) == "360"}


def _is_nikon_source(source: dict[str, Any]) -> bool:
    text = " ".join(
        str(source.get(key) or "")
        for key in ("camera_id", "camera_name", "camera_model", "camera_make", "make", "model", "manufacturer", "filename", "path", "source_path")
    ).lower()
    return "nikon" in text


def _reel_target_for_source(source: dict[str, Any], clip_start_sec: float, duration_sec: float) -> tuple[float, float]:
    """Return a Reel-only safe target for the current source/window.

    Fixed/iPhone recipes consume source-space subject coordinates because the
    Ken Burns solver locks the subject while zooming. Sony receives crop-space
    offsets for the 9:16 renderer, computed from the detected union box.
    """
    profile = source.get("reel_framing") or {}
    box = subject_box_for_window(profile, clip_start_sec, duration_sec)
    if not box:
        box = targeted_subject_box(str(source.get("path") or source.get("source_path") or ""), clip_start_sec, duration_sec)
    if not box:
        # No reliable detection: a centered full-frame fallback is safer than
        # inheriting a stale target from another source or segment.
        return 0.5, 0.5
    center_x = (float(box["x1"]) + float(box["x2"])) / 2.0
    center_y = (float(box["y1"]) + float(box["y2"])) / 2.0
    if _source_role(source) == "fixed_rear":
        return max(0.15, min(0.85, center_x)), max(0.25, min(0.75, center_y))
    # The Reel renderer is 9:16. Compute the normalized crop window in source
    # coordinates, then select the smallest offset that contains the subject
    # plus breathing room. This prevents a subject box at the edge being
    # clipped merely because its centre looks acceptable.
    probe = source.get("probe") or {}
    try:
        aspect = float(probe.get("width") or 16) / max(1.0, float(probe.get("height") or 9))
    except (TypeError, ValueError):
        aspect = 16.0 / 9.0
    output_aspect = 9.0 / 16.0
    crop_w = min(1.0, output_aspect / max(0.01, aspect))
    crop_h = min(1.0, aspect / output_aspect)
    margin_x = min(0.08, crop_w * 0.18)
    margin_y = min(0.08, crop_h * 0.12)
    left_min = max(0.0, float(box["x2"]) + margin_x - crop_w)
    left_max = min(1.0 - crop_w, float(box["x1"]) - margin_x)
    top_min = max(0.0, float(box["y2"]) + margin_y - crop_h)
    top_max = min(1.0 - crop_h, float(box["y1"]) - margin_y)
    left = (left_min + left_max) / 2.0 if left_min <= left_max else max(0.0, min(1.0 - crop_w, center_x - crop_w / 2.0))
    top = (top_min + top_max) / 2.0 if top_min <= top_max else max(0.0, min(1.0 - crop_h, center_y - crop_h / 2.0))
    return round(left / max(0.0001, 1.0 - crop_w), 4), round(top / max(0.0001, 1.0 - crop_h), 4)


def _is_iphone_source(source: dict[str, Any]) -> bool:
    """Return whether a source is the wide iPhone camera used for crop shots."""
    value = str(source.get("filename") or source.get("path") or source.get("source_path") or "").lower()
    return "iphone" in value or "img_" in value


def _is_battery_camera(source: dict[str, Any]) -> bool:
    """Identify the portable/battery camera used for preferred ending shots."""
    return _source_role(source) == "fixed_rear" and _is_iphone_source(source)


def _fixed_subject_confidence(source: dict[str, Any], samples: list[dict[str, Any]], start: float, duration: float) -> float:
    # Cached secondary subjects avoid the dominant, often back-facing operator.
    reliable = [item for item in samples if start - .5 <= float(item.get("t") or 0) <= start + duration + .5
                and item.get("subject_cx") is not None and item.get("subject_cy") is not None
                and float(item.get("subject_area_fraction") or 0) >= .01
                and .25 <= float(item["subject_cx"]) <= .75
                and .35 <= float(item["subject_cy"]) <= .65
                and (float(item.get("area_fraction") or 0) < .08
                     or abs(float(item["subject_cx"]) - float(item.get("cx") or .5)) >= .18
                     or abs(float(item["subject_cy"]) - float(item.get("cy") or .5)) >= .18)]
    return 1.0 if reliable else 0.0


def _visible_fixed_subject_box(
    source: dict[str, Any],
    clip_start_sec: float,
    duration_sec: float,
    samples_cache: dict[str, list[dict[str, Any]]],
    target: tuple[float, float],
) -> dict[str, float] | None:
    """Return a conservative union of reliable source-space subject bounds.

    The MobileNet operator cache may only contain legacy centres. In that case
    auto-framing uses the conservative no-box zoom ceiling. Never invent a
    person rectangle from an area or turn a centre into headroom evidence.
    """
    path = str(source.get("path") or source.get("source_path") or "")
    if path not in samples_cache:
        samples_cache[path] = load_cached_operator_presence(path) if path else []
    bounds = []
    for sample in samples_cache[path]:
        if not (clip_start_sec - .5 <= float(sample.get("t") or 0) <= clip_start_sec + duration_sec + .5):
            continue
        if float(sample.get("subject_area_fraction") or 0) < .01:
            continue
        if (abs(float(sample.get("subject_cx") or -1) - target[0]) > .20
                or abs(float(sample.get("subject_cy") or -1) - target[1]) > .20):
            continue
        try:
            v = [float(sample["subject_" + k]) for k in ("x1", "y1", "x2", "y2")]
        except (KeyError, TypeError, ValueError):
            continue
        if not all(math.isfinite(n) for n in v) or not (0 <= v[0] < v[2] <= 1 and 0 <= v[1] < v[3] <= 1):
            continue
        bounds.append(v)
    if not bounds:
        return None
    return dict(zip(("x1", "y1", "x2", "y2"), (
        min(v[0] for v in bounds), min(v[1] for v in bounds),
        max(v[2] for v in bounds), max(v[3] for v in bounds),
    )))


def _visible_iphone_target(
    source: dict[str, Any],
    clip_start_sec: float,
    duration_sec: float,
    samples_cache: dict[str, list[dict[str, Any]]],
) -> tuple[float, float]:
    """Choose a visible non-operator subject anchor for an iPhone crop.

    The ingest detector's secondary subject is preferred over its dominant
    figure (the latter is often a back-facing operator).  Among candidates it
    slightly prefers the right side, while still accepting singer/drummer/
    bassist positions elsewhere in the frame.
    """
    path = str(source.get("path") or source.get("source_path") or "")
    if path not in samples_cache:
        samples_cache[path] = load_cached_operator_presence(path) if path else []
    def safe(x: float, y: float) -> tuple[float, float]:
        # Keep enough breathing room that the subject cannot be clipped when
        # the close-up reaches its endpoint.
        # Keep automatic fixed-camera framing out of the ceiling/floor bands.
        # A real detected subject is still selected below, but its target is
        # kept inside the useful central composition envelope so the crop
        # cannot spend a shot on lamps or the poorly placed lower edge.
        return (
            max(FIXED_CAMERA_SAFE_TARGET_X[0], min(FIXED_CAMERA_SAFE_TARGET_X[1], float(x))),
            max(FIXED_CAMERA_SAFE_TARGET_Y[0], min(FIXED_CAMERA_SAFE_TARGET_Y[1], float(y))),
        )

    window = [
        sample for sample in samples_cache[path]
        if clip_start_sec - 0.5 <= float(sample.get("t") or 0.0) <= clip_start_sec + duration_sec + 0.5
    ]
    candidates = [
        sample for sample in window
        if sample.get("subject_cx") is not None and sample.get("subject_cy") is not None
    ]
    operator_samples = [
        sample for sample in window
        if float(sample.get("area_fraction") or 0.0) >= 0.08
    ]
    operator = max(operator_samples, key=lambda item: float(item.get("area_fraction") or 0.0), default=None)
    if candidates:
        if operator is not None:
            # Do not accept a secondary box that is still close to the
            # operator; this is the duplicate-detection failure seen in
            # Berlin's lower-left back-facing operator.
            candidates = [
                item for item in candidates
                if abs(float(item.get("subject_cx") or 0.5) - float(operator.get("cx") or 0.5)) >= 0.18
                or abs(float(item.get("subject_cy") or 0.5) - float(operator.get("cy") or 0.5)) >= 0.18
            ]
    if candidates:
        selected = max(
            candidates,
            key=lambda item: float(item.get("subject_area_fraction") or 0.0) + (0.08 if float(item.get("subject_cx") or 0.5) >= 0.5 else 0.0),
        )
        return safe(float(selected.get("subject_cx") or 0.5), float(selected.get("subject_cy") or 0.5))
    # A short/ dark window can have no positive detector result even though
    # neighbouring frames do. Reuse the most recent reliable subject anchor
    # before the window rather than jumping to an inherited top-heavy target.
    prior = [
        sample for sample in samples_cache[path]
        if float(sample.get("t") or 0.0) < clip_start_sec
        and sample.get("subject_cx") is not None
        and sample.get("subject_cy") is not None
        and float(sample.get("subject_area_fraction") or 0.0) >= 0.01
    ]
    if prior:
        selected = max(prior, key=lambda item: float(item.get("t") or 0.0))
        return safe(float(selected.get("subject_cx") or 0.5), float(selected.get("subject_cy") or 0.5))
    for x_key, y_key in (("subject_center_x", "subject_center_y"), ("face_center_x", "face_center_y")):
        if source.get(x_key) is not None and source.get(y_key) is not None:
            return safe(float(source[x_key]), float(source[y_key]))
    if operator is not None:
        # When no independent subject is visible, aim away from the detected
        # operator rather than falling back to the centre (which was the
        # recurrent Berlin failure). Keep the crop vertically composed.
        operator_x = float(operator.get("cx") or 0.5)
        operator_y = float(operator.get("cy") or 0.5)
        # Use a modest opposite-side bias, not an extreme corner: the Berlin
        # operator occupies the lower-left while the stage centre remains the
        # useful subject area. A corner target removed the operator but also
        # threw away the musicians.
        return safe(0.58 if operator_x < 0.5 else 0.42, 0.40 if operator_y >= 0.55 else 0.60)
    return safe(0.5, 0.5)


def _apply_non_music_insert(
    segment: dict[str, Any],
    source: dict[str, Any],
    segment_index: int,
    *,
    force: bool = False,
    preferred_window: dict[str, Any] | None = None,
) -> None:
    """Use a vetted Sony cutaway at occasional internal cut boundaries."""
    if _source_role(source) != "handheld":
        return
    windows = source.get("non_music_windows") or []
    if not windows or (not force and segment_index % 8 != 0):
        return
    duration = float(segment.get("duration_sec") or 0.0)
    eligible = [window for window in windows if float(window.get("end_sec") or 0.0) - float(window.get("start_sec") or 0.0) >= duration]
    # A cutaway containing a single visible musician is unsafe while the
    # master is musically active unless we have evidence that the pictured
    # instrument is actually being played.  The current visual detector does
    # not claim instrument-use certainty, so it rejects such candidates
    # conservatively; audience/ambient/hoguera candidates remain eligible.
    master_path = source.get("non_music_master_path")
    audio_active = False
    # A single dominant musician is never a validated cutaway. This closes
    # the alternate path where a singer close-up was selected by the normal
    # Sony source rotation instead of the periodic bank insertion.
    eligible = [window for window in eligible if not window.get("dominant_person") or window.get("instrument_in_use") is True]
    if master_path:
        from core.non_music import master_audio_is_active
        audio_active = master_audio_is_active(str(master_path), float(segment.get("master_start_sec") or 0.0), duration)
        if audio_active:
            safe_eligible = [window for window in eligible if not window.get("dominant_person") or window.get("instrument_in_use") is True]
            source["non_music_audio_rejected"] = int(source.get("non_music_audio_rejected") or 0) + (len(eligible) - len(safe_eligible))
            eligible = safe_eligible
    if not eligible:
        return
    if preferred_window is not None:
        preferred_start = float(preferred_window.get("start_sec") or 0.0)
        window = next((item for item in eligible if abs(float(item.get("start_sec") or 0.0) - preferred_start) < 0.001), None)
        if window is None:
            return
    else:
        window = eligible[(segment_index // 8) % len(eligible)]
    segment["clip_start_sec"] = round(float(window["start_sec"]) + 0.25, 6)
    segment["non_music_insert"] = True
    segment["non_music_reason"] = window.get("reason") or "non-musical visual candidate"
    segment["non_music_score"] = float(window.get("score") or 0.0)
    segment["non_music_audio_checked"] = bool(master_path)
    segment["non_music_audio_active"] = audio_active
    segment["non_music_visual_audio_safe"] = not bool(audio_active and window.get("dominant_person") and window.get("instrument_in_use") is not True)


def _sony_non_music_filler(
    sources: list[dict[str, Any]],
    segment: dict[str, Any],
    segment_index: int,
    history: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Use a varied Sony ambient candidate with a real 180-second cooldown."""
    history = history if history is not None else []
    duration = float(segment.get("duration_sec") or 0.0)
    master_start = float(segment.get("master_start_sec") or 0.0)
    candidates: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
    for source in sources:
        if _source_role(source) != "handheld":
            continue
        for window in source.get("non_music_windows") or []:
            if float(window.get("end_sec") or 0.0) - float(window.get("start_sec") or 0.0) < duration:
                continue
            frame_key = f"{_source_id(source)}|{float(window.get('start_sec') or 0.0):.3f}"
            if any(
                item.get("frame_key") == frame_key
                and (
                    abs(master_start - float(item.get("master_start_sec") or 0.0)) < 180.0
                    or item is history[-1]
                )
                for item in history
            ):
                continue
            candidates.append((frame_key, source, window))
    if not candidates:
        return None
    # Stable pseudo-random ordering gives variety while keeping an export
    # reproducible.  The history filter above enforces both the no-consecutive
    # repeat rule and the three-minute real-time cooldown.
    ordered = sorted(
        candidates,
        key=lambda item: stable_fingerprint({"segment": segment_index, "frame": item[0]}),
    )
    frame_key, source, window = ordered[0]
    replacement = _segment_from_source(
        source,
        float(segment.get("master_start_sec") or 0.0),
        float(segment.get("master_start_sec") or 0.0) + float(segment.get("duration_sec") or 0.0),
        str(segment.get("title") or t("full_video")),
        platform="youtube",
    )
    _apply_non_music_insert(replacement, source, segment_index, force=True, preferred_window=window)
    if not replacement.get("non_music_insert"):
        return None
    history.append({"frame_key": frame_key, "master_start_sec": master_start})
    LOGGER.info(
        "Sony gap filler selected master_start=%.3f frame=%s source_start=%.3f history=%s",
        master_start,
        frame_key,
        float(window.get("start_sec") or 0.0),
        len(history),
    )
    replacement["sony_gap_fill"] = True
    replacement["sony_gap_fill_from"] = "iphone_only_coverage"
    replacement["non_music_frame_key"] = frame_key
    replacement["non_music_source_start_sec"] = float(window.get("start_sec") or 0.0)
    return replacement


def _apply_operator_avoidance(segment: dict[str, Any], source: dict[str, Any], samples_cache: dict[str, list[dict[str, Any]]]) -> None:
    """Nudge a segment's framing away from a detected camera operator, if any.

    Reads cached per-clip detections only (never runs detection here — that
    happens once during ingest); Sony (handheld) is skipped entirely.
    """
    role = _source_role(source)
    if role not in {"360", "fixed_rear"}:
        return
    # A landmark preview has no segment timestamp, so it cannot reproduce a
    # time-varying operator-avoidance yaw shift. Keep 360 landmark coordinates
    # identical in the plan, preview, and renderer; fixed-rear framing keeps
    # the avoidance adjustment.
    if role == "360":
        return
    analysis_path = str(source.get("path") or "")
    if not analysis_path:
        return
    if analysis_path not in samples_cache:
        samples_cache[analysis_path] = load_cached_operator_presence(analysis_path)
    samples = samples_cache[analysis_path]
    if not samples:
        return
    current_yaw = float((segment.get("spherical_shot") or {}).get("yaw") or 0.0)
    adjustment = avoidance_for_segment(role, samples, float(segment["clip_start_sec"]), float(segment["duration_sec"]), current_yaw)
    if not adjustment:
        return
    segment["operator_avoidance"] = adjustment
    if adjustment["type"] == "yaw_shift":
        shot = segment.get("spherical_shot")
        if not shot:
            return
        shift = float(adjustment["yaw_deg"])
        shot["yaw"] = (float(shot.get("yaw") or 0.0) + shift) % 360.0
        for sample in shot.get("curve") or []:
            sample["yaw"] = (float(sample.get("yaw") or 0.0) + shift) % 360.0
    elif adjustment["type"] == "zoom_crop":
        # Do not replace an animated iPhone recipe with a static crop: that
        # was the regression that made recent previews lose their zoom-out.
        # The dominant detection is the likely back-facing operator; when an
        # alternate subject exists, keep that fact for downstream diagnostics
        # and retain the animated target recipe.
        segment["operator_avoidance"] = adjustment
        if not (segment.get("motion") or {}).get("type") == "ken_burns":
            segment["motion"] = {"type": "zoom_crop", "zoom": adjustment["zoom"], "cx": adjustment["cx"], "cy": adjustment["cy"]}


def _pan_for_target(zoom: float, target: float) -> float:
    if zoom <= 1.001:
        return 0.5
    return max(0.0, min(1.0, (zoom * target - 0.5) / (zoom - 1.0)))


def _minimum_pan_y_for_top_edge(zoom: float, top_limit: float = IPHONE_CROP_TOP_LIMIT) -> float:
    """Minimum crop-space Y needed to keep the crop's top edge below a limit."""
    zoom = max(1.0, float(zoom))
    return max(0.0, min(1.0, float(top_limit) + 0.5 / zoom))


def _clamp_pan_y_for_top_edge(pan_y: float, zoom: float, top_limit: float = IPHONE_CROP_TOP_LIMIT) -> float:
    return max(_minimum_pan_y_for_top_edge(zoom, top_limit), min(1.0, float(pan_y)))


def _minimum_zoom_for_target(target: float) -> float:
    edge = min(max(0.01, float(target)), 1.0 - max(0.01, float(target)))
    return max(1.0, 0.5 / edge)


def _full_frame_static_motion() -> dict[str, Any]:
    """Return the low-aggression fixed-camera recipe used with good coverage."""
    return {
        "type": "ken_burns",
        "movement": "full_static",
        "speed": "static",
        "speed_factor": 1.0,
        "lock_target": False,
        "target_x": 0.5,
        "target_y": 0.5,
        "zoom_start": 1.0,
        "zoom_end": 1.0,
        "pan_x_start": 0.5,
        "pan_x_end": 0.5,
        "pan_y_start": 0.5,
        "pan_y_end": 0.5,
        "pan_x": 0.5,
        "pan_y": 0.5,
        "top_edge_limit": IPHONE_CROP_TOP_LIMIT,
        "vertical_motion": "static",
    }


def _gentle_fixed_camera_motion(
    index: int,
    target_x: float = 0.5,
    target_y: float = 0.5,
    *,
    variation_seed: str = "",
) -> dict[str, Any]:
    """One centred, barely perceptible move from/to the full frame.

    When another camera covers the interval, the crop stays deliberately
    centred so a weak detector cannot force a subject into a corner. The
    tracked target is retained in the recipe for auditability and is used by
    the stronger low-coverage recipe below.
    """
    rng = random.Random(stable_fingerprint({
        "fixed_camera_motion": index,
        "variation_seed": str(variation_seed or ""),
    }))
    zoom_fraction = (
        rng.uniform(0.08, 0.18)
        if variation_seed
        else FIXED_CAMERA_GENTLE_ZOOM_FRACTION
    )
    zoom = round(1.0 + zoom_fraction, 3)
    zoom_in = rng.choice((True, False)) if variation_seed else index % 2 == 0
    return {
        "type": "ken_burns",
        "movement": "zoom_in_center" if zoom_in else "zoom_out_center",
        "speed": "very_slow",
        "speed_factor": MOTION_SPEEDS[0][1],
        "lock_target": True,
        "centered": False,
        "target_x": round(max(FIXED_CAMERA_SAFE_TARGET_X[0], min(FIXED_CAMERA_SAFE_TARGET_X[1], float(target_x))), 4),
        "target_y": round(max(FIXED_CAMERA_SAFE_TARGET_Y[0], min(FIXED_CAMERA_SAFE_TARGET_Y[1], float(target_y))), 4),
        "zoom_start": 1.0 if zoom_in else zoom,
        "zoom_end": zoom if zoom_in else 1.0,
        "pan_x_start": 0.5 if zoom_in else _pan_for_target(zoom, target_x),
        "pan_x_end": _pan_for_target(zoom, target_x) if zoom_in else 0.5,
        "pan_y_start": 0.5 if zoom_in else _pan_for_target(zoom, target_y),
        "pan_y_end": _pan_for_target(zoom, target_y) if zoom_in else 0.5,
        "pan_x": 0.5 if zoom_in else _pan_for_target(zoom, target_x),
        "pan_y": 0.5 if zoom_in else _pan_for_target(zoom, target_y),
        "top_edge_limit": IPHONE_CROP_TOP_LIMIT,
        "vertical_motion": "static",
        "enforce_top_edge": False,
        "zoom_path_fraction": FIXED_CAMERA_GENTLE_ZOOM_FRACTION,
    }


def _default_shot_motion_enabled(variation_seed: str, index: int, camera: str) -> bool:
    """Stable per-shot variety; most generated shots start without motion.

    Motion is a plan decision made ONCE during initial generation, never
    rerandomized when the user opens, edits, or switches a camera.
    """
    key = stable_fingerprint({"motion_variety_v1": variation_seed, "index": index, "camera": camera})
    return int(key[:8], 16) % 7 in (1, 3, 6)


def _ken_burns_motion(
    index: int, target_x: float = 0.5, target_y: float = 0.5, *,
    allow_static: bool = True, force_full_zoom: bool = False, force_close: bool = False,
    duration: float = 4.0, variation_seed: str = "", previous_movement: str = "",
    subject_confidence: float = 1.0, gentle: bool = False, style: str = "tranquilo",
    subject_box: dict[str, float] | None = None,
) -> dict[str, Any]:
    return fixed_camera_motion(
        index, target_x, target_y, duration=duration, seed=variation_seed,
        previous=previous_movement, confidence=subject_confidence, allow_static=allow_static,
        preferred="full_zoom_in" if force_full_zoom else "", gentle=gentle, style=style,
        subject_box=subject_box,
    )


def _motion_active_axes(motion: dict[str, Any]) -> list[str]:
    """Return the moving axes in a ken-burns recipe, for audit/tests."""
    axes: list[str] = []
    if float(motion.get("zoom_start", 1.0)) != float(motion.get("zoom_end", 1.0)):
        axes.append("zoom")
    # These pan values are derived crop coordinates that keep the selected
    # subject locked while zooming; they are not a second authored movement.
    if (motion.get("lock_target") or motion.get("targeted")) and "zoom" in axes:
        return axes
    if float(motion.get("pan_x_start", motion.get("pan_x", 0.5))) != float(motion.get("pan_x_end", motion.get("pan_x", 0.5))):
        axes.append("pan_x")
    if float(motion.get("pan_y_start", motion.get("pan_y", 0.5))) != float(motion.get("pan_y_end", motion.get("pan_y", 0.5))):
        axes.append("pan_y")
    return axes


def _valid_motion_recipe(motion: dict[str, Any]) -> bool:
    kind = str(motion.get("movement") or "")
    if kind not in MOTION_CATALOG:
        return False
    try:
        values = [float(motion.get(key, default)) for key, default in (
            ("zoom_start", 1.0), ("zoom_end", 1.0), ("pan_x_start", .5),
            ("pan_x_end", .5), ("pan_y_start", .5), ("pan_y_end", .5))]
        if not all(math.isfinite(value) for value in values):
            return False
        axes = _motion_active_axes(motion)
    except (TypeError, ValueError):
        return False
    if kind == "full_static":
        return axes == []
    if kind in ZOOM_MOVES:
        return axes == ["zoom"]
    if kind in HORIZONTAL_MOVES:
        return axes == ["pan_x"]
    if kind in VERTICAL_MOVES:
        return axes == ["pan_y"]
    return axes == ["pan_x", "pan_y"]


def _validate_motion_segments(segments: list[dict[str, Any]]) -> None:
    """Fail edit-plan creation rather than export a mixed-motion segment."""
    for index, segment in enumerate(segments):
        motion = segment.get("motion") or {}
        if motion.get("type") == "ken_burns" and not _valid_motion_recipe(motion):
            raise ValueError(f"Invalid combined camera motion in segment {index}")


def _camera_id_from_render_path(segment: dict[str, Any]) -> str:
    """Derive the camera identity from the source that will actually render.

    This deliberately ignores ``segment['camera_id']``.  The old plan writer
    could preserve an iPhone label while replacing the path with the 360
    proxy, making all downstream camera statistics false.
    """
    return _camera_id({
        "source_path": segment.get("source_path") or segment.get("clip_path"),
        "filename": segment.get("filename"),
        "projection": segment.get("projection"),
    })


IDENTITY_FIELDS = ("camera_id", "camera_name", "camera", "camera_label", "camera_model", "camera_make", "make", "model", "manufacturer")


def registered_video_sources(project: Project) -> list[dict[str, Any]]:
    """Resolve identities from ingest, never from a neighbouring edited shot."""
    return [{**record, "source_path": record.get("path"),
             "path": (record.get("normalized") or {}).get("path") or record.get("path"),
             "projection": record.get("projection") or (record.get("probe") or {}).get("projection")}
            for record in project.data.get("inputs", {}).get("videos", [])]


def bind_segment_source(segment: dict[str, Any], source: dict[str, Any]) -> dict[str, Any]:
    """Replace source-scoped identity as one unit; preserve the authored clock."""
    result = dict(segment)
    for key in (*IDENTITY_FIELDS, "source_id", "media_kind"):
        result.pop(key, None)
        if source.get(key) is not None:
            result[key] = source[key]
    result["camera_id"] = _camera_id(source)
    result["source_id"] = _source_id(source)
    return result


def _registered_segment_source(segment, sources):
    source_path = str(segment.get("source_path") or segment.get("clip_path") or "")
    clip_path = str(segment.get("clip_path") or source_path)
    matches = [source for source in sources
               if source_path == str(source.get("source_path") or source.get("path") or "")
               and clip_path in {str(source.get("source_path") or ""), str(source.get("path") or "")}]
    return matches[0] if len(matches) == 1 else None


def recover_legacy_reel_identities(plan, sources):
    """Repair only the pre-binding Reel label bug with an intact ingest pair.

    A UUID used to mean an Uploads directory, not a camera. Recovery requires
    BOTH persisted paths to match one ingest record, and the obsolete label to
    be an upload in this same project. Never repair arbitrary camera labels,
    bound plans, ambiguous records or mismatched original/proxy pairs.
    """
    if plan.get("platform") != "reel":
        return
    upload_ids = {Path(str(s.get("source_path") or "")).parent.name.lower() for s in sources
                  if Path(str(s.get("source_path") or "")).parent.parent.name.lower() in {"uploads", "wizarduploads"}}
    replacements = []
    for i, segment in enumerate(plan.get("segments") or []):
        old = str(segment.get("camera_id") or "").lower()
        source = _registered_segment_source(segment, sources)
        if (not segment.get("source_id") and source is not None and old in upload_ids
                and re.fullmatch(r"[0-9a-f]{32}", old)):
            replacements.append((i, bind_segment_source(segment, source)))
    # Validate the entire reconstructed document before exposing it to export.
    candidate = {**plan, "segments": [dict(s) for s in plan.get("segments") or []]}
    for i, segment in replacements:
        candidate["segments"][i] = segment
    validate_plan_camera_source_consistency(candidate, sources=sources)
    for i, segment in replacements:
        plan["segments"][i] = segment
        LOGGER.warning("Recovered legacy Reel source identity at shot %s from registered ingest paths", i)


def validate_plan_camera_source_consistency(plan: dict[str, Any], *, sources=None) -> None:
    """Check the render pair and its camera against independent ingest records."""
    for index, segment in enumerate(plan.get("segments") or []):
        camera_id = str(segment.get("camera_id") or "").strip().lower()
        if not camera_id:
            continue
        registered = _registered_segment_source(segment, sources) if sources else None
        if sources and registered is None:
            raise ValueError(f"Edit plan camera/source mismatch at segment {index}: original/proxy pair is not registered")
        render_camera = (_camera_id(registered) if registered else _camera_id_from_render_path(segment)).strip().lower()
        path = Path(str(segment.get("source_path") or segment.get("clip_path") or ""))
        if (sources is None and plan.get("platform") != "reel" and not segment.get("source_id")
                and path.parent.parent.name.lower() in {"uploads", "wizarduploads"}
                and re.fullmatch(r"[0-9a-f]{32}", path.parent.name.lower())):
            render_camera = path.parent.name.lower()
        if camera_id != render_camera or (registered and segment.get("source_id") and segment["source_id"] != _source_id(registered)):
            raise ValueError(
                f"Edit plan camera/source mismatch at segment {index}: "
                f"camera_id={camera_id!r}, render_source_camera={render_camera!r}, "
                f"source_path={segment.get('source_path') or segment.get('clip_path')!r}"
            )


def _round_to_frame(seconds: float, fps: float = EDIT_FPS) -> float:
    return round(round(float(seconds) * fps) / fps, 6)


def _source_id(source: dict[str, Any]) -> str:
    return str(source.get("source_path") or source.get("path") or source.get("filename"))


def _camera_id(source: dict[str, Any]) -> str:
    """Return a stable physical-camera identity for a synced source.

    A camera can produce several files (for example Sony C0064 and C0065), so
    source_path is deliberately not sufficient for the YouTube run limit.
    Ingest metadata wins.  The old fallback used the immediate parent folder
    too eagerly; a shared ``Edited``/session folder then collapsed every
    physical camera into one bucket, making both quotas and run limits false.
    Use a camera-family filename hint when the directory is a known media
    container, while retaining a meaningful camera-specific directory for
    projects that are actually organised by camera.
    """
    for key in ("camera_id", "camera_name", "camera", "camera_label"):
        value = source.get(key)
        if value:
            return str(value).strip().lower()
    for key in ("camera_model", "camera_make", "make", "model", "manufacturer"):
        value = source.get(key)
        if value:
            return _camera_family(str(value))
    path_value = source.get("source_path") or source.get("original_path") or source.get("path") or source.get("filename")
    path = Path(str(path_value))
    role = _source_role(source)
    generic = {
        "", "tmp", "cache", "proxies", "uploads", "wizarduploads", "video", "videos", "raw",
        "edited", "edit", "audio", "refine", "sessions", "session", "projects", "project",
    }
    parent = path.parent.name.strip().lower()
    upload_folder = path.parent.parent.name.lower() in {"uploads", "wizarduploads"} and bool(re.fullmatch(r"[0-9a-fA-F-]{32,36}", parent))
    if parent not in generic and not upload_folder:
        return parent
    # A spherical VID source and a flat phone VID source are different
    # physical cameras even when both share the filename family.
    if role == "360":
        return "360"
    family = _camera_family(path.stem)
    if family:
        return family
    if role == "360":
        return "360"
    # "Watching you .mp4" names the camera "watching you", like every other
    # branch above, which already strips: the plan check compared the two.
    return path.stem.strip().lower() or _source_id(source).strip().lower()


def _camera_family(value: str) -> str:
    """Return a conservative camera-family key from a model or filename.

    This is intentionally a grouping hint, not a device classifier. Explicit
    ingest metadata always wins. The prefix fallback groups common numbered
    camera files (``C0185``/``C0186``, ``IMG_0043``/``IMG_0044``) without
    treating a shared session directory as a camera.
    """
    text = str(value or "").strip().lower()
    if not text:
        return ""
    for marker in ("nikon", "sony", "canon", "gopro", "dji", "iphone", "pixel", "samsung", "galaxy", "insta360"):
        if marker in text:
            return "iphone" if marker in {"iphone", "pixel", "samsung", "galaxy"} else marker
    stem = Path(text).stem
    match = re.match(r"^([a-z]{1,8})(?:[_-]?(?:\d|\d{2,}))", stem)
    if match:
        return match.group(1)
    return ""


def _camera_preference_score(source: dict[str, Any]) -> float:
    """Return a small deterministic bonus for the preferred physical camera."""
    text = " ".join(
        str(source.get(key) or "")
        for key in ("camera_id", "camera_name", "camera", "camera_label", "filename", "path", "source_path")
    ).lower()
    if "nikon" in text:
        return 0.20
    if "sony" in text:
        return 0.05
    return 0.0


def _selection_stats_template(sources: list[dict[str, Any]], window_start: float, window_end: float) -> dict[str, dict[str, Any]]:
    return {_source_id(source): _selection_stats_for_source(source, window_start, window_end) for source in sources}


def _selection_stats_for_source(source: dict[str, Any], window_start: float, window_end: float) -> dict[str, Any]:
    offset = float(source.get("offset_sec") or 0.0)
    duration = float(source.get("duration_sec") or 0.0)
    covered_seconds = max(0.0, min(window_end, offset + duration) - max(window_start, offset))
    return {
        "filename": source.get("filename") or Path(str(source.get("path") or source.get("source_path") or "")).name,
        "path": source.get("path"),
        "source_path": source.get("source_path"),
        # Keep ingest's property-based classification attached to the
        # statistics record.  Reconstructing a source from path/filename here
        # used to turn a real equirectangular camera back into a flat
        # handheld, which made the audit and target weights lie even when the
        # segment itself was spherical.
        "projection": source.get("projection"),
        "raw_360": source.get("raw_360") is True,
        "camera_role": source.get("camera_role"),
        "camera_id": source.get("camera_id"),
        "camera_name": source.get("camera_name"),
        "camera_type": source.get("camera_type"),
        "device_type": source.get("device_type"),
        "is_static_camera": source.get("is_static_camera"),
        "static_camera": source.get("static_camera"),
        "confidence": float(source.get("confidence") or 0.0),
        "offset_sec": offset,
        "duration_sec": duration,
        "covered_seconds": covered_seconds,
        "eligible_segments": 0,
        "eligible_seconds": 0.0,
        "chosen_segments": 0,
        "chosen_seconds": 0.0,
        "director_rejected_segments": 0,
        "director_reject_reasons": {},
        "director_score_sum": 0.0,
        "director_score_windows": 0,
    }


def _finalize_selection_stats(stats: dict[str, dict[str, Any]], role_weights: dict[str, float] | None = None) -> list[dict[str, Any]]:
    finalized = []
    for item in stats.values():
        entry = dict(item)
        entry["role"] = _source_role(entry)
        entry["configured_weight"] = float((role_weights or DEFAULT_CAMERA_ROLE_WEIGHTS).get(entry["role"], 0.0))
        entry["covered_seconds"] = round(float(entry.get("covered_seconds") or 0.0), 3)
        entry["eligible_seconds"] = round(float(entry.get("eligible_seconds") or 0.0), 3)
        entry["chosen_seconds"] = round(float(entry.get("chosen_seconds") or 0.0), 3)
        score_windows = int(entry.pop("director_score_windows", 0) or 0)
        score_sum = float(entry.pop("director_score_sum", 0.0) or 0.0)
        if score_windows:
            entry["director_average_score"] = round(score_sum / score_windows, 3)
        entry["director_rejected_segments"] = int(entry.get("director_rejected_segments") or 0)
        if entry["eligible_segments"] and not entry["chosen_segments"]:
            entry["selection_reason"] = "eligible but not selected by camera rotation"
        elif not entry["eligible_segments"]:
            entry["selection_reason"] = "not covering selected edit intervals"
        else:
            entry["selection_reason"] = f"chosen {entry['chosen_segments']} of {entry['eligible_segments']} eligible segments"
        if entry["director_rejected_segments"]:
            reasons = entry.get("director_reject_reasons") or {}
            reason_text = " / ".join(sorted(reasons, key=lambda key: (-reasons[key], key))[:3])
            entry["selection_reason"] += f"; Sony quality rejected {entry['director_rejected_segments']} windows"
            if reason_text:
                entry["selection_reason"] += f": {reason_text}"
        finalized.append(entry)
    return sorted(finalized, key=lambda item: str(item.get("filename") or ""))


def _camera_usage(segments: list[dict[str, Any]]) -> dict[str, int]:
    usage: dict[str, int] = {}
    for segment in segments:
        name = Path(str(segment.get("clip_path"))).name
        usage[name] = usage.get(name, 0) + 1
    return usage


def _fmt_time(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    return f"{total // 60}:{total % 60:02d}"
