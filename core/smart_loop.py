"""Conservative musical loop selection for Push."""

import math
from statistics import median


def select_loop_window(start, duration, analysis):
    """Find complete four-beat groups inside the selected audio window."""
    start = float(start)
    duration = float(duration)
    end = start + duration

    if not analysis.get("tempo") or duration <= 0:
        return None

    beats = sorted(set(
        float(b) for b in analysis.get("beats_sec", [])
        if math.isfinite(float(b)) and start <= float(b) <= end
    ))

    if len(beats) < 9:
        return None

    period = median(
        b - a for a, b in zip(beats, beats[1:])
    )

    if period <= 0:
        return None

    tolerance = min(4.0, duration * 0.10)
    minimum = duration - tolerance
    candidates = []

    for i, left in enumerate(beats):
        if left - start > tolerance:
            break

        for j in range(i + 8, len(beats), 4):
            right = beats[j]
            length = right - left

            if length < minimum:
                continue

            expected = (j - i) * period
            rhythm_error = abs(length - expected) / expected

            if rhythm_error > 0.05:
                continue

            score = (
                abs(duration - length) / duration
                + 0.5 * (left - start) / duration
                + rhythm_error
            )

            candidates.append((score, left, length, j - i))

    if not candidates:
        return None

    _, left, length, count = min(candidates)

    return {
        "start_sec": round(left, 6),
        "duration_sec": round(length, 6),
        "end_sec": round(left + length, 6),
        "beat_count": count,
        "method": "rhythmic_loop_v1",
    }
