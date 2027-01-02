"""KiCad's ERC and DRC JSON reports, read into a :class:`RuleReport`.

Shared by the engine backend, which has KiCad write a report and reads it back, and by
``exported``, which reads a report KiCad wrote earlier. One reader, so the two routes
cannot disagree about what a report says.
"""

from __future__ import annotations

from collections.abc import Sequence

from kicad_netspec.oracle.base import Finding, RuleReport

__all__ = ["ALL_SEVERITIES", "DRC_CATEGORIES", "ERC_CATEGORIES", "report_from_json"]

ALL_SEVERITIES = ("error", "warning", "exclusion")
ERC_CATEGORIES = ("violations",)
DRC_CATEGORIES = ("violations", "unconnected_items", "schematic_parity")


def report_from_json(payload: dict, source: str, categories: Sequence[str]) -> RuleReport:
    """Normalise KiCad's two report shapes into one.

    ``pcb drc`` puts findings in flat top-level lists. ``sch erc`` nests them per sheet
    under ``sheets[].violations``, which is easy to miss: reading only the top level
    yields an empty report on a schematic that in fact has violations.
    """
    findings: list[Finding] = []

    for category in categories:
        for entry in payload.get(category, ()):
            findings.append(_finding(entry, category))

    for sheet in payload.get("sheets", ()):
        path = sheet.get("path", "")
        for entry in sheet.get("violations", ()):
            findings.append(_finding(entry, "violations", sheet=path))

    return RuleReport(
        findings=tuple(findings),
        source=source,
        kicad_version=str(payload.get("kicad_version", "")),
        severities_requested=ALL_SEVERITIES,
    )


def _finding(entry: dict, category: str, *, sheet: str = "") -> Finding:
    return Finding(
        kind=entry.get("type", "unknown"),
        severity=entry.get("severity", "unknown"),
        description=entry.get("description", ""),
        category=category,
        sheet=sheet,
        items=tuple(
            i.get("description", "") for i in entry.get("items", ()) if isinstance(i, dict)
        ),
    )
