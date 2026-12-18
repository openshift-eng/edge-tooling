"""Jira Cloud REST API client for MicroShift CVE discovery.

Authenticates via JIRA_API_TOKEN + JIRA_USERNAME env vars (PAT).
Degrades gracefully if credentials are not set.
"""

import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor

import requests

logger = logging.getLogger(__name__)

_JIRA_BASE = "https://redhat.atlassian.net"
_JIRA_API = f"{_JIRA_BASE}/rest/api/3"

_CVE_LABEL_RE = re.compile(r"^CVE-\d{4}-\d+$")
_PSCOMP_MICROSHIFT_RE = re.compile(r"pscomponent:.*microshift", re.IGNORECASE)

# Statuses meaning the fix landed and was validated. Bugs are discovered from
# commit messages in the release range, so provenance already proves a fix
# exists; status only confirms it has been checked.
_FIX_VALIDATED_STATUSES = {"Verified", "Closed", "Release Pending"}

# Resolutions meaning the ticket closed without shipping a fix.
_NON_FIX_RESOLUTIONS = {
    "Won't Do", "Won't Fix", "Cannot Reproduce", "Not a Bug",
    "Duplicate", "Obsolete", "Incomplete",
}


def _get_auth():
    """Return (email, token) tuple or None if not configured."""
    token = os.environ.get("JIRA_API_TOKEN", "").strip()
    user = os.environ.get("JIRA_USERNAME", "").strip()
    if not token or not user:
        return None
    return (user, token)


def _jira_search(jql, fields="summary,status,resolution,labels", max_results=50,
                 max_pages=20):
    """Run a JQL search against Jira Cloud, following pagination.

    Uses the cursor-based ``/search/jql`` endpoint: pages are fetched
    until ``isLast`` is true, so the result set is always complete. A
    failing later page, an incomplete pagination response (``isLast``
    false without a ``nextPageToken``), or exceeding ``max_pages``
    returns None — partial results are never reported as complete.

    Args:
        jql: JQL query string.
        fields: Comma-separated Jira fields to request.
        max_results: Page size.
        max_pages: Safety cap on the number of pages fetched.

    Returns:
        list[dict] of issues, or None on failure.
    """
    auth = _get_auth()
    if auth is None:
        return None

    issues = []
    token = None
    for page in range(max_pages):
        body = {
            "jql": jql,
            "fields": fields.split(","),
            "maxResults": max_results,
        }
        if token:
            body["nextPageToken"] = token
        try:
            resp = requests.post(
                f"{_JIRA_API}/search/jql",
                json=body,
                auth=auth,
                headers={"Content-Type": "application/json"},
                timeout=30,
            )
            if resp.status_code == 401:
                logger.warning("Jira auth failed (HTTP 401) — check JIRA_API_TOKEN")
                return None
            resp.raise_for_status()
            data = resp.json()
        except requests.RequestException as exc:
            logger.warning("Jira search failed (page %d): %s", page + 1, exc)
            return None
        except ValueError as exc:
            logger.warning("Jira search returned non-JSON (page %d): %s",
                           page + 1, exc)
            return None

        # A malformed page (not an object, or no issues list) must not
        # be treated as a complete result: an explicit empty list is a
        # valid final page, a missing field is a failure.
        if not isinstance(data, dict) or not isinstance(data.get("issues"), list):
            logger.warning("Jira search returned a malformed page %d; "
                           "treating as a failure", page + 1)
            return None

        issues.extend(data["issues"])

        if data.get("isLast") is True:
            return issues
        token = data.get("nextPageToken")
        if not token:
            logger.warning(
                "Jira search pagination incomplete: no nextPageToken after "
                "page %d (%d issues fetched); treating as a failure",
                page + 1, len(issues))
            return None

    logger.warning(
        "Jira search exceeded %d pages (%d issues fetched); treating as a "
        "failure rather than returning partial results",
        max_pages, len(issues))
    return None


def search_jql(jql, fields="summary,status,resolution,labels", max_results=50):
    """Run an arbitrary JQL search against Jira Cloud.

    Public wrapper around _jira_search for callers outside CVE discovery,
    e.g. the z-stream executor's tracking-ticket discovery.

    Args:
        jql: JQL query string.
        fields: Comma-separated Jira fields to request.
        max_results: Page size; all pages are fetched, so the returned
            result set is complete (or the call fails).

    Returns:
        list[dict] of issues, or None on failure / missing credentials.
    """
    return _jira_search(jql, fields=fields, max_results=max_results)


