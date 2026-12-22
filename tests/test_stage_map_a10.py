from core.stage_map_a10 import (VERSION, contextual_links, detection_reason,
                                load_or_compute_context, project_x, stage_zone)


def _row(camera, time_sec, suffix, x, anchor):
    return {"observation_id": f"{camera}:{time_sec}:{suffix}", "camera_id": camera,
            "time_sec": time_sec, "box": [x, .2, x + .1, .8],
            "confidence": .9, "local_anchor": anchor}


def test_dynamic_zones_and_occlusion_are_not_fixed_identities():
    assert stage_zone(.1) == "left" and stage_zone(.8) == "right"
    assert stage_zone(None) == "unknown"
    h = [[1, 0, 0], [0, 1, 0], [0, 0, 1]]
    rows = [_row("sphere", 0, "a", .1, "A"), _row("flat", 0, "a", .1, "B"),
            _row("sphere", 1, "a", .7, "A"), _row("flat", 1, "a", .7, "B")]
    result = contextual_links(rows, {0: {"validated": True, "inliers": 20, "homography": h},
                                     1: {"validated": True, "inliers": 20, "homography": h}},
                              source_camera="sphere", reference_camera="flat")
    assert result["version"] == VERSION and result["validated_for_stage"] is False
    assert len(result["cross_camera_links"]) == 1
    assert result["cross_camera_links"][0]["selection_used"] is False
    zones = [row["zone"] for row in result["observations"] if row["camera_id"] == "sphere"]
    assert zones == ["left", "right"]
    assert project_x([.1, .2, .2, .8], [[0, 0, 0], [0, 0, 0], [0, 0, 0]]) is None


def test_one_frame_bad_geometry_or_ambiguous_people_do_not_link():
    h = [[1, 0, 0], [0, 1, 0], [0, 0, 1]]
    rows = [_row("sphere", 0, "a", .4, "A"), _row("flat", 0, "a", .4, "B")]
    args = {0: {"validated": True, "inliers": 20, "homography": h}}
    assert contextual_links(rows, args, source_camera="sphere", reference_camera="flat")["cross_camera_links"] == []
    rows += [_row("sphere", 1, "a", .4, "A"), _row("flat", 1, "a", .4, "B"),
             _row("flat", 1, "b", .44, "C")]
    args[1] = {"validated": True, "inliers": 20, "homography": h}
    assert contextual_links(rows, args, source_camera="sphere", reference_camera="flat")["cross_camera_links"] == []
    args[0]["validated"] = False
    assert contextual_links(rows[:-1], args, source_camera="sphere", reference_camera="flat")["cross_camera_links"] == []


def test_context_uses_versioned_existing_cache_namespace(tmp_path):
    calls = []

    def compute():
        calls.append(1)
        return {"version": VERSION, "validated_for_stage": False, "observations": [],
                "cross_camera_links": []}

    one, hit = load_or_compute_context({"source": "abc", "parameters": 1}, compute, cache_root=tmp_path)
    two, hit2 = load_or_compute_context({"source": "abc", "parameters": 1}, compute, cache_root=tmp_path)
    assert (hit, hit2) == (False, True) and one == two and len(calls) == 1
    assert len(list((tmp_path / "musician_evidence").glob("stage-map-*.json"))) == 1
    _, altered_hit = load_or_compute_context({"source": "abc", "parameters": 2}, compute, cache_root=tmp_path)
    assert altered_hit is False and len(calls) == 2


def test_adaptive_policy_only_rechecks_when_evidence_changes():
    assert detection_reason(first_frame=True) == "first_frame"
    assert detection_reason(unknown_person=True) == "unknown_person"
    assert detection_reason(composition_changed=True) == "composition_changed"
    assert detection_reason(track_lost=True) == "track_lost"
    assert detection_reason(evidence_conflict=True) == "evidence_conflict"
    assert detection_reason(confidence=.64) == "low_confidence"
    assert detection_reason(seconds_since_detection=2.0) == "refresh_interval"
    assert detection_reason(confidence=.9, seconds_since_detection=1.0) is None
