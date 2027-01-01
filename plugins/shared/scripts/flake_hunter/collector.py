"""Collect merged PRs and their Prow job history into an offline snapshot."""

import datetime
import json
import re
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPException
from pathlib import Path

from . import DEFAULT_DAYS, GCS_API, GCS_BASE, REPOSITORIES, SNAPSHOT_VERSION
from . import overrides

HISTORY_FILE = "history.json"
ARTIFACT_LIMIT = 16 * 1024 * 1024
METADATA_PATH = re.compile(r"([\w.-]+)/([0-9]+)/(finished\.json|prowjob\.json)")
SHA = re.compile(r"[a-fA-F0-9]{40}")


class CollectionError(Exception):
    """A read or parse error from an upstream data source."""

    def __init__(self, op, target, message):
        super().__init__(message)
        self.op = op
        self.target = target

    def as_dict(self):
        return {"op": self.op, "target": self.target, "error": str(self)}


class GcsClient:
    """Read public Prow job metadata and artifacts."""

    def _json(self, url, op, target):
        return self._read(url, op, target, json.load)

    def _read(self, url, op, target, decode):
        for attempt in range(3):
            try:
                with urllib.request.urlopen(url, timeout=30) as response:
                    return decode(response)
            except urllib.error.HTTPError as exc:
                message = f"HTTP {exc.code}"
                if exc.code < 500 and exc.code != 429:
                    break
            except (OSError, HTTPException, ValueError) as exc:
                message = str(exc)
            if attempt < 2:
                time.sleep(2 ** (attempt + 1))
        raise CollectionError(op, target, message)

    def metadata_paths(self, prefix):
        yield from self.object_paths(prefix, f"{prefix}*/*/{{finished.json,prowjob.json}}")

    def object_paths(self, prefix, match_glob):
        params = {
            "prefix": prefix,
            "matchGlob": match_glob,
            "fields": "kind,items(name),nextPageToken",
        }
        while True:
            url = f"{GCS_API}?{urllib.parse.urlencode(params)}"
            page = self._json(url, "list_history", prefix)
            try:
                if page["kind"] != "storage#objects":
                    raise ValueError("expected a GCS object listing")
                names = [item["name"] for item in page.get("items", [])]
                if not all(isinstance(name, str) for name in names):
                    raise ValueError("invalid object name")
            except (KeyError, TypeError, ValueError) as exc:
                raise CollectionError("list_history", prefix, str(exc)) from exc
            yield from names
            if not page.get("nextPageToken"):
                return
            params["pageToken"] = page["nextPageToken"]

    def fetch(self, path):
        return self._json(f"{GCS_BASE}/{urllib.parse.quote(path, safe='/')}",
                          "fetch_metadata", path)

    def artifact(self, path, limit=ARTIFACT_LIMIT):
        def read(response):
            data = response.read(limit + 1)
            if len(data) > limit:
                raise CollectionError("fetch_artifact", path, f"artifact exceeds {limit} bytes")
            return data

        try:
            return self._read(f"{GCS_BASE}/{urllib.parse.quote(path, safe='/')}",
                              "fetch_artifact", path, read)
        except CollectionError as exc:
            if str(exc) == "HTTP 404":
                return None
            raise


def window_bounds(cutoff, days=DEFAULT_DAYS):
    end = datetime.datetime.fromisoformat(cutoff.replace("Z", "+00:00"))
    start = end - datetime.timedelta(days=days)
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    return start.strftime(fmt), end.strftime(fmt)


def discover_prs(repo, window_start, window_end, runner=subprocess.run):
    """Only merged PRs, across all branches, paginated by last update."""
    selected = {}
    page = 1
    while True:
        try:
            proc = runner(["gh", "api", "--method", "GET", f"repos/{repo}/pulls",
                           "-f", "state=closed", "-f", "sort=updated", "-f", "direction=desc",
                           "-F", "per_page=100", "-F", f"page={page}"],
                          capture_output=True, text=True, timeout=60)
            if proc.returncode:
                raise ValueError(proc.stderr.strip() or "gh api failed")
            rows = json.loads(proc.stdout)
            if not isinstance(rows, list):
                raise ValueError("expected a PR list")
            for pr in rows:
                if not isinstance(pr, dict) or not isinstance(pr.get("updated_at"), str):
                    raise ValueError("missing PR update timestamp")
                merged_at = pr.get("merged_at")
                if merged_at is not None and not isinstance(merged_at, str):
                    raise ValueError("invalid PR merge timestamp")
                if merged_at and window_start <= merged_at < window_end:
                    selected[pr["number"]] = {"number": pr["number"], "merged_at": merged_at}
                    head = pr.get("head")
                    sha = head.get("sha") if isinstance(head, dict) else None
                    if isinstance(sha, str) and SHA.fullmatch(sha):
                        selected[pr["number"]]["head_commit"] = sha.lower()
            # Merging updates a PR, including PRs that were opened long ago.
            if len(rows) < 100 or rows[-1]["updated_at"] < window_start:
                return [selected[number] for number in sorted(selected)]
        except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError) as exc:
            raise CollectionError("discover_prs", repo, str(exc)) from exc
        page += 1


