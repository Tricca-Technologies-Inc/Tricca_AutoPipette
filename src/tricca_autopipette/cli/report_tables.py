"""Shared ``rich.table.Table`` builders for reporting commands.

Used by ``cli/remote_shell.py`` (``RemoteTapShell``, talking to the daemon)
to render ``AutoPipetteService.list_locations``/``list_plates``/
``list_liquids``/``system_summary``'s ``CommandResult.data``. Split out of
``RemoteTapShell`` itself so the table-building logic has one home rather
than being inlined per command; it was also shared with the standalone
``TriccaAutoPipetteShell`` (``cli/tap_shell.py``) until that shell was
removed in issue #39.
"""

from __future__ import annotations

import string
from typing import Any, cast

from rich.table import Table
from rich.text import Text


def build_locations_table(locations: list[dict[str, Any]]) -> Table:
    """Build a table of all defined locations (coordinates and plates).

    Args:
        locations: ``AutoPipetteService.list_locations``'s
            ``data["locations"]``.

    Returns:
        A populated Table.
    """
    table = Table(title="All Locations", show_header=True)
    table.add_column("Name", style="cyan")
    table.add_column("Type", style="magenta")
    table.add_column("X", justify="right")
    table.add_column("Y", justify="right")
    table.add_column("Z", justify="right")
    table.add_column("Details", style="dim")

    for row in locations:
        table.add_row(
            row["name"],
            row["type"],
            f"{row['x']:.2f}" if row["x"] is not None else "—",
            f"{row['y']:.2f}" if row["y"] is not None else "—",
            f"{row['z']:.2f}" if row["z"] is not None else "—",
            row["details"],
        )
    return table


def build_plates_table(plates: list[dict[str, Any]]) -> Table:
    """Build a table of all defined plates.

    Args:
        plates: ``AutoPipetteService.list_plates``'s ``data["plates"]``.

    Returns:
        A populated Table.
    """
    table = Table(title="Defined Plates", show_header=True)
    table.add_column("Name", style="cyan")
    table.add_column("Type", style="magenta")
    table.add_column("Dimensions", justify="center")
    table.add_column("Current", justify="center")
    table.add_column("Wells", justify="right")

    for row in plates:
        table.add_row(
            row["name"],
            row["type"],
            row["dimensions"],
            row["current"],
            str(row["wells"]),
        )
    return table


def build_liquids_table(liquids: list[dict[str, Any]]) -> Table:
    """Build a table of all loaded liquid profiles.

    Args:
        liquids: ``AutoPipetteService.list_liquids``'s ``data["liquids"]``.

    Returns:
        A populated Table.
    """
    table = Table(title="Available Liquid Profiles", show_header=True)
    table.add_column("Name", style="cyan")
    table.add_column("Active", style="green", justify="center")
    table.add_column("Viscosity (cP)", justify="right")
    table.add_column("Custom Speed", justify="center")
    table.add_column("Prewet", justify="center")
    table.add_column("Air gap (μL)", justify="center")

    for row in liquids:
        viscosity = row.get("viscosity_cP")
        pre_gap = row.get("pre_air_gap_ul")
        post_gap = row.get("post_air_gap_ul")
        table.add_row(
            row["name"],
            "●" if row["active"] else "",
            f"{viscosity:.2f}" if viscosity else "—",
            "✓" if row["has_custom_speed"] else "",
            f"{row['prewet_cycles']}×" if row["prewet_cycles"] else "",
            f"{pre_gap or 0:g}/{post_gap or 0:g}" if pre_gap or post_gap else "",
        )
    return table


def build_system_table(data: dict[str, Any]) -> Table:
    """Build a summary table of the system configuration.

    Args:
        data: ``AutoPipetteService.system_summary``'s ``data``.

    Returns:
        A populated Table.
    """
    table = Table(title="System Configuration", show_header=True)
    table.add_column("Setting", style="cyan")
    table.add_column("Value", style="white")

    table.add_row("System Name", data["system_name"])
    table.add_row("Version", data["version"])
    table.add_row("", "")
    table.add_row(Text("Pipette", style="bold"), "")
    table.add_row("  Model", data["pipette_model"])
    table.add_row("  Design", data["pipette_design"])
    table.add_row("  Max Volume", f"{data['max_volume_ul']} μL")
    table.add_row("", "")
    table.add_row(Text("Active Liquid", style="bold"), data["active_liquid"])
    table.add_row("", "")
    table.add_row(Text("Gantry", style="bold"), "")
    table.add_row("  Speed XY", f"{data['gantry_speed_xy']} mm/min")
    table.add_row("  Speed Z", f"{data['gantry_speed_z']} mm/min")
    table.add_row("  Accel Max", f"{data['gantry_accel_max']} mm/s²")
    table.add_row("", "")
    table.add_row(Text("Network", style="bold"), "")
    table.add_row("  Hostname", data.get("hostname") or "—")
    table.add_row("  Port", str(data.get("port") or "—"))
    _add_extra_axes_rows(table, data.get("extra_axes") or {})
    return table


