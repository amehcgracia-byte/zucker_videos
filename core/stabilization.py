"""Explicit opt-in camera shake correction, independent of authored movement."""
FILTER = "deshake=rx=16:ry=16:edge=mirror:blocksize=8:contrast=40:search=less"
RECIPE = "deshake-v1"

def filtergraph(segment):
    if not segment or segment.get("stabilization") is not True:
        return None
    if segment.get("spherical_shot") or segment.get("projection") not in (None, "", "flat"):
        raise ValueError("Stabilization is only available for flat moving cameras")
    return FILTER

def identity(segment):
    return {"stabilization": RECIPE} if filtergraph(segment) else {}

def _has_jitter(translations):
    """Detect alternating displacement rather than steady camera travel."""
    import numpy as np

    values = np.asarray(translations, dtype=float)

    if len(values) < 8:
        return False

    acceleration = np.diff(values, axis=0)
    magnitude = np.linalg.norm(acceleration, axis=1)

    return bool(
        np.median(magnitude) >= 0.65
        and np.percentile(magnitude, 75) >= 1.0
    )


def measured_shake(segment):
    """Bounded global motion estimate on reduced-resolution frames."""
    import cv2
    import numpy as np
    from pathlib import Path

    path = segment.get("clip_path")

    if not path or not Path(path).is_file():
        return False

    cap = cv2.VideoCapture(str(path))

    try:
        if not cap.isOpened():
            return False

        start = max(0.0, float(segment.get("clip_start_sec") or 0))
        duration = max(0.0, float(segment.get("duration_sec") or 0))

        if duration < 0.5:
            return False

        fps = cap.get(cv2.CAP_PROP_FPS)

        if not fps or fps <= 0:
            return False

        cap.set(cv2.CAP_PROP_POS_MSEC, start * 1000)

        previous = None
        translations = []

        count = min(48, int(duration * fps))

        for _ in range(count):
            ok, frame = cap.read()

            if not ok:
                break

            height, width = frame.shape[:2]

            gray = cv2.cvtColor(
                cv2.resize(
                    frame,
                    (320, max(2, round(height * 320 / width))),
                    interpolation=cv2.INTER_AREA
                ),
                cv2.COLOR_BGR2GRAY
            )

            if previous is not None:
                points = cv2.goodFeaturesToTrack(
                    previous,
                    maxCorners=120,
                    qualityLevel=0.02,
                    minDistance=8
                )

                if points is not None and len(points) >= 12:
                    moved, status, _ = cv2.calcOpticalFlowPyrLK(
                        previous, gray, points, None
                    )

                    if moved is not None and status is not None:
                        mask = status.reshape(-1).astype(bool)
                        before = points[mask]
                        after = moved[mask]

                        if len(before) >= 12:
                            matrix, inliers = cv2.estimateAffinePartial2D(
                                before,
                                after,
                                method=cv2.RANSAC,
                                ransacReprojThreshold=1.5
                            )

                            if (
                                matrix is not None
                                and inliers is not None
                                and float(np.mean(inliers)) >= 0.65
                            ):
                                translations.append(matrix[:, 2])

            previous = gray

        return _has_jitter(translations)

    except (cv2.error, ValueError, OSError):
        return False

    finally:
        cap.release()


def effective(project, segment):
    from core.camera_types import kind

    if segment.get("placeholder") or segment.get("media_kind") == "photo":
        return False

    if segment.get("spherical_shot"):
        return False

    if segment.get("projection") not in (None, "", "flat"):
        return False

    if kind(project, segment) != "moving":
        return False

    explicit = segment.get("stabilization")

    if explicit is False:
        return False

    if explicit is True:
        return True

    return measured_shake(segment)


def resolved(project, segment):
    return {**segment, "stabilization": effective(project, segment)}