def _list_attempts(client, repo, pr):
    """Index only top-level run metadata; ignore step-level finished.json."""
    prefix = f"pr-logs/pull/{repo.replace('/', '_')}/{pr}/"
    jobs = {}
    errors = []
    try:
        for path in client.metadata_paths(prefix):
            if not path.startswith(prefix):
                continue
            match = METADATA_PATH.fullmatch(path[len(prefix):])
            if match and match[1] not in {".", ".."}:
                job, build_id, filename = match.groups()
                jobs.setdefault((job, build_id), {})[filename] = path
    except CollectionError as exc:
        # Earlier listing pages may still contain usable evidence.
        errors.append(exc.as_dict())
    return [(pr, job, build_id, files) for (job, build_id), files in sorted(jobs.items())], errors


def _tested_commit(metadata, repo, pr, job):
    spec = metadata.get("spec") if isinstance(metadata, dict) else None
    if not isinstance(spec, dict):
        return None
    for field, expected in (("type", "presubmit"), ("job", job)):
        if spec.get(field) and spec[field] != expected:
            raise ValueError(f"Prow job {field} conflicts with the presubmit artifact path")
    refs = spec.get("refs")
    if not isinstance(refs, dict):
        return None
    org, name = repo.split("/", 1)
    for field, expected in (("org", org), ("repo", name)):
        if refs.get(field) and refs[field] != expected:
            raise ValueError(f"Prow refs {field} conflicts with the presubmit artifact path")
    pulls = refs.get("pulls")
    if not isinstance(pulls, list):
        return None
    numbers = {p["number"] for p in pulls if isinstance(p, dict) and type(p.get("number")) is int}
    if numbers and pr not in numbers:
        raise ValueError("Prow refs do not include the PR in the presubmit artifact path")
    shas = [pull.get("sha") for pull in pulls if isinstance(pull, dict) and pull.get("number") == pr]
    if len(shas) == 1 and isinstance(shas[0], str) and SHA.fullmatch(shas[0]):
        return shas[0].lower()
    return None


def _fetch_attempt(client, repo, target):
    pr, job, build_id, files = target
    attempt = {"pr": pr, "job": job, "build_id": build_id, "result": "UNFINISHED"}
    try:
        if "finished.json" not in files:
            path = files.get("prowjob.json")
            if not path:
                return attempt, None
            metadata = client.fetch(path)
            status = metadata.get("status") if isinstance(metadata, dict) else None
            state = status.get("state") if isinstance(status, dict) else None
            if state in ("aborted", "success", "error"):
                attempt["result"] = state.upper()
            elif state == "failure":
                raise CollectionError("read_result", path, "Prow reports failure but finished.json is missing")
            elif state not in ("pending", "triggered", "scheduling"):
                raise CollectionError("read_result", path, "missing or unrecognized Prow state")
            return attempt, None

        path = files["finished.json"]
        metadata = client.fetch(path)
        result = metadata.get("result") if isinstance(metadata, dict) else None
        # Some Crier results use lower-case Prow job states.
        if isinstance(result, str):
            result = result.upper()
        if result not in ("SUCCESS", "FAILURE", "ABORTED", "ERROR"):
            raise CollectionError("read_result", path, "missing or unrecognized result")
        if result != "FAILURE":
            attempt["result"] = result
            return attempt, None
        attempt["result"] = result
        return _attribute_attempt(client, repo, attempt, target)
    except CollectionError as exc:
        attempt["result"] = "UNKNOWN"
        return attempt, exc.as_dict()


def _attribute_attempt(client, repo, attempt, target):
    pr, job, build_id, files = target
    prefix = f"pr-logs/pull/{repo.replace('/', '_')}/{pr}/{job}/{build_id}"
    path = files.get("prowjob.json", f"{prefix}/prowjob.json")
    attempt = {**attempt, "commit": None}
    try:
        prowjob = client.fetch(path)
    except CollectionError as exc:
        # The finished result is authoritative even if commit metadata is missing.
        return attempt, exc.as_dict()
    try:
        attempt["commit"] = _tested_commit(prowjob, repo, pr, job)
    except ValueError as exc:
        return None, CollectionError("read_commit", path, str(exc)).as_dict()
    if attempt["commit"]:
        spec = prowjob["spec"]
        sha = spec["refs"].get("base_sha")
        if isinstance(sha, str) and SHA.fullmatch(sha):
            attempt["base_commit"] = sha.lower()
        context = spec.get("context")
        status = prowjob.get("status")
        if (attempt["result"] == "FAILURE" and isinstance(context, str) and context
                and isinstance(status, dict) and overrides.timestamp(status.get("completionTime"))):
            attempt.update(context=context, completed_at=status["completionTime"])
        if (attempt["result"] == "SUCCESS" and isinstance(status, dict)
                and overrides.APPLIED.match(str(status.get("description", "")))):
            # Prow can create a synthetic green job for /override. It did not
            # execute the tests and cannot supply passing comparison evidence.
            attempt["result"] = "OVERRIDDEN"
    return attempt, None


