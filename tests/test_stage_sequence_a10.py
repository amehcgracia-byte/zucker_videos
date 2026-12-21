from core import stage_sequence_a10 as stage
from core.stages.edit import _youtube_multicam_plan, validate_plan_camera_source_consistency


def _option(name, camera, kind, quality, view="wide"):
    return {"source_id": name, "camera_id": camera, "camera_type": kind,
            "quality": quality, "composition": {"view": view}}


def test_quality_can_keep_same_camera_and_worse_alternative_cannot_force_cut():
    strong = _option("a", "a", "360", .95)
    weak = _option("b", "b", "handheld", .2)
    winner, rows = stage.choose([strong, weak], [strong], {"a": 5, "b": 5},
                                {"a": .5, "b": .5}, 5, 5, stage.configuration(None))
    assert winner is strong
    assert rows[0]["candidate"] is strong


def test_consecutive_flat_and_spherical_are_both_possible():
    config = stage.configuration(None)
    for kind in ("handheld", "360"):
        best = _option("a", "a", kind, .95)
        other = _option("b", "b", "360" if kind != "360" else "handheld", .1)
        history = [best]
        for start in (5, 10, 15):
            selected, _ = stage.choose([best, other], history, {"a": start, "b": 0},
                                       {"a": .5, "b": .5}, start, 5, config)
            assert selected == best
            history.append(best)


def test_visual_similarity_penalty_respects_evidenced_reason_and_decay():
    config = stage.configuration({"a10_stage": {"recent_composition_penalty": .5}})
    candidate = _option("a", "a", "360", .8, "singer")
    candidate["composition"].update({"x": .5, "y": .5, "scale": 1.4})
    prior = {**candidate, "target_start_sec": 0}
    fresh = stage.score_candidate(candidate, [prior], {"a": 5}, {"a": 1}, 5, 5, config)
    distant = stage.score_candidate(candidate, [prior], {"a": 5}, {"a": 1}, 100, 5, config)
    justified = stage.score_candidate({**candidate, "musical_reason_evidence": "confirmed"},
                                      [prior], {"a": 5}, {"a": 1}, 5, 5, config)
    assert fresh["components"]["composition"] < distant["components"]["composition"] < 0
    assert justified["components"]["composition"] == 0


def test_spherical_similarity_wraps_at_full_turn_and_unknown_flat_view_is_not_invented():
    left = _option("a", "a", "360", .8)
    right = _option("a", "a", "360", .8)
    left["composition"].update(x=.99, y=.5, scale=1.0)
    right["composition"].update(x=.01, y=.5, scale=1.0)
    assert stage.composition_similarity(left, right) > .9
    assert stage.composition_similarity(_option("a", "a", "flat", .8),
                                        _option("a", "a", "flat", .8)) == 0


def test_trace_contains_candidate_intervals_without_private_paths():
    options = [_option("safe-id-a", "a", "360", .9), _option("safe-id-b", "b", "flat", .7)]
    for option in options:
        option.update(source_start_sec=10, source_end_sec=15)
    chosen, rows = stage.choose(options, [], {}, {"a": .5, "b": .5}, 20, 5, stage.configuration(None))
    record = stage.trace_record("shot-1", "phrase-0", 20, 25, rows, chosen, 10, 15,
                                {"motion": {"source_path": "/private/file.mp4", "yaw": 12}},
                                stage.configuration(None))
    assert len(record["candidates"]) == 2
    assert all(row["source_interval_sec"] == [10, 15] for row in record["candidates"])
    assert "/private" not in str(record)
    assert record["movement"]["motion"]["yaw"] == 12


def test_stage_trace_and_timing_are_reproducible_without_rendering():
    coverage = {"platform": "youtube", "window": {"title": "Test", "start_sec": 0.0, "duration_sec": 24.0},
                "sources": [
                    {"path": "/private/owner/a.mp4", "camera_id": "a", "camera_role": "handheld",
                     "offset_sec": 0.0, "duration_sec": 24.0},
                    {"path": "/private/owner/b.mp4", "camera_id": "b", "camera_role": "handheld",
                     "offset_sec": 0.0, "duration_sec": 24.0},
                ]}
    beats = {"bars_sec": list(range(0, 25, 2)), "sections_sec": [12.0]}
    first = _youtube_multicam_plan(coverage, beats)
    second = _youtube_multicam_plan(coverage, beats)
    assert first["decision_trace_digest"] == second["decision_trace_digest"]
    assert first["decision_trace"] == second["decision_trace"]
    assert len(first["decision_trace"]) == len(first["segments"])
    assert "/private/owner" not in str(first["decision_trace"])
    validate_plan_camera_source_consistency(first, sources=coverage["sources"])
    segments = first["segments"]
    assert abs(float(segments[0]["master_start_sec"])) < 1e-6
    for previous, current in zip(segments, segments[1:]):
        assert abs(previous["master_start_sec"] + previous["duration_sec"] - current["master_start_sec"]) < 1e-5
    assert abs(segments[-1]["master_start_sec"] + segments[-1]["duration_sec"] - 24.0) < 1e-5
    assert all(row["source"]["interval_sec"][1] >= row["source"]["interval_sec"][0]
               for row in first["decision_trace"])
