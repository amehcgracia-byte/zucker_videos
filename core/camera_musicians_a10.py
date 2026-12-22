"""Project-owned musician declarations; no automatic identity or playing claim."""
from __future__ import annotations

import re
from typing import Any

VERSION = 1
_ID = re.compile(r"m_[a-f0-9]{12}\Z")
_SLOT = re.compile(r"(?:full_stage|singer|drummer|pianist|left|right|audience|custom_(?:[1-9]|1[0-6]))\Z")


def validate_camera_musicians(value: Any, sources: set[str]) -> dict[str, Any]:
    """Validate separately from detector evidence and legacy camera_subjects."""
    if not isinstance(value, dict) or set(value) != {"version", "musicians", "cameras", "views"} or value["version"] != VERSION:
        raise ValueError("Invalid musician assignment profile")
    roster, cameras, views = value["musicians"], value["cameras"], value["views"]
    if not isinstance(roster, list) or len(roster) > 200 or not isinstance(cameras, dict) or not isinstance(views, dict):
        raise ValueError("Invalid musician assignment collections")
    if set(cameras) - sources or set(views) - sources:
        raise ValueError("Musician assignments require registered cameras")
    people = {}
    for item in roster:
        if not isinstance(item, dict) or set(item) != {"id", "name", "instrument"}:
            raise ValueError("Invalid musician")
        ident, name, instrument = item["id"], item["name"], item["instrument"]
        if not isinstance(ident, str) or not _ID.fullmatch(ident) or ident in people or not isinstance(name, str) or not 1 <= len(name.strip()) <= 80 or not isinstance(instrument, str) or len(instrument) > 80:
            raise ValueError("Invalid musician identity or label")
        people[ident] = {"id": ident, "name": name.strip(), "instrument": instrument.strip()}
    def ids(items: Any) -> list[str]:
        if not isinstance(items, list) or len(items) > len(people) or any(not isinstance(x, str) or x not in people for x in items) or len(set(items)) != len(items):
            raise ValueError("Unknown or duplicate musician selection")
        return list(items)
    clean_cameras = {path: ids(items) for path, items in cameras.items() if isinstance(path, str)}
    if len(clean_cameras) != len(cameras):
        raise ValueError("Invalid camera path")
    clean_views = {}
    for path, slots in views.items():
        if not isinstance(path, str) or not isinstance(slots, dict) or len(slots) > 23:
            raise ValueError("Invalid 360 view assignments")
        clean_views[path] = {}
        for slot, items in slots.items():
            if not isinstance(slot, str) or not _SLOT.fullmatch(slot):
                raise ValueError("Unknown 360 view")
            selected = ids(items)
            if set(selected) - set(clean_cameras.get(path, [])):
                raise ValueError("360 view musicians must be visible in that camera")
            clean_views[path][slot] = selected
    return {"version": VERSION, "musicians": list(people.values()), "cameras": clean_cameras, "views": clean_views}


def manual_candidates(profile: dict[str, Any], camera: str, *, slot: str | None = None) -> dict[str, Any]:
    """Return operator-declared candidates, never a verified person match."""
    camera_ids = profile.get("cameras", {}).get(camera, [])
    slots = profile.get("views", {}).get(camera, {})
    has_view = slot is not None and slot in slots
    selected = slots[slot] if has_view else camera_ids
    return {"candidate_ids": list(selected), "evidence": "manual_view" if has_view else "manual_camera",
            "identity_confidence": None, "playing": None, "selection_used": False}