def _add_extra_axes_rows(table: Table, axes: dict[str, Any]) -> None:
    """Add Klipper's plate/plunger axis config (issue #138) to the system table.

    Args:
        table: The system table being built.
        axes: ``system_summary``'s ``extra_axes`` (`AxisConfig` as a dict).
    """

    def span(lo: float | None, hi: float | None) -> str:
        return "no limits" if lo is None or hi is None else f"{lo:g} to {hi:g} mm"

    table.add_row("", "")
    plates: list[dict[str, Any]] = axes.get("plates") or []
    if not plates:
        table.add_row(Text("Plates", style="bold"), "not configured")
    else:
        table.add_row(
            Text("Plates", style="bold"),
            f"z_safe {axes['z_safe']:g}, park_tol {axes['park_tol']:g}",
        )
        for plate in plates:
            stops = ", ".join(f"{s:g}" for s in plate["safe_stops"]) or "none"
            table.add_row(
                f"  {plate['name']} ({plate['letter']})",
                f"{span(plate['position_min'], plate['position_max'])}, "
                f"tip-safe at {stops}",
            )
    pipette: dict[str, Any] | None = axes.get("pipette")
    table.add_row(
        Text("Plunger axis", style="bold"),
        "not configured"
        if pipette is None
        else f"{pipette['letter']}, stage {pipette['stage']}, "
        f"{span(pipette['position_min'], pipette['position_max'])}",
    )


def build_drawer_status_table(plates: list[dict[str, Any]]) -> Table:
    """Build a table of each plate drawer's live state (issue #143).

    Args:
        plates: ``AutoPipetteService.plates``'s ``data["plates"]``.

    Returns:
        A populated Table.
    """
    table = Table(title="Plate Drawers", show_header=True)
    table.add_column("Plate", style="cyan")
    table.add_column("Homed", justify="center")
    table.add_column("Position", justify="right")
    table.add_column("Stop")
    table.add_column("Tip-safe", justify="center")
    table.add_column("Opens")
    table.add_column("Stops")

    def yes_no(value: bool) -> Text:
        return Text("yes", style="green") if value else Text("no", style="red")

    for row in plates:
        position = row["position"]
        table.add_row(
            f"{row['name']} ({row['letter']})",
            yes_no(row["homed"]),
            "—" if position is None else f"{position:g} mm",
            row["stop"] or "—",
            yes_no(row["tip_safe"]),
            row["opens"] or "—",
            ", ".join(f"{name} {mm:g}" for name, mm in row["stops"].items()) or "—",
        )
    return table


def plunger_status_line(plunger: dict[str, Any]) -> str:
    """One line for the plunger axis (issue #372), printed after the drawers.

    Args:
        plunger: ``AutoPipetteService.plates``'s ``data["plunger"]``.

    Returns:
        E.g. ``Plunger (P, stage 2): homed, -12.4 mm (limits -68 to 0)``;
        ``--`` for an unknown position or a missing limit.

    Example:
        >>> plunger_status_line({
        ...     "letter": "P",
        ...     "stage": 1,
        ...     "homed": False,
        ...     "position": None,
        ...     "position_min": None,
        ...     "position_max": None,
        ... })
        'Plunger (P, stage 1): not homed, -- mm (limits -- to --)'
    """

    def mm(value: float | None) -> str:
        return "--" if value is None else f"{value:g}"

    homed = "homed" if plunger["homed"] else "not homed"
    return (
        f"Plunger ({plunger['letter']}, stage {plunger['stage']}): {homed}, "
        f"{mm(plunger['position'])} mm "
        f"(limits {mm(plunger['position_min'])} to {mm(plunger['position_max'])})"
    )


def build_outputs_table(outputs: list[dict[str, Any]]) -> Table:
    """Build a table of Klipper's named outputs and fans (issue #348).

    Args:
        outputs: ``AutoPipetteService.outputs``'s ``data["outputs"]``.

    Returns:
        A populated Table: a pin reads on/off, a fan a percentage.
    """
    table = Table(title="Outputs", show_header=True)
    table.add_column("Name", style="cyan")
    table.add_column("Type")
    table.add_column("State", justify="right")
    for row in outputs:
        value = row["value"]
        if value is None:
            state = "—"
        elif row["kind"] == "fan_generic":
            state = f"{value:.0%}"
        else:
            state = "on" if value else "off"
        kind = "fan" if row["kind"] == "fan_generic" else "pin"
        table.add_row(row["name"], kind, state)
    return table


def build_endstops_table(endstops: dict[str, str]) -> Table:
    """Build a table of live endstop trigger states.

    Args:
        endstops: ``AutoPipetteService.query_endstops``'s
            ``data["endstops"]`` -- endstop name (exactly as Klipper
            reports it, including whatever name it assigns the pipette's
            ``MANUAL_STEPPER`` endstop) mapped to its state ("open" or
            "TRIGGERED", Klipper's own vocabulary -- kept as-is rather than
            translated to "closed").

    Returns:
        A populated Table, rows sorted by endstop name.
    """
    table = Table(title="Endstop Status", show_header=True)
    table.add_column("Endstop", style="cyan")
    table.add_column("State", style="white")

    for name in sorted(endstops):
        state = endstops[name]
        style = "red" if state.upper() == "TRIGGERED" else "green"
        table.add_row(name, f"[{style}]{state}[/{style}]")
    return table


