"""Render the same graph as terminal node/arrow views and a standalone SVG."""

from __future__ import annotations

import textwrap
import xml.etree.ElementTree as ET
from collections import Counter
from typing import TYPE_CHECKING

from app.surface.models import SurfaceProfile

if TYPE_CHECKING:
    from rich.console import Group

COLORS = {"present": "#74e2c5", "unknown": "#b8a6ff", "absent": "#8492a8"}
LABELS = {"present": "Đã khai báo có", "unknown": "Chưa biết", "absent": "Đã khai báo không có"}


def terminal_diagram(profile: SurfaceProfile) -> Group:
    from rich.console import Group
    from rich.panel import Panel
    from rich.table import Table
    from rich.text import Text

    components = {item.id: item for item in profile.components}
    zones = {item.id: item.label for item in profile.zones}
    grid = Table.grid(expand=True, padding=(0, 1))
    grid.add_column(ratio=3)
    grid.add_column(ratio=3, justify="center")
    grid.add_column(ratio=3)
    for flow in profile.flows:
        cells = []
        for identity in (flow.source, flow.destination):
            component = components[identity]
            cells.append(
                Panel(
                    Text(f"{component.label}\n{zones[component.zone_id]}", justify="center"),
                    border_style=COLORS[component.fact.status],
                    padding=(0, 1),
                )
            )
        arrow = "────────▶" if flow.fact.status == "present" else "┄┄┄┄┄┄┄┄▶"
        link = Text(
            f"{flow.channel}\n{arrow}\n{LABELS[flow.fact.status]}",
            justify="center",
            style=COLORS[flow.fact.status],
        )
        grid.add_row(cells[0], link, cells[1])
    linked = {identity for flow in profile.flows for identity in (flow.source, flow.destination)}
    isolated = ", ".join(item.label for item in profile.components if item.id not in linked)
    return Group(
        Text("Sơ đồ ứng dụng · đường liền: đã khai báo · đường đứt: chưa xác nhận / không có"),
        grid,
        Text(f"Thành phần chưa có luồng được mô tả: {isolated}" if isolated else ""),
    )


def svg_diagram(profile: SurfaceProfile) -> str:
    components = {item.id: item for item in profile.components}
    hub = next(
        (item.id for item in profile.components if item.kind == "application"),
        profile.components[0].id,
    )
    incoming = Counter(flow.source for flow in profile.flows if flow.destination == hub)
    outgoing = Counter(flow.destination for flow in profile.flows if flow.source == hub)
    columns: list[list[str]] = [[], [hub], []]
    for component in profile.components:
        if component.id == hub:
            continue
        side = 0 if incoming[component.id] >= outgoing[component.id] else 2
        columns[side].append(component.id)
    height = max(440, max(map(len, columns)) * 115 + 160)
    positions: dict[str, tuple[int, float]] = {}
    for column, identities in enumerate(columns):
        for row, identity in enumerate(identities):
            positions[identity] = (
                40 + column * 440,
                (height - len(identities) * 115) / 2 + row * 115,
            )
    root = ET.Element(
        "svg",
        {
            "xmlns": "http://www.w3.org/2000/svg",
            "width": "1220",
            "height": str(height),
            "viewBox": f"0 0 1220 {height}",
        },
    )
    ET.SubElement(root, "title").text = "Aegis application surface"
    ET.SubElement(root, "rect", {"width": "100%", "height": "100%", "rx": "16", "fill": "#10141c"})
    definitions = ET.SubElement(root, "defs")
    for state, color in COLORS.items():
        marker = ET.SubElement(
            definitions,
            "marker",
            {
                "id": f"arrow-{state}",
                "viewBox": "0 0 10 10",
                "refX": "9",
                "refY": "5",
                "markerWidth": "7",
                "markerHeight": "7",
                "orient": "auto-start-reverse",
            },
        )
        ET.SubElement(marker, "path", {"d": "M 0 0 L 10 5 L 0 10 z", "fill": color})
    group = ET.SubElement(root, "g", {"font-family": "Consolas,monospace"})

    def label(
        x: float, y: float, value: str, color: str, size: int = 12, anchor: str = "start"
    ) -> None:
        ET.SubElement(
            group,
            "text",
            {
                "x": str(x),
                "y": str(y),
                "fill": color,
                "font-size": str(size),
                "text-anchor": anchor,
            },
        ).text = value

    label(40, 34, "Aegis · Application surface", "#e2e8f0", 20)
    label(40, 58, profile.target_url, "#94a3b8")
    offsets: Counter[tuple[str, ...]] = Counter()
    for flow in profile.flows:
        sx, sy = positions[flow.source]
        dx, dy = positions[flow.destination]
        pair = tuple(sorted((flow.source, flow.destination)))
        offset = offsets[pair] * 18
        offsets[pair] += 1
        forward = sx < dx
        x1, x2 = (sx + 260 if forward else sx), (dx if forward else dx + 260)
        y1, y2 = sy + 38 + offset, dy + 38 + offset
        middle = (x1 + x2) / 2
        color = COLORS[flow.fact.status]
        attrs = {
            "d": f"M {x1} {y1} C {middle} {y1}, {middle} {y2}, {x2} {y2}",
            "fill": "none",
            "stroke": color,
            "stroke-width": "2",
            "marker-end": f"url(#arrow-{flow.fact.status})",
        }
        if flow.fact.status != "present":
            attrs["stroke-dasharray"] = "6 5"
        edge = ET.SubElement(group, "path", attrs)
        ET.SubElement(
            edge, "title"
        ).text = f"{flow.id} · {flow.fact.status} · {', '.join(flow.boundary_ids)}"
        label(middle, (y1 + y2) / 2 - 8, flow.channel, color, 11, "middle")
    for identity, (x, y) in positions.items():
        item = components[identity]
        color = COLORS[item.fact.status]
        node = ET.SubElement(group, "g")
        ET.SubElement(
            node, "title"
        ).text = f"{identity} · {item.fact.source} · {', '.join(item.fact.references)}"
        ET.SubElement(
            node,
            "rect",
            {
                "x": str(x),
                "y": str(y),
                "width": "260",
                "height": "80",
                "rx": "10",
                "fill": "#19212d",
                "stroke": color,
                "stroke-width": "1.5",
            },
        )
        for index, line in enumerate(textwrap.wrap(item.label, 28)[:2]):
            label(x + 12, y + 23 + index * 18, line, "#e2e8f0", 14)
        label(x + 12, y + 68, LABELS[item.fact.status], color, 11)
    label(
        40,
        height - 24,
        "Đường liền: đã khai báo có · Đường đứt: chưa biết / không có. "
        "Khai báo chưa phải bằng chứng thực thi.",
        "#94a3b8",
    )
    return ET.tostring(root, encoding="unicode")
