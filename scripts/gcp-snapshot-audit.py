#!/usr/bin/env python3
"""
gcp-snapshot-audit — GCP persistent disk snapshot audit

WHAT IT DOES
    Enumerates persistent disks in a GCP project (optionally scoped to one
    zone/region) and cross-references them against resource policies
    (snapshot schedules) attached to each disk. Produces a report of:
      - disks WITH an attached snapshot schedule (resource policy)
      - disks WITHOUT any snapshot schedule (the actionable list)
      - snapshot schedules defined in the project and which disks use them

ASSUMPTIONS
    - The `gcloud` CLI is installed and on PATH.
    - The invoking identity is already authenticated (`gcloud auth login`
      or `gcloud auth activate-service-account`) and has at least
      `roles/compute.viewer` on the target project.
    - A default project is set via `gcloud config set project ...`, the
      `--project` flag, or the `CLOUDSDK_CORE_PROJECT` / `GOOGLE_CLOUD_PROJECT`
      env var. No project is hardcoded here.
    - `gcloud` output is requested as JSON and parsed accordingly; this
      script does not scrape human-readable table output.
    - Disks with zero recent snapshots but an attached resource policy are
      still counted as "scheduled" — this script audits *configuration*
      (is a schedule attached), not whether that schedule has successfully
      run. Verifying execution history is a separate concern.

HOW TO RUN
    # Basic audit of the current gcloud project, all zones:
    ./gcp-snapshot-audit.py

    # Specific project:
    ./gcp-snapshot-audit.py --project my-project-id

    # Restrict to a zone or region prefix (substring match on disk zone/region):
    ./gcp-snapshot-audit.py --project my-project-id --zone us-central1

    # Machine-readable output:
    ./gcp-snapshot-audit.py --project my-project-id --json

    # Only show the actionable list (disks lacking a schedule):
    ./gcp-snapshot-audit.py --project my-project-id --missing-only

    Exit codes:
      0 = ran successfully, no unscheduled disks found
      1 = ran successfully, unscheduled disks found (useful in CI gating)
      2 = tool/credential/environment error (gcloud missing, auth failure, etc.)

REQUIRES
    Python 3.8+, stdlib only (subprocess, json, argparse). No third-party
    packages needed; `gcloud` itself does the API calls.
"""

import argparse
import json
import shutil
import subprocess
import sys
from collections import defaultdict


def eprint(*args, **kwargs):
    print(*args, file=sys.stderr, **kwargs)


def parse_args():
    parser = argparse.ArgumentParser(
        prog="gcp-snapshot-audit",
        description="Audit GCP persistent disks for missing snapshot schedules.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--project",
        default=None,
        help=(
            "GCP project ID to audit. Defaults to the gcloud CLI's active "
            "project (from `gcloud config get-value project`), or the "
            "CLOUDSDK_CORE_PROJECT / GOOGLE_CLOUD_PROJECT env vars if set."
        ),
    )
    parser.add_argument(
        "--zone",
        default=None,
        help=(
            "Substring filter on disk zone or region (e.g. 'us-central1'). "
            "If omitted, all zones/regions in the project are audited."
        ),
    )
    parser.add_argument(
        "--missing-only",
        action="store_true",
        help="Only report disks that lack an attached snapshot schedule.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit the report as JSON instead of a human-readable table.",
    )
    parser.add_argument(
        "--gcloud-bin",
        default="gcloud",
        help="Path to the gcloud executable, if not on PATH.",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=120,
        help="Timeout in seconds for each gcloud subprocess call.",
    )
    return parser.parse_args()


def require_gcloud(gcloud_bin):
    if shutil.which(gcloud_bin) is None:
        eprint(
            f"ERROR: '{gcloud_bin}' was not found on PATH.\n"
            "Install the Google Cloud SDK and ensure `gcloud` is available, "
            "or pass --gcloud-bin /path/to/gcloud."
        )
        sys.exit(2)


def run_gcloud(gcloud_bin, args, timeout):
    """Run a gcloud command requesting JSON output, return parsed JSON."""
    cmd = [gcloud_bin] + args + ["--format=json"]
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except FileNotFoundError:
        eprint(f"ERROR: could not execute '{gcloud_bin}'. Is it installed and on PATH?")
        sys.exit(2)
    except subprocess.TimeoutExpired:
        eprint(f"ERROR: command timed out after {timeout}s: {' '.join(cmd)}")
        sys.exit(2)

    if result.returncode != 0:
        stderr = result.stderr.strip()
        if "credential" in stderr.lower() or "auth" in stderr.lower() or "login" in stderr.lower():
            eprint(
                "ERROR: gcloud reported an authentication problem.\n"
                "Run `gcloud auth login` (or activate a service account) and retry.\n"
                f"gcloud stderr:\n{stderr}"
            )
        elif "project" in stderr.lower() and (
            "not found" in stderr.lower() or "does not exist" in stderr.lower()
        ):
            eprint(
                "ERROR: gcloud reported the project could not be found or "
                "accessed.\n"
                f"gcloud stderr:\n{stderr}"
            )
        else:
            eprint(f"ERROR: gcloud command failed: {' '.join(cmd)}\nstderr:\n{stderr}")
        sys.exit(2)

    stdout = result.stdout.strip()
    if not stdout:
        return []

    try:
        return json.loads(stdout)
    except json.JSONDecodeError as exc:
        eprint(f"ERROR: could not parse gcloud JSON output: {exc}")
        sys.exit(2)