def build_calibration_table(volumes_ul: list[float], travel_mm: list[float]) -> Table:
    """Build a table of a liquid's calibration points.

    Args:
        volumes_ul: ``AutoPipetteService.see_calibration``'s
            ``data["volumes_ul"]``.
        travel_mm: The same result's ``data["travel_mm"]``, parallel to
            ``volumes_ul``.

    Returns:
        A populated Table.
    """
    table = Table(title="Calibration Points", show_header=True)
    table.add_column("Volume (μL)", justify="right", style="cyan")
    table.add_column("Travel (mm)", justify="right", style="white")

    for volume, travel in zip(volumes_ul, travel_mm, strict=True):
        table.add_row(f"{volume:g}", f"{travel:g}")
    return table


#: Glyphs for the tip map. Chosen to stay legible in a terminal without
#: relying on color, since the map is also read over SSH and in logs.
TIP_PRESENT = "O"
TIP_USED = "u"
TIP_CONSUMED = "."
TIP_MASKED = "x"
TIP_DRIFT = "!"
_SLOT_GLYPHS = {"available": TIP_PRESENT, "used": TIP_USED, "empty": TIP_CONSUMED}


def build_tipbox_map(
    box: dict[str, Any], persisted: dict[str, Any] | None = None
) -> str:
    """Render one tipbox's occupancy as an ASCII plate map.

    Klipper has no notion of which tip positions are occupied, so this is the
    operator's view of what the daemon *believes* is on the deck -- pair it
    with ``set_tips``/``reset_tips`` to correct it when the belief is wrong.

    Args:
        box: One record from ``AutoPipetteService.tips``'s ``data["boxes"]``,
            as produced by ``TipBoxManager.describe``.
        persisted: The same box's record from Moonraker's database, when the
            caller asked to compare (``tips --db``). Positions that disagree
            with the live state are flagged, which is the whole point of the
            comparison -- a mismatch means a write was lost or the deck was
            changed out from under the daemon.

    Returns:
        A multi-line string: a header, a column-numbered grid, a legend, and
        the next position to be drawn.

    Example:
        >>> box = {
        ...     "name": "tipbox_a",
        ...     "num_row": 1,
        ...     "num_col": 2,
        ...     "slots": ["available", "empty"],
        ...     "eligible": [0, 1],
        ...     "order": "column_from_bottom_right",
        ...     "remaining": 1,
        ...     "capacity": 2,
        ...     "next_well": "A1",
        ... }
        >>> print(build_tipbox_map(box))
        tipbox_a   1/2 remaining   order=column_from_bottom_right
             1  2
          A  O  .
          O available   u used (returned)   . empty   x masked out
          next -> A1
    """
    num_row: int = box["num_row"]
    num_col: int = box["num_col"]
    slots: list[str] = box["slots"]
    eligible = set(box["eligible"])

    stored: list[str] | None = None
    if persisted is not None:
        candidate: object = persisted.get("slots")
        legacy: object = persisted.get("present")
        if candidate is None and isinstance(legacy, list):
            # Pre-#15 record: a bool presence map (see TipBoxManager.restore).
            candidate = [
                "available" if flag else "empty" for flag in cast("list[Any]", legacy)
            ]
        # Only compare maps of the same shape; a reshaped box is reported by
        # the daemon at restore time rather than diffed cell by cell here.
        if isinstance(candidate, list):
            entries = cast("list[Any]", candidate)
            if len(entries) == len(slots):
                stored = [str(entry) for entry in entries]

    order = box["order"]
    lines = [
        f"{box['name']}   {box['remaining']}/{box['capacity']} remaining   "
        f"order={order}" + ("" if box.get("enabled", True) else "   (disabled)")
    ]

    width = max(2, len(str(num_col)))
    header = "    " + " ".join(f"{col + 1:>{width}}" for col in range(num_col))
    lines.append(header)

    drifted = False
    for row in range(num_row):
        cells: list[str] = []
        for col in range(num_col):
            index = row * num_col + col
            if index not in eligible:
                glyph = TIP_MASKED
            elif stored is not None and stored[index] != slots[index]:
                glyph = TIP_DRIFT
                drifted = True
            else:
                glyph = _SLOT_GLYPHS.get(slots[index], TIP_CONSUMED)
            cells.append(f"{glyph:>{width}}")
        lines.append(f" {string.ascii_uppercase[row]:>2} " + " ".join(cells))

    legend = (
        f"  {TIP_PRESENT} available   {TIP_USED} used (returned)   "
        f"{TIP_CONSUMED} empty   {TIP_MASKED} masked out"
    )
    # Only advertise the drift glyph when one is actually on the map --
    # otherwise the legend implies a discrepancy that isn't there.
    if drifted:
        legend += f"   {TIP_DRIFT} differs from database"
    lines.append(legend)

    next_well = box.get("next_well")
    lines.append(f"  next -> {next_well}" if next_well else "  next -> (box empty)")

    return "\n".join(lines)
