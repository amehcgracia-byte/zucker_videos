import concurrent.futures
from pathlib import Path

from core import musician_evidence_a10 as evidence
from core import stage_sequence_a10 as stage
from core.stages.edit import _reel_promo_plan_pass


def _obs():
    return [
        {"observation_id": "a0", "time_sec": 0.0, "box": [.10, .1, .28, .8], "confidence": .95},
        {"observation_id": "b0", "time_sec": 0.0, "box": [.70, .1, .88, .8], "confidence": .92},
        {"observation_id": "a1", "time_sec": 1.0, "box": [.12, .1, .30, .8], "confidence": .94},
        {"observation_id": "b1", "time_sec": 1.0, "box": [.68, .1, .86, .8], "confidence": .91},
        {"observation_id": "a2", "time_sec": 2.5, "box": [.13, .1, .31, .8], "confidence": .93},
    ]


def test_two_people_stay_distinct_and_survive_short_occlusion():
    rows = evidence.track(_obs(), "wide")["observations"]
    assert rows[0]["identity_id"] is None and rows[1]["identity_id"] is None
    assert rows[2]["identity_id"] == "wide:person-001"
    assert rows[3]["identity_id"] == "wide:person-002"
    assert rows[2]["identity_confidence"] >= .65
    assert rows[3]["identity_confidence"] >= .65
    assert rows[2]["box"] != rows[3]["box"]
    assert rows[4]["identity_id"] == rows[2]["identity_id"]
    assert evidence.identity_for_window({"observations": rows}, 0, 2)["reason"] == "multiple_people"


def test_stage_rejects_unvalidated_profile_even_with_strong_local_track():
    profile = evidence.track(_obs(), "wide")
    assert evidence.stage_identity_for_window(profile, 1, 2)["reason"] == "profile_unvalidated"
    profile["validated_for_stage"] = True
    # Both people are in the frame, so Stage still avoids a forced protagonist.
    assert evidence.stage_identity_for_window(profile, 1, 2)["reason"] == "multiple_people"
    one = evidence.track([row for row in _obs() if row["observation_id"].startswith("a")], "wide")
    one["validated_for_stage"] = True
    assert evidence.stage_identity_for_window(one, 1, 2)["identity_id"] == "wide:person-001"
    assert evidence.push_identity_for_window(one, 1, 2)["identity_id"] == "wide:person-001"
    assert evidence.push_identity_for_window(one, 1, 2)["selection_used"] is False


def test_push_reads_shared_profile_without_changing_its_planner():
    profile = evidence.track([row for row in _obs() if row["observation_id"].startswith("a")], "wide")
    source = {"path": "/authorized/original.mp4", "source_path": "/authorized/original.mp4",
              "camera_id": "wide", "duration_sec": 20.0}
    coverage = {"platform": "reel", "window": {"start_sec": 0, "duration_sec": 20},
                "single_source_reel": True, "sources": [source]}
    settings = {"wizard": {"smart_loop": False, "reel_duration_sec": 20}}
    before = _reel_promo_plan_pass(coverage, {}, settings, None, check_damage=False)
    coverage["sources"] = [{**source, "musician_evidence": profile}]
    after = _reel_promo_plan_pass(coverage, {}, settings, None, check_damage=False)
    assert after["segments"][0]["musician_evidence"]["identity_id"] == "wide:person-001"
    assert after["segments"][0]["musician_evidence"]["selection_used"] is False
    stripped = [{key: value for key, value in row.items() if key != "musician_evidence"}
                for row in after["segments"]]
    assert stripped == before["segments"]


def test_ambiguous_crossing_stays_unknown_and_cameras_never_auto_merge():
    rows = _obs()[:2] + [{"observation_id": "middle", "time_sec": 1.0,
                           "box": [.43, .1, .57, .8], "confidence": .95}]
    profile = evidence.track(rows, "one")
    assert profile["observations"][-1]["identity_id"] is None
    other = evidence.track(_obs(), "two")
    assert profile["cross_camera_links"] == other["cross_camera_links"] == []
    assert other["observations"][2]["identity_id"] != "one:person-001"


