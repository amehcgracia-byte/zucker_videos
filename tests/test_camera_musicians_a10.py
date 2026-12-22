import pytest

from core.camera_musicians_a10 import manual_candidates, validate_camera_musicians


def profile():
    return {"version": 1,
            "musicians": [{"id": "m_aaaaaaaaaaaa", "name": "Alex", "instrument": "Guitar"},
                          {"id": "m_bbbbbbbbbbbb", "name": "Sam", "instrument": "Drums"}],
            "cameras": {"/media/a.mp4": ["m_aaaaaaaaaaaa", "m_bbbbbbbbbbbb"]},
            "views": {"/media/a.mp4": {"custom_1": ["m_bbbbbbbbbbbb"]}}}


def test_multiple_people_and_view_are_declarations_only():
    saved = validate_camera_musicians(profile(), {"/media/a.mp4"})
    assert len(saved["cameras"]["/media/a.mp4"]) == 2
    assert manual_candidates(saved, "/media/a.mp4")["candidate_ids"] == ["m_aaaaaaaaaaaa", "m_bbbbbbbbbbbb"]
    view = manual_candidates(saved, "/media/a.mp4", slot="custom_1")
    assert view["candidate_ids"] == ["m_bbbbbbbbbbbb"]
    assert view["identity_confidence"] is None and view["playing"] is None and view["selection_used"] is False


@pytest.mark.parametrize("change", [
    lambda p: p["cameras"].update({"/unknown.mp4": []}),
    lambda p: p["views"]["/media/a.mp4"].update({"bad_slot": []}),
    lambda p: p["views"]["/media/a.mp4"].update({"custom_1": ["m_cccccccccccc"]}),
    lambda p: p["musicians"].append({"id": "m_aaaaaaaaaaaa", "name": "Duplicate", "instrument": ""}),
])
def test_bad_or_unregistered_assignments_rejected(change):
    p = profile()
    change(p)
    with pytest.raises(ValueError):
        validate_camera_musicians(p, {"/media/a.mp4"})


def test_old_project_and_no_identification_remain_valid():
    empty = {"version": 1, "musicians": [], "cameras": {"/media/a.mp4": []}, "views": {}}
    assert validate_camera_musicians(empty, {"/media/a.mp4"}) == empty
    assert manual_candidates(empty, "/media/a.mp4")["candidate_ids"] == []
