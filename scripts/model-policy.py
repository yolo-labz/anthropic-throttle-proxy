#!/usr/bin/env python3
"""Fetch public benchmark metadata or evaluate a local advisory decision.

Credentials are accepted only through environment variables or a local file.
No task, transcript, candidate record or prompt is transmitted to AA.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path


def read(path):
    return json.loads(Path(path).read_text())


def main(argv=None):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from anthropic_throttle_proxy.aa_catalog import (
        SnapshotError,
        atomic_write,
        credential_status,
        refresh_snapshot,
        validate_snapshot,
    )
    from anthropic_throttle_proxy.aa_public import (
        load_snapshot,
        public_timer_units,
        refresh_public_snapshot,
    )
    from anthropic_throttle_proxy.model_comparison import compare_snapshot
    from anthropic_throttle_proxy.model_policy import (
        dispatch_gate,
        retirement_catalog,
        select_model,
    )

    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    retirement = commands.add_parser(
        "export-retirement", help="Export the shared versioned retirement authority"
    )
    retirement.add_argument("--output")
    status = commands.add_parser(
        "credential-status", help="Credential presence only; never prints values"
    )
    status.add_argument("--credential-file")
    refresh = commands.add_parser("refresh", help="Atomically fetch the entire AA v2 free feed")
    refresh.add_argument("--output", required=True)
    refresh.add_argument("--credential-file")
    refresh.add_argument("--variant-bindings")
    public = commands.add_parser(
        "import-public", help="Validate an explicitly partial public-page snapshot"
    )
    public.add_argument("--input", required=True)
    public.add_argument("--output", required=True)
    public_refresh = commands.add_parser(
        "refresh-public", help="Atomically refresh a configured official public-page cohort"
    )
    public_refresh.add_argument("--config", required=True)
    public_refresh.add_argument("--output", required=True)
    timer = commands.add_parser(
        "render-public-timer",
        help="Render a distinct six-hour refresh service and timer; does not install",
    )
    comparison = commands.add_parser(
        "compare", help="Compare published intelligence and prices; does not prove admission"
    )
    comparison.add_argument("--task", required=True)
    comparison.add_argument("--snapshot", required=True)
    comparison.add_argument("--receipt")
    for argument in ("python", "script", "config", "snapshot-output", "unit-directory"):
        timer.add_argument("--" + argument, required=True)
    for name in ("select", "dispatch-check"):
        command = commands.add_parser(name)
        for arg in ("task", "candidates", "snapshot"):
            command.add_argument("--" + arg, required=True)
        command.add_argument("--policy")
        command.add_argument("--now", type=float)
        command.add_argument("--receipt")
        if name == "select":
            command.add_argument("--previous")
        else:
            command.add_argument("--decision", required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "export-retirement":
            result = retirement_catalog()
            if args.output:
                atomic_write(args.output, result)
        elif args.command == "compare":
            result = compare_snapshot(
                read(args.task), validate_snapshot(load_snapshot(args.snapshot))
            )
            if args.receipt:
                atomic_write(args.receipt, result)
        elif args.command == "credential-status":
            result = credential_status(credential_file=args.credential_file)
        elif args.command == "refresh":
            snapshot = refresh_snapshot(
                args.output,
                credential_file=args.credential_file,
                variant_bindings=read(args.variant_bindings) if args.variant_bindings else None,
            )
            result = {
                "state": "published",
                "models": len(snapshot["models"]),
                "coverage": snapshot["coverage"],
                "source": snapshot["source"],
            }
        elif args.command == "refresh-public":
            snapshot = refresh_public_snapshot(read(args.config), args.output)
            result = {
                "state": "published",
                "models": len(snapshot["models"]),
                "coverage": "partial",
                "source": snapshot["source"],
            }
        elif args.command == "render-public-timer":
            units = public_timer_units(args.python, args.script, args.config, args.snapshot_output)
            directory = Path(args.unit_directory)
            directory.mkdir(parents=True, exist_ok=True)
            for name, contents in units.items():
                destination = directory / name
                # Refuse to overwrite another configured refresh job.
                with destination.open("x") as handle:
                    handle.write(contents)
            result = {
                "state": "rendered",
                "installed": False,
                "files": [str(directory / name) for name in units],
            }
        elif args.command == "import-public":
            snapshot = validate_snapshot(read(args.input))
            if snapshot["source_kind"] not in {"aa_public_manual", "public_page"}:
                raise SnapshotError("public_import_source_kind")
            atomic_write(args.output, snapshot)
            result = {
                "state": "imported",
                "models": len(snapshot["models"]),
                "coverage": "partial",
                "source": snapshot["source"],
            }
        else:
            task, candidates, snapshot = (
                read(args.task),
                read(args.candidates),
                load_snapshot(args.snapshot),
            )
            policy = read(args.policy) if args.policy else None
            now = time.time() if args.now is None else args.now
            if args.command == "select":
                result = select_model(
                    task,
                    candidates,
                    snapshot,
                    now=now,
                    policy=policy,
                    previous=read(args.previous) if args.previous else None,
                )
            else:
                result = dispatch_gate(
                    read(args.decision), task, candidates, snapshot, now=now, policy=policy
                )
            if args.receipt:
                atomic_write(args.receipt, result)
        print(json.dumps(result, sort_keys=True, allow_nan=False))
        return 0
    except (SnapshotError, ValueError, OSError, TypeError, KeyError) as error:
        reason = error.code if isinstance(error, SnapshotError) else type(error).__name__
        print(json.dumps({"state": "error", "reason": reason}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
