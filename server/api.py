"""Versioned Flask API routes for Zucker Videos."""

from __future__ import annotations

import json
import functools
import hashlib
from concurrent.futures import ThreadPoolExecutor
import io
import logging
import math
import os
import re
import signal
import sys
import threading
import shutil
import subprocess
import time
import uuid
from flask import abort
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from flask import Flask, Response, g, jsonify, request, send_file, send_from_directory
from werkzeug.exceptions import RequestEntityTooLarge
from werkzeug.datastructures import FileStorage
from urllib.parse import quote, unquote

from core.engine import PipelineEngine, StageBlockedError, StageNotFoundError
from core.ffmpeg import FFmpegError, ffprobe, muxer_args_for, tool_status
from core.messages import t
from core.project import Project, ProjectError, create_project, load_project
from core.spherical_view import MAX_SPHERICAL_FOV, spherical_view_filter
from core.build_info import build_info
from core.spherical_view import (
    MAX_SPHERICAL_FOV,
    effective_fov,
    effective_pitch,
    effective_projection_control,
    effective_roll,
    normalize_projection_preset,
    view_parameters,
)
from core.media_validation import record_media_path
from core.normalization import cache_status, cleanup_unreferenced_cache, global_cache_root, migrate_project_normalization_cache
from core.retention import build_storage_report, cleanup_plan
from core.stages.sync import clear_manual_override, cleanup_closed_sync_diagnostics, generate_preview, generate_thumbnail, invalidate_stale_sync_artifact, set_manual_anchor, set_manual_override, set_manual_override_ranges
from core.shot_review import (
    _review_segments,
    _review_signature,
    render_review_thumbnails,
    replace_slots,
    review_items,
)
from core.shot_review import mark_review_render_failed, replace_slots, review_items, set_review_transition_types
from core import review_previews
from core.stages.export import TRANSITION_LIBRARY
from core.backstage_feedback import record_feedback
from core.stages.backstage import update_backstage_cue_text
from core.backstage_transcription import transcribe_sources
from server.inbox import (
    app_home,
    classify_paths,
    configured_source_folders,
    load_global_config,
    normalize_master_audio_extensions,
    normalize_source_folders,
    reconcile_registered_inputs,
    register_selected_inputs,
    save_global_config,
    save_uploads,
    scan_inbox,
    start_inbox_analysis,
    suggest_songs_json,
    unique_destination,
)
from server.media import send_file_with_range
from server.media_import import save_media_upload
from server.projects import delete_project_folder, find_project_by_inputs, input_signature, list_projects, project_input_signature
from server.wizard import _create_wizard_project, WizardRunner, is_single_source_reel, merge_spherical_landmarks, same_project_path, serialize_wizard_job, wizard_report, wizard_song_options
from captions.burn import _video_dimensions, burn as burn_captions
from captions.align import align_known_lyrics
from captions.model import Cue, CueTrack, Word
from captions.render import render_ass
from captions.sources import from_lrc, from_lyrics, from_srt, to_srt
from captions.styles import CAPTIONS_VERSION, get_style, list_styles

LOGGER = logging.getLogger(__name__)
_REVIEW_RENDER_LOCK = threading.Lock()
_REVIEW_RENDERING_KEYS: set[str] = set()


def _refresh_composition_base(source: Path, cache: Path, metadata: Path) -> bool:
    """Return cache-hit status, preserving provenance when resuming the cache itself."""
    if cache.is_file() and source.samefile(cache):
        return True
    source_stat = source.stat()
    expected = {"source": str(source), "source_size": int(source_stat.st_size),
                "source_mtime_ns": int(source_stat.st_mtime_ns)}
    if cache.is_file() and cache.stat().st_size > 0 and metadata.is_file():
        try:
            if json.loads(metadata.read_text(encoding="utf-8")) == expected:
                return True
        except (OSError, json.JSONDecodeError):
            pass
    shutil.copy2(source, cache)
    metadata.write_text(json.dumps(expected, indent=2) + "\n", encoding="utf-8")
    return False


def _queue_review_thumbnail_render(project: Project, indices: set[int]) -> None:
    """Queue review thumbnails and return before FFmpeg work starts."""
    if not indices:
        return
    signature = _review_signature(_review_segments(project))
    key = f"{project.folder}:{signature}"
    with _REVIEW_RENDER_LOCK:
        if key in _REVIEW_RENDERING_KEYS:
            return
        _REVIEW_RENDERING_KEYS.add(key)

    def worker() -> None:
        try:
            render_review_thumbnails(project, indices, max_workers=2)
        finally:
            with _REVIEW_RENDER_LOCK:
                _REVIEW_RENDERING_KEYS.discard(key)

    threading.Thread(
        target=worker,
        name="review-thumbnail-batch",
        daemon=True,
    ).start()

FFMPEG_TIMEOUT_SECONDS = 30 * 60


def _terminate_ffmpeg_process(process: subprocess.Popen | None, timeout: float = 5.0) -> None:
    """Terminate ffmpeg and its process group without leaving an orphan."""
    if process is None or process.poll() is not None:
        return
    try:
        if os.name == "posix":
            os.killpg(os.getpgid(process.pid), signal.SIGTERM)
        else:
            process.terminate()
    except (OSError, ProcessLookupError):
        pass
    try:
        process.wait(timeout=timeout)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        if os.name == "posix":
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
        else:
            process.kill()
    except (OSError, ProcessLookupError):
        pass
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        pass


def _single_video_has_audio(video_paths: list[str]) -> bool:
    """Return whether the exact single Reel source carries usable audio."""
    if len(video_paths) != 1:
        return False
    try:
        return any(stream.get("codec_type") == "audio" for stream in ffprobe(video_paths[0]).get("streams") or [])
    except Exception:
        return False


@dataclass
class CompositionJob:
    id: str
    status: str = "running"
    progress: int = 0
    message: str = "Rendering final video"
    detail: str = "Preparing the final video render"
    stage: str = "compose"
    tasks: dict[str, dict[str, Any]] = field(default_factory=dict)
    progress_updated_at: float | None = None
    error: str | None = None
    result: dict[str, Any] | None = None
    project_path: str | None = None
    output_path: str | None = None
    started_at: float = field(default_factory=time.time)

    def snapshot(self) -> dict[str, Any]:
        state = dict(self.__dict__)
        state["tasks"] = [dict(task) for task in dict(self.tasks).values()]
        return state


@dataclass
class AutoReadJob:
    id: str
    status: str = "running"
    progress: int = 0
    message: str = "Transcribing project audio"
    detail: str = "Preparing local Whisper transcription"
    error: str | None = None
    result: dict[str, Any] | None = None
    project_path: str | None = None
    started_at: float = field(default_factory=time.time)

    def snapshot(self) -> dict[str, Any]:
        return dict(self.__dict__)


def _caption_audio_source(project: Project) -> dict[str, Any] | None:
    """Legacy source selector retained for projects without a mounted result."""
    wizard = project.data.get("settings", {}).get("wizard", {})
    inputs = project.data.get("inputs", {})
    candidates = [
        wizard.get("master_path"),
        (inputs.get("master") or {}).get("path") if isinstance(inputs.get("master"), dict) else inputs.get("master"),
    ]
    for item in inputs.get("videos") or []:
        if isinstance(item, dict):
            probe = item.get("probe") or {}
            if probe.get("audio_codec"):
                candidates.append(item.get("path"))
        else:
            candidates.append(item)
    for raw in candidates:
        path = Path(str(raw or "")).expanduser()
        if path.is_file():
            duration = None
            try:
                duration = float((ffprobe(str(path)).get("format") or {}).get("duration") or 0.0)
            except Exception:
                duration = None
            return {"path": str(path.resolve()), "filename": path.name, "duration_sec": duration}
    return None


def _caption_montage_source(project: Project, progress_callback=None) -> dict[str, Any]:
    """Return the clean, already-mounted MP4 used as Auto Read's timeline.

    Auto Read must see the same clock the user sees in the composition player.
    If the mode export has not happened yet, create/reuse that base export
    before starting Whisper; captions are never transcribed from source clips.
    """
    progress_callback = progress_callback or (lambda _value, _detail: None)
    base = _export_result(project)
    if not base:
        from core.stages.export import ExportStage

        progress_callback(5, "Preparing the mounted video for Auto Read")
        ExportStage().run(
            project,
            lambda value, detail: progress_callback(5 + round(min(1.0, float(value) / 100.0) * 20), detail),
        )
        base = _export_result(project)
    if not base:
        raise ValueError("No mounted video is available for Auto Read")
    path = Path(str(base.get("path") or "")).resolve()
    if not path.is_file() or path.stat().st_size == 0:
        raise ValueError("The mounted video is missing or empty")
    metadata = ffprobe(str(path))
    streams = metadata.get("streams") or []
    audio = next((item for item in streams if item.get("codec_type") == "audio"), None)
    if not audio:
        raise ValueError("The mounted video has no audio track for Auto Read")
    duration = float((metadata.get("format") or {}).get("duration") or audio.get("duration") or 0.0)
    return {
        "path": str(path),
        "filename": path.name,
        "duration_sec": duration,
        "source_kind": "mounted_export",
        "source_platform": base.get("platform"),
    }


def _caption_lines(text: str, max_line_chars: int = 38) -> list[str]:
    """Keep generated captions readable without changing their timestamps."""
    words = str(text or "").split()
    if not words:
        return [""]
    if len(str(text)) <= max_line_chars:
        return [str(text)]
    midpoint = max(1, len(words) // 2)
    best = min(range(1, len(words)), key=lambda index: abs(len(" ".join(words[:index])) - len(" ".join(words[index:]))))
    return [" ".join(words[:best]), " ".join(words[best:])]


def _caption_words(cue: dict[str, Any]) -> tuple[Word, ...]:
    """Accept both UI word keys and the start_sec/end_sec Whisper keys."""
    words = []
    for word in cue.get("words", []) or []:
        start = word.get("start", word.get("start_sec", 0.0))
        end = word.get("end", word.get("end_sec", start))
        words.append(Word(str(word.get("text") or word.get("word") or ""), float(start), float(end)))
    return tuple(words)


class AutoReadRunner:
    """Asynchronous local-only Whisper transcription for the captions editor."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._job: AutoReadJob | None = None
        self._thread: threading.Thread | None = None

    def status(self) -> dict[str, Any] | None:
        with self._lock:
            return self._job.snapshot() if self._job else None

    def start(self, project: Project, requested_model: str | None = None, *, recording: dict | None = None) -> AutoReadJob:
        if (project.data.get("settings", {}).get("wizard") or {}).get("platform") not in {"reel", "backstage"}:
            raise ValueError("Transcription is available only for Reel and Backstage")
        with self._lock:
            if self._job and self._job.status == "running":
                raise RuntimeError("Auto Read is already transcribing")
            job = AutoReadJob(id=f"auto-read-{uuid.uuid4().hex[:10]}", project_path=str(project.folder))
            self._job = job
            self._thread = threading.Thread(target=self._run, args=(job, project, requested_model, recording), daemon=True, name="zucker-auto-read")
            self._thread.start()
            return job

    def _run(self, job: AutoReadJob, project: Project, requested_model: str | None, recording: dict | None = None) -> None:
        try:
            source = recording or _caption_montage_source(
                project,
                lambda value, detail: self._set_progress(job, value, detail),
            )
            wizard = project.data.get("settings", {}).get("wizard", {})
            requested_model = str(requested_model or wizard.get("auto_read_whisper_model") or "auto").strip().lower()
            if requested_model not in {"auto", "tiny", "base", "small", "medium", "large-v3"}:
                raise ValueError(f"Unsupported Auto Read model: {requested_model}")
            duration = float(source.get("duration_sec") or 0.0)
            model_name = "large-v3" if requested_model == "auto" else requested_model
            language_overrides = wizard.get("backstage_whisper_language_overrides") or {}
            artifact = project.cache_dir / "captions" / CAPTIONS_VERSION / (f"dictation-{job.id}.json" if recording else "auto_read.json")

            def progress(value: int, detail: str) -> None:
                with self._lock:
                    if job.status == "running":
                        job.progress = max(0, min(100, int(value)))
                        job.detail = detail

            payload = transcribe_sources(
                [source],
                artifact,
                progress_callback=progress,
                model_name=model_name,
                task="transcribe",
                language_overrides=language_overrides,
                vad_filter=False,
            )
            if payload.get("status") != "ready":
                raise RuntimeError(str(payload.get("reason") or "Local Whisper transcription was unavailable"))
            transcription_source = (payload.get("sources") or [{}])[0]
            segments = transcription_source.get("segments") or []
            text = "\n\n".join(str(segment.get("text") or "").strip() for segment in segments if str(segment.get("text") or "").strip())
            cues = []
            for segment in segments:
                value = str(segment.get("text") or "").strip()
                start = float(segment.get("start_sec") or 0.0)
                end = max(start + 0.05, float(segment.get("end_sec") or start + 0.05))
                if value:
                    cues.append({
                        "lines": _caption_lines(value), "start": start, "end": end,
                        "words": segment.get("words") or [], "style_override": {},
                    })
            with self._lock:
                job.progress = 100
                job.status = "done"
                job.message = "Auto Read ready"
                job.detail = "Review the local audio transcription before synchronizing"
                job.result = {
                    "text": text,
                    "cues": cues,
                    "source_path": source["path"],
                    "source_filename": source["filename"],
                    "backend": payload.get("backend"),
                    "model": payload.get("model"),
                    "duration_sec": duration,
                    "media_diagnostics": transcription_source.get("media_diagnostics") or {},
                    "transcription_options": payload.get("transcription_options") or {},
                    "style": "autoread_fixed_white",
                    "source_kind": source.get("source_kind"),
                    "provenance": "microphone_dictation" if recording else "project_audio_transcription",
                }
        except Exception as exc:
            with self._lock:
                job.status = "failed"
                job.error = str(exc)
                job.detail = "Auto Read failed"
        finally:
            if recording:
                Path(recording["path"]).unlink(missing_ok=True)

    def _set_progress(self, job: AutoReadJob, value: int, detail: str) -> None:
        with self._lock:
            if job.status == "running":
                job.progress = max(0, min(100, int(value)))
                job.detail = detail


class CompositionRunner:
    """Post-export composition job: visual overlays first, captions last."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._job: CompositionJob | None = None
        self._thread: threading.Thread | None = None
        self._process: subprocess.Popen | None = None

    def status(self, project: Project | None = None) -> dict[str, Any] | None:
        with self._lock:
            job = self._job
            if job and project and job.status == "running" and job.output_path:
                candidate = Path(job.output_path)
                try:
                    ready_on_disk = (
                        candidate.is_file()
                        and candidate.stat().st_size > 0
                        and candidate.stat().st_mtime >= job.started_at - 1.0
                        and time.time() - candidate.stat().st_mtime >= 1.0
                    )
                except OSError:
                    ready_on_disk = False
                if ready_on_disk:
                    try:
                        base = _composition_base_result(project)
                        spec_path = project.folder / "overlay_spec.json"
                        spec = (
                            json.loads(spec_path.read_text(encoding="utf-8"))
                            if spec_path.is_file()
                            else {"images": [], "videos": []}
                        )
                        validation = (
                            _validate_composition_output(Path(str(base.get("path") or "")), candidate, spec)
                            if base
                            else {"ok": False, "reason": "composition_validation:no_clean_base"}
                        )
                        process_alive = bool(self._process and self._process.poll() is None)
                        worker_alive = bool(self._thread and self._thread.is_alive())
                        if validation.get("ok"):
                            job.progress = 100
                            job.status = "done"
                            job.message = "Final video ready"
                            job.detail = "Recovered validated final export from disk"
                            job.result = {
                                **(base or {}),
                                "path": str(candidate),
                                "filename": candidate.name,
                                "media_url": "/api/v1/wizard/result",
                            }
                            LOGGER.warning("Recovered composition completion from disk path=%s", candidate)
                        elif not process_alive and not worker_alive:
                            job.status = "failed"
                            job.error = str(validation.get("reason") or "composition output is invalid")
                            job.detail = "The composition stopped without a valid final export"
                            LOGGER.error("Composition recovery rejected path=%s reason=%s", candidate, job.error)
                    except Exception as exc:
                        # Polling must never turn an incomplete MP4 into HTTP 500.
                        process_alive = bool(self._process and self._process.poll() is None)
                        worker_alive = bool(self._thread and self._thread.is_alive())
                        if not process_alive and not worker_alive:
                            job.status = "failed"
                            job.error = f"composition recovery failed: {exc}"
                            job.detail = "The composition stopped before producing a valid final export"
                        else:
                            LOGGER.debug("Composition recovery check deferred: %s", exc)
            return job.snapshot() if job else None

    def reset(self) -> None:
        with self._lock:
            if self._job and self._job.status == "running":
                self.cancel()
            self._job = None

    def cancel(self) -> bool:
        with self._lock:
            job = self._job
            process = self._process
            if not job or job.status != "running":
                return False
            job.status = "cancelled"
            job.message = "Composition cancelled"
            job.detail = "The active FFmpeg process was stopped"
        _terminate_ffmpeg_process(process)
        return True

    def start(self, project: Project) -> CompositionJob:
        with self._lock:
            if self._job and self._job.status == "running":
                raise RuntimeError("A composition is already running")
            job = CompositionJob(id=f"compose-{uuid.uuid4().hex[:10]}", project_path=str(project.folder))
            self._job = job
            self._thread = threading.Thread(target=self._run, args=(job, project), daemon=True, name="zucker-compose")
            self._thread.start()
            return job

    def _run(self, job: CompositionJob, project: Project) -> None:
        try:
            base = _composition_base_result(project)
            if not base:
                raise RuntimeError("No base export is available for composition")
            if str(base.get("platform") or "") == "reel":
                # The mode export historically baked its saved Reel overlays
                # into the base file. Result must start from a clean base and
                # apply exactly the current Overlay & Captions state once;
                # otherwise removed flyers (and a removed logo-like flyer)
                # survive as ghost pixels even when overlay_spec.json is empty.
                from core.stages.export import ExportStage

                wizard = project.data.setdefault("settings", {}).setdefault("wizard", {})
                saved_overlay_state = {
                    key: wizard.get(key)
                    for key in ("reel_text_overlays", "reel_image_overlays", "reel_video_overlays")
                }
                wizard.update({
                    "reel_text_overlays": [],
                    "reel_image_overlays": [],
                    "reel_video_overlays": [],
                })
                project.save()
                try:
                    job.progress = 2
                    job.message = "Rendering final video"
                    job.detail = "Preparing a clean Reel base before the final render"
                    def base_progress(percent: int, detail: str) -> None:
                        job.detail = str(detail)
                        job.tasks["base"] = {"id": "base", "label": "Rendering clean Reel base", "percent": percent, "detail": str(detail)}
                        _set_job_progress(job, 2 + round(min(1.0, float(percent) / 100.0) * 6))
                    ExportStage().run(project, base_progress)
                finally:
                    wizard.update(saved_overlay_state)
                    project.save()
                base = _export_result(project)
                if not base:
                    raise RuntimeError("The refreshed Reel base export is unavailable")
            original_base_path = Path(base["path"]).resolve()
            composition_cache = project.cache_dir / "composition-base.mp4"
            composition_cache_meta = project.cache_dir / "composition-base.json"
            # Keep one clean private base so re-saving captions/flyers never
            # compounds the previous final export, but refresh it whenever the
            # mounted export changes.  The old existence-only check silently
            # composed new UI state over a stale edit/export.
            cache_is_current = _refresh_composition_base(
                original_base_path, composition_cache, composition_cache_meta
            )
            _composition_event(project, job, "cache_miss" if not cache_is_current else "cache_hit", input_path=original_base_path, output_path=composition_cache, duration=None, reason="composition_base_provenance")
            base_path = composition_cache
            output_stem = original_base_path.stem
            render_platform = str(
                base.get("platform")
                or project.data.get("settings", {}).get("wizard", {}).get("platform")
                or ""
            ).strip().lower()
            youtube_longform = render_platform in {"youtube", "youtube_longform", "youtube_horizontal"}
            spec_path = project.folder / "overlay_spec.json"
            track_path = project.folder / "cue_track.json"
            spec = json.loads(spec_path.read_text(encoding="utf-8")) if spec_path.is_file() else {"images": [], "videos": []}
            if youtube_longform:
                # Long-form YouTube is deliberately a clean horizontal export:
                # no flyer/image overlays and no caption/letterbox pass. Keep
                # the saved caption state intact so TikTok/backstage can use it
                # later, but never let it change the YouTube render.
                spec = {"images": [], "videos": []}
            track_data = json.loads(track_path.read_text(encoding="utf-8")) if track_path.is_file() else {"cues": [], "style": "clean_bottom"}
            header = track_data.get("header") if isinstance(track_data.get("header"), dict) else {}
            logo = _composition_logo(project, str(header.get("logo_source") or "none"))
            logo_overlay = header.get("logo_overlay") if isinstance(header.get("logo_overlay"), dict) else {}
            LOGGER.info("Composition source base=%s overlay_spec=%s cue_track=%s logo=%s", base_path, spec_path, track_path, logo)
            job.progress = 8
            job.tasks = {}
            job.message = "Rendering final video"
            job.detail = f"Overlay pass: {len(spec.get('images') or [])} flyer(s), {len(spec.get('videos') or [])} video overlay(s), logo={'yes' if logo else 'no'}"
            composed = project.cache_dir / f"{output_stem}_overlay-composed.mp4"
            _composition_event(project, job, "composition_input", input_path=base_path, output_path=composed, duration=_media_duration(base_path), reason="clean_base_selected")
            def overlay_progress(value: float) -> None:
                percent = max(0, min(100, round(float(value) * 100)))
                job.detail = f"Overlay pass (flyer/logo): {percent}%"
                job.tasks["overlays"] = {"id": "overlays", "label": "Flyers, images and logo", "percent": percent, "detail": job.detail}
                _set_job_progress(job, 10 + round(float(value) * 45))
            def register_overlay_process(process: subprocess.Popen | None) -> None:
                with self._lock:
                    self._process = process
                    cancelled = job.status == "cancelled"
                if process is not None and cancelled and process.poll() is None:
                    _terminate_ffmpeg_process(process)

            _compose_visual_overlays(
                base_path, spec, composed, overlay_progress,
                logo_path=logo, logo_overlay=logo_overlay,
                process_callback=register_overlay_process,
            )
            with self._lock:
                self._process = None
            _composition_event(project, job, "composition_filter", input_path=base_path, output_path=composed, duration=_media_duration(composed), reason="finite_overlay_eof_pass", extra={"image_count": len(spec.get("images") or []), "video_count": len(spec.get("videos") or []), "logo": bool(logo)})
            if job.status == "cancelled":
                return
            cues = tuple(
                Cue(
                    tuple(str(line) for line in cue.get("lines", [])),
                    float(cue["start"]),
                    float(cue.get("end", cue["start"])),
                    _caption_words(cue),
                    dict(cue.get("style_override") or {}),
                )
                for cue in track_data.get("cues", [])
            )
            track = CueTrack(cues, str(track_data.get("lang") or "und"))
            style = get_style(str(track_data.get("style") or "clean_bottom"))
            letterbox = track_data.get("letterbox") if isinstance(track_data.get("letterbox"), dict) else None
            final = project.exports_dir / (
                f"{output_stem}_composed.mp4"
                if youtube_longform
                else f"{output_stem}_composed-captions.mp4"
            )
            with self._lock:
                job.output_path = str(final)
            needs_caption_pass = (not youtube_longform) and (
                bool(cues)
                or bool(header.get("title_enabled") and header.get("title"))
                or bool(letterbox and letterbox.get("enabled"))
            )
            if needs_caption_pass:
                job.progress = 55
                job.tasks = {}
                job.message = "Rendering final video"
                job.detail = "Caption pass: burning captions onto the rendered video"
                composition_duration = _media_duration(composed)
                def burn_progress(seconds: float) -> None:
                    duration = composition_duration
                    percent = round(min(1.0, seconds / duration if duration else 0.0) * 100)
                    job.detail = f"Caption pass: {percent}%"
                    job.tasks["captions"] = {"id": "captions", "label": "Burning captions", "percent": percent, "detail": job.detail}
                    _set_job_progress(job, 55 + round(min(1.0, seconds / duration if duration else 0.0) * 40))
                output = burn_captions(
                    composed,
                    track,
                    style,
                    output_path=final,
                    ffmpeg=str(tool_status().get("ffmpeg_path") or "ffmpeg"),
                    header=header,
                    # Flyer and logo are already in the first composition pass.
                    logo_path=None,
                    letterbox=letterbox,
                    progress_callback=burn_progress,
                    process_callback=register_overlay_process,
                )
            else:
                # YouTube has no captions.  Do not run a second full video
                # transcode just to burn an empty ASS file; copy the already
                # composed horizontal result as the single final export.
                job.progress = 96
                job.message = "Rendering final video"
                job.detail = "Finalizing the horizontal YouTube export"
                _remux_shortest(composed, final, process_callback=register_overlay_process)
                output = final
            if job.status == "cancelled":
                output.unlink(missing_ok=True)
                return
            validation = _validate_composition_output(base_path, output, spec)
            _composition_event(project, job, "composition_validation", input_path=base_path, output_path=output, duration=validation.get("duration"), reason=validation.get("reason"), extra=validation)
            if not validation["ok"]:
                output.unlink(missing_ok=True)
                composed.unlink(missing_ok=True)
                job.status = "failed"
                job.error = validation["reason"]
                job.detail = "Final composition rejected; clean base export preserved"
                _composition_event(project, job, "composition_output_rejected", input_path=base_path, output_path=output, duration=validation.get("duration"), reason=validation.get("reason"), extra=validation)
                return
            _composition_event(project, job, "composition_output", input_path=base_path, output_path=output, duration=validation.get("duration"), reason="validated_before_publish")
            job.progress = 100
            job.status = "done"
            job.message = "Final video ready"
            job.detail = "Validated final export published from the saved project state"
            job.result = {**base, "path": str(output), "filename": output.name, "media_url": "/api/v1/wizard/result"}
            manifest_path = ((project.data.get("stages") or {}).get("export") or {}).get("outputs", {}).get("export_manifest")
            if manifest_path:
                try:
                    manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
                    exports = manifest.get("exports") or []
                    if exports:
                        exports[0]["path"] = str(output)
                        exports[0]["filename"] = output.name
                        manifest["exports"] = exports
                        Path(manifest_path).write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
                except (OSError, json.JSONDecodeError):
                    LOGGER.warning("Could not update export manifest to the composed result", exc_info=True)
            for candidate in project.exports_dir.glob("*.mp4"):
                if candidate.resolve() != output.resolve():
                    candidate.unlink(missing_ok=True)
            composed.unlink(missing_ok=True)
            project.data.setdefault("settings", {}).setdefault("wizard", {})["last_composed_result"] = str(output)
            project.save()
            LOGGER.info("Composition complete base=%s overlays=%s final=%s", original_base_path, composed, output)
        except Exception as exc:
            if job.status == "cancelled":
                return
            LOGGER.exception("Composition failed for %s", project.folder)
            job.status = "failed"
            job.error = str(exc)
            job.detail = "The final composition failed"
        finally:
            with self._lock:
                process = self._process
                self._process = None
            if process and process.poll() is None:
                _terminate_ffmpeg_process(process)


def _set_job_progress(job: CompositionJob, progress: int) -> None:
    if job.status == "running":
        job.progress = max(job.progress, min(98, int(progress)))
        job.progress_updated_at = time.time()


def _composition_event(project: Project, job: CompositionJob, event: str, *, input_path: Path | None = None,
                       output_path: Path | None = None, duration: float | None = None,
                       reason: str | None = None, extra: dict[str, Any] | None = None) -> None:
    """Write unambiguous, machine-readable composition evidence."""
    payload = {
        "event": event,
        "project_path": str(project.folder),
        "job_id": job.id,
        "git_commit": build_info().get("git_commit"),
        "input_path": str(input_path) if input_path else None,
        "output_path": str(output_path) if output_path else None,
        "duration": duration,
        "camera": None,
        "timestamp": time.time(),
        "selection_reason": reason,
    }
    if extra:
        payload.update(extra)
    log_path = project.cache_dir / "logs" / "composition.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")


def _composed_name(path: Path) -> bool:
    return "_composed" in path.stem or "_overlay-composed" in path.stem or "_captions" in path.stem


def _composition_base_result(project: Project) -> dict[str, Any] | None:
    """Return the clean export, never the last composed result. A new export (the edit
    rendered again) always wins over the private copy of an earlier one: returning that
    copy first composed the final video over an old edit (19 October's in «La prueba»)
    and the new render was then removed with the other exports."""
    manifest_result = _export_result(project)
    cache = project.cache_dir / "composition-base.mp4"
    meta = project.cache_dir / "composition-base.json"
    if manifest_result:
        current = Path(str(manifest_result.get("path") or ""))
        if current.is_file() and current.stat().st_size > 0 and not _composed_name(current):
            return manifest_result
    # The export is the composed final now: its clean base is the private copy.
    if cache.is_file() and cache.stat().st_size > 0 and meta.is_file():
        try:
            record = json.loads(meta.read_text(encoding="utf-8"))
            if int(record.get("source_size") or 0) == cache.stat().st_size:
                return {**(manifest_result or {}), "path": str(cache), "filename": cache.name}
        except (OSError, ValueError, json.JSONDecodeError):
            pass
    result = manifest_result
    if not result:
        return None
    path = Path(str(result.get("path") or ""))
    if _composed_name(path):
        candidates = sorted(project.exports_dir.glob("*.mp4"), key=lambda item: item.stat().st_mtime, reverse=True)
        path = next((item for item in candidates if not _composed_name(item) and item.stat().st_size > 0), Path())
        if not path:
            return None
    return {**result, "path": str(path), "filename": path.name}


def _spherical_event(project: Project, event: str, *, input_path: Path | None = None,
                     output_path: Path | None = None, camera: str | None = None,
                     reason: str | None = None, extra: dict[str, Any] | None = None) -> None:
    payload = {
        "event": event,
        "project_path": str(project.folder),
        "job_id": f"spherical-{uuid.uuid4().hex[:10]}",
        "git_commit": build_info().get("git_commit"),
        "input_path": str(input_path) if input_path else None,
        "output_path": str(output_path) if output_path else None,
        "duration": None,
        "camera": camera,
        "timestamp": time.time(),
        "selection_reason": reason,
    }
    if extra:
        payload.update(extra)
    log_path = project.cache_dir / "logs" / "spherical.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")


def _validate_composition_output(base: Path, output: Path, spec: dict[str, Any]) -> dict[str, Any]:
    """Reject black, truncated, malformed, or stream-mismatched results."""
    try:
        base_probe = ffprobe(str(base))
        probe = ffprobe(str(output))
        streams = probe.get("streams") or []
        video = next((item for item in streams if item.get("codec_type") == "video"), None)
        audio = next((item for item in streams if item.get("codec_type") == "audio"), None)
        base_video = next((item for item in (base_probe.get("streams") or []) if item.get("codec_type") == "video"), None)
        duration = float((probe.get("format") or {}).get("duration") or 0.0)
        base_duration = float((base_probe.get("format") or {}).get("duration") or 0.0)
        if not video or not base_video:
            return {"ok": False, "reason": "composition_validation:no_video_stream", "duration": duration}
        if len(streams) > 2 or not audio:
            return {"ok": False, "reason": "composition_validation:expected_one_video_and_one_audio_stream", "duration": duration}
        if duration < base_duration - 0.5 or abs(float(video.get("duration") or duration) - base_duration) > 0.75:
            return {"ok": False, "reason": "composition_validation:duration_mismatch", "duration": duration, "base_duration": base_duration}
        if int(video.get("width") or 0) != int(base_video.get("width") or 0) or int(video.get("height") or 0) != int(base_video.get("height") or 0):
            return {"ok": False, "reason": "composition_validation:resolution_mismatch", "duration": duration}
        # A single representative sample after every overlay interval catches
        # the full-canvas opaque flyer failure without trusting job status.
        overlay_end = max(
            [0.0]
            + [max(0.0, float(item.get("start_sec") or 0.0)) + max(0.1, float(item.get("duration_sec") or 3.0)) for kind in ("images", "videos") for item in (spec.get(kind) or []) if isinstance(item, dict)]
        )
        # The first/last frames may intentionally be black intro/outro cards.
        # The decisive sample is just after the last configured overlay.
        samples = [min(base_duration - 0.05, overlay_end + 0.5)]
        if overlay_end + 0.5 >= base_duration:
            samples = [min(base_duration - 0.05, base_duration / 2.0)]
        for timestamp in sorted(set(round(max(0.0, value), 3) for value in samples)):
            command = [str(tool_status().get("ffmpeg_path") or "ffmpeg"), "-hide_banner", "-loglevel", "error", "-ss", str(timestamp), "-i", str(output), "-frames:v", "1", "-vf", "scale=32:18,format=gray", "-f", "rawvideo", "-"]
            result = subprocess.run(command, capture_output=True, check=False)
            if result.returncode or len(result.stdout) != 576:
                return {"ok": False, "reason": "composition_validation:frame_decode_failed", "duration": duration, "timestamp": timestamp}
            if max(result.stdout) <= 3:
                base_command = list(command)
                base_command[base_command.index("-i") + 1] = str(base)
                original = subprocess.run(base_command, capture_output=True, check=False)
                if original.returncode == 0 and len(original.stdout) == 576 and max(original.stdout) <= 3:
                    continue  # Preserve intentional source blacks/fades.

                return {"ok": False, "reason": f"composition_validation:black_frame_at_{timestamp:.3f}", "duration": duration, "timestamp": timestamp}
        return {
            "ok": True,
            "reason": "composition_validation:passed",
            "duration": duration,
            "base_duration": base_duration,
            "streams": [{"index": item.get("index"), "type": item.get("codec_type"), "codec": item.get("codec_name"), "width": item.get("width"), "height": item.get("height"), "duration": item.get("duration")} for item in streams],
        }
    except (FFmpegError, OSError, ValueError, KeyError, TypeError) as exc:
        return {"ok": False, "reason": f"composition_validation:probe_failed:{exc}", "duration": 0.0}


def _media_duration(path: Path) -> float:
    try:
        probe = ffprobe(str(path))
        video = next((stream for stream in probe.get("streams", []) if stream.get("codec_type") == "video"), {})
        return float(video.get("duration") or (probe.get("format") or {}).get("duration") or 0.0)
    except Exception:
        return 0.0


def _remux_shortest(source: Path, destination: Path, process_callback=None) -> Path:
    """Mux the result through a temporary file and publish it atomically."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    pending = destination.with_name(f".{destination.name}.{uuid.uuid4().hex}.part")
    ffmpeg = str(tool_status().get("ffmpeg_path") or "ffmpeg")
    command = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-nostdin",
        "-i", str(source), "-map", "0:v:0", "-map", "0:a:0?",
        "-c", "copy", "-avoid_negative_ts", "make_zero", "-shortest",
        *muxer_args_for(destination), str(pending),
    ]
    process = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=(os.name == "posix"),
    )
    if process_callback:
        process_callback(process)
    try:
        output, _ = process.communicate(timeout=FFMPEG_TIMEOUT_SECONDS)
        if process.returncode:
            raise subprocess.CalledProcessError(
                process.returncode, command, stderr=(output or "")[-4000:],
            )
        pending.replace(destination)
        return destination
    except subprocess.TimeoutExpired as exc:
        _terminate_ffmpeg_process(process)
        raise TimeoutError(f"ffmpeg remux timed out after {FFMPEG_TIMEOUT_SECONDS}s") from exc
    finally:
        if process.poll() is None:
            _terminate_ffmpeg_process(process)
        if process_callback:
            process_callback(None)
        pending.unlink(missing_ok=True)


def _default_brand_logo() -> Path:
    personal = Path(str(load_global_config().get("personal_logo_path") or "")).expanduser()
    if personal.is_file():
        return personal
    root = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[1]))
    return root / "web" / "logo_editor_white.png"


def _composition_logo(project: Project, mode: str) -> Path | None:
    wizard = project.data.setdefault("settings", {}).setdefault("wizard", {})
    if mode == "custom":
        candidate = Path(str(wizard.get("reel_logo_path") or "")).expanduser().resolve()
        return candidate if candidate.is_file() and candidate.parent == project.folder.resolve() else None
    if mode == "default":
        candidate = _default_brand_logo().resolve()
        return candidate if candidate.is_file() else None
    return None


def _hex_rgb(value: Any, default: tuple[int, int, int] = (255, 255, 255)) -> tuple[int, int, int]:
    raw = str(value or "").strip()
    if len(raw) == 7 and raw.startswith("#"):
        try:
            return tuple(int(raw[offset:offset + 2], 16) for offset in (1, 3, 5))
        except ValueError:
            pass
    return default


def _image_overlay_canvas(path: Path, raw: dict[str, Any], width: int, height: int, output: Path) -> None:
    from PIL import Image, ImageFilter

    image = Image.open(path).convert("RGBA")
    target_width = max(2, int(width * max(0.02, min(1.0, float(raw.get("width") or 0.35)))))
    image.thumbnail((target_width, height), Image.Resampling.LANCZOS)
    opacity = max(0.0, min(1.0, float(raw.get("opacity") or 1.0)))
    alpha = image.getchannel("A").point(lambda value: round(value * opacity))
    image.putalpha(alpha)
    canvas = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    x = int(float(raw.get("x") if raw.get("x") is not None else 0.5) * width - image.width / 2)
    y = int(float(raw.get("y") if raw.get("y") is not None else 0.5) * height - image.height / 2)
    tint = raw.get("tint_color") or raw.get("overlay_color")
    tint_strength = max(0.0, min(1.0, float(raw.get("tint_opacity") or 0.0)))
    if tint and tint_strength:
        tint_layer = Image.new("RGBA", image.size, (*_hex_rgb(tint), 255))
        image = Image.blend(image, tint_layer, tint_strength)
        image.putalpha(alpha)
    effect_alpha = image.getchannel("A")
    shadow_distance = max(0, int(float(raw.get("shadow_distance") or raw.get("shadow_offset") or 0)))
    shadow_blur = max(0, int(float(raw.get("shadow_blur") or 0)))
    shadow_opacity = max(0.0, min(1.0, float(raw.get("shadow_opacity") if raw.get("shadow_opacity") is not None else 0.0)))
    if shadow_distance or shadow_blur or shadow_opacity:
        shadow_mask = effect_alpha.point(lambda value: round(value * shadow_opacity))
        shadow = Image.new("RGBA", image.size, (*_hex_rgb(raw.get("shadow_color"), (0, 0, 0)), 0))
        shadow.putalpha(shadow_mask)
        if shadow_blur:
            shadow = shadow.filter(ImageFilter.GaussianBlur(shadow_blur))
        shadow_canvas = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
        shadow_canvas.alpha_composite(shadow, (x + shadow_distance, y + shadow_distance))
        canvas.alpha_composite(shadow_canvas)
    glow_layers = max(0, min(8, int(float(raw.get("glow_layers") or 0))))
    glow_blur = max(0, int(float(raw.get("glow_blur") or 0)))
    if glow_layers and glow_blur:
        for layer_index in range(glow_layers, 0, -1):
            glow = Image.new("RGBA", image.size, (*_hex_rgb(raw.get("glow_color") or tint, (255, 255, 255)), 0))
            glow.putalpha(effect_alpha.point(lambda value, n=layer_index: round(value * min(1.0, 0.18 * n))))
            glow = glow.filter(ImageFilter.GaussianBlur(glow_blur * layer_index / glow_layers))
            canvas.alpha_composite(glow, (x, y))
    canvas.alpha_composite(image, (x, y))
    output.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(output, "PNG")


def _compose_visual_overlays(
    source: Path,
    spec: dict[str, Any],
    destination: Path,
    progress_callback,
    *,
    logo_path: Path | None = None,
    logo_overlay: dict[str, Any] | None = None,
    process_callback=None,
) -> Path:
    """Render saved overlays and logo onto one full-length base export."""
    from tempfile import TemporaryDirectory

    probe = ffprobe(str(source))
    video_stream = next((stream for stream in probe.get("streams", []) if stream.get("codec_type") == "video"), {})
    width = int(video_stream.get("width") or 1080)
    height = int(video_stream.get("height") or 1920)
    duration = max(0.1, float(video_stream.get("duration") or (probe.get("format") or {}).get("duration") or 0.0))
    requested_images = [item for item in spec.get("images") or [] if isinstance(item, dict)]
    requested_videos = [item for item in spec.get("videos") or [] if isinstance(item, dict)]
    missing_overlays = [
        str(item.get("path") or "")
        for item in (*requested_images, *requested_videos)
        if not Path(str(item.get("path") or "")).is_file()
    ]
    if missing_overlays:
        raise RuntimeError("composition_overlay_source_missing: " + ", ".join(missing_overlays[:5]))
    images = requested_images
    videos = requested_videos
    valid_logo = Path(str(logo_path)).resolve() if logo_path and Path(str(logo_path)).is_file() else None
    overlay_count = len(images) + len(videos) + (1 if valid_logo else 0)
    if overlay_count == 0:
        _remux_shortest(source, destination, process_callback=process_callback)
        progress_callback(1.0)
        return destination

    with TemporaryDirectory(prefix="zucker-compose-") as tmp:
        tmp_dir = Path(tmp)
        inputs: list[str] = ["-i", str(source)]
        filters = ["[0:v]setpts=PTS-STARTPTS,fps=30[base]"]
        current = "base"
        for index, raw in enumerate(images):
            canvas = tmp_dir / f"image-{index}.png"
            _image_overlay_canvas(Path(str(raw["path"])).resolve(), raw, width, height, canvas)
            inputs += ["-loop", "1", "-i", str(canvas)]
            start = max(0.0, float(raw.get("start_sec") or 0.0))
            end = min(duration, start + max(0.1, float(raw.get("duration_sec") or 3.0)))
            label = f"image_{index}"
            filters.append(f"[{index + 1}:v]format=rgba,setpts=PTS-STARTPTS,fps=30,trim=duration={max(0.1, end - start):.3f},setpts=PTS-STARTPTS+{start:.3f}/TB[{label}_src]")
            filters.append(f"[{current}][{label}_src]overlay=0:0:eof_action=pass:repeatlast=0:shortest=0[{label}_out]")
            current = f"{label}_out"

        for offset, raw in enumerate(videos, start=len(images)):
            inputs += ["-stream_loop", "-1", "-i", str(Path(str(raw["path"])).resolve())]
            start = max(0.0, float(raw.get("start_sec") or 0.0))
            end = min(duration, start + max(0.1, float(raw.get("duration_sec") or 3.0)))
            scale = max(2, int(width * max(0.02, min(1.0, float(raw.get("width") or 0.35)))))
            x = max(0, int(float(raw.get("x") or 0.5) * width - scale / 2))
            y = max(0, int(float(raw.get("y") or 0.5) * height - scale / 2))
            label = f"video_{offset}"
            filters.append(f"[{offset + 1}:v]format=rgba,scale={scale}:-2,colorchannelmixer=aa={max(0.0, min(1.0, float(raw.get('opacity') or 1.0))):.3f},trim=duration={max(0.1, end - start):.3f},setpts=PTS-STARTPTS+{start:.3f}/TB[{label}]")
            filters.append(f"[{current}][{label}]overlay={x}:{y}:eof_action=pass:repeatlast=0:shortest=0[{label}_out]")
            current = f"{label}_out"

        if valid_logo:
            logo_index = 1 + len(images) + len(videos)
            inputs += ["-loop", "1", "-i", str(valid_logo)]
            overlay = logo_overlay or {}
            logo_width = max(40, int(width * max(0.05, min(0.9, float(overlay.get("width", 0.22))))))
            logo_x = max(0.0, min(1.0, float(overlay.get("x", 0.5))))
            logo_y = max(0.0, min(1.0, float(overlay.get("y", 0.08))))
            filters.append(f"[{logo_index}:v]format=rgba,scale={logo_width}:-1,trim=duration={duration:.3f},setpts=PTS-STARTPTS[composition_logo]")
            filters.append(f"[{current}][composition_logo]overlay=(W-w)*{logo_x:.5f}:(H-h)*{logo_y:.5f}:eof_action=pass:repeatlast=0:shortest=0[with_logo]")
            current = "with_logo"

        ffmpeg = str(tool_status().get("ffmpeg_path") or "ffmpeg")
        command = [
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-nostdin", "-stats_period", "0.5", "-progress", "pipe:1",
            *inputs, "-filter_complex", ";".join(filters),
            "-map", f"[{current}]", "-map", "0:a?", "-t", f"{duration:.3f}",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "copy",
            "-avoid_negative_ts", "make_zero", "-shortest", str(destination),
        ]
        # Merge FFmpeg diagnostics into the progress stream. Reading stdout and
        # stderr independently can deadlock when one pipe fills during a long
        # H.264 composition, leaving the UI on the last reported percentage.
        pending_destination = destination.with_name(f".{destination.name}.{uuid.uuid4().hex}.part")
        command[-1:] = [*muxer_args_for(destination), str(pending_destination)]
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            start_new_session=(os.name == "posix"),
        )
        if process_callback:
            process_callback(process)
        diagnostics: list[str] = []
        timed_out = threading.Event()
        watchdog_stop = threading.Event()

        def watchdog() -> None:
            if not watchdog_stop.wait(FFMPEG_TIMEOUT_SECONDS):
                timed_out.set()
                _terminate_ffmpeg_process(process)

        watchdog_thread = threading.Thread(target=watchdog, daemon=True, name="zucker-ffmpeg-watchdog")
        watchdog_thread.start()
        try:
            assert process.stdout is not None
            progress_callback(0.0)
            last_progress = 0.0
            for raw_line in process.stdout:
                line = raw_line.strip()
                if line.startswith(("out_time_ms=", "out_time_us=")):
                    try:
                        raw_value = float(line.split("=", 1)[1])
                        value = raw_value / 1_000_000.0
                        last_progress = min(1.0, max(last_progress, value / duration))
                        progress_callback(last_progress)
                    except (TypeError, ValueError, ZeroDivisionError):
                        pass
                elif line:
                    diagnostics.append(line)
            return_code = process.wait()
            if timed_out.is_set():
                raise TimeoutError(f"ffmpeg overlay timed out after {FFMPEG_TIMEOUT_SECONDS}s")
            if return_code:
                raise subprocess.CalledProcessError(
                    return_code,
                    command,
                    stderr="\n".join(diagnostics[-20:]),
                )
            pending_destination.replace(destination)
            progress_callback(1.0)
        finally:
            watchdog_stop.set()
            if process.poll() is None:
                _terminate_ffmpeg_process(process)
            if process_callback:
                process_callback(None)
            pending_destination.unlink(missing_ok=True)
    return destination

def _invalidate_stale_sync_on_open(project: Project) -> None:
    if invalidate_stale_sync_artifact(project):
        LOGGER.warning("Invalidated stale sync_map.json for %s; sync will be recomputed", project.folder)
# This limit only matters for a plain browser tab (--dev mode), which has no
# choice but to upload file bytes over HTTP. The packaged desktop app
# references files in place by path (see handleDrop's file.path branch in
# web/app.js) and never needs to buffer a whole video through this server, so
# it gets no cap at all -- real camera/360 footage routinely runs many GB,
# and this used to block it even in the desktop app whenever the drag-drop
# path-detection fell through to the upload fallback.
BROWSER_UPLOAD_MAX_BYTES = 512 * 1024 * 1024
SHOW_PICTURE_SUFFIXES = {".png", ".webp", ".jpg", ".jpeg"}
DESKTOP_UPLOAD_MAX_BYTES = None


@dataclass
class AppState:
    """Mutable process state shared by API routes."""

    engine: PipelineEngine
    project: Project | None = None
    dev: bool = False
    wizard: WizardRunner | None = None
    composition: CompositionRunner = field(default_factory=CompositionRunner)
    auto_read: AutoReadRunner = field(default_factory=AutoReadRunner)


def create_app(project_path: str | None = None, dev: bool = False) -> Flask:
    """Create and configure the Flask application."""
    root = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[1]))
    app = Flask(__name__, static_folder=str(root / "web"), static_url_path="")
    app.config["MAX_CONTENT_LENGTH"] = BROWSER_UPLOAD_MAX_BYTES if dev else DESKTOP_UPLOAD_MAX_BYTES
    load_global_config()
    state = AppState(engine=PipelineEngine(), dev=dev, wizard=WizardRunner())
    if project_path:
        state.project = load_project(project_path)
        _invalidate_stale_sync_on_open(state.project)
        reconciled = reconcile_registered_inputs(state.project)
        migrated = migrate_project_normalization_cache(state.project)
        if reconciled or migrated:
            LOGGER.info("Reconciled registered inputs for %s", state.project.folder)
    app.config["ZUCKER_STATE"] = state

    if dev:
        _enable_cors(app)

    @app.before_request
    def start_request_timing() -> None:
        g.request_started = time.perf_counter()

    from server.updates import register_update_routes
    register_update_routes(app, state)
    from server.tutorial import register_tutorial_routes
    register_tutorial_routes(app)

    @app.after_request
    def add_no_cache_headers(response: Response) -> Response:
        elapsed_ms = (time.perf_counter() - g.request_started) * 1000
        response.headers["Server-Timing"] = f"app;dur={elapsed_ms:.1f}"
        if elapsed_ms >= 2000 and request.path.startswith("/api/"):
            LOGGER.warning("Slow request %s %s: %.1f ms (HTTP %s)", request.method, request.path, elapsed_ms, response.status_code)
        if request.path == "/" or request.path.endswith((".html", ".css", ".js", ".png")):
            response.headers["Cache-Control"] = "no-store, max-age=0"
        return response

    @app.errorhandler(RequestEntityTooLarge)
    def api_upload_too_large(_: RequestEntityTooLarge) -> tuple[Response, int]:
        limit_mb = int(app.config["MAX_CONTENT_LENGTH"] or 0) // (1024 * 1024)
        return error_response(
            "upload_too_large",
            f"Browser uploads are limited to {limit_mb} MB. Put large videos in the Inbox or use the desktop folder picker.",
            413,
        )

    @app.get("/")
    def index() -> Response:
        return send_from_directory(app.static_folder or "", "index.html")

    @app.get("/advanced")
    def advanced() -> Response:
        return send_from_directory(app.static_folder or "", "advanced.html")

    @app.post("/api/v1/project")
    def api_create_project() -> tuple[Response, int] | Response:
        body = _json_body()
        name = str(body.get("name") or "").strip()
        folder = str(body.get("folder") or "").strip()
        if not name or not folder:
            return error_response("bad_request", "name and folder are required", 400)
        try:
            state.project = create_project(name, folder)
            _remember_project(state.project)
            return jsonify(state.project.snapshot()), 201
        except ProjectError as exc:
            return error_response("project_error", str(exc), 409)

    @app.get("/api/v1/project")
    def api_get_project() -> Response:
        project = _require_project(state)
        if project.refresh_input_records(missing_invalidates=False):
            project.save()
        return jsonify(project.snapshot())

    @app.post("/api/v1/project/open")
    def api_open_project() -> Response:
        body = _json_body()
        folder = str(body.get("folder") or "").strip()
        if not folder:
            return error_response("bad_request", "folder is required", 400)
        try:
            state.composition.reset()
            state.project = load_project(folder)
            _invalidate_stale_sync_on_open(state.project)
            reconciled = reconcile_registered_inputs(state.project)
            migrated = migrate_project_normalization_cache(state.project)
            if reconciled or migrated:
                LOGGER.info("Reconciled registered inputs for %s", state.project.folder)
            _remember_project(state.project)
            return jsonify(state.project.snapshot())
        except ProjectError as exc:
            return error_response(
                "project_unrecoverable",
                "This project cannot be recovered. The videos in Drop Here are still available; create a new project.",
                409,
            )

    @app.post("/api/v1/inputs/videos")
    def api_register_videos() -> Response:
        project = _require_project(state)
        body = _json_body()
        paths = body.get("paths")
        append = bool(body.get("append", False))
        if not isinstance(paths, list) or not all(isinstance(path, str) for path in paths):
            return error_response("bad_request", "paths must be a list of strings", 400)
        try:
            return jsonify(register_selected_inputs(project, video_paths=paths, append_videos=append))
        except OSError as exc:
            return error_response("input_file_error", str(exc), 400)

    @app.post("/api/v1/inputs/master")
    def api_register_master() -> Response:
        project = _require_project(state)
        body = _json_body()
        master = str(body.get("master") or "").strip()
        songs = str(body.get("songs") or "").strip()
        if not master and not songs:
            return error_response("bad_request", "master or songs is required", 400)
        try:
            return jsonify(register_selected_inputs(project, master_path=master or None, songs_path=songs or None))
        except OSError as exc:
            return error_response("input_file_error", str(exc), 400)

    @app.get("/api/v1/inbox")
    def api_inbox() -> Response:
        try:
            return jsonify(scan_inbox())
        except OSError as exc:
            return error_response("inbox_error", str(exc), 500)

    @app.post("/api/v1/inbox/analysis/start")
    def api_inbox_analysis_start() -> Response:
        try:
            body = request.get_json(silent=True) or {}
            folder = body.get("folder")
            return jsonify(start_inbox_analysis(folder if isinstance(folder, str) and folder.strip() else None))
        except OSError as exc:
            return error_response("inbox_analysis_error", str(exc), 500)

    @app.get("/api/v1/settings/source-folders")
    def api_source_folders() -> Response:
        return jsonify({"source_folders": configured_source_folders()})

    @app.post("/api/v1/settings/source-folders")
    def api_save_source_folders() -> Response:
        body = _json_body()
        folders = body.get("source_folders", body.get("folders"))
        if not isinstance(folders, list) or not all(isinstance(folder, str) for folder in folders):
            return error_response("bad_request", "source_folders must be a list of absolute paths", 400)
        normalized = normalize_source_folders(folders)
        if not normalized:
            return error_response("bad_request", "Add at least one absolute source folder", 400)
        config = load_global_config()
        config["source_folders"] = normalized
        save_global_config(config)
        return jsonify({"source_folders": configured_source_folders()})

    @app.post("/api/v1/settings/master-audio-filter")
    def api_master_audio_filter() -> Response:
        body = _json_body()
        extensions = body.get("extensions")
        if not isinstance(extensions, list) or not all(isinstance(value, str) for value in extensions):
            return error_response("bad_request", "extensions must be a list", 400)
        normalized = normalize_master_audio_extensions(extensions)
        if not normalized:
            return error_response("bad_request", "Choose at least one audio master format", 400)
        config = load_global_config()
        config["master_audio_extensions"] = normalized
        save_global_config(config)
        return jsonify({"master_audio_extensions": normalized})

    @app.post("/api/v1/settings/personal-logo")
    def api_personal_logo() -> Response:
        config = load_global_config()
        branding_dir = app_home() / "Branding"
        branding_dir.mkdir(parents=True, exist_ok=True)
        source_path = ""
        uploaded = request.files.get("file")
        if uploaded and uploaded.filename:
            suffix = Path(uploaded.filename).suffix.lower()
            if suffix not in {".png", ".jpg", ".jpeg", ".webp"}:
                return error_response("bad_request", "Logo must be PNG, JPEG, or WebP", 400)
            destination = branding_dir / f"personal_logo{suffix}"
            uploaded.save(destination)
            source_path = str(destination)
        else:
            body = _json_body()
            raw_path = str(body.get("path") or "").strip()
            candidate = Path(raw_path).expanduser().resolve()
            if not raw_path or not candidate.is_file() or candidate.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp"}:
                return error_response("bad_request", "Choose a valid PNG, JPEG, or WebP logo", 400)
            destination = branding_dir / f"personal_logo{candidate.suffix.lower()}"
            shutil.copy2(candidate, destination)
            source_path = str(destination)
        config["personal_logo_path"] = source_path
        save_global_config(config)
        return jsonify({"personal_logo_path": source_path})

    @app.get("/api/v1/wizard/logo")
    def api_wizard_logo() -> Response:
        project = _require_project(state)
        wizard = project.data.setdefault("settings", {}).setdefault("wizard", {})
        custom = Path(str(wizard.get("reel_logo_path") or "")).expanduser()
        config = load_global_config()
        default = _default_brand_logo()
        mode = str(wizard.get("reel_logo_mode") or ("custom" if custom.is_file() else "none"))
        if mode not in {"custom", "default", "none"}:
            mode = "none"
        def versioned(url: str, path: Path) -> str:
            try:
                stat = path.stat()
                return f"{url}?v={stat.st_mtime_ns}-{stat.st_size}"
            except OSError:
                return url
        return jsonify({
            "mode": mode,
            "custom": {"path": str(custom), "url": versioned("/api/v1/wizard/logo/project", custom)} if custom.is_file() else None,
            "default": {"path": str(default), "url": versioned("/api/v1/wizard/logo/default", default)} if default.is_file() else None,
            "overlay": wizard.get("reel_logo_overlay") or {"x": 0.5, "y": 0.08, "width": 0.22},
        })

    @app.post("/api/v1/wizard/logo")
    def api_wizard_logo_upload() -> Response:
        project = _require_project(state)
        uploaded = request.files.get("file")
        raw_path = str(request.form.get("path") or "").strip()
        source = Path(raw_path).expanduser().resolve() if raw_path else None
        suffix = Path(uploaded.filename).suffix.lower() if uploaded and uploaded.filename else (source.suffix.lower() if source else "")
        if suffix not in {".png", ".jpg", ".jpeg", ".webp"}:
            return error_response("bad_request", "Logo must be PNG, JPEG, or WebP", 400)
        destination = project.folder / f"overlay_logo{suffix}"
        for old in project.folder.glob("overlay_logo.*"):
            old.unlink(missing_ok=True)
        if uploaded and uploaded.filename:
            uploaded.save(destination)
        elif source and source.is_file():
            shutil.copy2(source, destination)
        else:
            return error_response("bad_request", "Choose a valid logo file", 400)
        wizard = project.data.setdefault("settings", {}).setdefault("wizard", {})
        wizard["reel_logo_path"] = str(destination.resolve())
        wizard["reel_logo_mode"] = "custom"
        project.save()
        return jsonify({"path": str(destination.resolve()), "url": "/api/v1/wizard/logo/project", "name": destination.name})

    @app.delete("/api/v1/wizard/logo")
    def api_wizard_logo_remove() -> Response:
        project = _require_project(state)
        wizard = project.data.setdefault("settings", {}).setdefault("wizard", {})
        for old in project.folder.glob("overlay_logo.*"):
            old.unlink(missing_ok=True)
        wizard["reel_logo_path"] = ""
        wizard["reel_logo_mode"] = "none"
        project.save()
        return jsonify({"ok": True})

    @app.get("/api/v1/wizard/logo/project")
    def api_wizard_logo_project_file() -> Response:
        project = _require_project(state)
        wizard = project.data.setdefault("settings", {}).setdefault("wizard", {})
        path = Path(str(wizard.get("reel_logo_path") or ""))
        if not path.is_file() or path.parent.resolve() != project.folder.resolve():
            return error_response("not_found", "No project logo", 404)
        return send_file(str(path))

    @app.get("/api/v1/wizard/logo/default")
    def api_wizard_logo_default_file() -> Response:
        path = _default_brand_logo()
        if not path.is_file():
            return error_response("not_found", "No default brand logo", 404)
        return send_file(str(path))

    @app.post("/api/v1/inbox/register")
    def api_inbox_register() -> Response:
        project = _require_project(state)
        body = _json_body()
        master = body.get("master")
        songs = body.get("songs")
        videos = body.get("videos") or []
        if master is not None and not isinstance(master, str):
            return error_response("bad_request", "master must be a string path", 400)
        if songs is not None and not isinstance(songs, str):
            return error_response("bad_request", "songs must be a string path", 400)
        if not isinstance(videos, list) or not all(isinstance(path, str) for path in videos):
            return error_response("bad_request", "videos must be a list of string paths", 400)
        if master is None and songs is None and not videos:
            return error_response("bad_request", "select at least one input", 400)
        try:
            return jsonify(register_selected_inputs(project, master, songs, videos, append_videos=True))
        except OSError as exc:
            return error_response("input_file_error", str(exc), 400)

    @app.post("/api/v1/inputs/upload")
    def api_inputs_upload() -> Response:
        project = _require_project(state)
        max_bytes = app.config["MAX_CONTENT_LENGTH"]
        if max_bytes is not None and request.content_length and request.content_length > max_bytes:
            limit_mb = int(max_bytes) // (1024 * 1024)
            return error_response(
                "upload_too_large",
                f"Browser uploads are limited to {limit_mb} MB. Put large videos in the Inbox or use the desktop folder picker.",
                413,
            )
        files = list(request.files.getlist("files"))
        if not files:
            return error_response("bad_request", "multipart field files is required", 400)
        try:
            return jsonify(save_uploads(project, files))
        except OSError as exc:
            return error_response("upload_error", str(exc), 400)

    @app.get("/api/v1/inputs/suggestions/songs")
    def api_songs_suggestions() -> Response:
        project = _require_project(state)
        master = project.data.get("inputs", {}).get("master")
        master_path = master.get("path") if master else None
        return jsonify({"songs": suggest_songs_json(master_path)})

    @app.post("/api/v1/wizard/upload")
    def api_wizard_upload() -> Response:
        max_bytes = app.config["MAX_CONTENT_LENGTH"]
        if max_bytes is not None and request.content_length and request.content_length > max_bytes:
            limit_mb = int(max_bytes) // (1024 * 1024)
            return error_response(
                "upload_too_large",
                f"Browser uploads are limited to {limit_mb} MB. Put large videos in the Inbox or use the desktop folder picker.",
                413,
            )
        # Raw browser uploads stream straight to the selected disk, avoiding
        # Werkzeug multipart spooling followed by a second full media copy.
        if request.mimetype == "application/octet-stream":
            name = unquote(request.headers.get("X-Zucker-Filename", ""))
            if not name:
                return error_response("bad_request", "filename is required", 400)
            files = [FileStorage(stream=request.stream, filename=name)]
        else:
            files = list(request.files.getlist("files"))
        if not files:
            return error_response("bad_request", "multipart field files is required", 400)
        upload_dir = app_home() / "WizardUploads"
        upload_dir.mkdir(parents=True, exist_ok=True)
        saved: list[str] = []
        for storage in files:
            destination = save_media_upload(storage, upload_dir)
            saved.append(str(destination.resolve()))
        return jsonify(classify_paths(saved, allow_still=True))

    @app.post("/api/v1/wizard/reel-overlay")
    def api_wizard_reel_overlay() -> Response:
        storage = request.files.get("file")
        if not storage or not storage.filename:
            return error_response("bad_request", "file is required", 400)
        suffix = Path(storage.filename).suffix.lower()
        if suffix not in {".png", ".webp", ".jpg", ".jpeg"}:
            return error_response("bad_request", "Reel overlays must be PNG, WEBP, or JPEG images", 400)
        destination_dir = app_home() / "ReelOverlays"
        destination_dir.mkdir(parents=True, exist_ok=True)
        payload = storage.read()
        digest = hashlib.sha256(payload).hexdigest()
        for existing in sorted(destination_dir.iterdir()) if destination_dir.exists() else []:
            if existing.is_file() and existing.suffix.lower() in {".png", ".webp", ".jpg", ".jpeg"}:
                try:
                    if hashlib.sha256(existing.read_bytes()).hexdigest() == digest:
                        return jsonify({"path": str(existing.resolve()), "url": f"/api/v1/wizard/reel-overlay/{existing.name}", "reused": True})
                except OSError:
                    continue
        destination = unique_destination(destination_dir / Path(storage.filename).name)
        destination.write_bytes(payload)
        return jsonify({"path": str(destination.resolve()), "url": f"/api/v1/wizard/reel-overlay/{destination.name}"})

    @app.post("/api/v1/wizard/reel-video-overlay")
    def api_wizard_reel_video_overlay() -> Response:
        storage = request.files.get("file")
        if not storage or not storage.filename:
            return error_response("bad_request", "file is required", 400)
        suffix = Path(storage.filename).suffix.lower()
        if suffix not in {".mp4", ".mov", ".m4v", ".webm"}:
            return error_response("bad_request", "Video overlays must be MP4, MOV, M4V, or WEBM", 400)
        destination_dir = app_home() / "ReelOverlays"
        destination_dir.mkdir(parents=True, exist_ok=True)
        payload = storage.read()
        digest = hashlib.sha256(payload).hexdigest()
        for existing in sorted(destination_dir.iterdir()) if destination_dir.exists() else []:
            if existing.is_file() and existing.suffix.lower() in {".mp4", ".mov", ".m4v", ".webm"}:
                try:
                    if hashlib.sha256(existing.read_bytes()).hexdigest() == digest:
                        return jsonify({"path": str(existing.resolve()), "url": f"/api/v1/wizard/reel-video-overlay/{existing.name}", "reused": True})
                except OSError:
                    continue
        destination = unique_destination(destination_dir / Path(storage.filename).name)
        destination.write_bytes(payload)
        return jsonify({"path": str(destination.resolve()), "url": f"/api/v1/wizard/reel-video-overlay/{destination.name}"})

    @app.get("/api/v1/wizard/flyers")
    def api_wizard_flyers() -> Response:
        root = app_home() / "ReelOverlays"
        root.mkdir(parents=True, exist_ok=True)
        allowed = {".png", ".webp", ".jpg", ".jpeg"}
        items = []
        for path in sorted(root.iterdir(), key=lambda item: item.name.lower()):
            if not path.is_file() or path.suffix.lower() not in allowed:
                continue
            items.append({"name": path.name, "path": str(path.resolve()), "url": f"/api/v1/wizard/reel-overlay/{path.name}"})
        return jsonify({"items": items})

    @app.delete("/api/v1/wizard/flyers/<path:filename>")
    def api_wizard_flyer_delete(filename: str) -> Response:
        """Remove a flyer from the reusable library without breaking projects."""
        root = (app_home() / "ReelOverlays").resolve()
        candidate = (root / Path(filename).name).resolve()
        if candidate.parent != root or not candidate.is_file():
            return error_response("not_found", "Flyer not found", 404)
        digest = hashlib.sha256(candidate.read_bytes()).hexdigest()
        used_by: list[str] = []
        for summary in list_projects():
            try:
                other = load_project(summary["path"])
            except ProjectError:
                continue
            wizard = other.data.get("settings", {}).get("wizard", {})
            references = []
            for item in (wizard.get("reel_image_overlays") or []):
                if isinstance(item, dict): references.append(item.get("path"))
            for item in (json.loads((other.folder / "overlay_spec.json").read_text(encoding="utf-8")).get("images") or []) if (other.folder / "overlay_spec.json").is_file() else []:
                if isinstance(item, dict): references.append(item.get("path"))
            for raw in references:
                try:
                    if Path(str(raw or "")).expanduser().resolve() == candidate:
                        used_by.append(str(other.folder))
                        break
                except (OSError, RuntimeError):
                    continue
        if used_by:
            return jsonify({"ok": True, "removed": False, "retained": True, "sha256": digest, "used_by": used_by})
        candidate.unlink()
        return jsonify({"ok": True, "removed": True, "retained": False, "sha256": digest, "used_by": []})

    @app.get("/api/v1/wizard/reel-overlay/<path:filename>")
    def api_wizard_reel_overlay_file(filename: str) -> Response:
        # Browsers cannot load an absolute local path; serve only uploaded
        # overlays from the dedicated directory.
        return send_from_directory(app_home() / "ReelOverlays", Path(filename).name)

    @app.get("/api/v1/wizard/reel-video-overlay/<path:filename>")
    def api_wizard_reel_video_overlay_file(filename: str) -> Response:
        return send_from_directory(app_home() / "ReelOverlays", Path(filename).name)

    @app.post("/api/v1/wizard/songs")
    def api_wizard_songs() -> Response:
        body = _json_body()
        songs_path = body.get("songs")
        if songs_path is not None and not isinstance(songs_path, str):
            return error_response("bad_request", "songs must be a string path", 400)
        return jsonify({"songs": wizard_song_options(songs_path)})

    @app.post("/api/v1/wizard/start")
    def api_wizard_start() -> Response:
        body = _json_body()
        page_id = body.get("page_id")
        if page_id is not None and (not isinstance(page_id, str) or not re.fullmatch(r"[a-f0-9-]{36}", page_id)):
            return error_response("bad_request", "Invalid page identity", 400)
        requested_id = str(body.get("project_id") or "")
        if requested_id and (state.project is None or not same_project_path(requested_id, str(state.project.folder))):
            return error_response("project_mismatch", "The selected project is no longer open", 409)
        if (state.project is not None and body.get("platform") == "youtube"
                and state.project.data["stages"]["sync"].get("status") == "done"
                and _project_matches_inputs(state.project, str(body.get("master") or ""), body.get("songs") or None, body.get("videos") or [])):
            from server.camera_sync import pending_camera_timing
            pending = pending_camera_timing(state.project)
            if pending:
                return jsonify(error={"code": "camera_sync_required", "message": "Confirm camera timing before building the edit"}, cameras=pending), 409
        if body.get("platform") == "show":
            if state.project is None:
                return error_response("bad_request", "Save the project location first", 400)
            videos = [str(path) for path in body.get("videos") or [] if isinstance(path, str)]
            style = str(body.get("show_style") or "choe")
            if "captions_english" in body:
                state.project.data.setdefault('settings',{}).setdefault('wizard',{})['captions_english']=bool(body['captions_english'])
            state.project.data.setdefault('settings',{}).setdefault('wizard',{}).setdefault('show',{})['style']=style
            state.project.save()
            podcast = style == "podcast"
            if podcast:
                # The cameras and microphones of the podcast setup make the program first; the
                # rest is automatic (no effects, no review), with English subtitles or none.
                from core import show_caption_layout, show_podcast
                setup = show_podcast.load_setup(state.project)
                if not setup.get("people") or not setup.get("cameras"):
                    return error_response("bad_request", "Add the microphones and cameras of the podcast", 400)
                show_caption_layout.set_enabled(state.project, bool(body.get("show_captions", True)))
            elif style == "storytelling":
                from core import show_story
                story = show_story.setup(state.project)
                if not story.get("narration") or not story.get("clips"):
                    return error_response("bad_request", "Add the narration and the pictures or clips of the story", 400)
            elif not videos:
                return error_response("bad_request", "Add the video where you talk", 400)
            registered = {str(record.get("path")) for record in state.project.data.get("inputs", {}).get("videos", [])}
            chosen = str(body.get("show_main") or "")
            source = ("podcast" if podcast else "storytelling" if style == "storytelling"
                      else chosen if chosen in videos else next((path for path in videos if path in registered), videos[0]))
            language = str(body.get("show_language") or "").strip().lower() or None
            gags = str(body.get("show_gags") or "claude")
            # The person's own idea, asked before anything is planned (core.show_brief).
            from core import show_brief
            try:
                show_brief.save(state.project, str(body.get("show_idea_mode") or "automatic"), str(body.get("show_idea") or ""),
                                str(body.get("show_idea_source") or "typed"))
            except ValueError as exc:
                return error_response("idea_needed", str(exc), 400)
            state.project.data.setdefault("settings",{}).setdefault("wizard",{})["show_auto_research"]=bool(body.get("show_auto_research",True))
            state.project.save()
            # The other videos and photos of the project are its close-ups.
            resources = [] if podcast or style == "storytelling" else [path for path in registered if path != source] + [str(path) for path in body.get("show_photos") or [] if isinstance(path, str)]
            try:
                job = state.wizard.start_show(state.project, source, style if style in {"choe", "calm", "fast", "normal", "podcast", "storytelling"} else "choe", language,
                                              "off" if podcast else gags if gags in {"claude", "keywords", "off"} else "claude",
                                              review=bool(body.get("show_review", True)), resources=resources)
            except RuntimeError as exc:
                return error_response("wizard_busy", str(exc), 409)
            state.composition.reset()
            if page_id:
                state.wizard.claim_page(page_id)
            return jsonify(serialize_wizard_job(job)), 202
        if body.get("platform") == "medley":
            try:
                if state.project is None:
                    return error_response("bad_request", "Save the project location first", 400)
                entries = body.get("medley_entries")
                if not isinstance(entries, list) or not entries or not all(isinstance(row, dict) and isinstance(row.get("video"), str) and isinstance(row.get("audio", ""), str) for row in entries):
                    return error_response("bad_request", "Choose videos and their audio for Medley", 400)
                allowed = set(body.get("videos") or [])
                if any(row["video"] not in allowed for row in entries):
                    return error_response("bad_request", "Medley videos must be in this project's inputs", 400)
                job = state.wizard.start_medley(state.project, entries, float(body.get("medley_duration_sec", 180)), float(body.get("medley_gap_sec", .5)), float(body.get("medley_fade_sec", .5)))
                state.composition.reset()
                if page_id:
                    state.wizard.claim_page(page_id)
                return jsonify(serialize_wizard_job(job)), 202
            except (ValueError, TypeError, RuntimeError) as exc:
                return error_response("bad_request", str(exc), 400)
        name = str(body.get("name") or "").strip()
        platform = str(body.get("platform") or "").strip().lower()
        master = str(body.get("master") or "").strip()
        songs = str(body.get("songs") or "").strip() or None
        videos = body.get("videos") or []
        platform = str(body.get("platform") or "youtube")
        try:
            audio_trim = _audio_trim_from_body(body)
        except ValueError as exc:
            return error_response("invalid_loop", str(exc), 400)
        spherical_landmarks = _spherical_landmarks_from_body(body)
        spherical_landmark_profiles = body.get("spherical_landmarks_by_source") or {}
        if not isinstance(spherical_landmark_profiles, dict):
            spherical_landmark_profiles = {}
        if not spherical_landmark_profiles and state.project is not None:
            spherical_landmark_profiles = (
                state.project.data.get("settings", {}).get("spherical_landmarks_by_source") or {}
            )
        spherical_source_path = str(body.get("spherical_source_path") or "").strip()
        camera_role_weights = _camera_role_weights_from_body(body)
        fixed_rear_motion = _fixed_rear_motion_from_body(body)
        spherical_motion = _spherical_motion_from_body(body)
        spherical_mode = _spherical_mode_from_body(body)
        spherical_sweep = _spherical_sweep_from_body(body)
        sweep_speed_deg_per_sec = _sweep_speed_from_body(body)
        reel_duration_sec = _backstage_duration_from_body(body) if platform == "backstage" else _reel_duration_from_body(body)
        reel_aspect = _reel_aspect_from_body(body)
        reel_mix_vertical_ratio = _reel_mix_vertical_ratio_from_body(body)
        reel_cuts_per_source = _reel_cuts_per_source_from_body(body)
        reel_text_overlays = _reel_text_overlays_from_body(body)
        reel_image_overlays = _reel_image_overlays_from_body(body)
        transition_type = str(body.get("transition_type") or "auto").strip().lower()
        allowed_transition_types = {"auto", "none"} | set(TRANSITION_LIBRARY)
        if transition_type not in allowed_transition_types:
            return error_response("bad_request", "transition_type is not a supported native transition", 400)
        backstage_messages = body.get("backstage_messages") or []
        if not isinstance(backstage_messages, list) or not all(isinstance(value, str) for value in backstage_messages):
            return error_response("bad_request", "backstage_messages must be a list of strings", 400)
        backstage_messages = [value.strip() for value in backstage_messages if value.strip()][:4]
        _save_last_reel_overlays(reel_text_overlays, reel_image_overlays)
        if platform not in {"youtube", "instagram", "tiktok", "reel", "360", "backstage"}:
            return error_response("bad_request", "platform must be youtube, reel, instagram, tiktok, 360, or backstage", 400)
        if not isinstance(videos, list) or not all(isinstance(path, str) for path in videos) or not videos:
            return error_response("missing_video", t("missing_video"), 400)
        embedded_source_audio = platform in {"reel", "360"} and _single_video_has_audio(videos)
        if not master and platform != "backstage" and not embedded_source_audio:
            return error_response("missing_master", t("missing_master"), 400)
        try:
            if state.project is not None:
                state.project.data.setdefault("settings", {}).setdefault("wizard", {})["instrument_highlights"] = bool(body.get("instrument_highlights"))
                state.project.save()
            backstage_whisper_model = str(body.get("backstage_whisper_model") or "medium")
            if platform == "backstage" and backstage_whisper_model not in {"small", "medium", "large-v3"}:
                return error_response("bad_request", "Choose small, medium or large-v3 for Backstage Whisper", 400)
            options = {
                "name": name or "New Jam",
                "platform": platform,
                "song_choice": body.get("song_index", body.get("song_choice")),
                "audio_trim": audio_trim,
                "spherical_landmarks": spherical_landmarks,
                "spherical_landmark_profiles": spherical_landmark_profiles,
                "spherical_source_path": spherical_source_path,
                "camera_role_weights": camera_role_weights,
                "fixed_rear_motion": fixed_rear_motion,
                "spherical_motion": spherical_motion,
                "spherical_mode": spherical_mode,
                "spherical_sweep": spherical_sweep,
                "sweep_speed_deg_per_sec": sweep_speed_deg_per_sec,
                "reel_duration_sec": reel_duration_sec,
                "backstage_target_duration_sec": reel_duration_sec if platform == "backstage" else None,
                "backstage_whisper_model": backstage_whisper_model,
                "reel_aspect": reel_aspect,
                "reel_mix_vertical_ratio": reel_mix_vertical_ratio,
                "reel_cuts_per_source": reel_cuts_per_source,
                "reel_text_overlays": reel_text_overlays,
                "reel_image_overlays": reel_image_overlays,
                "backstage_messages": backstage_messages,
                "transition_type": transition_type,
                "master_path": master,
                "songs_path": songs,
                "video_paths": videos,
            }
            background = state.wizard._job
            if (state.project is not None and background and background.background_ingest
                    and background.status in {"running", "waiting_choice"}
                    and same_project_path(background.project_path, str(state.project.folder))):
                if not _project_matches_inputs(state.project, master, songs, videos):
                    return error_response("project_mismatch", "Inputs changed; return to the files page before continuing", 409)
                if str(state.project.data["settings"].get("wizard", {}).get("platform")) != platform:
                    return error_response("project_mismatch", "Edit type changed; return to the files page before continuing", 409)
                _apply_run_options(state.project, body)
                state.project.save()
                job = state.wizard.start(**options)
                if page_id:
                    state.wizard.claim_page(page_id)
                return jsonify(serialize_wizard_job(job)), 202
            if state.project is not None and state.wizard._prepared_project is None:
                if _project_matches_inputs(state.project, master, songs, videos) and _project_can_skip_prepare(state.project, platform):
                    _apply_run_options(state.project, body)
                    state.project.save()
                    state.wizard.adopt_prepared_project(state.project)
                    job = state.wizard.start(**options)
                    if page_id:
                        state.wizard.claim_page(page_id)
                    return jsonify(serialize_wizard_job(job)), 202
                else:
                    _apply_run_options(state.project, body)
                    state.project.save()
                    job = state.wizard.start_existing(state.project, **options)
                    if page_id:
                        state.wizard.claim_page(page_id)
                    return jsonify(serialize_wizard_job(job)), 202
            matching_project = state.project if _can_reuse_prepared_project(state.project, master, songs, videos) else find_project_by_inputs(master, songs, videos)
            if matching_project and _project_can_skip_prepare(matching_project, platform):
                state.project = matching_project
                state.wizard.adopt_prepared_project(state.project)
            elif matching_project:
                state.project = matching_project
                state.wizard.prepare_existing(matching_project, platform=platform)
            seed_project = state.wizard._prepared_project or state.project
            if seed_project is not None:
                _apply_run_options(seed_project, body)
                seed_project.save()
            job = state.wizard.start(**options)
            if page_id:
                state.wizard.claim_page(page_id)
            return jsonify(serialize_wizard_job(job)), 202
        except RuntimeError as exc:
            return error_response("wizard_busy", str(exc), 409)
        except OSError as exc:
            return error_response("input_file_error", str(exc), 400)

    def can_prepare_review(project):
        status = state.wizard.status().get("status")
        if (state.composition.status(project) or {}).get("status") in {"running", "cancelling"}:
            return False
        if status == "idle":
            status = _project_wizard_status(project).get("status")
        if status == "waiting_review":
            return True
        # A failed export does not invalidate the authored plan. After cold
        # recovery its short preview caches may need rebuilding; preserve the
        # export failure while allowing review when no processing is active.
        stages=project.data.get("stages") or {}
        return (status == "failed" and stages.get("export", {}).get("status") == "failed"
                and all(stages.get(name, {}).get("status") == "done" for name in ("cut", "edit"))
                and not any(stage.get("status") in {"running", "failed"}
                            for name,stage in stages.items() if name != "export")
                and (project.artifacts_dir/"edit_plan.json").is_file())

    @app.get("/api/v1/wizard/review")
    def api_wizard_review() -> Response:
        project = state.project or _active_wizard_project(state)
        if not project:
            return error_response("not_ready", "The edit plan is not ready yet", 409)
        try:
            # Never hold the HTTP request open while decoding every original
            # 360 source. Return placeholders immediately and let the browser
            # poll the render-status file as each thumbnail becomes ready.
            render_missing = request.args.get("render", "1") != "0"
            # When a user edits ONE shot, do not ask the server to rebuild
            # missing previews for the rest of an already authored edit.
            target_shot = request.args.get("shot", type=int)
            items = review_items(project, render_missing=False)
            if render_missing:
                pending = {
                    int(item["index"])
                    for item in items
                    if item.get("thumbnail_status") == "missing"
                    and (target_shot is None or item["index"] == target_shot)
                }
                if can_prepare_review(project):
                    missing = pending | {
                        item["index"] for item in items
                        if not item["preview_ready"] and not item["preview_error"]
                        and item["thumbnail_status"] != "failed"
                        and (target_shot is None or item["index"] == target_shot
                             or project.data.get("settings", {}).get("wizard", {}).get("platform") == "youtube")
                    }
                    if missing:
                        review_previews.PREFETCH.start(project, priority=target_shot,
                                                       indices=missing)
                else:
                    _queue_review_thumbnail_render(project, pending)
            return jsonify({
                "items": items,
                "platform": project.data.get("settings", {}).get("wizard", {}).get("platform"),
            })
        except Exception as exc:
            LOGGER.exception("Review items failed for %s", project.folder)
            return error_response("review_render_failed", str(exc) or "Review thumbnail render failed", 500)

    @app.get("/api/v1/wizard/paper-edit")
    def api_wizard_paper_edit() -> Response:
        project = state.project or _active_wizard_project(state)
        if not project:
            return error_response("not_ready", "The Backstage paper edit is not ready yet", 409)
        path = project.artifacts_dir / "backstage_paper_edit.json"
        try:
            return jsonify(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, json.JSONDecodeError) as exc:
            return error_response("paper_edit_unavailable", str(exc), 409)

    @app.get("/api/v1/wizard/paper-edit/thumbnail/<cut_id>")
    def api_wizard_paper_edit_thumbnail(cut_id: str) -> Response:
        project = state.project or _active_wizard_project(state)
        if not project or not cut_id.startswith("backstage-"):
            return error_response("not_found", "paper-edit thumbnail not found", 404)
        try:
            paper = json.loads((project.artifacts_dir / "backstage_paper_edit.json").read_text(encoding="utf-8"))
            cut = next(row for row in paper.get("cuts") or [] if str(row.get("id")) == cut_id)
            output = project.cache_dir / "paper_edit" / f"{cut_id}.jpg"
            output.parent.mkdir(parents=True, exist_ok=True)
            if not output.exists():
                ffmpeg = tool_status().get("ffmpeg_path")
                if not ffmpeg:
                    return error_response("not_ready", "ffmpeg is unavailable", 503)
                source = str(cut.get("source_path") or "")
                command = [str(ffmpeg), "-y", "-hide_banner", "-loglevel", "error", "-ss", str(cut.get("in_sec") or 0), "-i", source, "-frames:v", "1", "-vf", "scale=320:-2", str(output)]
                result = subprocess.run(command, capture_output=True, text=True, check=False)
                if result.returncode != 0:
                    return error_response("thumbnail_failed", result.stderr.strip() or "thumbnail render failed", 500)
            return send_from_directory(output.parent, output.name)
        except (OSError, StopIteration, ValueError, json.JSONDecodeError) as exc:
            return error_response("paper_edit_thumbnail_failed", str(exc), 404)

    @app.post("/api/v1/wizard/paper-edit/approve")
    def api_wizard_paper_edit_approve() -> Response:
        state.project = state.project or _active_wizard_project(state)
        body = _json_body()
        rejected = body.get("rejected") or []
        if not isinstance(rejected, list) or not all(isinstance(value, (str, int)) for value in rejected):
            return error_response("bad_request", "rejected must be a list of paper-edit ids", 400)
        try:
            status = state.wizard.status()
            if status.get("status") != "waiting_paper_edit":
                state.wizard.adopt_paper_edit(state.project)
            job = state.wizard.approve_paper_edit(state.project, [str(value) for value in rejected])
            return jsonify(serialize_wizard_job(job)), 202
        except (RuntimeError, ValueError) as exc:
            return error_response("paper_edit_approve_failed", str(exc), 409)

    @app.post("/api/v1/wizard/paper-edit/text")
    def api_wizard_paper_edit_text() -> Response:
        project = state.project or _active_wizard_project(state)
        body = _json_body()
        cut_id = str(body.get("id") or "").strip()
        text = str(body.get("text") or "").strip()
        if not project or not cut_id or len(text) > 1000:
            return error_response("bad_request", "id and a subtitle text up to 1000 characters are required", 400)
        try:
            paper_path = project.artifacts_dir / "backstage_paper_edit.json"
            edit_path = project.artifacts_dir / "backstage_edit.json"
            paper = json.loads(paper_path.read_text(encoding="utf-8"))
            edit = json.loads(edit_path.read_text(encoding="utf-8"))
            index = next((index for index, cut in enumerate(paper.get("cuts") or []) if str(cut.get("id")) == cut_id), None)
            segment_index = next((index for index, segment in enumerate(edit.get("segments") or []) if str(segment.get("id") or f"backstage-{index:04d}") == cut_id), None)
            if index is None or segment_index is None:
                return error_response("not_found", "paper-edit cut not found", 404)
            # This endpoint is a text edit, not an edit-plan rebuild. Keep
            # every in/out/duration/timestamp byte untouched and address the
            # cue by its stable id.
            update_backstage_cue_text({"cues": paper["cuts"]}, cut_id, text)
            paper["cuts"][index]["subtitle_text"] = text
            paper["cuts"][index]["text"] = text
            edit["segments"][segment_index]["text"] = text
            edit["segments"][segment_index]["subtitle_text"] = text
            paper_path.write_text(json.dumps(paper, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            edit_path.write_text(json.dumps(edit, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            project.mark_all_stale_from("export")
            project.save()
            return jsonify(paper)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            return error_response("paper_edit_text_failed", str(exc), 409)

    @app.post("/api/v1/wizard/paper-edit/mark")
    def api_wizard_paper_edit_mark() -> Response:
        project = state.project or _active_wizard_project(state)
        body = _json_body()
        cut_id = str(body.get("id") or "").strip()
        mark = str(body.get("mark") or "").strip().lower()
        if not project or not cut_id or mark not in {"keep", "drop", "closing"}:
            return error_response("bad_request", "id and mark (keep, drop, closing) are required", 400)
        try:
            paper_path = project.artifacts_dir / "backstage_paper_edit.json"
            edit_path = project.artifacts_dir / "backstage_edit.json"
            paper = json.loads(paper_path.read_text(encoding="utf-8"))
            edit = json.loads(edit_path.read_text(encoding="utf-8"))
            index = next((i for i, cut in enumerate(paper.get("cuts") or []) if str(cut.get("id")) == cut_id), None)
            if index is None:
                return error_response("not_found", "paper-edit cut not found", 404)
            cut = paper["cuts"][index]
            record_feedback(str(cut.get("source_path") or ""), float(cut.get("in_sec") or 0), float(cut.get("out_sec") or 0), mark, cut.get("text_original", ""), cut.get("english_text", ""), cut.get("selection_reason", ""))
            cut["mark"] = mark
            cut["status"] = "dropped" if mark == "drop" else "pending"
            segments = list(edit.get("segments") or [])
            from core.stages.backstage import selection_summary
            segment = next((item for i, item in enumerate(segments) if str(item.get("id") or f"backstage-{i:04d}") == cut_id), None)
            if segment is None:
                return error_response("not_found", "paper-edit segment not found", 404)
            segment["paper_mark"] = mark
            edit["segments"] = segments
            edit.update(selection_summary(segments))
            paper.update(selection_summary(segments))
            for order, row in enumerate(paper.get("cuts") or [], 1):
                row["order"] = order
            write = lambda path, payload: path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            write(paper_path, paper)
            write(edit_path, edit)
            project.mark_all_stale_from("export")
            project.save()
            return jsonify(paper)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            return error_response("paper_edit_mark_failed", str(exc), 409)

    @app.post("/api/v1/wizard/review/replace")
    def api_wizard_review_replace() -> Response:
        project = state.project or _active_wizard_project(state)
        body = _json_body()
        rejected = body.get("rejected") or []
        if not project or not isinstance(rejected, list) or len(rejected) != 1 or not all(type(value) is int for value in rejected):
            return error_response("bad_request", "Select exactly one shot to replace", 400)
        if state.wizard.status().get("status") in {"running", "cancelling"}:
            return error_response("wizard_busy", "Wait for or cancel the export before changing frames", 409)
        try:
            result = replace_slots(project, rejected)
            replaced = {int(value) for value in result.get("replaced", [])}
            if replaced:
                if state.wizard.status().get('status') == 'waiting_review':
                    # A manual change only invalidates its own preview. Never
                    # restart prefetch for every shot in an authored edit.
                    review_previews.PREFETCH.start(project, priority=next(iter(replaced)), indices=replaced)
                else:
                    _queue_review_thumbnail_render(project, replaced)
            return jsonify(result)
        except Exception:
            LOGGER.exception("Review replacement failed for %s", project.folder)
            return error_response("review_replace_failed", "Could not replace the rejected shots", 500)

    @app.post("/api/v1/wizard/review/render")
    def api_wizard_review_render() -> Response:
        try:
            state.project = state.project or _active_wizard_project(state)
            if state.project is None:
                # A Frames screen left open after "New project" can still ask.
                return error_response("not_ready", "No project is active; open the project again to render its shots", 409)
            body = _json_body()
            if body.get("transitions") is not None:
                set_review_transition_types(state.project, body.get("transitions"))
            # Hover previews are a convenience; the final render gets the CPU.
            review_previews.PREFETCH.stop()
            job = state.wizard.render_review(state.project)
            return jsonify(serialize_wizard_job(job)), 202
        except (RuntimeError, ValueError) as exc:
            return error_response("review_render_failed", str(exc), 409)

    @app.get("/api/v1/wizard/review/preview/<int:index>")
    def api_wizard_review_preview(index: int) -> Response:
        project = state.project or _active_wizard_project(state)
        if not project:
            return error_response("not_ready", "No project is active", 404)
        from core.shot_review import _review_segments
        segments = _review_segments(project)
        if index < 0 or index >= len(segments):
            return error_response("not_found", "No such review shot", 404)
        segment = dict(segments[index])
        if request.args.get('full') == '1':
            if float(segment.get('duration_sec') or 0) > 30:
                return error_response('preview_limit', 'Full-shot review is limited to 30 seconds per shot', 400)
            segment['review_full_shot'] = True
        path = review_previews.preview_path(project, index, segment)
        if request.args.get("ready") == "1":
            if request.args.get("v") != path.stem[-8:] or not path.is_file():
                return error_response("preview_changed", "Refresh the prepared shot", 409)
            return send_file_with_range(str(path))
        if not path.is_file():
            if not can_prepare_review(project):
                return error_response("wizard_busy", "Previews are made while reviewing shots", 409)
            try:
                with review_previews.PRIORITY.foreground():
                    path = review_previews.render_preview(project, index, segment)
            except Exception as exc:
                LOGGER.warning("Review preview %s failed: %s", index, exc)
                return error_response("preview_failed", "This shot preview could not be made", 500)
        return send_file_with_range(str(path))

    @app.get("/api/v1/wizard/review/thumbnail/<signature>/<path:filename>")
    def api_wizard_review_thumbnail(signature: str, filename: str) -> Response:
        project = state.project or _active_wizard_project(state)
        if not project:
            return error_response("not_ready", "No project is active", 404)
        return send_from_directory(project.cache_dir / "shot_review" / signature, Path(filename).name)

    def _show_review_files(project: Project) -> tuple[Path, Path]:
        return project.artifacts_dir / "show_proposals.json", project.artifacts_dir / "show_plan.json"

    def _show_allowed_source(project: Project, raw: str) -> Path | None:
        from core import show_proposals
        proposals_path, _ = _show_review_files(project)
        if not proposals_path.is_file():
            return None
        stored = show_proposals.load(proposals_path)
        allowed = ({str(stored.get("source") or "")} | {str(item.get("path")) for item in stored.get("resources") or []}
                   | {str(item["source"]) for item in _show_voices(project)})
        return Path(raw) if raw in allowed and Path(raw).is_file() else None

    scene_previews: dict[str, dict[str, Any]] = {}
    scene_lock = threading.Lock()
    # Two lanes: "now" for the scene the person is working on, "ahead" preparing every
    # other scene in the background. The scene being edited never waits behind another
    # scene; a cut or a painting both lanes need is made once (core.show / core.gags locks).
    scene_lanes: dict[str, dict[str, Any]] = {name: {"queue": [], "thread": None, "current": None} for name in ("now", "ahead")}
    scene_stop = threading.Event()

    def _proposals_locked(view: Callable[..., Any]) -> Callable[..., Any]:
        """One change to show_proposals.json at a time (a drawing finishing in the background included)."""
        @functools.wraps(view)
        def locked(*args: Any, **kwargs: Any) -> Any:
            from core import show_proposals
            with show_proposals.LOCK:
                return view(*args, **kwargs)
        return locked

    def _draft_done(project: Project) -> Callable[[str], None]:
        """When a drawing's draft is ready, its scene is previewed again (in the background)."""
        def done(proposal_id: str) -> None:
            from core import show_scenes
            try:
                for scene in show_scenes.load(_scene_files(project))["scenes"]:
                    if proposal_id in scene["effects"]:
                        _invalidate_scene(project, scene["id"])
                        _prepare_scenes(project, [scene["id"]])
            except (OSError, ValueError, KeyError):
                pass
        return done

    def _scene_key(project: Project, scene_id: str) -> str:
        return f"{project.folder}|{scene_id}"

    def _prepare_scenes(project: Project, scene_ids: list[str], *, first: bool = False) -> None:
        """Render previews of these scenes in the background, in order. ``first``: the
        person asked for the first of them, so it goes in the "now" lane."""
        with scene_lock:
            for position, scene_id in enumerate(scene_ids):
                key = _scene_key(project, scene_id)
                status = scene_previews.get(key, {}).get("status")
                lane = "now" if first and position == 0 else "ahead"
                if status in {"rendering", "ready"} or (status == "queued" and lane == "ahead"):
                    continue
                for other in scene_lanes.values():                              # never twice
                    other["queue"][:] = [entry for entry in other["queue"] if _scene_key(*entry) != key]
                scene_previews[key] = {"status": "queued"}
                if lane == "now":
                    scene_lanes["now"]["queue"].insert(0, (project, scene_id))
                    # The person moved to another scene: the one being made for them goes on
                    # in the background lane instead of holding this one up.
                    current = scene_lanes["now"]["current"]
                    if current and current["key"] != key and scene_previews.get(current["key"]) is current["ticket"]:
                        current["ticket"]["preempted"] = True
                        scene_previews[current["key"]] = {"status": "queued"}
                        scene_lanes["ahead"]["queue"].insert(0, (current["project"], current["scene_id"]))
                else:
                    scene_lanes["ahead"]["queue"].append((project, scene_id))
            scene_stop.clear()
            for name, lane in scene_lanes.items():
                if lane["queue"] and not (lane["thread"] and lane["thread"].is_alive()):
                    lane["thread"] = threading.Thread(target=_scene_lane, args=(name,), daemon=True, name=f"zucker-show-previews-{name}")
                    lane["thread"].start()

    def _scene_lane(name: str) -> None:
        from core.show import preview_scene
        lane = scene_lanes[name]
        while not scene_stop.is_set():
            with scene_lock:
                if not lane["queue"]:
                    lane["thread"] = None
                    return
                item_project, scene_id = lane["queue"].pop(0)
                key = _scene_key(item_project, scene_id)
                if scene_previews.get(key, {}).get("status") != "queued":
                    continue                                                # taken by the other lane
                ticket = scene_previews[key] = {"status": "rendering", "message": "Rendering the scene cut"}
                lane["current"] = {"key": key, "ticket": ticket, "project": item_project, "scene_id": scene_id}

            def report(_fraction, message, key=key, ticket=ticket):
                with scene_lock:
                    if scene_previews.get(key) is ticket:
                        ticket["message"] = message

            def stop(key=key, ticket=ticket) -> None:
                with scene_lock:
                    stale = scene_previews.get(key) is not ticket
                if stale or ticket.get("preempted") or scene_stop.is_set():
                    raise InterruptedError("Scene preview superseded or stopped")

            def stop_cut(ticket=ticket) -> None:
                # An edit changes neither the cut nor the paintings: they finish and serve the next preview.
                if ticket.get("preempted") or scene_stop.is_set():
                    raise InterruptedError("Scene preview stopped")
            try:
                path = preview_scene(item_project, scene_id, cancel=stop, cancel_cut=stop_cut, progress=report)
                result = {"status": "ready", "url": f"/api/v1/show/media?path={quote(str(path))}"}
            except InterruptedError:
                result = {"status": "stopped"}
            except Exception as exc:  # shown on the scene; the review stays usable
                LOGGER.exception("Scene preview failed")
                result = {"status": "failed", "error": str(exc)}
            with scene_lock:
                lane["current"] = None
                # An edit during rendering invalidates this exact ticket.
                # Never publish an old result over a newer queued revision.
                if scene_previews.get(key) is ticket:
                    scene_previews[key] = result

    def _scene_files(project: Project) -> Path:
        return project.artifacts_dir / "show_scenes.json"

    def _invalidate_scene(project: Project, scene_id: str) -> None:
        with scene_lock:
            scene_previews.pop(_scene_key(project, scene_id), None)

    def _effect_changed(project, proposal_id):
        from core import show_scenes
        path = _scene_files(project)
        if not path.is_file():
            return
        document = show_scenes.load(path)
        for scene in document["scenes"]:
            if proposal_id in scene["effects"]:
                scene["decision"] = "modified"
                _invalidate_scene(project, scene["id"])
        show_scenes.save(path, document)

    def _saved_show_render(project):
        # The saved snapshot belongs to this project, never an arbitrary path.
        try:
            manifest = json.loads((project.artifacts_dir / "export_manifest.json").read_text(encoding="utf-8"))
            if manifest.get("platform") != "show":
                return None
            root = project.exports_dir.resolve()
            for entry in manifest.get("exports", []):
                path = Path(str(entry.get("path") or "")).resolve()
                if root in path.parents and path.is_file() and path.suffix.lower() == ".mp4":
                    return {"path": path, "url": f"/api/v1/show/rendered/video?file={quote(path.name)}", "filename": path.name,
                            "inserted": (manifest.get("show") or {}).get("inserted") or []}
        except (OSError, ValueError, TypeError):
            pass
        return None

    @app.get("/api/v1/show/rendered/video")
    def api_show_saved_render():
        saved = _saved_show_render(_require_project(state))
        if not saved or request.args.get("file") != saved["filename"]:
            return error_response("not_found", "No matching saved Show render in this project", 404)
        return send_file_with_range(str(saved["path"]))

    @app.get("/api/v1/show/scenes")
    def api_show_scenes() -> Response:
        """The storyboard: identity, intro, scenes with their effects and previews.
        The current scene and the next two are prepared in the background."""
        from core import show_proposals, show_scenes
        project = _require_project(state)
        path = _scene_files(project)
        proposals_path, plan_path = _show_review_files(project)
        if not path.is_file() or not proposals_path.is_file():
            return error_response("not_ready", "No Show storyboard has been prepared for this project", 404)
        try:
            state.wizard.adopt_show_review(project)
        except RuntimeError as exc:
            LOGGER.info("Show review not adopted: %s", exc)
        document = show_scenes.load(path)
        with show_proposals.LOCK:
            stored = show_proposals.load(proposals_path)
            if _link_named_photos(project, stored["proposals"]):     # the director's library pictures, shown live too
                show_proposals.save(proposals_path, stored["proposals"], **{key: value for key, value in stored.items() if key not in ("proposals", "version")})
        from core import show_drafts
        stored = show_drafts.snapshot(project, proposals_path)
        for item in stored["proposals"]:
            item["needs"] = show_proposals.check(item)
        # Each scene plays at once from the original video, its cuts skipped in the page;
        # the preview with zooms and effects is rendered only when the person asks for it.
        from core.show import edited_words, scene_segments
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
        timed = edited_words(plan) if plan.get("words") else []
        from core import show_caption_layout
        from core.show import edited_captions
        caption_layout = show_caption_layout.load(project)
        captions_on = bool(caption_layout.get("enabled", False))
        caption_cues = show_caption_layout.apply(edited_captions(plan, plan.get("style") or "choe"), caption_layout) if plan.get("words") and captions_on else []
        from core.show import scene_preview_notes, scene_preview_ready
        reference_path = project.artifacts_dir / "show_references.json"
        references = json.loads(reference_path.read_text()) if reference_path.is_file() else []
        with scene_lock:
            for scene in document["scenes"]:
                made = scene_preview_ready(project, scene["id"])
                known = scene_previews.get(_scene_key(project, scene["id"]), {"status": "none"})
                # A preview made for what the scene shows now; an older one does not count.
                scene["preview"] = ({"status": "ready", "url": f"/api/v1/show/media?path={quote(str(made))}", "left_out": scene_preview_notes(made)} if made
                                    else known if known.get("status") in ("queued", "rendering", "failed") else {"status": "none"})
                if made:
                    try:
                        scene['preview']['inserted'] = json.loads(made.with_suffix('.json').read_text()).get('inserted') or []
                    except (OSError, ValueError):
                        scene['preview']['inserted'] = []
                scene["segments"] = scene_segments(plan, float(scene["start"]), float(scene["end"])) if plan.get("shots") else []
                scene["words"] = [[text, a, b] for text, a, b in timed if scene["start"] <= a < scene["end"]]
                scene["captions"] = [cue for cue in caption_cues if cue['start'] < scene['end'] and cue['end'] > scene['start']]
                scene["references"] = [ref for ref in references if ref.get("scene_id") == scene["id"]]
        wizard = project.data.get("settings", {}).get("wizard", {})
        logo = Path(str(wizard.get("reel_logo_path") or ""))
        try:resume_scene=json.loads((project.artifacts_dir/'show_resume.json').read_text())['scene_id']
        except (OSError,ValueError,KeyError):resume_scene=document.get('resume_scene')
        return jsonify({**document, "resume_scene":resume_scene, "proposals": _with_shown(project, stored["proposals"]), "resources": stored.get("resources") or [], "source": stored.get("source"),
                        "project_logo": str(logo) if logo.is_file() else None,
                        "caption_revision": caption_layout["revision"], "captions_enabled": captions_on, "caption_defaults":caption_layout.get("defaults",{}), "project_id": str(project.folder),
                        "plan": {"edited_duration": plan["edited_duration"], "fps": plan.get("fps") or 30,"style":plan.get("style")},
                        "source_url": f"/api/v1/show/source?path={quote(str(plan.get('source') or ''))}",
                        "saved_render": ({k: v for k, v in saved.items() if k != "path"} if (saved := _saved_show_render(project)) else None)})

    @app.post("/api/v1/show/captions/enabled")
    def api_show_captions_enabled() -> Response:
        """Turn the speech captions on or off for this Show (off unless the person asks)."""
        from core import show_caption_layout
        project = _require_project(state)
        body=request.get_json(silent=True) or {}
        if body.get('project_id') and body['project_id']!=str(project.folder):return error_response('stale_project','Reopen this video before changing subtitles',409)
        before=show_caption_layout.enabled(project)
        data = show_caption_layout.set_enabled(project, body.get("enabled"))
        from core.show_review_history import record
        record(project,'captions.visibility.changed',before,data['enabled'])
        return jsonify({"enabled": data["enabled"], "revision": data["revision"]})

    @app.patch("/api/v1/show/captions/<cue_id>")
    @_proposals_locked
    def api_show_caption_layout(cue_id):
        from core import show_caption_layout
        from core.show import edited_captions
        project = _require_project(state)
        body = request.get_json(silent=True) or {}
        if body.get('project_id') != str(project.folder):
            return error_response('stale_project', 'Reopen this project before editing its captions', 409)
        _, plan_path = _show_review_files(project)
        if not plan_path.is_file():
            return error_response('not_ready', 'Prepare a Show first', 409)
        plan = json.loads(plan_path.read_text())
        try:
            cues = show_caption_layout.apply(edited_captions(plan, plan.get('style') or 'choe'), show_caption_layout.load(project))
            data = show_caption_layout.save(project, cue_id, body.get('changes') or {}, body.get('revision', -1), cues)
        except (ValueError, TypeError) as exc:
            return error_response('invalid_caption', str(exc), 409 if 'another window' in str(exc) else 400)
        current=next(c for c in show_caption_layout.apply(edited_captions(plan, plan.get('style') or 'choe'), data) if c['id']==cue_id)
        from core.show_review_history import record
        record(project,'captions.cue.corrected',next(c for c in cues if c['id']==cue_id),current,evidence={'cue_id':cue_id})
        return jsonify({'revision':data['revision'],'cue':current})

    @app.get("/api/v1/show/studio-effects")
    def api_show_studio_effects() -> Response:
        """What the render will do with each Show Studio effect: drawn, off, kept from
        the automatic edit, failed or not drawn yet, before anything is rendered."""
        from core import show_proposals
        from core.show_bridge import studio_layers
        project = _require_project(state)
        proposals_path, plan_path = _show_review_files(project)
        if not plan_path.is_file():
            return error_response("not_ready", "No Show edit has been prepared for this project", 404)
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
        cutaways = show_proposals.render_inputs(show_proposals.load(proposals_path)["proposals"])[0] if proposals_path.is_file() else []
        _, report = studio_layers(project.folder, plan, hidden=[(c["at"], c["at"] + c["duration"]) for c in cutaways])
        counts: dict[str, int] = {}
        for item in report:
            counts[item["status"]] = counts.get(item["status"], 0) + 1
        return jsonify({"effects": report, "counts": counts})

    def _clay_state(project: Project) -> dict[str, Any]:
        from core import show_clay
        from core.show_bridge import source_pieces
        data = show_clay.ClayStore(project.folder).load()
        _, plan_path = _show_review_files(project)
        plan = json.loads(plan_path.read_text(encoding="utf-8")) if plan_path.is_file() else {"shots": []}
        stories = {item["id"]: item["story"] for item in data.get("stories") or []}
        placements = []
        for placement in data.get("placements") or []:
            story = stories.get(placement.get("story"))
            edited = []
            if story and "timeline_at" in placement:
                a=float(placement["timeline_at"]);b=a+float(placement["timeline_duration"])
                edited=[[a,b,float(placement["start"])]]
            elif story and plan.get("shots"):
                start = float(story["source_start"])
                edited = [[round(a, 3), round(b, 3), round(sa - start, 3)]
                          for a, b, sa, _ in source_pieces(plan, start + float(placement["start"]), start + float(placement["end"]))
                          if b - a >= 0.02]                                  # slivers shorter than a frame show nothing
            placements.append({**placement, "edited": edited})
        return {"revision": int(data.get("revision") or 0), "modes": list(show_clay.MODES), "placements": placements,
                "characters": [{"id": item["id"], "version": item["version"], "status": item["record"].get("status")}
                               for item in data.get("characters") or []],
                "stories": [{"id": story["id"], "quote": story.get("quote"), "duration": story["duration"],
                             "source_start": story["source_start"], "source_end": story["source_end"],
                             "shots": [{"title": shot.get("title"), "start": shot["start"], "end": shot["end"],
                                        "cues": [[key["time"], key["pose"], key.get("cue", "")] for key in shot.get("poseKeys") or []]}
                                       for shot in story["shots"]]} for story in stories.values()]}

    @app.get("/api/v1/show/clay")
    def api_show_clay() -> Response:
        """The project's clay stories and their placements in the montage (with the
        edited moments each placement reaches)."""
        return jsonify(_clay_state(_require_project(state)))

    @app.get("/api/v1/show/clay/placements/<placement_id>/picture")
    def api_show_clay_picture(placement_id: str) -> Response:
        """A Clay placement's picture (its first pose, or at story second ``t``), to see and place
        it on the stage."""
        import numpy as np
        from PIL import Image
        from core.show_clay import ClayStore, STORE
        project = _require_project(state)
        if not (project.folder / "show_studio" / STORE).is_file():
            return error_response("not_found", "This Show has no clay", 404)
        store = ClayStore(project.folder)
        placement = next((p for p in store.load().get("placements") or [] if p.get("id") == placement_id), None)
        if placement is None:
            return error_response("not_found", "That clay placement is not in this Show", 404)
        try:
            story = store.load_story(str(placement.get("story") or ""))
            width = int(min(960, max(160, int(request.args.get("w", 480)))))
            t = float(request.args.get("t", float(placement.get("start") or 0) + 0.2))
            picture = np.asarray(story.picture(t, width, width * 9 // 16)).astype(np.uint8)
        except (ValueError, KeyError, OSError, TypeError) as exc:
            return error_response("clay_unavailable", str(exc)[:300], 404)
        output = io.BytesIO()
        Image.fromarray(picture).save(output, "PNG")
        output.seek(0)
        return send_file(output, mimetype="image/png", max_age=600)

    @app.post("/api/v1/show/references/open")
    def api_show_reference_open() -> Response:
        import webbrowser
        from urllib.parse import urlencode, urlsplit
        body = request.get_json(silent=True) or {}
        if body.get("kind") == "search":
            query = str(body.get("query") or "").strip()[:160]
            url = "https://www.google.com/search?" + urlencode({"q": query, "tbm": "vid"})
        else:
            url = str(body.get("url") or "")
            parts = urlsplit(url)
            if parts.scheme != "https" or parts.hostname not in {"youtube.com", "www.youtube.com", "youtu.be", "vimeo.com", "www.vimeo.com"} or parts.username or parts.password or parts.netloc not in {"youtube.com", "www.youtube.com", "youtu.be", "vimeo.com", "www.vimeo.com"}:
                return error_response("invalid_reference", "Choose an HTTPS YouTube or Vimeo link", 400)
        if not webbrowser.open(url):
            return error_response("browser_unavailable", "Could not open your default browser", 502)
        return jsonify(opened=True)

    @app.post("/api/v1/show/references/head-box")
    def api_show_reference_head_box() -> Response:
        from core import show_references
        project = _require_project(state)
        photo = _allowed_photo(project, str((request.get_json(silent=True) or {}).get("photo") or ""))
        if photo is None:
            return error_response("invalid_reference", "Choose a photo in this project", 400)
        return jsonify(box=show_references.head_box(photo))

    @app.get("/api/v1/show/references/images")
    def api_show_reference_images() -> Response:
        from core import show_references
        _require_project(state)
        try:
            return jsonify(items=show_references.search(request.args.get("q", "")))
        except ValueError as exc:
            return error_response("invalid_reference", str(exc), 400)
        except (OSError, RuntimeError) as exc:
            return error_response("reference_search_failed", f"Reference search unavailable: {exc}", 502)

    @app.post("/api/v1/show/references/images")
    @_proposals_locked
    def api_show_reference_import() -> Response:
        from core import show_references
        project = _require_project(state)
        body = request.get_json(silent=True) or {}
        if body.get("project_id") != str(project.folder):
            return error_response("stale_project", "Reopen the current project", 409)
        try:
            return jsonify(show_references.import_photo(project, body.get("title"))), 201
        except (ValueError, TypeError) as exc:
            return error_response("invalid_reference", str(exc), 400)
        except OSError as exc:
            return error_response("reference_import_failed", f"Could not import this reference: {exc}", 502)

    @app.post("/api/v1/show/references/video")
    @_proposals_locked
    def api_show_reference_video() -> Response:
        from core import show_references
        project = _require_project(state)
        body = request.get_json(silent=True) or {}
        if body.get("project_id") != str(project.folder):
            return error_response("stale_project", "Reopen the current project", 409)
        try:
            return jsonify(show_references.video_reference(project, body)), 201
        except (ValueError, TypeError) as exc:
            return error_response("invalid_reference", str(exc), 400)

    @app.post('/api/v1/show/follow-template')
    def api_follow_template():
        import base64,hashlib
        from PIL import Image
        project=_require_project(state);image=str((request.get_json(silent=True) or {}).get('image') or '')
        if not image.startswith('data:image/png;base64,') or len(image)>2_000_000:return error_response('bad_request','Mark a small visible object',400)
        try:
            raw=base64.b64decode(image.split(',',1)[1],validate=True)
            with Image.open(io.BytesIO(raw)) as opened:
                if not 6<=opened.width<=512 or not 6<=opened.height<=512:raise ValueError('Mark an object at least six pixels wide and high')
                picture=opened.convert('RGB')
            folder=project.folder/'assets/tracking';folder.mkdir(parents=True,exist_ok=True)
            target=folder/(hashlib.sha256(raw).hexdigest()+'.png')
            if not target.exists():picture.save(target)
        except (ValueError,OSError) as exc:return error_response('bad_request',str(exc),400)
        return jsonify({'path':str(target)})

    @app.get('/api/v1/show/download-access')
    def api_download_access():
        from core.show_clips import browser_setting
        return jsonify({'browser':browser_setting()})

    @app.patch('/api/v1/show/download-access')
    def api_download_access_save():
        from core.show_clips import set_browser
        try:set_browser((request.get_json(silent=True) or {}).get('browser'))
        except ValueError as exc:return error_response('bad_request',str(exc),400)
        return jsonify({'saved':True})

    @app.post("/api/v1/show/references/video/<reference_id>/download")
    @_proposals_locked
    def api_show_reference_download(reference_id: str) -> Response:
        """A saved video reference's chosen seconds, downloaded into the project (yt-dlp) and put
        on its words as a clip: it plays whole with its own sound while the host pauses."""
        from core import show_clips, show_proposals, show_scenes
        from core.project import atomic_write_json
        project = _require_project(state)
        reference_path = project.artifacts_dir / "show_references.json"
        references = json.loads(reference_path.read_text()) if reference_path.is_file() else []
        reference = next((item for item in references if item.get("id") == reference_id), None)
        if reference is None:
            return error_response("not_found", "That video reference is not in this project", 404)
        body=request.get_json(silent=True) or {}
        if 'duration' in body:
            try:
                if not math.isfinite(float(body['duration'])) or float(body['duration'])<=0:raise ValueError()
            except (ValueError,TypeError):return error_response('invalid_duration','Choose a positive timeline duration',400)
        tools = tool_status()
        try:
            offset = 0.0
            reused = None if body.get("audio_only") else show_clips.reuse(project, reference)
            if reused:                                     # already downloaded: the same file, from the right second
                clip, offset = reused
            else:
                download=show_clips.download_audio if body.get("audio_only") else show_clips.download
                clip = download(project, reference, str(tools.get("ffmpeg_path") or "ffmpeg"))
            length = show_clips.length(clip, str(tools.get("ffprobe_path") or "ffprobe"))
            if reused:
                length = round(min(length - offset, float(reference["end"]) - float(reference["start"])), 3)
        except ValueError as exc:
            return error_response("invalid_reference", str(exc), 400)
        except (RuntimeError, OSError, subprocess.CalledProcessError) as exc:
            return error_response("clip_download_failed", str(exc)[:700], 502)
        proposals_path, _ = _show_review_files(project)
        stored = show_proposals.load(proposals_path)
        if body.get('audio_only'):
            document=show_scenes.load(_scene_files(project))
            scene=next((s for s in document['scenes'] if s['id']==reference.get('scene_id')),None)
            if scene is None:return error_response('not_found','Choose a scene for this audio',404)
            at=max(scene['start'],min(scene['end']-.001,float(reference.get('at',scene['start']))))
            duration=min(length,float(body.get('duration') or length),scene['end']-at)
            from core import music_library
            with clip.open('rb') as audio:
                library_item=music_library.import_audio(audio,clip.name,{'name':show_clips.media_title(clip,reference.get('title') or reference['url']),'source':'video-link','source_url':reference['url'],'license':'Check source permissions','attribution':reference['url']})
            item=show_proposals.proposal('jingle',at,duration,reason='Audio from video link',path=str(clip),start=0.,volume=.7,duck=1.,under_voice=True,selected_text=reference.get('selected_text',''),name=library_item['name'])
            item['status']='approved';stored['proposals'].append(item)
            stored.setdefault('resources',[]).append({'path':str(clip),'kind':'audio','duration':length,'speech':[],'intervals':[],'origin':'Audio from link'})
            show_proposals.save(proposals_path,stored['proposals'],**{k:v for k,v in stored.items() if k not in ('proposals','version')})
            show_scenes.attach(document,item);show_scenes.save(_scene_files(project),document)
            _effect_changed(project,item['id'])
            reference.update(audio=str(clip),status='downloaded');atomic_write_json(reference_path,references)
            return jsonify(reference=reference,proposal=item),201
        replace_id=body.get('replace_texture') or body.get('replace_id')
        if body.get('texture'):
            from core.show_textures import PRESETS
            if body['texture'] not in PRESETS:return error_response('bad_request','Choose a known texture',400)
        if replace_id and not any(p['id']==replace_id and p['status']!='discarded' and (p['kind']=='clip' or body.get('replace_texture') and p['kind'] in ('texture','steam')) for p in stored['proposals']):
            return error_response('not_found','That clip is no longer in this scene',404)
        replacing=next((p for p in stored['proposals'] if p['id']==replace_id),None)
        if replacing:
            replacing['kind']='clip'
            replacing['status']='approved'
            replacing['params'].update(clip=str(clip),clip_start=offset,clip_length=length,reference=reference_id,url=reference['url'],source_start=reference['start'])
        item = replacing or next((entry for entry in stored["proposals"] if entry["kind"] == "clip" and entry["params"].get("reference") == reference_id
                     and entry["status"] != "discarded"), None)
        if item is None:
            item = show_proposals.proposal("clip", float(reference.get("at") or 0.0), length, reason=f"Clip from {reference['url']}",
                                           clip=str(clip), clip_start=offset, clip_length=length, reference=reference_id,
                                           url=reference["url"], source_start=reference["start"], selected_text=reference.get("selected_text", ""))
            item["status"] = "approved"          # chosen and downloaded by the person, like a picture they place
            stored["proposals"].append(item)
            # Its frames can be shown (thumbnails, close-ups) like any other video of the project.
            resources = stored.setdefault("resources", [])
            if not any(entry.get("path") == str(clip) for entry in resources):
                resources.append({"path": str(clip), "kind": "video", "duration": length, "speech": [], "version": 1, "intervals": [],
                                  "origin": f"Clip from {reference['url']}"})
            show_proposals.save(proposals_path, stored["proposals"], **{key: value for key, value in stored.items() if key not in ("proposals", "version")})
            scene_path = _scene_files(project)
            if scene_path.is_file():
                document = show_scenes.load(scene_path)
                show_scenes.attach(document, item)
                show_scenes.save(scene_path, document)
                for scene in document["scenes"]:
                    if item["id"] in scene["effects"]:
                        _invalidate_scene(project, scene["id"])
        item['params']['name']=show_clips.media_title(clip,reference.get('title') or reference['url'])
        from core.show_video_assets import detect_background, remember
        # A plain background (green, blue, another strong colour, black) goes automatically.
        matte,key=detect_background(clip)
        item['params']['matte']=matte
        if key:item['params']['key']=key
        else:item['params'].pop('key',None)
        if body.get('texture'):
            from core.show_textures import PRESETS
            texture=str(body['texture'])
            if texture not in PRESETS:return error_response('bad_request','Choose a known texture',400)
            point=item['params'].get('point',[.5,.75])
            item['params'].update(texture_footage=texture,texture=texture,clip_audio=False,audio_mode='mute',
                                  person_scale=item['params'].get('person_scale',.4),
                                  person_offset=[point[0]-.5,point[1]-1],matte='green-light' if item['params']['matte']=='green' else 'black',
                                  name=PRESETS[texture]+' · filmed texture')
            if item['params'].get('anchor'):item['params']['follow_anchor']=item['params']['anchor']

        item['duration']=float(body.get('duration') or item['duration']) if item['params'].get('texture_footage') else min(float(body.get('duration') or item['duration']),length)
        scene_path=_scene_files(project)
        if scene_path.is_file():
            owner=next((scene for scene in show_scenes.load(scene_path)['scenes'] if item['id'] in scene['effects']),None)
            if owner:item['duration']=min(item['duration'],max(.001,owner['end']-item['at']))
        resources=stored.setdefault('resources',[])
        if not any(r.get('path')==str(clip) for r in resources):
            resources.append(dict(path=str(clip),kind='video',duration=length,speech=[],intervals=[],version=1))
        show_proposals.save(proposals_path,stored['proposals'],**{k:v for k,v in stored.items() if k not in ('proposals','version')})
        remember(project,item)
        _effect_changed(project,item['id'])
        reference.update(status="downloaded", clip=str(clip))
        atomic_write_json(reference_path, references)
        return jsonify({"reference": reference, "proposal": item}), 201

    @app.post('/api/v1/show/review/<proposal_id>/parts')
    @_proposals_locked
    def api_show_existing_parts(proposal_id):
        from core import show_proposals
        from core.show_pixel_layers import rig_regions
        project=_require_project(state);body=request.get_json(silent=True) or {}
        asset=body.get('asset')
        record=next((r for r in _show_characters(project) if r['cutout']==asset),None)
        if record is None:return error_response('not_found','Choose a character saved in this project',404)
        path=project.artifacts_dir/'show_proposals.json';stored=show_proposals.load(path)
        item=next((p for p in stored['proposals'] if p['id']==proposal_id and p['kind']=='cutaway'),None)
        if item is None:return error_response('not_found','The original close-up is no longer available',404)
        try:regions=rig_regions(record)
        except (ValueError,KeyError,TypeError,OSError) as exc:return error_response('invalid_regions',str(exc),400)
        item['params']['pixel_parts']={**regions,'asset':asset}
        show_proposals.save(path,stored['proposals'],**{k:v for k,v in stored.items() if k not in ('proposals','version')})
        _effect_changed(project,proposal_id)
        return jsonify(item)

    def _audio_changed(project):
        from core import show_scenes
        path=_scene_files(project)
        if path.is_file():
            for scene in show_scenes.load(path)['scenes']:_invalidate_scene(project,scene['id'])

    @app.get('/api/v1/show/audio')
    def api_show_audio():
        from core import show_audio,show_proposals
        project=_require_project(state);path=project.artifacts_dir/'show_plan.json'
        plan=json.loads(path.read_text()) if path.is_file() else {'shots':[],'words':[]}
        plan=show_audio.attach(project,plan)
        stored=show_proposals.load(project.artifacts_dir/'show_proposals.json')
        tracks=[]
        for item in stored['proposals']:
            if item['kind'] not in ('clip','jingle','character') or item['status']=='discarded':continue
            p=item['params'];raw=p.get('clip') or p.get('path') or (p.get('voice') or {}).get('source')
            if not raw:continue
            from core.media_names import clip_name, sidecar_url
            url=str(p.get('url') or p.get('source_url') or sidecar_url(raw) or '')
            tracks.append({'id':item['id'],'kind':item['kind'],'name':clip_name({**p,'clip':raw},kind_label={'clip':'Clip','jingle':'Music','character':'Voice'}[item['kind']]),
                'source':_track_source(item['kind'],url,p),
                'volume':p.get('audio_volume',1.) if item['kind']=='clip' else p.get('volume',.8 if item['kind']=='jingle' else 1.),
                'mode':('mute' if p.get('clip_audio') is False else p.get('audio_mode','mix' if p.get('matte','none')!='none' else 'own')) if item['kind']=='clip' else p.get('audio_mode','own') if item['kind']=='character' else 'mix',
                'under_voice':p.get('under_voice',False),'at':item['at'],'duration':item['duration'],'tamed':bool(p.get('tame_peaks'))})
        tracks.extend({**track,'source':'voice'} for track in show_audio.overlay_tracks(project))
        # Each channel says which scene it plays in (S3), so the desk reads in order.
        try:
            from core import show_scenes
            scenes=show_scenes.load(_scene_files(project))['scenes']
            for track in tracks:
                index=next((n for n,scene in enumerate(scenes,1) if scene['start']<=track['at']<scene['end']),None)
                if index:track['scene']=f'S{index}'
        except (OSError,ValueError,KeyError):
            pass
        tracks.sort(key=lambda track:track['at'])
        return jsonify(settings=plan['audio_settings'],words=plan['audio_censor_spans'],noise=plan.get('noise_report') or {'status':'not_analyzed'},tracks=tracks)

    def _track_source(kind,url,params):
        """What a sound channel is, for its small badge: a video from a link (which site), a file,
        music, or a voice."""
        if kind=='character':return 'voice'
        host=url.split('//',1)[-1].split('/',1)[0].removeprefix('www.').removeprefix('m.') if url else ''
        site={'youtube.com':'YouTube','youtu.be':'YouTube','tiktok.com':'TikTok','vimeo.com':'Vimeo','instagram.com':'Instagram'}.get(host,host.split('.')[0].capitalize() if host else '')
        if kind=='jingle':return f'link:{site}' if site else 'music'
        return f'link:{site}' if site else 'file'

    @app.patch('/api/v1/show/audio')
    def api_show_audio_settings():
        from core import show_audio
        project=_require_project(state)
        body=request.get_json(silent=True) or {}
        if body.get('project_id') and body['project_id']!=str(project.folder):return error_response('stale_project','Reopen the mixer in the current project',409)
        try:settings=show_audio.save(project,body)
        except (ValueError,TypeError) as exc:return error_response('invalid_audio',str(exc),400)
        _audio_changed(project)
        return jsonify(settings=settings)

    @app.get('/api/v1/show/audio/censor-sound')
    def api_show_censor_sound():
        from core.show_audio import audition
        return Response(audition(),mimetype='audio/wav')

    @app.patch('/api/v1/show/audio/tracks/<proposal_id>')
    @_proposals_locked
    def api_show_audio_track(proposal_id):
        from core import show_proposals
        project=_require_project(state);path=project.artifacts_dir/'show_proposals.json';stored=show_proposals.load(path)
        if proposal_id.startswith('sticker:'):
            from core import show_scenes
            document=show_scenes.load(_scene_files(project));body=request.get_json(silent=True) or {}
            if body.get('project_id') and body['project_id']!=str(project.folder):return error_response('stale_project','Reopen the mixer in the current project',409)
            for scene in document['scenes']:
                item=next((o for o in scene.get('overlays',[]) if 'sticker:'+o['id']==proposal_id),None)
                if item is None:continue
                try:
                    volume=float(body.get('volume',item.get('volume',1)))
                    if not math.isfinite(volume) or not 0<=volume<=2:raise ValueError('Volume must be between 0 and 200%')
                    mode=body.get('mode',item.get('audio_mode','own'))
                    if mode not in ('own','mix','mute','silent'):raise ValueError('Choose how this voice mixes with narration')
                    if 'under_voice' in body and not isinstance(body['under_voice'],bool):raise ValueError('Choose whether narration stays in front')
                except (ValueError,TypeError) as exc:return error_response('invalid_audio',str(exc),400)
                item.update(volume=volume,audio_mode=mode,under_voice=body.get('under_voice',False))
                show_scenes.save(_scene_files(project),document);_audio_changed(project)
                return jsonify(overlay=item,scene_id=scene['id'])
            return error_response('not_found','This character voice was removed',404)
        item=next((p for p in stored['proposals'] if p['id']==proposal_id and p['kind'] in ('clip','jingle','character')),None)
        if item is None:return error_response('not_found','This audio track was removed',404)
        body=request.get_json(silent=True) or {}
        if body.get('project_id') and body['project_id']!=str(project.folder):return error_response('stale_project','Reopen the mixer in the current project',409)
        try:
            volume=float(body.get('volume',1))
            if not math.isfinite(volume) or not 0<=volume<=2:raise ValueError('Volume must be between 0 and 200%')
            mode=body.get('mode','mix')
            if mode not in (('own','mix','mute','silent') if item['kind']=='character' else ('own','mix','mute')):raise ValueError('Choose mixed, own sound or mute')
            if 'under_voice' in body and not isinstance(body['under_voice'],bool):raise ValueError('Choose whether narration stays in front')
            params=item['params'];params['audio_volume' if item['kind']=='clip' else 'volume']=volume
            if item['kind']=='clip':params.update(audio_mode=mode,clip_audio=mode!='mute')
            elif item['kind']=='character':params['audio_mode']=mode
            params['under_voice']=body.get('under_voice',True)
            if item['kind']=='jingle':params['duck']=1.
            show_proposals.save(path,stored['proposals'],**{k:v for k,v in stored.items() if k not in ('proposals','version')})
            if item['kind']=='clip':
                from core.show_video_assets import remember
                remember(project,item)
            _effect_changed(project,proposal_id)
            return jsonify(item)
        except (ValueError,TypeError) as exc:return error_response('invalid_audio',str(exc),400)

    audio_jobs={};audio_jobs_lock=threading.Lock()
    @app.route('/api/v1/show/audio/job',methods=['GET','POST'])
    def api_show_audio_job():
        from core import show_audio
        from core.ffmpeg import tool_status
        project=_require_project(state);key=str(project.folder)
        body=request.get_json(silent=True) or {}
        if body.get('project_id') and body['project_id']!=key:return error_response('stale_project','Reopen the mixer in the current project',409)
        with audio_jobs_lock:
            job=audio_jobs.get(key,{'status':'none'})
            if request.method=='GET':return jsonify(job)
            if job.get('status')=='working':return jsonify(job),202
            mode=body.get('mode','balance')
            if mode not in ('balance','denoise'):return error_response('invalid_audio','Choose balance or noise analysis',400)
            job={'status':'working','mode':mode,'progress':0};audio_jobs[key]=job
        def run():
            try:
                ffmpeg=str(tool_status().get('ffmpeg_path') or 'ffmpeg')
                if mode=='balance':result=show_audio.balance(project,ffmpeg,progress=lambda value:job.update(progress=value))
                else:
                    path=project.artifacts_dir/'show_plan.json';plan=json.loads(path.read_text())
                    source=plan['source'];result=show_audio.prepare_noise(project,Path(source),ffmpeg=ffmpeg)
                    from core import show_proposals
                    from core.project import atomic_write_json
                    with show_proposals.LOCK:
                        plan=json.loads(path.read_text())
                        if plan.get('source')!=source:raise ValueError('The source changed during noise analysis. Analyze the new video again.')
                        plan['noise_report']=result;atomic_write_json(path,plan)
                _audio_changed(project);job.update(status='done',progress=1,result=result)
            except Exception as exc:job.update(status='failed',error=str(exc)[-240:])
        threading.Thread(target=run,daemon=True,name='show-audio-'+mode).start()
        return jsonify(job),202

    @app.post('/api/v1/show/library/media')
    def api_show_import_media():
        from core import show_video_assets,show_proposals
        from core.ffmpeg import tool_status
        project=_require_project(state);tools=tool_status();upload=request.files.get('file')
        owner=request.form.get('project_id') or (request.get_json(silent=True) or {}).get('project_id')
        if owner and owner!=str(project.folder):return error_response('stale_project','Reopen the original project before importing this file',409)
        try:
            if upload and upload.filename:
                record=show_video_assets.import_media(project,upload.stream,upload.filename,str(tools.get('ffprobe_path') or 'ffprobe'),str(tools.get('ffmpeg_path') or 'ffmpeg'))
            else:
                raw=str((request.get_json(silent=True) or {}).get('path') or '')
                if not raw or not Path(raw).is_file():raise ValueError('Choose a local video or audio file')
                with Path(raw).open('rb') as stream:
                    record=show_video_assets.import_media(project,stream,Path(raw).name,str(tools.get('ffprobe_path') or 'ffprobe'),str(tools.get('ffmpeg_path') or 'ffmpeg'))
            with show_proposals.LOCK:
                path=project.artifacts_dir/'show_proposals.json';stored=show_proposals.load(path)
                if not any(r.get('path')==record['path'] for r in stored.setdefault('resources',[])):
                    stored['resources'].append({'path':record['path'],'kind':record['media_kind'],'duration':record['duration'],'speech':[],'intervals':[],'origin':'Local import'})
                show_proposals.save(path,stored['proposals'],**{k:v for k,v in stored.items() if k not in ('proposals','version')})
            return jsonify(asset=record),201
        except (ValueError,TypeError,OSError,KeyError,subprocess.SubprocessError) as exc:return error_response('import_failed','Could not import this media: '+str(exc)[:240],400)

    def _show_media_catalog(project):
        from core import show_proposals,show_video_assets
        import hashlib
        stored=show_proposals.load(project.artifacts_dir/'show_proposals.json')
        for item in stored['proposals']:
            if item['kind']=='clip':
                params=item['params']
                if params.get('clip_original'):
                    original={k:v for k,v in params.items() if k not in {'clip_original','face_photo','face_frames','preview'}}
                    original['clip']=params['clip_original']
                    show_video_assets.remember(project,{**item,'id':item['id']+'-original','params':original})
                show_video_assets.remember(project,item)
        known={r['path'] for r in show_video_assets.catalog(project).values()}
        # Older versions already kept reusable clips/voices as project resources.
        # Index those bytes in place; do not copy or scan unrelated folders.
        for resource in stored.get('resources') or []:
            raw=str(resource.get('path') or '')
            path=Path(raw)
            if raw in known or resource.get('kind') not in {'video','audio'} or not resource.get('duration'):continue
            if not path.is_file() or not path.resolve().is_relative_to(project.folder.resolve()):continue
            params=dict(clip=raw,clip_start=0,clip_length=resource['duration'],media_kind=resource['kind'],matte='none',
                        face_swapped=resource.get('origin')=='Clip with your face')
            show_video_assets.remember(project,dict(id='resource-'+hashlib.sha256(raw.encode()).hexdigest()[:24],params=params,duration=resource['duration']))
            known.add(raw)
        return show_video_assets.catalog(project)

    @app.get('/api/v1/show/video-library')
    @_proposals_locked
    def api_show_video_library():
        records=_show_media_catalog(_require_project(state))
        unique={}
        # A saved excerpt must survive alongside its original and other lengths.
        # Prefer its immutable recipe over an equivalent transient proposal.
        for record in sorted(records.values(), key=lambda r: not r.get('saved_edit', False)):
            if record.get('media_kind','video')!='video':continue
            params=record.get('params') or {}
            key=('saved:'+record['id']) if record.get('saved_edit') else json.dumps([record['path'],record.get('matte','none'),*[params.get(k) for k in ('clip_start','person_style','picture','person_scale','person_offset')]],sort_keys=True)
            unique.setdefault(key,record)
        # One entry per video (two at most: the complete one and a cut-out), not every saved
        # copy: the newest of each.
        from core.show_clips import video_key
        shown,kept={},[]
        for record in reversed(list(unique.values())):
            # Explicitly saved recipes are intentional versions, not download duplicates.
            # Each keeps its immutable identity, timing and framing in the library.
            if record.get('saved_edit'):
                kept.append(record)
                continue
            who=video_key(record.get('url') or (record.get('params') or {}).get('url') or '') if (record.get('url') or (record.get('params') or {}).get('url')) else record['path']
            kind='cutout' if record.get('transparent') else 'complete'
            if (who,kind) in shown or sum(1 for w,_ in shown if w==who)>=2:continue
            shown[(who,kind)]=True;kept.append(record)
        _titles_soon(unique.values())
        return jsonify(items=[_named_media(record,'Video') for record in reversed(kept)])

    titles_asked: set[str] = set()
    titles_lock = threading.Lock()

    def _titles_soon(records):
        """Downloads saved before titles were kept get their video's title in the background
        (metadata only, once per link); the next listing shows it."""
        from core.media_names import sidecar_title
        from core import show_clips
        wanted: dict[str, list[str]] = {}
        for record in records:
            url = record.get('url') or (record.get('params') or {}).get('url')
            path = str(record.get('path') or '')
            if url and path and Path(path).is_file() and not sidecar_title(path):
                wanted.setdefault(url, []).append(path)
        with titles_lock:
            wanted = {url: paths for url, paths in wanted.items() if url not in titles_asked}
            titles_asked.update(wanted)
        if wanted:
            threading.Thread(target=show_clips.name_downloads, args=(wanted,), daemon=True, name='zucker-video-titles').start()

    def _named_media(record,label):
        """A library record with a name people recognise (title, original file, words), never a code."""
        from core.media_names import clip_name
        params={**(record.get('params') or {}),'name':record.get('name'),'clip':record.get('path')}
        return {**record,'name':clip_name(params,kind_label=label)}

    @app.get('/api/v1/show/audio-library')
    @_proposals_locked
    def api_show_audio_library():
        records=_show_media_catalog(_require_project(state))
        return jsonify(items=[_named_media(r,'Audio') for r in records.values() if r.get('media_kind')=='audio'])

    media_thumbnail_slots=threading.Semaphore(2)
    @app.get('/api/v1/show/video-library/<asset_id>/thumbnail')
    def api_show_video_thumb(asset_id):
        from core.show_video_assets import catalog,thumbnail
        from core.ffmpeg import tool_status
        project=_require_project(state);record=catalog(project).get(asset_id)
        if not record:return error_response('not_found','Unknown project video',404)
        try:
            with media_thumbnail_slots:path=thumbnail(project,record,str(tool_status().get('ffmpeg_path') or 'ffmpeg'))
            return send_file(path,conditional=True)
        except (ValueError,OSError,subprocess.SubprocessError):
            return Response('<svg xmlns="http://www.w3.org/2000/svg" width="320" height="180"><rect width="320" height="180" fill="#26332c"/><text x="160" y="90" fill="white" text-anchor="middle">Video · thumbnail unavailable</text></svg>',mimetype='image/svg+xml')

    @app.get('/api/v1/show/video-library/<asset_id>/media')
    def api_show_library_media(asset_id):
        from core.show_video_assets import catalog
        project=_require_project(state);record=catalog(project).get(asset_id)
        if not record:return error_response('not_found','Unknown project media',404)
        path=Path((record.get('params') or {}).get('preview') or record['path'])
        if not path.is_file() or not path.resolve().is_relative_to(project.folder.resolve()):return error_response('not_found','This media is missing from the project',404)
        return send_file_with_range(str(path))

    @app.post('/api/v1/show/clips/<proposal_id>/save-edit')
    @_proposals_locked
    def api_show_clip_save_edit(proposal_id):
        from core import show_proposals, show_video_assets
        project=_require_project(state)
        body=request.get_json(silent=True) or {}
        if body.get('project_id') and body['project_id']!=str(project.folder):
            return error_response('stale_project','Reopen the original project before saving this edit',409)
        item=next((p for p in show_proposals.load(project.artifacts_dir/'show_proposals.json')['proposals']
                   if p['id']==proposal_id and p['kind']=='clip'),None)
        if item is None:return error_response('not_found','Choose a video clip in this project',404)
        source=Path(item['params']['clip']).resolve()
        if not source.is_file() or not source.is_relative_to(project.folder.resolve()):
            return error_response('not_found','The source video is missing from this project',404)
        return jsonify(asset=show_video_assets.save_edit(project,item)),201

    @app.post('/api/v1/show/video-library/<asset_id>/place')
    @_proposals_locked
    def api_show_video_library_place(asset_id):
        from core import show_proposals,show_scenes
        from core.show_video_assets import remember
        project=_require_project(state);body=request.get_json(silent=True) or {}
        if body.get('project_id') and body['project_id']!=str(project.folder):return error_response('stale_project','Reopen the original project before placing this media',409)
        path=project.artifacts_dir/'show_proposals.json';stored=show_proposals.load(path)
        record=_show_media_catalog(project).get(asset_id)
        source=next((p for p in stored['proposals'] if p['id']==asset_id and p['kind']=='clip'),None)
        doc=show_scenes.load(_scene_files(project));scene=next((s for s in doc['scenes'] if s['id']==body.get('scene_id')),None)
        if record is None or scene is None:return error_response('not_found','Choose project media and a scene',404)
        try:
            at=float(body.get('at',scene['start']));duration=float(body.get('duration',record.get('saved_duration',3)))
            if not math.isfinite(at+duration) or duration<=0 or not scene['start']<=at<scene['end']:raise ValueError('Choose words inside this scene')
            params=dict(record.get('params') or (source or {}).get('params') or {'clip':record['path'],'clip_length':record['duration'],'clip_start':0,'matte':record.get('matte','none')})
            duration=min(duration,scene['end']-at,float(record['duration'])-float(params.get('clip_start') or 0))
            if duration<=0:raise ValueError('This media has no remaining frames')
            if record.get('media_kind')=='audio':
                item=show_proposals.proposal('jingle',at,duration,reason='From your audio library',path=record['path'],volume=.5,duck=1.,under_voice=True,fade=.08,start=0)
            else:item=show_proposals.proposal('clip',at,duration,reason='From your video library',**params)
            item['status']='approved';stored['proposals'].append(item)
            show_proposals.save(path,stored['proposals'],**{k:v for k,v in stored.items() if k not in ('proposals','version')})
            scene['effects'].append(item['id']);show_scenes.save(_scene_files(project),doc)
            if item['kind']=='clip':remember(project,item)
            _effect_changed(project,item['id'])
            return jsonify(proposal=item,reference={'scene_id':scene['id'],'selected_text':'these words','id':params.get('reference')}),201
        except (ValueError,TypeError) as exc:return error_response('invalid_placement',str(exc),400)

    @app.get('/api/v1/show/clips/<proposal_id>/media')
    def api_show_clip_media(proposal_id):
        from core import show_proposals
        project=_require_project(state)
        item=next((p for p in show_proposals.load(project.artifacts_dir/'show_proposals.json')['proposals'] if p['id']==proposal_id and p['kind']=='clip'),None)
        if item is None:abort(404)
        path=Path(item['params'].get('preview') or item['params']['clip']).resolve()
        if not path.is_file() or not path.is_relative_to(project.folder.resolve()):abort(404)
        return send_file_with_range(str(path))

    @app.get('/api/v1/show/clips/<proposal_id>/frame')
    def api_show_clip_frame(proposal_id):
        """The clip's picture at edited time ``t`` (its speed and start counted), as the video
        will show it: framed like the render and with its background removed (PNG with
        transparency), to see and place it on the stage."""
        import hashlib
        import cv2
        import numpy as np
        from PIL import Image
        from core import show_proposals
        project = _require_project(state)
        item = next((p for p in show_proposals.load(project.artifacts_dir / 'show_proposals.json')['proposals'] if p['id'] == proposal_id), None)
        params = (item or {}).get('params') or {}
        clip = Path(str(params.get('clip') or ''))
        if item is None or not clip.is_file() or not clip.resolve().is_relative_to(project.folder.resolve()):
            return error_response('not_found', 'That clip is not in this Show', 404)
        try:
            t = float(request.args.get('t', item['at']))
            width = int(min(960, max(160, int(request.args.get('w', 480)))))
        except (TypeError, ValueError):
            return error_response('bad_request', 'Choose a time and a width', 400)
        from core.show_inserts import clip_speed
        local = min(max(0.0, t - float(item['at'])), max(0.0, float(item['duration']) - 0.04))
        second = round(float(params.get('clip_start') or 0) + local * clip_speed(params), 2)
        height = width * 9 // 16
        matte = params.get('matte', 'none')
        stamp = clip.stat().st_mtime_ns
        key = hashlib.sha1(json.dumps([str(clip), stamp, second, matte, params.get('key'), width], sort_keys=True, default=str).encode()).hexdigest()[:20]
        folder = project.cache_dir / 'clip_frames'
        target = folder / f'{key}.png'
        if not target.is_file():
            from core.show_backgrounds import VideoBackground
            try:
                video = VideoBackground(clip, width, height, contain=matte in ('none', 'opaque'))
                try:
                    rgb = np.asarray(video.at(second)).astype(np.uint8)
                finally:
                    video.capture.release()
            except Exception:
                # Some files OpenCV cannot seek in: FFmpeg reads that one picture instead.
                ffmpeg = str(tool_status().get('ffmpeg_path') or 'ffmpeg')
                fit = f"scale={width}:{height}:force_original_aspect_ratio=decrease,pad={width}:{height}:(ow-iw)/2:(oh-ih)/2"
                decoded = subprocess.run([ffmpeg, '-v', 'error', '-nostdin', '-ss', f'{second:.3f}', '-i', str(clip), '-frames:v', '1', '-vf', fit,
                                          '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-'], capture_output=True, timeout=30).stdout
                if len(decoded) < width * height * 3:
                    decoded = subprocess.run([ffmpeg, '-v', 'error', '-nostdin', '-sseof', '-0.5', '-i', str(clip), '-frames:v', '1', '-vf', fit,
                                              '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-'], capture_output=True, timeout=30).stdout
                if len(decoded) < width * height * 3:
                    return error_response('frame_failed', 'Could not read a picture from this clip', 500)
                rgb = np.frombuffer(decoded[:width * height * 3], np.uint8).reshape(height, width, 3).copy()
            alpha = np.ones(rgb.shape[:2], np.float32)
            if matte == 'green':
                from core.show_video_assets import green_alpha
                alpha = green_alpha(rgb)
            elif matte == 'plain' and params.get('key'):
                from core import plain_key
                alpha = plain_key.alpha(rgb, params['key'])
                rgb = plain_key.despill(rgb, alpha, params['key'])
            elif matte in ('black', 'green-light'):
                from core.show_video_assets import black_alpha
                alpha = black_alpha(rgb)
            elif matte == 'person':
                try:
                    from core.show_backgrounds import MASK_SIZE, Segmenter
                    mask = Segmenter()(cv2.resize(rgb, (640, 360)))
                    alpha = cv2.resize(mask.astype(np.float32) / 255, (width, height))
                except Exception:
                    pass                                  # shown whole when the Mac cannot cut the person out
            folder.mkdir(parents=True, exist_ok=True)
            pending = target.with_suffix('.pending.png')
            Image.fromarray(np.dstack([rgb, np.clip(alpha * 255 + 0.5, 0, 255).astype(np.uint8)]), 'RGBA').save(pending)
            pending.replace(target)
        return send_file(str(target), mimetype='image/png', max_age=3600)

    @app.route('/api/v1/show/clips/<proposal_id>/framing', methods=['GET', 'POST'])
    @_proposals_locked
    def api_show_clip_framing(proposal_id):
        """A clip's automatic framing: black edges trimmed and, when one was found safely, its
        watermark zoomed out of the picture. POST {"keep_watermark": true} keeps the mark."""
        from core import media_framing, show_proposals
        project = _require_project(state)
        path = project.artifacts_dir / 'show_proposals.json'
        stored = show_proposals.load(path)
        item = next((p for p in stored['proposals'] if p['id'] == proposal_id and p['kind'] == 'clip'), None)
        clip = Path(str((item or {}).get('params', {}).get('clip') or ''))
        if item is None or not clip.is_file() or not clip.resolve().is_relative_to(project.folder.resolve()):
            return error_response('not_found', 'That clip is not in this Show', 404)
        if request.method == 'POST':
            keep = (request.get_json(silent=True) or {}).get('keep_watermark')
            if not isinstance(keep, bool):
                return error_response('bad_request', 'Choose whether to keep the watermark', 400)
            media_framing.set_watermark(clip, keep)
            item['params']['watermark'] = 'keep' if keep else 'auto'      # previews made with the other choice are not reused
            show_proposals.save(path, stored['proposals'], **{k: v for k, v in stored.items() if k not in ('proposals', 'version')})
            _effect_changed(project, proposal_id)
        info = media_framing.inspect(clip) or {}
        return jsonify({'watermark': info.get('watermark'), 'crop': {k: info.get(k) for k in ('x', 'y', 'width', 'height')}})

    @app.post('/api/v1/show/clips/<proposal_id>/settings')
    @_proposals_locked
    def api_show_clip_settings(proposal_id):
        from core import show_proposals
        from core.show_video_assets import remember, detect_green
        project=_require_project(state)
        path=project.artifacts_dir/'show_proposals.json';stored=show_proposals.load(path)
        item=next((p for p in stored['proposals'] if p['id']==proposal_id and p['kind']=='clip'),None)
        if item is None:return error_response('not_found','That clip is not in this project',404)
        body=request.get_json(silent=True) or {}
        try:
            start=float(body.get('clip_start',item['params'].get('clip_start') or 0))
            if not math.isfinite(start) or not 0<=start<float(item['params']['clip_length']):raise ValueError('Choose a position inside the downloaded clip')
            matte=body.get('matte',item['params'].get('matte','none'))
            if matte not in ('auto','none','green','green-light','black','person','plain'):raise ValueError('Choose a background removal mode')
            from core.show_video_assets import detect_background
            key=item['params'].get('key')
            if matte in ('auto','plain'):
                found,found_key=detect_background(item['params']['clip'])
                if matte=='plain' and found=='none':
                    from core import plain_key                      # asked for: white backgrounds too
                    found_key=plain_key.find(plain_key.sample_frames(item['params']['clip']),allow_white=True)
                    found='plain' if found_key else 'none'
                    if found=='none':raise ValueError('This clip has no plain background to remove; try Cut out the moving person')
                matte,key=found,found_key
            if matte=='person':
                from core.show_backgrounds import available
                if not available():raise ValueError('Moving person cutouts need macOS 12 or later')
            if 'clip_audio' in body and not isinstance(body['clip_audio'],bool):raise ValueError('Choose whether to use clip audio')
            audio_mode=body.get('audio_mode',item['params'].get('audio_mode','own'))
            if audio_mode not in ('own','mix','mute'):raise ValueError('Choose mixed, own sound or mute')
            item['params'].update(clip_start=start,matte=matte,audio_mode=audio_mode,clip_audio=body.get('clip_audio',item['params'].get('clip_audio',True)))
            if matte=='plain' and key:item['params']['key']=key
            else:item['params'].pop('key',None)
            item['duration']=min(item['duration'],float(item['params']['clip_length'])-start)
            show_proposals.save(path,stored['proposals'],**{k:v for k,v in stored.items() if k not in ('proposals','version')})
            remember(project,item);_effect_changed(project,proposal_id)
            return jsonify(item)
        except (ValueError,TypeError) as exc:return error_response('invalid_clip_settings',str(exc),400)

    # Put my face on a clip: local face swap jobs, one per clip (core.show_faceswap).
    faceswap_jobs: dict[str, dict[str, Any]] = {}
    faceswap_lock = threading.Lock()

    @app.get("/api/v1/show/faceswap/models")
    def api_show_faceswap_models() -> Response:
        from core import show_faceswap
        return jsonify({"missing": bool(show_faceswap.missing()), "size_mb": show_faceswap.SIZE_MB})

    @app.post("/api/v1/show/faceswap")
    def api_show_faceswap() -> Response:
        """Put the person's face (a photo from the library) on a clip, on this Mac, in the
        background. The models are downloaded only when ``download_models`` says the person agreed."""
        from core import show_faceswap, show_proposals
        project = _require_project(state)
        body = request.get_json(silent=True) or {}
        proposal_id = str(body.get("proposal_id") or "")
        proposals_path, _ = _show_review_files(project)
        item = next((entry for entry in show_proposals.load(proposals_path)["proposals"] if entry["id"] == proposal_id and entry["kind"] == "clip"), None)
        if item is None:
            return error_response("not_found", "Choose a video clip of this project", 404)
        try:
            photo = _bring_into_project(project, str(body.get("photo") or ""))
        except KeyError:
            return error_response("not_found", "Choose a photo of you from the library", 404)
        missing = show_faceswap.missing()
        if missing and not body.get("download_models"):
            return error_response("models_needed", f"The face swap needs its models first ({show_faceswap.SIZE_MB} MB, downloaded once)", 409)
        key = f"{project.folder}|{proposal_id}"
        with faceswap_lock:
            if (faceswap_jobs.get(key) or {}).get("status") in ("downloading", "working"):
                return error_response("busy", "Your face is already being put on this clip", 409)
            job = faceswap_jobs[key] = {"status": "downloading" if missing else "working", "progress": 0.0}
        ffmpeg = str(tool_status().get("ffmpeg_path") or "ffmpeg")

        def update(**changes: Any) -> None:
            with faceswap_lock:
                job.update(changes)

        def run() -> None:
            try:
                if missing:
                    show_faceswap.download(lambda share: update(progress=round(share, 3)))
                update(status="working", progress=0.0)
                from core.show_video_assets import remember
                remember(project,item)
                source = Path(item["params"].get("clip_original") or item["params"]["clip"])
                out = source.with_name(f"{source.stem}-face-{photo['sha256'][:8]}.mp4")
                changed, total = show_faceswap.swap_clip(Path(photo["path"]), source, out, ffmpeg, lambda share: update(progress=round(share, 3)))
                updated = None
                with show_proposals.LOCK:
                    stored = show_proposals.load(proposals_path)
                    for entry in stored["proposals"]:
                        if entry["id"] == proposal_id:
                            entry["params"].update(clip=str(out), preview=str(out), clip_original=str(source), face_photo=photo["path"], face_frames=[changed, total])
                            remember(project,entry)
                            updated = entry
                    resources = stored.setdefault("resources", [])
                    if not any(resource.get("path") == str(out) for resource in resources):
                        resources.append({"path": str(out), "kind": "video", "duration": item["params"]["clip_length"], "speech": [], "version": 1,
                                          "intervals": [], "origin": "Clip with your face"})
                    show_proposals.save(proposals_path, stored["proposals"], **{k: v for k, v in stored.items() if k not in ("proposals", "version")})
                _effect_changed(project, proposal_id)
                update(status="done", progress=1.0, changed=changed, total=total, proposal=updated)
            except Exception as exc:  # shown on the clip: no face found, a failed download…
                update(status="failed", error=str(exc)[:300])

        threading.Thread(target=run, daemon=True, name="zucker-faceswap").start()
        return jsonify(job), 202

    @app.get("/api/v1/show/faceswap/<proposal_id>")
    def api_show_faceswap_status(proposal_id: str) -> Response:
        project = _require_project(state)
        with faceswap_lock:
            return jsonify(dict(faceswap_jobs.get(f"{project.folder}|{proposal_id}") or {"status": "none"}))

    @app.post("/api/v1/show/faceswap/<proposal_id>/original")
    @_proposals_locked
    def api_show_faceswap_original(proposal_id: str) -> Response:
        """Back to the clip as it was downloaded (the version with the face is kept on disk)."""
        from core import show_proposals
        project = _require_project(state)
        proposals_path, _ = _show_review_files(project)
        stored = show_proposals.load(proposals_path)
        item = next((entry for entry in stored["proposals"] if entry["id"] == proposal_id and entry["kind"] == "clip"), None)
        if item is None or not item["params"].get("clip_original"):
            return error_response("not_found", "This clip has no other version", 404)
        from core.show_video_assets import remember
        remember(project, item)
        item["params"]["clip"] = item["params"].pop("clip_original")
        item["params"]["preview"] = item["params"]["clip"]
        item["params"].pop("face_photo", None)
        item["params"].pop("face_frames", None)
        remember(project, item)
        show_proposals.save(proposals_path, stored["proposals"], **{k: v for k, v in stored.items() if k not in ("proposals", "version")})
        _effect_changed(project, proposal_id)
        return jsonify(_with_shown(project, [item])[0])

    @app.post("/api/v1/show/clay/sample")
    @_proposals_locked
    def api_show_clay_sample() -> Response:
        from core.show_clay import place_bundled_sample
        import sys
        project = _require_project(state)
        body = request.get_json(silent=True) or {}
        if body.get("project_id") != str(project.folder):
            return error_response("stale_project", "Reopen the current project before placing clay", 409)
        from core import show_scenes
        scene = next((s for s in show_scenes.load(_scene_files(project))["scenes"] if s["id"] == body.get("scene_id")), None)
        try:
            at, end = float(body["at"]), float(body["end"])
            if not scene or not scene["start"] <= at < end <= scene["end"]:
                raise ValueError("Choose words inside this scene")
            _, plan_path = _show_review_files(project)
            plan = json.loads(plan_path.read_text())
            root = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[1]))
            place_bundled_sample(project, plan, at, end, str(body.get("mode") or "bubble"), root)
            _invalidate_scene(project, scene["id"])
        except (ValueError, TypeError, KeyError) as exc:
            return error_response("invalid_clay", str(exc), 400)
        return jsonify(_clay_state(project))

    @app.put("/api/v1/show/clay/placements")
    def api_show_clay_placements() -> Response:
        from core import show_clay
        from core.show_studio_store import StaleRevision
        project = _require_project(state)
        body = request.get_json(silent=True) or {}
        store = show_clay.ClayStore(project.folder)
        data = store.load()
        stories = {item["id"]: item["story"] for item in data.get("stories") or []}
        try:
            placements = []
            _, clay_plan_path = _show_review_files(project)
            clay_plan=json.loads(clay_plan_path.read_text()) if clay_plan_path.is_file() else {}
            edit_length=float(clay_plan.get('edited_duration') or sum((s['end_frame']-s['start_frame'])/float(clay_plan.get('fps') or 30) for s in clay_plan.get('shots',[])))
            for raw in body.get("placements") or []:
                if 'timeline_at' in raw and edit_length and float(raw['timeline_at'])+float(raw.get('timeline_duration',0))>edit_length+.02:
                    raise ValueError('The clay bar must stay inside the current edit')
                if raw.get("story") not in stories:
                    raise ValueError("That clay story is not in this project")
                placements.append(show_clay.check_placement({k: v for k, v in raw.items() if k != "edited"}, stories[raw["story"]]))
            store.save({**data, "placements": placements}, revision=int(body.get("revision", -1)))
        except StaleRevision as exc:
            return error_response("stale_revision", str(exc), 409)
        except (ValueError, TypeError) as exc:
            return error_response("invalid_clay", str(exc), 400)
        from core import show_scenes
        for scene in (show_scenes.load(_scene_files(project)).get('scenes',[]) if _scene_files(project).is_file() else []):_invalidate_scene(project,scene['id'])
        return jsonify(_clay_state(project))

    @app.get("/api/v1/show/history")
    def api_show_history() -> Response:
        """Earlier versions of this Show's storyboard (saved before it was made again)."""
        from core.show import storyboard_history
        return jsonify({"items": storyboard_history(_require_project(state))})

    @app.post("/api/v1/show/history/<history_id>/restore")
    @_proposals_locked
    def api_show_history_restore(history_id: str) -> Response:
        """Go back to an earlier version; the current one is saved first, so it can come back too."""
        from core.show import restore_storyboard
        project = _require_project(state)
        try:
            about = restore_storyboard(project, history_id)
        except KeyError:
            return error_response("not_found", "That earlier version is not in this project", 404)
        with scene_lock:
            for key in [key for key in scene_previews if key.startswith(f"{project.folder}|")]:
                scene_previews.pop(key, None)
        return jsonify({"restored": history_id, **about})

    from server.show_program_review import register_program_review
    def _invalidate_program_review(project):
        from core import show_scenes
        path=_scene_files(project)
        if path.is_file():
            for scene in show_scenes.load(path).get('scenes',[]):_invalidate_scene(project,scene['id'])
    register_program_review(app,lambda:_require_project(state),_invalidate_program_review)
    from server.edit_timeline import register_edit_timeline
    register_edit_timeline(app,lambda:_require_project(state),_invalidate_program_review)
    app.config["MONTARA_EDIT_BUSY"]=lambda:state.wizard.status().get("status") in {"running","cancelling"}

    # ---- Storytelling: the narration and the pictures it is told over --------------------
    @app.get("/api/v1/show/story")
    def api_show_story() -> Response:
        from core import show_story
        project = _require_project(state)
        story = show_story.setup(project)
        if not story.get("clips"):
            # To begin with, the project's videos and photos are the material.
            story["clips"] = [str(record.get("path")) for record in project.data.get("inputs", {}).get("videos", [])
                              if record.get("path") and str(record.get("path")) != story.get("narration")]
        return jsonify({"narration": story.get("narration"), "clips": story.get("clips") or []})

    @app.put("/api/v1/show/story")
    def api_show_story_save() -> Response:
        project = _require_project(state)
        body = request.get_json(silent=True) or {}
        narration = str(body.get("narration") or "")
        clips = [str(path) for path in body.get("clips") or [] if isinstance(path, str)]
        missing = [Path(path).name for path in [narration, *clips] if path and not Path(path).is_file()]
        if missing:
            return error_response("invalid_story", f"Not on disk: {', '.join(missing[:3])}", 400)
        wizard = project.data.setdefault("settings", {}).setdefault("wizard", {})
        if body.get('manual_plan'):
            from core.show_story_manual import validate
            try:validate(body['manual_plan'],clips)
            except (ValueError,KeyError,TypeError) as exc:return error_response('invalid_story',str(exc),400)
        wizard["storytelling"] = {**(wizard.get("storytelling") or {}), "narration": narration or None, "clips": clips, "manual_plan":body.get("manual_plan")}
        project.save()
        return jsonify({"narration": narration or None, "clips": clips})

    # ---- Podcast: microphones (one per person) and cameras --------------------------------
    @app.get("/api/v1/show/podcast")
    def api_show_podcast() -> Response:
        from core import show_podcast
        project = _require_project(state)
        setup = show_podcast.load_setup(project)
        return jsonify({"people": setup.get("people") or [], "cameras": setup.get("cameras") or [],
                        "program": setup.get("program"), "duration": setup.get("duration")})

    @app.put("/api/v1/show/podcast")
    def api_show_podcast_save() -> Response:
        """The podcast's setup: each person with their microphone track, each camera with what
        it shows (a normal camera: who; a 360 camera: who sits where)."""
        from core import show_podcast
        from core.project import atomic_write_json
        project = _require_project(state)
        body = request.get_json(silent=True) or {}
        try:
            people = []
            for raw in body.get("people") or []:
                mic = str(raw.get("mic") or "")
                if not Path(mic).is_file():
                    raise ValueError(f"The microphone track is not on disk: {Path(mic).name or '(none)'}")
                people.append({"name": str(raw.get("name") or "").strip()[:60] or Path(mic).stem, "mic": mic})
            cameras = []
            for raw in body.get("cameras") or []:
                path = str(raw.get("path") or "")
                if not Path(path).is_file():
                    raise ValueError(f"The camera video is not on disk: {Path(path).name or '(none)'}")
                kind = "360" if raw.get("kind") == "360" else "flat"
                camera = {"path": path, "kind": kind, "name": str(raw.get("name") or Path(path).stem)[:60]}
                if kind == "360":
                    camera["seats"] = [{"yaw": float(seat["yaw"]), "pitch": float(seat.get("pitch") or 0),
                                        "person": None if seat.get("person") in (None, "") else int(seat["person"])}
                                       for seat in raw.get("seats") or []]
                    camera["table_yaw"] = float(raw.get("table_yaw") or 0)
                else:
                    camera["people"] = sorted({int(p) for p in raw.get("people") or [] if 0 <= int(p) < max(1, len(body.get("people") or []))})
                cameras.append(camera)
        except (TypeError, ValueError, KeyError) as exc:
            return error_response("invalid_podcast", str(exc), 400)
        if len(people) > 12 or len(cameras) > 16:
            return error_response("invalid_podcast", "Up to 12 people and 16 cameras", 400)
        old = show_podcast.load_setup(project)
        atomic_write_json(show_podcast.setup_path(project), {**{k: v for k, v in old.items() if k not in ("people", "cameras")},
                                                            "people": people, "cameras": cameras, "render_width": min(1920,max(320,int(body.get("render_width") or 1920))), "render_height": min(1080,max(180,int(body.get("render_height") or 1080)))})
        return jsonify({"people": people, "cameras": cameras, "render_width": min(1920,max(320,int(body.get("render_width") or 1920))), "render_height": min(1080,max(180,int(body.get("render_height") or 1080)))})

    @app.post("/api/v1/show/podcast/seats")
    def api_show_podcast_seats() -> Response:
        """Where people sit around a 360 camera (faces found in its picture)."""
        from core import show_podcast
        _require_project(state)
        path = str((request.get_json(silent=True) or {}).get("path") or "")
        if not Path(path).is_file():
            return error_response("not_found", "That camera video is not on disk", 404)
        try:
            return jsonify({"seats": show_podcast.seats(path)})
        except Exception as exc:  # shown to the person; they can still set seats by hand
            return error_response("seats_failed", f"Could not look for the people: {exc}", 422)

    @app.get("/api/v1/show/podcast/view")
    def api_show_podcast_view() -> Response:
        """A picture of what a 360 camera shows towards ``yaw``/``pitch`` (a seat), to say who sits there."""
        import hashlib
        from core.show_podcast import load_setup
        from core.spherical_view import spherical_view_filter
        project = _require_project(state)
        path = Path(str(request.args.get("path") or ""))
        setup_paths = {str(c.get("path")) for c in load_setup(project).get("cameras") or []}
        if str(path) not in setup_paths or not path.is_file():
            return error_response("not_found", "Not a camera of this podcast", 404)
        try:
            yaw, pitch = float(request.args.get("yaw") or 0), float(request.args.get("pitch") or 0)
            at = max(0.0, float(request.args.get("t") or 30))
            fov=float(request.args.get("fov") or 70)
            preset="planet" if request.args.get("projection")=="planet" else ""
            if not all(math.isfinite(x) for x in (yaw,pitch,at,fov)) or not 20<=fov<=(300 if preset else 120):raise ValueError('Invalid viewpoint')
        except ValueError:
            return error_response("bad_request", "yaw and pitch are degrees", 400)
        folder = project.cache_dir / "podcast_views"
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / f"{hashlib.sha1(f'{path}|{yaw:.1f}|{pitch:.1f}|{fov:.1f}|{preset}|{at:.1f}|flat-015|{path.stat().st_mtime_ns}'.encode()).hexdigest()[:16]}.jpg"
        if not target.is_file():
            projection = "raw_insv" if path.suffix.lower() == ".insv" else "equirect"
            camera=next(c for c in load_setup(project)['cameras'] if c['path']==str(path))
            at=max(0.0,min(at+float(camera.get('offset') or 0),float(camera.get('duration') or 1e9)-.04))
            view = spherical_view_filter(projection, yaw, pitch, fov, preset, width=320, height=180) if camera['kind']=='360' else 'scale=640:-2'
            subprocess.run([str(tool_status().get("ffmpeg_path") or "ffmpeg"), "-v", "error", "-y", "-nostdin", "-ss", f"{at:.2f}",
                            "-i", str(path), "-frames:v", "1", "-vf", view, str(target)], capture_output=True, check=False)
        if not target.is_file():
            return error_response("view_failed", "No picture there", 422)
        return send_file(str(target), mimetype="image/jpeg")

    # ---- The narrator's track: the talking video's framing (zooms, aim, camera moves) -----
    narrator_jobs: dict[str, dict[str, Any]] = {}

    def _narrator_state(project: Project) -> dict[str, Any]:
        from core import show_narrator, show_scenes
        _, plan_path = _show_review_files(project)
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
        scenes = show_scenes.load(_scene_files(project))["scenes"] if _scene_files(project).is_file() else []
        undo = project.artifacts_dir / "show_plan_undo.json"
        try:
            stack = json.loads(undo.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            stack = {}
        return {**show_narrator.track(plan, scenes), "project_id": str(project.folder),
                "source_url": f"/api/v1/show/source?path={quote(str(plan.get('source') or ''))}",
                "can_undo": bool(stack.get("undo")), "can_redo": bool(stack.get("redo")),
                "job": narrator_jobs.get(str(project.folder))}

    def _narrator_changed(project: Project, before: dict[str, Any], after: dict[str, Any]) -> list[str]:
        """Scenes whose picture changed are previewed again; the others keep their preview.
        A scene's decision stays: the person changed its framing on purpose. Returns the
        changed scenes."""
        from core import show_narrator, show_scenes
        span = show_narrator.changed(before, after)
        if span is None or not _scene_files(project).is_file():
            return []
        touched = []
        for scene in show_scenes.load(_scene_files(project))["scenes"]:
            if scene["start"] < span[1] and scene["end"] > span[0]:
                _invalidate_scene(project, scene["id"])
                touched.append(scene["id"])
        return touched

    @app.get("/api/v1/show/narrator")
    def api_show_narrator() -> Response:
        project = _require_project(state)
        if not _show_review_files(project)[1].is_file():
            return error_response("not_found", "Make the Show first", 404)
        return jsonify(_narrator_state(project))

    @app.post("/api/v1/show/narrator/framing")
    @_proposals_locked
    def api_show_narrator_framing() -> Response:
        """One change to the framing: a stretch framed anew, a zoom moved, extended or removed,
        every change of framing made a camera move or a cut, or Undo / Redo."""
        from core import show_narrator
        from core.project import atomic_write_json
        from core.show import keep_storyboard
        project = _require_project(state)
        body = request.get_json(silent=True) or {}
        if body.get("project_id") and body["project_id"] != str(project.folder):
            return error_response("stale_project", "Reopen the narrator track in the current project", 409)
        _, plan_path = _show_review_files(project)
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
        if body.get("revision") is not None:
            from server.edit_timeline import revision
            if body["revision"] != revision(plan):return error_response("stale_edit", "The edit changed; reopen this shot", 409)
        before = json.loads(json.dumps(plan))
        undo = project.artifacts_dir / "show_plan_undo.json"
        op = str(body.get("op") or "")
        try:
            if op in ("undo", "redo"):
                if not show_narrator.step(undo, plan, op):
                    return error_response("nothing_to_undo", f"Nothing to {op}", 409)
            else:
                if body.get("backup"):
                    keep_storyboard(project, "Before editing the narrator track")
                if op == "frame":
                    number = lambda key: float(body[key]) if body.get(key) is not None else None
                    face = body.get("face")
                    show_narrator.frame(plan, float(body["start"]), float(body["end"]), zoom=number("zoom"),
                                        zoom_end=number("zoom_end") if "zoom_end" in body else None,
                                        face=[float(face[0]), float(face[1])] if face else None, move=body.get("move"),
                                        aimed=body.get("aimed"))
                elif op == "move":
                    show_narrator.move(plan, (float(body["from"][0]), float(body["from"][1])), (float(body["to"][0]), float(body["to"][1])))
                elif op == "moves":
                    show_narrator.all_moves(plan, str(body.get("kind") or ""))
                else:
                    return error_response("invalid_framing", "Unknown change to the narrator track", 400)
                show_narrator.remember(undo, before)
        except (KeyError, TypeError, ValueError, IndexError) as exc:
            return error_response("invalid_framing", str(exc) or "That change does not fit the edit", 400)
        atomic_write_json(plan_path, plan)
        touched = _narrator_changed(project, before, plan)
        return jsonify({**_narrator_state(project), "changed_scenes": touched})

    @app.route("/api/v1/show/narrator/aim", methods=["GET", "POST"])
    def api_show_narrator_aim() -> Response:
        """Aim every zoom at the face actually in its shot (in the background; a minute or so)."""
        project = _require_project(state)
        key = str(project.folder)
        job = narrator_jobs.get(key) or {"status": "none"}
        if request.method == "GET" or job.get("status") == "working":
            return jsonify(job), (202 if job.get("status") == "working" else 200)
        job = {"status": "working", "progress": 0.0}
        narrator_jobs[key] = job

        def run() -> None:
            from core import show_narrator, show_proposals
            from core.project import atomic_write_json
            from core.show import keep_storyboard
            from core.show_reframe import reaim
            try:
                _, plan_path = _show_review_files(project)
                plan = json.loads(plan_path.read_text(encoding="utf-8"))
                stamp = json.dumps(plan["shots"])
                aimed = json.loads(stamp)
                counts = reaim({**plan, "shots": aimed}, plan["source"], progress=lambda share: job.update(progress=round(share, 3)))
                with show_proposals.LOCK:
                    now = json.loads(plan_path.read_text(encoding="utf-8"))
                    if json.dumps(now["shots"]) != stamp:
                        raise ValueError("The track changed while aiming: aim again")
                    keep_storyboard(project, "Before aiming every zoom at the face")
                    show_narrator.remember(project.artifacts_dir / "show_plan_undo.json", now)
                    after = {**now, "shots": aimed, "framing": {**(now.get("framing") or {}), "reaimed": counts}}
                    atomic_write_json(plan_path, after)
                    touched = _narrator_changed(project, now, after)
                job.update(status="done", progress=1.0, result=counts, changed_scenes=touched)
            except Exception as exc:  # shown in the editor
                app.logger.exception("Aiming the zooms failed")
                job.update(status="failed", error=str(exc)[-240:])
        threading.Thread(target=run, daemon=True, name="show-narrator-aim").start()
        return jsonify(job), 202

    @app.get("/api/v1/show/filmstrip")
    def api_show_filmstrip() -> Response:
        """Pictures of the edit side by side (``start``–``end`` edited seconds, ``count`` of them),
        framed as the edit shows them: the timelines' thumbnails."""
        from core import show_narrator
        project = _require_project(state)
        _, plan_path = _show_review_files(project)
        if not plan_path.is_file():
            return error_response("not_found", "No Show plan", 404)
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
        try:
            start, end = float(request.args.get("start") or 0), float(request.args.get("end") or 0)
            count = max(1, min(60, int(request.args.get("count") or 10)))
            height = max(24, min(180, int(request.args.get("h") or 54)))
        except ValueError:
            return error_response("invalid_filmstrip", "Give a start, an end and a count", 400)
        if end <= start:
            return error_response("invalid_filmstrip", "The end comes after the start", 400)
        step = (end - start) / count
        data = show_narrator.filmstrip(plan, [start + step * (i + 0.5) for i in range(count)], height,
                                       project.cache_dir / "show_thumbs", framed=request.args.get("framed", "1") != "0")
        response = Response(data, mimetype="image/jpeg")
        response.headers["Cache-Control"] = "private, max-age=600"
        return response

    @app.get("/api/v1/show/narrator/waveform")
    def api_show_narrator_waveform() -> Response:
        from core import show_narrator
        project = _require_project(state)
        _, plan_path = _show_review_files(project)
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
        noise = plan.get("noise_report") or {}
        clean = Path(noise["path"]) if noise.get("path") else None
        try:
            values = show_narrator.peaks(plan, str(tool_status().get("ffmpeg_path") or "ffmpeg"), project.cache_dir / "show_thumbs",
                                         int(request.args.get("buckets") or 1200), audio=clean if clean and clean.is_file() else None)
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            return error_response("waveform_failed", f"Could not read the voice: {exc}", 422)
        return jsonify({"peaks": values})

    @app.post("/api/v1/show/scenes/<scene_id>/decision")
    @_proposals_locked
    def api_show_scene_decision(scene_id: str) -> Response:
        from core import show_proposals, show_scenes
        project = _require_project(state)
        body = request.get_json(silent=True) or {}
        document = show_scenes.load(_scene_files(project))
        proposals_path, _ = _show_review_files(project)
        stored = show_proposals.load(proposals_path)
        for item in stored["proposals"]:
            item["needs"] = show_proposals.check(item)
        try:
            scene = show_scenes.decide(document, stored["proposals"], scene_id, str(body.get("decision") or ""))
        except KeyError:
            return error_response("not_found", "That scene is not in this Show", 404)
        except ValueError as exc:
            return error_response("bad_request", str(exc), 400)
        show_scenes.save(_scene_files(project), document)
        show_proposals.save(proposals_path, stored["proposals"], **{key: value for key, value in stored.items() if key not in ("proposals", "version")})
        _invalidate_scene(project, scene_id)
        if body.get("decision") == "accepted":
            # Drawings with no picture yet are drawn as drafts, shown in the preview, then approved.
            from core import show_drafts
            waiting = [item["id"] for item in stored["proposals"] if item["id"] in scene["effects"] and show_drafts.needs_drawing(item)]
            # What the library already has is offered as the draft instead of being drawn again.
            started = show_drafts.request(project, waiting, done=_draft_done(project), library=_library_draft(project))
            scene = {**scene, "drafts": len(waiting), "drawing": started}
            from core.show import scene_preview_ready
            if not scene_preview_ready(project, scene_id):
                _prepare_scenes(project, [scene_id])
        return jsonify(scene)

    @app.post("/api/v1/show/scenes/resume")
    @_proposals_locked
    def api_show_resume():
        from core import show_scenes
        project=_require_project(state);path=_scene_files(project)
        document=show_scenes.load(path);body=request.get_json(silent=True) or {}
        scene_id=body.get('scene_id')
        if not any(scene['id']==scene_id for scene in document['scenes']):
            return error_response('not_found','Choose a scene in this project',404)
        from core.project import atomic_write_json
        resume_path=project.artifacts_dir/'show_resume.json'
        try:resume=json.loads(resume_path.read_text())
        except (OSError,ValueError):resume={}
        atomic_write_json(resume_path,{**resume,'scene_id':scene_id})
        return jsonify(scene_id=scene_id)

    @app.post("/api/v1/show/scenes/prefetch")
    def api_show_scenes_prefetch() -> Response:
        """Every scene's preview with effects, prepared in the background from the scene
        the person is on (then the following ones, then the earlier ones)."""
        from core import show_scenes
        from core.show import scene_preview_ready
        project = _require_project(state)
        ids = [scene["id"] for scene in show_scenes.load(_scene_files(project))["scenes"]]
        start = str((request.get_json(silent=True) or {}).get("from") or "")
        order = ids[ids.index(start):] + ids[:ids.index(start)] if start in ids else ids
        missing = [scene_id for scene_id in order if not scene_preview_ready(project, scene_id)]
        if missing:
            _prepare_scenes(project, missing)
        return jsonify({"queued": len(missing), "ready": len(ids) - len(missing)}), 202

    @app.post("/api/v1/show/review/<proposal_id>/draft")
    def api_show_review_draft(proposal_id: str) -> Response:
        """Draw this drawing now (or ``again``: another one), as a draft to see before approving it."""
        from core import show_drafts, show_proposals
        project = _require_project(state)
        proposals_path, _ = _show_review_files(project)
        item = next((entry for entry in show_proposals.load(proposals_path)["proposals"] if entry["id"] == proposal_id), None)
        if item is None or item["kind"] != "drawing" or not item["params"].get("subject"):
            return error_response("not_found", "No drawing to draw here", 404)
        again = bool((request.get_json(silent=True) or {}).get("again"))
        if item["params"].get("picture") and not again:
            return jsonify({"status": "ready", "picture": item["params"]["picture"]})
        started = show_drafts.request(project, [proposal_id], again=again, done=_draft_done(project))
        return jsonify({"status": "drawing", "started": bool(started)}), 202

    @app.post("/api/v1/show/review/<proposal_id>/picture")
    @_proposals_locked
    def api_show_review_picture(proposal_id: str) -> Response:
        """Use a picture you already have for this drawing instead of drawing it again (one
        from a recurring shelf or another project is copied into this project first)."""
        from core import show_drafts, show_proposals
        project = _require_project(state)
        raw = str((request.get_json(silent=True) or {}).get("path") or "")
        proposals_path, _ = _show_review_files(project)
        stored = show_proposals.load(proposals_path)
        item = next((entry for entry in stored["proposals"] if entry["id"] == proposal_id), None)
        if item is None or item["kind"] not in ("drawing", "background"):
            return error_response("not_found", "No drawing or background here", 404)
        try:
            chosen = _bring_into_project(project, raw)
        except KeyError:
            return error_response("not_found", "That picture is not in your library", 404)
        except OSError as exc:
            return error_response("library_error", f"Could not copy it into this project: {exc}", 500)
        item["params"].update(picture=chosen["path"], picture_sha256=chosen["sha256"], draft=False,
                              image_engine=f"Your library · {chosen.get('name') or Path(chosen['path']).stem}")
        item["needs"] = show_proposals.check(item)
        show_proposals.save(proposals_path, stored["proposals"], **{key: value for key, value in stored.items() if key not in ("proposals", "version")})
        show_drafts.forget(project, proposal_id)
        _effect_changed(project, proposal_id)
        return jsonify(_with_shown(project, [item])[0])

    def _library_draft(project: Project) -> Callable[[str], dict[str, Any] | None]:
        """For a drawing about to be drawn: a picture you already have with that name, if any."""
        def find(subject: str) -> dict[str, Any] | None:
            from core import show_library
            items = [item for item in _show_library_items(project) if item["section"] in ("project", "recurring")]
            found = show_library.best(items + _other_library_items(project), subject)
            if found is None:
                return None
            chosen = _bring_into_project(project, found["path"])
            return {"path": chosen["path"], "sha256": chosen["sha256"], "engine": f"Your library · {found['name']}"}
        return find

    @app.post("/api/v1/show/scenes/<scene_id>/preview")
    def api_show_scene_preview(scene_id: str) -> Response:
        """Prepare this scene's preview with effects first, then ``next`` ones; a
        preview already made for what a scene shows now is not made again."""
        from core.show import scene_preview_ready
        project = _require_project(state)
        from core import show_scenes
        if not any(scene["id"] == scene_id for scene in show_scenes.load(_scene_files(project))["scenes"]):
            return error_response("not_found", "That scene is not in this Show", 404)
        body = request.get_json(silent=True) or {}
        known = {scene["id"] for scene in show_scenes.load(_scene_files(project))["scenes"]}
        wanted = [scene_id] + [str(item) for item in body.get("next") or [] if str(item) in known][:3]
        missing = [item for item in wanted if not scene_preview_ready(project, item)]
        for item in missing:
            with scene_lock:
                if scene_previews.get(_scene_key(project, item), {}).get("status") in ("ready", "failed", "stopped"):
                    scene_previews.pop(_scene_key(project, item), None)
        if missing:
            # The asked scene goes in the "now" lane; the next ones are prepared ahead.
            _prepare_scenes(project, missing, first=scene_id in missing)
        return jsonify({"status": "ready" if scene_id not in missing else "queued"}), 202

    @app.patch("/api/v1/show/scenes/identity")
    def api_show_scene_identity() -> Response:
        """Title card: title, the project's logo (or none), seconds; intro: a video or none."""
        from core import show_scenes
        project = _require_project(state)
        body = request.get_json(silent=True) or {}
        document = show_scenes.load(_scene_files(project))
        identity = document["identity"]
        if "title" in body:
            identity["title"] = str(body.get("title") or "")[:80]
        if "use_logo" in body:
            logo = Path(str(project.data.get("settings", {}).get("wizard", {}).get("reel_logo_path") or ""))
            identity["logo"] = str(logo) if body.get("use_logo") and logo.is_file() else None
        if "seconds" in body:
            identity["seconds"] = max(1.0, min(6.0, float(body.get("seconds") or 2.0)))
        if "intro" in body:
            raw = str(body.get("intro") or "")
            if raw and not (Path(raw).is_file() and raw in {str(record.get("path")) for record in project.data.get("inputs", {}).get("videos", [])}):
                return error_response("bad_request", "The intro must be one of this project's videos", 400)
            document["intro"] = {"path": raw} if raw else None
        show_scenes.save(_scene_files(project), document)
        return jsonify({"identity": identity, "intro": document["intro"]})

    @app.post("/api/v1/show/scenes/<scene_id>/overlays")
    def api_show_scene_overlays(scene_id: str) -> Response:
        """Pictures placed on a scene: [{asset, x, y, width, at, duration, effect}] (percent like the storyboard)."""
        from core import show_scenes
        project = _require_project(state)
        body = request.get_json(silent=True) or {}
        document = show_scenes.load(_scene_files(project))
        scene = next((item for item in document["scenes"] if item["id"] == scene_id), None)
        if scene is None:
            return error_response("not_found", "That scene is not in this Show", 404)
        library = {item["path"] for item in _show_library_items(project)}
        overlays = []
        for raw in body.get("overlays") or []:
            if isinstance(raw, dict):
                raw = {**raw, "asset": str(Path(str(raw.get("asset") or "")).resolve())}
            if not isinstance(raw, dict) or str(raw.get("asset") or "") not in library:
                return error_response("bad_request", "Pictures must come from the library", 400)
            import uuid
            try:
                at = float(raw.get("at", scene["start"]))
                duration = float(raw.get("duration", min(4.0, scene["end"] - at)))
            except (ValueError, TypeError):
                return error_response("bad_request", "Choose valid sticker start and duration", 400)
            if not math.isfinite(at + duration) or at < scene["start"] or duration <= 0 or at + duration > scene["end"] + .001:
                return error_response("bad_request", "Keep each sticker inside its scene with a positive duration", 400)
            from core.show_geometry import validate_crop
            try:
                crop=validate_crop(raw.get("crop",[0,0,0,0]))
                pan=[float(v) for v in raw.get("pan",[0,0])]
                if len(pan)!=2 or not all(math.isfinite(v) and -2<=v<=2 for v in pan):raise ValueError()
            except (ValueError,TypeError):return error_response("bad_request","Choose valid crop and pan margins",400)
            from core.show_follow import validate_anchor
            try:follow_anchor=validate_anchor(raw.get("follow_anchor"))
            except (ValueError,TypeError):return error_response("bad_request","Mark a valid object rectangle",400)
            template=raw.get('follow_template')
            if template and (not Path(str(template)).is_file() or not Path(str(template)).resolve().is_relative_to((project.folder/'assets/tracking').resolve())):
                return error_response('bad_request','Choose this project’s saved tracking template',400)
            release=raw.get('follow_seconds')
            if release is not None:
                try:release=float(release)
                except (ValueError,TypeError):return error_response('bad_request','Choose a valid release point',400)
                if not math.isfinite(release) or release<0:return error_response('bad_request','Choose a valid release point',400)
            try:
                placement = {k: float(raw.get(k, default)) for k, default in (("x",12),("y",12),("width",23))}
                if not all(math.isfinite(v) for v in placement.values()) or placement["width"] <= 0:
                    raise ValueError("Use a positive size and finite position")
            except (TypeError, ValueError) as exc:
                return error_response("bad_request", str(exc), 400)
            overlays.append({"follow_seconds":release,"follow_anchor":follow_anchor,**({'follow_template':template} if template else {}),"id": str(raw.get("id") or uuid.uuid4().hex)[:80], "asset": str(raw["asset"]), "x": placement["x"],
                             "y": placement["y"], "width": placement["width"],
                             "at": at, "duration": duration, "selected_text": str(raw.get("selected_text") or "")[:400],
                             "effect": str(raw.get("effect") or "pop"),
                             "audio_mode": raw.get("audio_mode") if raw.get("audio_mode") in ('own','mix','mute','silent') else 'own',
                             "volume": max(0.,min(2.,float(raw.get("volume",1.)))), "under_voice": bool(raw.get("under_voice",False)),
                             "action": str(raw.get("action") or "none"), "intensity": max(0.2, min(3.0, float(raw.get("intensity", 1.0)))),
                             **({"crop": crop} if "crop" in raw else {}), **({"pan":pan} if "pan" in raw else {}),
                             "stretch_x": max(.1,min(10.,float(raw.get("stretch_x",1.)))),
                             "stretch": max(0.1, min(10.0, float(raw.get("stretch", 1.0)))), "rotate": max(-180.0, min(180.0, float(raw.get("rotate", 0.0)))),
                             "flip": bool(raw.get("flip", False)), "opacity": max(0.05, min(1.0, float(raw.get("opacity", 1.0)))),
                             **({"entrance": raw["entrance"]} if raw.get("entrance") in show_scenes.ENTRANCES else {}),
                             **({"voice_mode": "mine"} if raw.get("voice_mode") == "mine" else {}),
                             # Pieces of one picture (split or pasted in the timeline) share its row.
                             **({"group": str(raw["group"])[:80]} if isinstance(raw.get("group"), str) and raw["group"] else {}),
                             **({"path": [[max(0.0, min(1.0, float(a))), float(x), float(y)] for a, x, y in raw["path"][:40]],
                                 "hops": max(0, min(20, int(raw.get("hops", 4))))} if isinstance(raw.get("path"), list) and raw["path"] else {}),
                             **({"voice": [str(_show_allowed_source(project, str(raw["voice"][0]))), max(0.0, float(raw["voice"][1])),
                                           max(0.2, min(60.0, float(raw["voice"][2])))]}
                                if isinstance(raw.get("voice"), list) and len(raw["voice"]) == 3 and _show_allowed_source(project, str(raw["voice"][0])) else {})})
        scene["overlays"] = overlays
        scene["decision"] = "modified"
        show_scenes.save(_scene_files(project), document)
        _invalidate_scene(project, scene_id)
        return jsonify(scene)

    def _show_library_items(project: Project) -> list[dict[str, Any]]:
        """Pictures to place: this project's library (with every drawing you approved), the
        app's recurring shelves, the flyer library and Einstein's images. The painters' own
        caches are listed hidden; other projects' libraries are listed apart."""
        from core import show_library
        from core.media_names import coded, readable
        items = []
        try:
            recurring = show_library.recurring_root()
        except OSError:
            recurring = None
        roots = [(app_home() / "ReelOverlays", "recurring"), (project.folder / "assets" / "show-library", "project")]
        if recurring is not None:
            roots.append((recurring, "recurring"))
        for root, section in roots:
            for path in show_library.pictures(root):
                character = show_library.is_character(path)
                name = show_library.character_name(path) + " · photo character" if character else path.stem
                shelf = "Overlays" if section == "recurring" and root != recurring else None
                where = section
                if root == recurring:
                    shelf = show_library.shelf_of(path, recurring)
                    where = "recurring" if shelf else "cache"
                items.append({"name": name, "path": str(path.resolve()), "folder": path.parent.name, "section": where,
                              "shelf": shelf, "character": character})
        ai_root = project.folder / "assets" / "show-ai"
        if ai_root.is_dir():
            for picture in ai_root.glob("*/image.png"):
                try:
                    meta = json.loads((picture.parent / "request.json").read_text())
                    if meta.get("status") == "ready":
                        claude = meta.get("provider") == "claude"
                        items.append({"name": meta.get("direction", "Einstein image")[:80], "path": str(picture.resolve()),
                                      "folder": "Claude drawings" if claude else "ChatGPT images", "engine": meta.get("engine"),
                                      "section": "project", "shelf": None, "character": False})
                except (OSError, ValueError):
                    continue
        catalog = show_library.read_catalog(project.folder)
        approved = show_library.approved_pictures(project.folder)
        # The catalog names its pictures by full path; a project that was moved or copied
        # still finds its own library pictures by their place inside assets/show-library.
        library_root = (project.folder / "assets" / "show-library").resolve()
        by_name = {Path(key).name: meta for key, meta in catalog.items() if Path(key).parent.name == "show-library"}
        for item in items:
            meta = catalog.get(item["path"]) or (by_name.get(Path(item["path"]).name, {}) if Path(item["path"]).parent == library_root else {})
            cache = item["section"] == "cache"
            if meta.get("origin"):
                origin = meta["origin"]
            elif cache:
                origin = "Local painter" if "Painted" in Path(item["path"]).parts else "Claude · not chosen"
            elif item["folder"] in ("ChatGPT images", "Claude drawings"):
                origin = item.get("engine") or ("ChatGPT" if item["folder"] == "ChatGPT images" else "Claude")
            elif item["section"] == "recurring":
                origin = f"Recurring · {item['shelf']}"
            else:
                origin = "Your library"
            # A draft stays hidden until approved; what you approved stays; what you hid stays hidden.
            item.update(origin=origin, retired=not show_library.visible(meta, item["path"], approved, default_hidden=cache),
                        approved=item["path"] in approved)
            item["name"] = meta.get("name") or item["name"]
            if coded(item["name"]):                      # a code is not a name: what is left, or what it is
                kind = next((word for word in ("reference", "background", "cutout", "layer", "out", "image") if word in item["name"].lower()), "")
                item["name"] = readable(item["name"]) or {"out": "Edited picture", "image": "Picture", "layer": "Picture layer"}.get(kind, kind.capitalize() or "Picture")
                item["name"] = {"cutout": "Cut-out", "reference": "Reference picture", "background": "Background picture"}.get(item["name"].lower(), item["name"])
        listed_paths.update((str(project.folder), item["path"]) for item in items)
        return items

    # (project, path) already listed to the page: a thumbnail is served without listing everything again.
    listed_paths: set[tuple[str, str]] = set()

    def _other_library_items(project: Project) -> list[dict[str, Any]]:
        """The libraries of the other projects on your shelf, to bring a picture over."""
        from core import show_library
        try:
            shelf = show_library.shelf_projects()
        except OSError:
            return []
        items = show_library.other_projects(shelf, project.folder)
        listed_paths.update((str(project.folder), item["path"]) for item in items)
        return items

    def _with_recurring(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Each picture says whether a copy is on a recurring shelf already, and where."""
        from core import show_library
        try:
            shelves = show_library.recurring_hashes(show_library.recurring_root())
        except OSError:
            shelves = {}
        for item in items:
            if item.get("section") == "recurring":
                item["recurring"] = item.get("shelf")
                continue
            try:
                item["recurring"] = shelves.get(show_library.sha256(Path(item["path"])))
            except OSError:
                item["recurring"] = None
        return items

    def _library_url(item: dict[str, Any]) -> dict[str, Any]:
        return {**item, "url": f"/api/v1/show/library/file?path={quote(item['path'])}"}

    def _bring_into_project(project: Project, raw: str) -> dict[str, Any]:
        """A library picture as one of this project's own: recurring and other projects'
        pictures are copied in once; this project's are used as they are."""
        from core import show_library
        found = next((item for item in _show_library_items(project) if item["path"] == raw), None)
        if found is None:
            found = next((item for item in _other_library_items(project) if item["path"] == raw), None)
        if found is None:
            raise KeyError(raw)
        if found["section"] != "project":
            where = f"from {found['project']}" if found["section"] == "other" else f"Recurring · {found.get('shelf') or 'library'}"
            kept = show_library.bring_into(project.folder, Path(raw), found["name"], f"{found.get('origin') or 'Your library'} · {where}")
            found = {**found, "path": str(kept), "section": "project", "retired": False}
            listed_paths.add((str(project.folder), str(kept)))
        return {**found, "sha256": show_library.sha256(Path(found["path"]))}

    ai_jobs_lock = threading.Lock()
    ai_jobs = set()

    @app.get("/api/v1/show/ai/images")
    def api_show_ai_versions():
        from core import show_ai_images
        project = _require_project(state)
        items = []
        root = project.folder / "assets" / "show-ai"
        for path in sorted(root.glob("*/request.json"), key=lambda p:p.stat().st_mtime, reverse=True):
            try:
                job = show_ai_images.load(project, path.parent.name)
            except (OSError, ValueError):
                continue
            if job["scene_id"] != request.args.get("scene_id"):
                continue
            if job["status"] == "ready":
                job["url"] = f"/api/v1/show/ai/images/{job['id']}/image"
            items.append(job)
            if len(items) >= 20:
                break
        return jsonify({"items":items})

    @app.post("/api/v1/show/ai/images")
    def api_show_ai_create():
        from core import show_ai_images, show_scenes
        project = _require_project(state)
        body = request.get_json(silent=True) or {}
        document = show_scenes.load(_scene_files(project))
        scene = next((s for s in document["scenes"] if s["id"] == body.get("scene_id")), None)
        if not scene:
            return error_response("not_found", "Choose a scene first", 404)
        if body.get("replace_id") and body["replace_id"] not in scene["effects"]:
            return error_response("bad_request", "That effect is not in this scene", 400)
        key = str(project.folder)
        with ai_jobs_lock:
            if key in ai_jobs:
                return error_response("busy", "One image is already being generated for this project", 409)
            try:
                job = show_ai_images.create(project, scene, body)
            except (ValueError, TypeError, OSError) as exc:
                return error_response("bad_request", str(exc), 400)
            ai_jobs.add(key)
        def work():
            try:
                show_ai_images.run(project, job["id"])
            finally:
                with ai_jobs_lock:
                    ai_jobs.discard(key)
        threading.Thread(target=work, daemon=True, name="show-chatgpt-image").start()
        return jsonify(job), 202

    def _ai_request(project, job_id):
        from core import show_ai_images
        return show_ai_images.load(project, job_id)

    @app.get("/api/v1/show/ai/images/<job_id>")
    def api_show_ai_status(job_id):
        project = _require_project(state)
        try:
            job = _ai_request(project, job_id)
        except (ValueError, OSError):
            return error_response("not_found", "Unknown image request", 404)
        if job["status"] == "ready":
            job["url"] = f"/api/v1/show/ai/images/{job_id}/image"
        elif job["status"] in {"queued", "generating"}:
            with ai_jobs_lock:
                if str(project.folder) not in ai_jobs:
                    job.update(status="failed", error="The app restarted before this image finished. Retry your request.")
        return jsonify(job)

    @app.get("/api/v1/show/ai/images/<job_id>/image")
    def api_show_ai_image(job_id):
        from core import show_ai_images
        project = _require_project(state)
        try:
            job = _ai_request(project, job_id)
            if job["status"] != "ready":
                raise ValueError("Not ready")
            return send_file(show_ai_images.folder(project, job_id)/"image.png")
        except (ValueError, OSError):
            return error_response("not_found", "This image is not ready", 404)

    @app.get('/api/v1/show/clay/drafts/<job_id>/preview')
    def api_clay_draft_preview(job_id):
        from core import show_ai_images
        project=_require_project(state)
        try:
            job=show_ai_images.load(project,job_id)
            if job.get('purpose')!='clay' or job.get('status')!='ready':raise ValueError('Not ready')
            return send_file(show_ai_images.folder(project,job_id)/'preview.mp4',conditional=True)
        except (ValueError,OSError):return error_response('not_ready','This clay preview is not ready',409)

    @app.post('/api/v1/show/clay/drafts/<job_id>/apply')
    @_proposals_locked
    def api_clay_draft_apply(job_id):
        from core import show_ai_images,show_clay,show_scenes
        project=_require_project(state)
        try:
            job=show_ai_images.load(project,job_id)
            scene=next(s for s in show_scenes.load(_scene_files(project))['scenes'] if s['id']==job['scene_id'])
            if not scene['start']<=float(job['at'])<float(job['at'])+float(job['duration'])<=scene['end']+.02:raise ValueError('This scene changed. Create a draft on its current words.')
            show_clay.apply_draft(project,job,show_ai_images.folder(project,job_id),mode=str((request.get_json(silent=True) or {}).get('mode') or 'bubble'))
            _invalidate_scene(project,scene['id'])
        except (ValueError,OSError,StopIteration) as exc:return error_response('invalid_clay',str(exc),400)
        return jsonify(_clay_state(project))

    @app.post("/api/v1/show/ai/images/<job_id>/apply")
    @_proposals_locked
    def api_show_ai_apply(job_id):
        from core import show_ai_images, show_proposals, show_scenes
        project = _require_project(state)
        try:
            job = _ai_request(project, job_id)
        except (ValueError, OSError):
            return error_response("not_found", "Unknown image request", 404)
        if job.get("purpose")=="clay":
            return error_response("use_clay_approval", "Use the clay preview approval to place this story", 409)
        if job["status"] != "ready":
            return error_response("not_ready", "Review a completed image first", 409)
        document = show_scenes.load(_scene_files(project))
        scene = next((s for s in document["scenes"] if s["id"] == job["scene_id"]), None)
        if not scene:
            return error_response("not_found", "This scene no longer exists", 404)
        proposals_path, _ = _show_review_files(project)
        stored = show_proposals.load(proposals_path)
        strokes = show_ai_images.folder(project, job_id)/"strokes.json"
        params = dict(picture=str(show_ai_images.folder(project, job_id)/"image.png"), image_engine=job["engine"],
                      subject=job["direction"][:80], prompt=job["direction"][:600], ai_direction=job["direction"], selected_text=job["selected_text"],
                      style=job["style"], position=job["position"], size=.25, kind="drawing",
                      # Claude's drawings draw themselves on the video, line by line.
                      effect="draw" if strokes.is_file() else "pop", **({"strokes": str(strokes)} if strokes.is_file() else {}))
        if job.get('purpose') == 'lettering':
            params.update(kind='word', text=job['lettering_text'], lettering_text=job['lettering_text'],
                          replaces_caption=job.get('replaces_caption'), subject=job['lettering_text'], size=job.get('size', .55),
                          image_center=job.get('image_center', [.5, .74]), effect='none')
        prior = job.get("applied_id") or job.get("replace_id")
        item = next((p for p in stored["proposals"] if p["id"] == prior and p["id"] in scene["effects"]), None)
        if item:
            # Changing the artwork must not reset the user's animation or sizing.
            params.pop("size", None)
            params.pop("effect", None)
            if job.get('purpose') == 'lettering':
                params.pop('image_center', None)
            item["params"].update(params)
            if job.get('purpose') == 'lettering':
                item['kind'] = 'word'
            item.update(status="proposed", needs=[])
        else:
            item = show_proposals.proposal("word" if job.get("purpose") == "lettering" else "drawing", job["at"], job["duration"], reason="Your idea · ChatGPT image", **params)
            stored["proposals"].append(item)
            show_scenes.attach(document, item)
            show_scenes.save(_scene_files(project), document)
        show_proposals.save(proposals_path, stored["proposals"], **{k:v for k,v in stored.items() if k not in ("proposals","version")})
        _effect_changed(project, item["id"])
        job["applied_id"] = item["id"]
        show_ai_images.save(show_ai_images.folder(project, job_id)/"request.json", job)
        return jsonify(item)

    @app.get("/api/v1/show/source")
    def api_show_source() -> Response:
        """One of this project's own videos (to watch the intro), nothing else."""
        project = _require_project(state)
        raw = str(request.args.get("path") or "")
        registered = {str(record.get("path")) for record in project.data.get("inputs", {}).get("videos", [])}
        if (raw not in registered and _show_allowed_source(project, raw) is None) or not Path(raw).is_file():
            return error_response("not_found", "Not a video of this project", 404)
        return send_file_with_range(raw)

    def _show_photos(project: Project) -> list[dict[str, Any]]:
        folder = project.folder / "photos"
        listing = folder / "photos.json"
        try:
            return [item for item in json.loads(listing.read_text(encoding="utf-8")) if Path(item["photo"]).is_file()]
        except (OSError, ValueError, KeyError, TypeError):
            return []

    def _allowed_photo(project: Project, raw: str) -> Path | None:
        return Path(raw) if raw in {item["photo"] for item in _show_photos(project)} else None

    show_voices_lock = threading.Lock()

    def _show_voices(project: Project) -> list[dict[str, Any]]:
        try:
            return [item for item in json.loads((project.folder / "assets" / "show-voices" / "voices.json").read_text())
                    if Path(item["source"]).is_file()]
        except (OSError, ValueError, KeyError, TypeError):
            return []

    @app.post("/api/v1/show/voices")
    def api_show_voice_upload() -> Response:
        """A recorded or imported voice, stored as MP3 without retaining the uploaded container."""
        import uuid
        from core import show_clips
        from core.project import atomic_write_json
        project = _require_project(state)
        if not same_project_path(str(request.form.get("project_id") or ""), str(project.folder)):
            return error_response("project_changed", "The project changed. Record or import the voice again.", 409)
        upload = request.files.get("file")
        if not upload:
            return error_response("bad_request", "Choose an audio file or record a voice", 400)
        payload = upload.read(32 * 1024 * 1024 + 1)
        if not payload or len(payload) > 32 * 1024 * 1024:
            return error_response("bad_request", "Use a voice clip smaller than 32 MB", 400)
        folder = project.folder / "assets" / "show-voices"
        folder.mkdir(parents=True, exist_ok=True)
        key = uuid.uuid4().hex
        raw, target = folder / f"{key}.upload", folder / f"{key}.mp3"
        raw.write_bytes(payload)
        try:
            tools = tool_status()
            ffmpeg = str(tools.get("ffmpeg_path") or "ffmpeg")
            subprocess.run([ffmpeg, "-v", "error", "-y", "-i", str(raw), "-map", "0:a:0", "-t", "180", "-vn",
                            "-ac", "1", "-ar", "48000", "-c:a", "libmp3lame", "-b:a", "128k", str(target)],
                           capture_output=True, check=True, timeout=60)
            probe = str(tools.get("ffprobe_path") or "ffprobe")
            duration = show_clips.length(target, probe)
            original_duration = show_clips.length(raw, probe)
            # MP3 container duration may include encoder padding. The speaking
            # intervention must retain the input's timing, not add that silence.
            if duration and original_duration and original_duration > 0:
                duration = min(duration, original_duration, 180.)
            if not duration or duration <= 0:
                raise ValueError("The clip has no audio")
            voice = {"source": str(target), "start": 0, "length": duration,
                     "text": Path(upload.filename or "Recorded voice").stem[:120]}
            with show_voices_lock:
                atomic_write_json(folder / "voices.json", _show_voices(project) + [voice])
        except (OSError, ValueError, subprocess.SubprocessError):
            target.unlink(missing_ok=True)
            return error_response("invalid_audio", "Could not read this audio. Try WAV, MP3, M4A, OGG or WEBM.", 400)
        finally:
            raw.unlink(missing_ok=True)
        return jsonify(voice), 201

    @app.get("/api/v1/show/photos")
    def api_show_photos() -> Response:
        """Photos of the things around the host (taken from the videos, or added)."""
        project = _require_project(state)
        return jsonify({"items": [{**item, "url": f"/api/v1/show/photo?path={quote(item['photo'])}"} for item in _show_photos(project)]})

    @app.get("/api/v1/show/photo")
    def api_show_photo() -> Response:
        project = _require_project(state)
        path = _allowed_photo(project, str(request.args.get("path") or ""))
        if path is None:
            return error_response("not_found", "Not a photo of this Show", 404)
        return send_file(str(path))

    @app.post("/api/v1/show/photos")
    def api_show_photo_from_video() -> Response:
        """Keep a frame of one of the Show's videos as a photo (its own pixels, full size)."""
        project = _require_project(state)
        body = request.get_json(silent=True) or {}
        source = _show_allowed_source(project, str(body.get("source") or ""))
        if source is None:
            return error_response("bad_request", "Choose one of this Show's videos", 400)
        second = max(0.0, float(body.get("second") or 0))
        name = re.sub(r"[^\w -]+", "", str(body.get("name") or "photo")).strip()[:60] or "photo"
        folder = project.folder / "photos"
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / f"{source.stem}-{second:06.1f}s-{re.sub(r'[^a-z0-9]+', '-', name.lower()).strip('-')}.png"
        ffmpeg = str(tool_status().get("ffmpeg_path") or "ffmpeg")
        result = subprocess.run([ffmpeg, "-v", "error", "-y", "-nostdin", "-ss", f"{second:.3f}", "-i", str(source), "-frames:v", "1", str(target)],
                                capture_output=True, check=False)
        if result.returncode != 0 or not target.is_file():
            return error_response("photo_failed", "No picture at that moment", 422)
        items = [item for item in _show_photos(project) if item["photo"] != str(target)]
        items.append({"name": name, "photo": str(target), "video": str(source), "second": round(second, 2), "chosen": "by hand"})
        (folder / "photos.json").write_text(json.dumps(items, indent=1, ensure_ascii=False), encoding="utf-8")
        return jsonify(items[-1]), 201

    @app.post("/api/v1/show/photos/library")
    def api_show_photo_library() -> Response:
        """Photos of every steady moment of one of the Show's videos, to choose what to cut out."""
        from core import show_characters, show_proposals
        project = _require_project(state)
        body = request.get_json(silent=True) or {}
        source = _show_allowed_source(project, str(body.get("source") or ""))
        if source is None:
            return error_response("bad_request", "Choose one of this Show's videos", 400)
        proposals_path, _ = _show_review_files(project)
        resources = show_proposals.load(proposals_path).get("resources") or [] if proposals_path.is_file() else []
        resource = next((item for item in resources if item.get("path") == str(source)), {"path": str(source)})
        ffmpeg = str(tool_status().get("ffmpeg_path") or "ffmpeg")
        taken = show_characters.library_photos({**resource, "path": str(source)}, project.folder / "photos", ffmpeg)
        items = _show_photos(project)
        known = {item["photo"] for item in items}
        added = [item for item in taken if item["photo"] not in known]
        (project.folder / "photos").mkdir(parents=True, exist_ok=True)
        (project.folder / "photos" / "photos.json").write_text(json.dumps(items + added, indent=1, ensure_ascii=False), encoding="utf-8")
        return jsonify({"added": len(added), "photos": len(taken)})

    @app.post("/api/v1/show/characters/cutout")
    def api_show_character_cutout() -> Response:
        """Cut a thing out of a photo (automatic, or inside a box) and apply brush
        strokes; returns a preview. Only the mask changes, never the pixels."""
        import hashlib

        import numpy as np
        from PIL import Image as PILImage

        from core import show_characters
        project = _require_project(state)
        body = request.get_json(silent=True) or {}
        photo = _allowed_photo(project, str(body.get("photo") or ""))
        if photo is None:
            return error_response("bad_request", "Choose one of this Show's photos", 400)
        box = body.get("box")
        folder = project.cache_dir / "show_cutouts"
        folder.mkdir(parents=True, exist_ok=True)
        # A newly supplied close-up can replace a photo at the same path. Never
        # reuse the old silhouette merely because its filename stayed the same.
        photo_digest = hashlib.sha256(photo.read_bytes()).hexdigest()
        base_key = hashlib.sha256(json.dumps([str(photo), photo_digest, box]).encode()).hexdigest()[:24]
        base = folder / f"{base_key}-auto.npz"
        if base.is_file():
            stored = np.load(base)
            mask, method = stored["mask"], str(stored["method"])
        else:
            mask, method = show_characters.auto_mask(photo, box)
            np.savez_compressed(base, mask=mask, method=method)
        mask = show_characters.apply_strokes(mask, body.get("strokes") or [])
        if body.get("background"):
            mask = 1.0 - mask
        key = hashlib.sha1(json.dumps([base_key, body.get("strokes") or [], bool(body.get("background")), bool(body.get("silhouette"))]).encode()).hexdigest()[:16]
        np.save(folder / f"{key}.npy", mask)
        try:
            picture, crop = show_characters.cutout(photo, mask)
        except ValueError as exc:
            return error_response("bad_request", str(exc), 400)
        if body.get("silhouette"):
            original_alpha = picture.getchannel("A")
            picture.paste((0, 0, 0, 0), (0, 0, picture.width, picture.height))
            picture.putalpha(original_alpha)
        preview = folder / f"{key}.png"
        picture.save(preview)
        return jsonify({"mask": key, "method": method, "crop": list(crop), "size": list(picture.size),
                        "url": f"/api/v1/show/media?path={quote(str(preview))}",
                        "mask_url": f"/api/v1/show/media?path={quote(str(_mask_preview(folder, key, mask)))}"})

    def _mask_preview(folder: Path, key: str, mask: Any) -> Path:
        import numpy as np
        from PIL import Image as PILImage
        target = folder / f"{key}-mask.png"
        PILImage.fromarray((np.clip(mask, 0, 1) * 255).astype(np.uint8)).save(target)
        return target

    @app.post("/api/v1/show/characters")
    def api_show_character_save() -> Response:
        import numpy as np

        from core import show_characters
        project = _require_project(state)
        body = request.get_json(silent=True) or {}
        photo = _allowed_photo(project, str(body.get("photo") or ""))
        key = re.sub(r"[^0-9a-f]", "", str(body.get("mask") or ""))
        mask_path = project.cache_dir / "show_cutouts" / f"{key}.npy"
        if photo is None or not key or not mask_path.is_file():
            return error_response("bad_request", "Cut the character out of one of this Show's photos first", 400)
        source = next((item for item in _show_photos(project) if item["photo"] == str(photo)), {})
        mask = np.load(mask_path)
        if body.get("gallery_only"):
            import uuid
            from core.project import atomic_write_json
            folder = project.folder / "assets" / "show-library"
            folder.mkdir(parents=True, exist_ok=True)
            target = folder / f"cutout-{uuid.uuid4().hex}.png"
            picture, crop = show_characters.cutout(photo, mask)
            if body.get("silhouette"):
                original_alpha = picture.getchannel("A")
                picture.paste((0, 0, 0, 0), (0, 0, picture.width, picture.height))
                picture.putalpha(original_alpha)
            picture.save(target)
            catalog_path = folder / "catalog.json"
            try:
                catalog = json.loads(catalog_path.read_text())
            except (OSError, ValueError):
                catalog = {}
            catalog[str(target)] = {"name": str(body.get("name") or source.get("name") or "Photo cutout"),
                                    "origin": "Your photo · black silhouette" if body.get("silhouette") else "Your photo · original pixels", "retired": False,
                                    "source_photo": str(photo), "crop": list(crop)}
            atomic_write_json(catalog_path, catalog)
            return jsonify({"cutout": str(target), "name": catalog[str(target)]["name"]}), 201
        from core.show_pixel_layers import direction_vector
        try:
            direction_vector(body.get('eye_direction','horizontal'));direction_vector(body.get('mouth_direction','down'))
        except (ValueError,TypeError) as exc:return error_response('bad_request',str(exc),400)
        eyes = body.get("eyes") or []
        if eyes:
            from core.show_pixel_layers import LookingPixels
            try:
                picture, _ = show_characters.cutout(photo, mask)
                LookingPixels(np.asarray(picture).astype(np.float32) / 255, eyes)
            except (ValueError, TypeError, KeyError) as exc:
                return error_response("bad_request", str(exc), 400)
        folder = show_characters.save_character(str(body.get("name") or source.get("name") or "Character"), photo, mask,
                                                method=str(body.get("method") or ""), mouth=body.get("mouth"), pivot=body.get("pivot"),
                                                voice=body.get("voice"), eyes=eyes, eye_direction=body.get("eye_direction","horizontal"), mouth_direction=body.get("mouth_direction","down"),
                                                root=project.folder / "assets" / "show-library" / "Characters",
                                                provenance={"video": source.get("video"), "second": source.get("second")})
        return jsonify(next(item for item in _show_characters(project) if item["folder"] == str(folder))), 201

    @app.post("/api/v1/show/characters/prepare-layer")
    @_proposals_locked
    def api_show_prepare_pixel_layer() -> Response:
        """Preserve a chosen picture as a pixel layer; no segmentation or image generation."""
        import numpy as np
        from PIL import Image as PILImage
        from core.project import atomic_write_json
        project = _require_project(state)
        body = request.get_json(silent=True) or {}
        if body.get("project_id") != str(project.folder):
            return error_response("stale_project", "Reopen this project's scene", 409)
        raw = str(body.get("asset") or body.get("photo") or "")
        photo = _allowed_photo(project, raw)
        if photo is None:
            if raw not in {item["path"] for item in _show_library_items(project)}:
                return error_response("invalid_layer", "Choose a photo or picture in this project", 400)
            source = Path(raw)
            photo_folder = project.folder / "photos"
            photo_folder.mkdir(parents=True, exist_ok=True)
            digest = hashlib.sha256(source.read_bytes()).hexdigest()
            photo = photo_folder / f"layer-{digest}.png"
            with PILImage.open(source) as picture:
                picture.convert("RGBA").save(photo)
            listing = photo_folder / "photos.json"
            photos = _show_photos(project)
            if not any(item["photo"] == str(photo) for item in photos):
                atomic_write_json(listing, photos + [{"name": source.stem, "photo": str(photo), "chosen": "original pixel layer"}])
        with PILImage.open(photo) as picture:
            rgba = picture.convert("RGBA")
        folder = project.cache_dir / "show_cutouts"
        folder.mkdir(parents=True, exist_ok=True)
        key = hashlib.sha256(rgba.tobytes() + str(rgba.size).encode()).hexdigest()[:24]
        mask = np.asarray(rgba.getchannel("A"), dtype=np.float32) / 255
        np.save(folder / f"{key}.npy", mask)
        from core import show_characters
        try:
            cut, crop = show_characters.cutout(photo, mask)
        except ValueError as exc:
            return error_response("invalid_layer", str(exc), 400)
        preview = folder / f"{key}.png"
        cut.save(preview)
        return jsonify(photo={"photo": str(photo), "name": photo.stem, "url": f"/api/v1/show/photo?path={quote(str(photo))}"},
                       cut={"mask": key, "method": "original-alpha", "crop": list(crop), "size": list(cut.size),
                            "url": f"/api/v1/show/media?path={quote(str(preview))}"})

    @app.get("/api/v1/show/idea")
    def api_show_idea() -> Response:
        """The person's idea for this show, as they last gave it."""
        from core import show_brief
        return jsonify(show_brief.load(_require_project(state)))

    @app.post("/api/v1/show/idea/document")
    def api_show_idea_document() -> Response:
        """The text of a script the person already wrote (txt, md, docx, rtf, srt)."""
        from core import show_brief
        _require_project(state)
        upload = request.files.get("file")
        if not upload or not upload.filename:
            return error_response("bad_request", "Choose a document", 400)
        payload = upload.read(5 * 1024 * 1024 + 1)
        if len(payload) > 5 * 1024 * 1024:
            return error_response("bad_request", "Use a document smaller than 5 MB", 400)
        try:
            return jsonify({"text": show_brief.document_text(upload.filename, payload)})
        except ValueError as exc:
            return error_response("bad_request", str(exc), 400)

    @app.post("/api/v1/show/idea/dictate")
    def api_show_idea_dictate() -> Response:
        """What the person said into the microphone about their idea, as text (local Whisper)."""
        import uuid
        from core import show_brief
        project = _require_project(state)
        upload = request.files.get("audio")
        if not upload:
            return error_response("bad_request", "Record your idea first", 400)
        payload = upload.read(40 * 1024 * 1024 + 1)
        if not payload or len(payload) > 40 * 1024 * 1024:
            return error_response("bad_request", "Record at most ten minutes", 400)
        folder = project.cache_dir / "show_idea"
        folder.mkdir(parents=True, exist_ok=True)
        audio = folder / f"{uuid.uuid4().hex}{Path(upload.filename or 'idea.webm').suffix.lower() or '.webm'}"
        audio.write_bytes(payload)
        try:
            text = show_brief.dictate(audio, str(tool_status().get("ffmpeg_path") or "ffmpeg"))
        except (OSError, subprocess.SubprocessError) as exc:
            return error_response("dictation_failed", f"Could not understand the recording: {exc}", 400)
        finally:
            audio.unlink(missing_ok=True)
        if not text:
            return error_response("dictation_failed", "Nothing was heard in the recording; try again closer to the microphone", 400)
        return jsonify({"text": text})

    @app.get("/api/v1/connectors")
    def api_connectors() -> Response:
        """The accounts the app works with and whether each is signed in (and as whom)."""
        from core import connectors
        return jsonify({"connectors": connectors.all_status()})

    @app.post("/api/v1/connectors/<connector>/sign-in")
    def api_connector_sign_in(connector: str) -> Response:
        """Opens the account's own sign-in in Terminal (switch: sign out first, then in)."""
        from core import connectors
        try:
            command = connectors.open_sign_in(connector, bool((request.get_json(silent=True) or {}).get("switch")))
        except KeyError:
            return error_response("not_found", "Unknown connector", 404)
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
            return error_response("sign_in_failed", str(exc), 400)
        return jsonify({"opened": True, "command": command})

    @app.post("/api/v1/connectors/huggingface/token")
    def api_connector_hugging_face_token() -> Response:
        """The Hugging Face token the person pasted, checked with Hugging Face and kept."""
        from core import connectors
        try:
            return jsonify(connectors.hugging_face_sign_in((request.get_json(silent=True) or {}).get("token")))
        except ValueError as exc:
            return error_response("bad_request", str(exc), 400)
        except Exception as exc:  # refused by Hugging Face, offline
            return error_response("sign_in_failed", f"Hugging Face did not accept it: {str(exc)[:200]}", 400)

    @app.post("/api/v1/connectors/huggingface/sign-out")
    def api_connector_hugging_face_sign_out() -> Response:
        from core import connectors
        connectors.hugging_face_sign_out()
        return jsonify({"signed_in": False})

    @app.post("/api/v1/show/voices/trim")
    def api_show_voice_trim() -> Response:
        """Where the speech in a voice really starts and ends: the silence at both ends (a late
        press of Record, a pause before stopping) left out, a little breath kept."""
        import numpy as np
        from core.show_inserts import AUDIO_RATE, decode_voice
        project = _require_project(state)
        body = request.get_json(silent=True) or {}
        source = _show_allowed_source(project, str(body.get("source") or ""))
        try:
            start, length = max(0.0, float(body.get("start") or 0)), float(body.get("length") or 0)
        except (TypeError, ValueError):
            return error_response("bad_request", "Choose a voice", 400)
        if source is None or not 0 < length <= 180:
            return error_response("bad_request", "Choose one of this Show's voices", 400)
        samples = decode_voice(source, start, length, str(tool_status().get("ffmpeg_path") or "ffmpeg")).mean(axis=1)
        window = AUDIO_RATE // 50                                          # 20 ms
        frames = len(samples) // window
        if frames < 2:
            return jsonify({"start": start, "length": length})
        rms = np.sqrt((samples[:frames * window].reshape(frames, window) ** 2).mean(axis=1))
        loud = np.nonzero(rms >= max(0.004, rms.max() * 0.08))[0]
        if not len(loud):
            return error_response("bad_request", "This recording is silent", 400)
        first = max(0.0, loud[0] * window / AUDIO_RATE - 0.12)
        last = min(length, (loud[-1] + 1) * window / AUDIO_RATE + 0.15)
        return jsonify({"start": round(start + first, 3), "length": round(last - first, 3)})

    @app.post("/api/v1/show/characters/talk-preview")
    def api_show_character_talk_preview() -> Response:
        """The character as the render will show it: its eyes glancing and its mouth moving
        with its voice, which is heard (the same drawing code as the final render)."""
        import uuid
        import numpy as np
        from core import show_characters
        from core.gag_render import render_gags
        project = _require_project(state)
        body = request.get_json(silent=True) or {}
        photo = _allowed_photo(project, str(body.get("photo") or ""))
        key = re.sub(r"[^0-9a-f]", "", str(body.get("mask") or ""))
        folder = project.cache_dir / "show_cutouts"
        mask_path = folder / f"{key}.npy"
        voice = body.get("voice")
        if photo is None or not key or not mask_path.is_file():
            return error_response("bad_request", "Cut out a photo of this Show first", 400)
        if not (isinstance(voice, list) and len(voice) == 3 and _show_allowed_source(project, str(voice[0]))):
            return error_response("bad_request", "Choose or record its voice first", 400)
        source, start, length = str(voice[0]), max(0.0, float(voice[1])), max(0.2, min(60.0, float(voice[2])))
        ffmpeg = str(tool_status().get("ffmpeg_path") or "ffmpeg")
        token = uuid.uuid4().hex
        picture_path, backdrop, target = folder / f"talk-{token}.png", folder / f"talk-{token}-back.mp4", folder / f"talk-{token}.mp4"
        try:
            picture, _ = show_characters.cutout(photo, np.load(mask_path))
            picture.save(picture_path)
            lead = 0.3
            # A plain backdrop carrying the voice (it starts after a short lead), at the preview size.
            subprocess.run([ffmpeg, "-v", "error", "-nostdin", "-y", "-f", "lavfi", "-i", f"color=c=0x2a302c:s=960x540:r=25:d={length + lead + 0.3:.3f}",
                            "-ss", f"{start:.3f}", "-t", f"{length:.3f}", "-i", source, "-filter_complex", f"[1:a]adelay={int(lead * 1000)}:all=1,apad[a]",
                            "-map", "0:v", "-map", "[a]", "-shortest", "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", "-c:a", "aac", str(backdrop)],
                           check=True, capture_output=True, timeout=120)
            sticker = {"image": str(picture_path), "at": lead, "duration": length, "x": 0.5, "y": 0.5, "width": 0.62, "effect": "none",
                       "voice": [source, start, length], "eye_direction":body.get("eye_direction","horizontal"), "mouth_direction":body.get("mouth_direction","down")}
            if body.get("mouth"):
                sticker.update(mouth=body["mouth"], mouth_open=0.08)
            if body.get("eyes"):
                sticker.update(eyes=body["eyes"], eye_movement=0.22)
            render_gags(backdrop, [sticker], target, ffmpeg=ffmpeg)
        except (ValueError, TypeError, KeyError) as exc:
            return error_response("bad_request", str(exc), 400)
        except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
            return error_response("preview_failed", f"Could not render the preview: {exc}", 500)
        finally:
            picture_path.unlink(missing_ok=True)
            backdrop.unlink(missing_ok=True)
        return jsonify({"url": f"/api/v1/show/media?path={quote(str(target))}"})

    @app.post("/api/v1/show/characters/eyes-preview")
    def api_show_character_eyes_preview() -> Response:
        import uuid
        import numpy as np
        from core import show_characters, show_pixel_layers
        project = _require_project(state)
        body = request.get_json(silent=True) or {}
        photo = _allowed_photo(project, str(body.get("photo") or ""))
        key = re.sub(r"[^0-9a-f]", "", str(body.get("mask") or ""))
        folder = project.cache_dir / "show_cutouts"
        mask_path = folder / f"{key}.npy"
        if photo is None or not key or not mask_path.is_file():
            return error_response("bad_request", "Cut out a photo of this Show first", 400)
        temporary = folder / f"eyes-{uuid.uuid4().hex}.png"
        target = temporary.with_suffix(".mp4")
        try:
            picture, _ = show_characters.cutout(photo, np.load(mask_path))
            picture.save(temporary)
            show_pixel_layers.render_preview(temporary, body.get("eyes") or [], target,
                                             str(tool_status().get("ffmpeg_path") or "ffmpeg"),direction=body.get("eye_direction","horizontal"))
        except (ValueError, TypeError, KeyError) as exc:
            return error_response("bad_request", str(exc), 400)
        except (OSError, subprocess.SubprocessError) as exc:
            return error_response("preview_failed", f"Could not render the glance: {exc}", 500)
        finally:
            temporary.unlink(missing_ok=True)
        return jsonify({"url": f"/api/v1/show/media?path={quote(str(target))}"})

    def _show_characters(project: Project) -> list[dict[str, Any]]:
        from core import show_characters
        return show_characters.list_characters(project.folder / "assets" / "show-library" / "Characters") + show_characters.list_characters()

    @app.get("/api/v1/show/characters")
    def api_show_characters() -> Response:
        from core import show_characters
        project = _require_project(state)
        return jsonify({"items": [{**item, "url": f"/api/v1/show/library/file?path={quote(str(Path(item['cutout']).resolve()))}"}
                                  for item in _show_characters(project)]})

    @app.get("/api/v1/show/characters/edit")
    def api_show_character_edit() -> Response:
        import uuid
        import numpy as np
        from PIL import Image
        project = _require_project(state)
        record = next((item for item in _show_characters(project) if item["cutout"] == request.args.get("asset")), None)
        if not record or _allowed_photo(project, record["photo"]) is None:
            return error_response("not_found", "The original photo is not available in this project", 404)
        folder = project.cache_dir / "show_cutouts"
        folder.mkdir(parents=True, exist_ok=True)
        key = uuid.uuid4().hex
        mask = np.asarray(Image.open(Path(record["folder"]) / "mask.png").convert("L"), dtype=np.float32) / 255
        np.save(folder / f"{key}.npy", mask)
        return jsonify({"record": record, "cut": {"mask": key, "method": record["method"], "url": f"/api/v1/show/library/file?path={quote(record['cutout'])}"},
                        "photo": next(item for item in _show_photos(project) if item["photo"] == record["photo"])})

    @app.patch("/api/v1/show/characters")
    def api_show_character_rig() -> Response:
        """Mark the mouth, the pivot or the default voice once."""
        from core import show_characters
        project = _require_project(state)
        body = request.get_json(silent=True) or {}
        folder = Path(str(body.get("folder") or ""))
        known = {item["folder"] for item in _show_characters(project)}
        if str(folder) not in known:
            return error_response("not_found", "That character is not in the library", 404)
        changes = {key: body[key] for key in ("mouth", "eyes", "pivot", "voice", "name", "eye_direction", "mouth_direction") if key in body}
        from core.show_pixel_layers import direction_vector
        try:
            for name in ('eye_direction','mouth_direction'):
                if name in changes:direction_vector(changes[name])
        except (ValueError,TypeError) as exc:return error_response('bad_request',str(exc),400)
        if changes.get("eyes"):
            import numpy as np
            from PIL import Image
            from core.show_pixel_layers import LookingPixels
            try:
                LookingPixels(np.asarray(Image.open(folder / "cutout.png").convert("RGBA"), dtype=np.float32) / 255, changes["eyes"])
            except (ValueError, TypeError, KeyError) as exc:
                return error_response("bad_request", str(exc), 400)
        return jsonify(show_characters.rig(folder, **changes))

    @app.post("/api/v1/show/scenes/<scene_id>/stickers/<sticker_id>/preview")
    def api_show_sticker_preview(scene_id: str, sticker_id: str) -> Response:
        from core import show_scenes
        from core.show import preview_scene
        project = _require_project(state)
        try:
            scene = next(s for s in show_scenes.load(_scene_files(project))["scenes"] if s["id"] == scene_id)
            sticker = next(o for o in scene["overlays"] if o.get("id") == sticker_id)
            path = preview_scene(project, scene_id, only_sticker_id=sticker_id)
        except StopIteration:
            return error_response("not_found", "This sticker is no longer in the scene", 404)
        except Exception as exc:
            return error_response("preview_failed", str(exc), 500)
        return jsonify({"url": f"/api/v1/show/media?path={quote(str(path))}", "origin": max(scene["start"], sticker["at"] - 1.5)})

    @app.get("/api/v1/show/library")
    def api_show_library() -> Response:
        """The library: this project's pictures and the recurring shelves; ``others=1`` adds
        the other projects' libraries, ``retired=1`` the hidden pictures too."""
        from core import show_library
        project = _require_project(state)
        items = _show_library_items(project)
        others = _other_library_items(project) if request.args.get("others") == "1" else []
        shown = [item for item in items if request.args.get("retired") == "1" or not item["retired"]]
        return jsonify({"items": [_library_url(item) for item in _with_recurring(shown + others)],
                        "retired_count": sum(item["retired"] for item in items),
                        "shelves": list(show_library.SHELVES)})

    @app.get("/api/v1/show/library/suggest")
    def api_show_library_suggest() -> Response:
        """Pictures you already have whose names match what a drawing shows (best first)."""
        from core import show_library
        project = _require_project(state)
        subject = str(request.args.get("subject") or "")[:200]
        items = [item for item in _show_library_items(project) if item["section"] in ("project", "recurring")]
        found = show_library.suggest(items + _other_library_items(project), subject)
        return jsonify({"subject": subject, "items": [_library_url(item) for item in found]})

    @app.post("/api/v1/show/library/use")
    def api_show_library_use() -> Response:
        """A library picture ready to place in this project (copied in once when it comes
        from a recurring shelf or another project)."""
        project = _require_project(state)
        raw = str((request.get_json(silent=True) or {}).get("path") or "")
        try:
            item = _bring_into_project(project, raw)
        except KeyError:
            return error_response("not_found", "That picture is not in your library", 404)
        except OSError as exc:
            return error_response("library_error", f"Could not copy it into this project: {exc}", 500)
        return jsonify(_library_url(item))

    @app.post("/api/v1/show/library/recurring")
    def api_show_library_recurring() -> Response:
        """Mark a picture as recurring (a copy on one of the app's shelves, there in every
        project) or take it off its shelf (to the Trash; projects keep their own copies)."""
        from core import show_library
        project = _require_project(state)
        body = request.get_json(silent=True) or {}
        raw = str(body.get("path") or "")
        known = {item["path"]: item for item in _show_library_items(project) + _other_library_items(project)}
        if raw not in known:
            return error_response("not_found", "That picture is not in your library", 404)
        try:
            if body.get("recurring", True):
                kept = show_library.make_recurring(Path(raw), str(body.get("shelf") or ""), str(body.get("name") or known[raw]["name"])[:70])
                listed_paths.add((str(project.folder), str(kept.resolve())))
                return jsonify({"path": str(kept.resolve()), "shelf": body.get("shelf"), "recurring": True})
            if known[raw]["section"] != "recurring" or not known[raw].get("shelf") or known[raw]["shelf"] == "Overlays":
                return error_response("bad_request", "Only pictures on a recurring shelf can be taken off it", 400)
            show_library.forget_recurring(Path(raw))
            return jsonify({"path": raw, "recurring": False})
        except ValueError as exc:
            return error_response("bad_request", str(exc), 400)
        except OSError as exc:
            return error_response("library_error", str(exc), 500)

    def _catalog_picture(project: Project, path: Path, **entry: Any) -> None:
        from core import show_library
        show_library.catalog_set(project.folder, path, **entry)

    def _keep_picture(project: Project, payload: bytes, filename: str, *, origin: str, cut_out: bool = False) -> dict[str, Any]:
        """A picture of the person's own, kept in the project's library (an identical one is
        reused, never overwritten): whether it is already cut out, and where it is."""
        from PIL import Image
        folder = project.folder / "assets" / "show-library" / "yours"
        folder.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(payload).hexdigest()
        from core import show_library
        catalog = show_library.read_catalog(project.folder)
        target = None
        for path in folder.iterdir():
            if not path.is_file() or path.suffix.lower() not in SHOW_PICTURE_SUFFIXES:
                continue
            stat = path.stat(); metadata = catalog.get(str(path.resolve()), {})
            cached = metadata.get('sha256') if metadata.get('size') == stat.st_size and metadata.get('mtime_ns') == stat.st_mtime_ns else None
            candidate = cached or hashlib.sha256(path.read_bytes()).hexdigest()
            if not cached:
                _catalog_picture(project, path, sha256=candidate, size=stat.st_size, mtime_ns=stat.st_mtime_ns)
            if candidate == digest:
                target = path
                break
        if target is None:
            stem = re.sub(r"[^\w .-]+", "", Path(filename).stem).strip()[:60] or "picture"
            target = unique_destination(folder / f"{stem}{Path(filename).suffix.lower()}")
            target.write_bytes(payload)
        with Image.open(target) as image:
            width, height = image.size
            alpha = image.getchannel("A") if "A" in image.getbands() else None
            # Cut out: a real share of it is see-through (not just a few soft corners).
            cut = cut_out or bool(alpha is not None and sum(alpha.point(lambda v: 255 if v < 250 else 0).histogram()[255:]) > 0.01 * width * height)
        name = re.sub(r"[_-]+", " ", target.stem).strip().capitalize()
        _catalog_picture(project, target, name=name, origin=origin, retired=False, sha256=digest, source=filename, size=target.stat().st_size, mtime_ns=target.stat().st_mtime_ns)
        return {"path": str(target.resolve()), "url": f"/api/v1/show/library/file?path={quote(str(target.resolve()))}",
                "name": name, "cutout": cut, "width": width, "height": height}

    # A plain photo's subject is worked out as soon as it arrives (macOS loads its model
    # the first time, which takes a while), so "Cut out the subject" is usually instant.
    picture_masks: dict[str, Any] = {}
    mask_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="zucker-cutout")

    def _video_layer_item(project, proposal_id):
        from core import show_proposals
        stored = show_proposals.load(project.artifacts_dir/'show_proposals.json')
        item = next((p for p in stored['proposals'] if p['id'] == proposal_id and p['kind'] in ('background','clip')), None)
        if item is None:
            abort(404)
        return stored, item

    @app.get('/api/v1/show/video-layers/<proposal_id>/editor')
    def api_video_layer_editor(proposal_id):
        project = _require_project(state)
        _video_layer_item(project, proposal_id)
        html = (root/'tools/qa/video-layers/index.html').read_text()
        prefix = '/api/v1/show/video-layers/'+proposal_id
        html = html.replace('/sample.json', prefix+'/sample').replace('/media/', prefix+'/media/')
        html = html.replace('INTERACTIVE SAMPLE', 'PROJECT VIDEO LAYERS').replace('Eight-second local sample', 'Two-second interactive preview')
        html = html.replace('Files stay in this browser; nothing is uploaded.', 'Use in scene copies new files into this project. Nothing leaves your computer.')
        html = html.replace('This separate sample does not save project edits or export an MP4.', 'Use in scene saves these layers for the scene preview and final export.')
        html = html.replace('The installed app is unchanged.', 'The first two seconds are shown here; the timeline controls the full effect duration.')
        html = html.replace('<span class="badge">', '<button id="saveLayers" type="button">Use in scene</button><span class="badge">')
        html = html.replace('src="'+prefix+'/media/host.mp4"', 'data-host-src="'+prefix+'/media/host.mp4"')
        html = html.replace('</script>', '</script><script src="/show_video_layers.js?v=2" data-prefix="'+prefix+'"></script>')
        return Response(html, mimetype='text/html')

    layer_jobs={}
    layer_jobs_lock=threading.Lock()
    layer_pool=ThreadPoolExecutor(max_workers=1,thread_name_prefix='video-layer-editor')

    def _layer_job(project,item,*,retry=False):
        import hashlib
        plan=project.artifacts_dir/'show_plan.json'
        source=Path(item['params'].get('clip') or json.loads(plan.read_text()).get('source') or '')
        stamp=[source.stat().st_size,source.stat().st_mtime_ns] if source.is_file() else None
        identity=json.dumps([stamp,str(project.folder),item['id'],item['at'],item['duration'],item['params'].get('clip'),item['params'].get('clip_start'),
                             plan.stat().st_mtime_ns],sort_keys=True)
        key=hashlib.sha256(identity.encode()).hexdigest()
        with layer_jobs_lock:
            if retry and layer_jobs.get(key,{}).get('status')=='failed':layer_jobs.pop(key)
            if key not in layer_jobs:
                job={'status':'preparing','progress':0.,'detail':'Queued for person cutout…'}
                layer_jobs[key]=job
                def progress(value,detail):
                    with layer_jobs_lock:job.update(progress=round(value*100),detail=detail)
                def prepare():
                    from core import show_backgrounds
                    try:
                        result=show_backgrounds.editor_sample(project,item,ffmpeg=str(tool_status().get('ffmpeg_path') or 'ffmpeg'),progress=progress)
                        with layer_jobs_lock:job.update(status='ready',result=result,progress=100)
                    except Exception as exc:
                        app.logger.exception('Video layer editor preparation failed')
                        with layer_jobs_lock:job.update(status='failed',detail=str(exc))
                layer_pool.submit(prepare)
            return layer_jobs[key]

    @app.get('/api/v1/show/video-layers/<proposal_id>/sample')
    def api_video_layer_sample(proposal_id):
        from core import show_backgrounds
        project=_require_project(state);_,item=_video_layer_item(project,proposal_id)
        job=_layer_job(project,item,retry=request.args.get('retry')=='1')
        if job['status']=='failed':return error_response('layer_preview_failed',job['detail'],400)
        if job['status']!='ready':return jsonify({k:v for k,v in job.items() if k!='result'}),202
        sample=job['result']
        return jsonify({**{k:v for k,v in sample.items() if k not in ('host','alpha')},
                        'maskWidth':384,'maskHeight':216,'columns':10,'status':'ready',
                        'backgrounds':json.loads((root/'tools/qa/show-backgrounds/manifest.json').read_text()),
                        'placement':item['params'],'current_video':Path(item['params'].get('picture') or '').suffix.lower() in show_backgrounds.VIDEO_SUFFIXES})

    @app.get('/api/v1/show/video-layers/<proposal_id>/media/<name>')
    def api_video_layer_media(proposal_id, name):
        from core import show_backgrounds
        project = _require_project(state)
        _, item = _video_layer_item(project, proposal_id)
        if name in ('host.mp4', 'alpha.png'):
            job=_layer_job(project,item)
            if job['status']!='ready':return error_response('preparing','The video cutout is still preparing',409)
            path=job['result']['host' if name=='host.mp4' else 'alpha']
        elif name in ('background.mp4', 'current'):
            path = Path(item['params'].get('picture') or '')
            if not path.is_file() or not path.resolve().is_relative_to(project.folder.resolve()):
                abort(404)
        else:
            choices = {p['file'] for p in json.loads((root/'tools/qa/show-backgrounds/manifest.json').read_text())}
            if name not in choices:
                abort(404)
            path = root/'tools/qa/show-backgrounds'/name
        return send_file(path, conditional=True)

    def _layer_library(project):
        from core.show_video_assets import catalog
        pictures=[{**v,'media_kind':'image'} for v in [*_show_library_items(project),*_other_library_items(project)] if not v.get('retired')]
        videos=[v for v in catalog(project).values() if v.get('media_kind','video')=='video']
        return [v for v in pictures+videos if Path(v['path']).is_file()]

    layer_library_choices={}

    @app.get('/api/v1/show/video-layers/<proposal_id>/library')
    def api_layer_library(proposal_id):
        project=_require_project(state);_video_layer_item(project,proposal_id)
        items=_layer_library(project)
        if len(layer_library_choices)>16:layer_library_choices.clear()
        layer_library_choices[(str(project.folder),proposal_id)]={v['path']:v for v in items}
        return jsonify({'items':[{'path':v['path'],'name':v.get('name') or Path(v['path']).stem,'media_kind':v['media_kind']} for v in items]})

    @app.get('/api/v1/show/video-layers/<proposal_id>/library-media')
    def api_layer_library_media(proposal_id):
        project=_require_project(state);_video_layer_item(project,proposal_id)
        choices=layer_library_choices.get((str(project.folder),proposal_id))
        if choices is None:choices={v['path']:v for v in _layer_library(project)}
        item=choices.get(request.args.get('path'))
        if item is None:abort(404)
        return send_file(item['path'],conditional=True)

    @app.post('/api/v1/show/video-layers/<proposal_id>/save')
    @_proposals_locked
    def api_video_layer_save(proposal_id):
        from core import show_backgrounds, show_proposals
        project = _require_project(state)
        stored, item = _video_layer_item(project, proposal_id)
        try:
            settings = json.loads(request.form.get('settings') or '{}')
            style = settings.get('person_style', 'person')
            scale = settings.get('person_scale', 1)
            offset = settings.get('person_offset', [0, 0])
            if style not in ('person', 'silhouette', 'original') or not isinstance(scale, (int, float)) or not math.isfinite(scale) or scale <= 0:
                raise ValueError('Choose a valid person style and size')
            if not isinstance(offset, list) or len(offset) != 2 or not all(isinstance(v,(int,float)) and math.isfinite(v) and -10 <= v <= 10 for v in offset):
                raise ValueError('Choose a valid person position')
            target = None
            upload = request.files.get('file')
            if upload and upload.filename:
                suffix = Path(upload.filename).suffix.lower()
                if suffix not in show_backgrounds.VIDEO_SUFFIXES | {'.png','.jpg','.jpeg','.webp'}:
                    raise ValueError('Choose an MP4, MOV, WEBM or picture background')
                folder = project.folder/'assets'/('show-backgrounds' if suffix in show_backgrounds.VIDEO_SUFFIXES else 'show-library/Backgrounds')
                folder.mkdir(parents=True, exist_ok=True)
                target = folder/('background-'+uuid.uuid4().hex+suffix)
                upload.save(target)
                try:
                    if suffix in show_backgrounds.VIDEO_SUFFIXES:
                        probe = show_backgrounds.VideoBackground(target, 160, 90)
                        try:
                            probe.at(0)
                        finally:
                            probe.capture.release()
                    else:
                        show_backgrounds.cover(target, 160, 90)
                except Exception:
                    target.unlink(missing_ok=True)
                    raise ValueError('This background cannot be decoded')
            elif settings.get('library_path'):
                raw=str(settings['library_path'])
                chosen=next((v for v in _layer_library(project) if v['path']==raw),None)
                if chosen is None:raise ValueError('Choose an available library background')
                target=Path(raw) if chosen['media_kind']=='video' else Path(_bring_into_project(project,raw)['path'])
            elif settings.get('preset'):
                choices = {p['file'] for p in json.loads((root/'tools/qa/show-backgrounds/manifest.json').read_text())}
                if settings['preset'] not in choices:
                    raise ValueError('Choose a supplied background')
                folder = project.folder/'assets/show-library/Backgrounds'
                folder.mkdir(parents=True, exist_ok=True)
                target = folder/settings['preset']
                if not target.exists():
                    shutil.copy2(root/'tools/qa/show-backgrounds'/settings['preset'], target)
            elif not Path(item['params'].get('picture') or '').is_file() and style != 'original':
                raise ValueError('Choose a background photo or video')
            if target:
                item['params']['picture'] = str(target)
            adjustments={k:float(settings.get(k,d)) for k,d in [('brightness',1),('saturation',1),('hue',0)]}
            if any(not math.isfinite(v) or not (-180<=v<=180 if k=='hue' else 0<=v<=3) for k,v in adjustments.items()):raise ValueError('Choose valid colour and light settings')
            item['params'].update(person_style='person' if style == 'original' else style, person_scale=scale, person_offset=offset)
            item['params'].update(adjustments)
            if item['kind']=='clip':
                item['params']['matte']='none' if style=='original' else item['params'].get('matte') if item['params'].get('matte') in ('green','green-light','black') else 'person'
                from core.show_video_assets import remember
                remember(project,item)
            item['status'] = 'discarded' if style == 'original' and item['kind']=='background' else 'proposed'
            item['needs'] = show_proposals.check(item)
            show_proposals.save(project.artifacts_dir/'show_proposals.json', stored['proposals'], **{k:v for k,v in stored.items() if k not in ('proposals','version')})
            _effect_changed(project, proposal_id)
            return jsonify(item)
        except (OSError, ValueError, TypeError) as exc:
            return error_response('bad_request', str(exc), 400)

    @app.post("/api/v1/show/library/pictures")
    def api_show_library_add_picture() -> Response:
        """A picture dropped from the computer: kept in this project's library as it is."""
        from PIL import Image, UnidentifiedImageError
        project = _require_project(state)
        storage = request.files.get("file")
        if not storage or not storage.filename:
            return error_response("bad_request", "Drop a picture file", 400)
        if Path(storage.filename).suffix.lower() not in SHOW_PICTURE_SUFFIXES:
            return error_response("bad_request", "Pictures can be PNG, WEBP or JPEG", 400)
        payload = storage.read()
        if len(payload) > 80 * 1024 * 1024:
            return error_response("bad_request", "That picture is larger than 80 MB", 400)
        try:
            with Image.open(io.BytesIO(payload)) as image:
                image.verify()
        except (UnidentifiedImageError, OSError, SyntaxError):
            return error_response("bad_request", f"{storage.filename} is not a picture this app can read", 400)
        kept = _keep_picture(project, payload, storage.filename, origin="Your picture")
        if not kept["cutout"]:
            from core import show_characters
            mask = show_characters.green_screen_mask(kept["path"])
            if mask is None:
                mask = show_characters.plain_screen_mask(kept["path"])     # blue, another strong colour, black
            if mask is not None:
                original = kept["path"]
                with Image.open(original).convert("RGBA") as picture:
                    import numpy as np
                    picture.putalpha(Image.fromarray((mask * 255).astype(np.uint8)))
                    output = io.BytesIO(); picture.save(output, "PNG")
                kept = _keep_picture(project, output.getvalue(), f"{Path(original).stem} transparent.png", origin="Your picture · background removed", cut_out=True)
                kept["original"] = original
        if not kept["cutout"] and kept["path"] not in picture_masks:
            from core import show_characters
            picture_masks[kept["path"]] = mask_pool.submit(show_characters.auto_mask, kept["path"])
        return jsonify(kept)

    @app.post("/api/v1/show/library/pictures/edited-copy")
    def api_show_picture_edited_copy():
        from PIL import Image
        from core.show_geometry import validate_crop
        project=_require_project(state);body=request.get_json(silent=True) or {}
        raw=str(Path(str(body.get('path') or '')).resolve())
        if raw not in {item['path'] for item in _show_library_items(project)}:
            return error_response('bad_request','Choose a picture from this project library',400)
        try:
            crop=validate_crop(body.get('crop',[0,0,0,0]));rotation=float(body.get('rotate',0))
            if not math.isfinite(rotation):raise ValueError('Choose a finite rotation')
            with Image.open(raw) as source:image=source.convert('RGBA')
            w,h=image.size;l,t,r,b=crop
            image=image.crop((round(l*w),round(t*h),round((1-r)*w),round((1-b)*h)))
            sx,sy=float(body.get('stretch_x',1)),float(body.get('stretch',1))
            opacity=float(body.get('opacity',1))
            if not all(math.isfinite(v) for v in (sx,sy,opacity)) or not .1<=sx<=10 or not .1<=sy<=10 or not 0<=opacity<=1:
                raise ValueError('Choose valid shape and opacity settings')
            target=(max(1,round(image.width*sx)),max(1,round(image.height*sy)))
            factor=min(1.,4096/max(target));target=tuple(max(1,round(v*factor)) for v in target)
            image=image.resize(target,Image.Resampling.LANCZOS)
            if body.get('flip'):image=image.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
            image.putalpha(image.getchannel('A').point(lambda a:round(a*opacity)))
            image=image.rotate(-rotation,resample=Image.Resampling.BICUBIC,expand=True)
            out=io.BytesIO();image.save(out,format='PNG')
            return jsonify(_keep_picture(project,out.getvalue(),Path(raw).stem+'-edited.png',origin='Your edited picture',cut_out=True)),201
        except (ValueError,TypeError,OSError) as exc:return error_response('bad_request',str(exc),400)

    @app.post("/api/v1/show/library/pictures/cutout")
    def api_show_library_cutout() -> Response:
        """The subject of one of the person's photos, cut out with the Mac's own subject
        lifting (GrabCut where it is missing), kept beside the photo in the library."""
        from core import show_characters
        project = _require_project(state)
        raw = str((request.get_json(silent=True) or {}).get("path") or "")
        if raw not in {item["path"] for item in _show_library_items(project)}:
            return error_response("not_found", "Not in this library", 404)
        waiting = picture_masks.pop(raw, None)
        mask, method = waiting.result() if waiting is not None else show_characters.auto_mask(raw)
        try:
            if (request.get_json(silent=True) or {}).get("keep_canvas"):
                from PIL import Image
                import numpy as np
                picture = Image.open(raw).convert("RGBA")
                original_alpha = np.asarray(picture)[..., 3] / 255.
                picture.putalpha(Image.fromarray((np.minimum(mask, original_alpha) * 255).astype(np.uint8)))
            else:
                picture, _box = show_characters.cutout(raw, mask)
        except ValueError as exc:
            return error_response("cutout_failed", str(exc), 422)
        buffer = io.BytesIO()
        picture.save(buffer, "PNG")
        kept = _keep_picture(project, buffer.getvalue(), f"{Path(raw).stem} cut out.png",
                             origin="Your picture · cut out" + (" by macOS" if method == "macos-vision" else ""), cut_out=True)
        return jsonify({**kept, "method": method})

    @app.post("/api/v1/show/library/visibility")
    def api_show_library_visibility() -> Response:
        """Hide a picture from this project's library, or show it again."""
        project = _require_project(state)
        body = request.get_json(silent=True) or {}
        raw = str(body.get("path") or "")
        if raw not in {item["path"] for item in _show_library_items(project)}:
            return error_response("not_found", "Not in this library", 404)
        hidden = bool(body.get("retired", True))
        _catalog_picture(project, Path(raw), retired=hidden, removed=hidden)
        return jsonify({"path": raw, "retired": hidden})

    @app.get("/api/v1/show/library/file")
    def api_show_library_file() -> Response:
        project = _require_project(state)
        raw = str(Path(str(request.args.get("path") or "")).resolve())
        if (str(project.folder), raw) not in listed_paths:
            known = {item["path"] for item in _show_library_items(project)}
            if raw not in known and raw not in {item["path"] for item in _other_library_items(project)}:
                return error_response("not_found", "Not in the library", 404)
        if not Path(raw).is_file():
            return error_response("not_found", "That picture is no longer there", 404)
        return send_file(raw)

    @app.get("/api/v1/show/scenes/decisions")
    def api_show_scene_decisions() -> Response:
        from core import show_scenes
        project = _require_project(state)
        response = jsonify(show_scenes.decisions(show_scenes.load(_scene_files(project))))
        response.headers["Content-Disposition"] = "attachment; filename=show-storyboard.json"
        return response

    def _with_shown(project: Project, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Copies of the effects with params.shown = [x, y, width]: where the render draws each
        picture, so the live view puts it in the same place (not saved)."""
        from PIL import Image
        from core.gags import placement
        try:
            shots = json.loads((project.artifacts_dir / "show_plan.json").read_text(encoding="utf-8")).get("shots") or []
        except (OSError, ValueError):
            shots = []
        face = "right" if sum((shot.get("focus") or [0.5])[0] for shot in shots) / max(1, len(shots)) >= 0.5 else "left"
        out = []
        from core.media_names import clip_name, coded
        labels = {"clip": "Clip", "jingle": "Audio", "background": "Background", "steam": "Texture"}
        library_names = None
        for item in items:
            params = item.get("params") or {}
            if item.get("kind") in labels and (not params.get("name") or coded(str(params.get("name")))):
                # The timeline shows what each clip is (its title, the file it came from, its words),
                # not "Video clip" on every row.
                if library_names is None:
                    try:
                        from core import show_video_assets           # read only: the names given at import
                        library_names = {str(record.get("path")): record.get("name") for record in show_video_assets.catalog(project).values()
                                         if record.get("name") and not coded(str(record.get("name")))}
                    except Exception:
                        library_names = {}
                media = str(params.get("clip") or params.get("source") or params.get("path") or "")
                name = library_names.get(media) or clip_name(params, kind_label=labels[item["kind"]])
                if name == labels[item["kind"]]:
                    at = float(item.get("at") or 0)
                    name = f"{name} at {int(at // 60)}:{int(at % 60):02d}"
                params = {**params, "name": name}
                item = {**item, "params": params}
            if item.get("kind") in ("drawing", "word") and params.get("picture"):
                try:
                    with Image.open(params["picture"]) as picture:
                        size = picture.size
                    item = {**item, "params": {**params, "shown": list(placement(params, size, face))}}
                except (OSError, ValueError):
                    pass
            out.append(item)
        return out

    def _link_named_photos(project: Project, proposals: list[dict[str, Any]]) -> bool:
        """A library picture the director named ("photo") gets its file linked, once, like a
        picture you chose: the live view then shows it where the render puts it, and it can be
        moved, resized or replaced. Only an exact name is linked (never a look-alike)."""
        from core.gag_library import named_picture
        changed = False
        for item in proposals:
            params = item["params"]
            if item["kind"] != "drawing" or params.get("kind") != "photo" or params.get("picture") or item["status"] == "discarded":
                continue
            found = named_picture(str(params.get("query") or ""))
            if found is None:
                continue
            try:
                chosen = _bring_into_project(project, str(found.resolve()))
                path, sha = chosen["path"], chosen.get("sha256") or ""
            except (KeyError, OSError):
                path, sha = str(found.resolve()), ""
            params.update(picture=path, picture_sha256=sha, image_engine=f"Your library · {found.stem}")
            changed = True
        return changed

    @app.get("/api/v1/show/review")
    def api_show_review() -> Response:
        from core import show_proposals
        project = _require_project(state)
        proposals_path, plan_path = _show_review_files(project)
        if not proposals_path.is_file() or not plan_path.is_file():
            return error_response("not_ready", "No Show review has been prepared for this project", 404)
        try:
            state.wizard.adopt_show_review(project)
        except RuntimeError as exc:
            LOGGER.info("Show review not adopted: %s", exc)
        with show_proposals.LOCK:
            stored = show_proposals.load(proposals_path)
            if _link_named_photos(project, stored["proposals"]):
                show_proposals.save(proposals_path, stored["proposals"], **{key: value for key, value in stored.items() if key not in ("proposals", "version")})
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
        for item in stored["proposals"]:
            item["needs"] = show_proposals.check(item)
        stored = {**stored, "proposals": _with_shown(project, stored["proposals"])}
        return jsonify({**stored, "plan": {"edited_duration": plan["edited_duration"], "cuts": plan["cuts"], "source": plan["source"],
                                           "framing": plan.get("framing"), "language": plan.get("language")}})

    @app.patch("/api/v1/show/review/<proposal_id>")
    @_proposals_locked
    def api_show_review_update(proposal_id: str) -> Response:
        from core import show_proposals
        project = _require_project(state)
        proposals_path, _ = _show_review_files(project)
        body = request.get_json(silent=True) or {}
        stored = show_proposals.load(proposals_path)
        allowed = {"status", "at", "duration", "start", "source", "source_start", "zoom", "focus", "still_time", "zoom_sec", "region", "action", "clip_audio", "audio_mode",
                   "amount", "offset", "voice", "hold", "subject", "text", "style", "position", "size", "effect", "warp", "point", "anchor", "scale",
                   "density", "strength", "rise", "colour", "texture", "font", "bold", "italic",
                   "entrance", "prompt", "picture", "selected_text", "image_center", "intensity", "speed", "follow_anchor", "follow_template", "follow_seconds", "follow_place", "person_scale", "person_offset", "brightness", "saturation", "hue", "crop", "pan", "stretch", "stretch_x", "rotate"}
        changes = {key: value for key, value in body.items() if key in allowed}
        # All storyboard tools share the edited clock. Reject impossible placements
        # instead of silently accepting an image beyond its owning scene.
        try:
            current = next(p for p in stored["proposals"] if p["id"] == proposal_id)
            if 'start' in changes and (current['kind']!='jingle' or not math.isfinite(float(changes['start'])) or float(changes['start'])<0):raise ValueError('Choose a valid audio source position')
            if 'crop' in changes:
                from core.show_geometry import validate_crop
                changes['crop']=validate_crop(changes['crop'])
            if 'pan' in changes:
                v=changes['pan']
                if not isinstance(v,list) or len(v)!=2 or not all(math.isfinite(float(x)) and -2<=float(x)<=2 for x in v):raise ValueError('Choose a valid image pan')
            if 'rotate' in changes and (not math.isfinite(float(changes['rotate'])) or not -180<=float(changes['rotate'])<=180):raise ValueError('Choose a valid rotation')
            for name in ('stretch','stretch_x'):
                if name in changes and (not math.isfinite(float(changes[name])) or not .1<=float(changes[name])<=10):raise ValueError('Choose a valid image stretch')
            if 'follow_template' in changes:
                path=Path(str(changes['follow_template']))
                if not path.is_file() or not path.resolve().is_relative_to((project.folder/'assets/tracking').resolve()):raise ValueError('Choose a saved tracking template from this project')
            if 'follow_seconds' in changes and changes['follow_seconds'] is not None:
                value=float(changes['follow_seconds'])
                if not math.isfinite(value) or value<0:raise ValueError('Choose a release point after this effect starts')
                changes['follow_seconds']=value
            if 'follow_anchor' in changes:
                from core.show_follow import validate_anchor
                changes['follow_anchor']=validate_anchor(changes['follow_anchor'])
            for field,lo,hi in [('brightness',0.,3.),('saturation',0.,3.),('hue',-180.,180.),('person_scale',.0001,float('inf'))]:
                if field in changes and (not math.isfinite(float(changes[field])) or not lo<=float(changes[field])<=hi):raise ValueError('Choose a valid '+field)
            if 'person_offset' in changes:
                v=changes['person_offset']
                if not isinstance(v,list) or len(v)!=2 or not all(math.isfinite(float(x)) and -10<=float(x)<=10 for x in v):raise ValueError('Choose a valid video-layer position')
            if 'intensity' in changes:
                intensity=float(changes['intensity'])
                if not math.isfinite(intensity) or not 0 <= intensity <= 3:raise ValueError('Choose a movement strength between zero and three')
                changes['intensity']=intensity
            if "at" in changes or "duration" in changes:
                at = float(changes.get("at", current["at"]))
                duration = float(changes.get("duration", current["duration"]))
                if not math.isfinite(at + duration) or at < 0 or duration < 0 or (duration == 0 and current["kind"] != "character"):
                    raise ValueError("Choose a positive duration and a finite start time")
                scene_path = _scene_files(project)
                if scene_path.is_file():
                    from core import show_scenes
                    owner = next((s for s in show_scenes.load(scene_path)["scenes"] if proposal_id in s["effects"]), None)
                    if owner and (at < owner["start"] - .001 or at + duration > owner["end"] + .001):
                        raise ValueError("Place this effect within its scene: select words in What you say or drag its timeline bar")
            if "image_center" in changes and changes["image_center"] is not None:
                point = changes["image_center"]
                if not isinstance(point, list) or len(point) != 2 or not all(isinstance(n, (int, float)) and math.isfinite(n) and -1 <= n <= 2 for n in point):
                    raise ValueError("Choose a valid picture position")
            for key, (lo, hi) in {"density": (5, 120), "strength": (0.05, 0.9), "rise": (0.3, 3.0)}.items():
                if key in changes and not (isinstance(changes[key], (int, float)) and not isinstance(changes[key], bool) and lo <= changes[key] <= hi):
                    raise ValueError(f"Choose a steam {key} between {lo} and {hi}")
            if "texture" in changes:
                from core.show_textures import PRESETS
                if not isinstance(changes["texture"], str) or changes["texture"] not in PRESETS:
                    raise ValueError("Choose one of the texture presets")
            if "colour" in changes and not (changes["colour"] in ("rainbow", "white") or (isinstance(changes["colour"], str) and re.fullmatch(r"#[0-9a-fA-F]{6}", changes["colour"]))):
                raise ValueError("Choose rainbow, white or one colour for the steam")
            from core.gag_stickers import WORD_FONTS
            if "font" in changes and changes["font"] not in WORD_FONTS:
                raise ValueError("Choose one of the typefaces")
            if any(key in changes and not isinstance(changes[key], bool) for key in ("bold", "italic")):
                raise ValueError("Bold and italic are on or off")
            if "audio_mode" in changes and changes["audio_mode"] not in ("own","mix","mute"):
                raise ValueError("Choose mixed, own sound or mute")
            if "speed" in changes:
                speed = changes["speed"]
                if current["kind"] != "clip" or not (isinstance(speed, (int, float)) and not isinstance(speed, bool) and 0.1 <= speed <= 2.0):
                    raise ValueError("Choose a speed between 10 % and 200 % for a video clip")
                # The same seconds of the clip, faster or slower: its bar gets shorter or longer.
                old_speed = float(current["params"].get("speed") or 1.0)
                if "duration" not in changes and current["duration"] > 0:
                    changes["duration"] = round(current["duration"] * old_speed / float(speed), 3)
                    scene_path = _scene_files(project)
                    if scene_path.is_file():
                        from core import show_scenes
                        owner = next((s for s in show_scenes.load(scene_path)["scenes"] if proposal_id in s["effects"]), None)
                        if owner:
                            changes["duration"] = round(min(changes["duration"], owner["end"] - float(changes.get("at", current["at"]))), 3)
            if "action" in changes and current["kind"] in ("drawing", "word"):
                from core.show_scenes import ACTIONS
                if changes["action"] not in ACTIONS or changes["action"] in ("talk", "look", "path"):
                    raise ValueError("Choose one of the movements")
            if "clip_audio" in changes and not isinstance(changes["clip_audio"], bool):
                raise ValueError("Choose whether the clip plays its own sound")
            if "selected_text" in changes and (not isinstance(changes["selected_text"], str) or len(changes["selected_text"]) > 400):
                raise ValueError("Select up to 400 characters of the transcript")
        except StopIteration:
            return error_response("not_found", "That effect is not in this review", 404)
        except (ValueError, TypeError) as exc:
            return error_response("bad_request", str(exc), 400)
        if changes.get("picture") and changes["picture"] not in {item["path"] for item in _show_library_items(project)}:
            return error_response("bad_request", "Choose one of the pictures in your library", 400)
        if "prompt" in changes and (not isinstance(changes["prompt"], str) or len(changes["prompt"]) > 600):
            return error_response("bad_request", "A drawing's prompt is a text of up to 600 characters", 400)
        from core.show_inserts import ENTRANCES
        if "entrance" in changes and changes["entrance"] not in ENTRANCES:
            return error_response("bad_request", "A character enters with a cut, a push-in or a bounce", 400)
        try:
            if current['kind']=='clip' and ('duration' in changes or 'at' in changes):
                maximum=float(current['params']['clip_length'])-float(current['params'].get('clip_start') or 0)
                maximum/=float(changes.get('speed',current['params'].get('speed') or 1.))       # slow motion makes the same footage last longer
                if not current['params'].get('texture_footage') and float(changes.get('duration',current['duration']))>maximum+.001:raise ValueError('This extends past the downloaded clip; reopen Clip settings to choose more source footage')
            item = show_proposals.update(stored["proposals"], proposal_id, **changes)
        except KeyError:
            return error_response("not_found", "That effect is not in this review", 404)
        except (ValueError, TypeError) as exc:
            return error_response("bad_request", str(exc), 400)
        show_proposals.save(proposals_path, stored["proposals"], **{key: value for key, value in stored.items() if key not in ("proposals", "version")})
        if item['kind']=='clip':
            from core.show_video_assets import remember
            remember(project,item)
        _effect_changed(project, proposal_id)
        return jsonify(_with_shown(project, [item])[0])

    @app.post("/api/v1/show/review/<proposal_id>/piece")
    @_proposals_locked
    def api_show_review_piece(proposal_id: str) -> Response:
        """Another piece of an effect on the same timeline row: pasted at the playhead, or the
        second part of a split (the first part is shortened by the editor)."""
        from core import show_proposals, show_scenes
        project = _require_project(state)
        proposals_path, _ = _show_review_files(project)
        body = request.get_json(silent=True) or {}
        stored = show_proposals.load(proposals_path)
        source = next((item for item in stored["proposals"] if item["id"] == proposal_id), None)
        if source is None:
            return error_response("not_found", "That effect is not in this review", 404)
        try:
            at, duration = float(body.get("at")), float(body.get("duration"))
            offset = None if body.get("offset") is None else float(body["offset"])
            if not math.isfinite(at + duration + (offset or 0)) or at < 0 or duration < 0 or (duration == 0 and source["kind"] != "character"):
                raise ValueError("Choose a positive duration and a finite start time")
            document = show_scenes.load(_scene_files(project)) if _scene_files(project).is_file() else None
            owner = next((scene for scene in (document or {}).get("scenes") or [] if scene["start"] <= at < scene["end"]), None)
            if document and (owner is None or at + duration > owner["end"] + .001):
                raise ValueError("The piece must fit in the scene at the playhead: shorten it or move the playhead")
            made = show_proposals.piece(source, at, duration, offset=offset)
        except (TypeError, ValueError) as exc:
            return error_response("bad_request", str(exc), 400)
        show_proposals.save(proposals_path, sorted([*stored["proposals"], made], key=lambda entry: entry["at"]),
                            **{key: value for key, value in stored.items() if key not in ("proposals", "version")})
        if document:
            show_scenes.attach(document, made)
            show_scenes.save(_scene_files(project), document)
            _effect_changed(project, made["id"])
        return jsonify(made), 201

    @app.get("/api/v1/show/drawing-prompt")
    def api_show_drawing_prompt() -> Response:
        """The words the painter gets for a drawing, to read and change before it is painted."""
        from core import gag_paint
        style = str(request.args.get("style") or "crayon")
        style = style if style in gag_paint.STYLES else "crayon"
        subject = str(request.args.get("subject") or "").strip()[:80] or "something"
        return jsonify({"prompt": gag_paint.prompt_for(subject, style), "style": style,
                        "styles": {key: value.label for key, value in gag_paint.STYLES.items()}})

    @app.post("/api/v1/show/review/add")
    @_proposals_locked
    def api_show_review_add() -> Response:
        """An effect the person adds: rainbow steam, a talking character, a close-up, formulas or a word."""
        from core import show_proposals
        project = _require_project(state)
        proposals_path, plan_path = _show_review_files(project)
        if not proposals_path.is_file():
            return error_response("not_ready", "No Show review has been prepared for this project", 404)
        body = request.get_json(silent=True) or {}
        kind = str(body.get("kind") or "")
        stored = show_proposals.load(proposals_path)
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
        at = max(0.0, min(float(plan["edited_duration"]) - 0.5, float(body.get("at") or 0)))
        voices = [{"source": item["path"], "start": line["start"], "length": round(line["end"] - line["start"], 2), "text": line["text"]}
                  for item in stored.get("resources") or [] for line in item.get("speech") or []]
        source = str(body.get("source") or "")
        if kind in {"character", "cutaway"} and _show_allowed_source(project, source) is None:
            return error_response("bad_request", "Choose one of this Show's videos or photos", 400)
        if kind in ("steam", "texture"):
            from core.show_textures import PRESETS
            texture = str(body.get("texture") or "rainbow")
            if texture not in PRESETS:
                return error_response("bad_request", "Choose one of the texture presets", 400)
            # Over the cup Show Studio marked at this moment, if any; otherwise a starting point to click on the mug.
            from core.show_bridge import studio_cup_at
            cup = studio_cup_at(project.folder, plan, at)
            item = show_proposals.proposal(kind, at, float(body.get("duration") or 4.0),
                                           reason="Added by you" + (" · over the cup marked in Show Studio" if cup else ""),
                                           point=list(cup) if cup else [0.35, 0.75], anchor=None, scale=1.0,
                                           **({"texture": texture, "subject": PRESETS[texture]} if kind == "texture" else {}))
        elif kind == "character":
            item = show_proposals.proposal("character", at, 0.0, reason="Added by you", source=source, still_time=float(body.get("still_time") or 0),
                                           zoom=1.25, focus=[0.5, 0.5], zoom_sec=1.2, region=None, action="mouth", amount=0.02,
                                           offset=[0.0, 0.0], voice=None, voices=voices, hold=2.0)
        elif kind == "cutaway":
            item = show_proposals.proposal("cutaway", at, float(body.get("duration") or 2.0), reason="Added by you", source=source,
                                           source_start=float(body.get("source_start") or 0), zoom=1.0, focus=[0.5, 0.5], thumb=None, alternatives=[])
        elif kind == "math":
            item = show_proposals.proposal("math", at, float(body.get("duration") or 4.0), reason="Added by you", kind="math")
        elif kind == "drawing":
            from core import gag_paint
            subject = str(body.get("subject") or body.get("text") or "").strip()[:80]
            if not subject:
                return error_response("bad_request", "Say what is drawn", 400)
            style = str(body.get("style") or "crayon") if str(body.get("style") or "crayon") in gag_paint.STYLES else "crayon"
            item = show_proposals.proposal("drawing", at, float(body.get("duration") or 3.0), reason="Added by you", kind="drawing",
                                           subject=subject, style=style,
                                           prompt=(gag_paint.prompt_for(subject, style) + "\nAdditional direction: " + str(body["direction"]).strip()[:2000]) if str(body.get("direction") or "").strip() else "",
                                           selected_text=str(body.get("selected_text") or "")[:400], says="", text="", query="",
                                           position="left", size=0.25, effect="pop")
        elif kind == "warp":
            warp = str(body.get("warp") or "wave")
            if warp not in ("stretch", "swirl", "wave"):
                return error_response("bad_request", "Choose stretch, swirl or wave", 400)
            item = show_proposals.proposal("warp", at, float(body.get("duration") or 2.0), reason="Added by you", warp=warp, strength=0.8)
        elif kind == "word":
            item = show_proposals.proposal("word", at, float(body.get("duration") or 2.0), reason="Added by you", kind="word",
                                           text=str(body.get("text") or "WOW")[:40], position="left", size=0.3, effect="pop")
        elif kind == "background":
            # You stay in front; a picture of the place you name goes behind you. Its picture is
            # chosen from the library next (or given here).
            picture = ""
            if body.get("picture"):
                try:
                    picture = _bring_into_project(project, str(body["picture"]))["path"]
                except (KeyError, OSError):
                    return error_response("bad_request", "Choose one of the pictures in your library", 400)
            item = show_proposals.proposal("background", at, float(body.get("duration") or 4.0), reason="Added by you",
                                           subject=str(body.get("subject") or "")[:120], picture=picture,
                                           selected_text=str(body.get("selected_text") or "")[:400])
        else:
            return error_response("bad_request", "Unknown effect", 400)
        item["needs"] = show_proposals.check(item)
        items = sorted([*stored["proposals"], item], key=lambda entry: entry["at"])
        show_proposals.save(proposals_path, items, **{key: value for key, value in stored.items() if key not in ("proposals", "version")})
        scenes_path = project.artifacts_dir / "show_scenes.json"
        if scenes_path.is_file():
            from core import show_scenes
            document = show_scenes.load(scenes_path)
            show_scenes.attach(document, item)
            show_scenes.save(scenes_path, document)
            _effect_changed(project, item["id"])
        return jsonify(item), 201

    @app.post("/api/v1/show/review/<proposal_id>/preview")
    def api_show_review_preview(proposal_id: str) -> Response:
        from core.show import preview_proposal
        project = _require_project(state)
        try:
            path = preview_proposal(project, proposal_id)
        except StopIteration:
            return error_response("not_found", "That effect is not in this review", 404)
        except Exception as exc:  # shown in the review card; the review itself stays usable
            LOGGER.exception("Show preview failed")
            return error_response("preview_failed", str(exc), 500)
        return jsonify({"url": f"/api/v1/show/media?path={quote(str(path))}"})

    @app.post("/api/v1/show/review/render")
    def api_show_review_render() -> Response:
        project = _require_project(state)
        composing = state.composition.status(project)
        if composing and composing.get("status") in {"running", "cancelling"}:
            return error_response("wizard_busy", "The final video is still being put together; wait for it to finish", 409)
        state.composition.reset()       # the last final video is not this render's result
        scene_stop.set()                # the final render needs the computer, not previews
        with scene_lock:
            for lane in scene_lanes.values():
                lane["queue"].clear()
        try:
            job = state.wizard.render_show_review(project)
            resume_path=project.artifacts_dir/'show_resume.json'
            if resume_path.is_file():
                from core.project import atomic_write_json
                try:resume=json.loads(resume_path.read_text())
                except (OSError,ValueError):resume={}
                atomic_write_json(resume_path,{**resume,'reopen_review':False})
        except RuntimeError as exc:
            return error_response("wizard_busy", str(exc), 409)
        return jsonify(serialize_wizard_job(job)), 202

    @app.get("/api/v1/show/media")
    def api_show_media() -> Response:
        project = _require_project(state)
        path = Path(str(request.args.get("path") or "")).resolve()
        roots = [project.cache_dir.resolve(), (project.folder / "gags").resolve()]
        if not path.is_file() or not any(root == path.parent or root in path.parents for root in roots):
            return error_response("not_found", "Not a Show review file", 404)
        return send_file_with_range(str(path))

    @app.get("/api/v1/show/still")
    def api_show_still() -> Response:
        import hashlib
        project = _require_project(state)
        source = _show_allowed_source(project, str(request.args.get("source") or ""))
        if source is None:
            return error_response("not_found", "Not a video of this Show", 404)
        photo = source.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp", ".heic"}
        at = 0.0 if photo else max(0.0, float(request.args.get("t") or 0))
        folder = project.cache_dir / "show_stills"
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / f"{hashlib.sha1(f'{source}|{at:.2f}'.encode()).hexdigest()[:16]}.jpg"
        if not target.is_file():
            ffmpeg = str(tool_status().get("ffmpeg_path") or "ffmpeg")
            command = [ffmpeg, "-v", "error", "-y", "-nostdin", *([] if photo else ["-ss", f"{at:.3f}"]), "-i", str(source),
                       "-frames:v", "1", "-vf", "scale=1280:-2", str(target)]
            if subprocess.run(command, capture_output=True, check=False).returncode != 0 or not target.is_file():
                return error_response("still_failed", "No picture at that moment", 422)
        return send_file(str(target), mimetype="image/jpeg")

    @app.get("/api/v1/show/frame")
    def api_show_frame() -> Response:
        """The host's picture at an edited moment, for placing things on it."""
        import hashlib
        project = _require_project(state)
        _, plan_path = _show_review_files(project)
        if not plan_path.is_file():
            return error_response("not_found", "No Show plan", 404)
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
        at = max(0.0, float(request.args.get("t") or 0))
        fps = int(plan.get("fps") or 30)
        offset, source_time = 0.0, None
        for shot in plan["shots"]:
            length = (shot["end_frame"] - shot["start_frame"]) / fps
            if at < offset + length:
                source_time = shot["start_frame"] / fps + (at - offset)
                break
            offset += length
        if source_time is None:
            return error_response("not_found", "After the end of the show", 404)
        folder = project.cache_dir / "show_stills"
        folder.mkdir(parents=True, exist_ok=True)
        key = f"{plan['source']}|{source_time:.2f}"
        target = folder / f"main-{hashlib.sha1(key.encode()).hexdigest()[:16]}.jpg"
        if not target.is_file():
            ffmpeg = str(tool_status().get("ffmpeg_path") or "ffmpeg")
            subprocess.run([ffmpeg, "-v", "error", "-y", "-nostdin", "-ss", f"{source_time:.3f}", "-i", str(plan["source"]), "-frames:v", "1",
                            "-vf", "scale=1280:-2", str(target)], capture_output=True, check=False)
        if not target.is_file():
            return error_response("still_failed", "No picture at that moment", 422)
        return send_file(str(target), mimetype="image/jpeg")

    @app.get("/api/v1/gags/status")
    def api_gags_status() -> Response:
        from core.gag_director import claude_status
        from core.gag_paint import download_status
        return jsonify({"claude": claude_status(), "painter": download_status()})

    @app.post("/api/v1/gags/painter/download")
    def api_gags_painter_download() -> Response:
        from core.gag_paint import start_download
        return jsonify({"painter": start_download()}), 202

    @app.post("/api/v1/gags/claude/sign-in")
    def api_gags_claude_sign_in() -> Response:
        from core.gag_director import DirectorError, open_sign_in
        try:
            open_sign_in()
        except (DirectorError, OSError, subprocess.SubprocessError) as exc:
            return error_response("claude_sign_in_failed", str(exc), 409)
        return jsonify({"opened": True})

    @app.post("/api/v1/gags/library/open")
    def api_gags_library_open() -> Response:
        from core.gag_library import reveal
        return jsonify({"path": str(reveal())})

    @app.get("/api/v1/wizard/overlays")
    def api_wizard_overlays() -> Response:
        wizard = (state.project.data.get("settings", {}).get("wizard", {}) if state.project else {})
        if wizard.get("reel_text_overlays") or wizard.get("reel_image_overlays") or wizard.get("reel_video_overlays"):
            return jsonify({"texts": wizard.get("reel_text_overlays") or [], "images": wizard.get("reel_image_overlays") or [], "videos": wizard.get("reel_video_overlays") or [], "source": "project"})
        path = app_home() / "reel_overlays.json"
        try:
            return jsonify({**json.loads(path.read_text(encoding="utf-8")), "source": "last"})
        except (OSError, ValueError, TypeError):
            return jsonify({"texts": [], "images": [], "videos": [], "source": "none"})

    @app.get("/api/v1/wizard/master-preview")
    def api_wizard_master_preview() -> Response:
        status = state.wizard.status()
        project_path = status.get("project_path") or ((status.get("result") or {}).get("project_path"))
        project = state.project
        if not project and project_path:
            project = load_project(project_path)
        requested = Path(str(request.args.get("path") or "")).expanduser().resolve()
        if requested.exists() and requested.is_file():
            if requested.suffix.lower() in {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg"}:
                return send_file_with_range(str(requested))
            try:
                if any(stream.get("codec_type") == "audio" for stream in ffprobe(str(requested)).get("streams") or []):
                    return send_file_with_range(str(requested))
            except Exception:
                pass
        if not project or not project.data.get("inputs", {}).get("master"):
            return error_response("not_found", "Master media is not registered", 404)
        master_path = project.data["inputs"]["master"]["path"]
        return send_file_with_range(master_path)

    @app.get("/api/v1/wizard/spherical-preview")
    def api_wizard_spherical_preview() -> Response:
        """Render the exact 360 preview projection used by review/export."""
        project = _require_project(state)
        requested = Path(str(request.args.get("source") or "")).expanduser().resolve()
        allowed = set()
        for record in project.data.get("inputs", {}).get("videos", []):
            allowed.update({Path(str(record.get("path") or "")).resolve(), Path(record_media_path(record)).resolve()})
        if requested not in allowed or not requested.is_file():
            return error_response("not_found", "360 source is not registered in this project", 404)
        shot_type = str(request.args.get("shot") or "").strip()
        try:
            yaw = float(request.args.get("yaw", 0.0))
            # Use the same canonical pitch as export/review. The former ±89°
            # preview-only clamp allowed a saved pose to look correct in the
            # editor and shift to a different performer in the final MP4.
            pitch = effective_pitch(float(request.args.get("pitch", 0.0)), shot_type)
            projection_preset = normalize_projection_preset(request.args.get("projection_preset"), shot_type)
            roll = effective_roll(float(request.args.get("roll", 0.0)), shot_type)
            projection_control = effective_projection_control(request.args.get("projection_control"))
            h_fov = max(30.0, min(MAX_SPHERICAL_FOV, float(request.args.get("fov", 95.0))))
            time_sec = max(0.0, float(request.args.get("time_sec", 30.0)))
        except (TypeError, ValueError):
            return error_response("bad_request", "Invalid spherical preview parameters", 400)
        try:
            duration = _media_duration(requested)  # audio can extend beyond the last video frame
            if duration > 0.0:
                time_sec = min(time_sec, max(0.0, duration - 0.05))
        except Exception:
            pass
        view = view_parameters(
            yaw, pitch, h_fov, 16.0 / 9.0, shot_type,
            projection_preset=projection_preset,
            roll=roll,
            projection_control=projection_control,
        )
        projection = "equirect"
        insv_fov = 190.0
        for record in project.data.get("inputs", {}).get("videos", []):
            record_paths = {
                str(Path(str(record.get("path") or "")).expanduser().resolve()),
                str(Path(record_media_path(record)).expanduser().resolve()),
            }
            if str(requested) not in record_paths:
                continue
            probe = record.get("probe") or {}
            normalized = record.get("normalized") or {}
            projection = str(record.get("projection") or probe.get("projection") or normalized.get("projection") or "equirect").lower()
            try:
                insv_fov = float(
                    record.get("insv_fov")
                    or probe.get("insv_fov")
                    or normalized.get("insv_fov")
                    or 190.0
                )
            except (TypeError, ValueError):
                insv_fov = 190.0
            break
        projection_prefix = ""
        if projection == "raw_insv":
            projection_prefix = f"v360=input=dfisheye:output=e:ih_fov={insv_fov:.3f}:iv_fov={insv_fov:.3f}:interp=lanczos,"
        ffmpeg_path = str(load_global_config().get("ffmpeg_path") or "ffmpeg")
        result = subprocess.run(
            [ffmpeg_path, "-hide_banner", "-loglevel", "error", "-ss", f"{time_sec:.3f}", "-i", str(requested),
             "-vf", f"{projection_prefix}v360=input=equirect:output={view['projection']}:yaw={float(view['yaw']):.3f}:pitch={float(view['pitch']):.3f}:roll={float(view['roll']):.3f}:h_fov={float(view['h_fov']):.3f}:v_fov={float(view['v_fov']):.3f},scale=640:360",
             "-frames:v", "1", "-f", "mjpeg", "pipe:1"],
            capture_output=True, check=False, timeout=30,
        )
        if result.returncode != 0 or not result.stdout:
            return error_response("preview_failed", "Could not render the 360 shot preview", 500)
        return send_file(io.BytesIO(result.stdout), mimetype="image/jpeg", download_name="spherical-preview.jpg")

    @app.get("/api/v1/wizard/spherical-source-frame")
    def api_wizard_spherical_source_frame() -> Response:
        """Serve one equirectangular frame for the interactive client viewer."""
        project = _require_project(state)
        requested = Path(str(request.args.get("source") or "")).expanduser().resolve()
        source_record: dict[str, Any] | None = None
        for record in project.data.get("inputs", {}).get("videos", []):
            record_paths = {
                Path(str(record.get("path") or "")).expanduser().resolve(),
                Path(record_media_path(record)).expanduser().resolve(),
            }
            if requested in record_paths:
                source_record = record
                break
        if source_record is None or not requested.is_file():
            return error_response("not_found", "360 source is not registered in this project", 404)
        projection = str(
            source_record.get("projection")
            or (source_record.get("probe") or {}).get("projection")
            or (source_record.get("normalized") or {}).get("projection")
            or "equirect"
        ).lower()
        try:
            insv_fov = float(
                source_record.get("insv_fov")
                or (source_record.get("probe") or {}).get("insv_fov")
                or (source_record.get("normalized") or {}).get("insv_fov")
                or 190.0
            )
        except (TypeError, ValueError):
            insv_fov = 190.0
        projection_prefix = ""
        if projection == "raw_insv":
            projection_prefix = f"v360=input=dfisheye:output=e:ih_fov={insv_fov:.3f}:iv_fov={insv_fov:.3f}:interp=lanczos,"
        ffmpeg_path = str(load_global_config().get("ffmpeg_path") or "ffmpeg")
        # Short clips have no frame at the historical fixed 30 s position.
        duration = _media_duration(requested)
        source_time = min(30.0, max(0.0, duration / 2.0 - 0.5))
        result = subprocess.run(
            [
                ffmpeg_path, "-hide_banner", "-loglevel", "error", "-ss", str(source_time), "-i", str(requested),
                "-frames:v", "1",
                "-vf", f"{projection_prefix}scale=2048:1024:force_original_aspect_ratio=decrease,pad=2048:1024:(ow-iw)/2:(oh-ih)/2",
                "-q:v", "3", "-f", "mjpeg", "pipe:1",
            ],
            capture_output=True, check=False, timeout=30,
        )
        if result.returncode != 0 or not result.stdout:
            return error_response("preview_failed", "Could not read the equirectangular 360 frame", 500)
        return send_file(io.BytesIO(result.stdout), mimetype="image/jpeg", download_name="spherical-source-frame.jpg")

    @app.post("/api/v1/wizard/draft")
    def api_wizard_draft() -> Response:
        body = _json_body()
        videos = body.get("videos") or []
        audio_paths = body.get("audio_paths")
        if audio_paths is not None and (not isinstance(audio_paths, list) or not all(isinstance(path, str) and Path(path).is_file() for path in audio_paths)):
            return error_response("bad_request", "Audio files must exist", 400)
        if not isinstance(videos, list) or not videos or not all(isinstance(path, str) for path in videos):
            return error_response("missing_video", t("missing_video"), 400)
        if state.wizard.status().get("status") in {"running", "cancelling"} or (state.composition.status(state.project) or {}).get("status") in {"running", "cancelling"}:
            return error_response("wizard_busy", "Wait until the current job finishes before creating a project.", 409)
        try:
            requested_id = str(body.get("project_id") or "")
            if requested_id:
                if state.project is None or not same_project_path(requested_id, str(state.project.folder)):
                    return error_response("project_mismatch", "The selected project is no longer open", 409)
                project = state.project
            else:
                project = _create_wizard_project(str(body.get("name") or "Jam"))
                state.project = project
                # Register immediately, even if a media probe later fails: the
                # draft remains recoverable and appears in the project list.
                _remember_project(project)
            master = str(body.get("master") or "")
            songs = str(body.get("songs") or "")
            if not _project_matches_inputs(project, master, songs or None, videos):
                result = register_selected_inputs(project, master or None, songs or None, videos, append_videos=False, allow_still=body.get("platform")=="reel")
                if not master:
                    project.data["inputs"]["master"] = None
                if not songs:
                    project.data["inputs"]["songs"] = None
                project.save()
            if audio_paths is not None:
                project.data["inputs"]["additional_audio"] = [{"path": path, "filename": Path(path).name, "kind": "master"} for path in dict.fromkeys(audio_paths)]
            platform = str(body.get("platform") or "")
            if platform in {"youtube", "reel", "360", "backstage", "medley", "show"}:
                project.data.setdefault("settings", {}).setdefault("wizard", {})["platform"] = platform
            if not requested_id:
                project.data.setdefault("settings", {}).setdefault("wizard", {})["reel_logo_mode"] = "default"
            project.save()
            return jsonify({"project_id": str(project.folder), "project": project.snapshot()})
        except (OSError, ProjectError) as exc:
            return error_response("input_file_error", str(exc), 400)

    @app.post("/api/v1/wizard/prepare-background")
    def api_wizard_prepare_background() -> Response:
        body = _json_body()
        project = state.project
        if project is None or not same_project_path(str(body.get("project_id") or ""), str(project.folder)):
            return error_response("project_mismatch", "The selected project is no longer open", 409)
        platform = str(project.data.get("settings", {}).get("wizard", {}).get("platform") or "")
        if platform not in {"youtube", "reel", "360", "backstage"}:
            return error_response("bad_request", "This mode does not need video ingestion", 400)
        if (state.composition.status(project) or {}).get("status") in {"running", "cancelling"}:
            return error_response("wizard_busy", "A final render is active", 409)
        try:
            job = state.wizard.prepare_background(project, platform)
            return jsonify(serialize_wizard_job(job)), 202
        except RuntimeError as exc:
            return error_response("wizard_busy", str(exc), 409)

    @app.post("/api/v1/wizard/prepare")
    def api_wizard_prepare() -> Response:
        body = _json_body()
        page_id = body.get("page_id")
        if page_id is not None and (not isinstance(page_id, str) or not re.fullmatch(r"[a-f0-9-]{36}", page_id)):
            return error_response("bad_request", "Invalid page identity", 400)
        name = str(body.get("name") or "").strip()
        platform = str(body.get("platform") or "youtube").strip().lower()
        master = str(body.get("master") or "").strip()
        songs = str(body.get("songs") or "").strip() or None
        videos = body.get("videos") or []
        if not isinstance(videos, list) or not all(isinstance(path, str) for path in videos) or not videos:
            return error_response("missing_video", t("missing_video"), 400)
        if not master and platform != "backstage" and not (platform in {"reel", "360"} and _single_video_has_audio(videos)):
            return error_response("missing_master", t("missing_master"), 400)
        try:
            # Every new Step 1 submission is a new run. Matching inputs against
            # an older .zuckervid project was convenient for development, but
            # it made the app silently reuse stale frames, camera choices and
            # stage outputs. Reopening an old project is now explicit through
            # /wizard/projects/open only.
            composition_status = state.composition.status(state.project) or {}
            if composition_status.get("status") in {"running", "cancelling"}:
                return error_response("wizard_busy", "A previous final render is still stopping; wait until it finishes before starting a new project.", 409)
            requested_id = str(body.get("project_id") or "")
            if requested_id and (state.project is None or not same_project_path(requested_id, str(state.project.folder))):
                return error_response("project_mismatch", "The selected project is no longer open", 409)
            # Serialize admission, including the first thread start. A repeated
            # Continue request must observe that job instead of cancelling it.
            with state.wizard._lock:
                current = state.wizard.status()
                if current.get("status") in {"running", "cancelling"}:
                    if (current.get("status") == "running" and requested_id
                            and same_project_path(current.get("project_id") or current.get("project_path") or "", requested_id)
                            and _project_matches_inputs(state.project, master, songs, videos)
                            and (state.project.data.get("settings", {}).get("wizard", {}).get("platform") or "youtube") == platform):
                        if page_id:
                            state.wizard.claim_page(page_id)
                        return jsonify(current), 202
                    return error_response("wizard_busy", "A job is still active. Cancel it and wait for it to stop before starting another.", 409)
                if not state.wizard.reset():
                    return error_response("wizard_busy", "The previous wizard job is still cancelling; wait until it stops before starting a new project.", 409)
                state.composition.reset()
                if requested_id:
                    job = state.wizard.prepare_existing(state.project, platform=platform)
                else:
                    state.project = None
                    job = state.wizard.prepare(name=name or "Jam", master_path=master, songs_path=songs, video_paths=videos, platform=platform)
                if page_id:
                    state.wizard.claim_page(page_id)
                return jsonify(serialize_wizard_job(job)), 202
        except RuntimeError as exc:
            return error_response("wizard_busy", str(exc), 409)
        except OSError as exc:
            return error_response("input_file_error", str(exc), 400)

    @app.get("/api/v1/wizard/status")
    def api_wizard_status() -> Response:
        requested_project_id = str(request.args.get("project_id") or "").strip()
        if requested_project_id:
            try:
                requested_project = load_project(requested_project_id)
            except ProjectError:
                return error_response("project_not_found", "The requested project is not available", 404)
            active_path = state.project.folder.resolve() if state.project else None
            if active_path != requested_project.folder.resolve():
                # A late poll from another project must never read the
                # process-global wizard job. Return the requested project's
                # persisted state instead; the browser also validates the id.
                return jsonify(_project_wizard_status(requested_project))
        composition_status = state.composition.status(state.project)
        wizard_now = state.wizard.status()
        if wizard_now.get("status") in {"running", "cancelling"} and not (
                composition_status and composition_status.get("status") in {"running", "cancelling"}):
            # A new render is under way: an earlier final video is not its result.
            return jsonify(wizard_now)
        if composition_status and composition_status.get("status") in {"running", "cancelling", "cancelled", "failed"}:
            return jsonify(composition_status)
        if composition_status and composition_status.get("status") == "done":
            return jsonify(composition_status)
        status = state.wizard.status()
        if status.get("status") == "idle" and state.project:
            return jsonify(_project_wizard_status(state.project))
        return jsonify(status)

    from server.editor_state import register as register_editor_recovery
    register_editor_recovery(app,state,_require_project,_json_body,error_response)

    @app.get("/api/v1/wizard/projects")
    def api_wizard_projects() -> Response:
        projects = list_projects()
        # A saved "running" stage outlives a quit or crash; only the job
        # running now is really running.
        current = state.wizard.status()
        active = str(current.get("project_path") or "") if current.get("status") in {"running", "cancelling"} else ""
        for project in projects:
            if project.get("status") == "running" and not (active and Path(active).resolve() == Path(project["path"]).resolve()):
                project["status"] = "interrupted"
        return jsonify({"projects": projects})

    @app.post("/api/v1/wizard/projects/open")
    def api_wizard_project_open() -> Response:
        body = _json_body()
        folder = str(body.get("path") or "").strip()
        if not folder:
            return error_response("bad_request", "path is required", 400)
        # Completed WizardJob.result may point at the clean MP4 removed after
        # captions were published. Reopening must recover the persisted final
        # manifest, never a previous job's process-local result.
        if (state.wizard.status().get("status") in {"running", "cancelling"}
                or (state.composition.status(state.project) or {}).get("status") in {"running", "cancelling"}
                or not state.wizard.reset()):
            return error_response("wizard_busy", "Wait for active work before opening a project", 409)
        try:
            state.composition.reset()
            state.project = load_project(folder)
            _invalidate_stale_sync_on_open(state.project)
            reconciled = reconcile_registered_inputs(state.project)
            migrated = migrate_project_normalization_cache(state.project)
            if reconciled or migrated:
                LOGGER.info("Reconciled registered inputs for %s", state.project.folder)
            _remember_project(state.project)
            # Opening is data loading only. Make it always starts a fresh
            # pipeline over the restored Drop Here inputs.
            return jsonify(_project_wizard_status(state.project))
        except ProjectError as exc:
            return error_response(
                "project_unrecoverable",
                "This project cannot be recovered. The videos in Drop Here are still available; create a new project.",
                409,
            )

    @app.post("/api/v1/wizard/projects/delete")
    def api_wizard_project_delete() -> Response:
        body = _json_body()
        folder = str(body.get("path") or "").strip()
        keep_exports = bool(body.get("keep_exports", False))
        if not folder:
            return error_response("bad_request", "path is required", 400)
        try:
            result = delete_project_folder(folder, keep_exports=keep_exports)
            if state.project and Path(result["deleted"]).resolve() == state.project.folder.resolve():
                state.project = None
                config = load_global_config()
                if config.get("last_project_path") == result["deleted"]:
                    config.pop("last_project_path", None)
                    save_global_config(config)
            return jsonify(result)
        except (ProjectError, ValueError, OSError) as exc:
            return error_response("project_error", str(exc), 400)

    @app.post("/api/v1/wizard/projects/new")
    def api_wizard_project_new() -> Response:
        if not state.wizard.reset():
            return error_response(
                "wizard_busy",
                "The previous wizard job is still cancelling; wait until it stops before starting a new project.",
                409,
            )
        state.project = None
        state.composition.reset()
        config = load_global_config()
        if config.pop("last_project_path", None) is not None:
            save_global_config(config)
        return jsonify({"ok": True})

    @app.post("/api/v1/wizard/reset")
    def api_wizard_reset() -> Response:
        if not state.wizard.reset():
            return error_response(
                "wizard_busy",
                "The previous wizard job is still cancelling; wait until it stops before resetting.",
                409,
            )
        return jsonify({"ok": True})

    @app.post("/api/v1/wizard/recover-sync")
    def api_wizard_recover_sync() -> Response:
        body = _json_body()
        project = state.project
        page_id = body.get("page_id")
        if project is None or body.get("project_id") != str(project.folder):
            return error_response("project_mismatch", "Reopen this project before synchronizing cameras", 409)
        if not isinstance(page_id, str) or not re.fullmatch(r"[a-f0-9-]{36}", page_id):
            return error_response("bad_request", "A valid page identity is required", 400)
        if (state.composition.status(project) or {}).get("status") in {"running", "cancelling"}:
            return error_response("wizard_busy", "Wait for the current render", 409)
        try:
            state.composition.reset()
            job = state.wizard.recover_camera_timing(project, page_id)
            return jsonify(serialize_wizard_job(job)), 202
        except RuntimeError as exc:
            return error_response("wizard_busy", str(exc), 409)

    @app.post("/api/v1/wizard/heartbeat")
    def api_wizard_heartbeat() -> Response:
        body = _json_body()
        if not state.wizard.heartbeat_page(str(body.get("page_id") or ""), str(body.get("project_id") or "")):
            return error_response("job_mismatch", "This page does not own the current job", 409)
        return jsonify(ok=True)

    @app.post("/api/v1/wizard/cancel")
    def api_wizard_cancel() -> Response:
        body = _json_body()
        requested_id = str(body.get("project_id") or "")
        if requested_id and (state.project is None or not same_project_path(requested_id, str(state.project.folder))):
            return error_response("project_mismatch", "The selected project is no longer open", 409)
        if body.get("page_id") and not state.wizard.heartbeat_page(str(body["page_id"]), requested_id):
            return error_response("job_mismatch", "This page does not own the current job", 409)
        review_previews.PREFETCH.stop()
        if state.composition.cancel():
            return jsonify({"ok": True, "status": "cancelling"})
        cancelled = state.wizard.cancel()
        if not cancelled:
            # Preparation can finish between the UI status poll and this request.
            # Navigation only needs the worker stopped; already idle is success.
            if _json_body().get("if_idle") is True:
                return jsonify({"ok": True, "status": state.wizard.status().get("status")})
            return error_response("not_running", "No job is currently running", 409)
        return jsonify({"ok": True, "status": state.wizard.status().get("status")})

    @app.get("/api/v1/wizard/report")
    def api_wizard_report() -> Response:
        wizard_status = state.wizard.status()
        composition_status = state.composition.status()
        active_composition = composition_status and composition_status.get("status") in {
            "running", "cancelling", "cancelled", "failed", "done"
        }
        report_status = composition_status if active_composition else wizard_status
        report = wizard_report(report_status)
        if active_composition:
            report += "\n--- wizard export status ---\n"
            report += f"status: {wizard_status.get('status')}\n"
            report += f"message: {wizard_status.get('message')}\n"
            report += f"error: {wizard_status.get('error')}\n"
        return Response(report, mimetype="text/plain")

    @app.post("/api/v1/wizard/rescue")
    def api_wizard_rescue() -> Response:
        project = _require_project(state)
        body = _json_body()
        clip_id = str(body.get("clip_id") or "").strip()
        if not clip_id or ("offset_sec" not in body and not isinstance(body.get("offset_ranges"), list)):
            return error_response("bad_request", "clip_id and offset_sec or offset_ranges are required", 400)
        try:
            if isinstance(body.get("offset_ranges"), list):
                job = state.wizard.rescue_ranges(project, clip_id=clip_id, offset_ranges=body["offset_ranges"])
            else:
                job = state.wizard.rescue(project, clip_id=clip_id, offset_sec=float(body["offset_sec"]))
            return jsonify(serialize_wizard_job(job)), 202
        except RuntimeError as exc:
            return error_response("wizard_busy", str(exc), 409)
        except (KeyError, FileNotFoundError) as exc:
            return error_response("not_found", str(exc), 404)
        except (TypeError, ValueError) as exc:
            return error_response("bad_request", str(exc), 400)

    @app.post("/api/v1/wizard/frontend-log")
    def api_wizard_frontend_log() -> Response:
        body = _json_body()
        log_dir = app_home() / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        message = str(body.get("message") or "frontend event")
        stack = str(body.get("stack") or "")
        url = str(body.get("url") or "")
        with (log_dir / "frontend.log").open("a", encoding="utf-8") as fh:
            fh.write(f"{message}\n")
            if url:
                fh.write(f"url: {url}\n")
            if stack:
                fh.write(f"{stack}\n")
        return jsonify({"ok": True})

    @app.post("/api/v1/sync-diagnostics/cleanup")
    def api_sync_diagnostics_cleanup() -> Response:
        return jsonify({"ok": True, "removed_projects": cleanup_closed_sync_diagnostics()})

    @app.get("/api/v1/wizard/compose-base")
    def api_wizard_compose_base() -> Response:
        """The clean export the caption/overlay editor previews on."""
        project = state.project or _active_wizard_project(state)
        result = _composition_base_result(project) if project else None
        if not result or not Path(str(result.get("path") or "")).is_file():
            return error_response("not_found", "No exported video yet", 404)
        return send_file_with_range(str(result["path"]))

    @app.get("/api/v1/wizard/result")
    def api_wizard_result() -> Response:
        status = state.composition.status() or state.wizard.status()
        if status.get("status") == "idle" and state.project:
            status = _project_wizard_status(state.project)
            # A completed export survives edit invalidation and process restart.
            # Download the existing manifest result; do not mark edits fresh,
            # launch work, or reuse another project's in-memory WizardJob.
            if not status.get("result"):
                saved = _latest_media_result(state, state.project)
                if saved:
                    status = {**status, "result": saved}
        result = status.get("result") or {}
        path = result.get("path")
        if not path:
            return error_response("not_found", "No exported video yet", 404)
        candidate = Path(path)
        if candidate.suffix.lower() != ".mp4" or not candidate.exists():
            return error_response("not_found", f"The result is not an exported MP4: {candidate}", 404)
        return send_file_with_range(str(candidate))

    @app.get("/api/v1/captions/styles")
    def api_captions_styles() -> Response:
        return jsonify({"version": CAPTIONS_VERSION, "styles": [style.__dict__ for style in list_styles()]})

    @app.post("/api/v1/captions/auto-read")
    def api_captions_auto_read() -> Response:
        project = _require_project(state)
        try:
            body = request.get_json(silent=True) or {}
            requested_model = body.get("model")
            job = state.auto_read.start(project, str(requested_model) if requested_model is not None else None)
            return jsonify(job.snapshot()), 202
        except RuntimeError as exc:
            return error_response("auto_read_busy", str(exc), 409)
        except ValueError as exc:
            return error_response("auto_read_unavailable", str(exc), 409)

    @app.post("/api/v1/captions/dictation")
    def api_caption_dictation() -> Response:
        project = _require_project(state)
        if (project.data.get("settings", {}).get("wizard") or {}).get("platform") != "reel":
            return error_response("wrong_mode", "Microphone captions are available in Reel mode", 409)
        upload = request.files.get("audio")
        if upload is None:
            return error_response("missing_audio", "Record or choose an audio clip first", 400)
        suffix = Path(upload.filename or "").suffix.lower()
        if suffix not in {".wav", ".mp4", ".m4a", ".webm", ".ogg", ".mp3"}:
            return error_response("invalid_audio", "Unsupported recording format", 400)
        data = upload.stream.read(10 * 1024 * 1024 + 1)
        if not data or len(data) > 10 * 1024 * 1024:
            return error_response("invalid_audio", "Recordings must be between 1 byte and 10 MB", 400)
        folder = project.cache_dir / "captions" / "dictation"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / (uuid.uuid4().hex + suffix)
        path.write_bytes(data)
        try:
            probe = ffprobe(str(path))
            duration = float((probe.get("format") or {}).get("duration") or 0)
            # Browser WebM recordings often omit container duration. Decode a
            # bounded sample to WAV so validation uses actual audio duration.
            if duration <= 0 and any(stream.get("codec_type") == "audio" for stream in probe.get("streams", [])):
                normalized = path.with_suffix(".normalized.wav")
                try:
                    subprocess.run([tool_status().get("ffmpeg_path") or "ffmpeg", "-y", "-v", "error", "-i", str(path), "-t", "181", "-vn", "-ac", "1", "-ar", "16000", str(normalized)], check=True, capture_output=True, timeout=30)
                    probe = ffprobe(str(normalized))
                    duration = float((probe.get("format") or {}).get("duration") or 0)
                    path.unlink(missing_ok=True)
                    path = normalized
                except Exception:
                    normalized.unlink(missing_ok=True)
                    raise
            if not any(stream.get("codec_type") == "audio" for stream in probe.get("streams", [])) or not 0 < duration <= 180:
                raise ValueError("Use an audio recording of at most three minutes")
            recording = {"path": str(path), "filename": "Microphone recording", "duration_sec": duration, "source_kind": "dictation"}
            job = state.auto_read.start(project, "small", recording=recording)
            return jsonify(job.snapshot()), 202
        except Exception as exc:
            path.unlink(missing_ok=True)
            return error_response("dictation_unavailable", str(exc), 409)

    @app.get("/api/v1/captions/auto-read/status")
    def api_captions_auto_read_status() -> Response:
        job = state.auto_read.status()
        if not job:
            return jsonify({"status": "idle"})
        return jsonify(job)

    @app.get("/api/v1/captions/frame")
    def api_captions_frame() -> Response:
        project = _require_project(state)
        result = _latest_media_result(state, project)
        if not result:
            return error_response("not_found", "No exported video yet", 404)
        cache = project.cache_dir / "captions" / CAPTIONS_VERSION
        cache.mkdir(parents=True, exist_ok=True)
        frame = cache / "export-frame.jpg"
        if not frame.exists():
            ffmpeg = tool_status().get("ffmpeg_path") or "ffmpeg"
            subprocess.run([ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-ss", "1", "-i", result["path"], "-frames:v", "1", "-vf", "scale=720:-2", str(frame)], check=True)
        return send_from_directory(frame.parent, frame.name)

    @app.post("/api/v1/captions/parse")
    def api_captions_parse() -> Response:
        body = request.get_json(silent=True) or {}
        source = str(body.get("source") or "lyrics")
        text = str(body.get("text") or "")
        if source == "lyrics":
            track = from_lyrics(text)
        elif source in {"srt", "lrc"}:
            project = _require_project(state)
            cache_dir = project.cache_dir / "captions" / CAPTIONS_VERSION
            cache_dir.mkdir(parents=True, exist_ok=True)
            cache_path = cache_dir / ("import.srt" if source == "srt" else "import.lrc")
            cache_path.write_text(text, encoding="utf-8")
            track = from_srt(cache_path) if source == "srt" else from_lrc(cache_path)
        else:
            return error_response("bad_request", "source must be lyrics, srt, or lrc", 400)
        return jsonify({"lang": track.lang, "cues": [{"lines": list(cue.lines), "start": cue.start, "end": cue.end} for cue in track.cues]})

    @app.post("/api/v1/captions/align")
    def api_captions_align() -> Response:
        body = request.get_json(silent=True) or {}
        lyrics = from_lyrics(str(body.get("lyrics") or ""))
        whisper = from_whisper(body.get("segments") or [], lang=str(body.get("lang") or "und"))
        track = align_known_lyrics(lyrics, whisper)
        return jsonify({"lang": track.lang, "cues": [{"lines": list(cue.lines), "start": cue.start, "end": cue.end, "words": [{"text": word.text, "start": word.start, "end": word.end} for word in cue.words]} for cue in track.cues]})

    @app.post("/api/v1/captions/burn")
    def api_captions_burn() -> Response:
        project = _require_project(state)
        # Burn onto the caption-free base; the latest result may already carry
        # burned captions, which produced doubled captions.
        result = _composition_base_result(project)
        if not result:
            return error_response("not_found", "No exported video yet", 404)
        body = request.get_json(silent=True) or {}
        try:
            style = get_style(str(body.get("style") or "clean_bottom"))
            cues = tuple(Cue(tuple(str(line) for line in cue.get("lines", [])), float(cue["start"]), float(cue["end"]), _caption_words(cue), dict(cue.get("style_override") or {})) for cue in body.get("cues", []))
            track = CueTrack(cues, str(body.get("lang") or "und"))
            cache = project.cache_dir / "captions" / CAPTIONS_VERSION
            cache.mkdir(parents=True, exist_ok=True)
            destination = project.cache_dir / "captions" / f"{Path(result['path']).stem}_captions.mp4"
            destination.parent.mkdir(parents=True, exist_ok=True)
            header = body.get("header") if isinstance(body.get("header"), dict) else None
            letterbox = body.get("letterbox") if isinstance(body.get("letterbox"), dict) else None
            ass_width, ass_height = _video_dimensions(Path(result["path"]), str(tool_status().get("ffmpeg_path") or "ffmpeg"))
            if letterbox and letterbox.get("enabled"):
                ass_width = int(letterbox.get("width", ass_width))
                ass_height = int(letterbox.get("height", ass_height))
            (cache / "captions.ass").write_text(render_ass(track, style, width=ass_width, height=ass_height, header=header), encoding="utf-8")
            (cache / "captions.srt").write_text(to_srt(track), encoding="utf-8")
            logo = None
            if header and header.get("logo_source") == "custom":
                candidate = Path(str(project.data.get("settings", {}).get("wizard", {}).get("reel_logo_path") or ""))
                if candidate.is_file() and candidate.parent.resolve() == project.folder.resolve(): logo = candidate
            elif header and header.get("logo_source") == "default":
                candidate = Path(str(load_global_config().get("personal_logo_path") or ""))
                if candidate.is_file(): logo = candidate
            output = burn_captions(result["path"], track, style, output_path=destination, ffmpeg=str(tool_status().get("ffmpeg_path") or "ffmpeg"), header=header, logo_path=logo, letterbox=letterbox)
            return jsonify({"path": str(output), "filename": output.name, "media_url": "/api/v1/captions/result", "version": CAPTIONS_VERSION})
        except (KeyError, TypeError, ValueError, OSError, subprocess.CalledProcessError) as exc:
            return error_response("caption_burn_failed", str(exc), 400)

    @app.get("/api/v1/captions/result")
    def api_captions_result() -> Response:
        project = _require_project(state)
        exports = sorted((project.cache_dir / "captions").glob("*_captions.mp4"), key=lambda path: path.stat().st_mtime, reverse=True)
        if not exports:
            return error_response("not_found", "Burn Captions first.", 404)
        return send_file_with_range(str(exports[0]))

    @app.post("/api/v1/wizard/compose")
    def api_wizard_compose() -> Response:
        project = _require_project(state)
        body = request.get_json(silent=True) or {}
        texts = body.get("texts") if isinstance(body.get("texts"), list) else []
        images = body.get("images") if isinstance(body.get("images"), list) else []
        videos = body.get("videos") if isinstance(body.get("videos"), list) else []
        cues = body.get("cues") if isinstance(body.get("cues"), list) else []
        header = body.get("header") if isinstance(body.get("header"), dict) else {}
        logo_mode = str(header.get("logo_source") or "none")
        if logo_mode not in {"custom", "default", "none"}:
            logo_mode = "none"
        wizard = project.data.setdefault("settings", {}).setdefault("wizard", {})
        # The mounted export is authoritative. Caption UI state must never
        # turn a YouTube result into a vertical Reel composition.
        base_result = _export_result(project)
        compose_platform = str((base_result or {}).get("platform") or wizard.get("platform") or "youtube").strip().lower()
        if compose_platform not in {"youtube", "reel", "reel_horizontal", "360", "backstage", "show"}:
            compose_platform = "youtube"
        if compose_platform == "youtube":
            # YouTube is one horizontal flyer/base composition. Captions and
            # letterbox are intentionally outside this mode's contract.
            cues = []
            letterbox = {"enabled": False}
        else:
            letterbox = body.get("letterbox") or {}
        overlay_spec = {"version": 3, "platform": compose_platform, "texts": texts, "images": images, "videos": videos}
        header = {**header, "logo_source": logo_mode, "logo_enabled": logo_mode != "none"}
        cue_track = {"version": CAPTIONS_VERSION, "platform": compose_platform, "lang": str(body.get("lang") or "und"), "cues": cues, "style": str(body.get("style") or "karaoke_word"), "header": header, "letterbox": letterbox}
        (project.folder / "overlay_spec.json").write_text(json.dumps(overlay_spec, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        (project.folder / "cue_track.json").write_text(json.dumps(cue_track, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        wizard["composition_platform"] = compose_platform
        wizard["composition_text_overlays"] = texts
        wizard["composition_image_overlays"] = images
        wizard["composition_video_overlays"] = videos
        if compose_platform in {"reel", "reel_horizontal"}:
            wizard["reel_text_overlays"], wizard["reel_image_overlays"], wizard["reel_video_overlays"] = texts, images, videos
            wizard["reel_logo_mode"] = logo_mode
        logo_overlay = header.get("logo_overlay") if isinstance(header.get("logo_overlay"), dict) else None
        if logo_overlay is not None:
            wizard["reel_logo_overlay"] = {
                "x": max(0.05, min(0.95, _coerce_float(logo_overlay.get("x")) if _coerce_float(logo_overlay.get("x")) is not None else 0.5)),
                "y": max(0.05, min(0.95, _coerce_float(logo_overlay.get("y")) if _coerce_float(logo_overlay.get("y")) is not None else 0.08)),
                "width": max(0.05, min(0.9, _coerce_float(logo_overlay.get("width")) if _coerce_float(logo_overlay.get("width")) is not None else 0.22)),
            }
        project.save()
        try:
            job = state.composition.start(project)
        except RuntimeError as exc:
            return error_response("composition_busy", str(exc), 409)
        return jsonify({"ok": True, "overlay_spec": str(project.folder / "overlay_spec.json"), "cue_track": str(project.folder / "cue_track.json"), "job": job.snapshot()}), 202

    @app.get("/api/v1/wizard/compose")
    def api_wizard_compose_state() -> Response:
        project = _require_project(state)
        try:
            overlay_spec = json.loads((project.folder / "overlay_spec.json").read_text(encoding="utf-8")) if (project.folder / "overlay_spec.json").is_file() else {"texts": [], "images": [], "videos": []}
            cue_track = json.loads((project.folder / "cue_track.json").read_text(encoding="utf-8")) if (project.folder / "cue_track.json").is_file() else {"cues": [], "style": "karaoke_word"}
        except (OSError, json.JSONDecodeError) as exc:
            return error_response("compose_state_invalid", str(exc), 409)
        return jsonify({"overlay_spec": overlay_spec, "cue_track": cue_track})

    @app.post("/api/v1/inputs/classify-paths")
    def api_classify_paths() -> Response:
        body = _json_body()
        paths = body.get("paths")
        if not isinstance(paths, list) or not all(isinstance(path, str) for path in paths):
            return error_response("bad_request", "paths must be a list of strings", 400)
        return jsonify(classify_paths(paths))

    @app.post("/api/v1/settings/inputs")
    def api_input_settings() -> Response:
        project = _require_project(state)
        body = _json_body()
        settings = project.data["settings"].setdefault("inputs", {})
        if "copy_into_project" in body:
            settings["copy_into_project"] = bool(body["copy_into_project"])
        project.save()
        return jsonify(project.snapshot())

    @app.post("/api/v1/settings/camera-subjects")
    def api_camera_subjects() -> Response:
        project = _require_project(state)
        assignments = _json_body().get("camera_subjects")
        if not isinstance(assignments, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in assignments.items()):
            return error_response("bad_request", "camera_subjects must map source paths to subject names", 400)
        allowed = {"unknown", "general", "drummer", "singer", "pianist", "guitarist", "bassist", "audience"}
        sources = {str(record.get("path") or "") for record in project.data.get("inputs", {}).get("videos", [])}
        if any(path not in sources or subject not in allowed for path, subject in assignments.items()):
            return error_response("bad_request", "Choose a registered camera and supported subject", 400)
        # Continue resubmits these settings while speculative ingest is active.
        # An identical request is read-only and must not block the handoff.
        current = project.data.get("settings", {}).get("edit", {}).get("camera_subjects") or {}
        if assignments == current:
            return jsonify({"camera_subjects": current})
        if state.wizard.status().get("status") in {"running", "cancelling"}:
            return error_response("wizard_busy", "Wait for the current edit before changing camera subjects", 409)
        edit = project.data.setdefault("settings", {}).setdefault("edit", {})
        edit["camera_subjects"] = dict(assignments)
        project.save()
        return jsonify({"camera_subjects": edit["camera_subjects"]})

    @app.post("/api/v1/settings/camera-musicians")
    def api_camera_musicians() -> Response:
        from core.camera_musicians_a10 import validate_camera_musicians
        project = _require_project(state)
        sources = {str(record.get("path") or "") for record in project.data.get("inputs", {}).get("videos", [])}
        try:
            profile = validate_camera_musicians(_json_body().get("camera_musicians"), sources)
        except ValueError as exc:
            return error_response("bad_request", str(exc), 400)
        edit = project.data.setdefault("settings", {}).setdefault("edit", {})
        if profile == edit.get("camera_musicians"):
            return jsonify({"camera_musicians": profile})
        if state.wizard.status().get("status") in {"running", "cancelling"}:
            return error_response("wizard_busy", "Wait for the current edit before changing musicians", 409)
        edit["camera_musicians"] = profile
        project.save()
        return jsonify({"camera_musicians": profile})

    @app.post("/api/v1/settings/camera-types")
    def api_camera_types():
        project = _require_project(state)
        body = _json_body()
        requested = body.get('camera_types')
        if body.get('project_id') != str(project.folder):
            return error_response('stale_project', 'Reopen these videos', 409)
        sources = {str(record['path']): record for record in project.data.get('inputs', {}).get('videos', [])}
        if (not isinstance(requested, dict)
                or any(path not in sources or kind not in ('360', 'fixed', 'moving', 'auto')
                       for path, kind in requested.items())):
            return error_response('bad_request', 'Choose registered cameras and valid camera types', 400)
        if any(Path(path).suffix.lower() == '.insv' and kind != '360' for path, kind in requested.items()):
            return error_response('bad_request', 'Raw 360 recordings must stay 360 cameras', 400)
        if state.wizard.status().get('status') in ('running', 'cancelling'):
            return error_response('wizard_busy', 'Wait for the current edit before changing camera types', 409)
        from server.camera_sync import detect_fixed_camera
        edit = project.data.setdefault('settings', {}).setdefault('edit', {})
        types = dict(requested)
        for path, kind in requested.items():
            if kind != 'auto':
                continue
            record = sources[path]
            normalized = (record.get('normalized') or {}).get('path') or path
            signature = {'size': Path(normalized).stat().st_size,
                         'mtime_ns': Path(normalized).stat().st_mtime_ns}
            cached = record.get('camera_motion_detection') or {}
            if cached.get('source_signature') != signature:
                try:
                    cached = detect_fixed_camera(normalized, (record.get('probe') or {}).get('duration') or 0)
                except (OSError, ValueError, RuntimeError):
                    cached = {'fixed': False, 'samples': []}
                cached['source_signature'] = signature
                record['camera_motion_detection'] = cached
            types[path] = 'fixed' if cached.get('fixed') else 'moving'
        changed_projection = any((kind == '360') != ((sources[path].get('probe') or {}).get('projection')
            in ('equirect', 'raw_insv') or sources[path].get('projection') in ('equirect', 'raw_insv'))
            for path, kind in types.items())
        changed = types != (edit.get('camera_types') or {})
        edit['camera_type_modes'] = requested
        edit['camera_types'] = types
        edit['camera_roles'] = {path: 'fixed_rear' if kind == 'fixed' else 'handheld'
                                for path, kind in types.items() if kind != '360'}
        if changed_projection:
            from core.camera_types import apply
            for record in sources.values():
                apply(record, types)
        if changed:
            project.mark_all_stale_from('ingest')
        project.save()
        return jsonify(camera_types=types, camera_type_modes=requested)

    @app.post("/api/v1/settings/camera-roles")
    def api_camera_roles() -> Response:
        """How each flat camera was filmed: on a tripod (fixed_rear) or handheld.

        Filenames cannot tell a phone on a tripod from a handheld camera; the
        role decides steadiness scoring and motion on static shots."""
        project = _require_project(state)
        roles = _json_body().get("camera_roles")
        if not isinstance(roles, dict) or not all(isinstance(k, str) and v in {"fixed_rear", "handheld"} for k, v in roles.items()):
            return error_response("bad_request", "camera_roles must map source paths to fixed_rear or handheld", 400)
        sources = {str(record.get("path") or "") for record in project.data.get("inputs", {}).get("videos", [])}
        if any(path not in sources for path in roles):
            return error_response("bad_request", "Choose a registered camera", 400)
        current = project.data.get("settings", {}).get("edit", {}).get("camera_roles") or {}
        if roles == current:
            return jsonify({"camera_roles": current})
        if state.wizard.status().get("status") in {"running", "cancelling"}:
            return error_response("wizard_busy", "Wait for the current edit before changing camera roles", 409)
        edit = project.data.setdefault("settings", {}).setdefault("edit", {})
        edit["camera_roles"] = dict(roles)
        project.save()
        return jsonify({"camera_roles": edit["camera_roles"]})

    @app.post("/api/v1/settings/fillers")
    def api_fillers() -> Response:
        project = _require_project(state)
        body = _json_body()
        paths = body.get("fillers")
        cutaways = body.get("cutaways", [])
        if not isinstance(paths, list) or not all(isinstance(path, str) for path in paths):
            return error_response("bad_request", "fillers must be a list of registered video paths", 400)
        sources = {str(record.get("path") or "") for record in project.data.get("inputs", {}).get("videos", [])}
        if any(path not in sources for path in paths):
            return error_response("bad_request", "Choose registered videos as filler", 400)
        if not isinstance(cutaways, list) or not all(isinstance(path, str) and path in paths for path in cutaways):
            return error_response("bad_request", "cutaways must be a subset of fillers", 400)
        current_edit = project.data.get("settings", {}).get("edit", {})
        current = sorted(set(current_edit.get("fillers") or []))
        subjects = current_edit.get("camera_subjects") or {}
        if sorted(set(paths)) == current and sorted(set(cutaways)) == sorted(current_edit.get("filler_cutaways") or []) and not any(path in subjects for path in current):
            return jsonify({"fillers": current})
        if state.wizard.status().get("status") in {"running", "cancelling"}:
            return error_response("wizard_busy", "Wait for the current edit before changing filler videos", 409)
        edit = project.data.setdefault("settings", {}).setdefault("edit", {})
        edit["fillers"] = sorted(set(paths))
        edit["filler_cutaways"] = sorted(set(cutaways))
        subjects = edit.get("camera_subjects") or {}
        for path in edit["fillers"]:
            subjects.pop(path, None)
        project.save()
        return jsonify({"fillers": edit["fillers"]})

    @app.post("/api/v1/settings/spherical-landmarks")
    def api_spherical_landmarks() -> Response:
        project = _require_project(state)
        body = _json_body()
        raw_landmarks = body.get("spherical_landmarks", body)
        incoming = _sanitize_spherical_landmarks(raw_landmarks)
        # The sanitizer supplies UI defaults for a complete form. For this
        # endpoint, however, callers may send a partial edit; retain only the
        # fields actually present so omitted values are not reset.
        if isinstance(raw_landmarks, dict):
            for key in list(incoming):
                raw_value = raw_landmarks.get(key)
                if isinstance(raw_value, dict):
                    incoming[key] = {field: incoming[key][field] for field in ("yaw", "pitch", "fov", "roll", "projection_preset", "projection_control", "weight", "subject", "label", "enabled") if field in raw_value and field in incoming[key]}
        source_path = str(body.get("spherical_source_path") or "").strip()
        source_key = str(Path(source_path).expanduser().resolve()) if source_path else ""
        config = load_global_config()
        global_landmarks = config.get("spherical_landmarks") or {}
        project_settings = project.data.setdefault("settings", {})
        project_landmarks = project_settings.get("spherical_landmarks") or {}
        if source_key:
            profiles = project_settings.setdefault("spherical_landmarks_by_source", {})
            # Editing camera B must not copy camera A's custom POVs into B.
            # Legacy defaults may be shared; new custom slots belong only to
            # their authored source unless explicitly saved on another camera.
            inherited = merge_spherical_landmarks(global_landmarks, project_landmarks)
            inherited = {key: value for key, value in inherited.items()
                         if not re.fullmatch(r"custom_([1-9]|1[0-6])", str(key))}
            previous = profiles.get(source_key) or profiles.get(source_path) or {}
            landmarks = merge_spherical_landmarks(inherited, previous)
        else:
            landmarks = merge_spherical_landmarks(global_landmarks, project_landmarks)
        landmarks = merge_spherical_landmarks(landmarks, incoming)
        # Re-sanitize the merged profile too: old project/global values may
        # contain pre-2.1.19 pitch/FOV values even when the incoming edit is
        # only a partial landmark update.
        landmarks = _sanitize_spherical_landmarks(landmarks)
        # Keep the legacy global profile limited to shared built-in slots.
        # Extra POVs live in spherical_landmarks_by_source only.
        shared_landmarks = {key:value for key,value in landmarks.items() if not re.fullmatch(r"custom_([1-9]|1[0-6])",key)}
        project_settings["spherical_landmarks"] = shared_landmarks if source_key else landmarks
        if source_key:
            profiles[source_key] = dict(landmarks)
            # Keep the original UI path as an alias as well. The desktop
            # picker can return a symlink/bookmark spelling while edit/export
            # resolve it to the canonical filesystem path.
            if source_path != source_key:
                profiles[source_path] = dict(landmarks)
            project_settings["spherical_source_path"] = source_key
        project.mark_all_stale_from("edit")
        project.save()
        config["spherical_landmarks"] = shared_landmarks if source_key else landmarks
        save_global_config(config)
        _spherical_event(
            project,
            "spherical_preview_saved",
            input_path=Path(source_path).resolve() if source_path else None,
            camera=Path(source_path).stem if source_path else None,
            reason="explicit_save_endpoint",
            extra={"landmarks": landmarks, "source_path": source_key},
        )
        return jsonify({
            "spherical_landmarks": landmarks,
            "spherical_source_path": source_key,
            "spherical_landmarks_by_source": project_settings.get("spherical_landmarks_by_source") or {},
        })

    @app.get("/api/v1/settings/narrative")
    def api_narrative_status() -> Response:
        from core.narrative_credentials import status
        return jsonify(status())

    @app.put("/api/v1/settings/narrative")
    def api_narrative_key() -> Response:
        from core.narrative_credentials import save_key, status
        try:
            body = _json_body()
            if not isinstance(body.get("key"), str):
                return error_response("invalid_key", "Enter a Narrative API key", 400)
            save_key(body["key"])
            return jsonify(status())
        except ValueError as exc:
            return error_response("invalid_key", str(exc), 400)
        except RuntimeError as exc:
            return error_response("secure_storage_unavailable", str(exc), 503)

    @app.get("/api/v1/app/config")
    def api_app_config() -> Response:
        config = load_global_config()
        info = build_info()
        config["storage_path"] = str(app_home())
        config["project_root"] = str(config.get("project_root") or app_home() / "Projects")
        config["app_version"] = info["version"]
        config["source_revision"] = info["git_commit"]
        config["dev"] = state.dev
        config["desktop"] = not state.dev
        config.setdefault("camera_role_weights", {"360": 50.0, "handheld": 30.0, "fixed_rear": 20.0})
        config.setdefault("fixed_rear_motion", True)
        config.setdefault("spherical_motion", True)
        config.setdefault("spherical_hold_motion", "subtle")
        config.setdefault("spherical_mode", "automatic")
        config.setdefault("spherical_sweep", False)
        config.setdefault("sweep_speed_deg_per_sec", 5.0)
        config.setdefault("audio_trim_by_master", {})
        config.setdefault("master_audio_extensions", [".mp3"])
        config.setdefault("personal_logo_path", "")
        return jsonify(config)

    @app.get("/api/v1/cache/status")
    def api_cache_status() -> Response:
        return jsonify(cache_status())

    @app.get("/api/v1/maintenance/storage")
    def api_storage_maintenance_report() -> Response:
        """Return a read-only storage inventory and protected cleanup plan."""
        report = build_storage_report()
        protected = [str(state.project.folder)] if state.project else []
        return jsonify({
            "report": report,
            "cleanup_plan": cleanup_plan(report, protected_paths=protected),
            "protected_paths": protected,
        })

    @app.post("/api/v1/cache/free")
    def api_cache_free() -> Response:
        from core.normalization import cleanup_expired_segment_cache
        expired = cleanup_expired_segment_cache()
        result = cleanup_unreferenced_cache()
        result["before_bytes"] += expired["deleted_bytes"]
        result["deleted_bytes"] += expired["deleted_bytes"]
        result["deleted_files"] += expired["deleted_files"]
        result["expired_segments"] = expired
        return jsonify(result)

    @app.post("/api/v1/stages/<name>/run")
    def api_run_stage(name: str) -> Response:
        project = _require_project(state)
        try:
            state.engine.submit(project, name)
            return jsonify({"ok": True, "stage": name}), 202
        except StageNotFoundError as exc:
            return error_response("not_found", str(exc), 404)
        except StageBlockedError as exc:
            return error_response("stage_not_ready", str(exc), 409)
        except RuntimeError as exc:
            return error_response("busy", str(exc), 409)

    @app.get("/api/v1/stages/status")
    def api_stage_status() -> Response:
        if state.project and state.project.refresh_input_records(missing_invalidates=False):
            state.project.save()
        return jsonify(state.engine.status(state.project))

    @app.get("/api/v1/artifacts/<stage>")
    def api_artifact(stage: str) -> Response:
        project = _require_project(state)
        if stage not in state.engine.stages:
            return error_response("not_found", f"Unknown stage: {stage}", 404)
        outputs = project.data["stages"][stage].get("outputs") or {}
        if not outputs:
            return error_response("not_found", f"No artifacts for stage: {stage}", 404)
        first_path = next(iter(outputs.values()))
        try:
            with Path(first_path).open("r", encoding="utf-8") as fh:
                return jsonify(json.load(fh))
        except FileNotFoundError:
            return error_response("not_found", f"Artifact missing for stage: {stage}", 404)

    @app.post("/api/v1/stages/sync/override")
    def api_sync_override() -> Response:
        project = _require_project(state)
        body = _json_body()
        clip_id = str(body.get("clip_id") or "").strip()
        if not clip_id or "offset_sec" not in body:
            return error_response("bad_request", "clip_id and offset_sec are required", 400)
        try:
            clip = set_manual_override(project, clip_id, float(body["offset_sec"]))
            return jsonify({"ok": True, "clip": clip})
        except (KeyError, FileNotFoundError) as exc:
            return error_response("not_found", str(exc), 404)
        except (TypeError, ValueError) as exc:
            return error_response("bad_request", str(exc), 400)

    @app.post("/api/v1/stages/sync/override-ranges")
    def api_sync_override_ranges() -> Response:
        project = _require_project(state)
        body = _json_body()
        clip_id = str(body.get("clip_id") or "").strip()
        ranges = body.get("offset_ranges")
        if not clip_id or not isinstance(ranges, list):
            return error_response("bad_request", "clip_id and offset_ranges are required", 400)
        try:
            clip = set_manual_override_ranges(project, clip_id, ranges)
            return jsonify({"ok": True, "clip": clip})
        except (KeyError, FileNotFoundError) as exc:
            return error_response("not_found", str(exc), 404)
        except (TypeError, ValueError) as exc:
            return error_response("bad_request", str(exc), 400)

    @app.post("/api/v1/stages/sync/compare")
    def api_sync_compare() -> Response:
        project = _require_project(state)
        body = _json_body()
        if body.get("project_id") != str(project.folder):
            return error_response("stale_project", "Reopen this project before comparing cameras", 409)
        if state.wizard.status().get("status") in {"running", "cancelling"}:
            return error_response("wizard_busy", "Wait for preparation to stop before comparing frames", 409)
        try:
            from server.camera_sync import compare_camera_frames
            return jsonify(compare_camera_frames(project, str(body["clip_id"]), str(body["reference_id"]),
                                                 body["clip_sec"], body["reference_sec"]))
        except KeyError:
            return error_response("not_found", "Choose cameras registered in this project", 404)
        except (TypeError, ValueError, OSError) as exc:
            return error_response("bad_request", str(exc), 400)
        except (RuntimeError, subprocess.SubprocessError):
            return error_response("frame_unavailable", "Could not load the selected camera frames", 422)

    @app.post("/api/v1/stages/sync/anchor")
    def api_sync_anchor() -> Response:
        project = _require_project(state)
        body = _json_body()
        if state.wizard.status().get("status") in {"running", "cancelling"}:
            return error_response("wizard_busy", "Wait for automatic synchronization to finish before adjusting it", 409)
        if body.get("project_id") not in (None, str(project.folder)):
            return error_response("stale_project", "Reopen this project before confirming timing", 409)
        clip_id = str(body.get("clip_id") or "").strip()
        if not clip_id or "master_sec" not in body or "clip_sec" not in body:
            return error_response("bad_request", "clip_id, master_sec, and clip_sec are required", 400)
        try:
            clip = set_manual_anchor(project, clip_id, body["master_sec"], body["clip_sec"])
            from server.camera_sync import accept_verified_timing
            from core.stages.sync import load_sync_map, save_sync_map
            accept_verified_timing(clip, method="manual_visual_anchor")
            sync_map = load_sync_map(project)
            sync_map["clips"][clip_id] = clip
            save_sync_map(project, sync_map)
            return jsonify({"ok": True, "offset_sec": clip["offset_sec"], "clip": clip})
        except (KeyError, FileNotFoundError) as exc:
            return error_response("not_found", str(exc), 404)
        except (TypeError, ValueError) as exc:
            return error_response("bad_request", str(exc), 400)

    @app.post("/api/v1/stages/sync/override/clear")
    def api_sync_clear_override() -> Response:
        project = _require_project(state)
        body = _json_body()
        clip_id = str(body.get("clip_id") or "").strip()
        if not clip_id:
            return error_response("bad_request", "clip_id is required", 400)
        try:
            clip = clear_manual_override(project, clip_id)
            return jsonify({"ok": True, "clip": clip})
        except (KeyError, FileNotFoundError) as exc:
            return error_response("not_found", str(exc), 404)

    @app.get("/api/v1/stages/sync/preview/<clip_id>")
    def api_sync_preview(clip_id: str) -> Response:
        project = _require_project(state)
        try:
            path = generate_preview(project, clip_id)
            relative = path.relative_to(project.cache_dir)
            return jsonify({"media_url": f"/api/v1/media/cache/{relative.as_posix()}"})
        except KeyError as exc:
            return error_response("not_found", str(exc), 404)
        except RuntimeError as exc:
            return error_response("ffmpeg_error", str(exc), 500)

    @app.get("/api/v1/stages/sync/thumbnail/<clip_id>")
    def api_sync_thumbnail(clip_id: str) -> Response:
        project = _require_project(state)
        try:
            shot: dict[str, Any] = {}
            for key in ("shot_id", "type", "yaw", "pitch", "fov"):
                if request.args.get(key) is not None:
                    shot[key] = request.args.get(key)
            for key in ("yaw", "pitch", "fov"):
                if key in shot:
                    shot[key] = float(shot[key])
            return send_file_with_range(str(generate_thumbnail(project, clip_id, shot or None)))
        except (KeyError, ValueError) as exc:
            is_missing = isinstance(exc, KeyError)
            return error_response("not_found" if is_missing else "bad_request", str(exc), 404 if is_missing else 400)
        except RuntimeError as exc:
            return error_response("ffmpeg_error", str(exc), 500)

    @app.get("/api/v1/media/<path:kind>/<int:index>")
    def api_media(kind: str, index: int) -> Response:
        project = _require_project(state)
        try:
            path = _media_path(project, kind, index)
        except (KeyError, IndexError, ValueError) as exc:
            return error_response("not_found", str(exc), 404)
        return send_file_with_range(path)

    @app.get("/api/v1/media/cache/<path:relative_path>")
    def api_cached_media(relative_path: str) -> Response:
        project = _require_project(state)
        cache_path = (project.cache_dir / relative_path).resolve()
        try:
            cache_path.relative_to(project.cache_dir.resolve())
        except ValueError:
            return error_response("not_found", "Cached media path is outside project cache", 404)
        return send_file_with_range(str(cache_path))

    @app.errorhandler(404)
    def not_found(_: Exception) -> tuple[Response, int]:
        return error_response("not_found", "Not found", 404)

    @app.errorhandler(ProjectError)
    def project_error(exc: ProjectError) -> tuple[Response, int]:
        return error_response("project_error", str(exc), 400)

    @app.errorhandler(500)
    def server_error(exc: Exception) -> tuple[Response, int]:
        LOGGER.exception("Unhandled API error")
        return error_response("internal_error", str(exc), 500)

    from server.project_library_api import register_library_routes
    register_library_routes(app, state, lambda: app_home() / "Library" / "projects.json")
    from server.show_studio_api import register_show_studio_routes
    register_show_studio_routes(app, state, root)
    from server.ai_connections import register_ai_connection_routes
    register_ai_connection_routes(app,state,api_show_review_render,api_wizard_review_render)
    from server.music import register_music_routes
    register_music_routes(app,state)
    return app


def error_response(code: str, message: str, status: int) -> tuple[Response, int]:
    """Return a consistent JSON error envelope."""
    return jsonify({"error": {"code": code, "message": message}}), status


def _json_body() -> dict[str, Any]:
    return request.get_json(silent=True) or {}


def _require_project(state: AppState) -> Project:
    if state.project is None:
        raise ProjectError("No project is open")
    return state.project


def _apply_run_options(project: Project, body: dict[str, Any]) -> None:
    """Store per-run choices on the project that will actually render."""
    if body.get("platform") == "backstage":
        model = body.get("backstage_whisper_model") or "medium"
        if model not in {"small", "medium", "large-v3"}:
            raise ValueError("Choose small, medium or large-v3 for Backstage Whisper")
        project.data.setdefault("settings", {}).setdefault("wizard", {})["backstage_whisper_model"] = model
    settings = project.data.setdefault("settings", {})
    settings.setdefault("wizard", {})["variation_seed"] = str(body.get("variation_seed") or time.time_ns())
    settings.setdefault("export", {})["draft"] = bool(body.get("draft_export"))
    if isinstance(body.get("scene_conditions"), dict):
        from core.fillers import CONDITION_CHOICES
        raw = body["scene_conditions"]
        # "auto" (or anything else) means: use what the cameras show.
        settings.setdefault("edit", {})["scene_conditions"] = {
            key: str(raw[key]) for key in CONDITION_CHOICES if raw.get(key) in CONDITION_CHOICES[key]
        }


def _remember_project(project: Project) -> None:
    config = load_global_config()
    config["last_project_path"] = str(project.folder)
    config["project_roots"] = list(dict.fromkeys([*config.get("project_roots", []), str(project.folder.parent)]))
    save_global_config(config)


def _project_wizard_status(project: Project) -> dict[str, Any]:
    stages = project.data.get("stages") or {}
    logs_path = str(project.cache_dir / "logs")
    try:resume=json.loads((project.artifacts_dir/'show_resume.json').read_text())
    except (OSError,ValueError):resume={}
    if resume.get('reopen_review') and (project.artifacts_dir/'show_scenes.json').is_file():
        return {'id':'project','status':'waiting_show_review','stage':'show_review','progress':60,
                'message':'Continue editing your show','project_path':str(project.folder),'logs_path':logs_path}
    failed = next(((name, stage) for name, stage in stages.items() if stage.get("status") == "failed"), None)
    if failed:
        name, stage = failed
        return {
            "id": "project",
            "status": "failed",
            "progress": _stage_progress(name),
            "message": t("cannot_finish"),
            "detail": name,
            "error": stage.get("error") or "Error",
            "project_path": str(project.folder),
            "logs_path": logs_path,
        }
    running = next(((name, stage) for name, stage in stages.items() if stage.get("status") == "running"), None)
    if running:
        name, _ = running
        return {
            "id": "project",
            "status": "failed",
            "progress": _stage_progress(name),
            "message": "This project cannot be recovered",
            "detail": "The saved process was interrupted. The videos are loaded below; press Start Again to run a new montage.",
            "error": "This project cannot be recovered from its saved process state.",
            "project_path": str(project.folder),
            "logs_path": logs_path,
        }
    export_result = _export_result(project) if stages.get("export", {}).get("status") == "done" else None
    if export_result:
        return {
            "id": "project",
            "status": "done",
            "progress": 100,
            "message": t("done"),
            "detail": export_result["filename"],
            "result": export_result,
            "project_path": str(project.folder),
            "logs_path": logs_path,
        }
    # A review-ready project must survive an app refresh/reopen. The in-memory
    # wizard job reports this state while Edit finishes, but once the process
    # is restarted only the persisted stage statuses remain. Do not downgrade
    # edit-complete projects to the old sync chooser.
    if stages.get("edit", {}).get("status") == "done" and stages.get("export", {}).get("status") != "done":
        platform = str((project.data.get("settings", {}).get("wizard") or {}).get("platform") or "youtube")
        if platform == "backstage" and (project.artifacts_dir / "backstage_paper_edit.json").exists():
            return {
                "id": "project",
                "status": "waiting_paper_edit",
                "progress": _stage_progress("edit"),
                "message": "Paper edit ready",
                "detail": "Review the written Backstage sequence before rendering.",
                "stage": "paper_edit",
                "paper_edit_available": True,
                "project_path": str(project.folder),
                "logs_path": logs_path,
            }
        if platform == "youtube" or (platform == "reel" and not is_single_source_reel(project)):
            return {
                "id": "project",
                "status": "waiting_review",
                "progress": _stage_progress("edit"),
                "message": "Review shots",
                "detail": "I'm artificial, but not that intelligent — help me check whether these shots are any good.",
                "stage": "review",
                "project_path": str(project.folder),
                "logs_path": logs_path,
            }
    platform = str((project.data.get("settings", {}).get("wizard") or {}).get("platform") or "youtube")
    prepared_without_sync = platform in {"reel", "backstage"} and stages.get("ingest", {}).get("status") == "done"
    if (stages.get("sync", {}).get("status") == "done" or prepared_without_sync) and stages.get("export", {}).get("status") != "done":
        return {
            "id": "project",
            "status": "waiting_choice",
            "progress": 95,
            "message": t("ready_to_edit"),
            "detail": t("choose_edit_type"),
            "project_path": str(project.folder),
            "logs_path": logs_path,
        }
    return {
        "id": "project",
        "status": "idle",
        "progress": 0,
        "message": "Idle",
        "project_path": str(project.folder),
        "logs_path": logs_path,
    }


def _can_reuse_prepared_project(project: Project | None, master: str, songs: str | None, videos: list[str]) -> bool:
    """Return True when a loaded project already has these inputs prepared through sync."""
    if not project:
        return False
    if project.refresh_input_records():
        project.save()
    stages = project.data.get("stages") or {}
    if stages.get("sync", {}).get("status") != "done":
        return False
    if not _project_has_sync_candidates(project):
        return False
    inputs = project.data.get("inputs") or {}
    if _resolved(inputs.get("master", {}).get("path")) != _resolved(master):
        return False
    project_songs = inputs.get("songs")
    project_songs_path = project_songs.get("path") if project_songs else None
    if songs and _resolved(project_songs_path) != _resolved(songs):
        return False
    return project_input_signature(project) == input_signature(master, songs, videos)


def _project_can_skip_prepare(project: Project, platform: str | None = None) -> bool:
    """Return True when an existing project can resume at edit-choice time."""
    if project.refresh_input_records():
        project.save()
    stages = project.data.get("stages") or {}
    selected_platform = platform or str((project.data.get("settings", {}).get("wizard") or {}).get("platform") or "youtube")
    previous_platform = str((project.data.get("settings", {}).get("wizard") or {}).get("platform") or "youtube")
    if previous_platform != selected_platform:
        return False
    if selected_platform in {"reel", "backstage"}:
        return stages.get("ingest", {}).get("status") == "done"
    return stages.get("sync", {}).get("status") == "done" and _project_has_sync_candidates(project)


def _project_matches_inputs(project: Project, master: str, songs: str | None, videos: list[str]) -> bool:
    """Compare paths for a reopened video-only project without requiring a master."""
    inputs = project.data.get("inputs") or {}
    registered_master = (inputs.get("master") or {}).get("path") if isinstance(inputs.get("master"), dict) else inputs.get("master")
    registered_songs = (inputs.get("songs") or {}).get("path") if isinstance(inputs.get("songs"), dict) else inputs.get("songs")
    registered_videos = [str(item.get("path") or "") if isinstance(item, dict) else str(item) for item in inputs.get("videos") or []]
    resolve = lambda value: str(Path(value).expanduser().resolve()) if value else None
    return (
        resolve(registered_master) == resolve(master)
        and resolve(registered_songs) == resolve(songs)
        and sorted(resolve(value) for value in registered_videos) == sorted(resolve(value) for value in videos)
    )


def _resolved(path: str | None) -> str | None:
    if not path:
        return None
    return str(Path(path).expanduser().resolve())


def _project_has_sync_candidates(project: Project) -> bool:
    outputs = project.data.get("stages", {}).get("sync", {}).get("outputs") or {}
    sync_map_path = outputs.get("sync_map") or str(project.artifacts_dir / "sync_map.json")
    try:
        with Path(sync_map_path).open("r", encoding="utf-8") as fh:
            sync_map = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return False
    for clip in (sync_map.get("clips") or {}).values():
        if clip.get("error") or clip.get("no_audio"):
            continue
        return True
    return False


def _active_wizard_project(state: AppState) -> Project | None:
    status = state.wizard.status()
    project_path = status.get("project_path")
    if not project_path:
        return None
    try:
        return load_project(project_path)
    except (OSError, ProjectError):
        return None


def _export_result(project: Project) -> dict[str, Any] | None:
    outputs = project.data.get("stages", {}).get("export", {}).get("outputs") or {}
    manifest_path = outputs.get("export_manifest")
    if not manifest_path:
        return None
    try:
        with Path(manifest_path).open("r", encoding="utf-8") as fh:
            manifest = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return None
    exports = manifest.get("exports") or []
    if not exports:
        return None
    export = exports[0]
    path = Path(export.get("path") or "")
    if not path.is_file() or path.stat().st_size == 0:
        # A cancelled/failed export can leave the manifest pointing at a
        # zero-byte MP4. Result must never serve that stale pointer; recover
        # the newest valid base export instead.
        candidates = sorted(project.exports_dir.glob("*.mp4"), key=lambda item: item.stat().st_mtime, reverse=True)
        path = next((candidate for candidate in candidates if candidate.stat().st_size > 0 and "_composed" not in candidate.name and "_captions" not in candidate.name and "_overlay-composed" not in candidate.name), None)
        if path is None:
            return None
    return {
        "project_path": str(project.folder),
        "filename": path.name,
        "path": str(path),
        "media_url": "/api/v1/wizard/result",
        "platform": export.get("platform"),
        "reel_base_logo_policy_version": manifest.get("reel_base_logo_policy_version"),
        "logs_path": str(project.cache_dir / "logs"),
        "cut_count": export.get("cut_count"),
        "camera_usage": export.get("camera_usage"),
        "spherical_shot_usage": export.get("spherical_shot_usage") or manifest.get("spherical_shot_usage") or {},
        "spherical_recording_usage": export.get("spherical_recording_usage") or manifest.get("spherical_recording_usage") or {},
        "warnings": export.get("warnings") or manifest.get("warnings") or [],
        "excluded_clips": export.get("excluded_clips") or [],
        "clip_fates": export.get("clip_fates") or [],
    }


def _latest_media_result(state: AppState, project: Project) -> dict[str, Any] | None:
    composition = state.composition.status()
    if composition and composition.get("status") == "done" and same_project_path(composition.get("project_path"), str(project.folder)):
        result = composition.get("result")
        if isinstance(result, dict) and Path(str(result.get("path") or "")).is_file():
            return result
    return _export_result(project)


def _stage_progress(stage_name: str) -> int:
    return {"ingest": 8, "sync": 35, "cut": 56, "edit": 64, "export": 76}.get(stage_name, 0)


def _friendly_stage_message(stage_name: str) -> str:
    return {
        "ingest": t("listening"),
        "sync": t("syncing_audio"),
        "cut": t("cutting_song"),
        "edit": t("building_edit"),
        "export": t("exporting_video"),
    }.get(stage_name, t("working"))


def _media_path(project: Project, kind: str, index: int) -> str:
    inputs = project.data["inputs"]
    if kind == "videos":
        return record_media_path(inputs["videos"][index])
    if kind == "master":
        if index != 0 or not inputs.get("master"):
            raise ValueError("Master media is not registered")
        return inputs["master"]["path"]
    raise ValueError(f"Unknown media kind: {kind}")


def _audio_trim_from_body(body: dict[str, Any]) -> dict[str, float] | None:
    start = body.get("trim_start_sec")
    end = body.get("trim_end_sec")
    start_value = _coerce_float(start)
    end_value = _coerce_float(end)
    trim: dict[str, Any] = {}
    if body.get("locked_loop") is True:
        if (body.get("platform") != "reel" or start_value is None or end_value is None
                or not math.isfinite(start_value) or not math.isfinite(end_value)
                or start_value < 0 or not 1 <= end_value-start_value <= 60):
            raise ValueError("Select a valid musical phrase of 1–60 seconds.")
        return {"start_sec": start_value, "end_sec": end_value, "locked_loop": True}
    if start_value is not None:
        trim["start_sec"] = max(0.0, start_value)
    if end_value is not None:
        trim["end_sec"] = max(0.0, end_value)
    if trim and trim.get("end_sec", 1.0) <= trim.get("start_sec", 0.0):
        return None
    return trim or None


def _reel_duration_from_body(body: dict[str, Any]) -> float:
    value = _coerce_float(body.get("reel_duration_sec"))
    return max(20.0, min(60.0, value if value is not None else 30.0))


def _backstage_duration_from_body(body: dict[str, Any]) -> float:
    value = _coerce_float(body.get("backstage_duration_sec"))
    return max(30.0, min(240.0, value if value is not None else 180.0))


def _save_last_reel_overlays(texts: list[dict[str, Any]], images: list[dict[str, Any]]) -> None:
    path = app_home() / "reel_overlays.json"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"texts": texts, "images": images}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    except OSError:
        LOGGER.warning("Could not persist last Reel overlays", exc_info=True)


def _reel_aspect_from_body(body: dict[str, Any]) -> str:
    value = str(body.get("reel_aspect") or "9:16")
    return value if value in {"9:16", "16:9", "mix", "mix_vertical_horizontal"} else "9:16"


def _reel_mix_vertical_ratio_from_body(body: dict[str, Any]) -> str | float:
    value = body.get("reel_mix_vertical_ratio", "auto")
    if str(value).lower() == "auto":
        return "auto"
    try:
        return max(0.0, min(1.0, float(value)))
    except (TypeError, ValueError):
        return "auto"


def _reel_cuts_per_source_from_body(body: dict[str, Any]) -> float:
    value = _coerce_float(body.get("reel_cuts_per_source"))
    return max(1.0, min(5.0, value if value is not None else 1.0))


def _reel_text_overlays_from_body(body: dict[str, Any]) -> list[dict[str, Any]]:
    raw = body.get("reel_text_overlays") or []
    if not isinstance(raw, list):
        return []
    positions = {"top-left", "top-center", "top-right", "middle-left", "middle-center", "middle-right", "bottom-left", "bottom-center", "bottom-right"}
    import re
    result = []
    for item in raw[:8]:
        if not isinstance(item, dict):
            continue
        text = str(item.get("text") or "").strip()[:200]
        if not text:
            continue
        color = str(item.get("color") or "#ffffff").lower()
        if not re.fullmatch(r"#[0-9a-f]{6}", color):
            color = "#ffffff"
        size = _coerce_float(item.get("size")) or 54.0
        start = max(0.0, _coerce_float(item.get("start_sec")) or 0.0)
        duration = max(0.1, _coerce_float(item.get("duration_sec")) or 3.0)
        x = _coerce_float(item.get("x")); y = _coerce_float(item.get("y"))
        def color_value(key: str, fallback: str) -> str:
            value = str(item.get(key) or fallback).lower()
            return value if re.fullmatch(r"#[0-9a-f]{6}", value) else fallback
        animation = str(item.get("animation") or "fade")
        result.append({
            "text": text, "color": color, "size": max(18.0, min(160.0, size)),
            "position": str(item.get("position") or "middle-center") if str(item.get("position") or "middle-center") in positions else "middle-center",
            "x": max(0.0, min(1.0, x)) if x is not None else None,
            "y": max(0.0, min(1.0, y)) if y is not None else None,
            "opacity": max(0.05, min(1.0, _coerce_float(item.get("opacity")) or 1.0)),
            "font": str(item.get("font") or "bundled")[:40],
            "font_weight": str(item.get("font_weight") or "bold") if str(item.get("font_weight") or "bold") in {"normal", "bold"} else "bold",
            "outline_color": color_value("outline_color", "#000000"),
            "outline_width": max(0.0, min(12.0, _coerce_float(item.get("outline_width")) or 2.0)),
            "shadow_color": color_value("shadow_color", "#000000"),
            "shadow_offset_x": max(-40.0, min(40.0, _coerce_float(item.get("shadow_offset_x")) or 3.0)),
            "shadow_offset_y": max(-40.0, min(40.0, _coerce_float(item.get("shadow_offset_y")) or 3.0)),
            "shadow_blur": max(0.0, min(30.0, _coerce_float(item.get("shadow_blur")) or 4.0)),
            "background_color": color_value("background_color", "#000000"),
            "background_opacity": max(0.0, min(1.0, _coerce_float(item.get("background_opacity")) or 0.0)),
            "background_radius": max(0.0, min(80.0, _coerce_float(item.get("background_radius")) or 0.0)),
            "animation": animation if animation in {"none", "fade", "slide", "scale"} else "fade",
            "start_sec": start, "duration_sec": min(60.0, duration)
        })
    return result


def _reel_image_overlays_from_body(body: dict[str, Any]) -> list[dict[str, Any]]:
    raw = body.get("reel_image_overlays") or []
    if not isinstance(raw, list):
        return []
    result = []
    for item in raw[:8]:
        if not isinstance(item, dict):
            continue
        path = Path(str(item.get("path") or "")).expanduser().resolve()
        if not path.exists() or path.suffix.lower() not in {".png", ".webp", ".jpg", ".jpeg"}:
            continue
        start = max(0.0, _coerce_float(item.get("start_sec")) or 0.0)
        duration = min(60.0, max(0.1, _coerce_float(item.get("duration_sec")) or 3.0))
        x_value = _coerce_float(item.get("x")); y_value = _coerce_float(item.get("y"))
        def color_value(key: str, fallback: str) -> str:
            value = str(item.get(key) or fallback).strip()
            return value if len(value) == 7 and value.startswith("#") else fallback

        result.append({
            "path": str(path),
            "x": max(0.0, min(1.0, x_value if x_value is not None else 0.5)),
            "y": max(0.0, min(1.0, y_value if y_value is not None else 0.5)),
            "width": max(0.05, min(1.0, _coerce_float(item.get("width")) or 0.35)),
            "opacity": max(0.05, min(1.0, _coerce_float(item.get("opacity")) or 1.0)),
            "animation": str(item.get("animation") or "fade") if str(item.get("animation") or "fade") in {"none", "fade", "slide", "scale"} else "fade",
            "start_sec": start,
            "duration_sec": duration,
            "tint_color": color_value("tint_color", "#ffffff"),
            "tint_opacity": max(0.0, min(1.0, _coerce_float(item.get("tint_opacity")) or 0.0)),
            "shadow_color": color_value("shadow_color", "#000000"),
            "shadow_distance": max(0.0, min(40.0, _coerce_float(item.get("shadow_distance")) or 0.0)),
            "shadow_blur": max(0.0, min(40.0, _coerce_float(item.get("shadow_blur")) or 0.0)),
            "shadow_opacity": max(0.0, min(1.0, _coerce_float(item.get("shadow_opacity")) or 0.0)),
            "glow_color": color_value("glow_color", "#ffffff"),
            "glow_blur": max(0.0, min(40.0, _coerce_float(item.get("glow_blur")) or 0.0)),
            "glow_layers": max(0, min(8, int(_coerce_float(item.get("glow_layers")) or 0))),
        })
    return result


def _spherical_landmarks_from_body(body: dict[str, Any]) -> dict[str, dict[str, float]] | None:
    if "spherical_landmarks" not in body:
        return None
    return _sanitize_spherical_landmarks(body.get("spherical_landmarks") or {})


def _camera_role_weights_from_body(body: dict[str, Any]) -> dict[str, float] | None:
    if "camera_role_weights" not in body:
        return None
    return _sanitize_camera_role_weights(body.get("camera_role_weights") or {})


def _spherical_motion_from_body(body: dict[str, Any]) -> bool | None:
    if "spherical_motion" not in body:
        return None
    return bool(body.get("spherical_motion"))


def _fixed_rear_motion_from_body(body: dict[str, Any]) -> bool | None:
    if "fixed_rear_motion" not in body:
        return None
    return bool(body.get("fixed_rear_motion"))


def _spherical_mode_from_body(body: dict[str, Any]) -> str | None:
    if "spherical_mode" not in body:
        return None
    value = str(body.get("spherical_mode") or "automatic").strip().lower()
    return value if value in {"automatic", "directed"} else "automatic"


def _spherical_sweep_from_body(body: dict[str, Any]) -> bool | None:
    if "spherical_sweep" not in body:
        return None
    return bool(body.get("spherical_sweep"))


def _sweep_speed_from_body(body: dict[str, Any]) -> float | None:
    if "sweep_speed_deg_per_sec" not in body:
        return None
    return max(3.0, min(8.0, _optional_float_setting(body.get("sweep_speed_deg_per_sec"), 5.0)))


def _sanitize_camera_role_weights(raw: Any) -> dict[str, float]:
    if not isinstance(raw, dict):
        return {}
    weights: dict[str, float] = {}
    for key in ("360", "handheld", "fixed_rear"):
        if key not in raw:
            continue
        weights[key] = max(0.0, _optional_float_setting(raw.get(key), 0.0))
    return weights


def _sanitize_spherical_landmarks(raw: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(raw, dict):
        return {}
    defaults = {
        "full_stage": {"legacy": "full_stage_yaw", "fov": 120.0},
        "singer": {"legacy": "singer_yaw", "fov": 95.0},
        "drummer": {"legacy": "drummer_yaw", "fov": 95.0},
        "pianist": {"legacy": "pianist_yaw", "fov": 95.0},
        "left": {"legacy": "left_yaw", "fov": 95.0},
        "right": {"legacy": "right_yaw", "fov": 95.0},
        "audience": {"legacy": "audience_yaw", "fov": 95.0},
        "audience_stage_wide": {"legacy": "audience_stage_wide_yaw", "fov": 125.0},
        "planet": {"legacy": "planet_yaw", "fov": 150.0},
    }
    # Additional authored views have stable per-camera keys; never accept
    # arbitrary keys or oversized maps from an untrusted client.
    custom_keys = sorted(key for key in raw if isinstance(key, str) and re.fullmatch(r"custom_([1-9]|1[0-6])", key))
    if len(custom_keys) > 16:
        custom_keys = custom_keys[:16]
    for key in custom_keys:
        defaults[key] = {"legacy": "__unassigned__", "fov": 95.0}
    landmarks: dict[str, dict[str, Any]] = {}
    for key, meta in defaults.items():
        source = raw.get(key)
        if source is None and meta["legacy"] in raw:
            source = {"yaw": raw.get(meta["legacy"])}
        if not isinstance(source, dict):
            continue
        yaw = _optional_degrees(source.get("yaw"))
        if yaw is None:
            continue
        # Persist the same canonical pose used by preview/review/export.
        # Saving raw pitch/FOV here was the remaining preview-to-MP4 drift.
        projection_preset = normalize_projection_preset(source.get("projection_preset"), key)
        pitch = effective_pitch(_optional_float_setting(source.get("pitch"), 0.0), key)
        fov = effective_fov(_optional_float_setting(source.get("fov"), float(meta["fov"])), key, projection_preset)
        roll = effective_roll(_optional_float_setting(source.get("roll"), 0.0), key)
        projection_control = effective_projection_control(source.get("projection_control"))
        weight = max(0.0, _optional_float_setting(source.get("weight"), 1.0))
        landmarks[key] = {
            "yaw": yaw,
            "pitch": pitch,
            "fov": fov,
            "roll": roll,
            "projection_preset": projection_preset,
            "projection_control": projection_control,
            "weight": weight,
            "subject": str(source.get("subject") or key)[:40],
            **({"label": str(source.get("label") or source.get("subject") or key)[:40]} if key.startswith("custom_") else {}),
            "enabled": source.get("enabled", True) is not False,
        }
    return landmarks


def _optional_degrees(value: Any) -> float | None:
    number = _coerce_float(value)
    return None if number is None else round(number % 360.0, 3)


def _optional_float_setting(value: Any, fallback: float) -> float:
    number = _coerce_float(value)
    return fallback if number is None else round(number, 3)


def _coerce_float(value: Any) -> float | None:
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        return number if math.isfinite(number) else None
    text = str(value).strip().replace(" ", "")
    if not text:
        return None
    if "," in text and "." in text:
        text = text.replace(".", "").replace(",", ".") if text.rfind(",") > text.rfind(".") else text.replace(",", "")
    elif "," in text:
        text = text.replace(",", ".")
    try:
        number = float(text)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


# Wide-FOV preview: above this the preview switches to stereographic to
# match the export's wide/tiny-planet rendering (see export._use_stereographic).
def _preview_source_duration(path: Path) -> float:
    try:
        metadata = ffprobe(str(path))
        value = (metadata.get("format") or {}).get("duration")
        return max(0.1, float(value))
    except Exception:
        return 1.0


def _project_audio_trim(project: Project) -> tuple[float, float]:
    master = project.data.get("inputs", {}).get("master") or {}
    duration = 0.0
    try:
        duration = float(master.get("duration") or (master.get("probe") or {}).get("duration") or 0.0)
    except (TypeError, ValueError):
        duration = 0.0
    if duration <= 0 and master.get("path"):
        try:
            duration = _preview_source_duration(Path(str(master["path"])))
        except Exception:
            duration = 0.0
    trim = project.data.get("settings", {}).get("wizard", {}).get("audio_trim") or {}
    try:
        start = max(0.0, float(trim.get("start_sec") or 0.0))
    except (TypeError, ValueError):
        start = 0.0
    try:
        end = float(trim.get("end_sec") or duration or start + 1.0)
    except (TypeError, ValueError):
        end = duration or start + 1.0
    if duration > 0:
        end = min(duration, end)
    if end <= start:
        end = start + 1.0
    return round(start, 6), round(end, 6)


def _enable_cors(app: Flask) -> None:
    @app.after_request
    def add_cors(response: Response) -> Response:
        if "Access-Control-Allow-Origin" in response.headers:
            return response                      # a route's own, narrower policy (Show Studio) stays
        response.headers["Access-Control-Allow-Origin"] = "*"
        response.headers["Access-Control-Allow-Headers"] = "Content-Type, Range"
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
        return response
