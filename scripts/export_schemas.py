#!/usr/bin/env python3
"""Export JSON Schemas for the config files an operator edits by hand.

An editor (VS Code over Remote-SSH, on a rig) validates a local config file
against these and shows each field's description on hover, so a typo or a
wrong type shows up before tapd ever reads the file. cb1-autopipette runs
this against the pinned source and installs the output at
``/etc/tricca-autopipette/schemas/``, so the schemas always match the code
running on that machine.

Run with an output directory:

    python scripts/export_schemas.py <out_dir>

It writes ``gantry``, ``pipette``, ``liquid``, ``locations`` and ``system``
``.schema.json`` files. Gantry, pipette and liquid come from the pydantic
models with ``additionalProperties: false`` on every object (``set_config``
refuses unknown keys in these categories too, and pydantic would silently
ignore them). The system schema describes the file format rather than
``SystemConfig``: on disk ``gantry``/``pipette``/``liquids``/``locations``
may name a file instead of holding it, and a file with ``extends`` may be
partial, so nothing is required. Locations files have no model
(``LocationManager`` parses them), so that schema is written by hand,
covers the keys ``LocationManager`` reads, and stays open.

``tests/scripts/test_export_schemas.py`` validates every file under
``config/`` against these.
"""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path
from typing import Any, cast

from pydantic import BaseModel

from tricca_autopipette.core.pipette_models import (
    DeckGrid,
    GantryKinematics,
    LiquidProfile,
    PipetteModel,
)

DRAFT = "https://json-schema.org/draft/2020-12/schema"

Schema = dict[str, Any]


def _close(schema: Schema) -> Schema:
    """Set ``additionalProperties: false`` on every object with properties.

    Args:
        schema: A JSON Schema (changed in place).

    Returns:
        The same schema.
    """
    if "properties" in schema:
        schema.setdefault("additionalProperties", False)
    for value in schema.values():
        if isinstance(value, dict):
            _close(cast("Schema", value))
        elif isinstance(value, list):
            for item in cast("list[Any]", value):
                if isinstance(item, dict):
                    _close(cast("Schema", item))
    return schema


def _without_required(schema: Schema) -> Schema:
    """Drop ``required`` from a schema's top level (for partial objects).

    Args:
        schema: A JSON Schema.

    Returns:
        A copy without a top-level ``required``.
    """
    partial = copy.deepcopy(schema)
    partial.pop("required", None)
    return partial


def _model_schema(model: type[BaseModel], title: str) -> Schema:
    """Build a closed, titled schema from a pydantic model.

    Args:
        model: The model the file is parsed with.
        title: The schema's title.

    Returns:
        The schema.
    """
    schema = _close(model.model_json_schema())
    return {"$schema": DRAFT, **schema, "title": title}


def _inline(schema: Schema) -> Schema:
    """Make a top-level schema embeddable: no ``$schema``, ``$defs`` hoisted.

    Args:
        schema: A schema from `_model_schema`.

    Returns:
        A copy whose ``$ref``s point at ``#/$defs/...`` of the embedding
        schema, plus its own definitions under ``$defs``.
    """
    inner = copy.deepcopy(schema)
    inner.pop("$schema", None)
    return inner


def _locations_schema() -> Schema:
    """Hand-written schema for a locations file (no model; see module doc).

    Returns:
        The schema.
    """
    entry: Schema = {
        "type": "object",
        "required": ["name"],
        "properties": {
            "name": {"type": "string", "description": "Location name"},
            "x": {"type": "number", "description": "X in mm"},
            "y": {"type": "number", "description": "Y in mm"},
            "z": {"type": "number", "description": "Z in mm (larger is lower)"},
            "drawer": {
                "type": "string",
                "description": "Drawer (Klipper plate) this location sits in",
            },
            "stop": {
                "type": "string",
                "description": "The drawer's pipetting stop it must be at",
            },
        },
    }
    plate = copy.deepcopy(entry)
    plate["properties"].update({
        "type": {
            "type": "string",
            "description": "Plate type, e.g. array, tipbox, waste_container",
        },
        "plate_file": {
            "type": "string",
            "description": "Plate template from plates/ to start from",
        },
        "num_row": {"type": "integer", "minimum": 1, "description": "Rows"},
        "num_col": {"type": "integer", "minimum": 1, "description": "Columns"},
        "spacing_row": {"type": "number", "description": "Row spacing in mm"},
        "spacing_col": {"type": "number", "description": "Column spacing in mm"},
        "dip_top": {"type": "number", "description": "Dip depth in mm"},
    })
    drawer: Schema = {
        "type": "object",
        "required": ["stops"],
        "additionalProperties": False,
        "properties": {
            "stops": {
                "type": "object",
                "description": "Stop name to position along the drawer (mm)",
                "additionalProperties": {"type": "number"},
            },
            "pipetting": {
                "type": "array",
                "items": {"type": "string"},
                "description": "The stops at which the tip may descend",
            },
            "opens": {
                "enum": ["left", "right"],
                "description": (
                    "The side it opens toward on the kiosk's Deck map "
                    "(left = X+); the kiosk's plate arrows follow it"
                ),
            },
        },
    }
    return {
        "$schema": DRAFT,
        "title": "Locations",
        "description": "Named coordinates, plate placements and drawer stops",
        "type": "object",
        "properties": {
            "coordinates": {"type": "array", "items": entry},
            "plates": {"type": "array", "items": plate},
            "drawers": {
                "type": "object",
                "description": "Klipper plate name to its named stops",
                "additionalProperties": drawer,
            },
        },
    }