def _text_to_adf(text):
    """Wrap plain text as an Atlassian Document Format body (API v3)."""
    return {
        "type": "doc",
        "version": 1,
        "content": [
            {"type": "paragraph", "content": [{"type": "text", "text": line}]}
            for line in text.split("\n")
        ],
    }


def _adf_to_text(node):
    """Extract plain text from an Atlassian Document Format node."""
    if not isinstance(node, dict):
        return ""
    if node.get("type") == "text":
        return node.get("text") or ""
    return "".join(_adf_to_text(child)
                   for child in node.get("content") or [])


def get_issue_comments(issue_key, max_results=100, max_pages=20):
    """Fetch all of an issue's comments as plain-text bodies.

    Comment bodies arrive in Atlassian Document Format on API v3; they
    are flattened to text for marker matching. Bodies that are already
    plain strings (older/other endpoints) pass through unchanged.

    Every page is fetched: callers use the result to decide whether a
    durable marker comment already exists, and a truncated list would
    read as "no marker" on a busy ticket — re-posting the comment and
    repeating the action it records. A fetch that cannot be completed
    returns None (the caller's retry signal), never a partial list.

    Args:
        issue_key: e.g. "USHIFT-7661".
        max_results: Page size.
        max_pages: Safety cap on the number of pages fetched.

    Returns:
        list[dict] with author/body/created keys (oldest first), or
        None on failure / incomplete pagination.
    """
    auth = _get_auth()
    if auth is None:
        return None

    comments = []
    start_at = 0
    for _ in range(max_pages):
        try:
            resp = requests.get(
                f"{_JIRA_API}/issue/{issue_key}/comment",
                params={"maxResults": max_results, "startAt": start_at},
                auth=auth, timeout=30,
            )
            if resp.status_code == 404:
                logger.warning("Jira issue %s not found", issue_key)
                return None
            resp.raise_for_status()
            data = resp.json()
        except requests.RequestException as exc:
            logger.warning("Jira comment fetch failed for %s: %s",
                           issue_key, exc)
            return None
        except ValueError:
            logger.warning("Jira comment fetch returned non-JSON for %s",
                           issue_key)
            return None

        raw = data.get("comments") if isinstance(data, dict) else None
        if not isinstance(raw, list):
            return None
        for comment in raw:
            if not isinstance(comment, dict):
                continue
            body = comment.get("body")
            text = body if isinstance(body, str) else _adf_to_text(body)
            comments.append({
                "author": (comment.get("author") or {}).get("displayName", ""),
                "body": text,
                "created": comment.get("created", ""),
            })

        total = data.get("total")
        start_at += len(raw)
        # Complete when the page was empty, when it was short of a full
        # page, or when the reported total is reached. Without one of
        # those signals another page may exist, so keep going rather
        # than returning a list that only looks complete.
        if not raw or len(raw) < max_results:
            return comments
        if isinstance(total, int) and start_at >= total:
            return comments

    logger.warning("Jira comment fetch for %s exceeded %d pages; treating "
                   "as a failure rather than returning partial comments",
                   issue_key, max_pages)
    return None


def add_comment(issue_key, text):
    """Post a plain-text comment on an issue (API v3 ADF body).

    Returns:
        bool: True when posted.
    """
    auth = _get_auth()
    if auth is None:
        return False
    try:
        resp = requests.post(
            f"{_JIRA_API}/issue/{issue_key}/comment",
            json={"body": _text_to_adf(text)},
            auth=auth,
            headers={"Content-Type": "application/json"},
            timeout=30,
        )
        if resp.status_code == 404:
            logger.warning("Jira issue %s not found", issue_key)
            return False
        if resp.status_code >= 400:
            # Jira's error body says exactly what was rejected; never
            # discard it — a bare status code turned a diagnosable
            # failure into a blind "400 Bad Request".
            logger.warning("Jira comment post failed for %s: HTTP %d: %s",
                           issue_key, resp.status_code,
                           _jira_error_summary(resp))
            return False
        resp.raise_for_status()
        return True
    except requests.RequestException as exc:
        logger.warning("Jira comment post failed for %s: %s",
                       issue_key, exc)
        return False


