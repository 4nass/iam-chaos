"""Command line entry point for YAML-driven IAM scenarios."""

import argparse
import json
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import List, Optional

from iam_chaos.engine import ScenarioEngine
from iam_chaos.reporting import write_artifacts
from iam_chaos.scim import ScimDriver
from iam_chaos.scim_capabilities import load_scim_capabilities
from iam_chaos.spec import ScenarioSpecError, load_scenario, validate_seed


def parse_seed(value: str):
    try:
        return int(value)
    except ValueError:
        return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="iam-chaos",
        description="Run IAM lifecycle scenarios offline or against a SCIM test service",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    validate_parser = subparsers.add_parser(
        "validate", help="check a YAML scenario without running it"
    )
    validate_parser.add_argument("scenario", type=Path, help="versioned YAML scenario file")

    run_parser = subparsers.add_parser(
        "run", help="execute a versioned YAML scenario offline"
    )
    run_parser.add_argument(
        "scenario", type=Path, help="versioned YAML scenario file"
    )
    run_parser.add_argument(
        "--seed", type=parse_seed, help="override the seed declared by the scenario"
    )
    run_parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("output/iam-chaos"),
        help="directory for payloads.json, events.json and report.json",
    )
    run_parser.add_argument(
        "--allow-failures",
        action="store_true",
        help="return zero when expected/actual assertions differ",
    )
    scim_parser = subparsers.add_parser(
        "run-scim", help="run a synthetic identity lifecycle against a SCIM test service"
    )
    scim_parser.add_argument("scenario", type=Path, help="versioned YAML scenario file")
    scim_parser.add_argument("--base-url", required=True, help="SCIM base URL for the test tenant")
    scim_parser.add_argument("--timeout", type=float, default=10.0, help="HTTP timeout in seconds")
    scim_parser.add_argument(
        "--capabilities", type=Path, help="YAML target profile for duplicate-create checks"
    )
    scim_parser.add_argument(
        "--output-dir", type=Path, default=Path("output/iam-chaos-scim"),
        help="directory for report.json",
    )
    return parser


def run_scim(args: argparse.Namespace) -> int:
    driver = ScimDriver(
        args.base_url, token=os.environ.get("IAM_CHAOS_SCIM_TOKEN"), timeout=args.timeout
    )
    spec = load_scenario(args.scenario)
    capabilities = load_scim_capabilities(args.capabilities) if args.capabilities else None
    path = args.output_dir / "report.json"
    report = None
    try:
        args.output_dir.mkdir(parents=True, exist_ok=True)
        if path.is_dir():
            raise IsADirectoryError(path)
        with TemporaryDirectory(dir=args.output_dir) as directory:
            temporary = Path(directory) / "report.json"
            with temporary.open("w", encoding="utf-8") as handle:
                report = driver.run(spec, capabilities=capabilities)
                json.dump(report, handle, indent=2, sort_keys=True)
                handle.write("\n")
            temporary.replace(path)
    except OSError as exc:
        print(f"iam-chaos: SCIM report.json was not updated: {exc}", file=sys.stderr)
        if report is not None:
            recovery = {
                "run_id": report["run_id"],
                "remaining_resources": report["remaining_resources"],
            }
            if report["operations"]:
                last = report["operations"][-1]
                unresolved_create = last["action"] == "create" and last["resource_id"] is None
                unresolved_duplicate = (
                    last["action"] == "duplicate_create"
                    and last["write_attempted"]
                    and (
                        last["write_status"] is None
                        or last["matching_users"] != 1
                        or last["actual_outcome"] in {"created", "not_verified"}
                    )
                )
                if unresolved_create or unresolved_duplicate:
                    recovery["unconfirmed_create_external_id"] = last["expected"]["externalId"]
            print(json.dumps(recovery, sort_keys=True), file=sys.stderr)
        return 3
    print(json.dumps(report["summary"], indent=2, sort_keys=True))
    print(f"report: {path}")
    if any(operation["error"] for operation in report["operations"]):
        return 3
    return 1 if report["summary"]["failed"] else 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "run-scim":
            return run_scim(args)
        spec = load_scenario(args.scenario)
        if args.command == "validate":
            print(f"Valid scenario (YAML v{spec.version}): {spec.name}")
            return 0
        seed = None if args.seed is None else validate_seed(args.seed)
        report = ScenarioEngine(seed=seed).run(spec)
    except ScenarioSpecError as exc:
        parser.error(str(exc))

    paths = write_artifacts(report, args.output_dir)
    print(json.dumps(report.summary, indent=2, sort_keys=True))
    for name, path in paths.items():
        print("{}: {}".format(name, path))
    if report.summary["failed"] and not args.allow_failures:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