def collect(component, workdir, cutoff, days=DEFAULT_DAYS, concurrency=8,
            client=None, gh_runner=subprocess.run, progress=None):
    """Save enough metadata to replay the historical scan without network access."""
    repo = REPOSITORIES[component]
    start, end = window_bounds(cutoff, days)
    snapshot_dir = Path(workdir) / "snapshot"
    try:
        snapshot_dir.mkdir(parents=True)
    except FileExistsError as exc:
        raise FileExistsError(
            f"snapshot already exists: {snapshot_dir}; use a fresh --workdir") from exc
    client = client or GcsClient()
    note = progress or (lambda message: None)
    errors, targets, attempts = [], [], []
    override_evidence = []
    note(f"Finding merged PRs in {repo} ({start} to {end})")
    try:
        prs = discover_prs(repo, start, end, gh_runner)
    except CollectionError as exc:
        prs = []
        errors.append(exc.as_dict())
    note(f"Found {len(prs)} merged PRs; listing Prow presubmit history")
    with ThreadPoolExecutor(concurrency) as pool:
        for runs, listing_errors in pool.map(
                lambda pr: _list_attempts(client, repo, pr["number"]), prs):
            targets.extend(runs)
            errors.extend(listing_errors)
        note(f"Found {len(targets)} Prow attempts; reading results and failed-run commits")
        for attempt, error in pool.map(lambda target: _fetch_attempt(client, repo, target), targets):
            if attempt is not None:
                attempts.append(attempt)
            if error:
                errors.append(error)
        failing_jobs = {(a["pr"], a["job"]) for a in attempts if a["result"] == "FAILURE"}
        successful = {(a["pr"], a["job"], a["build_id"]): a for a in attempts
                      if a["result"] == "SUCCESS" and (a["pr"], a["job"]) in failing_jobs}
        if successful:
            note(f"Reading commits for {len(successful)} successful comparison runs")
        comparisons = (target for target in targets if target[:3] in successful)
        for attempt, error in pool.map(
                lambda target: _attribute_attempt(client, repo, successful[target[:3]], target), comparisons):
            if attempt is not None:
                successful[(attempt["pr"], attempt["job"], attempt["build_id"])].update(attempt)
            if error:
                errors.append(error)
        revisions = defaultdict(lambda: defaultdict(list))
        merged = {pr["number"]: overrides.timestamp(pr["merged_at"]) for pr in prs}
        for attempt in attempts:
            if (attempt["result"] == "FAILURE" and attempt.get("commit") and attempt.get("completed_at")
                    and merged[attempt["pr"]] and overrides.timestamp(attempt["completed_at"]) <= merged[attempt["pr"]]):
                revisions[attempt["commit"]][attempt["pr"]].append(attempt)
        if revisions:
            note(f"Checking Prow override statuses on {len(revisions)} failed revisions")

        def fetch_overrides(sha):
            try:
                statuses = overrides.read_statuses(repo, sha, gh_runner)
            except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
                return [], CollectionError("read_overrides", sha, str(exc)).as_dict()
            return [event for pr, runs in sorted(revisions[sha].items())
                    for event in overrides.match(repo, statuses, runs, merged[pr])], None

        for events, error in pool.map(fetch_overrides, sorted(revisions)):
            override_evidence.extend(events)
            if error:
                errors.append(error)
    snapshot = {
        "snapshot_version": SNAPSHOT_VERSION,
        "component": component,
        "repo": repo,
        "window": {"start": start, "end": end, "days": days},
        "prs": prs,
        "attempts": attempts,
        "overrides": override_evidence,
        "errors": sorted(errors, key=lambda e: (e["op"], e["target"], e["error"])),
    }
    (snapshot_dir / HISTORY_FILE).write_text(
        json.dumps(snapshot, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    note(f"Saved snapshot ({len(errors)} collection errors)")
    return snapshot_dir


def load_snapshot(directory):
    path = Path(directory) / HISTORY_FILE
    if not path.is_file():
        raise ValueError(f"{directory} has no {HISTORY_FILE}; run a fresh scan")
    snapshot = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(snapshot, dict) or snapshot.get("snapshot_version") != SNAPSHOT_VERSION:
        raise ValueError(f"unsupported history snapshot: {path}; run a fresh scan")
    return snapshot