def _jira_error_summary(resp):
    """Jira's errorMessages (or a truncated body) from a failed response."""
    try:
        data = resp.json()
    except ValueError:
        data = None
    # Only an object carries errorMessages; a list or scalar body must
    # fall back to the text, never raise — add_comment's caller relies
    # on a False return (e.g. to deliver the deadline handover anyway).
    if isinstance(data, dict):
        messages = [str(m) for m in data.get("errorMessages") or []]
        if messages:
            return "; ".join(messages)[:500]
    return (resp.text or "").strip()[:500]


def enrich_ocpbugs(keys):
    """Fetch Jira details for OCPBUGS keys and return enrichment data.

    Args:
        keys: list of OCPBUGS key strings, e.g., ["OCPBUGS-12345"].

    Returns:
        dict mapping key to fields dict, or None if Jira unavailable.
    """
    if not keys:
        return {}
    if _get_auth() is None:
        return None

    jql = f'key in ({",".join(keys)})'
    issues = _jira_search(
        jql, fields="summary,status,resolution,labels,issuetype,priority"
    )
    if issues is None:
        return None

    result = {}
    for issue in issues:
        key = issue.get("key", "")
        fields = issue.get("fields", {})
        labels = [lbl for lbl in fields.get("labels", [])
                  if isinstance(lbl, str)]

        status = fields.get("status", {}).get("name", "")
        resolution = (fields.get("resolution") or {}).get("name", "")
        is_cve = (
            (fields.get("issuetype") or {}).get("name") == "Vulnerability"
            or any(_CVE_LABEL_RE.match(label) for label in labels)
        )

        # An explicit label always wins. Absent one, fall back to status:
        # the release-required/release-not-required convention is not widely
        # practised, so label-only gating left every version in needs_review.
        if "release-required" in labels:
            release_action, release_action_source = "release_required", "label"
        elif "release-not-required" in labels:
            release_action, release_action_source = "release_not_required", "label"
        elif is_cve and status == "Verified" and not resolution:
            release_action, release_action_source = "needs_review", "status"
        elif (status in _FIX_VALIDATED_STATUSES
                and resolution not in _NON_FIX_RESOLUTIONS):
            release_action, release_action_source = "release_required", "status"
        else:
            release_action, release_action_source = "needs_review", "status"

        result[key] = {
            "summary": fields.get("summary", ""),
            "status": status,
            "resolution": resolution,
            "labels": labels,
            "release_action": release_action,
            "release_action_source": release_action_source,
        }
    return result


def search_cve_tickets(cve_ids, minor=None):
    """Search Jira for OCPBUGS tickets matching CVE IDs.

    Args:
        cve_ids: list of CVE ID strings, e.g., ["CVE-2026-34986"].
        minor: minor version to filter by, e.g., "4.22". If set,
            only returns tickets whose summary contains the matching
            openshift version bracket (e.g., "[openshift-4.22]").

    Returns:
        dict mapping CVE ID to Jira ticket info, or None if unavailable.
        Each value contains key, resolution, status, and labels
        or None if no ticket found for that CVE.
    """
    if not cve_ids:
        return {}
    if _get_auth() is None:
        return None

    version_filter = ""
    if minor:
        version_filter = f' AND summary ~ "openshift-{minor}"'

    result = {}

    def _search_one(cve_id):
        jql = (f'summary ~ "{cve_id}" AND project = OCPBUGS'
               f'{version_filter}')
        issues = _jira_search(jql, fields="summary,status,resolution,labels",
                              max_results=10)
        return cve_id, issues

    with ThreadPoolExecutor(max_workers=4) as executor:
        futures = {executor.submit(_search_one, cve): cve
                   for cve in cve_ids}
        for future in futures:
            cve_id, issues = future.result()
            if issues is None:
                result[cve_id] = {"error": "Jira search failed"}
                continue
            if not issues:
                result[cve_id] = None
                continue
            # Only match tickets for MicroShift components
            match = None
            for issue in issues:
                fields_i = issue.get("fields", {})
                labels = fields_i.get("labels", [])
                summary = fields_i.get("summary", "")
                if (any(_PSCOMP_MICROSHIFT_RE.match(lbl) for lbl in labels)
                        and cve_id in summary):
                    match = issue
                    break
            if match is None:
                result[cve_id] = None
                continue
            fields = match.get("fields", {})
            result[cve_id] = {
                "key": match.get("key", ""),
                "resolution": (fields.get("resolution") or {}).get("name", ""),
                "status": fields.get("status", {}).get("name", ""),
                "labels": fields.get("labels", []),
            }
    return result


