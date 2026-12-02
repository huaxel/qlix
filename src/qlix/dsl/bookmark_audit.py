"""Collect existing-bookmark dependencies without inspecting saved selection state."""

from dataclasses import dataclass

from .spec import ApplyBookmarkActionSpec, FrontendSpec


@dataclass(frozen=True)
class BookmarkUse:
    """One bookmark ID and its stable spec location."""

    location: str
    bookmark_id: str


def collect_bookmarks(spec: FrontendSpec) -> list[BookmarkUse]:
    """Collect bookmark references in declaration order, preserving repeated uses."""
    return [
        BookmarkUse(
            f"sheets.{sheet_key}.objects.{object_key}.button_actions[{index}].bookmark_id",
            action.bookmark_id,
        )
        for sheet_key, sheet in spec.sheets.items()
        for object_key, obj in sheet.resolved_objects()
        for index, action in enumerate(obj.button_actions or [])
        if isinstance(action, ApplyBookmarkActionSpec)
    ]