def _system_schema(gantry: Schema, pipette: Schema, liquid: Schema) -> Schema:
    """Schema for a system file as stored on disk (see module doc).

    Args:
        gantry: The gantry file schema.
        pipette: The pipette file schema.
        liquid: The liquid file schema.

    Returns:
        The schema.
    """
    defs: Schema = {}
    for part in (gantry, pipette, liquid):
        defs.update(part.get("$defs", {}))

    def strip(schema: Schema) -> Schema:
        inner = _inline(schema)
        inner.pop("$defs", None)
        inner.pop("title", None)
        return inner

    name = {"type": "string", "description": "A file name in the category's folder"}
    deck_grid = _close(DeckGrid.model_json_schema())
    defs.update(deck_grid.pop("$defs", {}))
    return {
        "$schema": DRAFT,
        "title": "System profile",
        "description": (
            "A machine's system profile. With `extends`, any key may be left "
            "out and comes from the parent."
        ),
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "extends": {
                "type": "string",
                "description": "Parent profile in system/ supplying any key left out",
            },
            "version": {"type": "string", "description": "Configuration version"},
            "system_name": {"type": "string", "description": "System identifier"},
            "gantry": {
                "description": "Gantry file name, or fields overriding the defaults",
                "oneOf": [name, _without_required(strip(gantry))],
            },
            "pipette": {
                "description": "Pipette file name (without .json), or a whole pipette",
                "oneOf": [name, strip(pipette)],
            },
            "liquids": {
                "description": (
                    "A liquid file name, or liquid name to fields overriding "
                    "that liquid"
                ),
                "oneOf": [
                    name,
                    {
                        "type": "object",
                        "additionalProperties": _without_required(strip(liquid)),
                    },
                ],
            },
            "locations": {
                "description": "Locations file name(s) and/or inline locations",
                "oneOf": [
                    name,
                    {"type": "object"},
                    {"type": "array", "items": {"type": ["string", "object"]}},
                ],
            },
            "network": {
                "type": "object",
                "description": "Moonraker hostname and port",
                "additionalProperties": {"type": "string"},
            },
            "trigger_pins": {
                "type": "object",
                "description": "Trigger channel alias to Klipper [output_pin] name",
                "additionalProperties": {"type": "string"},
            },
            "deck_grid": {"anyOf": [deck_grid, {"type": "null"}]},
            "immediate_job_cache_files": {
                "type": "integer",
                "minimum": 1,
                "description": "Cached immediate-job files kept on Moonraker",
            },
            "job_poll_first_ms": {
                "type": "integer",
                "minimum": 1,
                "description": "First print_stats poll after an immediate job (ms)",
            },
            "job_poll_max_ms": {
                "type": "integer",
                "minimum": 1,
                "description": "Longest print_stats poll interval (ms)",
            },
        },
        "$defs": defs,
    }


def build() -> dict[str, Schema]:
    """Build every schema.

    Returns:
        File name to schema.

    Example:
        >>> sorted(build())  # doctest: +NORMALIZE_WHITESPACE
        ['gantry.schema.json', 'liquid.schema.json', 'locations.schema.json',
         'pipette.schema.json', 'system.schema.json']
    """
    gantry = _model_schema(GantryKinematics, "Gantry")
    pipette = _model_schema(PipetteModel, "Pipette")
    liquid = _model_schema(LiquidProfile, "Liquid")
    return {
        "gantry.schema.json": gantry,
        "pipette.schema.json": pipette,
        "liquid.schema.json": liquid,
        "locations.schema.json": _locations_schema(),
        "system.schema.json": _system_schema(gantry, pipette, liquid),
    }


def main(argv: list[str]) -> int:
    """Write the schemas to the directory named on the command line.

    Args:
        argv: ``[out_dir]``.

    Returns:
        The exit status.
    """
    if len(argv) != 1:
        print("usage: export_schemas.py <out_dir>", file=sys.stderr)
        return 2
    out = Path(argv[0])
    out.mkdir(parents=True, exist_ok=True)
    for name, schema in build().items():
        (out / name).write_text(json.dumps(schema, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
