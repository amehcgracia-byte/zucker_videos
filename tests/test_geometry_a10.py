from core.geometry_a10 import (_base_rect, concert_perspective_risk, inspect_flat,
                               inspect_spherical, repair_auto_flat, soften_auto_concert_pose)


def test_auto_concert_pose_avoids_demonstrated_steep_ultrawide_combination():
    steep = {"type": "drummer", "subject": "drummer", "yaw": 260.9,
             "pitch": -45, "fov": 170, "projection_preset": "ultrawide"}
    stage = {"type": "full_stage", "yaw": 193.7, "pitch": -24,
             "fov": 170, "projection_preset": "ultrawide"}
    right = {"type": "right", "yaw": 214.5, "pitch": -15.9,
             "fov": 70, "projection_preset": "linear"}
    assert concert_perspective_risk(steep)
    assert not concert_perspective_risk(stage)
    assert not concert_perspective_risk(right)
    replacement, reason = soften_auto_concert_pose(steep)
    assert replacement is not steep and reason == "reduced_automatic_perspective"
    assert (replacement["type"], replacement["fov"], replacement["pitch"]) == ("drummer", 140, -30)
    assert steep["pitch"] == -45  # Saved landmark is not rewritten.
    assert soften_auto_concert_pose(steep, musical_subject="drummer") == (steep, "musical_evidence")
    assert soften_auto_concert_pose(right) == (right, "none")


def test_four_by_three_framing_clamps_before_export_aspect_crop():
    segment = {"flat_framing": {"zoom": 2.0, "x": .1, "y": .1}}
    left, top, width, height = _base_rect(segment, 1440, 1080, 16 / 9)
    assert (left, top, width, height) == (0.0, .0625, .5, .375)


def test_combined_crop_and_pan_is_checked_at_every_output_frame():
    segment = {"duration_sec": 2.0, "flat_framing": {"zoom": 1.5, "x": .9, "y": .5},
               "motion": {"type": "ken_burns", "movement": "pan_right_center",
                          "zoom_start": 1.14, "zoom_end": 1.14,
                          "pan_x_start": -.2, "pan_x_end": 1.2,
                          "pan_y_start": .5, "pan_y_end": .5,
                          "enforce_top_edge": False}}
    result = inspect_flat(segment, source_width=1920, source_height=1080)
    assert result["sampled_frames"] == 61
    assert not result["safe"]
    assert "trajectory_out_of_bounds" in result["failures"]


def test_automatic_trajectory_reduces_amplitude_without_changing_timing():
    segment = {"duration_sec": 2.0, "master_start_sec": 12.0, "clip_start_sec": 5.0,
               "motion_enabled": True,
               "motion": {"type": "ken_burns", "movement": "pan_right_center",
                          "zoom_start": 1.14, "zoom_end": 1.14,
                          "pan_x_start": -.2, "pan_x_end": 1.2,
                          "pan_y_start": .5, "pan_y_end": .5,
                          "enforce_top_edge": False}}
    fixed, report = repair_auto_flat(segment)
    assert report["safe"]
    assert report["action"] in {"reduced_amplitude", "rejected_motion"}
    assert (fixed["master_start_sec"], fixed["clip_start_sec"], fixed["duration_sec"]) == (12.0, 5.0, 2.0)


def test_edge_subject_never_justifies_aggressive_zoom():
    segment = {"duration_sec": 3.0, "motion_enabled": True,
               "motion": {"type": "ken_burns", "movement": "zoom_in_center",
                          "zoom_start": 1.0, "zoom_end": 1.38,
                          "pan_x_start": .5, "pan_x_end": .5,
                          "pan_y_start": .5, "pan_y_end": .5,
                          "lock_target": True, "target_x": .5, "target_y": .5,
                          "subject_confidence": .9, "enforce_top_edge": False}}
    box = {"x1": .05, "y1": .08, "x2": .4, "y2": .6}
    fixed, report = repair_auto_flat(segment, subject_box=box)
    assert report["safe"]
    assert fixed["motion"]["zoom_end"] < 1.38


def test_no_verified_box_means_no_invented_subject_position():
    segment = {"duration_sec": 1.0, "motion": {"type": "ken_burns",
               "movement": "full_static", "zoom_start": 1.0, "zoom_end": 1.0,
               "pan_x_start": .5, "pan_x_end": .5, "pan_y_start": .5,
               "pan_y_end": .5, "subject_confidence": .2,
               "enforce_top_edge": False}}
    result = inspect_flat(segment, subject_box={"x1": 0, "y1": 0, "x2": .2, "y2": .3})
    assert result["safe"]
    assert result["subject_evidence"] == "unavailable"


def test_legacy_top_edge_expression_outside_crop_space_is_rejected():
    segment = {"duration_sec": 2.0, "motion": {"type": "ken_burns",
               "movement": "pan_down_center", "zoom_start": 1.14, "zoom_end": 1.14,
               "pan_x_start": .5, "pan_x_end": .5,
               "pan_y_start": .4, "pan_y_end": .6}}
    result = inspect_flat(segment)
    assert "trajectory_out_of_bounds" in result["failures"]
    repaired, report = repair_auto_flat(segment)
    assert report["action"] == "rejected_motion"
    assert report["safe"]
    assert repaired["motion_enabled"] is False


def test_extreme_spherical_curve_and_direction_change_remain_finite():
    segment = {"projection": "equirect", "duration_sec": 3.0,
               "spherical_shot": {"type": "recorded_move", "yaw": 350, "pitch": 40, "fov": 40,
                                  "curve": [{"t": 0, "yaw": 350, "pitch": 40, "fov": 40},
                                            {"t": 1, "yaw": 10, "pitch": -40, "fov": 100},
                                            {"t": 2, "yaw": 345, "pitch": 40, "fov": 60},
                                            {"t": 3, "yaw": 20, "pitch": 0, "fov": 90}]}}
    result = inspect_spherical(segment)
    assert result["safe"]
    assert result["coverage"] == "full_sphere"
    assert result["sampled_frames"] == 91
    assert 30 <= result["min_fov"] <= result["max_fov"] <= 110