def test_long_tracking_gap_does_not_invent_a_new_identity():
    rows = _obs()[:2] + _obs()[2:4] + [{"observation_id": "return", "time_sec": 8.0,
                                        "box": [.12, .1, .30, .8], "confidence": .95}]
    profile = evidence.track(rows, "wide")
    assert profile["observations"][-1]["association"] == "unresolved_after_gap"
    assert profile["observations"][-1]["identity_id"] is None


def test_existing_global_cache_reuses_across_reopen_project_and_stage_push(tmp_path: Path):
    source = tmp_path / "original.mp4"
    source.write_bytes(b"real-source-signature-for-cache-test")
    cache = tmp_path / "Cache"
    calls = []

    def compute():
        calls.append(1)
        return _obs()

    params = {"sample_fps": 1.0}
    first, hit1 = evidence.load_or_compute(source, "wide", "ssd-v1", params, compute, cache_root=cache)
    second, hit2 = evidence.load_or_compute(source, "wide", "ssd-v1", params, compute, cache_root=cache)
    # A different project and Push use the same source content and analysis contract.
    third, hit3 = evidence.load_or_compute(source, "wide", "ssd-v1", params, compute, cache_root=cache)
    assert (hit1, hit2, hit3) == (False, True, True)
    assert first == second == third and len(calls) == 1
    assert evidence.cache_path(source, "wide", "ssd-v1", params, cache_root=cache).is_file()


def test_selective_invalidation_and_editorial_changes(tmp_path: Path):
    source = tmp_path / "original.mp4"
    source.write_bytes(b"one")
    cache = tmp_path / "Cache"
    calls = []

    def compute():
        calls.append(1)
        return _obs()

    args = (source, "wide", "ssd-v1")
    evidence.load_or_compute(*args, {"sample_fps": 1}, compute, cache_root=cache)
    # A cut or editorial score parameter does not alter source analysis.
    evidence.load_or_compute(*args, {"sample_fps": 1}, compute, cache_root=cache)
    assert len(calls) == 1
    evidence.load_or_compute(*args, {"sample_fps": 2}, compute, cache_root=cache)
    evidence.load_or_compute(source, "wide", "ssd-v2", {"sample_fps": 1}, compute, cache_root=cache)
    source.write_bytes(b"changed source")
    evidence.load_or_compute(*args, {"sample_fps": 1}, compute, cache_root=cache)
    assert len(calls) == 4


def test_verified_content_id_reuses_after_source_move(tmp_path: Path):
    import hashlib
    source_a = tmp_path / "first.mp4"
    source_b = tmp_path / "moved.mp4"
    source_a.write_bytes(b"same media")
    source_b.write_bytes(b"same media")
    calls = []

    def compute():
        calls.append(1)
        return _obs()

    digest = hashlib.sha256(b"same media").hexdigest()
    for source in (source_a, source_b):
        evidence.load_or_compute(source, "wide", "ssd-v1", {}, compute,
                                 content_id=digest, cache_root=tmp_path / "Cache")
    assert len(calls) == 1


def test_same_key_concurrency_runs_analysis_once(tmp_path: Path):
    import time
    source = tmp_path / "source.mp4"
    source.write_bytes(b"source")
    calls = []

    def compute():
        calls.append(1)
        time.sleep(.05)
        return _obs()

    def run(_):
        return evidence.load_or_compute(source, "wide", "ssd-v1", {}, compute, cache_root=tmp_path / "Cache")

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(run, range(4)))
    assert len(calls) == 1
    assert sum(hit for _, hit in results) == 3


