"""Shared palette and small formatting helpers for the Dash GUI."""

PALETTE = ("#063462", "#1f597d", "#9dd1ff", "#a9e44d", "#b57f02", "#239036",
           "#7b39b7", "#4a8db7")

NAVY = "#063462"
INK = "#1c3c50"
MUTED = "#6b8394"
LINE = "#dfe8f0"
SOFT = "#eef4fa"
CARD = "#ffffff"
GRID = "#eef4fa"
FONT = "Inter, 'Segoe UI', Arial, sans-serif"

STATUS_NAMES = {"succeeded": "Готово", "failed": "Ошибка", "running": "В работе",
                "queued": "В очереди"}

PLOTLY_CONFIG = {"displayModeBar": False, "responsive": False}


def number(value, digits=1):
    """Format a number the way the static dashboard does: space groups, comma decimal."""
    try:
        value = float(value or 0)
    except (TypeError, ValueError):
        return str(value)
    if digits == 0:
        text = f"{value:,.0f}"
    else:
        text = f"{value:,.{digits}f}".rstrip("0").rstrip(".")
    return text.replace(",", "\u00a0").replace(".", ",")


def integer(value):
    return number(value, 0)
