#!/usr/bin/env python3
"""CI Flake Hunter: deterministic presubmit flake detection, without AI.

Scans merged pull requests of openshift/microshift and openshift/lvm-operator
(every target branch and author) whose merge falls in a rolling UTC window.
Every failed presubmit run on those PRs is investigated and its individual
test and CI failures are reported. A failure is evidence, not a confirmed
flake. Candidates need an explicit pass/fail pair or a failure followed by a
Prow override on the same revision. Repeated failures are counted separately.

Usage:

    flake-hunter.py --component microshift [--days N] [--cutoff TS] \
        --workdir DIR [--jobs N]
    flake-hunter.py --replay SNAPSHOT_DIR [--output FILE]
    flake-hunter.py --replay-deep-dive SNAPSHOT_DIR [--output FILE]

Scan mode saves job history under <workdir>/snapshot and writes flakes.json
and summary.txt. It then investigates every failed presubmit run and writes
deep-dive.json and an artifact snapshot under <workdir>/deep-dive.
Replay modes operate offline. Exit status is 0 even when findings or data are missing;
only usage or I/O errors exit non-zero, so callers can treat the scan as
non-blocking evidence gathering.

Requires gh (authenticated) for PR discovery; Prow metadata comes from the
public results bucket without credentials.
"""

import argparse
import datetime
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from flake_hunter import analyze as analyze_module
from flake_hunter import collector, deep_dive, report


def parse_cutoff(value):
    """Normalize a cutoff to 'YYYY-MM-DDTHH:MM:SSZ' (UTC)."""
    text = value.strip()
    if text == "now":
        return datetime.datetime.now(datetime.timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ")
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        if "Z" in text:
            raise ValueError("UTC designator must be terminal")
        parsed = datetime.datetime.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"cutoff must be an ISO 8601 date or timestamp: {value!r}") from None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    return parsed.astimezone(datetime.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def parse_args(argv):
    parser = argparse.ArgumentParser(
        description="Deterministic CI flake hunter for MicroShift and LVMS.")
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument(
        "--component", choices=sorted(collector.REPOSITORIES),
        help="scan recently merged PRs and investigate every failed presubmit run")
    modes.add_argument("--replay", metavar="SNAPSHOT_DIR", type=Path,
                       help="analyze an existing snapshot directory")
    modes.add_argument("--replay-deep-dive", metavar="SNAPSHOT_DIR", type=Path,
                       help="analyze a saved deep-dive artifact snapshot offline")
    parser.add_argument("--days", type=positive_integer, default=collector.DEFAULT_DAYS,
                        help="rolling merge window in days (default: 7)")
    parser.add_argument("--cutoff", type=parse_cutoff, default="now",
                        help="UTC window end: ISO 8601 or 'now' (default: now)")
    parser.add_argument("--workdir", type=Path,
                        help="scan and deep-dive output directory (default: ./flake-hunter)")
    parser.add_argument("--jobs", type=positive_integer, default=8,
                        help="parallel collection requests (default: 8)")
    parser.add_argument("--output", type=Path,
                        help="override the scan report path (or the report path in replay modes)")
    return parser.parse_args(argv)


def positive_integer(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return number


def progress(message):
    print(f"Flake Hunter: {message}", file=sys.stderr, flush=True)


def write_deep_dive(snapshot, output):
    progress("Extracting test and CI step failures")
    result = deep_dive.analyze(snapshot)
    progress(f"Writing report ({len(result['findings'])} aggregated findings, "
             f"{len(result['candidate_findings'])} flake candidates)")
    deep_dive.write_output(output, result, snapshot)
    print(f"Deep dive: {output}")
    print(f"Artifact snapshot: {snapshot}")


def main(argv=None):
    args = parse_args(argv)
    try:
        if args.replay_deep_dive:
            snapshot = args.replay_deep_dive
            output = args.output or snapshot.parent / "deep-dive-replay.json"
            deep_dive.check_output(output, snapshot)
            progress(f"Loading saved artifacts from {snapshot}")
            write_deep_dive(snapshot, output)
            return 0
        if args.replay:
            progress(f"Loading saved snapshot from {args.replay}")
            snapshot_dir = output_dir = args.replay
        else:
            output_dir = args.workdir or Path("flake-hunter")
            artifact_snapshot = output_dir / "deep-dive"
            deep_output = output_dir / "deep-dive.json"
            scan_output = args.output or output_dir / "flakes.json"
            for path in (scan_output, scan_output.with_name("summary.txt")):
                deep_dive.check_output(deep_output, artifact_snapshot, source=path)
                if path.resolve().is_relative_to(artifact_snapshot.resolve()):
                    raise ValueError("scan output must not be inside the deep-dive snapshot")
            if artifact_snapshot.exists() or artifact_snapshot.is_symlink():
                raise FileExistsError(f"deep-dive snapshot already exists: {artifact_snapshot}; use a fresh --workdir")
            snapshot_dir = collector.collect(
                args.component, output_dir, args.cutoff, days=args.days,
                concurrency=args.jobs, progress=progress)
        snapshot = collector.load_snapshot(snapshot_dir)
        progress(f"Analyzing {len(snapshot['attempts'])} saved presubmit attempts")
        report_data = analyze_module.analyze(snapshot)
        progress(f"Writing report ({report_data['statistics']['failed_runs']} failed runs, "
                 f"{report_data['statistics']['repeated_jobs']} repeated jobs)")
        flakes_path, summary_path = report.write_outputs(
            output_dir, report_data, args.output, snapshot_path=snapshot_dir / collector.HISTORY_FILE)
        print(f"Report: {flakes_path}")
        print(f"Summary: {summary_path}")
        if not args.replay:
            deep_dive.collect(report_data, artifact_snapshot, jobs=args.jobs, progress=progress)
            write_deep_dive(artifact_snapshot, deep_output)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    return 0


if __name__ == "__main__":
    sys.exit(main())