def test_stage_penalty_is_soft_and_requires_confident_identity():
    config = stage.configuration({"a10_stage": {"identity_repeat_penalty": .24}})
    a = {"source_id": "a", "camera_id": "a", "camera_type": "flat", "quality": .82,
         "identity_id": "one", "identity_confidence": .9}
    b = {"source_id": "b", "camera_id": "b", "camera_type": "flat", "quality": .80,
         "identity_id": "two", "identity_confidence": .9}
    history = [{**a, "target_start_sec": i * 3} for i in range(5)]
    winner, rows = stage.choose([a, b], history, {"a": 15, "b": 15},
                                {"a": .5, "b": .5}, 15, 3, config)
    assert winner is b
    assert next(row for row in rows if row["candidate"] is a)["components"]["identity_repeat"] < 0
    justified = stage.score_candidate({**a, "musical_reason_evidence": "confirmed"},
                                      history, {"a": 15, "b": 15}, {"a": .5, "b": .5}, 15, 3, config)
    assert justified["components"]["identity_repeat"] == 0
    unknown = stage.score_candidate({**a, "identity_confidence": .3}, history,
                                    {"a": 15, "b": 15}, {"a": .5, "b": .5}, 15, 3, config)
    assert unknown["components"]["identity_repeat"] == 0
    exceptional = {**a, "quality": .98}
    weak_other = {**b, "quality": .2}
    winner, _ = stage.choose([exceptional, weak_other], history, {"a": 15, "b": 15},
                             {"a": .5, "b": .5}, 15, 3, config)
    assert winner is exceptional


def test_instrument_visibility_does_not_imply_playing_or_solo():
    visible = evidence.instrument_event(instrument="saxophone", visible_confidence=.9,
                                        identity_id="cam:person-001", association_confidence=.8,
                                        playing_visual_confidence=.9)
    assert visible["identity_id"] == "cam:person-001"
    assert not visible["active_playing_supported"] and not visible["solo_supported"]
    uncertain = evidence.instrument_event(instrument="bass", visible_confidence=.7,
                                          identity_id="cam:person-002", association_confidence=.3,
                                          playing_visual_confidence=.9, audio_support=True)
    assert uncertain["identity_id"] is None
    assert not uncertain["active_playing_supported"]


def test_screen_time_penalty_needs_two_verified_people_and_sufficient_history():
    config = stage.configuration(None)
    person_a = {"source_id": "a", "camera_id": "a", "camera_type": "flat",
                "identity_id": "one", "identity_confidence": .9, "quality": .8}
    history = [{**person_a, "source_start_sec": i * 3, "source_end_sec": i * 3 + 3}
               for i in range(4)]
    solo = stage.score_candidate(person_a, history, {"a": 12}, {"a": 1}, 12, 3, config)
    assert solo["components"]["identity_dominance"] == 0
    history.append({**person_a, "identity_id": "two", "source_start_sec": 12, "source_end_sec": 15})
    dominant = stage.score_candidate(person_a, history, {"a": 15}, {"a": 1}, 15, 3, config)
    assert dominant["components"]["identity_dominance"] < 0
    reason = stage.score_candidate({**person_a, "musical_reason_evidence": "confirmed"},
                                   history, {"a": 15}, {"a": 1}, 15, 3, config)
    assert reason["components"]["identity_dominance"] == 0


def test_screen_time_counts_contiguous_appearances_and_unknown_separately():
    shots = [
        {"start_sec": 0, "duration_sec": 2, "identity_id": "one", "identity_confidence": .9},
        {"start_sec": 2, "duration_sec": 2, "identity_id": "one", "identity_confidence": .9},
        {"start_sec": 4, "duration_sec": 2, "identity_id": "two", "identity_confidence": .8},
        {"start_sec": 6, "duration_sec": 2, "identity_id": "one", "identity_confidence": .2},
    ]
    result = evidence.screen_time(shots)
    assert result["per_identity"]["one"]["seconds"] == 4
    assert result["per_identity"]["one"]["appearances"] == 1
    assert result["per_identity"]["two"]["seconds_since_last_appearance"] == 2
    assert result["known_screen_seconds"] == 6
    assert result["unknown_screen_seconds"] == 2