def resolve_project(explicit_project, gcloud_bin, timeout):
    if explicit_project:
        return explicit_project

    import os

    env_project = os.environ.get("CLOUDSDK_CORE_PROJECT") or os.environ.get(
        "GOOGLE_CLOUD_PROJECT"
    )
    if env_project:
        return env_project

    try:
        result = subprocess.run(
            [gcloud_bin, "config", "get-value", "project"],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        result = None

    if result and result.returncode == 0:
        value = result.stdout.strip()
        if value and value != "(unset)":
            return value

    eprint(
        "ERROR: no GCP project specified.\n"
        "Pass --project, set CLOUDSDK_CORE_PROJECT / GOOGLE_CLOUD_PROJECT, "
        "or run `gcloud config set project <id>`."
    )
    sys.exit(2)


def zone_or_region_of(disk):
    """Disks report either a 'zone' (zonal) or 'region' (regional) URL field."""
    for key in ("zone", "region"):
        url = disk.get(key)
        if url:
            return url.rstrip("/").rsplit("/", 1)[-1]
    return "unknown"


def resource_policy_names(disk):
    """Disk resourcePolicies is a list of full URLs; extract just the names."""
    policies = disk.get("resourcePolicies") or []
    return [p.rstrip("/").rsplit("/", 1)[-1] for p in policies]


def fetch_disks(gcloud_bin, project, timeout):
    return run_gcloud(gcloud_bin, ["compute", "disks", "list", f"--project={project}"], timeout)


def fetch_resource_policies(gcloud_bin, project, timeout):
    return run_gcloud(
        gcloud_bin, ["compute", "resource-policies", "list", f"--project={project}"], timeout
    )


def build_report(disks, policies, zone_filter):
    policy_by_name = {p.get("name"): p for p in policies}

    scheduled = []
    unscheduled = []
    policy_usage = defaultdict(list)

    for disk in disks:
        location = zone_or_region_of(disk)
        if zone_filter and zone_filter not in location:
            continue

        name = disk.get("name", "unknown")
        policy_names = resource_policy_names(disk)
        entry = {
            "name": name,
            "location": location,
            "size_gb": disk.get("sizeGb"),
            "snapshot_schedules": policy_names,
        }

        if policy_names:
            scheduled.append(entry)
            for pname in policy_names:
                policy_usage[pname].append(name)
        else:
            unscheduled.append(entry)

    schedules_summary = []
    for pname, policy in policy_by_name.items():
        schedules_summary.append(
            {
                "name": pname,
                "region": (policy.get("region") or "").rstrip("/").rsplit("/", 1)[-1] or None,
                "disks_using": policy_usage.get(pname, []),
            }
        )

    # Resource policies that exist but audit found no disks referencing them
    # in this run (e.g. filtered out by --zone, or genuinely unused).
    for pname in policy_usage:
        if pname not in policy_by_name:
            schedules_summary.append(
                {"name": pname, "region": None, "disks_using": policy_usage[pname]}
            )

    return {
        "scheduled_disks": scheduled,
        "unscheduled_disks": unscheduled,
        "snapshot_schedules": schedules_summary,
    }


def print_human_report(report, project, missing_only):
    print(f"GCP Snapshot Audit — project: {project}")
    print("=" * 60)

    if not missing_only:
        print(f"\nSnapshot schedules defined ({len(report['snapshot_schedules'])}):")
        if not report["snapshot_schedules"]:
            print("  (none found)")
        for sched in report["snapshot_schedules"]:
            region = sched["region"] or "n/a"
            count = len(sched["disks_using"])
            print(f"  - {sched['name']} (region: {region}) — used by {count} disk(s)")

        print(f"\nDisks WITH a snapshot schedule ({len(report['scheduled_disks'])}):")
        if not report["scheduled_disks"]:
            print("  (none found)")
        for disk in report["scheduled_disks"]:
            schedules = ", ".join(disk["snapshot_schedules"])
            print(f"  - {disk['name']} [{disk['location']}] -> {schedules}")

    print(f"\nDisks WITHOUT a snapshot schedule ({len(report['unscheduled_disks'])}):")
    if not report["unscheduled_disks"]:
        print("  (none — every disk has a schedule)")
    else:
        for disk in report["unscheduled_disks"]:
            size = disk.get("size_gb") or "?"
            print(f"  - {disk['name']} [{disk['location']}] ({size} GB)")


def main():
    args = parse_args()
    require_gcloud(args.gcloud_bin)

    project = resolve_project(args.project, args.gcloud_bin, args.timeout)

    disks = fetch_disks(args.gcloud_bin, project, args.timeout)
    policies = fetch_resource_policies(args.gcloud_bin, project, args.timeout)

    report = build_report(disks, policies, args.zone)

    if args.missing_only:
        report = {
            "scheduled_disks": [],
            "unscheduled_disks": report["unscheduled_disks"],
            "snapshot_schedules": [],
        }

    if args.json:
        print(json.dumps({"project": project, **report}, indent=2))
    else:
        print_human_report(report, project, args.missing_only)

    sys.exit(1 if report["unscheduled_disks"] else 0)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        eprint("\nInterrupted.")
        sys.exit(2)
