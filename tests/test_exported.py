"""Reading what KiCad already exported, in place of running it (#50, D28).

These need no KiCad: the fixtures' ``*.expected.xml`` files are netlists KiCad 10
exported, and the ERC/DRC reports are written here in the shape KiCad 10.0.8 writes
them (``$schema``, ``included_severities``, ``sheets[].violations`` for ERC, flat lists
for DRC). That the engine and the file give the same reading is checked against a real
engine in ``.github/workflows/self-connectivity.yml``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from kicad_netspec import cli, snapshot
from kicad_netspec.oracle import KiCadNotFound
from kicad_netspec.oracle.exported import read_netlist, read_rule_report
from kicad_netspec.parse import parse_kicadxml

FIXTURES = Path(__file__).parent / "fixtures"
GOOD = FIXTURES / "good_ldo.expected.xml"
SWAPPED = FIXTURES / "swapped_pins.expected.xml"
ALL = ["error", "warning", "exclusion"]


def _erc(tmp_path: Path, violations: list[dict[str, Any]], severities: list[str] = ALL) -> Path:
    path = tmp_path / "erc.json"
    path.write_text(
        json.dumps(
            {
                "$schema": "https://schemas.kicad.org/erc.v1.json",
                "coordinate_units": "mm",
                "included_severities": severities,
                "kicad_version": "10.0.8",
                "sheets": [{"path": "/", "uuid_path": "/", "violations": violations}],
                "source": "board.kicad_sch",
            }
        )
    )
    return path


def _drc(tmp_path: Path, unconnected: list[dict[str, Any]], severities: list[str] = ALL) -> Path:
    path = tmp_path / "drc.json"
    path.write_text(
        json.dumps(
            {
                "$schema": "https://schemas.kicad.org/drc.v1.json",
                "coordinate_units": "mm",
                "included_severities": severities,
                "kicad_version": "10.0.8",
                "schematic_parity": [],
                "source": "board.kicad_pcb",
                "unconnected_items": unconnected,
                "violations": [],
            }
        )
    )
    return path


def _violation(severity: str, kind: str = "pin_not_connected") -> dict[str, Any]:
    return {"type": kind, "severity": severity, "description": kind, "items": []}


# -- netlists ---------------------------------------------------------------------------


def test_snap_from_an_export_is_the_snapshot_of_what_kicad_exported(tmp_path: Path) -> None:
    out = tmp_path / "s.json"
    assert cli.main(["snap", "-o", str(out), str(GOOD)]) == cli.EXIT_OK

    expected = tmp_path / "expected.json"
    snapshot.write(parse_kicadxml(GOOD.read_text(encoding="utf-8")), expected)
    assert out.read_text() == expected.read_text()


def test_an_export_names_the_schematic_kicad_read_not_itself() -> None:
    """So a snapshot from the export matches one the engine takes from the schematic,
    which records the schematic (Cli10Backend.netlist)."""
    netlist = read_netlist(GOOD)
    assert Path(netlist.source).name == "good_ldo.kicad_sch"
    assert netlist.kicad_version == "Eeschema 10.0.5"


def test_diff_accepts_an_export_on_either_side(tmp_path: Path) -> None:
    assert cli.main(["diff", str(GOOD), str(GOOD)]) == cli.EXIT_OK
    assert cli.main(["diff", str(GOOD), str(SWAPPED)]) == cli.EXIT_VIOLATION

    snap = tmp_path / "before.json"
    assert cli.main(["snap", "-o", str(snap), str(GOOD)]) == cli.EXIT_OK
    assert cli.main(["diff", str(snap), str(GOOD)]) == cli.EXIT_OK


def test_kicads_default_netlist_format_is_refused_with_the_command_that_fixes_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sexpr = tmp_path / "board.net"
    sexpr.write_text('(export\n\t(version "E")\n\t(design\n\t\t(tool "Eeschema 10.0.8")))\n')
    assert cli.main(["snap", "-o", str(tmp_path / "s.json"), str(sexpr)]) == cli.EXIT_USAGE
    err = capsys.readouterr().err
    assert "s-expression" in err, "say what the file is, not only that it is wrong"
    assert "--format kicadxml" in err


@pytest.mark.parametrize(
    "body",
    [
        pytest.param("<root><nets/></root>", id="other-xml"),
        pytest.param("this is not xml", id="not-xml"),
    ],
)
def test_a_file_that_is_not_a_netlist_is_a_usage_error(tmp_path: Path, body: str) -> None:
    bad = tmp_path / "board.xml"
    bad.write_text(body)
    assert cli.main(["netlist", str(bad)]) == cli.EXIT_USAGE


def test_binary_content_is_a_usage_error_not_a_crash(tmp_path: Path) -> None:
    bad = tmp_path / "board.xml"
    bad.write_bytes(b"\xff\xfe\x00\x81")
    assert cli.main(["netlist", str(bad)]) == cli.EXIT_USAGE


def test_a_missing_export_is_an_environment_fault(tmp_path: Path) -> None:
    """As a missing schematic is for the engine (D10): nothing was read."""
    assert cli.main(["netlist", str(tmp_path / "gone.xml")]) == cli.EXIT_ENVIRONMENT


def test_a_variant_cannot_be_asked_of_an_export() -> None:
    assert cli.main(["snap", "-o", "unused.json", "--variant", "alt", str(GOOD)]) == (
        cli.EXIT_USAGE
    )


# -- check ------------------------------------------------------------------------------


def _contract(tmp_path: Path, source: str = "good_ldo.kicad_sch") -> Path:
    path = tmp_path / "c.py"
    path.write_text(
        "from kicad_netspec import Spec, net, forbid\n"
        "board = Spec(\n"
        f"    source={source!r}, name='ldo',\n"
        "    rules=[net('VIN', ['C1.1', 'U1.3']), forbid('VIN', 'GND')],\n"
        ")\n"
    )
    return path


def test_check_reads_an_export_of_the_contracts_design(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    contract = _contract(tmp_path)
    code = cli.main(["check", str(contract), "--netlist", str(GOOD), "--format", "json"])
    assert code == cli.EXIT_OK
    report = json.loads(capsys.readouterr().out)
    assert report["verdict"] == "pass"
    assert report["kicad_version"] == "Eeschema 10.0.5", "the version is the export's"


def test_check_refuses_an_export_of_a_different_design(tmp_path: Path) -> None:
    """A verdict about the wrong board is worse than none."""
    contract = _contract(tmp_path)
    assert cli.main(["check", str(contract), "--netlist", str(SWAPPED)]) == cli.EXIT_USAGE


def test_check_reads_an_export_made_on_windows(tmp_path: Path) -> None:
    """KiCad records the OS-native path; read as POSIX, a Windows one is a single name."""
    text = GOOD.read_text(encoding="utf-8")
    recorded = read_netlist(GOOD).source
    windows = tmp_path / "board.xml"
    windows.write_text(text.replace(recorded, r"C:\Users\x\boards\good_ldo.kicad_sch", 1))
    assert read_netlist(windows).source.endswith("good_ldo.kicad_sch")

    assert cli.main(["check", str(_contract(tmp_path)), "--netlist", str(windows)]) == (cli.EXIT_OK)
    other = _contract(tmp_path, source="another.kicad_sch")
    assert cli.main(["check", str(other), "--netlist", str(windows)]) == cli.EXIT_USAGE


def test_a_contract_may_name_an_export_as_its_source(tmp_path: Path) -> None:
    contract = _contract(tmp_path, source=str(GOOD))
    assert cli.main(["check", str(contract)]) == cli.EXIT_OK


# -- gate -------------------------------------------------------------------------------


def test_gate_reads_an_erc_report(tmp_path: Path) -> None:
    assert cli.main(["gate", "--erc", str(_erc(tmp_path, []))]) == cli.EXIT_OK
    failing = _erc(tmp_path, [_violation("error")])
    assert cli.main(["gate", "--erc", str(failing)]) == cli.EXIT_VIOLATION


def test_gate_reads_erc_findings_nested_per_sheet(tmp_path: Path) -> None:
    """The ERC shape that reads empty from the top level (rules.report_from_json)."""
    report = read_rule_report(_erc(tmp_path, [_violation("warning")]), "erc")
    assert [f.severity for f in report.findings] == ["warning"]
    assert report.findings[0].sheet == "/"


def test_a_drc_report_with_violations_fails(tmp_path: Path) -> None:
    failing = _drc(tmp_path, [_violation("error", "unconnected_items")])
    assert cli.main(["gate", "--drc", str(failing)]) == cli.EXIT_VIOLATION


@pytest.mark.parametrize("fail_on", ["error", "warning", "any"])
def test_a_clean_drc_report_is_incomplete_not_a_pass(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], fail_on: str
) -> None:
    """D28: the engine route always runs parity, and a report cannot show it did, so a
    clean one is not green -- that would be the board D13 is about."""
    clean = _drc(tmp_path, [])
    assert cli.main(["gate", "--drc", str(clean), "--fail-on", fail_on]) == (cli.EXIT_INCOMPLETE)
    assert "--schematic-parity" in capsys.readouterr().err


def test_gate_fails_on_either_report_when_given_both(tmp_path: Path) -> None:
    clean_erc = _erc(tmp_path, [])
    drc = _drc(tmp_path, [_violation("warning", "unconnected_items")])
    assert cli.main(["gate", "--erc", str(clean_erc), "--drc", str(drc)]) == (
        cli.EXIT_INCOMPLETE
    ), "nothing failed, and parity is unproven"
    assert cli.main(
        ["gate", "--erc", str(clean_erc), "--drc", str(drc), "--fail-on", "warning"]
    ) == (cli.EXIT_VIOLATION)

    failing = tmp_path / "failing"
    failing.mkdir()
    erc = _erc(failing, [_violation("error")])
    assert cli.main(["gate", "--erc", str(erc), "--drc", str(_drc(tmp_path, []))]) == (
        cli.EXIT_VIOLATION
    )


def test_gate_refuses_a_report_exported_at_kicads_default_severities(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """D13: at the defaults a report can be clean on a board that is not."""
    report = _erc(tmp_path, [], severities=["error", "warning"])
    assert cli.main(["gate", "--erc", str(report)]) == cli.EXIT_USAGE
    assert "--severity-all" in capsys.readouterr().err


def test_gate_refuses_a_drc_report_given_as_erc(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["gate", "--erc", str(_drc(tmp_path, []))]) == cli.EXIT_USAGE
    assert "--drc" in capsys.readouterr().err


@pytest.mark.parametrize(
    "body",
    [
        pytest.param("not json", id="not-json"),
        pytest.param("[1, 2]", id="not-an-object"),
        pytest.param('{"violations": []}', id="no-schema"),
    ],
)
def test_a_file_that_is_not_a_report_is_a_usage_error(tmp_path: Path, body: str) -> None:
    bad = tmp_path / "erc.json"
    bad.write_text(body)
    assert cli.main(["gate", "--erc", str(bad)]) == cli.EXIT_USAGE


def test_gate_takes_a_design_or_reports_not_both_and_not_neither(tmp_path: Path) -> None:
    erc = str(_erc(tmp_path, []))
    assert cli.main(["gate", "board.kicad_sch", "--erc", erc]) == cli.EXIT_USAGE
    assert cli.main(["gate"]) == cli.EXIT_USAGE


# -- doctor -----------------------------------------------------------------------------


def test_doctor_names_the_kicad_that_wrote_each_file_and_needs_no_engine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def _no_engine() -> None:
        raise KiCadNotFound("no kicad here")

    monkeypatch.setattr(cli, "find_kicad_cli", _no_engine)
    erc = _erc(tmp_path, [])
    assert cli.main(["doctor", str(GOOD), str(erc)]) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "Eeschema 10.0.5" in out
    assert "10.0.8" in out
    assert "none found" in out


def test_doctor_refuses_a_file_that_is_not_an_export(tmp_path: Path) -> None:
    bad = tmp_path / "notes.json"
    bad.write_text("{}")
    assert cli.main(["doctor", str(bad)]) == cli.EXIT_USAGE
