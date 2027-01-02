"""Command line entry point.

Argparse, not click or typer: the core has no runtime dependencies and this is the
reason to keep it that way.

Exit codes are part of the contract (DECISIONS D10) and mean different things::

    0  the design was read, and nothing asked for was violated
    1  the design was read, and something was violated -- a statement about the design
    2  part of the contract could not be evaluated -- NOT a pass and NOT a fail
    4  the engine could not run, or its input was unreadable -- NOT about the design
   64  usage: bad arguments, including every argparse error (EX_USAGE)
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path, PurePosixPath, PureWindowsPath

from kicad_netspec import __version__, contract, snapshot
from kicad_netspec.check import CheckReport, Verdict, check_spec
from kicad_netspec.diff import NetlistDiff, diff_netlists
from kicad_netspec.isolate import ContractError, load_isolated
from kicad_netspec.model import Netlist
from kicad_netspec.ops.guard import guard as run_guard
from kicad_netspec.oracle import (
    Cli10Backend,
    EnvironmentError_,
    KiCadNotFound,
    NotAnExport,
    RuleReport,
    exported,
    find_kicad_cli,
)
from kicad_netspec.report import check_report

EXIT_OK = 0
EXIT_VIOLATION = 1
EXIT_INCOMPLETE = 2
EXIT_ENVIRONMENT = 4
EXIT_USAGE = 64
"""EX_USAGE. 2 used to mean this, which is what partspec calls INCOMPLETE -- a consumer
branching on 2 across the two tools read "you invoked me wrong" as "I could not
decide" (A1). netspec follows partspec, because 2 is where the third verdict belongs
and usage has a conventional code of its own."""

_EXIT: dict[Verdict, int] = {
    "pass": EXIT_OK,
    "fail": EXIT_VIOLATION,
    "incomplete": EXIT_INCOMPLETE,
    "error": EXIT_ENVIRONMENT,
}


def main(argv: Sequence[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    # Everything after the first bare `--` is the command `guard` should run. Split it
    # off before argparse sees it: argparse.REMAINDER would otherwise swallow any flag
    # that happens to follow the positional argument.
    trailing: list[str] = []
    if "--" in raw:
        cut = raw.index("--")
        raw, trailing = raw[:cut], raw[cut + 1 :]

    parser = _parser()
    try:
        args = parser.parse_args(raw)
    except SystemExit as exc:
        # argparse exits 2 on a usage error, and 2 is EXIT_INCOMPLETE -- a mistyped
        # flag must not read as "could not decide" (A1). --help and --version exit
        # 0 and pass through untouched. Same remap as partspec.
        raise SystemExit(EXIT_USAGE if exc.code == 2 else exc.code) from None
    args.trailing = trailing
    if not getattr(args, "handler", None):
        parser.print_help()
        return EXIT_USAGE
    try:
        return int(args.handler(args))
    except NotAnExport as exc:
        # A file given in place of running KiCad that is not what KiCad exports: the
        # invocation is wrong, and nothing was read about any design (#50).
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except EnvironmentError_ as exc:
        # An environment fault is never a statement about the design.
        print(f"error: {exc}", file=sys.stderr)
        print(
            "\nThis is an environment problem, not a finding about your design.",
            file=sys.stderr,
        )
        return EXIT_ENVIRONMENT


_DESIGN_HELP = "a .kicad_sch, or the netlist KiCad exported from one (--format kicadxml)"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="netspec",
        description="Verify PCB connectivity against declared engineering intent.",
    )
    parser.add_argument("--version", action="version", version=f"netspec {__version__}")
    subs = parser.add_subparsers(dest="command")

    doctor = subs.add_parser("doctor", help="check that a KiCad engine can be found and run")
    doctor.add_argument(
        "files",
        type=Path,
        nargs="*",
        help="exported netlists or ERC/DRC reports: say what each is and which KiCad "
        "wrote it; no engine is needed to read them",
    )
    doctor.set_defaults(handler=_doctor)

    netlist = subs.add_parser("netlist", help="show what KiCad thinks is connected")
    netlist.add_argument("schematic", type=Path, help=_DESIGN_HELP)
    netlist.add_argument("--variant", default=None, help="design variant to export")
    netlist.add_argument(
        "--all", action="store_true", help="include nets with only one pin on them"
    )
    netlist.set_defaults(handler=_netlist)

    snap = subs.add_parser("snap", help="record connectivity as stable JSON")
    snap.add_argument("schematic", type=Path, help=_DESIGN_HELP)
    snap.add_argument("-o", "--output", type=Path, required=True)
    snap.add_argument("--variant", default=None)
    snap.set_defaults(handler=_snap)

    d = subs.add_parser("diff", help="what changed between two readings of a design")
    d.add_argument("before", type=Path, help="a snapshot, an exported netlist, or a schematic")
    d.add_argument("after", type=Path, help="a snapshot, an exported netlist, or a schematic")
    d.add_argument("--variant", default=None)
    d.add_argument("--exit-zero", action="store_true", help="report changes but always exit 0")
    d.set_defaults(handler=_diff)

    check = subs.add_parser("check", help="adjudicate a contract against the design")
    check.add_argument("contract", help="path to a contract, optionally 'file.py:name'")
    check.add_argument(
        "--format",
        choices=("text", "json"),
        default="text",
        help="text for a person, json for anything else (D2)",
    )
    check.add_argument(
        "--netlist",
        type=Path,
        default=None,
        help="read this netlist KiCad exported from the contract's schematic, "
        "instead of running KiCad on it",
    )
    check.set_defaults(handler=_check)

    gate = subs.add_parser("gate", help="run ERC and DRC at every severity")
    gate.add_argument(
        "design", type=Path, nargs="?", default=None, help="a .kicad_sch or a .kicad_pcb"
    )
    gate.add_argument(
        "--erc",
        type=Path,
        default=None,
        help="read this ERC report KiCad exported (--format json --severity-all) "
        "instead of running ERC",
    )
    gate.add_argument(
        "--drc",
        type=Path,
        default=None,
        help="read this DRC report KiCad exported (--format json --severity-all "
        "--schematic-parity) instead of running DRC",
    )
    gate.add_argument(
        "--fail-on",
        default="error",
        choices=("error", "warning", "any"),
        help="which severity should fail the gate (default: error)",
    )
    gate.set_defaults(handler=_gate)

    g = subs.add_parser("guard", help="run a command and adjudicate what it did")
    g.add_argument("schematic", type=Path)
    g.add_argument("--contract", default=None, help="also check this contract afterwards")
    g.add_argument("--dry-run", action="store_true", help="read twice without running anything")
    g.set_defaults(handler=_guard)

    return parser


def _doctor(args: argparse.Namespace) -> int:
    files = getattr(args, "files", None) or []
    for path in files:
        kind, version = exported.describe(path)
        print(f"file     : {path}")
        print(f"  is     : exported {kind}")
        print(f"  KiCad  : {version or 'not recorded'}")
    if files:
        # The files are what will be read, so an engine is optional here. Say whether
        # there is one, but do not fail for its absence: that is the point of #50.
        try:
            cli = find_kicad_cli()
        except KiCadNotFound:
            print("engine   : none found (not needed to read the files above)")
            return EXIT_OK
        print(f"engine   : {cli}  (not used for the files above)")
        return EXIT_OK
    cli = find_kicad_cli()
    caps = Cli10Backend(cli).capabilities()
    print(f"engine   : {cli}")
    print(f"invoked  : {' '.join(cli.argv)}")
    if cli.sandboxed:
        print("note     : sandboxed engine; work files are written beside the design")
    print(f"can do   : {caps}")
    return EXIT_OK


def _read_netlist(path: Path, variant: str | None) -> Netlist:
    """Run KiCad on a schematic, or read the netlist KiCad already exported from one."""
    if path.suffix in exported.NETLIST_SUFFIXES:
        if variant:
            raise NotAnExport(
                f"--variant does not apply to {path}: the variant is chosen when the "
                "netlist is exported"
            )
        return exported.read_netlist(path)
    return Cli10Backend().netlist(path, variant=variant)


def _netlist(args: argparse.Namespace) -> int:
    netlist = _read_netlist(args.schematic, args.variant)

    print(f"{netlist.source or args.schematic}")
    print(f"  {len(netlist.components)} components, {len(netlist.nets)} nets")

    shown = netlist.nets.values() if args.all else netlist.connected_nets
    width = max((len(n.name) for n in shown), default=0)
    for net in sorted(shown, key=lambda n: (n.anonymous, n.name)):
        pins = ", ".join(sorted(str(node) for node in net.nodes))
        marker = " " if net.connected else "!"
        print(f"  {marker} {net.name:<{width}}  {pins}")

    isolated = netlist.isolated_nodes
    if isolated and not args.all:
        print(f"\n  {len(isolated)} pin(s) connected to nothing: ", end="")
        print(", ".join(str(n) for n in isolated[:8]) + (" ..." if len(isolated) > 8 else ""))
    if not netlist.connected_nets:
        print("\n  nothing in this schematic is connected to anything.")
        return EXIT_VIOLATION
    return EXIT_OK


def _snap(args: argparse.Namespace) -> int:
    netlist = _read_netlist(args.schematic, args.variant)
    out = snapshot.write(netlist, args.output)
    print(f"{out}  ({len(netlist.components)} components, {len(netlist.nets)} nets)")
    return EXIT_OK


def _load_side(path: Path, variant: str | None) -> Netlist:
    """Accept a snapshot, an exported netlist or a design, so `diff` needs no flags."""
    if path.suffix == ".json":
        try:
            return snapshot.read(path)
        except snapshot.SnapshotError as exc:
            raise EnvironmentError_(str(exc)) from exc
    return _read_netlist(path, variant)


def _diff(args: argparse.Namespace) -> int:
    before = _load_side(args.before, args.variant)
    after = _load_side(args.after, args.variant)
    result = diff_netlists(before, after)
    _print_diff(result)
    if args.exit_zero or result.empty:
        return EXIT_OK
    return EXIT_VIOLATION


def _print_diff(result: NetlistDiff) -> None:
    if result.empty and not result.benign:
        print("no change in connectivity")
        return

    if result.structural:
        print("NET CHANGES")
        for change in result.structural:
            print(f"  {change}")

    if result.component_changes:
        print("\nCOMPONENTS")
        for change in result.component_changes:
            print(f"  {change}")

    if result.now_floating or result.no_longer_floating:
        print("\nFLOATING PINS")
        for node in result.now_floating:
            print(f"  ! {node}  is no longer connected to anything")
        for node in result.no_longer_floating:
            print(f"  + {node}  is now connected")

    if result.pin_swaps:
        print("\nPIN SWAPS  (a connection moved between pins of one part)")
        for swap in result.pin_swaps:
            print(f"  {swap}")

    if result.benign:
        print(f"\n{len(result.benign)} net(s) renamed with no change in membership")

    print()
    if result.empty:
        print("no change in connectivity")
        return
    bits = []
    if result.structural:
        bits.append(f"{len(result.structural)} net change(s)")
    if result.component_changes:
        bits.append(f"{len(result.component_changes)} component change(s)")
    if result.now_floating:
        bits.append(f"{len(result.now_floating)} pin(s) newly floating")
    risky = [s for s in result.pin_swaps if s.polarity_risk]
    if result.pin_swaps:
        bits.append(f"{len(result.pin_swaps)} pin swap(s)")
    print("CHANGED  " + ", ".join(bits))
    if risky:
        print(
            f"\nWARNING: {len(risky)} pin swap(s) on a two-pin part. If any is polarised, "
            "it is now backwards, and ERC will not tell you."
        )


def _print_check(report: CheckReport) -> None:
    for result in report.results:
        print(f"  {result}")
    counts = {s: len(report.of_status(s)) for s in ("pass", "fail", "skipped", "unsupported")}
    summary = ", ".join(f"{v} {k}" for k, v in counts.items() if v)
    print(f"\n{report.verdict.upper()}  ({summary})")
    if counts["skipped"]:
        print("note: a skipped rule was not evaluated, and is not a pass.")


def _check(args: argparse.Namespace) -> int:
    # A contract is executed Python (D8) and runs before the design is read, so in this
    # process it could replace the oracle and have netspec report on a board it invented.
    # It runs in a child instead and hands back only declarations; the netlist below is
    # read here, by an oracle the contract never touched. See isolate.py.
    try:
        spec = load_isolated(args.contract)
    except ContractError as exc:
        raise EnvironmentError_(str(exc)) from exc

    source = Path(contract.resolve_source(spec, args.contract))
    if args.netlist is not None:
        netlist = _exported_for(args.netlist, source, spec.variant)
        source = args.netlist
    else:
        netlist = _read_netlist(source, spec.variant)
    report = check_spec(spec, netlist)

    if getattr(args, "format", "text") == "json":
        document = check_report(
            report, contract=str(args.contract), name=spec.name, netlist=netlist
        )
        print(json.dumps(document, indent=2, sort_keys=False))
    else:
        print(f"{source}")
        _print_check(report)
    return _EXIT[report.verdict]


def _file_name(recorded: str) -> str:
    """The file name in a path KiCad recorded on whatever system exported it.

    KiCad writes the OS-native path, so a netlist exported on Windows names
    ``C:\\...\\board.kicad_sch``, which a POSIX ``Path`` reads as one long name.
    """
    if "\\" in recorded:
        return PureWindowsPath(recorded).name
    return PurePosixPath(recorded).name


def _exported_for(path: Path, source: Path, variant: str | None) -> Netlist:
    """An exported netlist, refused unless it was exported from the contract's design.

    Matched on the file name KiCad recorded, not the whole path: the export may come
    from another checkout or another machine, as in a CI job that exports and a job
    that checks. A different name is a different design, and checking a contract
    against it would be a verdict about the wrong board.
    """
    if path.suffix not in exported.NETLIST_SUFFIXES:
        raise NotAnExport(f"--netlist takes an exported netlist (.xml), not {path}")
    netlist = _read_netlist(path, None)
    recorded = _file_name(netlist.source)
    if recorded != source.name:
        raise NotAnExport(
            f"{path} was exported from {recorded or 'an unnamed design'}, "
            f"but the contract reads {source.name}"
        )
    if variant:
        print(
            f"note: the contract asks for variant {variant!r}; netspec cannot tell which "
            f"variant {path} was exported with",
            file=sys.stderr,
        )
    return netlist


def _print_rules(report: RuleReport, label: str) -> None:
    errors, warnings = report.errors, report.warnings
    print(f"{label}: {len(errors)} error(s), {len(warnings)} warning(s)")
    for finding in report.findings:
        if finding.severity in ("error", "warning"):
            where = f" [{finding.sheet}]" if finding.sheet else ""
            print(f"  {finding}{where}")


def _gate(args: argparse.Namespace) -> int:
    candidates: tuple[tuple[exported.RuleKind, Path | None], ...] = (
        ("erc", args.erc),
        ("drc", args.drc),
    )
    files: list[tuple[exported.RuleKind, Path]] = [
        (kind, path) for kind, path in candidates if path is not None
    ]
    design: Path | None = args.design
    if files and design is not None:
        raise NotAnExport("gate takes a design to check, or exported reports, not both")

    reports: list[RuleReport] = []
    if files:
        for kind, path in files:
            report = exported.read_rule_report(path, kind)
            label = "ERC" if kind == "erc" else "DRC"
            _print_rules(report, f"{label} (from {path}, KiCad {report.kicad_version or '?'})")
            reports.append(report)
    else:
        if design is None:
            raise NotAnExport("gate needs a design, or --erc and/or --drc reports")
        backend = Cli10Backend()
        if design.suffix == ".kicad_pcb":
            report = backend.drc(design, schematic_parity=True)
            _print_rules(report, "DRC (with schematic parity)")
        else:
            report = backend.erc(design)
            _print_rules(report, "ERC")
        reports.append(report)

    print(
        "\nseverities requested: "
        + ", ".join(reports[0].severities_requested)
        + "   (KiCad's defaults would hide most of these)"
    )
    errors = sum(len(r.errors) for r in reports)
    warnings = sum(len(r.warnings) for r in reports)
    threshold = {
        "error": errors,
        "warning": errors + warnings,
        "any": sum(len(r.findings) for r in reports),
    }[args.fail_on]
    if threshold:
        return EXIT_VIOLATION
    if any(kind == "drc" for kind, _ in files):
        # The engine route always runs parity. A DRC report cannot show that it did
        # (D28), so a clean one is not a pass: green here would be the board D13 is
        # about. Incomplete, not refused, because no report can ever prove parity.
        print(
            "incomplete: a DRC report does not record whether --schematic-parity was "
            "used, so schematic parity is unproven",
            file=sys.stderr,
        )
        return EXIT_INCOMPLETE
    return EXIT_OK


def _guard(args: argparse.Namespace) -> int:
    argv = list(args.trailing)
    if not argv and not args.dry_run:
        print(
            "guard needs a command after `--`:\n  netspec guard board.kicad_sch -- <command>",
            file=sys.stderr,
        )
        return EXIT_USAGE

    spec = None
    if args.contract:
        try:
            spec = load_isolated(args.contract)
        except ContractError as exc:
            raise EnvironmentError_(str(exc)) from exc

    backend = Cli10Backend()
    print(f"guarding {args.schematic}")
    result = run_guard(args.schematic, argv or ["true"], read=backend.netlist, spec=spec)

    print(f"\n-- {result.command} --\n")
    _print_diff(result.diff)

    if result.check is not None:
        print("\nCONTRACT")
        _print_check(result.check)

    if result.ok:
        return EXIT_OK
    if not result.command.ok:
        print("\nthe command itself failed; the design may be half-edited.")
    return EXIT_VIOLATION


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
