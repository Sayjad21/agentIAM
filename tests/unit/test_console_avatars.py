"""A person's avatar colour: stable, from Fluent's palette, and legible under white initials."""

from __future__ import annotations

from agentiam_controlplane.console.avatars import PALETTE, avatar_colour


def _luminance(hex_colour: str) -> float:
    def channel(c: float) -> float:
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = (int(hex_colour[i : i + 2], 16) / 255 for i in (1, 3, 5))
    return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b)


def test_the_same_name_always_gets_the_same_colour() -> None:
    assert avatar_colour("Farhana Rahman") == avatar_colour("Farhana Rahman")
    assert avatar_colour("Farhana Rahman") in PALETTE


def test_the_demo_personas_are_told_apart() -> None:
    # The old hue came from the name's length, and "Tanvir Ahmed" and "Nusrat Jahan" are
    # both twelve characters: the approver and the non-approver wore the same colour.
    personas = ["Farhana Rahman", "Tanvir Ahmed", "Nusrat Jahan"]
    assert len({avatar_colour(p) for p in personas}) == len(personas)


def test_every_colour_carries_white_initials_at_aa() -> None:
    for colour in PALETTE:
        contrast = 1.05 / (_luminance(colour) + 0.05)
        assert contrast >= 4.5, (colour, round(contrast, 2))
