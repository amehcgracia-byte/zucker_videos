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

def effective(project, segment):
    """Use the same camera classification as the editor, not a filename guess
    independent of it. Explicit False is an authored opt-out."""
    from core.camera_types import kind
    return bool(not segment.get("placeholder") and
                kind(project, segment) == "moving" and
                segment.get("stabilization", True) is True)

def resolved(project, segment):
    return {**segment, "stabilization": effective(project, segment)}
