#!/usr/bin/env python3
"""Run the one-org AI audit across multiple Salesforce orgs (thin loop).

This is the low-effort multi-org option: it does not change the single-org
logic. It simply enumerates orgs (from your explicit list or from
`sf org list --json`) and invokes ``scripts/discover_one_org.py`` once per org,
isolating per-org failures and printing a summary at the end.

Examples:
    # Audit specific orgs
    python3 scripts/discover_orgs.py prod uat agentforce

    # Audit every connected org the Salesforce CLI knows about
    python3 scripts/discover_orgs.py

    # Open each org's HTML report as it finishes (default: suppressed)
    python3 scripts/discover_orgs.py prod uat --open
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ARTIFACTS_DIR = ROOT / "artifacts"
ONE_ORG_SCRIPT = ROOT / "scripts" / "discover_one_org.py"


def list_connected_orgs() -> list[str]:
    """Return alias/username handles for connected orgs known to the CLI."""
    proc = subprocess.run(
        ["sf", "org", "list", "--json"],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise SystemExit(
            "`sf org list --json` failed:\n" + (proc.stderr or proc.stdout or "unknown error")
        )
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise SystemExit(f"Could not parse `sf org list --json` output: {exc}")

    result = data.get("result", {})
    seen: set[str] = set()
    orgs: list[str] = []
    for value in result.values():
        if not isinstance(value, list):
            continue
        for entry in value:
            if not isinstance(entry, dict):
                continue
            connected = entry.get("connectedStatus") == "Connected"
            active_scratch = entry.get("status") == "Active"
            if not (connected or active_scratch):
                continue
            handle = entry.get("alias") or entry.get("username")
            if not handle or handle in seen:
                continue
            seen.add(handle)
            orgs.append(handle)
    return orgs


def confirm_run(orgs: list[str], total_available: int, args: argparse.Namespace) -> bool:
    """Show a splash screen describing the run and ask the user to continue."""
    dataspace = args.dataspace if args.dataspace else "(none)"
    open_state = "yes" if args.open else "no (default; use --open to enable)"
    if args.limit is not None:
        org_count_line = f"{len(orgs)} of {total_available} available  (limited by --limit {args.limit})"
    else:
        org_count_line = f"{len(orgs)} of {total_available} available"

    bar = "=" * 70
    lines = [
        "",
        bar,
        " Salesforce AI Audit - Multi-Org Run",
        bar,
        "This will run the single-org AI audit (scripts/discover_one_org.py)",
        "once for each target org, writing Markdown + HTML reports under",
        "artifacts/<timestamp>/ and printing a summary table at the end.",
        "",
        "Run plan:",
        f"  Orgs to process : {org_count_line}",
    ]
    for index, org in enumerate(orgs, start=1):
        lines.append(f"      {index}. {org}")
    lines.extend(
        [
            f"  Data Cloud space: {dataspace}",
            f"  Open reports    : {open_state}",
            "",
            "Parameters in effect:",
            f"  --limit      {args.limit if args.limit is not None else 'off'}   Max orgs processed this run",
            f"  --dataspace  {dataspace}   Passed through to each org run",
            f"  --open       {'on' if args.open else 'off'}   Auto-open each HTML report when finished",
            f"  --yes / -y   {'on' if args.yes else 'off'}   Skip this confirmation prompt",
            bar,
        ]
    )
    print("\n".join(lines))

    if args.yes:
        print("Auto-confirmed (--yes).")
        return True

    while True:
        try:
            answer = input("Continue? [y/N]: ").strip().lower()
        except EOFError:
            answer = ""
        if answer in ("y", "yes"):
            return True
        if answer in ("n", "no", ""):
            return False
        print("Please enter 'y' (yes) or 'n' (no).")


def newest_run_dir(since: float) -> Path | None:
    """Return the most recent artifacts/<timestamp> directory created since `since`."""
    if not ARTIFACTS_DIR.exists():
        return None
    candidates = [
        path
        for path in ARTIFACTS_DIR.iterdir()
        if path.is_dir() and path.stat().st_mtime >= since - 1
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda path: path.stat().st_mtime)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run the Salesforce AI audit across multiple orgs.",
    )
    parser.add_argument(
        "orgs",
        nargs="*",
        help="Org aliases/usernames. If omitted, all connected orgs from `sf org list` are used.",
    )
    parser.add_argument(
        "--dataspace",
        default=None,
        help="Optional Data Cloud dataspace passed through to each org run.",
    )
    parser.add_argument(
        "--open",
        action="store_true",
        help="Open each org's HTML report as it finishes (default: suppressed to avoid many tabs).",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        metavar="N",
        help="Process at most N orgs this run (applied after the org list is resolved).",
    )
    parser.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="Skip the confirmation splash screen and proceed immediately.",
    )
    args = parser.parse_args()

    if args.limit is not None and args.limit <= 0:
        raise SystemExit("--limit must be a positive integer.")

    orgs = args.orgs or list_connected_orgs()
    if not orgs:
        raise SystemExit(
            "No orgs to audit. Pass aliases explicitly, or authenticate orgs with `sf org login`."
        )

    total_available = len(orgs)
    if args.limit is not None:
        orgs = orgs[: args.limit]

    if not confirm_run(orgs, total_available, args):
        print("Aborted. No orgs were processed.")
        return 0

    env = os.environ.copy()
    if not args.open:
        env["AI_AUDIT_SKIP_OPEN"] = "1"

    print(f"Auditing {len(orgs)} org(s): {', '.join(orgs)}")

    results: list[tuple[str, int, Path | None]] = []
    for index, org in enumerate(orgs, start=1):
        print(f"\n===== [{index}/{len(orgs)}] {org} =====")
        start = time.time()
        cmd = [sys.executable, str(ONE_ORG_SCRIPT), org]
        if args.dataspace:
            cmd += ["--dataspace", args.dataspace]
        completed = subprocess.run(cmd, env=env)
        run_dir = newest_run_dir(start)
        report = run_dir / "reports" / "summary.html" if run_dir else None
        results.append((org, completed.returncode, report))

    print("\n\n===== Multi-org audit summary =====")
    width = max((len(org) for org, _, _ in results), default=3)
    for org, code, report in results:
        status = "ok" if code == 0 else f"FAILED (exit {code})"
        if report and report.exists():
            location = str(report.relative_to(ROOT))
        else:
            location = "(no report found)"
        print(f"  {org.ljust(width)}  {status:<18}  {location}")

    failures = [org for org, code, _ in results if code != 0]
    if failures:
        print(f"\n{len(failures)} org(s) failed: {', '.join(failures)}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