def find_microshift_component_cves(minor, resolved_after=None):
    """Find unshipped CVE bugs targeting MicroShift components for a minor version.

    Searches for Vulnerability issues with SecurityTracking label whose
    labels contain any pscomponent with "microshift" in the name (matched
    client-side). Returns unshipped fixes and trackers needing review.
    Verified CVEs with an empty resolution need review unless an explicit
    release label supplies the decision.

    Args:
        minor: Minor version string, e.g., "4.21".
        resolved_after: ISO date string (YYYY-MM-DD). If set, only include
            bugs resolved after this date (excludes bugs shipped in prior
            MicroShift releases).

    Returns:
        list[dict]: Bug entries compatible with ocpbugs format, or None on failure.
    """
    auth = _get_auth()
    if auth is None:
        logger.info("Jira credentials not set — skipping component CVE discovery")
        return None

    date_filter = ""
    if resolved_after:
        date_filter = (f' AND (resolutiondate >= "{resolved_after}"'
                       f' OR status = Verified)')

    jql = (
        f'project = OCPBUGS AND issuetype = Vulnerability'
        f' AND labels = SecurityTracking'
        f' AND text ~ "microshift"'
        f' AND versions = "{minor}"'
        f'{date_filter}'
        f' ORDER BY created DESC'
    )
    logger.info("Searching Jira for %s MicroShift component CVEs...", minor)
    issues = _jira_search(jql)
    if issues is None:
        return None

    all_bugs = []
    seen_keys = set()

    for issue in issues:
        key = issue.get("key", "")
        if key in seen_keys:
            continue
        seen_keys.add(key)

        fields = issue.get("fields", {})
        status_obj = fields.get("status", {})
        status = status_obj.get("name", "")
        resolution_obj = fields.get("resolution") or {}
        resolution = resolution_obj.get("name", "")
        labels = fields.get("labels", [])

        # Verify at least one pscomponent label contains "microshift"
        if not any(_PSCOMP_MICROSHIFT_RE.match(lbl) for lbl in labels):
            continue

        if resolution in ("Not a Bug", "Duplicate", "Won't Do", "Done-Errata"):
            continue

        cve_id = ""
        for label in labels:
            if _CVE_LABEL_RE.match(label):
                cve_id = label
                break

        if not cve_id:
            continue

        # Cross-check: CVE ID from label must appear in summary.
        # Guards against Jira search index returning stale/wrong fields.
        summary = fields.get("summary", "")
        if cve_id not in summary:
            logger.warning("Bug %s: CVE label %s not in summary, skipping: %s",
                           key, cve_id, summary[:80])
            continue

        # An explicit label always wins, mirroring enrich_ocpbugs.
        if "release-required" in labels:
            release_action, release_action_source = "release_required", "label"
        elif "release-not-required" in labels:
            release_action, release_action_source = "release_not_required", "label"
        elif status == "Verified" and not resolution:
            release_action, release_action_source = "needs_review", "status"
        elif ((status == "Verified" or resolution == "Done")
                and resolution not in _NON_FIX_RESOLUTIONS):
            release_action, release_action_source = "release_required", "status"
        elif status in ("New", "Backlog", "In Progress", "ON_QA"):
            continue
        else:
            release_action, release_action_source = "needs_review", "status"

        all_bugs.append({
            "key": key,
            "summary": fields.get("summary", ""),
            "status": status,
            "resolution": resolution,
            "source": "component-cve",
            "cve_id": cve_id,
            "release_note": "",
            "release_note_type": "",
            "release_note_status": "",
            "labels": labels,
            "release_action": release_action,
            "release_action_source": release_action_source,
        })

    return all_bugs
