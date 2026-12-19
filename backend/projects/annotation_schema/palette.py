"""The colours an owner may pick for span labels (design spec B.2): names in the schema, fixed hex values here.

Label Studio draws an active label with white text on the label's ``background``, so each colour has a contrast of
at least 4.5:1 against white (WCAG AA for normal text); ``contrast_with_white`` is the formula and a test checks every
entry. An owner never writes a hex value: a schema carries one of the names in ``spec.PALETTE``.

Pure Python, no Django.
"""

#: name -> hex, in the order unset labels receive them (``generator`` cycles through the values by position)
COLOURS = {
    "green": "#1b7f3b",
    "red": "#a8232b",
    "amber": "#946000",
    "blue": "#1f5fa8",
    "purple": "#6f3fa0",
    "teal": "#0f766e",
    "grey": "#5f6368",
}

#: Label Studio's own text colour for an active label
LABEL_TEXT_COLOUR = "#ffffff"


def _linear(channel):
    value = channel / 255
    return value / 12.92 if value <= 0.03928 else ((value + 0.055) / 1.055) ** 2.4


def _luminance(colour):
    red, green, blue = (int(colour[i : i + 2], 16) for i in (1, 3, 5))
    return 0.2126 * _linear(red) + 0.7152 * _linear(green) + 0.0722 * _linear(blue)


def contrast_with_white(colour):
    """The WCAG contrast ratio of ``#rrggbb`` against white (1.0 to 21.0)."""
    return 1.05 / (_luminance(colour) + 0.05)
