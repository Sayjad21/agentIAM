"""A person's avatar colour, the way Office picks one: a stable hash of the name into Fluent's
avatar palette, so the same person is the same colour on every screen and two people are
rarely confused. Every colour carries white initials at WCAG AA (4.5:1 or better)."""

from __future__ import annotations

import zlib
from typing import Final

__all__ = ["PALETTE", "avatar_colour"]

#: Fluent 2's named avatar colours, the dark shades that take white text.
PALETTE: Final[tuple[str, ...]] = (
    "#750B1C",  # dark red
    "#C50F1F",  # cranberry
    "#CA5010",  # pumpkin
    "#986F0B",  # gold
    "#0B6A0B",  # forest
    "#038387",  # teal
    "#005B70",  # steel
    "#0078D4",  # blue
    "#004E8C",  # royal blue
    "#4F6BED",  # cornflower
    "#5C2E91",  # purple
    "#881798",  # grape
    "#8764B8",  # lilac
    "#BF0077",  # magenta
    "#77004D",  # plum
    "#3B3A39",  # platinum
)


def avatar_colour(name: str) -> str:
    """The palette colour for `name`; the same name always gets the same colour."""
    return PALETTE[zlib.crc32(name.encode("utf-8")) % len(PALETTE)]
