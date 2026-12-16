"""Turn ``pipup.send`` service data into the app's ``/notify`` JSON, and gate it on the app version.

Kept free of Home Assistant state so it is unit-testable on its own.
"""

from __future__ import annotations

import re
from typing import Any

from .const import (
    APP_VERSION_GRID,
    APP_VERSION_LIVE_POPUPS,
    APP_VERSION_POSITIONS_5_8,
    APP_VERSION_WHEP,
    FIELD_MAP,
)

# Per-media options -> JSON key inside the media object, and which media types take them.
_MEDIA_OPTIONS: dict[str, tuple[str, frozenset[str]]] = {
    "media_width": ("width", frozenset({"image", "video", "web", "whep", "grid"})),
    "media_height": ("height", frozenset({"web", "whep", "grid"})),
    "muted": ("muted", frozenset({"video", "web", "whep", "grid"})),
    "poster_uri": ("poster", frozenset({"video", "web", "whep"})),
    "poster_mode": ("posterMode", frozenset({"video", "web", "whep"})),
    "buffer_ms": ("bufferMs", frozenset({"video"})),
    "decoder": ("decoder", frozenset({"video"})),
    "grid_columns": ("columns", frozenset({"grid"})),
    "grid_labels": ("labels", frozenset({"grid"})),
}

# The service field that selects each media type, in the order they are tried.
_MEDIA_SOURCES: tuple[tuple[str, str], ...] = (
    ("image_uri", "image"),
    ("video_uri", "video"),
    ("web_uri", "web"),
    ("whep_uri", "whep"),
    ("grid", "grid"),
)

_VERSION_RE = re.compile(r"(\d+)\.(\d+)\.(\d+)")

# Placeholders in title/message that the app fills in while the popup is on screen (0.6.5).
_LIVE_TEXT = ("{remaining}", "{clock}")

# Buttons an app older than 0.6.5 shows; it drops the rest.
_LEGACY_MAX_BUTTONS = 3


class UnsupportedByApp(ValueError):
    """The popup uses something the app on the TV is too old to accept."""


def parse_version(version: Any) -> tuple[int, int, int] | None:
    """``"0.4.1"`` -> ``(0, 4, 1)``; ``None`` when unknown. Suffixes such as ``-rc1`` are ignored."""
    if not isinstance(version, str) or not (match := _VERSION_RE.match(version)):
        return None
    major, minor, patch = match.groups()
    return int(major), int(minor), int(patch)


def media_type(data: dict[str, Any]) -> str | None:
    """The media type the service data asks for (first match wins), or None for a text popup."""
    for field, kind in _MEDIA_SOURCES:
        if data.get(field):
            return kind
    return None


def _grid_items(tiles: list[Any]) -> list[dict[str, Any]]:
    items = []
    for tile in tiles:
        if isinstance(tile, str):
            items.append({"uri": tile})
            continue
        item: dict[str, Any] = {"uri": tile.get("uri") or tile.get("whep_uri") or tile.get("url")}
        if label := tile.get("label"):
            item["label"] = label
        if poster := tile.get("poster") or tile.get("poster_uri"):
            item["poster"] = poster
        items.append(item)
    return items


def _buttons(buttons: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Service buttons -> app buttons: ``keep_open`` becomes ``keepOpen``."""
    out = []
    for button in buttons:
        item = {"id": button["id"], "label": button["label"]}
        keep_open = button.get("keep_open", button.get("keepOpen"))
        if keep_open is not None:
            item["keepOpen"] = bool(keep_open)
        out.append(item)
    return out


def _clock(clock: dict[str, Any]) -> dict[str, Any]:
    """Service clock -> app clock: ``max_ahead`` becomes ``maxAhead``."""
    out: dict[str, Any] = {"seconds": int(clock["seconds"])}
    if (running := clock.get("running")) is not None:
        out["running"] = bool(running)
    if (max_ahead := clock.get("max_ahead", clock.get("maxAhead"))) is not None:
        out["maxAhead"] = int(max_ahead)
    return out


def keep_open_buttons(payload: dict[str, Any]) -> set[str]:
    """The ids of the buttons in ``payload`` whose press leaves the popup on screen."""
    default = bool(payload.get("buttonsKeepOpen", False))
    return {
        str(b["id"])
        for b in payload.get("buttons") or []
        if b.get("keepOpen", default)
    }


def build_payload(data: dict[str, Any]) -> dict[str, Any]:
    """Map Home Assistant service fields onto the PiPup ``/notify`` JSON body."""
    # "web_height" predates media_height and still works for web pages.
    if "web_height" in data and "media_height" not in data:
        data = {**data, "media_height": data["web_height"]}

    payload: dict[str, Any] = {
        FIELD_MAP[key]: value for key, value in data.items() if key in FIELD_MAP
    }
    if (buttons := data.get("buttons")) is not None:
        payload["buttons"] = _buttons(buttons)
    if (clock := data.get("clock")) is not None:
        payload["clock"] = _clock(clock)

    kind = media_type(data)
    if kind is None:
        return payload

    media: dict[str, Any]
    if kind == "grid":
        media = {"items": _grid_items(data["grid"])}
    else:
        media = {"uri": data[f"{kind}_uri"]}
    for field, (key, kinds) in _MEDIA_OPTIONS.items():
        if kind in kinds and data.get(field) is not None:
            media[key] = data[field]
    payload["media"] = {kind: media}
    return payload


def check_supported(payload: dict[str, Any], version: Any) -> None:
    """Raise :class:`UnsupportedByApp` if an app at ``version`` would reject ``payload``.

    Position ordinals and media types are checked, because an unknown one makes an older app fail
    the whole notification. So are the 0.6.5 button and live-text features, which an older app would
    get silently wrong (see ``APP_VERSION_LIVE_POPUPS``). Other new keys are ignored by older apps.
    An unknown version (the TV has not answered yet) is not gated; the app's own error then applies.
    """
    parsed = parse_version(version)
    if parsed is None:
        return
    position = payload.get("position")
    if isinstance(position, int) and position >= 5 and parsed < APP_VERSION_POSITIONS_5_8:
        raise UnsupportedByApp(
            f"position {position} needs PiPup {_fmt(APP_VERSION_POSITIONS_5_8)} or newer (the TV runs {version})"
        )
    if parsed < APP_VERSION_LIVE_POPUPS and (feature := _live_popup_feature(payload)):
        raise UnsupportedByApp(
            f"{feature} needs PiPup {_fmt(APP_VERSION_LIVE_POPUPS)} or newer (the TV runs {version})"
        )
    media = payload.get("media") or {}
    needs = {"whep": APP_VERSION_WHEP, "grid": APP_VERSION_GRID}
    for kind, minimum in needs.items():
        if kind in media and parsed < minimum:
            raise UnsupportedByApp(
                f"{kind} media needs PiPup {_fmt(minimum)} or newer (the TV runs {version})"
            )


def _live_popup_feature(payload: dict[str, Any]) -> str | None:
    """The first 0.6.5 feature ``payload`` uses that an older app would get wrong, or None."""
    if len(payload.get("buttons") or []) > _LEGACY_MAX_BUTTONS:
        return f"more than {_LEGACY_MAX_BUTTONS} buttons"
    if keep_open_buttons(payload):
        return "buttons that keep the popup open"
    if "clock" in payload:
        return "clock"
    for key in ("title", "message"):
        text = payload.get(key)
        if isinstance(text, str) and any(p in text for p in _LIVE_TEXT):
            return "{remaining} or {clock} in the " + key
    return None


def _fmt(version: tuple[int, int, int]) -> str:
    return ".".join(str(part) for part in version)
