"""Plotly figures for the Dash GUI.

Every function is pure: it receives the same payload ``/api/insights/insight``
returns and builds a figure. That keeps the chart logic testable without a
database and without a browser.
"""

from plotly import graph_objects as go

from gui.theme import CARD, FONT, GRID, INK, LINE, MUTED, NAVY, PALETTE


def _polish(figure, height):
    figure.update_layout(
        height=height,
        margin={"l": 8, "r": 8, "t": 10, "b": 8},
        paper_bgcolor=CARD,
        plot_bgcolor=CARD,
        font={"family": FONT, "size": 11, "color": INK},
        hoverlabel={"font": {"family": FONT, "size": 11}},
        showlegend=False,
        bargap=0.25,
    )
    figure.update_xaxes(showgrid=False, zeroline=False, linecolor=LINE,
                        tickfont={"size": 10, "color": MUTED})
    figure.update_yaxes(showgrid=True, gridcolor=GRID, zeroline=False,
                        linecolor=LINE, tickfont={"size": 10, "color": MUTED})
    return figure


def empty(message="Нет данных", height=260):
    figure = go.Figure()
    figure.add_annotation(text=message, showarrow=False, x=0.5, y=0.5, xref="paper",
                          yref="paper", font={"size": 12, "color": MUTED})
    figure.update_xaxes(visible=False)
    figure.update_yaxes(visible=False)
    return _polish(figure, height)


def donut(items, total=None, height=250):
    """Shares of one category: the ring and its legend, like the static dashboard."""
    items = [item for item in (items or []) if item.get("name")]
    if not items:
        return empty(height=height)
    names = [str(item["name"]) for item in items]
    counts = [float(item.get("count") or 0) for item in items]
    total = total if total is not None else sum(counts)
    colors = [PALETTE[index % len(PALETTE)] for index in range(len(items))]
    figure = go.Figure(go.Pie(
        labels=names, values=counts, hole=0.62, sort=False, direction="clockwise",
        marker={"colors": colors, "line": {"color": CARD, "width": 2}},
        textinfo="none",
        hovertemplate="%{label}<br>%{value:,.0f} (%{percent})<extra></extra>",
    ))
    figure.add_annotation(text=f"{total:,.0f}".replace(",", "\u00a0"), x=0.5, y=0.54,
                          xref="paper", yref="paper", showarrow=False,
                          font={"size": 20, "color": NAVY, "family": FONT})
    figure.add_annotation(text="всего", x=0.5, y=0.40, xref="paper", yref="paper",
                          showarrow=False, font={"size": 9, "color": MUTED})
    _polish(figure, height)
    figure.update_layout(showlegend=True,
                         legend={"orientation": "v", "x": 1.0, "xanchor": "left",
                                 "y": 0.5, "yanchor": "middle", "font": {"size": 10},
                                 "itemsizing": "constant", "tracegroupgap": 4},
                         margin={"l": 0, "r": 0, "t": 6, "b": 0})
    return figure


def bucket_by_decade(points):
    """Long yearly series are read by decade; short ones stay yearly."""
    points = list(points or [])
    if len(points) <= 28:
        return points
    buckets = {}
    for point in points:
        try:
            year = int(float(point.get("year")))
        except (TypeError, ValueError):
            continue
        key = (year // 10) * 10
        bucket = buckets.setdefault(key, {"year": key, "count": 0, "total": 0.0})
        bucket["count"] += int(point.get("count") or 0)
        bucket["total"] += float(point.get("total") or 0)
    return [buckets[key] for key in sorted(buckets)]


def trend(points, height=250):
    """Rows per year (bars) and the measured sum (line on the second axis)."""
    data = bucket_by_decade(points)
    if not data:
        return empty(height=height)
    years = [int(point["year"]) for point in data]
    counts = [int(point.get("count") or 0) for point in data]
    totals = [float(point.get("total") or 0) for point in data]
    figure = go.Figure()
    figure.add_trace(go.Bar(x=years, y=counts, name="строк", marker_color="#9dd1ff",
                            hovertemplate="%{x}<br>строк: %{y:,}<extra></extra>"))
    if any(totals):
        figure.add_trace(go.Scatter(
            x=years, y=totals, name="сумма", yaxis="y2", mode="lines+markers",
            line={"color": NAVY, "width": 2}, marker={"size": 4},
            hovertemplate="%{x}<br>сумма: %{y:,}<extra></extra>"))
    _polish(figure, height)
    figure.update_layout(
        showlegend=True,
        legend={"orientation": "h", "x": 0, "y": 1.12, "font": {"size": 9}},
        xaxis={"type": "linear", "nticks": 8, "tickangle": 0},
        yaxis={"title": None, "rangemode": "tozero"},
        yaxis2={"overlaying": "y", "side": "right", "showgrid": False,
                "tickfont": {"size": 10, "color": NAVY}, "rangemode": "tozero"},
        margin={"l": 8, "r": 8, "t": 6, "b": 8},
    )
    return figure


def bars(items, height=250):
    """Top categories as horizontal bars: labels stay readable on narrow cards."""
    items = [item for item in (items or []) if item.get("name")]
    if not items:
        return empty(height=height)
    items = list(reversed(items))
    names = [str(item["name"]) for item in items]
    counts = [float(item.get("count") or 0) for item in items]
    colors = [PALETTE[index % len(PALETTE)] for index in range(len(items))]
    figure = go.Figure(go.Bar(
        x=counts, y=names, orientation="h", marker={"color": colors},
        text=[f"{value:,.0f}".replace(",", "\u00a0") for value in counts],
        textposition="outside", cliponaxis=False,
        hovertemplate="%{y}<br>%{x:,}<extra></extra>"))
    _polish(figure, height)
    figure.update_layout(margin={"l": 8, "r": 52, "t": 6, "b": 8},
                         xaxis={"showgrid": True, "gridcolor": GRID})
    figure.update_yaxes(showgrid=False, tickfont={"size": 10, "color": INK}, automargin=True)
    return figure


def scatter(points, height=250):
    """Year against the chosen measure, logarithmic: capacity spans decades."""
    usable = [point for point in (points or []) if (point.get("y") or 0) > 0]
    if not usable:
        return empty(height=height)
    years = [float(point["x"]) for point in usable]
    values = [float(point["y"]) for point in usable]
    figure = go.Figure(go.Scattergl(
        x=years, y=values, mode="markers",
        marker={"size": 6, "color": "#1f597d", "opacity": 0.45},
        hovertemplate="%{x:.0f}<br>%{y:,}<extra></extra>"))
    _polish(figure, height)
    figure.update_layout(margin={"l": 8, "r": 8, "t": 6, "b": 8})
    figure.update_yaxes(type="log", title=None)
    figure.update_xaxes(type="linear")
    return figure
