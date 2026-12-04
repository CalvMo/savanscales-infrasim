"""Scenario import/export: portable, versioned JSON files."""
from __future__ import annotations

import json
import re

from pydantic import ValidationError

from ..domain.topology import Topology, TopologyError
from .models import ScenarioDefinition

FORMAT = "infrasim.scenario"
VERSION = 1
MAX_BYTES = 5 * 1024 * 1024


class ScenarioImportError(ValueError):
    """The file is not a valid scenario; the message is safe to show to users."""


def export_scenario(sc: ScenarioDefinition) -> str:
    doc = {"format": FORMAT, "version": VERSION, "scenario": json.loads(sc.model_dump_json())}
    return json.dumps(doc, indent=2) + "\n"


def import_scenario(data: str | bytes) -> ScenarioDefinition:
    """Parse and fully validate. Accepts the versioned envelope or a bare scenario object."""
    if len(data) > MAX_BYTES:
        raise ScenarioImportError(f"file too large (limit {MAX_BYTES // 1024 // 1024} MB)")
    try:
        doc = json.loads(data)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ScenarioImportError(f"not valid JSON: {exc}") from exc
    if not isinstance(doc, dict):
        raise ScenarioImportError("expected a JSON object")
    if "format" in doc:
        if doc["format"] != FORMAT:
            raise ScenarioImportError(f"unsupported format '{doc['format']}'")
        if doc.get("version") != VERSION:
            raise ScenarioImportError(f"unsupported version {doc.get('version')!r} (this build reads version {VERSION})")
        doc = doc.get("scenario")
        if not isinstance(doc, dict):
            raise ScenarioImportError("missing 'scenario' object")
    try:
        sc = ScenarioDefinition.model_validate(doc)
        Topology(sc.topology)
    except ValidationError as exc:
        first = exc.errors()[0]
        loc = ".".join(str(p) for p in first["loc"])
        raise ScenarioImportError(f"invalid scenario at '{loc}': {first['msg']}" +
                                  (f" (+{len(exc.errors()) - 1} more)" if len(exc.errors()) > 1 else "")) from exc
    except TopologyError as exc:
        raise ScenarioImportError(f"invalid topology: {exc}") from exc
    return sc


def filename_for(sc: ScenarioDefinition) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "-", sc.name).strip("-") or "scenario"
