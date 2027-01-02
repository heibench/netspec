"""Read what KiCad has already exported, in place of running it (issue #50, D28).

The engine backend has KiCad write a netlist or a report and then reads that file. This
module reads the same files when KiCad wrote them earlier, somewhere else: in a CI job
that has KiCad while the checking job does not, in an archive, or in a sandbox that
can run KiCad only as a top-level command and never as netspec's child process.

What it accepts is narrow, because each file stands in for a run netspec did not see:

* **Netlist:** ``kicad-cli sch export netlist --format kicadxml``. KiCad's default
  netlist format is an s-expression, which netspec does not read (D12); it is refused
  with the command that produces the right one.
* **ERC and DRC reports:** ``kicad-cli sch erc`` / ``pcb drc`` with ``--format json
  --severity-all``. A report records the severities it was run at, and one run at
  KiCad's defaults is refused (D13): at the defaults, ``footprint_symbol_mismatch`` is a
  warning nobody asked to see, and parity looks clean on a board that is not.

A file that is none of these is a usage error, :class:`NotAnExport`, not a finding about
any design. A file that is not there at all is an environment fault, as it is for the
engine (D10).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Literal

from kicad_netspec.model import Netlist
from kicad_netspec.oracle.base import EnvironmentError_, RuleReport
from kicad_netspec.oracle.rules import (
    ALL_SEVERITIES,
    DRC_CATEGORIES,
    ERC_CATEGORIES,
    report_from_json,
)
from kicad_netspec.parse import ParseError, parse_kicadxml

__all__ = [
    "NETLIST_SUFFIXES",
    "NotAnExport",
    "RuleKind",
    "describe",
    "read_netlist",
    "read_rule_report",
]

NETLIST_SUFFIXES = (".xml", ".net")
"""Suffixes read as an exported netlist rather than handed to the engine. ``.net`` is
here so that KiCad's default format reaches the message that says how to fix it."""

RuleKind = Literal["erc", "drc"]

_SCHEMAS: dict[str, RuleKind] = {
    "https://schemas.kicad.org/erc.v1.json": "erc",
    "https://schemas.kicad.org/drc.v1.json": "drc",
}
_CATEGORIES = {"erc": ERC_CATEGORIES, "drc": DRC_CATEGORIES}
_EXPORT_NETLIST = "kicad-cli sch export netlist --format kicadxml -o board.xml board.kicad_sch"
_EXPORT_RULES = {
    "erc": "kicad-cli sch erc --format json --severity-all -o erc.json board.kicad_sch",
    "drc": "kicad-cli pcb drc --format json --severity-all --schematic-parity"
    " -o drc.json board.kicad_pcb",
}


class NotAnExport(ValueError):
    """The file given as a KiCad export is not one netspec reads. A usage error."""


def read_netlist(path: Path) -> Netlist:
    """A ``kicadxml`` netlist KiCad exported.

    The netlist's ``source`` is the schematic KiCad recorded in it, not the export's own
    path, so a snapshot taken from the export matches one taken from the schematic.
    """
    text = _read(path)
    if text.lstrip().startswith("(export"):
        raise NotAnExport(
            f"{path} is KiCad's s-expression netlist, which netspec does not read. "
            f"Export the XML one instead:\n  {_EXPORT_NETLIST}"
        )
    try:
        return parse_kicadxml(text)
    except ParseError as exc:
        raise NotAnExport(
            f"{path} is not a KiCad XML netlist ({exc}). Export one with:\n  {_EXPORT_NETLIST}"
        ) from exc


def read_rule_report(path: Path, kind: RuleKind) -> RuleReport:
    """An ERC or DRC report KiCad exported, refused unless it is at every severity."""
    payload = _payload(path)
    found = _SCHEMAS.get(str(payload.get("$schema", "")))
    if found is None:
        raise NotAnExport(
            f"{path} is not a KiCad {kind.upper()} report: its $schema is "
            f"{payload.get('$schema')!r}. Export one with:\n  {_EXPORT_RULES[kind]}"
        )
    if found != kind:
        raise NotAnExport(
            f"{path} is a {found.upper()} report, given as the {kind.upper()} one. "
            f"Pass it with --{found}."
        )
    included = tuple(payload.get("included_severities", ()))
    missing = [s for s in ALL_SEVERITIES if s not in included]
    if missing:
        raise NotAnExport(
            f"{path} was exported without the {', '.join(missing)} "
            f"{'severity' if len(missing) == 1 else 'severities'} "
            f"(it has {', '.join(included) or 'none'}), so it can hide what netspec is "
            f"meant to see (DECISIONS D13). Export it with --severity-all:\n"
            f"  {_EXPORT_RULES[kind]}"
        )
    source = str(payload.get("source") or path)
    return report_from_json(payload, source, _CATEGORIES[kind])


def describe(path: Path) -> tuple[str, str]:
    """What an exported file is, and the KiCad version that wrote it, for ``doctor``."""
    if path.suffix in NETLIST_SUFFIXES:
        return "netlist", read_netlist(path).kicad_version
    payload = _payload(path)
    kind = _SCHEMAS.get(str(payload.get("$schema", "")))
    if kind is None:
        raise NotAnExport(f"{path} is neither a KiCad XML netlist nor an ERC or DRC report")
    report = read_rule_report(path, kind)
    return f"{kind.upper()} report", report.kicad_version


def _read(path: Path) -> str:
    p = Path(path).expanduser()
    if not p.is_file():
        raise EnvironmentError_(f"no such file: {path}")
    try:
        return p.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise NotAnExport(f"{path} is not text, so not a KiCad export: {exc}") from exc
    except OSError as exc:
        raise EnvironmentError_(f"cannot read {path}: {exc}") from exc


def _payload(path: Path) -> dict:
    try:
        payload = json.loads(_read(path))
    except json.JSONDecodeError as exc:
        raise NotAnExport(f"{path} is not JSON, so not a KiCad report: {exc}") from exc
    if not isinstance(payload, dict):
        raise NotAnExport(f"{path} is JSON but not a KiCad report")
    return payload
