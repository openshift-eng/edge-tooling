#!/usr/bin/env python3
"""The weekly health report from fetched pages: the script chai-bot runs in its code sandbox.

chai-bot (the coordinator) fetches; this script decides what to fetch and builds the
report. They take turns, one *round* at a time:

1. ``step(state_dir, inputs=...)`` (no results yet) starts a run and returns the first
   round: ``{"status": "fetch", "round": 1, "requests": [{"id", "tool", "args"}, ...],
   "loads": [...]}``.
2. The coordinator makes exactly those tool calls, **one at a time, in the listed order**,
   then calls ``compact(notes=..., match=<every tool of the round>, min_size=1)``. That
   stores the raw results as one object ``{"T1": {"tool", "result"}, "T2": ...}`` in call
   order, so nothing is retyped. ``query_jira`` pages are not packed: each call's
   ``result_id`` is passed as ``pages``, in call order (CHAI-1450). ``loads`` are stored values (the ``[buffer:...]`` handle
   of a field value ``query_jira`` shortened): the sandbox loads them itself with
   ``load_result_ids``, with no tool call.
3. ``step(state_dir, compact_obj, loaded={handle: value})`` (the object and the values
   loaded with ``load_result_ids``) files each result under its request, then returns the
   next round, or
   ``{"status": "report", "text": ..., "html": ...}`` (the report with the scheduler's thread markers, and
   the HTML report for its thread),
   or ``{"status": "incomplete", "text": "Weekly health report not posted: ..."}``. The
   sprint-end check-in (``mode="checkin"``) returns ``{"status": "checkin", "text": ...,
   "html": ..., "empty": ...}`` in the same way (:class:`CheckinEngine`).

Every round replays the report from the start with the answers received so far
(:class:`Engine`): a request whose answer is missing is asked for, and the run stops at
the end of that round. So the order and the content of the requests come from code, the
same on every run, and the coordinator follows a short loop.

Answers are kept as files under ``state_dir`` (the sandbox session directory: ``/tmp`` is
not writable there). Standard library only. The ``transform-*.py``, ``compute-velocity.py``
and ``run-checks.py`` scripts run in-process (``runpy``), not as subprocesses.
"""

import contextlib
import datetime as dt
import io
import json
import os
import re
import runpy
import shutil
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import chai_jira_adapter as ad  # noqa: E402

BIN = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = "state.json"

# Tools the coordinator calls for this script; the compact ``match`` names them all.
TOOLS = ("query_jira", "get_jira_issue", "list_jira_board_sprints", "list_product_pages_entities",
         "browse_product_pages_schedule", "github_file_content", "resolve_identity",
         "get_jira_create_meta", "github_pr_checks", "priv_jira_update_issue", "comment_on_jira_issue",
         "add_free_jira_labels")
# The only Jira writes, made by the bug triage task (decision 0026) and never by the weekly report
# or the check-in. A round with one is a "write" round, never asked for again.
# The persona's update tool is the privileged priv_jira_update_issue (update_jira_issue is registered
# only when privileged tools cannot be built).
JIRA_WRITES = ("priv_jira_update_issue", "comment_on_jira_issue", "add_free_jira_labels")
# query_jira stores every listing and answers with its result_id (CHAI-1450): compact leaves
# such a result in its own buffer, so pages are passed by result_id (``pages``). A search
# with no match, or a failed call, has no result_id: compact packs it like other results.
PAGE_TOOL = "query_jira"
COMPACT_MATCH = ",".join(f"{t}*" for t in TOOLS)
_NO_ISSUES = re.compile(r"^No issues found for JQL: (.*)$", re.S)
# Not a tool call: a stored value (a ``[buffer:...]`` handle) the sandbox loads with
# ``load_result_ids`` and passes to :func:`step` as ``loaded``.
LOAD = "load"


class NeedRound(Exception):
    """The run needs answers it does not have yet: ``requests`` is the round to send."""

    def __init__(self, requests):
        super().__init__(f"{len(requests)} request(s) needed")
        self.requests = requests


class NeedJudge(Exception):
    """The run needs chai-bot's judgement first: ``request`` is the ``judge`` result to return."""

    def __init__(self, request):
        super().__init__("judgement needed")
        self.request = request


class StateError(Exception):
    """The state directory or a compact object does not match the rounds sent."""


# ---------------------------------------------------------------- requests and state


def request_key(tool, args, attempt=1):
    """The identity of one tool call: the same call sent again (a retry) is ``attempt`` 2."""
    return json.dumps({"tool": tool, "args": args, "attempt": attempt}, sort_keys=True)


def load_state(state_dir):
    path = os.path.join(state_dir, STATE_FILE)
    if not os.path.exists(path):
        return {"rounds": [], "answers": {}}
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def save_state(state_dir, state):
    os.makedirs(state_dir, exist_ok=True)
    tmp = os.path.join(state_dir, STATE_FILE + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=1, sort_keys=True)
    os.replace(tmp, os.path.join(state_dir, STATE_FILE))


def _labels(compact_obj):
    """The compact object's labels in call order (T1, T2, ..., T10: numeric order)."""
    labels = [k for k in compact_obj if re.fullmatch(r"T\d+", k)]
    return sorted(labels, key=lambda k: int(k[1:]))


def _loaded_answer(loaded, handle):
    """A loaded value as an answer file holds it: ``{"value": text}`` or ``{"error": why}``."""
    if not isinstance(loaded, dict) or handle not in loaded:
        return json.dumps({"error": "not loaded"})
    value = loaded[handle]
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="replace")
    if isinstance(value, str):
        return json.dumps({"value": value})
    if isinstance(value, dict) and set(value) == {"error"}:
        return json.dumps({"error": str(value["error"])})
    return json.dumps({"error": f"loaded a {type(value).__name__}, not text"})


def load_round(state_dir, compact_obj, loaded=None, pages=None):
    """File each result of a compact object under the request it answers, and each
    loaded value (``loaded``: handle to value) under its load.

    The last round sent must not be loaded yet. Its tool calls were made one at a time, in
    order, so label ``Tn`` answers call ``n``. A different number of results, or a
    result of another tool than its request, means the round cannot be matched (a
    result was compacted earlier, a call was left out or added): :class:`StateError`,
    never a guess. A load the sandbox could not make is filed as its error."""
    state = load_state(state_dir)
    if not state["rounds"] or state["rounds"][-1].get("loaded"):
        raise StateError("no round is waiting for its results")
    rnd = state["rounds"][-1]
    calls = [r for r in rnd["requests"] if r["tool"] not in (LOAD, PAGE_TOOL)]
    answers = os.path.join(state_dir, "answers")
    os.makedirs(answers, exist_ok=True)
    try:
        packed = []
        if compact_obj is not None:
            compact_obj = _compact_dict(rnd, compact_obj)
            entries = [compact_obj[k] for k in _labels(compact_obj)]
            packed = [(k, compact_obj[k]) for k in _labels(compact_obj)
                      if isinstance(compact_obj[k], dict) and compact_obj[k].get("tool") == PAGE_TOOL]
            others = [e for e in entries if not (isinstance(e, dict) and e.get("tool") == PAGE_TOOL)]
            compact_obj = {f"T{n}": e for n, e in enumerate(others, 1)} if others or not packed else None
        _file_pages(state_dir, state, rnd, pages, loaded, answers, packed)
        if calls or compact_obj is not None:
            _file_compact(state, rnd, calls, compact_obj, answers)
    except StateError:
        # Whatever failed, this attempt's pages are not this round's on a redo: it takes
        # only pages numbered above them.
        given = list(pages.values()) if isinstance(pages, dict) else list(pages or [])
        # Every loaded page too: one taken for an unmapped search (the single-page rule) must not be
        # eligible on the redo (CodeRabbit on #374).
        given += list(loaded) if isinstance(loaded, dict) else []
        seqs = [int(_PAGE_HANDLE.match(h).group(1)) for h in page_handles(given)]
        fresh = load_state(state_dir)
        floor = max(fresh.get("last_page_seq", -1), fresh["rounds"][-1].get("page_floor", -1))
        if seqs and max(seqs) > floor:
            fresh["rounds"][-1]["page_floor"] = max(seqs)
            save_state(state_dir, fresh)
        raise
    for req in rnd["requests"]:
        if req["tool"] == LOAD:
            name = f"{req['id']}.txt"
            with open(os.path.join(answers, name), "w", encoding="utf-8") as fh:
                fh.write(_loaded_answer(loaded, req["args"]["result_id"]))
            state["answers"][req["key"]] = name
    rnd["loaded"] = True
    save_state(state_dir, state)


_PAGE_HANDLE = re.compile(r"^\[\w+:jira_query(?:_\w+)?#f?(\d+)\]$")


def page_handles(ids):
    """The query_jira page handles among result IDs (``[buffer:jira_query#f12]``), by number.
    The number is the counter of query_jira results, so it rises in call order."""
    found = {}
    for rid in ids or []:
        m = _PAGE_HANDLE.match(str(rid).strip())
        if m:
            found[int(m.group(1))] = str(rid).strip()
    return [found[n] for n in sorted(found)]


def _compact_dict(rnd, compact_obj):
    if isinstance(compact_obj, str):
        try:
            compact_obj = json.loads(compact_obj)
        except ValueError as exc:
            raise StateError(f"round {rnd['round']}: the compact object is not readable JSON ({exc})") from None
    if not isinstance(compact_obj, dict):
        raise StateError(f"round {rnd['round']}: the compact object is not a JSON object")
    return compact_obj


_SPRINT_EQ = re.compile(r"\bsprint\s*=\s*(\d+)\b", re.I)
SPRINT_FIELD = "customfield_10020"
MARKER_FIELD = "project"


def sprint_page_gap(args, text):
    """Why a query_jira page cannot be the answer to a ``sprint = <id>`` request ("" when it
    can, or when the request is not one). The request's extra_fields name a field Jira sets on
    every issue: ``project`` (short, never stored) or, failing that, the Sprint field. An issue
    without that field's line means the call was made without the request's extra_fields (so
    its story points are missing too), or the page is another call's. A Sprint value shown whole
    must also name the sprint. A field query_jira rejected is the adapter's (the fetch is then
    incomplete)."""
    m = _SPRINT_EQ.search(str(args.get("jql") or ""))
    asked = [f.strip() for f in str(args.get("extra_fields") or "").split(",")]
    marker = MARKER_FIELD if MARKER_FIELD in asked else SPRINT_FIELD if SPRINT_FIELD in asked else None
    if not m or not marker:
        return ""
    lines = str(text or "").splitlines()
    if any(marker in ln for ln in lines if ln.strip().startswith("Invalid extra_fields entries")):
        return ""
    sprint_id, key, seen = m.group(1), None, True
    for line in lines + ["  [END-0] "]:
        block = _BLOCK_KEY.match(line)
        if block:
            if key and not seen:
                return f"{key} has no {marker} field: the call was made without its extra_fields"
            key, seen = block.group(1), False
            continue
        field = _FIELD_LINE.match(line)
        if not (key and field and field.group(2) == marker and field.group(3).strip()):
            continue
        seen = True
        value = field.group(3)
        if marker == SPRINT_FIELD and not (re.search(rf"\bid {sprint_id}\b", value) or _STORED_NOTE.search(value)
                                           or _POINTER_NOTE.search(value)):
            return f"{key}'s Sprint field does not name sprint {sprint_id}: it is another call's page"
    return ""


_COMPACT_REF = re.compile(r"^\[object:compact#\w+\(\.?(T\d+)\.result\)\]$")
_EQ_CLAUSE = re.compile(r"""^(issuetype|type|status|project|statusCategory)\s*(!?=)\s*"""
                        r"""(?:"([^"]+)"|'([^']+)'|([A-Za-z][\w-]*))$""", re.IGNORECASE)
_IN_CLAUSE = re.compile(r"^(issuetype|type|status|project|statusCategory)\s+(not\s+in|in)\s*\(([^()]*)\)$", re.IGNORECASE)
_IN_VALUE = re.compile(r"""\s*(?:"([^"]+)"|'([^']+)'|([^,"'\s]+))\s*(?:,|$)""")
_PROJECT_KEY = re.compile(r"^[A-Z][A-Z0-9_]+$")
# Jira's three built-in statuses, each one global status in its own category on redhat.atlassian.net
# (checked 2026-12-24); every other status name may be in any category, so it is never compared.
_STATUS_CATEGORY = {"to do": "to do", "in progress": "in progress", "done": "done"}
_CATEGORY_NAMES = {"to do": "to do", "new": "to do", "in progress": "in progress",
                   "indeterminate": "in progress", "done": "done", "complete": "done"}
_STATE_ON_PAGE = re.compile(r"^\s*Type:\s*([^|]+?)\s*\|\s*Status:\s*([^|]+?)\s*(?:\||$)")


def _outside_quotes(jql):
    """Each position of ``jql`` with its parenthesis depth, for the characters outside a quoted
    value (``"…"`` or ``'…'``, a backslash escaping the next character): ``[(index, depth)]``."""
    out, depth, quote, i = [], 0, None, 0
    while i < len(jql):
        ch = jql[i]
        if quote:
            if ch == "\\":
                i += 1
            elif ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
        else:
            if ch == ")":
                depth -= 1
            out.append((i, depth))
            if ch == "(":
                depth += 1
        i += 1
    return out


def _and_clauses(jql):
    """The clauses every match of ``jql`` meets: its top-level ``AND`` parts, a parenthesised part
    opened up the same way. A part joined by a top-level ``OR`` gives none (it holds for some
    matches only). Quoted values are never read as operators."""
    jql = str(jql or "")
    top = [i for i, depth in _outside_quotes(jql) if depth == 0]
    order = next((i for i in top if re.match(r"(?<![\w.])order\s+by\b", jql[i:], re.I)
                  and (i == 0 or not (jql[i - 1].isalnum() or jql[i - 1] in "_."))), None)
    jql = jql[:order] if order is not None else jql
    parts, start, skip = [], 0, -1
    for i in top:
        if i < skip or i >= len(jql) or not (jql[i].isspace() or (i and jql[i - 1] in ")\"'")):
            continue
        # "AND"/"OR" after a space, ")" or a closing quote, before a space, "(" or a quote
        # ("x OR(y)", "(x)AND (y)", '"New"OR(y)', 'x OR"status" = y').
        m = re.match(r"\s*(and|or)(?=[\s(\"'])", jql[i:], re.I)
        if m and (jql[i].isspace() or m.start(1) == 0):
            if m.group(1).lower() == "or":
                return []
            parts.append(jql[start:i])
            start = skip = i + m.end()
    parts.append(jql[start:])
    out = []
    for part in (p.strip() for p in parts):
        if _wrapped(part):
            out += _and_clauses(part[1:-1])
        elif part:
            out.append(part)
    return out


def _wrapped(part):
    """Whether one pair of parentheses holds the whole of ``part``: ``(a) AND (b)`` is not."""
    if not (part.startswith("(") and part.endswith(")")):
        return False
    closes = [i for i, depth in _outside_quotes(part) if depth == 0 and part[i] == ")"]
    return closes == [len(part) - 1]


def _required_values(clause):
    """``(field, {casefolded: value})``: the values one clause allows every match, or None when it
    allows any. Read: ``issuetype``, ``status`` and ``project`` ``= X`` or ``in (X, Y)``, and
    ``statusCategory`` ``=``, ``!=``, ``in`` or ``not in`` (field ``"category"``, its values
    category names). A number is an ID, never a name shown on the page; a project not named by its
    key (``OCPBUGS``), or a category Jira does not name so, is not compared."""
    m = _EQ_CLAUSE.match(clause)
    if m:
        field, negated, values = m.group(1).lower(), m.group(2) == "!=", [m.group(3) or m.group(4) or m.group(5)]
    else:
        m = _IN_CLAUSE.match(clause)
        if not m:
            return None
        field, negated, inner, values, at = m.group(1).lower(), m.group(2).lower() != "in", m.group(3), [], 0
        while at < len(inner):
            v = _IN_VALUE.match(inner, at)
            if not v or v.end() == at:
                return None
            values.append(v.group(1) or v.group(2) or v.group(3))
            at = v.end()
    values = [str(v or "").strip() for v in values]
    if not values or any(not v or v.isdigit() for v in values):
        return None
    if field == "statuscategory":
        named = [_CATEGORY_NAMES.get(v.casefold()) for v in values]
        if None in named:
            return None
        allowed = set(_CATEGORY_NAMES.values()) - set(named) if negated else set(named)
        return "category", {c: c.title() for c in sorted(allowed)}
    if negated:  # "status != X" allows every other status: nothing to compare
        return None
    if field == "project" and not all(_PROJECT_KEY.match(v) for v in values):
        return None
    return "type" if field == "issuetype" else field, {v.casefold(): v for v in values}


def query_page_gap(args, text):
    """Why a query_jira page cannot be the answer to its request ("" when it can): an issue on it
    outside a project, type, status or status category the query requires of every match
    (:func:`_required_values`; an issue key names its project, and only Jira's built-in "To Do",
    "In Progress" and "Done" statuses name their category). Such a page is another call's (a
    result_id given under the wrong request). On 2026-12-24 a MicroShift CVE page (Vulnerability,
    New) was filed as the ON_QA bugs' page, a 50-issue page that said more match as the 41
    features' rank page (the cut line was left out), and in the check-in the OCPBUGS page as the
    USHIFT search's (9 MicroShift tickets missing, 5 bugs listed twice) and the next sprint's
    unpointed page as the no-sprint search's."""
    wanted = {}
    for clause in _and_clauses(args.get("jql")):
        got = _required_values(clause)
        if got:
            field, values = got
            wanted[field] = ({k: v for k, v in wanted[field].items() if k in values} if field in wanted
                             else values)
    if not wanted:
        return ""

    def gap(key, shown):
        for what, values in wanted.items():
            value = shown.get(what)
            if value is None:
                continue
            if what == "category":
                category = _STATUS_CATEGORY.get(value.casefold())
                if category and category not in values:
                    return (f"{key} has status {value} (status category {category.title()}), "
                            f"the query asks for status category {' or '.join(values.values()) or 'none'}")
            elif value.casefold() not in values:
                return f"{key} has {what} {value}, the query asks for {' or '.join(values.values())}"
        return ""
    key = None
    for line in str(text or "").splitlines():
        block = _BLOCK_KEY.match(line)
        if block:
            key = block.group(1)
            why = gap(key, {"project": key.rsplit("-", 1)[0]})
            if why:
                return why
            continue
        state_line = _STATE_ON_PAGE.match(line)
        if not (key and state_line):
            continue
        status = state_line.group(2)
        why = gap(key, {"type": state_line.group(1), "status": status, "category": status})
        if why:
            return why
        key = None
    return ""


def _file_pages(state_dir, state, rnd, pages, loaded, answers, packed=()):
    """File each query_jira page under its request. ``pages`` maps each query_jira request's id to
    the result_id its call returned (the coordinator writes it from its own calls, so call order
    and timing do not matter). A list (a skill copy from before the mapping) is filed as before:
    the handles numbered above every earlier round's, in call order. Every request that found issues
    needs one result_id, all different and newer than every earlier round's; a request without one, or
    whose page is another call's (:func:`sprint_page_gap`), is filed as a failed call (sent again once
    by its fetch), never guessed. (A page that does not honor
    its ``key <`` bound is caught by the paging check, which sends that page again once.)"""
    reqs = [r for r in rnd["requests"] if r["tool"] == PAGE_TOOL]
    round_reqs, no_match = list(reqs), set()  # no match: answered, with no page (no result_id)

    def file_text(req, text):
        reqs.remove(req)
        name = f"{req['id']}.txt"
        with open(os.path.join(answers, name), "w", encoding="utf-8") as fh:
            fh.write(text)
        state["answers"][req["key"]] = name
    # A search with no match has no result_id: compact packed it, and its text names the JQL.
    # ``packed``: (label, entry) pairs (a bare entry list is read as unlabelled).
    packed = [p if isinstance(p, tuple) else (None, p) for p in packed]
    failures, raw = [], pages if isinstance(pages, dict) else {}
    # A request PAGES maps to its own compact entry ("[object:compact#f4(.T1.result)]": 2026-12-24,
    # both CVE searches) names its answer exactly: that entry's text (no match) or error.
    named = {}
    for req in reqs:
        ref = _COMPACT_REF.match(str(raw.get(req["id"]) or "").strip())
        if ref:
            named.setdefault(ref.group(1), []).append(req)
    for label, entry in packed:
        result = entry.get("result")
        text = ad.unwrap(result if isinstance(result, (str, dict)) else json.dumps(result))
        m = _NO_ISSUES.match(text.strip()) if isinstance(text, str) else None
        req = next((r for r in reqs if m and ad.same_query(r["args"].get("jql"), m.group(1))), None)
        error = result.get("error") if isinstance(result, dict) else None
        error = str(error) if error is not None else str(text if text is not None else result)
        if req is None and len(named.get(label) or []) == 1 and named[label][0] in reqs:
            # A failed call: that request's error, so the report names it. A "no match" for another
            # JQL is another search's answer: an error too, never an empty list.
            why = f"its compact entry {label} answers another query" if m else " ".join(error.split())[:300]
            file_text(named[label][0], json.dumps({"error": why}))
            continue
        if req is None:  # a failed call: matched below, by PAGES or as the only one possible
            failures.append(error)
            continue
        no_match.add(req["id"])
        file_text(req, text)
    # A failed call the coordinator mapped as "failed: <error>" is that request's answer: the
    # query is then incomplete (an optional one leaves only its list out), not the round redone.
    unsure = False  # a packed error that may be a mapped failure's: never given to another request
    for req in list(reqs):
        value = str(raw.get(req["id"]) or "").strip()
        if value.casefold().startswith("failed"):
            error = value.partition(":")[2].strip()
            file_text(req, json.dumps({"error": error or value}))
            # Its packed error, if compact packed one: only the one with the same text.
            same = [f for f in failures if error and " ".join(error.split()) in " ".join(str(f).split())]
            if same:
                failures.remove(same[0])
            unsure = unsure or (bool(failures) and not same)
    unmapped = [r for r in reqs if not _PAGE_HANDLE.match(str(raw.get(r["id"]) or "").strip())]
    if len(failures) == 1 and len(unmapped) == 1 and not unsure:  # one failure, one request it can be
        file_text(unmapped[0], json.dumps({"error": " ".join(str(failures[0]).split())[:300]}))
        failures = []
    # Failed calls that can't be told apart leave their requests unmapped: each is filed below as a
    # failed call, so each is sent again once, alone (never guessed).
    floor = max(state.get("last_page_seq", -1), rnd.get("page_floor", -1))
    if not (isinstance(pages, (list, tuple)) and pages):
        mapping = {str(k).strip(): str(v or "").strip() for k, v in pages.items()
                   if not str(v or "").strip().casefold().startswith("failed")} if isinstance(pages, dict) else {}
    else:
        # A skill copy from before the request-ID mapping (chai-bot caches a skill for up to 30
        # minutes, the scripts are fetched fresh) passes every stored result ID as a list: its
        # pages are the handles numbered above every earlier round's, in call order.
        new = [h for h in page_handles(pages) if int(_PAGE_HANDLE.match(h).group(1)) > floor]
        if len(new) != len(reqs):
            raise StateError(f"round {rnd['round']}: {len(new)} new query_jira page(s) were loaded, "
                             f"{len(reqs)} were requested")
        mapping = {req["id"]: handle for req, handle in zip(reqs, new, strict=True)}
    # A page that names its query (ship-help-bot's "JQL: <query>" line under the header) is filed
    # under the request that sent that query, whatever the coordinator mapped: a mapping copied by
    # hand can slip (2026-12-24: CVEs under the ON_QA search, the OCPBUGS page under the USHIFT
    # one), the query on the page cannot. A page naming another query is never a request's; a
    # request with no page naming it falls to the checks below. Only pages newer than every
    # earlier round's count (an earlier attempt's page of the same query is not this answer), and
    # of two pages naming one query (the call made twice) the newer is taken. Pages that name no
    # query (ship-help-bot before it named them) are filed by the mapping, as before.
    named = {}
    for h in page_handles(loaded if isinstance(loaded, dict) else ()):
        if int(_PAGE_HANDLE.match(h).group(1)) > floor:
            got = json.loads(_loaded_answer(loaded, h))
            query = ad.page_query(got["value"]) if isinstance(got.get("value"), str) else None
            if query:
                named[h] = query
    if named:
        for req in reqs:
            mine = [h for h, query in named.items() if ad.same_query(query, req["args"].get("jql"))]
            if mine:
                mapping[req["id"]] = max(mine, key=lambda h: int(_PAGE_HANDLE.match(h).group(1)))
            elif mapping.get(req["id"]) in named:
                del mapping[req["id"]]  # that page names another query
    # A request with no usable result_id (none given, not one, given twice, or from an earlier round)
    # is filed as a failed call: the fetch sends that one call again in the next round, and an
    # optional query still failing leaves only its list out. The round is never redone for it: a
    # redo repeats every call, and a long round is where a mapping slips (2026-12-17 DM runs).
    given = [h for h in mapping.values() if _PAGE_HANDLE.match(h)]
    chosen, seqs, unusable, no_handle = [], {}, [], []
    for req in list(reqs):
        handle = mapping.get(req["id"], "")
        m = _PAGE_HANDLE.match(handle)
        if not handle:
            no_handle.append(req)
            continue
        # A page naming its query is shared by requests that sent the same query (one answer).
        why = (None if m and (given.count(handle) == 1 or handle in named) and int(m.group(1)) > floor
               else f"{handle!r} is not a query_jira result_id" if not m
               else f"{handle} was given for more than one request" if given.count(handle) > 1
               else f"{handle} is from an earlier round")
        if why:
            unusable.append(handle)
            file_text(req, json.dumps({"error": f"round {rnd['round']}: {why}"}))
            continue
        seqs[handle] = int(m.group(1))
        chosen.append((req, handle))
    # One request left with no result_id and one new page no request claimed: that page can only be
    # its answer (the 2026-12-24 check-in stopped when one mapping was left out twice). Only when
    # every other search of the round has its own loaded page (or found nothing) and no call failed:
    # a search whose result_id was unusable, or mapped as failed, may own that page. It is checked
    # like every page below, and a page that fails the check is sent again, as a missing one is.
    unclaimed = [h for h in page_handles(loaded if isinstance(loaded, dict) else ())
                 if int(_PAGE_HANDLE.match(h).group(1)) > floor and h not in given]
    settled = {req["id"] for req, handle in chosen if isinstance(loaded, dict) and handle in loaded} | no_match
    if (len(no_handle) == 1 and len(unclaimed) == 1 and unclaimed[0] not in named and not failures
            and all(r["id"] in settled for r in round_reqs if r is not no_handle[0])):
        seqs[unclaimed[0]] = int(_PAGE_HANDLE.match(unclaimed[0]).group(1))
        chosen.append((no_handle.pop(), unclaimed[0]))
    # The tool's own error, when calls failed this round, so a report says whether Jira failed or
    # a result_id was left out (2026-12-24: two CVE lists said only "no result_id was given").
    seen_errors = "; ".join(dict.fromkeys(" ".join(str(f).split())[:120] for f in failures))
    for req in no_handle:
        file_text(req, json.dumps({"error": f"round {rnd['round']}: "
                                            + ("no page names its query" if named
                                               else "no query_jira result_id was given for it")
                                            + (f" (failed calls this round: {seen_errors})" if seen_errors else "")}))
    texts = {}
    for req, handle in chosen:
        got = json.loads(_loaded_answer(loaded, handle))
        why = (sprint_page_gap(req["args"], got["value"]) or query_page_gap(req["args"], got["value"])
               if "value" in got else "")
        if why:  # another call's page (a slipped result_id): only this call is sent again, like a missing one
            texts[req["id"]] = json.dumps({"error": f"round {rnd['round']}: the page given for request "
                                                    f"{req['id']} is not its answer ({why})"})
        elif "value" in got:
            texts[req["id"]] = got["value"]
        else:
            texts[req["id"]] = json.dumps({"error": f"query_jira result {handle} could not be loaded: {got.get('error')}"})
    for req, handle in chosen:
        state.setdefault("page_seqs", {})[req["key"]] = seqs[handle]
        name = f"{req['id']}.txt"
        with open(os.path.join(answers, name), "w", encoding="utf-8") as fh:
            fh.write(texts[req["id"]])
        state["answers"][req["key"]] = name
    # A retry takes only newer pages, also than a result_id given twice in this round.
    # An unclaimed page too: it is never eligible in a later round (CodeRabbit on #374).
    newer = [int(_PAGE_HANDLE.match(h).group(1)) for h in [*unusable, *unclaimed] if _PAGE_HANDLE.match(h)]
    if seqs or newer:
        state["last_page_seq"] = max([floor, *seqs.values(), *newer])


def _file_compact(state, rnd, calls, compact_obj, pages):
    if compact_obj is None:
        raise StateError(f"round {rnd['round']}: no compact object was passed for its {len(calls)} call(s)")
    if isinstance(compact_obj, str):
        try:
            compact_obj = json.loads(compact_obj)
        except ValueError as exc:
            raise StateError(f"round {rnd['round']}: the compact object is not readable JSON ({exc})") from None
    if not isinstance(compact_obj, dict):
        raise StateError(f"round {rnd['round']}: the compact object is not a JSON object")
    labels = _labels(compact_obj)
    entries = [(label, compact_obj[label]) for label in labels]
    if len(labels) > len(calls):
        kept = _without_extra_reads(calls, entries)
        if kept is not None:
            entries, labels = kept, [label for label, _ in kept]
    if len(labels) != len(calls):
        raise StateError(f"round {rnd['round']}: the compact object holds {len(labels)} result(s), "
                         f"{len(calls)} were requested")
    pairs = _keyed_pairs(calls, entries)
    for label, req in pairs or zip(labels, calls, strict=True):
        entry = compact_obj[label]
        tool = entry.get("tool") if isinstance(entry, dict) else None
        if tool != req["tool"]:
            raise StateError(f"round {rnd['round']}: {label} is a {tool} result, request {req['id']} "
                             f"is {req['tool']}")
        result = entry.get("result")
        if not isinstance(result, str):
            result = json.dumps(result)
        name = f"{req['id']}.txt"
        with open(os.path.join(pages, name), "w", encoding="utf-8") as fh:
            fh.write(result)
        state["answers"][req["key"]] = name


# Tools whose answer names what it was asked for, so results of calls made at once (in any order)
# are filed by that name: the issue key, or the identifier asked about.
_ANSWER_NAMES = {
    "get_jira_issue": re.compile(r"^\s*\[(" + ad.KEY_PATTERN + r")\]", re.M),
    "priv_jira_update_issue": re.compile(r"^\s*(?:Updated|Error updating|Cannot update) (" + ad.KEY_PATTERN
                                         + r")\b"),
    "comment_on_jira_issue": re.compile(r"^\s*(?:Comment added to|Error adding comment to) (" + ad.KEY_PATTERN
                                        + r")\b"),
    "add_free_jira_labels": re.compile(r"^\s*(?:(?:Added \S+ to|Error adding labels to|Error fetching) ("
                                       + ad.KEY_PATTERN + r")\b|(" + ad.KEY_PATTERN + r") already has )"),
}
# github_file_content answers name their repo and path: a file read the coordinator added (in a DM,
# read_task_instructions gives the "%reference" files as text and chai-bot reads them itself; on
# 2026-12-24 one landed in round 1, which was redone until the report was not posted) is dropped.
KEYED_TOOLS = (*_ANSWER_NAMES, "resolve_identity", "github_pr_checks", "github_file_content")
PARALLEL_TOOLS = tuple(t for t in KEYED_TOOLS if t != "github_file_content")


def request_name(req):
    """What a keyed request asks about: its issue key, the identifier (casefolded) or the pull
    request (``repo#number``, casefolded)."""
    args = req.get("args") or {}
    if req["tool"] == "resolve_identity":
        return str(args.get("identifier") or "").strip().casefold() or None
    if req["tool"] == "github_pr_checks":
        return f"{args.get('repo')}#{args.get('pr_number')}".casefold()
    if req["tool"] == "github_file_content":
        # The repo name is case-insensitive on GitHub; a path is not (Team.md is not team.md).
        return f"{str(args.get('repo')).casefold()}:{str(args.get('path') or '').strip('/')}" if args.get("path") else None
    return str(args.get("issue_key") or "").strip() or None


def answer_name(tool, result):
    """What a keyed answer is about, or None (a failed call, or text that names nothing)."""
    if tool in ("resolve_identity", "github_pr_checks", "github_file_content"):
        value = parse_json_answer(result if isinstance(result, str) else json.dumps(result))
        if not isinstance(value, dict):
            return None
        if tool == "github_file_content":  # a failed read ({"status": "error"}) names nothing
            return (f"{str(value['repo']).casefold()}:{str(value['path']).strip('/')}"
                    if value.get("repo") and value.get("path") and value.get("status") != "error" else None)
        if tool == "github_pr_checks":
            return (f"{value['repo']}#{value['pr_number']}".casefold()
                    if value.get("repo") and value.get("pr_number") is not None else None)
        given = value.get("input")
        asked = given.get("identifier") if isinstance(given, dict) else None
        return asked.strip().casefold() if isinstance(asked, str) and asked.strip() else None
    pattern = _ANSWER_NAMES.get(tool)
    text = ad.unwrap(result) if isinstance(result, (str, dict)) else None
    m = pattern.search(text) if pattern and isinstance(text, str) else None
    return next((g for g in m.groups() if g), None) if m else None


def _without_extra_reads(calls, entries):
    """The round's results without the lookups the coordinator added (an issue or a person asked
    twice, or never asked), when every request still has exactly one answer naming it: the extras
    are dropped unread (2026-12-21 DM: one repeated issue read redid a round of 11 calls, one
    unrequested read a round of 19). None, so the round is redone, when anything else differs: a
    keyed answer naming nothing (a failed call: whose it is can't be told), an extra of a tool whose
    answers name nothing, a request asked twice, or a round with Jira writes."""
    if any(r["tool"] in JIRA_WRITES for r in calls):
        return None
    wanted = [(r["tool"], request_name(r)) for r in calls if r["tool"] in KEYED_TOOLS]
    if len(wanted) != len(set(wanted)) or any(name is None for _, name in wanted):
        return None
    kept, seen = [], set()
    for label, entry in entries:
        tool = entry.get("tool") if isinstance(entry, dict) else None
        if tool not in KEYED_TOOLS:
            kept.append((label, entry))
            continue
        name = answer_name(tool, entry.get("result"))
        if name is None:
            return None
        if (tool, name) in set(wanted) - seen:
            seen.add((tool, name))
            kept.append((label, entry))
    if seen != set(wanted) or sorted(r["tool"] for r in calls) != sorted(
            str(e.get("tool") if isinstance(e, dict) else None) for _, e in kept):
        return None
    return kept


def _keyed_pairs(calls, entries):
    """``(label, request)`` pairs when the round's results can be filed by what each names (calls
    made at once answer in any order), else None (filed by call order). Every result must be of a
    requested tool, as many of each tool as requested. A keyed result is filed under the request
    for the same key; results naming nothing (failed calls) take the requests left for their tool
    in order, and so do results of tools that do not name what they answer."""
    def tool_of(entry):
        return entry.get("tool") if isinstance(entry, dict) else None
    want = sorted(r["tool"] for r in calls)
    if want != sorted(str(tool_of(e)) for _, e in entries):
        return None
    named = [(r["tool"], request_name(r)) for r in calls if r["tool"] in KEYED_TOOLS]
    if len(named) != len(set(named)):  # two reads of one issue: made one at a time, so filed in call order
        return None
    pairs, left = [], list(calls)
    loose = []
    for label, entry in entries:
        tool = tool_of(entry)
        name = answer_name(tool, entry.get("result")) if tool in KEYED_TOOLS else None
        req = next((r for r in left if name and r["tool"] == tool and request_name(r) == name), None)
        if req is None:
            loose.append((label, tool))
            continue
        left.remove(req)
        pairs.append((label, req))
    for label, tool in loose:
        req = next(r for r in left if r["tool"] == tool)
        left.remove(req)
        pairs.append((label, req))
    return pairs


def round_out(number, requests, redo=None):
    """A round as the coordinator makes it: its tool calls in order, and the stored values
    the sandbox loads by handle."""
    writing = any(r["tool"] in JIRA_WRITES for r in requests)
    out = {"status": "write" if writing else "fetch", "round": number,
           "requests": [{k: r[k] for k in ("id", "tool", "args")} for r in requests if r["tool"] != LOAD],
           "loads": [r["args"]["result_id"] for r in requests if r["tool"] == LOAD],
           "pages": sum(r["tool"] == PAGE_TOOL for r in requests),
           # Calls that may be made at once: each answer names its request (issue key, identifier,
           # pull request), a query_jira page is passed by its result_id, and any other tool is
           # called once in the round (its one answer cannot be another call's).
           # (A file read names its file too, but stays one at a time: matching it by name only drops
           # a read the coordinator added.)
           "parallel": bool(requests) and all(
               r["tool"] in PARALLEL_TOOLS or r["tool"] in (PAGE_TOOL, LOAD)
               or sum(x["tool"] == r["tool"] for x in requests) == 1 for r in requests)
           # Two keyed calls naming the same issue (two fields of one issue) could not be told apart.
           and len({(r["tool"], request_name(r)) for r in requests if r["tool"] in PARALLEL_TOOLS})
           == sum(r["tool"] in PARALLEL_TOOLS for r in requests),
           "compact_match": COMPACT_MATCH}
    if redo:
        out["redo"] = redo
    return out


def new_round(state_dir, needed):
    """Record the requests of the next round and return them as the coordinator sends them."""
    state = load_state(state_dir)
    if state["rounds"] and not state["rounds"][-1].get("loaded"):
        raise StateError(f"round {state['rounds'][-1]['round']} has not been loaded yet")
    number = len(state["rounds"]) + 1
    requests = [{"id": f"r{number}.{n}", "tool": tool, "args": args, "key": request_key(tool, args, attempt)}
                for n, (tool, args, attempt) in enumerate(needed, 1)]
    state["rounds"].append({"round": number, "requests": requests, "loaded": False})
    save_state(state_dir, state)
    return round_out(number, requests)


def _not_posted(inputs):
    return {"checkin": "Sprint-end check-in not posted",
            "triage": "Bug triage not run"}.get(inputs.get("mode"), "Weekly health report not posted")


REDOS = 2  # times a round is asked for again before the report is not posted


def redo_round(state_dir, reason):
    """The last round once more, with all its calls, when its results did not match its requests
    (a call left out, added or of another tool, a page without its result_id); None when it was
    already asked for again :data:`REDOS` times."""
    state = load_state(state_dir)
    if not state["rounds"] or state["rounds"][-1].get("loaded"):
        return None
    rnd = state["rounds"][-1]
    redone = rnd.get("redone") or []
    if len(redone) >= REDOS or any(r["tool"] in JIRA_WRITES for r in rnd["requests"]):
        return None  # a write is never sent twice
    rnd["redone"] = [*redone, reason]
    save_state(state_dir, state)
    return round_out(rnd["round"], rnd["requests"], redo=reason)


class Answers:
    """The answers received so far, read from the state directory."""

    def __init__(self, state_dir):
        self.dir = state_dir
        self.files = load_state(state_dir)["answers"]

    def get(self, key):
        name = self.files.get(key)
        if name is None:
            return None
        with open(os.path.join(self.dir, "answers", name), encoding="utf-8") as fh:
            return fh.read()


# ---------------------------------------------------------------- tool answers


_SPRINT_LINE = re.compile(r"^- (?P<name>.+?) \((?P<details>[^()]*)\)\s*$")


def parse_board_sprints(text):
    """``list_jira_board_sprints``' text as ``scrum_context.board_sprints`` takes it.

    Each sprint is one line ``- <name> (id <n>, <state>, start <iso>, end <iso>[, completed
    <iso>][, origin board <n>])``. Returns ``(sprints, problem)``; ``problem`` names why
    the listing cannot be used (an error answer, no header, an unreadable line)."""
    text = ad.unwrap(text) if isinstance(text, str) else text
    if not isinstance(text, str) or not text.startswith("Board "):
        return None, f"board sprint fetch failed: {' '.join(str(text or 'no answer').split())[:200]}"
    sprints = []
    for line in text.splitlines()[1:]:
        if not line.startswith("- "):
            continue
        m = _SPRINT_LINE.match(line)
        if not m:
            return None, f"board sprint listing has an unreadable line: {line[:120]}"
        if not re.search(r"(?:^|,\s*)id \d+(?:,|$)", m.group("details")):
            return None, f"board sprint listing has a row without a sprint id: {line[:120]}"
        sprint = {"name": m.group("name")}
        for part in (p.strip() for p in m.group("details").split(",")):
            if part.startswith("id "):
                sprint["id"] = part[3:].strip()
            elif part.startswith("start "):
                sprint["start_date"] = part[6:].strip()
            elif part.startswith("end "):
                sprint["end_date"] = part[4:].strip()
            elif part.startswith("completed "):
                sprint["complete_date"] = part[10:].strip()
            elif part.startswith("origin board "):
                sprint["origin_board"] = part[13:].strip()
            elif part in ("active", "future", "closed"):
                sprint["state"] = part
        if sprint.get("state") == "active" and not (sprint.get("start_date") and sprint.get("end_date")):
            return None, f"board sprint listing has an active sprint without dates: {line[:120]}"
        sprints.append(sprint)
    return sprints, None


def parse_json_answer(text):
    """A JSON tool answer (Product Pages, calendar, identity), or None when it is not JSON."""
    if text is None:
        return None
    try:
        value = json.loads(text)
    except ValueError:
        return None
    if isinstance(value, dict) and set(value) == {"result"} and isinstance(value["result"], str):
        with contextlib.suppress(ValueError):
            return json.loads(value["result"])
    return value


def as_page(text):
    """A query_jira answer as the adapter reads a page: the text, or ``{"error": <message>}``
    for a failed call (an ``{"error": ...}`` answer, or no answer)."""
    if text is None:
        return {"error": "no answer"}
    value = parse_json_answer(text) if text.lstrip().startswith("{") else None
    if isinstance(value, dict) and value.get("error") is not None and "result" not in value:
        return {"error": str(value["error"])}
    return text


NO_SCHEDULE = "No schedule found for entity"  # browse_product_pages_schedule's answer for a release with none


def schedule_tasks(text):
    """``browse_product_pages_schedule``'s answer → its milestones (``[]``: listed, no dates), or
    ``{"error": ...}`` when the call failed or the answer cannot be read. The tool answers a
    JSON list of tasks (``name``, ``date_start``, ``date_finish``, ...), or the text
    "No schedule found for entity. ..." for a release that has no schedule yet."""
    if isinstance(text, str) and text.strip().startswith(NO_SCHEDULE):
        return []
    value = parse_json_answer(text)
    if isinstance(value, dict) and value.get("error") is not None:
        return {"error": str(value["error"])}
    if isinstance(value, dict):
        lists = [value[k] for k in ("data", "results", "tasks", "schedule", "items", "result")
                 if isinstance(value.get(k), list)]
        if not lists:
            return {"error": f"schedule answer not readable (keys: {', '.join(sorted(value)) or 'none'})"}
        more = _schedule_more(value, len(lists[0]))
        if more:  # never used as the whole schedule
            return {"error": f"schedule answer is partial ({more})"}
        value = lists[0]
    if not isinstance(value, list):
        return {"error": "schedule answer not readable"}
    keep = ("name", "date", "date_start", "date_finish", "start", "end")
    return [{k: t.get(k) for k in keep if t.get(k) is not None} for t in value if isinstance(t, dict)]


def _schedule_more(value, received):
    """What in a wrapped schedule answer says there is more than the ``received`` tasks: a
    cursor, a next link, or a count above them; None when nothing does."""
    for key in ("cursor", "next", "next_cursor", "next_page", "nextPageToken"):
        if value.get(key) not in (None, "", False):
            return f"{key} set"
    for key in ("count", "total", "total_count"):
        n = value.get(key)
        if type(n) is int and n > received:
            return f"{key} {n} above the {received} tasks received"
    return None


UNREADABLE_SCHEDULE = "Product Pages schedule not readable (no task with a usable date)"


def with_evidence(why, evidence):
    """A left-out release's reason with what its schedule held. Tasks came back but none was usable:
    the schedule is unreadable, not missing, so "no schedule yet" becomes a warning in the post."""
    if why.startswith(cr.NO_SCHEDULE_YET):
        why = UNREADABLE_SCHEDULE + why[len(cr.NO_SCHEDULE_YET):]
    return f"{why}; read twice, the schedule had {evidence}"


def schedule_evidence(text):
    """What a schedule answer held, for the Left out reason when its milestones were not
    readable: the task count, the first and last task names, its ``schedule_revision_id`` and
    draft flag. None when the answer is not a task list."""
    value = parse_json_answer(text)
    if isinstance(value, dict):
        value = next((value[k] for k in ("data", "results", "tasks", "schedule", "items", "result")
                      if isinstance(value.get(k), list)), None)
    tasks = [t for t in value if isinstance(t, dict)] if isinstance(value, list) else []
    if not tasks:
        return None
    parts = [plural_tasks(len(tasks)),
             f'first "{_short_name(tasks[0])}"', f'last "{_short_name(tasks[-1])}"']
    revisions = sorted({str(t["schedule_revision_id"]) for t in tasks if t.get("schedule_revision_id") is not None})
    if revisions:
        parts.append(f"schedule_revision_id {', '.join(revisions)}")
    drafts = sum(1 for t in tasks if t.get("draft") is True)
    if any("draft" in t for t in tasks):
        parts.append("draft" if drafts == len(tasks) else f"draft on {drafts} of {len(tasks)} tasks" if drafts
                     else "not draft")
    return ", ".join(parts)


def plural_tasks(n):
    return f"{n} task{'' if n == 1 else 's'}"


def _short_name(task, limit=80):
    name = " ".join(str(task.get("name") or "(no name)").split())
    return name if len(name) <= limit else name[:limit - 1] + "…"


def release_schedule(text, release):
    """:func:`schedule_tasks` for ``release``'s schedule. Answers are matched to calls by order,
    and every schedule also names other releases ("OCP 5.0 GA", "Main Branch Open for 5.2"),
    so an answer is not taken as ``release``'s when its task names give another X.Y more often,
    at least twice (5.1's schedule names 5.1 about nine times, 5.0 and 5.2 once each). Such an
    answer is an error, never used."""
    tasks = schedule_tasks(text)
    if isinstance(tasks, dict) or not tasks:
        return tasks
    counts = {}
    for t in tasks:
        for token in re.findall(r"(?<![\d.])(\d+\.\d+)(?![\d.])", t.get("name") or ""):
            counts[token] = counts.get(token, 0) + 1
    top = max(counts.values()) if counts else 0
    if top >= 2 and counts.get(release, 0) < top:  # another release clearly owns these tasks
        return {"error": f"the schedule answer is not the {release} schedule"}
    return tasks


# A field value query_jira shortened at its inline limit, with where the whole value is:
# a stored result (up to 10 per call), else the get_jira_issue call that reads it whole.
_STORED_NOTE = re.compile(r" \(continues: [\d,]+ of [\d,]+ characters; the full value is (\[[^\]\s]+\]); "
                          r"read the rest with result_page or result_tail\)$")
# Past query_jira's 10 stored values per call the note reads "(cut at S of T characters; this
# query already stored 10 full values, its limit; read it whole with get_jira_issue(...))".
_POINTER_NOTE = re.compile(r' \(cut at [\d,]+ of [\d,]+ characters; (?:[^();]+; )*read it whole with '
                           r'get_jira_issue\("([A-Z][A-Z0-9_]*-\d+)", fields="([\w.]+)"\)\)$')
_FIELD_LINE = re.compile(r"^(\s+)([\w.]+): (.*)$")


_BLOCK_KEY = re.compile(r"^\s*\[([A-Z][A-Z0-9_]*-\d+)\] ")
_FIELD_HANDLE = re.compile(r"^\[\w+:jira_field(?:_\w+)?#f?(\d+)\]$")


def shortened_value_calls(text, page_seq=None):
    """The reads that give the whole value of each shortened field on a query_jira page:
    ``[(line, call)]``, ``call`` a load of the stored value by its handle or a
    ``get_jira_issue(fields=...)``.

    A note is only followed when it provably came from query_jira, not from issue content:
    a ``get_jira_issue`` note must name the issue it is listed under and the field of its
    own line, and a page's stored values must be ``jira_field`` buffers with consecutive
    numbers, at most 10 (query_jira stores up to 10 per call, one after another). Any
    other note is not followed: its value stays shortened, and the adapter makes that
    fetch incomplete. ``page_seq`` (the page's own handle number) is not needed for that."""
    out, stored_calls, key = [], [], None
    for n, line in enumerate((text or "").splitlines()):
        block = _BLOCK_KEY.match(line)
        if block:
            key = block.group(1)
            continue
        m = _FIELD_LINE.match(line)
        if not m:
            continue
        stored, pointer = _STORED_NOTE.search(line), _POINTER_NOTE.search(line)
        if stored:
            stored_calls.append((n, (LOAD, {"result_id": stored.group(1)})))
        elif pointer and pointer.group(1) == key and pointer.group(2) == m.group(2):
            out.append((n, ("get_jira_issue", {"issue_key": pointer.group(1), "fields": pointer.group(2)})))
    seqs = [_FIELD_HANDLE.match(c[1]["result_id"]) for _, c in stored_calls]
    numbers = sorted(int(x.group(1)) for x in seqs if x)
    if stored_calls and all(seqs) and len(seqs) <= 10 and numbers == list(range(numbers[0], numbers[0] + len(seqs))):
        out.extend(stored_calls)
    return sorted(out)


def whole_value(call, text):
    """The whole value from a read's answer, or None (failed, cut, or not found)."""
    tool, args = call
    if tool == LOAD:
        value = parse_json_answer(text)
        return value["value"] if isinstance(value, dict) and isinstance(value.get("value"), str) else None
    page = as_page(text)
    if isinstance(page, dict):
        return None
    text = ad.unwrap(page)
    # Answers are matched to calls by order, so the answer must be for this call's issue (a
    # call made out of order is another issue's), read from the response's own Requested
    # fields area, never from an example in its description.
    if ad.issue_key_of(text) != args["issue_key"]:
        return None
    areas = ad.requested_fields_areas(text)
    value = areas[0].get(args["fields"]) if len(areas) == 1 else None
    if value is None or _STORED_NOTE.search(" " + value) or _POINTER_NOTE.search(" " + value):
        return None
    return value


# ---------------------------------------------------------------- scripts, in-process


def run_script(script, *args):
    """Run one of the bin/ scripts in this process, as ``python <script> <args>`` would.

    The sandbox runs one Python process per session; scripts write their output files
    themselves. Returns the script's stdout; a non-zero exit raises RuntimeError."""
    argv, out = sys.argv, io.StringIO()
    sys.argv = [script, *[str(a) for a in args]]
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            runpy.run_path(os.path.join(BIN, script), run_name="__main__")
    except SystemExit as exc:
        if exc.code not in (None, 0):
            raise RuntimeError(f"{script} exited with {exc.code}") from None
    finally:
        sys.argv = argv
    return out.getvalue()


# ---------------------------------------------------------------- the report's queries

import chai_report as cr  # noqa: E402
import scrum_context as sc  # noqa: E402
from _jira_transforms import extract_blocked_by  # noqa: E402

BOARD_ID = 11479
ROSTER_REPO, ROSTER_PATH = "openshift-eng/edge-context", "people/team-roster.md"
SPRINT_PROJECTS = "OCPEDGE, USHIFT, OCPBUGS"
EPIC_PROJECTS = "OCPEDGE, USHIFT"
GATE_JQL = ('project = OCPSTRAT AND issuetype in (Feature, Initiative) AND labels in ("ocpedge-plan", "microshift") '
            'AND status != Closed AND "Target Version" is not EMPTY')
FEATURES_JQL = ('project = OCPSTRAT AND issuetype in (Feature, Initiative) AND labels in ("ocpedge-plan", "microshift") '
                'AND "Target Version" = "openshift-{release}" '
                'AND (resolution is EMPTY OR resolution not in (Duplicate, Obsolete))')
BUGS_JQL = ('project = OCPBUGS AND component in ("Installer / Single Node OpenShift", "Two Node with Arbiter", '
            '"Two Node Fencing", "Logical Volume Manager Storage", "MicroShift", "MicroShift / Networking", '
            '"MicroShift / Storage") AND fixVersion in ("{release}", "{release}.0") AND "Epic Link" is EMPTY')
FIELD_EPICS_JQL = ('project = OCPEDGE AND issuetype = Epic AND status in ("To Do", "In Progress", '
                   '"Dev Complete", "Testing", "Release Pending") AND parent is not EMPTY')
EPIC_KEY_BATCH, PARENT_KEY_BATCH = 50, 40


def sprint_jql(sprint_id, projects=SPRINT_PROJECTS):
    return f"project in ({projects}) AND sprint = {sprint_id}"


def blocked_jql(sprint_id, projects=SPRINT_PROJECTS):
    return (f"({sprint_jql(sprint_id, projects)}) AND issueLinkType = \"is blocked by\" "
            "AND statusCategory != Done")


import _bug_rules as br  # noqa: E402

WORKSTREAMS_FILE = ("openshift-eng/edge-context", "about/workstreams.md")
BUG_READS = 30  # bugs_week bugs read for their newest triage comment (a week is 10 to 15)


class Queries:
    """The report's Jira queries. One place, so tests can point them at synthetic projects."""

    def __init__(self, board_id=BOARD_ID, sprint_projects=SPRINT_PROJECTS, epic_projects=EPIC_PROJECTS,
                 gate_jql=GATE_JQL, features_jql=FEATURES_JQL, bugs_jql=BUGS_JQL,
                 field_epics_jql=FIELD_EPICS_JQL, story_projects=SPRINT_PROJECTS, spike_projects=EPIC_PROJECTS,
                 roster=(ROSTER_REPO, ROSTER_PATH), bug_queries=None, workstreams=WORKSTREAMS_FILE):
        self.board_id, self.sprint_projects, self.epic_projects = board_id, sprint_projects, epic_projects
        self.gate, self.features, self.bugs, self.field_epics = gate_jql, features_jql, bugs_jql, field_epics_jql
        self.story_projects, self.spike_projects, self.roster = story_projects, spike_projects, roster
        # The Bugs section's queries (_bug_rules.weekly_bug_queries; {} leaves the section out) and
        # about/workstreams.md (its team leads own the bug lists).
        self.bug_queries = br.weekly_bug_queries() if bug_queries is None else dict(bug_queries)
        self.workstreams = workstreams

    def sprint(self, sprint_id):
        return sprint_jql(sprint_id, self.sprint_projects)

    def blocked(self, sprint_id):
        return blocked_jql(sprint_id, self.sprint_projects)

    def ref_spikes(self, sprint_id):
        return f"project in ({self.spike_projects}) AND issuetype = Spike AND sprint = {sprint_id}"

    def epics(self, feature_keys):
        return f'project in ({self.epic_projects}) AND "Parent Link" in ({", ".join(feature_keys)})'

    def stories(self, epic_keys):
        return f"project in ({self.story_projects}) AND parent in ({', '.join(epic_keys)})"


class Incomplete(Exception):
    """A part of the report cannot be computed: it is left out with this reason."""


# ---------------------------------------------------------------- the engine

import velocity_cache as vc  # noqa: E402
import weekly_report_html as html_report  # noqa: E402


def _empty_fetch(name):
    return {"issues": [], "fetch": {"name": name, "complete": True, "problems": [], "fetched": 0},
            "skipped_signals": [], "people": {}, "warnings": [], "left_out": []}


_KEYED_PROBLEM = re.compile(r"^([A-Z][A-Z0-9_]*-\d+): (.+)$")


def problems_text(problems, shown=2):
    """The fetch problems in one short line: issues with the same problem are one entry, naming
    ``shown`` of them and how many more (a report line, never 27 copies of one reason)."""
    keys, order = {}, []
    for p in problems:
        m = _KEYED_PROBLEM.match(p)
        why = m.group(2) if m else p
        if why not in keys:
            keys[why] = []
            order.append(why)
        if m:
            keys[why].append(m.group(1))
    out = []
    for why in order:
        ks = keys[why]
        if len(ks) > shown:
            out.append(f"{len(ks)} issues ({', '.join(ks[:shown])} and {len(ks) - shown} more): {why}")
        else:
            out += [f"{k}: {why}" for k in ks] or [why]
    return "; ".join(out)


def _complete(name, adapted):
    if not adapted["fetch"]["complete"]:
        raise Incomplete(f"{name} fetch incomplete: {problems_text(adapted['fetch']['problems'])}")
    return adapted


class Engine:
    """One weekly report, replayed from the answers received so far.

    The steps are the weekly report's shared fetch plan, ported from the chain
    test's ``WeeklyRun``: the board listing, roster, Product Pages and release Feature
    gate; then waves of Jira fetches, each built from the last one's results. Each call
    of :meth:`ask` is one round: the answers it needs are used if they were received,
    else the round is asked for (:class:`NeedRound`)."""

    def stop(self, line):
        """The run's one-line failure result (posted as is)."""
        return {"status": "incomplete", "text": line}

    def __init__(self, state_dir, inputs, queries=None):
        self.dir, self.q = state_dir, queries or Queries()
        self.listed_only = set()  # Initiatives only listed: nothing fetched for them (fetch_release)
        self.answers = Answers(state_dir)
        self.today = inputs["today"]
        self.inputs = inputs
        self.work = os.path.join(state_dir, "work")
        os.makedirs(self.work, exist_ok=True)
        self.missing, self.left, self.read_cache = [], {}, {}
        self.schedule_evidence = {}  # release → what its unreadable schedule held
        self.read_tries = {}
        self.issue_index = {}  # key -> {"summary", "type"}, for the HTML report

    # -- rounds
    def ask(self, calls):
        """Answers for ``calls`` (``(tool, args, attempt)``), in order; NeedRound when any is missing."""
        got = [self.answers.get(request_key(t, a, n)) for t, a, n in calls]
        missing = [c for c, g in zip(calls, got, strict=True) if g is None]
        if missing:
            raise NeedRound(missing)
        return got

    # -- files for the bin/ scripts
    def write(self, name, data):
        out = os.path.join(self.work, name)
        with open(out, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        return out

    def read(self, name):
        with open(os.path.join(self.work, name), encoding="utf-8") as fh:
            return json.load(fh)

    def issues_file(self, name, adapted):
        return self.write(f"{name}_raw.json", {"issues": adapted["issues"]})

    def script(self, script, *args):
        run_script(script, *args)
        return args[list(args).index("--output") + 1]

    def take_left(self, *names):
        for name in names:
            self.missing += self.left.pop(name, [])

    # -- Jira paging, in lock-step rounds (the adapter's paging recipe)
    @staticmethod
    def _page_call(sent, kind, attempt):
        args = {"jql": sent, "max_results": ad.PAGE_SIZE}
        fields = ad.EXTRA_FIELDS.get(kind) or CHECKIN_FIELDS.get(kind, ())
        if fields:
            args["extra_fields"] = ", ".join(fields)
        return ("query_jira", args, attempt)

    def _read_calls(self, keys):
        """get_jira_issue(fields="issuelinks") for keys not read whole yet: attempt 1, then
        one retry of a failed or cut-off answer."""
        calls = []
        for key in dict.fromkeys(keys):
            if key in self.read_cache:
                continue
            calls.append(("get_jira_issue", {"issue_key": key, "fields": "issuelinks"},
                          self.read_tries.get(key, 1)))
        return calls

    def _take_reads(self, calls, answers):
        """File read answers; True when a read needs its retry (one more round)."""
        again = False
        for (_, args, attempt), text in zip(calls, answers, strict=True):
            key = args["issue_key"]
            page = as_page(text)
            failed = isinstance(page, dict)  # an error answer: no text to check
            whole = not failed and ad.issue_text_complete(ad.unwrap(page), key)
            if whole or attempt >= 2:
                # After its retry, an answer that is still cut off is kept: the adapter names
                # what is missing from it. A failed call is None ("get_jira_issue failed").
                self.read_cache[key] = None if failed else ad.unwrap(page)
            else:
                self.read_tries[key] = 2
                again = True
        return again

    def with_whole_values(self, pages, page_seqs=None, windows=None, newest_ok=None):
        """Each page with its shortened field values read whole (Jira paging step 7): one more
        round for the reads, each sent again once when it fails. A value still not read whole
        stays shortened, and the adapter makes its fetch incomplete. ``windows`` gives each closed
        sprint's velocity page its ``[start, end]``: a shortened sprint value is not read when the
        issue's resolution date, as the adapter parses it, proves it finished in that sprint
        (``ad.finished_in_window``); the adapter credits it by that date. An issue on two sprints'
        velocity pages is always read whole: its whole value names the one sprint it finished in, so
        it is never credited to both. A sprint value cut with its newest sprints kept
        (``ad.newest_sprints_kept``) already names the sprint the issue finished in: never read.
        ``newest_ok`` marks the pages (the stories) whose sprint value is only read for its newest
        sprints: a value cut at whole sprints is never read whole there (2026-12-21: one read per
        stories page doubled the rounds, and two unanswered reads dropped the release section).
        """
        page_seqs = page_seqs or [None] * len(pages)
        windows = windows or [None] * len(pages)
        newest_ok = newest_ok or [False] * len(pages)
        dated, pages_of = {}, {}
        for i, text in enumerate(pages):
            if windows[i] and isinstance(text, str):
                for b in ad.parse_page(ad.unwrap(text)).get("blocks") or []:
                    pages_of.setdefault(b["key"], set()).add(i)

        def by_date(i, text, n):
            lines = ad.unwrap(text).splitlines()
            m = _FIELD_LINE.match(lines[n])
            if newest_ok[i] and m and m.group(2) in ("customfield_10020", "Sprint") and ad.cut_at_whole_sprints(m.group(3)):
                return True
            if not (windows[i] and m and m.group(2) in ("customfield_10020", "Sprint")):
                return False
            if ad.newest_sprints_kept(m.group(3)):  # the finishing sprint is kept: nothing to read
                return True
            if i not in dated:  # the page's issues as the adapter parses them, never a summary's text
                blocks = ad.parse_page(ad.unwrap(text)).get("blocks") or []
                dated[i] = {b["key"]: b.get("resolutiondate") or b.get("resolved") for b in blocks}
            key = next((_BLOCK_KEY.match(lines[k]).group(1) for k in range(n, -1, -1) if _BLOCK_KEY.match(lines[k])),
                       None)
            return len(pages_of.get(key, ())) == 1 and ad.finished_in_window(dated[i].get(key), windows[i])
        wanted = [(i, n, call) for i, text in enumerate(pages) if isinstance(text, str)
                  for n, call in shortened_value_calls(ad.unwrap(text), page_seqs[i])
                  if not by_date(i, text, n)]
        if not wanted:
            return pages
        calls, got = [], {}
        for _, _, call in wanted:
            key = request_key(call[0], call[1], 1)
            first = self.answers.get(key)
            if first is not None and whole_value(call, first) is not None:
                got[key] = whole_value(call, first)
                continue
            attempt = 2 if first is not None else 1
            if attempt == 2:
                again = self.answers.get(request_key(call[0], call[1], 2))
                if again is not None:
                    got[key] = whole_value(call, again)  # None: still not whole after its retry
                    continue
            calls.append((call[0], call[1], attempt))
        if calls:  # one read per stored value, even when two pages name it
            raise NeedRound(list({request_key(*c): c for c in calls}.values()))
        out = list(pages)
        for i, n, call in wanted:
            value = got.get(request_key(call[0], call[1], 1))
            if value is None:
                continue
            lines = ad.unwrap(out[i]).splitlines()
            m = _FIELD_LINE.match(lines[n])
            lines[n] = f"{m.group(1)}{m.group(2)}: {value}"
            out[i] = "\n".join(lines)
        return out

    def wave(self, specs, reads=()):
        """Send ``specs`` (logical fetches; ``logical`` joins several into one) and ``reads``
        together; page every part in lock-step rounds; return the adapted fetches by
        logical name. A rank page that says more match goes on by key."""
        state, members = {}, {}
        for spec in specs:
            first = (f"({spec['jql']}) ORDER BY Rank ASC" if spec.get("order") == "rank"
                     else ad.page_jql(spec["jql"]))
            state[spec["name"]] = {"spec": spec, "slots": [{"project": None, "sent": first, "pages": [],
                                                            "retried": False, "done": False}]}
            members.setdefault(spec.get("logical") or spec["name"], []).append(spec["name"])
        pending_reads = list(reads)
        rank_more, adapted = set(), {}
        while True:
            open_slots = [(n, s) for n, st in state.items() for s in st["slots"] if not s["done"]]
            read_calls = self._read_calls(pending_reads)
            if not open_slots and not read_calls:
                break
            page_calls = [self._page_call(s["sent"], state[n]["spec"].get("kind", n), 2 if s["retried"] else 1)
                          for n, s in open_slots]
            answers = self.ask(page_calls + read_calls)
            if read_calls:
                self._take_reads(read_calls, answers[len(page_calls):])
            seqs = load_state(self.answers.dir).get("page_seqs", {})
            answers[:len(page_calls)] = self.with_whole_values(answers[:len(page_calls)],
                                                               [seqs.get(request_key(*c)) for c in page_calls],
                                                               [state[n]["spec"].get("window")
                                                                for n, _ in open_slots],
                                                               [state[n]["spec"].get("kind") == "stories"
                                                                for n, _ in open_slots])
            pending = {f"{n}/{s['project'] or 'other'}#{i}": {"jql": s["sent"], "page": as_page(answers[i]),
                                                              "retried": s["retried"]}
                       for i, (n, s) in enumerate(open_slots)}
            slots = dict(zip(pending, open_slots, strict=True))
            for key, decision in ad.paging_round(pending).items():
                name, slot = slots[key]
                page = pending[key]["page"]
                st = state[name]
                entry = (dict(page, jql=slot["sent"]) if isinstance(page, dict)
                         else {"text": page, "jql": slot["sent"]})
                if "retry" in decision:
                    slot["retried"] = True
                    continue
                if "split" in decision:
                    at = st["slots"].index(slot)
                    st["slots"][at:at + 1] = [{"project": p["project"], "sent": p["jql"], "pages": [],
                                               "retried": False, "done": False} for p in decision["split"]]
                    continue
                if "next" in decision and st["spec"].get("order") == "rank" and name not in rank_more:
                    rank_more.add(name)
                    slot["sent"], slot["retried"] = decision["next"], False
                    continue
                if "incomplete" in decision:
                    entry = dict(entry, incomplete=decision["incomplete"])
                slot["pages"].append(entry)
                if "next" in decision:
                    slot["sent"], slot["retried"] = decision["next"], False
                else:
                    slot["done"] = True
            finished = {}
            for lname, names in members.items():
                if lname not in adapted and all(sl["done"] for n in names for sl in state[n]["slots"]):
                    order = "rank" if any(state[n]["spec"].get("order") == "rank" and n not in rank_more
                                          for n in names) else "key"
                    parts = [{"project": sl["project"], "pages": sl["pages"]}
                             for n in names for sl in state[n]["slots"]]
                    finished[lname] = {"name": lname, "order": order, "parts": parts}
                    if any(state[n]["spec"].get("kind") == "stories" for n in names):
                        finished[lname]["sprint_newest_ok"] = True  # newest sprints are enough
                    windows = {tuple(state[n]["spec"].get("window") or ()) for n in names}
                    if len(windows) == 1 and () not in windows:  # one closed sprint's velocity
                        finished[lname]["sprint_window"] = list(windows.pop())
            adapted.update(ad.adapt_fetches(finished, self.roster) if finished else {})
        for lname, out in adapted.items():
            self.left[lname] = out["left_out"]
            for issue in out.get("issues") or []:
                if isinstance(issue, dict) and issue.get("key"):
                    self.issue_index[issue["key"]] = {
                        "summary": issue.get("summary") or "",
                        "type": ((issue.get("issue_type") or {}).get("name") or "") if isinstance(
                            issue.get("issue_type"), dict) else str(issue.get("issue_type") or "")}
        return adapted

    # -- inputs read once: board listing, roster, Product Pages
    def board_listing(self):
        call = ("list_jira_board_sprints", {"board_id": str(self.q.board_id), "max_results": 100}, 1)
        sprints, problem = parse_board_sprints(self.ask([call])[0])
        if problem:
            sprints, problem = parse_board_sprints(self.ask([call[:2] + (2,)])[0])
        self.board_problem = problem
        return sprints or []

    def ask_retrying(self, calls, ok, attempt=1):
        """Answers for ``calls`` (``(tool, args)``): each call whose answer is not ``ok`` is sent
        again once, and its second answer is used. ``ok(text)``, or ``ok(text, index)`` when the
        check depends on the call (an answer that must be for that call's release). ``attempt``:
        the first attempt's number, so a later read of the same call is a new request."""
        def is_ok(text, i):
            try:
                return ok(text, i)
            except TypeError:
                return ok(text)
        first = self.ask([(t, a, attempt) for t, a in calls])
        again = [i for i, text in enumerate(first) if not is_ok(text, i)]
        if not again:
            return first
        second = self.ask([(calls[i][0], calls[i][1], attempt + 1) for i in again])
        out = list(first)
        for i, text in zip(again, second, strict=True):
            out[i] = text
        return out

    @staticmethod
    def _roster_text(text):
        value = parse_json_answer(text)
        if isinstance(value, dict):
            if value.get("error") is not None:
                return None
            text = value.get("content") or value.get("text") or value.get("result")
        return text if isinstance(text, str) and text.strip() else None

    def read_roster(self):
        repo, path = self.q.roster

        def ok(text):
            roster = ad.parse_team_roster(self._roster_text(text) or "")
            return bool(roster.get("members"))
        text = self.ask_retrying([("github_file_content", {"repo": repo, "path": path})], ok)[0]
        roster = ad.parse_team_roster(self._roster_text(text) or "")
        if not roster.get("members"):
            raise Incomplete(f"team roster ({repo}: {path}) not readable")
        return roster

    def _pp(self, args):
        """One Product Pages listing page, sent again once when it fails or is not readable;
        None when the second answer is not readable either."""
        def readable(page):
            cursor = page.get("cursor", "") if isinstance(page, dict) else ""
            return (isinstance(page, dict) and isinstance(page.get("data"), list) and "cursor" in page
                    and (cursor is None or (isinstance(cursor, (str, int)) and not isinstance(cursor, bool)
                                            and str(cursor) != "")))
        page = parse_json_answer(self.ask([("list_product_pages_entities", args, 1)])[0])
        if not readable(page):
            page = parse_json_answer(self.ask([("list_product_pages_entities", args, 2)])[0])
            if isinstance(page, dict) and page.get("error") is not None:  # failed again: the lookup failed
                raise Incomplete(f"the call failed again after its retry: {' '.join(str(page['error']).split())}")
        return page if readable(page) else None

    def _pp_every_page(self, **filters):
        entities, seen, page = [], set(), self._pp(dict(filters))
        while True:
            if page is None:
                raise Incomplete("a Product Pages listing page still not readable after its retry")
            entities += page["data"]
            cursor = page["cursor"]
            if cursor is None:
                return entities
            if cursor in seen:
                raise Incomplete("a Product Pages listing cursor repeated")
            seen.add(cursor)
            page = self._pp(dict(filters, cursor=cursor))

    def schedules(self, candidates):
        """Each candidate release's milestones and the previous release's (scrum-context
        step 2): the milestone list, ``[]`` (not listed, no dates) or ``{"error": ...}``."""
        if not candidates:
            return {}
        try:
            products = [p for p in self._pp_every_page(kind="product", shortname="openshift")
                        if isinstance(p, dict) and p.get("shortname") == "openshift"]
            if len(products) != 1 or type(products[0].get("id")) is not int:
                raise Incomplete("no single OpenShift product with an integer id")
            releases = self._pp_every_page(kind="release", public_parent_id=products[0]["id"])
        except Incomplete as exc:
            return {r: {"error": str(exc)} for r in candidates}
        listed = {}
        for e in releases:
            name = str((e or {}).get("shortname") or "")
            m = re.fullmatch(r"openshift-(\d+\.\d+)", name)
            if m and type(e.get("id")) is int:
                listed[m.group(1)] = e["id"]
        needed, previous = set(candidates), {}
        for release in candidates:
            lower = [r for r in listed if sc.parse_version(r) < sc.parse_version(release)]
            if lower:
                previous[release] = max(lower, key=sc.parse_version)
                needed.add(previous[release])
        needed = sorted(needed, key=sc.parse_version)
        asked = [r for r in needed if r in listed]
        calls = [("browse_product_pages_schedule", {"entity_id": listed[r]}) for r in asked]
        out = {r: [] for r in needed if r not in listed}
        if not calls:
            return out
        # Answers are matched to calls by order, and all are the same tool, so each answer must
        # show it is that release's schedule; one that does not is asked for again once. So is
        # a candidate's schedule with tasks but no readable refinement milestone: caught while
        # Product Pages was being edited (2026-12-14), never used as is.
        first = dict(zip(asked, self.ask([(t, a, 1) for t, a in calls]), strict=True))
        out.update({r: release_schedule(first[r], r) for r in asked})
        again = {r for r in asked if isinstance(out[r], dict)}
        for r in candidates:
            # Unreadable, or refused (its retry may come back with tasks but no opening of its own):
            # the previous release is asked again too, as its "Main Branch Open for X.Y" may be it.
            if r in asked and (self._milestones_unreadable(r, out) or isinstance(out[r], dict)):
                again.add(r)
                if previous.get(r) in asked:
                    again.add(previous[r])
            elif r in asked and (out[r] == [] or self._branch_cut_missing(r, out)):
                # "No schedule found for entity" names no release, so it may be another call's answer
                # (2026-12-24 DM: once 5.3 joined the round, 5.2 was read as having no schedule, its
                # opening taken from 5.1's and its branch cut missing); a schedule without its own
                # "Main Branch Open for X.Y" may be short. Each is asked again once, alone.
                again.add(r)
        again = [r for r in asked if r in again]
        if again:
            # One call per round: an answer that names no release cannot be another call's.
            second = [self.ask([(calls[asked.index(r)][0], calls[asked.index(r)][1], 2)])[0] for r in again]
            held_back = []

            def take(r, text, result):
                if schedule_evidence(text) or not schedule_evidence(first[r]):
                    first[r] = text  # a retry that failed outright keeps the first answer's evidence
                out[r] = result

            for r, text in zip(again, second, strict=True):
                result = release_schedule(text, r)
                held = (isinstance(out[r], list) and out[r]) or (isinstance(out[r], dict) and schedule_evidence(first[r]))
                if result == [] and held:
                    continue  # tasks, then "no schedule": contradictory, so the task-bearing answer stays
                if isinstance(result, dict) and isinstance(out[r], list) and out[r]:
                    continue  # a retry that failed never replaces a schedule that held tasks
                if self._breaks_readable(r, result, out, candidates):
                    held_back.append((r, text, result))  # looked at again once the other retries are in
                    continue
                take(r, text, result)
            for r, text, result in held_back:
                # A later retry may have removed the dependency (its own opening now readable).
                if not self._breaks_readable(r, result, out, candidates):
                    take(r, text, result)
        for r in candidates:
            # Evidence only for a schedule still not usable: unreadable milestones, or an answer
            # refused (a cursor, a partial page) that still held tasks.
            if r in first and (self._milestones_unreadable(r, out) or self._branch_cut_missing(r, out)
                               or isinstance(out[r], dict)):
                evidence = schedule_evidence(first[r])
                if evidence:
                    self.schedule_evidence[r] = evidence
        return out

    @classmethod
    def _breaks_readable(cls, release, result, schedules, candidates):
        """Whether ``result`` for ``release`` would make a readable schedule unreadable, or lose a
        milestone it read (pencils down, branch cut): its own or a candidate's (one reading
        another's "Main Branch Open for X.Y")."""
        after = {**schedules, release: result}

        def milestones(c, got):
            found = sc.release_milestones(c, cls._usable(got)) if isinstance(got.get(c), list) else {}
            return {k for k in cls._KEPT_MILESTONES if found.get(k) is not None}
        return any(cls._milestones_readable(c, schedules) and (cls._milestones_unreadable(c, after)
                                                               or milestones(c, schedules) - milestones(c, after))
                   for c in dict.fromkeys([release, *candidates]))

    _KEPT_MILESTONES = ("dev_branch_opens", "pencils_down", "master_branch_open")

    @staticmethod
    def _usable(schedules):
        """The milestone lists with malformed dates dropped, as ``build_context`` cleans them (a bad
        date is an unreadable milestone, never a crash)."""
        return sc.clean_schedules({r: v for r, v in schedules.items() if isinstance(v, list)}, [])

    @classmethod
    def _milestones_readable(cls, release, schedules):
        """A readable "Development Branch opens": its own, or the previous release's "Main Branch Open
        for X.Y" (a release with no tasks of its own yet gets its opening from there)."""
        return (isinstance(schedules.get(release), list)
                and sc.release_milestones(release, cls._usable(schedules))["dev_branch_opens"] is not None)

    @staticmethod
    def _branch_cut_missing(release, schedules):
        """A schedule with tasks but no "Main (or Master) Branch Open for X.Y" of its own: the
        branch-cut sprint cannot be placed, so the release section is left out."""
        own = schedules.get(release)
        if not isinstance(own, list) or not own:
            return False
        return sc.release_milestones(release, Engine._usable(schedules))["master_branch_open"] is None

    @staticmethod
    def _milestones_unreadable(release, schedules):
        """A schedule with tasks but no readable "Development Branch opens" (nor the previous
        release's "Main Branch Open for X.Y"); a schedule with no tasks is "not scheduled yet"."""
        own = schedules.get(release)
        if not isinstance(own, list) or not own:
            return False
        return sc.release_milestones(release, Engine._usable(schedules))["dev_branch_opens"] is None

    # -- computations (ported from the chain test's WeeklyRun)
    def velocity_from(self, closed, hits, to_fetch, fetched, digest):
        files = []
        self.take_left(*[f"velocity_{s['number']}" for s in to_fetch])
        for s in to_fetch:
            out = fetched[f"velocity_{s['number']}"]
            if not out["fetch"]["complete"]:
                return None, f"velocity sprint {s['number']} fetch incomplete: {'; '.join(out['fetch']['problems'])}"
        for s in to_fetch:
            n = s["number"]
            meta = self.write(f"meta_{n}.json", {"sprint_id": int(s["id"]), "sprint_name": s["name"],
                                                 "sprint_start": s["start"].isoformat(),
                                                 "sprint_end": s["end"].isoformat()})
            files.append(self.script("transform-sprint-issues.py", "--input",
                                     self.issues_file(f"v{n}", fetched[f"velocity_{n}"]), "--sprint-meta", meta,
                                     "--today", self.today, "--output", os.path.join(self.work, f"v{n}.json")))
        fresh = {"sprints": []}
        if files:
            with open(self.script("compute-velocity.py", "--sprint-issues", *files, "--roster", self.roster_file,
                                  "--output", os.path.join(self.work, "velocity.json")), encoding="utf-8") as fh:
                fresh = json.load(fh)
        return cr.usable_velocity(vc.combine(closed, hits, fresh))

    def sprint_from(self, fetched, velocity, reason):
        cur = self.sprint_cur
        mode = cr.weekly_sprint_mode(cur)
        self.take_left("sprint_issues")
        try:
            adapted = _complete("sprint issue", fetched["sprint_issues"])
        except Incomplete as exc:
            self.missing.append({"what": cr.SPRINT_HEALTH, "why": str(exc)})
            return None
        links_complete, links_problems = True, []
        if mode == "mid-sprint":
            self.take_left("sprint_blocked")
            candidates = fetched["sprint_blocked"]
            problems = ad.attach_issue_links(adapted, {i["key"]: self.read_cache.get(i["key"])
                                                       for i in candidates["issues"]})
            links_complete = candidates["fetch"]["complete"] and not problems
            if not candidates["fetch"]["complete"]:
                problems = [f"blocked items fetch incomplete: {'; '.join(candidates['fetch']['problems'])}", *problems]
            links_problems = problems
        meta = self.write("meta.json", {"sprint_id": int(cur["id"]), "sprint_name": cur["name"],
                                        "sprint_start": cur["start"], "sprint_end": cur["end"]})
        out = self.script("transform-sprint-issues.py", "--input", self.issues_file("sprint", adapted),
                          "--sprint-meta", meta, "--today", self.today,
                          "--output", os.path.join(self.work, "sprint_issues.json"))
        with open(out, encoding="utf-8") as fh:
            issues = json.load(fh)
        return cr.sprint_health(issues, cur, self.today, mode, velocity, self.sprint_avail,
                                adapted["skipped_signals"], links_complete, velocity_reason=reason,
                                links_problems=links_problems, roster=self.roster, next_sprint=self.next_sprint)

    def spikes_from(self, tag, features_fetch, spikes_fetch, refinement_closed):
        _complete("refinement-sprint spikes", spikes_fetch)
        spikes = json.loads(json.dumps(spikes_fetch))
        problems = ad.attach_issue_links(spikes, {i["key"]: self.read_cache.get(i["key"]) for i in spikes["issues"]})
        if problems:
            raise Incomplete(f"spike links incomplete: {'; '.join(problems)}")
        self.take_left(*self.linked_batches)
        linked = {f["key"]: _empty_fetch("linked spikes") if f["key"] in self.listed_only else self.linked[f["key"]]
                  for f in features_fetch["issues"]}  # an Initiative only listed: no spikes fetched
        ad.attach_linked_spike_fetches(features_fetch, linked)
        _complete("features", features_fetch)
        all_linked = [i for fetch in linked.values() for i in fetch["issues"]]
        sprints = self.write(f"sprints_{tag}.json", {"refinement_sprint_closed": refinement_closed})
        features = self.script("transform-features.py", "--input", self.issues_file(f"features_{tag}", features_fetch),
                               "--output", os.path.join(self.work, f"features_{tag}.json"))
        out = self.script("transform-spikes.py", "--input", self.issues_file(f"spikes_{tag}", spikes),
                          "--linked-spikes", self.write(f"linked_raw_{tag}.json", {"issues": all_linked}),
                          "--features-file", features, "--epics-file", os.path.join(self.work, f"epics_{tag}.json"),
                          "--sprints-file", sprints, "--output", os.path.join(self.work, f"spikes_{tag}.json"))
        return self.read(f"features_{tag}.json"), self.read(os.path.basename(out))

    def epics_of(self, tag, part):
        self.take_left("epics")
        _complete("epics", part)
        self.script("transform-epics.py", "--input", self.issues_file(f"epics_{tag}", part),
                    "--output", os.path.join(self.work, f"epics_{tag}.json"))
        return self.read(f"epics_{tag}.json")

    def refinement_from(self, sec, f, data):
        tag = sec["release"]
        _complete("features", f)
        epics = self.epics_of(tag, data["epics"][tag])
        self.take_left("stories")
        mine = [i["key"] for i in data["epics"][tag]["issues"]]
        counts, why = cr.epic_issue_counts(data["fetched"].get("stories"), mine, data["all_epics"])
        self.take_left(data["names"]["ref_spikes"][tag])
        state = next((s.get("state") for s in self.listing
                      if str(s.get("id")) == str(sec["window"]["refinement_sprint"]["id"])), None)
        features, spikes = self.spikes_from(tag, f, data["fetched"][data["names"]["ref_spikes"][tag]],
                                            state == "closed")
        return cr.refinement_gaps(features, spikes, sec, state == "closed", epics=epics, epic_issue_counts=counts,
                                  week=self.ctx["current_sprint"]["week"], epic_issue_counts_why=why,
                                  epic_delivery_counts=None if counts is None else cr.epic_delivery_counts(
                                      data["fetched"].get("stories"), mine),
                                  test_plan_prs=self.test_plan_prs(cr.checked_and_listed(features, spikes, sec["phase"])[0],
                                                                   spikes, self.ctx["current_sprint"]["week"]))

    def issue_details(self, keys):
        """get_jira_issue (links and remote links) per key, a failed or cut-off answer sent
        again once; the text, or None when still not whole."""
        out, tries = {}, {}
        while True:
            calls = [("get_jira_issue", {"issue_key": k}, tries.get(k, 1)) for k in keys if k not in out]
            if not calls:
                return out
            for (_, args, attempt), text in zip(calls, self.ask(calls), strict=True):
                k, page = args["issue_key"], as_page(text)
                whole = not isinstance(page, dict) and ad.issue_text_complete(ad.unwrap(page), k)
                if whole or attempt >= 2:
                    out[k] = ad.unwrap(page) if whole else None
                else:
                    tries[k] = 2


    def test_plan_prs(self, features, spikes, week=None):
        """Per feature with an open test plan spike, ``{"spike", "pr", "why"}``: its test plan
        pull request, None when there is none, ``why`` when it could not be read or judged;
        ``"not_needed": True`` when a comment on the spike explains why no test plan is needed
        (the QE rule, 2026-12-21: a comment with the reason, never a label). One read round for
        the spikes. A test plan PR (:data:`TEST_PLAN_REPO`) linked to the spike or named in it
        is taken as it is, with no judgement (2026-12-21: the judgement round made the run
        longer); only a spike with no such PR and a comment that reads like "no test plan
        needed" (:data:`_NO_PLAN_HINT`) goes to chai-bot, in one ``judge`` result (nothing is
        written). Any other spike has no test plan PR yet. In the refinement sprint's first
        ``week`` nothing is checked or read (no PR is expected yet): ``{}``."""
        if week == 1:
            return {}
        spike_map = (spikes or {}).get("spike_map") or {}
        want = {}
        for f in (features or {}).get("features") or []:
            if f.get("status") == "Closed" or (f.get("type") and f["type"] not in cr.FEATURE_TYPES):
                continue
            s = spike_map.get(f.get("key")) or {}
            if s.get("test_plan_spike_key") and s.get("test_plan_spike_status") != "Closed":
                want[f["key"]] = (s["test_plan_spike_key"], f)
        if not want:
            return {}
        details = self.issue_details(sorted({tp for tp, _ in want.values()}))
        out, ask = {}, []
        for key, (tp, f) in want.items():
            text = details.get(tp)
            out[key] = {"spike": tp, "pr": None, "why": None if text is not None else "test plan spike not read"}
            if text is None:
                continue
            plans = [f"https://github.com/{r}/pull/{n}" for r, n in remote_pr_links(text) if r == TEST_PLAN_REPO]
            plans += [m.group(0) for m in _PR_URL.finditer(text) if m.group(1) == TEST_PLAN_REPO]
            if plans:
                out[key]["pr"] = plans[0]  # linked first, then named in the text
            elif (c := _COMMENTED.search(text)) and _NO_PLAN_HINT.search(text[c.start():]):
                ask.append((key, tp, f, sorted({m.group(0) for m in _PR_URL.finditer(text)}), text))
        if not ask:
            return out
        judgements = load_judgements(self.dir)
        # Each spike is asked once per run: a later release section asks only for its own spikes
        # (the answers are merged), and a spike asked but left unanswered is "not judged".
        asked_path = os.path.join(self.dir, JUDGE_ASKED_FILE)
        asked = set()
        if os.path.exists(asked_path):
            with open(asked_path, encoding="utf-8") as fh:
                asked = set(json.load(fh))
        missing = [a for a in ask if a[1] not in (judgements or {}) and a[1] not in asked]
        if missing:
            with open(asked_path, "w", encoding="utf-8") as fh:
                json.dump(sorted(asked | {a[1] for a in missing}), fh)
            raise NeedJudge({"status": "judge", "purpose": "test plan PRs (nothing is written)", "bugs": [
                {"key": tp, "summary": f"Test plan spike of {key} ({f.get('summary') or ''})", "customer_case": False,
                 "fields": [{"field": TEST_PLAN_PR, "name": "Test plan PR", "allowed": [*urls, NO_TEST_PLAN_PR, TEST_PLAN_NOT_NEEDED]}],
                 "bug_text": test_plan_brief(text)} for key, tp, f, urls, text in missing]})
        judgements = judgements or {}
        for key, tp, _, urls, _ in ask:
            entry = judgements.get(tp)
            j = entry.get(TEST_PLAN_PR) if isinstance(entry, dict) else None
            value = j.get("value") if isinstance(j, dict) else None
            if value not in (*urls, NO_TEST_PLAN_PR, TEST_PLAN_NOT_NEEDED) or j.get("sure") is not True:
                out[key]["why"] = "test plan PR not judged"  # unsure: never "no PR yet"
            elif value == TEST_PLAN_NOT_NEEDED:
                out[key]["not_needed"] = True
            elif value != NO_TEST_PLAN_PR:
                out[key]["pr"] = value
        return out

    def release_from(self, sec, f, data, velocity, reason):
        tag, window = sec["release"], sec["window"]
        self.take_left(data["names"]["features"][tag])
        _complete("features", f)
        epics = self.epics_of(tag, data["epics"][tag])
        epics_file = os.path.join(self.work, f"epics_{tag}.json")
        self.take_left("stories")
        stories = _complete("stories", data["stories"][tag])
        stories_file = self.script("transform-stories.py", "--input", self.issues_file(f"stories_{tag}", stories),
                                   "--today", self.today, "--output", os.path.join(self.work, f"stories_{tag}.json"))
        bugs_name = data["names"]["bugs"][tag]
        self.take_left(bugs_name)
        bugs = _complete("bugs", data["fetched"][bugs_name])
        bugs_file = self.script("transform-bugs.py", "--input", self.issues_file(f"bugs_{tag}", bugs),
                                "--today", self.today, "--output", os.path.join(self.work, f"bugs_{tag}.json"))
        # Feature work ends at pencils down (release-planning: timeline risk is measured against it),
        # so capacity counts the sprints through it, the same end as the Features section's
        # development sprints; branch cut when it is not known. The scope total is feature work
        # too: run-checks counts a bug only through its linked active feature, so it shares the
        # feature's window.
        end = cr.development_end({"window": window})
        entries = cr.development_capacity_sprints({"window": window}, self.release_results[tag]["sprint_availability"])
        capacity = cr.release_capacity(velocity, entries, self.today)
        self.take_left(data["names"]["ref_spikes"][tag])
        features, spikes = self.spikes_from(tag, f, data["fetched"][data["names"]["ref_spikes"][tag]], True)
        args = ["--features", self.write(f"planning_features_{tag}.json", cr.planning_features(features, spikes, sec["phase"])),
                "--epics", epics_file,
                "--stories", stories_file, "--bugs", bugs_file, "--roster", self.roster_file,
                "--remaining-sprints", str(capacity["remaining_sprints"]),
                "--availability", capacity["availability_csv"],
                "--version", tag, "--today", self.today, "--first-sprint", str(window["refinement_sprint"]["number"]),
                "--pencils-down", str(end), "--focus-priorities", "Blocker,Critical,Major",
                "--include-lower-when", "Refinement", "--no-hidden-scope-estimate",
                "--output", os.path.join(self.work, f"checks_{tag}.json")]
        if velocity is not None:
            args += ["--velocity-file", self.write("release_velocity.json",
                                                   {"team_velocity": velocity, "sprint_count": 3})]
        checks = self.read(os.path.basename(self.script("run-checks.py", *args)))
        self.take_left("blocks")
        blocks, keys = data["fetched"].get("blocks"), set(data["block_keys"][tag])
        links, unread = None, []
        problems = [f"block candidates fetch incomplete: {'; '.join(blocks['fetch']['problems'])}"] if blocks else []
        if not keys:
            links, problems = {}, []
        elif blocks and blocks["fetch"]["complete"]:
            candidates = [i for i in json.loads(json.dumps(blocks["issues"])) if i["key"] in keys]
            part = {"issues": candidates, "fetch": dict(blocks["fetch"])}
            problems = ad.attach_issue_links(part, {i["key"]: self.read_cache.get(i["key"]) for i in candidates})
            unread = sorted({p.split(":")[0] for p in problems})
            links = {i["key"]: extract_blocked_by(i) for i in candidates if i["key"] not in unread}
        return cr.release_health(checks, sec, capacity, cr.rank_order_available(f), reason,
                                 features=features, epics=epics, spikes=spikes,
                                 stories=self.read(f"stories_{tag}.json"), links=links,
                                 links_unread=unread, current_sprint_number=self.ctx["current_sprint"]["number"],
                                 links_problems=problems, today=self.today,
                                 members=contributors(self.roster))

    # -- the report
    def run(self):
        """The report: ``{"status": "report", "text"}`` or ``{"status": "incomplete", "text"}``.
        Raises NeedRound while answers are missing."""
        q = self.q
        # Round 1: everything that needs nothing else (one tool round).
        ws_call = (("github_file_content", {"repo": q.workstreams[0], "path": q.workstreams[1]}, 1)
                   if q.workstreams and q.bug_queries else None)
        self.ask([("list_jira_board_sprints", {"board_id": str(q.board_id), "max_results": 100}, 1),
                  ("github_file_content", {"repo": q.roster[0], "path": q.roster[1]}, 1),
                  ("list_product_pages_entities", {"kind": "product", "shortname": "openshift"}, 1),
                  self._page_call(ad.page_jql(q.gate), "feature_gate", 1)] + ([ws_call] if ws_call else []))
        self.listing = self.board_listing()
        try:
            self.roster = self.read_roster()
        except Incomplete as exc:
            self.roster, self.roster_problem = None, str(exc)
        roster = self.roster or {"members": [], "contacts": []}
        self.roster_file = self.write("roster.json", {"members": roster["members"], "contacts": roster["contacts"]})
        fetched = self.wave([{"name": "feature_gate", "kind": "feature_gate", "jql": q.gate}])
        gate_fetch = fetched["feature_gate"]
        self.take_left("feature_gate")
        gate = cr.release_feature_gate(gate_fetch)
        candidates = gate["releases"]
        base = {"today": self.today, "board_id": q.board_id, "schedules": self.schedules(candidates),
                "sprints": self.listing}
        for key in ("absences", "absence_window", "engineer_count", "events"):
            if self.inputs.get(key) is not None:
                base[key] = self.inputs[key]
        self.ctx = sc.build_context(base)
        # Sprint health shows the ending sprint until it is closed on the board (its final
        # figures); release sections follow the date.
        sprint_ctx = sc.build_context(dict(base, report_ending_sprint=True))
        self.sprint_cur = sprint_ctx["current_sprint"]
        self.sprint_avail = sprint_ctx["current_sprint_availability"]
        following = sprint_ctx.get("next_sprint")
        self.next_sprint = ({"name": following.get("name"), "availability": sprint_ctx.get("next_sprint_availability")}
                            if isinstance(following, dict) else None)
        self.release_results = {r: sc.build_context(dict(base, release=r)) for r in candidates}
        windows = [result["release"] for result in self.release_results.values()]
        sections, missing = cr.select_sections(self.ctx, windows, gate)
        for m in missing:  # what the unreadable schedule held, so the report alone shows it
            release = m["what"][:-len(" release section")] if m["what"].endswith(" release section") else None
            if self.schedule_evidence.get(release):
                m["why"] = with_evidence(m["why"], self.schedule_evidence[release])
        self.missing += missing
        cur = self.sprint_cur
        has_sprint = isinstance(cur, dict) and bool(cur.get("id"))
        number = cur.get("number") if isinstance(cur, dict) else None
        closed = sc.last_closed_sprints(self.listing, q.board_id, number) if number is not None else []
        digest = vc.roster_digest(roster)
        hits, to_fetch = vc.plan(closed, None, q.board_id, digest)
        mode = cr.weekly_sprint_mode(cur) if has_sprint else None
        releases = [s for s in sections if s["kind"] != cr.REFINEMENT]
        many = len(sections) > 1
        names = {"features": {}, "bugs": {}, "ref_spikes": {}}

        def named(base_name, tag):
            names[base_name][tag] = f"{base_name}_{tag}" if many else base_name
            return names[base_name][tag]
        # Wave 1: velocity, sprint issues and blocked candidates, each release's rank-ordered
        # features page and bugs, refinement-sprint spikes.
        specs = ([{"name": f"velocity_{s['number']}", "kind": "velocity", "jql": q.sprint(s["id"]),
                   "window": [s["start"].isoformat(), s["end"].isoformat()]}
                  for s in to_fetch] if self.roster else [])
        if has_sprint:
            specs.append({"name": "sprint_issues", "kind": "sprint_issues", "jql": q.sprint(cur["id"])})
        if mode == "mid-sprint":
            specs.append({"name": "sprint_blocked", "kind": "sprint_blocked", "jql": q.blocked(cur["id"])})
        for sec in releases:
            tag = sec["release"]
            specs.append({"name": named("features", tag), "kind": "features", "order": "rank",
                          "jql": q.features.format(release=tag)})
            specs.append({"name": named("bugs", tag), "kind": "bugs", "jql": q.bugs.format(release=tag)})
        for sec in sections:
            ref = sec["window"]["refinement_sprint"]
            specs.append({"name": named("ref_spikes", sec["release"]), "kind": "spikes",
                          "jql": q.ref_spikes(ref["id"])})
        # An In Progress Initiative is checked only once refined (a spike blocks it): one small
        # query each, in this wave, so the Initiatives only listed on the page (ongoing work such
        # as Z-stream releases, with years of stories) are never fetched further (2026-12-21).
        init_checks = sorted({i["key"] for sec in releases for i in cr.gate_features(gate_fetch, sec["release"])["issues"]
                              if cr.initiative_needs_spike_check(i)}, key=cr._key_number)
        specs += [{"name": f"initiative_spikes_{k.replace('-', '_')}", "kind": "spikes",
                   "jql": ad.linked_spikes_jql([k])} for k in init_checks]
        # The Bugs section: small queries in this same wave (no round of their own), all optional.
        specs += [{"name": n, "kind": "bugs" if n.startswith("cve_") else "triage", "jql": j}
                  for n, j in q.bug_queries.items()]
        fetched = self.wave(specs)
        if self.roster:
            velocity, reason = self.velocity_from(closed, hits, to_fetch, fetched, digest)
        else:
            velocity, reason = None, self.roster_problem
        sprint_ok = has_sprint and fetched["sprint_issues"]["fetch"]["complete"]
        reads = [i["key"] for i in fetched["sprint_blocked"]["issues"]] if mode == "mid-sprint" and sprint_ok else []
        for sec in sections:
            spikes = fetched[names["ref_spikes"][sec["release"]]]
            reads += [i["key"] for i in spikes["issues"]] if spikes["fetch"]["complete"] else []
        week = fetched.get("bugs_week")
        bug_reads = ([i["key"] for i in week["issues"]][:BUG_READS] if week and week["fetch"]["complete"] else [])
        reads += bug_reads  # each one's newest triage comment: triaged this week, what it left
        feats = {}
        for sec in sections:
            tag = sec["release"]
            feats[tag] = (cr.gate_features(gate_fetch, tag) if sec["kind"] == cr.REFINEMENT
                          else fetched[names["features"][tag]])
        # Wave 2: one release epics fetch, the decision 0024 epics, the spikes blocking each
        # feature, and the links of the blocked candidates and refinement-sprint spikes.
        checks = {k: fetched[f"initiative_spikes_{k.replace('-', '_')}"] for k in init_checks}
        refined = {k for k, x in checks.items() if not x["fetch"]["complete"] or x["issues"]}  # unknown: kept
        self.take_left(*[f"initiative_spikes_{k.replace('-', '_')}" for k in init_checks])
        self.listed_only = {i["key"] for f in feats.values() for i in f["issues"]
                            if not cr.initiative_fetched(i, refined)}
        keys_by_rel = {t: [i["key"] for i in f["issues"] if i["key"] not in self.listed_only]
                       for t, f in feats.items() if f["fetch"]["complete"]}
        all_keys = sorted(set().union(*keys_by_rel.values()), key=cr._key_number) if keys_by_rel else []
        chunks = [all_keys[n:n + EPIC_KEY_BATCH] for n in range(0, len(all_keys), EPIC_KEY_BATCH)]
        specs = [{"name": f"epics_{n + 1}" if n else "epics", "logical": "epics", "kind": "epics",
                  "jql": q.epics(chunk)} for n, chunk in enumerate(chunks)]
        specs.append({"name": "field_epics", "kind": "field_epics", "jql": q.field_epics})
        linked_chunks, seen = [], set()
        for t in keys_by_rel:
            mine = [k for k in keys_by_rel[t] if k not in seen]
            seen.update(mine)
            linked_chunks += [mine[n:n + ad.LINKED_SPIKE_BATCH] for n in range(0, len(mine), ad.LINKED_SPIKE_BATCH)]
        self.linked_batches = {"linked" if n == 0 else f"linked_{n + 1}": chunk
                               for n, chunk in enumerate(linked_chunks)}
        specs += [{"name": name, "kind": "spikes", "jql": ad.linked_spikes_jql(chunk)}
                  for name, chunk in self.linked_batches.items()]
        more = self.wave(specs, reads=reads)
        parts = cr.partition_epics(more.get("epics"), keys_by_rel)
        epic_keys = {t: [i["key"] for i in part["issues"]] for t, part in parts.items()}
        # Wave 3: the stories, the block candidates, the epic-field parents not already read,
        # and the links of the linked spikes not read yet.
        all_epics = list(dict.fromkeys(k for t in epic_keys for k in epic_keys[t]))
        specs = []
        if all_epics:
            specs.append({"name": "stories", "kind": "stories", "jql": q.stories(all_epics)})
        block_keys = {s["release"]: keys_by_rel.get(s["release"], []) + epic_keys.get(s["release"], [])
                      for s in releases}
        all_block = list(dict.fromkeys(k for t in block_keys for k in block_keys[t]))
        if all_block:
            specs.append({"name": "blocks", "kind": "blocks",
                          "jql": f"key in ({', '.join(all_block)}) AND issueLinkType = \"is blocked by\""})
        field_parents = sorted({i["parent"]["key"] for i in more["field_epics"]["issues"]
                                if (i.get("parent") or {}).get("key")}, key=cr._key_number)
        reuse_from = [f for f in feats.values() if f["fetch"]["complete"]] + [gate_fetch]
        reused, to_read = cr.reuse_parents(field_parents, reuse_from)
        parent_chunks = [to_read[n:n + PARENT_KEY_BATCH] for n in range(0, len(to_read), PARENT_KEY_BATCH)]
        for n, chunk in enumerate(parent_chunks):
            specs.append({"name": "parents" if n == 0 else f"parents_{n + 1}", "kind": "parents",
                          "jql": f"key in ({', '.join(chunk)})"})
        spike_reads = [i["key"] for name in self.linked_batches for i in more[name]["issues"]
                       if i["key"] not in self.read_cache]
        later = self.wave(specs, reads=spike_reads) if specs or spike_reads else {}
        self.linked = {}
        for name, chunk in self.linked_batches.items():
            self.linked.update(ad.split_linked_spikes(chunk, more[name], self.read_cache))
        stories = cr.group_stories(later.get("stories", _empty_fetch("stories")), epic_keys)
        # Wave 4: the links of the block candidates.
        if later.get("blocks") and later["blocks"]["fetch"]["complete"]:
            self.wave([], reads=[i["key"] for i in later["blocks"]["issues"]])
        if has_sprint:
            sprint = self.sprint_from(fetched, velocity, reason)
        else:
            sprint = None
            self.missing.append({"what": cr.SPRINT_HEALTH, "why": (
                self.board_problem or "current sprint not on the board yet")})
        data = {"fetched": {**fetched, **later}, "epics": parts, "stories": stories, "names": names,
                "all_epics": all_epics, "block_keys": block_keys}
        computed = []
        for sec in sections:
            try:
                f = feats.get(sec["release"])
                if f is None:
                    raise Incomplete("features fetch incomplete")
                computed.append(self.refinement_from(sec, f, data) if sec["kind"] == cr.REFINEMENT
                                else self.release_from(sec, f, data, velocity, reason))
            except Incomplete as exc:
                self.missing.append({"what": f"{sec['release']} release section", "why": str(exc)})
        self.take_left("field_epics", *[f"parents_{n + 1}" if n else "parents" for n in range(len(parent_chunks))])
        batches = ([reused] if reused else []) + [
            {"keys": chunk, "result": later[f"parents_{n + 1}" if n else "parents"]}
            for n, chunk in enumerate(parent_chunks)]
        gaps = cr.epic_field_gaps(more["field_epics"], batches)
        bugs = self.bug_section(fetched, bug_reads, ws_call) if q.bug_queries else None
        scrum_master = self.inputs.get("scrum_master")
        mentions = self.mentions(sprint, computed, gaps, scrum_master)
        failure = cr.sprint_health_failure(sprint, self.missing)
        if failure is not None:
            return {"status": "incomplete", "text": failure}
        report = cr.build_report(sprint, computed, self.missing, mentions, team_owner=scrum_master, epic_gaps=gaps,
                                 attached=True, bug_lines=(bugs or {}).get("lines"))
        views = [sec["view"] for sec in computed if sec.get("view")]
        page = html_report.render(report, sprint, computed, gaps, self.issue_index, self.today,
                                  features=views or None, bugs=bugs)
        return {"status": "report", "text": weekly_post(report, self.today), "html": page}

    def bug_section(self, fetched, reads, ws_call):
        """The Bugs section (``_bug_rules.weekly_bug_lists``) from this run's bug queries and reads.
        Never stops the report: a query not read whole leaves its list out (said on the page and
        in the post), and anything unexpected leaves the section out with the reason."""
        try:
            leads = {}
            if ws_call:
                text = self._roster_text(self.ask([ws_call])[0]) or ""
                leads = br.parse_workstreams(text)
            roster_names = {br.normalize_name(c["display_name"]) for c in (self.roster or {}).get("contacts", [])}
            got = {}
            for name in self.q.bug_queries:
                f = fetched.get(name) or _empty_fetch(name)
                problem = None if f["fetch"]["complete"] else "; ".join(f["fetch"]["problems"]) or "not read whole"
                issues = [dict(page_bug(i), duedate=i.get("duedate") or "") for i in f["issues"]]
                got[name] = {"issues": [] if problem else issues, "problem": problem}
            texts = {k: self.read_cache.get(k) for k in reads}
            # A read still cut off after its retry: a triage comment in its kept text counts; with
            # none, the bug is unread (listed in the note), never silently in neither list. A read
            # naming another issue is unread too: its comment is not on this bug.
            texts = {k: None if t is not None and (ad.issue_key_of(t) != k or (
                         not ad.issue_text_complete(t, k) and br.newest_record(t) is None)) else t
                     for k, t in texts.items()}
            out = br.weekly_bug_lists(got, texts, roster_names, leads, self.today, JIRA_BROWSE)
            if ws_call and not leads:
                out["left_out"].append("team leads: about/workstreams.md could not be read")
            self.missing += [{"what": "Bugs section", "why": why} for why in out["left_out"]]
            return out
        except Exception as exc:  # noqa: BLE001 — the rest of the report is still posted
            self.missing.append({"what": "Bugs section", "why": f"{type(exc).__name__}: {exc}"})
            return None

    def mentions(self, sprint, computed, gaps, scrum_master):
        """Slack mentions for the report's owners who are on the roster: one
        ``resolve_identity`` round by roster email. Others stay plain names."""
        owners = report_owners(sprint, computed, gaps, scrum_master)
        from _jira_transforms import normalize_name
        contacts = {normalize_name(c["display_name"]): c for c in (self.roster or {}).get("contacts", [])}
        emails = {o: contacts[normalize_name(o)]["email"] for o in sorted(owners)
                  if normalize_name(o) in contacts and contacts[normalize_name(o)].get("email")}
        if not emails:
            return {}
        calls = [("resolve_identity", {"identifier": e}) for e in emails.values()]
        answers = self.ask_retrying(calls, lambda t, i: identity_answered(t, calls[i][1]["identifier"]))
        out = {}
        for (owner, email), text in zip(emails.items(), answers, strict=True):
            mention = identity_mention(text, email)
            if mention:
                out[owner] = mention
        return out


def identity_answered(text, identifier):
    """A resolve_identity answer for ``identifier`` (a person found or not found), not a
    failed call. Answers are matched to calls by order, so the answer must name the
    identifier it was asked for: one made out of order is another person's."""
    value = parse_json_answer(text)
    given = value.get("input") if isinstance(value, dict) else None
    asked = given.get("identifier") if isinstance(given, dict) else None
    return (isinstance(value, dict) and value.get("error") is None
            and value.get("status") in ("ok", "not_found")
            and isinstance(asked, str) and asked.strip().casefold() == identifier.strip().casefold())


def identity_mention(text, identifier):
    """The Slack mention in a resolve_identity answer for ``identifier``, or None."""
    if not identity_answered(text, identifier):
        return None
    mention = parse_json_answer(text).get("slack_mention")
    return mention if isinstance(mention, str) and re.fullmatch(r"<@[UW][A-Z0-9]+>", mention) else None


def report_owners(sprint, computed, gaps, scrum_master=None):
    """Everyone the report names as an owner: sprint and section items, epic-field gaps, and
    the Scrum Master (team items) when one is set."""
    parts = ([sprint] if sprint else []) + computed
    owners = {i["owner"] for part in parts for i in part["items"] if i.get("owner")}
    owners |= {epic["owner"] for epic in gaps["epics"] if epic["owner"]}
    if scrum_master:
        owners.add(scrum_master)
    return owners


THREAD_DETAILS, THREAD_BREAK = "---THREAD_DETAILS---", "---THREAD_BREAK---"


FRIDAY_HEADS_UP = ("Fix your items before Monday: this report is sent again Monday morning and shown at the "
                   "OpenShift Edge CI and Release Sync meeting.")


def weekly_post(report, today=None):
    """What the weekly report posts in Slack: the top post (sprint health and each release in
    progress), and in its thread the bug lines (counts and who acts) and the CC line naming
    everyone with items. Each section's detail is in the HTML report attached after it.
    On a Friday the same report is a heads-up before Monday's re-send: a siren title and the
    :data:`FRIDAY_HEADS_UP` line under it, everything else unchanged."""
    status = [line for line in report.get("status_lines") or [] if line]
    top = report["top_post_text"]
    if today is not None and dt.date.fromisoformat(str(today)[:10]).weekday() == 4:
        first, _, rest = top.partition("\n")
        first = "🚨 " + first.replace("*Edge weekly health", "*Friday heads-up · Edge weekly health", 1)
        top = "\n".join(filter(None, (first, FRIDAY_HEADS_UP, rest)))
    return thread_marked(top, (["\n".join(status)] if status else []) + list(report.get("cc") or []))


def thread_marked(top_post, replies):
    """One text the scheduler posts as a top post and its thread replies."""
    if not replies:
        return top_post
    return f"{top_post}\n{THREAD_DETAILS}\n" + f"\n{THREAD_BREAK}\n".join(replies)


# ---------------------------------------------------------------- entry point


RUN_FILES = (STATE_FILE, "inputs.json", "answers", "work", "judgements.json", "judge_asked.json")


def step(state_dir, compact_obj=None, inputs=None, queries=None, mode=None, loaded=None, pages=None,
         judgements=None):
    """One turn of the loop: file the last round's results (``compact_obj``, and the values
    ``loaded`` by handle), then return the next round, the report, or the reason it cannot
    be posted. Called with ``inputs`` and no results, it starts a new run: an earlier run's
    rounds and answers in ``state_dir`` are removed. ``judgements`` (bug triage): chai-bot's
    answer to a ``judge`` result, a JSON object keyed by bug key."""
    os.makedirs(state_dir, exist_ok=True)
    if inputs is not None and compact_obj is None and loaded is None and pages is None and judgements is None:
        for name in RUN_FILES:
            path = os.path.join(state_dir, name)
            if os.path.isdir(path):
                shutil.rmtree(path)
            elif os.path.exists(path):
                os.remove(path)
    inputs_file = os.path.join(state_dir, "inputs.json")
    if inputs is not None and mode:
        inputs = dict(inputs, mode=mode)
    if inputs is not None and not isinstance(inputs.get("started_at"), (int, float)):
        inputs = dict(inputs, started_at=time.time())  # the triage task's time budget counts from here
    if inputs is not None:
        with open(inputs_file, "w", encoding="utf-8") as fh:
            json.dump(inputs, fh)
    with open(inputs_file, encoding="utf-8") as fh:
        inputs = json.load(fh)
    if compact_obj is not None or loaded is not None or pages is not None:
        try:
            load_round(state_dir, compact_obj, loaded, pages)
        except StateError as exc:
            redo = redo_round(state_dir, str(exc))
            if redo is None:
                head = _not_posted(inputs)
                if inputs.get("mode") == "triage" and any(r["tool"] in JIRA_WRITES for rnd in
                                                          load_state(state_dir)["rounds"] for r in rnd["requests"]):
                    head = ("Bug triage stopped after Jira writes were requested: some may have been made, and "
                            "their results could not be checked (check the bugs in Jira; the writes are never "
                            "sent again automatically)")
                return {"status": "incomplete", "text": f"{head}: {exc}"}
            return redo
    if judgements is not None:
        if isinstance(judgements, str):
            try:
                judgements = json.loads(judgements)
            except ValueError:
                judgements = {}
        merged = dict(load_judgements(state_dir) or {}, **(judgements if isinstance(judgements, dict) else {}))
        with open(os.path.join(state_dir, JUDGEMENTS_FILE), "w", encoding="utf-8") as fh:
            json.dump(merged, fh)  # merged: a later section's answers keep the earlier ones
    mode = mode or inputs.get("mode") or "weekly"
    engine = {"checkin": CheckinEngine, "triage": TriageEngine}.get(mode, Engine)
    try:
        return engine(state_dir, inputs, queries).run()
    except NeedJudge as need:
        return need.request
    except NeedRound as need:
        out = new_round(state_dir, need.requests)
        if getattr(need, "texts", None):
            out["texts"] = need.texts
        return out


# ---------------------------------------------------------------- the sprint-end check-in

CHECKIN_FILTER = 104882
CHECKIN_PROJECTS = ("OCPEDGE", "USHIFT", "OCPBUGS")
# The check-in's page fields: story points for the page, and ``project`` (Jira sets it on every
# issue) so a page without it was made without the request's extra_fields (sprint_page_gap). The
# no-open-sprint fetch reads the Sprint field instead.
CHECKIN_FIELDS = {"checkin": ("customfield_10028", "project"),
                  "checkin_sprint": ("customfield_10028", "customfield_10020")}
NOT_CODE_REPOS = {"openshift-eng/edge-context"}  # decisions and documentation, not code
_PR_URL = re.compile(r"https://github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)\b")
JIRA_BROWSE = "https://redhat.atlassian.net/browse/"
JIRA_SEARCH = "https://redhat.atlassian.net/issues/?jql="


def is_done(issue):
    """Done: Closed; an OCPBUGS issue also when Verified or Release Pending (QE decides; Release
    Pending counts as done, as in the report)."""
    status = ((issue.get("status") or {}).get("name") or "").strip()
    return status == "Closed" or (issue["key"].startswith("OCPBUGS-") and status in ("Verified", "Release Pending"))


def remote_pr_links(text):
    """The GitHub pull requests among ``get_jira_issue``'s Remote Links: ``[(repo, number)]``."""
    out, inside = [], False
    for line in (text or "").splitlines():
        if re.fullmatch(r"\s*Remote Links:\s*", line):
            inside = True
            continue
        if inside:
            if not line.startswith("- "):
                break
            m = _PR_URL.search(line)
            if m and (m.group(1), int(m.group(2))) not in out:
                out.append((m.group(1), int(m.group(2))))
    return out


def create_meta_components(text):
    """Component names from ``get_jira_create_meta(..., field_names="components")``, or None."""
    names, inside = [], False
    for line in (ad.unwrap(text) if isinstance(text, str) else "").splitlines():
        if re.match(r"- .*\[components\]", line):
            inside = True
            continue
        if inside:
            m = re.match(r"  - (.+?) \(id: [^)]*\)\s*$", line)
            if not m:
                break
            names.append(m.group(1))
    return names or None


def slack_text(value):
    """Jira text for a Slack message: ``&``, ``<`` and ``>`` escaped, so a summary cannot make
    a link or a special mention (``<!channel>``). Links and mentions are added unescaped."""
    return str(value or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def pr_answer_for(value, repo, number):
    """Whether a github_pr_checks answer is a whole one for ``repo`` #``number``. Answers are
    matched to calls by order, so it must name the pull request it was asked for: one made
    out of order is another pull request's state."""
    if not (isinstance(value, dict) and value.get("status") == "ok"):
        return False
    try:
        same_number = int(value.get("pr_number")) == int(number)
    except (TypeError, ValueError):
        return False
    return same_number and str(value.get("repo") or "").casefold() == str(repo).casefold()


class CheckinEngine(Engine):
    """The sprint-end check-in (the day check, the record and posting stay with the
    coordinator): the ending sprint's team tickets that look finished, were never started, are
    still in progress or weren't checked, its unfinished tickets with no owner, OCPEDGE tickets in
    progress in no open sprint, and OCPEDGE epics and tickets with no component (with a suggested
    one), as the top post, its CC line and the HTML page. It changes nothing in Jira. Every Jira
    fetch is mandatory: one still failing after its retry stops the check-in with that fetch and
    its error."""

    def team_base(self, project, sprint_id, emails):
        quoted = ", ".join(f'"{e}"' for e in emails)
        return (f"filter = {CHECKIN_FILTER} AND project = {project} AND sprint = {sprint_id} "
                f"AND assignee in ({quoted}) AND issuetype not in subTaskIssueTypes()")

    def run(self):
        q = self.q
        meta_call = ("get_jira_create_meta", {"project_key": "OCPEDGE", "issue_type": "Epic",
                                              "field_names": "components"}, 1)
        self.ask([("list_jira_board_sprints", {"board_id": str(q.board_id), "max_results": 100}, 1),
                  ("github_file_content", {"repo": q.roster[0], "path": q.roster[1]}, 1), meta_call])
        listing = self.board_listing()
        if self.board_problem:
            return self.stop(f"Sprint-end check-in not posted: {self.board_problem}")
        active = [s for s in sc.board_sprints(listing, q.board_id) if str(s.get("state")).lower() == "active"]
        if len(active) != 1:
            return self.stop(f"Sprint-end check-in not posted: the board has {len(active)} active sprints of its own.")
        sprint = active[0]
        try:
            self.roster = self.read_roster()
        except Incomplete as exc:
            return self.stop(f"Sprint-end check-in not posted: {exc}")
        members = self.roster["members"]
        emails = [m["username"] for m in members if "@" in (m.get("username") or "")]
        components = create_meta_components(self.ask([meta_call])[0])
        sid = sprint["id"]
        specs = []
        for p in CHECKIN_PROJECTS:
            base = self.team_base(p, sid, emails)
            specs.append({"name": f"not_started_{p}", "kind": "checkin", "jql": f'{base} AND statusCategory = "To Do"'})
            specs.append({"name": f"candidates_{p}", "kind": "checkin",
                          "jql": f'{base} AND statusCategory = "In Progress" AND (issuetype in (Story, Task, Spike) '
                                 'OR (project = OCPEDGE AND issuetype = Bug))'})
            specs.append({"name": f"in_progress_{p}", "kind": "checkin",
                          "jql": f'{base} AND statusCategory = "In Progress"'
                                 + (" AND status != Verified" if p == "OCPBUGS" else "")})
            specs.append({"name": f"unassigned_{p}", "kind": "checkin",
                          "jql": f"filter = {CHECKIN_FILTER} AND project = {p} AND sprint = {sid} AND assignee is EMPTY "
                                 "AND statusCategory != Done AND issuetype not in subTaskIssueTypes()"
                                 + (" AND status not in (Verified, Closed)" if p == "OCPBUGS" else "")})
        quoted = ", ".join(f'"{e}"' for e in emails)
        specs.append({"name": "no_open_sprint", "kind": "checkin_sprint",
                      "jql": f'filter = {CHECKIN_FILTER} AND project = OCPEDGE AND assignee in ({quoted}) '
                             'AND statusCategory = "In Progress" AND (sprint is EMPTY OR sprint not in openSprints()) '
                             'AND issuetype != Epic AND issuetype not in subTaskIssueTypes()'})
        specs.append({"name": "epics_no_component", "kind": "checkin",
                      "jql": f'filter = {CHECKIN_FILTER} AND project = OCPEDGE AND issuetype = Epic '
                             f'AND statusCategory = "In Progress" AND component is EMPTY AND assignee in ({quoted})'})
        specs.append({"name": "issues_no_component", "kind": "checkin",
                      "jql": f"filter = {CHECKIN_FILTER} AND project = OCPEDGE AND sprint = {sid} AND component is EMPTY "
                             "AND status != Closed AND issuetype != Epic AND issuetype not in subTaskIssueTypes() "
                             f"AND assignee in ({quoted})"})
        # Story point suggestions (OCPEDGE-3114 section 6): the next sprint's unpointed tickets.
        later = [s for s in sc.board_sprints(listing, q.board_id)
                 if str(s.get("state")).lower() == "future" and s["start"] >= sprint["start"]]
        upcoming = min(later, key=lambda s: (s["start"], s["end"])) if later else None
        if upcoming:
            specs.append({"name": SUGGEST_FETCH, "kind": "checkin", "jql": unpointed_jql(upcoming["id"])})
        got = self.wave(specs)
        suggest = got.pop(SUGGEST_FETCH, None)  # optional: a failed fetch only leaves the suggestions out
        failed = [n for n, f in got.items() if not f["fetch"]["complete"]]
        if failed:
            f = got[failed[0]]
            return self.stop(f"Sprint-end check-in not posted: {failed[0]} fetch incomplete: "
                             f"{'; '.join(f['fetch']['problems'])}")

        # An issue whose status changed between the queries (To Do in one, In Progress in
        # another) gets no buttons: it is listed as not checked, in one reply only.
        def keys_of(prefix):
            return {i["key"] for p in CHECKIN_PROJECTS for i in got[f"{prefix}_{p}"]["issues"]}
        conflict = keys_of("not_started") & (keys_of("candidates") | keys_of("in_progress"))

        def issues(prefix):
            return [i for p in CHECKIN_PROJECTS for i in got[f"{prefix}_{p}"]["issues"] if i["key"] not in conflict]
        conflicted, seen = [], set()  # from every query that saw it, once per key
        for prefix in ("in_progress", "not_started", "candidates"):
            for p in CHECKIN_PROJECTS:
                for i in got[f"{prefix}_{p}"]["issues"]:
                    if i["key"] in conflict and i["key"] not in seen:
                        seen.add(i["key"])
                        conflicted.append(i)
        candidates = issues("candidates")
        cand_keys = [i["key"] for i in candidates]
        epic_keys = sorted({(i.get("parent") or {}).get("key") for i in got["issues_no_component"]["issues"]}
                           - {None}, key=cr._key_number)
        # Wave 2: each candidate's links and remote links, their children, the issues' epics.
        specs = []
        if cand_keys:
            specs.append({"name": "children", "kind": "checkin", "jql": f"parent in ({', '.join(cand_keys)})"})
        if epic_keys:
            specs.append({"name": "epics", "kind": "checkin", "jql": f"key in ({', '.join(epic_keys)})"})
        to_size = (suggest["issues"][:SUGGEST_CAP] if suggest and suggest["fetch"]["complete"] else [])
        details = self.issue_details(cand_keys + [i["key"] for i in to_size if i["key"] not in cand_keys])
        more = self.wave(specs) if specs else {}
        for name, fetch in more.items():
            if not fetch["fetch"]["complete"]:
                return self.stop(f"Sprint-end check-in not posted: {name} fetch incomplete: "
                                 f"{'; '.join(fetch['fetch']['problems'])}")
        # Wave 3: the state of every linked code pull request.
        prs = {k: [(r, n) for r, n in remote_pr_links(details.get(k)) if r not in NOT_CODE_REPOS] for k in cand_keys}
        states = self.pr_states(sorted({pr for v in prs.values() for pr in v}))
        children = {}
        for c in (more.get("children") or _empty_fetch("children"))["issues"]:
            children.setdefault((c.get("parent") or {}).get("key"), []).append(c)
        looks_done, not_checked, why = [], [], {}
        for issue in candidates:
            verdict = self.looks_done(issue, details.get(issue["key"]), prs[issue["key"]], states,
                                      children.get(issue["key"], []))
            if verdict == "yes":
                looks_done.append(issue)
                why[issue["key"]] = len(prs[issue["key"]])
            elif verdict == "undecided":
                not_checked.append(issue)
        not_checked += conflicted
        out_keys = {i["key"] for i in looks_done + not_checked}
        carrying = [i for i in issues("in_progress") if i["key"] not in out_keys]
        no_sprint = [i for i in got["no_open_sprint"]["issues"] if not self.in_open_sprint(i)]
        epics = {i["key"]: i for i in (more.get("epics") or _empty_fetch("epics"))["issues"]}
        comp_epics = got["epics_no_component"]["issues"]
        comp_issues = []
        for i in got["issues_no_component"]["issues"]:
            epic = epics.get((i.get("parent") or {}).get("key"))
            names = [c["name"] for c in (epic or {}).get("components", [])]
            if len(names) == 1:
                continue  # a Jira rule copies the epic's one component
            comp_issues.append((i, epic["key"] if epic else None, names))
        owners = (issues("not_started") + looks_done + not_checked + carrying + no_sprint + comp_epics
                  + [i for i, _, _ in comp_issues])
        unassigned = issues("unassigned")
        scrum_master = self.inputs.get("scrum_master") or None
        sm_email = None
        if scrum_master and unassigned:  # the Scrum Master is tagged for the tickets with no owner
            from _jira_transforms import normalize_name
            sm_email = next((c.get("email") for c in self.roster.get("contacts", [])
                             if normalize_name(c["display_name"]) == normalize_name(scrum_master)), None)
        # Owners who have only a point suggestion are tagged too (an unassigned row has no email).
        mentions = self.owner_mentions(owners + to_size + ([{"assignee": {"email": sm_email}}] if sm_email else []))
        next_sprint = upcoming["name"] if upcoming else None
        suggestions = None
        if suggest is not None:
            if not suggest["fetch"]["complete"]:
                suggestions = {"problem": "; ".join(suggest["fetch"]["problems"]) or "not read whole", "rows": []}
            else:
                judged = self.point_suggestions(to_size, details, len(suggest["issues"]))
                if judged.get("status") == "judge":
                    return judged
                suggestions = judged
        return self.render(sprint, next_sprint, issues("not_started"), looks_done, why, not_checked, carrying,
                           unassigned, no_sprint, comp_epics, comp_issues, components, mentions,
                           (scrum_master, mentions.get(sm_email) if sm_email else None), suggestions)

    def point_suggestions(self, to_size, details, total):
        """chai-bot's story point suggestion for each unpointed ticket of the next sprint (decision
        0003: a suggestion only; the assignee accepts or changes it in Jira; nothing is written).
        Returns the ``judge`` request until chai-bot has answered, then ``{"rows", "more"}``."""
        if not to_size:
            return {"rows": [], "more": 0}
        # Only a ticket whose own text was read is judged; the rest stay listed, with no suggestion.
        readable = [i for i in to_size if details.get(i["key"])]
        judgements = load_judgements(self.dir) if readable else {}
        if judgements is None:
            return {"status": "judge", "purpose": "story point suggestions (nothing is written)", "bugs": [
                {"key": i["key"], "summary": i.get("summary") or "", "customer_case": False,
                 "fields": [{"field": br.STORY_POINTS, "name": "Story Points", "allowed": list(points_scale(i))}],
                 "bug_text": bug_brief(details[i["key"]])} for i in readable],
                "points_scale": {**{str(k): v for k, v in br.POINTS_MEANING.items()},
                                 "8": "most of a sprint or more, very rare (Stories and Tasks only)",
                                 "13": "too big for one sprint: split it (Stories and Tasks only)"},
                # A spike is sized by its timebox, not a share of the sprint (edge-context
                # procedures/refinement-checklists/spikes.md); a suggestion stays at 3 or below.
                "spike_points_scale": SPIKE_TIMEBOX}
        rows = []
        for i in to_size:
            entry = judgements.get(i["key"])
            j = entry.get(br.STORY_POINTS) if isinstance(entry, dict) else None
            j = j if isinstance(j, dict) else {}
            value, why = (check_suggestion(j, points_scale(i)) if details.get(i["key"])
                          else (None, "description could not be read"))
            owner = (i.get("assignee") or {}).get("display_name") or "No owner"
            rows.append({"key": i["key"], "summary": " ".join(str(i.get("summary") or "").split()),
                         "type": (i.get("issue_type") or {}).get("name") or "", "person": owner,
                         "email": (i.get("assignee") or {}).get("email"), "value": value, "reason": why})
        return {"rows": rows, "more": max(0, total - len(to_size))}

    def pr_states(self, prs):
        """github_pr_checks per pull request, sent again once when it fails: ``pr_state`` or None."""
        out, tries = {}, {}
        while True:
            calls = [("github_pr_checks", {"repo": r, "pr_number": n}, tries.get((r, n), 1))
                     for r, n in prs if (r, n) not in out]
            if not calls:
                return out
            for (_, args, attempt), text in zip(calls, self.ask(calls), strict=True):
                pr, value = (args["repo"], args["pr_number"]), parse_json_answer(text)
                state = value.get("pr_state") if pr_answer_for(value, *pr) else None
                if state or attempt >= 2:
                    out[pr] = state or None
                else:
                    tries[pr] = 2

    @staticmethod
    def looks_done(issue, detail, prs, states, kids):
        """"yes", "no" (a check clearly fails) or "undecided" (no clear fail, a check unread)."""
        undecided = False
        if detail is None:
            undecided = True
        elif re.search(r"(?m)^- \.\.\. and \d+ more remote links", detail):
            undecided = True  # remote links cut off: a code pull request may be missing
        elif not remote_pr_links(detail) or not prs:
            return "no"  # check 1: no linked code pull request
        for pr in prs:
            state = states.get(pr)
            if state is None:
                undecided = True
            elif state != "merged":
                return "no"  # check 2: a pull request not merged
        if any(not is_done(c) for c in kids):
            return "no"  # check 3: a child not done
        if detail is not None:
            unreadable = []
            links, _ = ad.parse_issue_links(detail, unreadable)
            if unreadable or re.search(r"(?m)^- \.\.\. and \d+ more (linked issues|remote links)", detail):
                undecided = True  # cut-off links: a blocker may be missing
            for lk in links:
                blocker = lk.get("inward_issue")
                if blocker and lk.get("type", {}).get("inward") == "is blocked by" and not is_done(blocker):
                    return "no"  # check 4: an open blocker
        return "undecided" if undecided else "yes"

    @staticmethod
    def in_open_sprint(issue):
        sprints = issue.get("customfield_10020") or []
        return any(str((s or {}).get("state", "")).lower() in ("active", "future") for s in sprints
                   if isinstance(s, dict))

    def owner_mentions(self, issues):
        """Roster email → Slack mention, by ``resolve_identity(<Rover ID>, kind="kerberos")``."""
        emails = sorted({(i.get("assignee") or {}).get("email") for i in issues} - {None})
        if not emails:
            return {}
        calls = [("resolve_identity", {"identifier": e.split("@")[0], "kind": "kerberos"}) for e in emails]
        answers = self.ask_retrying(calls, lambda t, i: identity_answered(t, calls[i][1]["identifier"]))
        out = {}
        for e, text in zip(emails, answers, strict=True):
            mention = identity_mention(text, e.split("@")[0])
            if mention:
                out[e] = mention
        return out

    def render(self, sprint, next_sprint, not_started, looks_done, why, not_checked, carrying, unassigned,
               no_sprint, comp_epics, comp_issues, components, mentions, scrum_master, suggestions=None):
        """The check-in as posted: the top post and, in its thread, the CC line naming everyone with
        tickets (``text``, with the scheduler's thread markers), and the HTML page listing every
        ticket by section, with a name filter (``html``). Every label names the tickets first."""
        sm_name, sm_mention = scrum_master
        this = sprint_short(sprint["name"])
        then = sprint_short(next_sprint) if next_sprint else "the next sprint"
        ends, when = sprint_ends(sprint["end"], self.today)

        def person(i):
            name = (i.get("assignee") or {}).get("display_name")
            return name if name and name.strip().casefold() != "unassigned" else "No owner"

        def row(i, **extra):
            points = i.get("customfield_10028")
            return dict({"person": person(i), "key": i["key"], "summary": " ".join(str(i.get("summary") or "").split()),
                         "status": (i.get("status") or {}).get("name") or "",
                         "type": (i.get("issue_type") or {}).get("name") or "",
                         "sp": f"{points:g}" if isinstance(points, (int, float)) else ""}, **extra)

        # The Scrum Master acts on the tickets with no owner, under the name Jira gives them on
        # their own tickets when they have any (the input spells the roster's name), so one
        # person has one entry on the page.
        from _jira_transforms import normalize_name
        owned = {person(i) for i in not_started + looks_done + not_checked + carrying + no_sprint + comp_epics
                 + [i for i, _, _ in comp_issues]}
        sm_person = (next((p for p in sorted(owned) if normalize_name(p) == normalize_name(sm_name)), sm_name)
                     if sm_name else "Scrum Master")

        def finished_why(n):
            return (f"{n} linked pull request{'s' if n != 1 else ''} merged, sub-tasks done, nothing blocks it")
        comp_rows = ([row(i, suggested=suggest_component(i.get("labels") or [], [], components)) for i in comp_epics]
                     + [row(i, suggested=suggest_component(i.get("labels") or [], names, components))
                        for i, _, names in comp_issues])
        n_epics, n_tickets = len(comp_epics), len(comp_issues)
        comp_noun = ("Epics" if not n_tickets else "Epics and tickets" if n_epics else "Tickets")
        suggested = sum(1 for r in comp_rows if not r["suggested"].startswith("none found"))
        base = [("person", "Owner"), ("key", "Ticket"), ("summary", "Summary")]
        sections = [
            {"id": "finished", "emoji": "✅", "title": "Tickets that look finished", "short": "look finished",
             "action": "close them if they're done",
             "means": "Every linked code pull request is merged, the sub-tasks are done and nothing blocks them, "
                      "but they aren't closed.",
             "todo": f"Close each one that is finished. If work is left, leave it open: it moves to {then}.",
             "columns": base + [("status", "Status"), ("sp", "SP"), ("why", "Why it looks finished")],
             "rows": [row(i, why=finished_why(why[i["key"]])) for i in looks_done]},
            {"id": "never-started", "emoji": "⏸️", "title": "Tickets never started", "short": "never started",
             "action": f"they move to {then}; if they won't be done there, move them to the backlog",
             "means": f"In {this} and still To Do. When {this} closes, they move to {then}.",
             "todo": f"Nothing, if you'll do them in {then}. If not, move them to the backlog: clear their Sprint "
                     "field, or bulk-edit them from the Jira link.",
             "columns": base + [("sp", "SP")], "rows": [row(i) for i in not_started]},
            {"id": "in-progress", "emoji": "🔁", "title": "Tickets still in progress", "short": "still in progress",
             "action": f"they move to {then} unless finished {when}; set story points to the work left and add a "
                       "comment on what was finished",
             "means": f"Started but not finished. When {this} closes, they move to {then}.",
             "todo": "Set Story Points to the work left (not the first estimate) and add a comment on what was "
                     "finished.",
             "columns": base + [("status", "Status"), ("sp", "SP")], "rows": [row(i) for i in carrying]},
            {"id": "no-sprint", "emoji": "⚠️", "title": "Tickets in progress but in no sprint", "short": "in no sprint",
             "action": f"add them to {then}, or close them if finished",
             "means": "Being worked on, but in no open sprint, so the board and the team's velocity don't count them.",
             "todo": f"Add them to {then} if work continues; close them if they're finished; if they're paused, "
                     "move them back to To Do.",
             "columns": base + [("status", "Status"), ("sp", "SP")], "rows": [row(i) for i in no_sprint]},
            {"id": "no-component", "emoji": "🏷️", "title": f"{comp_noun} with no component", "short": "no component",
             "action": "set the Component field (their workstream)",
             "means": "OpenShift Edge (OCPEDGE) tickets and epics with no Component, the field that names their "
                      "workstream.",
             "todo": "Set the Component field. Suggested gives one of the epic's components, or the component a "
                     "label names; otherwise set one by hand. Once an epic has exactly one component, a Jira rule "
                     "copies it to its tickets that have none."
                     + ("" if components else " (OCPEDGE's component list couldn't be read, so labels weren't "
                                              "matched.)"),
             "columns": base + [("type", "Type"), ("suggested", "Suggested component")], "rows": comp_rows},
            {"id": "not-checked", "emoji": "❓", "title": "Tickets not checked", "short": "not checked",
             "action": "chai-bot couldn't confirm whether they're finished; check them and close them if they're done",
             "means": "They may be finished, but chai-bot couldn't confirm it: a linked pull request's state or the "
                      "ticket's links couldn't be read, or its status changed during the check.",
             "todo": f"Check them and close them if they're done. If work is left, they move to {then}.",
             "columns": base + [("status", "Status"), ("sp", "SP")], "rows": [row(i) for i in not_checked]},
            {"id": "points", "emoji": "🔢", "title": f"Tickets with no story points in {then}", "short": "points to set",
             "action": "accept or change the suggested story points in Jira",
             "means": f"Tickets in {then} with no story points. chai-bot suggests a value from each ticket's "
                      "description (spikes 1, 2 or 3, by timebox; bugs 1, 2, 3 or 5; other tickets Fibonacci), or none when it wasn't sure. chai-bot writes "
                      "nothing.",
             "todo": "Set Story Points on each of your tickets: the suggestion, or your own estimate.",
             "columns": [*base, ("points", "Suggested points"), ("why", "Why")],
             "rows": [{"person": r["person"], "key": r["key"], "summary": r["summary"],
                       "points": "no suggestion" if r["value"] is None else str(r["value"]), "why": r["reason"]}
                      for r in (suggestions or {}).get("rows") or []]},
            {"id": "no-owner", "emoji": "👥", "title": f"Tickets in {this} with no owner", "short": "no owner",
             "action": "the Scrum Master assigns one or moves them out of the sprint",
             "means": f"Tickets in {this} that aren't finished and have no owner (the backlog is not included).",
             "todo": "The Scrum Master assigns an owner or moves them out of the sprint. They're listed under the "
                     "Scrum Master's name.",
             "columns": [("key", "Ticket"), ("summary", "Summary"), ("type", "Type"), ("status", "Status"),
                         ("sp", "SP")],
             "rows": [row(i, person=sm_person) for i in unassigned]},
        ]
        for sec in sections:
            sec["rows"].sort(key=lambda r: (r["person"].casefold(), cr._key_number(r["key"])))

        # The top post: one line per section with tickets, the noun first, then what to do.
        def n_of(n, one, many):
            return one if n == 1 else many
        # Posted twice: on planning day, before the meeting (a siren: it is sent again when the
        # sprint ends), and the morning the sprint ends, before it closes (planning is past by then).
        end = dt.date.fromisoformat(str(sprint["end"])[:10])
        if end > dt.date.fromisoformat(str(self.today)[:10]):
            top = [f"🚨 *{this} {ends}: update your Jira tickets before {then} planning*",
                   f"This check-in is sent again {_WEEKDAYS[end.weekday()]} morning, before the sprint ends.", ""]
        else:
            top = [f":spiral_calendar_pad: *{this} {ends}: please update your Jira tickets before it closes*", ""]
        top += ["chai-bot changed nothing in Jira; each owner makes the changes.", ""]
        n = len(looks_done)
        if n:
            top.append(":white_check_mark: " + n_of(
                n, "*1 ticket looks finished* (pull requests merged, sub-tasks done): close it if it's done",
                f"*{n} tickets look finished* (pull requests merged, sub-tasks done): close them if they're done"))
        n = len(not_started)
        if n:
            top.append(":double_vertical_bar: " + n_of(
                n, f"*1 ticket was never started*: it moves to {then}; if it won't be done there, move it to the backlog",
                f"*{n} tickets were never started*: they move to {then}; if they won't be done there, move them to "
                "the backlog"))
        n = len(carrying)
        if n:
            top.append(":repeat: " + n_of(n, "*1 ticket is still in progress*: it moves", f"*{n} tickets are still in "
                                          "progress*: they move")
                       + f" to {then} unless finished {when}; set story points to the work left and add a comment "
                         "on what was finished")
        n = len(no_sprint)
        if n:
            top.append(":warning: " + n_of(
                n, f"*1 ticket is in progress but in no sprint*, so the board doesn't count it: add it to {then}, or "
                   "close it if finished",
                f"*{n} tickets are in progress but in no sprint*, so the board doesn't count them: add them to {then}, "
                "or close them if finished"))
        n = n_epics + n_tickets
        if n:
            subject = " and ".join(([n_of(n_epics, "1 epic", f"{n_epics} epics")] if n_epics else [])
                                   + ([n_of(n_tickets, "1 ticket", f"{n_tickets} tickets")] if n_tickets else []))
            top.append(f":label: *{subject} {n_of(n, 'has', 'have')} no component*: set the Component field "
                       f"({n_of(n, 'its', 'their')} workstream)"
                       + ("" if not suggested else "; the page suggests one" if suggested == n
                          else "; the page suggests one where it can"))
        n = len(not_checked)
        if n:
            top.append(":grey_question: " + n_of(
                n, "*1 ticket wasn't checked*: chai-bot couldn't confirm whether it's finished; check it and close it "
                   "if it's done",
                f"*{n} tickets weren't checked*: chai-bot couldn't confirm whether they're finished; check them and "
                "close them if they're done"))
        # This sprint's open tickets with no story points (0 counts as pointed): read already, no call.
        open_now = {i["key"]: i for i in not_started + looks_done + not_checked + carrying + unassigned}
        unpointed = sum(not isinstance(i.get("customfield_10028"), (int, float)) for i in open_now.values())
        if unpointed:
            top.append(":1234: " + n_of(unpointed,
                                        f"*1 open ticket in {this} has no story points*: set it (the page's SP column "
                                        "shows which)",
                                        f"*{unpointed} open tickets in {this} have no story points*: set them (the "
                                        "page's SP column shows which)"))
        line = suggestion_line(suggestions, then)
        if line:
            top.append(line)
        n = len(unassigned)
        if n:
            top.append(":busts_in_silhouette: " + n_of(
                n, f"*1 ticket in {this} has no owner*: the Scrum Master assigns one or moves it out of the sprint",
                f"*{n} tickets in {this} have no owner*: the Scrum Master assigns one or moves them out of the "
                "sprint"))

        # Everyone with tickets, most tickets first; the Scrum Master too when tickets have no owner.
        email_of, tickets = {}, {}
        for sec in sections[:-1]:
            for r in sec["rows"]:
                if r["person"] != "No owner":  # a ticket with no owner tags nobody (the no-owner list is the SM's)
                    tickets.setdefault(r["person"], set()).add(r["key"])
        for i in not_started + looks_done + not_checked + carrying + no_sprint + comp_epics + [i for i, _, _ in comp_issues]:
            email_of[person(i)] = email_of.get(person(i)) or (i.get("assignee") or {}).get("email")
        for r in (suggestions or {}).get("rows") or []:  # an owner with only a point suggestion, or with no email yet
            email_of[r["person"]] = email_of.get(r["person"]) or r.get("email")
        ranked = sorted(tickets, key=lambda p: (-len(tickets[p]), p.casefold()))
        names = [mentions.get(email_of.get(p)) or (sm_mention if p == sm_person else None) or slack_text(p)
                 for p in ranked]  # the Scrum Master's roster mention when Jira gave no email
        people = len(ranked)
        if unassigned and sm_name and sm_person not in ranked:  # a named Scrum Master counts as one person
            names.append(sm_mention or slack_text(sm_person))
            people += 1
        closing = []
        if people:
            closing.append(n_of(people, "1 person has tickets to update.", f"{people} people have tickets to update."))
        if names:
            closing.append("They're tagged in the thread." if people else "The Scrum Master is tagged in the thread.")
        closing.append("Pick your name in the attached page to see your list." if people
                       else "The attached page lists the tickets.")
        top += ["", " ".join(closing)]
        cc = cr.cc_replies(names, tail=" · your tickets are in the attached page: pick your name")

        counts = {"look finished": len(looks_done), "never started": len(not_started),
                  "still in progress": len(carrying), "in no sprint": len(no_sprint),
                  "no component": n_epics + n_tickets, "not checked": len(not_checked), "no owner": len(unassigned),
                  "no story points": unpointed}
        page = html_report.render_checkin(
            title=f"{this} check-in",
            lead=[f"{this} {ends}{'' if ' on ' in ends else ' (' + str(sprint['end'])[:10] + ')'}. "
                  + (f"Before {then} planning, each owner" if end > dt.date.fromisoformat(str(self.today)[:10])
                     else "Before it closes, each owner") + " updates their tickets in Jira: chai-bot changed nothing.",
                  f"Twice per sprint, on planning day and on the day the sprint ends, chai-bot lists the open {this} "
                  "tickets that need their owner. "
                  "A ticket can be in two sections; each person is counted once."],
            sections=[s for s in sections if s["rows"]], today=self.today, search=JIRA_SEARCH)
        return {"status": "checkin", "sprint": {"id": sprint["id"], "name": sprint["name"]},
                "next_sprint": next_sprint, "counts": counts,
                "text": thread_marked("\n".join(top), cc), "html": page,
                "empty": not any(counts.values()) and not line}


SUGGEST_FETCH = "unpointed_next"
SUGGEST_CAP = 25  # tickets sized per check-in (one judgement); the rest are counted


def unpointed_jql(sprint_id):
    """The next sprint's open team tickets with no story points (0 counts as pointed)."""
    return (f"filter = {CHECKIN_FILTER} AND project in ({', '.join(CHECKIN_PROJECTS)}) AND sprint = {sprint_id} "
            'AND issuetype in (Story, Spike, Task, Bug) AND "Story Points" is EMPTY AND statusCategory != Done')


SPIKE_TIMEBOX = {"1": "half a day or less", "2": "about one day", "3": "two to three days"}


def points_scale(issue):
    """The values chai-bot may suggest: the team's bug scale for bugs, the timebox scale up to 3
    for a Spike (:data:`SPIKE_TIMEBOX`; a longer spike is the owner's call), Fibonacci for the rest."""
    kind = (issue.get("issue_type") or {}).get("name")
    return (br.BUG_POINTS if kind == "Bug" else tuple(int(k) for k in SPIKE_TIMEBOX) if kind == "Spike"
            else (1, 2, 3, 5, 8, 13))


def check_suggestion(entry, allowed):
    """``(value, reason)`` for a sure, reasoned value among ``allowed``; ``(None, why not)`` else."""
    if not isinstance(entry, dict):
        return None, "no judgement given"
    reason = br.clean_reason(entry.get("reason"))
    if entry.get("sure") is not True:
        return None, f"chai-bot was not sure{': ' + reason if reason else ''}"
    if not reason:
        return None, "no reason given"
    value = entry.get("value")
    if type(value) is not int or value not in allowed:
        return None, f"not an allowed value ({value!r})"
    return value, reason


def suggestion_line(suggestions, then):
    """The check-in top message's story point line (OCPEDGE-3114 section 6), or "" when there are
    none: the suggestions themselves are a column on the attached page, next to each ticket (DM
    test, 2026-12-17: a thread reply listing them was noise). Each assignee accepts or changes the
    value in Jira."""
    if not suggestions:
        return ""
    if suggestions.get("problem"):
        return (f"_Story point suggestions for {then} not made: the unpointed tickets were not read "
                f"({suggestions['problem']})._")
    rows = suggestions.get("rows") or []
    if not rows:
        return ""
    made = sum(r["value"] is not None for r in rows)
    more = suggestions.get("more")
    return (":1234: " + (f"*1 ticket in {then} has no story points*" if len(rows) == 1
                         else f"*{len(rows)} tickets in {then} have no story points*")
            + f": the page suggests a value for {made}; accept or change it in Jira"
            + (f" ({more} more not sized this time)" if more else ""))


def contributors(roster):
    """The roster members that count as contributors, as run-checks' velocity counts them (a
    member whose ``sp_target`` is 0 gives no velocity): ``{username: sp_target}``, the target
    for the "may not fit" check. None without a roster."""
    if not roster:
        return None
    return {m["username"]: m.get("sp_target") for m in roster.get("members") or [] if m.get("sp_target") != 0}


def sprint_short(name):
    """"Sprint 298" from "OpenShift Edge Sprint 298"; another name as it is."""
    m = re.search(r"\bSprint\s+\d+\s*$", str(name or ""))
    return " ".join(m.group(0).split()) if m else str(name or "the sprint")


_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def sprint_ends(end, today):
    """When the sprint ends, said from ``today``: ``("ends today", "today")``, ``"ends tomorrow"``
    or, further off (the check-in runs the weekday before planning, often a Friday), with its
    day and date, and when its open tickets must be finished to stay in it."""
    day = end if isinstance(end, dt.date) else dt.date.fromisoformat(str(end)[:10])
    gap = (day - dt.date.fromisoformat(str(today)[:10])).days
    if gap == 0:
        return "ends today", "today"
    if gap == 1:
        return "ends tomorrow", "by tomorrow"
    said = f"{_WEEKDAYS[day.weekday()]}, {_MONTHS[day.month - 1]} {day.day}"  # not locale-dependent
    return (f"ends on {said}" if gap > 0 else f"ended on {said}"), "before the sprint closes"


def _component_key(text):
    return re.sub(r"[\s_-]+", "", str(text)).casefold()


def suggest_component(labels, epic_components, components):
    """A component for a ticket or epic that has none: one of its epic's components when the
    epic has several (a Jira rule copies an epic's only one), else the component a label
    names (spaces, ``-`` and ``_`` and case ignored), else none."""
    if len(epic_components) > 1:
        return "one of its epic's components: " + ", ".join(epic_components)
    by_key = {_component_key(c): c for c in components or []}
    hits = list(dict.fromkeys(by_key[_component_key(lb)] for lb in labels if _component_key(lb) in by_key))
    if len(hits) == 1:
        return f"{hits[0]} (from its label)"
    if hits:
        return "one of: " + ", ".join(hits) + " (from its labels)"
    return "none found: set one by hand"


# ---------------------------------------------------------------- bug triage (decision 0026)

TRIAGE_CAP = 10  # bugs triaged per run; the rest wait for the next run (a guard on the run's length)
TRIAGE_NOT_RUN = "Bug triage not run"
BRIEF_CHARS = 2500  # of each bug's text chai-bot judges from (bug_brief): small, so judging 10 bugs is quick
# The task's timeout is 60 minutes. Jira writes start only before this much of it has gone, so the
# last read before the updates, the updates, the comments with the reads that confirm them, and the
# labels always finish; a later run
# posts that it ran out of time and writes nothing (the next run triages the same bugs).
WRITE_BY_SECONDS = 40 * 60
COMMENT_REF = "stored:"  # an embeds handle the coordinator replaces by the stored text's result ID
COMMENT_EMBED = "comment"  # the comment_text is "{embed:comment}", the stored text placed verbatim
# A comment of chai-bot's triage: its body starts with the comment head (_bug_rules.comment).
_TRIAGE_COMMENT_RE = re.compile(r"^\d+\. \([^)\n]*\)\s*" + re.escape(br.COMMENT_HEAD) + r" \(team procedure", re.M)
TRIAGE_STATUS = {"OCPBUGS": "New", "USHIFT": "To Do"}  # the status each project's bugs are triaged in


def triage_queries():
    """The triage task's queries, the whole of which bugs it looks at: the team's OCPBUGS
    components in New and USHIFT bugs in To Do, filed in the last 6 months (older ones are the
    weekly report's keep-or-close list), without the triaged label; and, among those, the ones
    that already have chai-bot's triage comment (``triage_relabel``: its label was not added, and
    with every field set the first two would never pick it again)."""
    comps = ", ".join(f'"{c}"' for c in br.TEAM_COMPONENTS)
    ocpbugs = f"project = OCPBUGS AND issuetype = Bug AND status = New AND component in ({comps})"
    ushift = 'project = USHIFT AND issuetype = Bug AND status = "To Do"'
    recent = f"created >= -{br.OLD_DAYS}d"
    commented = f'comment ~ "\\"{br.COMMENT_HEAD}\\""'
    return {"triage_ocpbugs": f"{ocpbugs} AND {recent} AND {br.NOT_TRIAGED}",
            "triage_ushift": f"{ushift} AND {recent} AND {br.NOT_TRIAGED}",
            "triage_relabel": f"(({ocpbugs}) OR ({ushift})) AND {recent} AND {commented} AND {br.NOT_TRIAGED}"}


def detail_fields():
    return ", ".join(br.TRIAGE_FIELDS)


def parse_detail(text, key):
    """A ``get_jira_issue(fields=<triage fields>)`` answer → the bug values triage reads, its
    and its description."""
    bug = {"key": key, "summary": "", "status": "", "issue_type": "", "priority": "", "assignee": "",
           "components": "", "created": "", "description": ""}
    lines = (text or "").splitlines()
    part = "head"
    desc, comments, seen, areas = [], [], set(), 0
    for line in lines:
        if part == "head":
            m = re.match(r"^\[(" + ad.KEY_PATTERN + r")\]\s*(.*)$", line)
            if m and m.group(1) == key and not bug["summary"]:
                bug["summary"] = m.group(2).strip()
                continue
            for seg in line.split(" | "):
                label, _, value = seg.partition(": ")
                label = label.strip()
                if label == "Type":
                    bug["issue_type"] = value.strip()
                elif label == "Status":
                    bug["status"] = value.strip()
                elif label == "Priority":
                    bug["priority"] = value.strip()
                elif label == "Assignee":
                    bug["assignee"] = "" if value.strip() == "Unassigned" else value.strip()
                elif label == "Components":
                    bug["components"] = value.strip()
                elif label == "Date Created":
                    bug["created"] = value.strip()
                elif label == "Affects Versions":
                    bug["versions"] = value.strip()
            if line.startswith("Description:"):
                part = "description"
                rest = line[len("Description:"):].strip()
                if rest and rest != "(empty)":
                    desc.append(rest)
            continue
        # Field lines are trusted only before the comments (as the adapter reads them): comment
        # text that looks like a fields area is comment text.
        if line.startswith("Requested fields:") and part != "comments":
            part, areas = "fields", areas + 1
            continue
        if part != "comments" and re.match(r"^Comments:", line):
            part = "comments"
            comments.append(line)
            continue
        if part == "description":
            desc.append(line)
        elif part == "fields":
            m = re.match(r"^(customfield_\d+|versions):\s*(.*)$", line)
            if m:
                bug[m.group(1)] = "" if br.empty(m.group(2)) else m.group(2).strip()
                seen.add(m.group(1))
        elif part == "comments":
            comments.append(line)
    bug["description"] = "\n".join(desc).strip()
    # Every triage field must have its line: an answer made without the requested fields would
    # make every field look empty, and set values would be overwritten.
    # Two fields areas (one may come from the description) are ambiguous: the bug is unreadable.
    # So is a description holding a whole copied answer (fields area, then a comments header):
    # it would pass as the real area and hide the real one as comment text (as issue links do).
    ambiguous = areas > 1 or (areas == 1 and part == "comments" and _later_fields_area(lines))
    fields_missing = list(br.TRIAGE_FIELDS) if ambiguous else [f for f in br.TRIAGE_FIELDS if f not in seen]
    return bug, {"whole": ad.issue_text_complete(text, key), "fields_missing": fields_missing,
                 "triaged_before": bool(_TRIAGE_COMMENT_RE.search("\n".join(comments)))}


def _later_fields_area(lines):
    """Whether a second fields area, entries then a comments header, follows the first comments
    header (parse_detail reads from the first): then the area read may be a copy and the real
    one hidden as comment text. One without a comments header after it is plain comment text."""
    start = next(i for i, line in enumerate(lines) if line.startswith("Comments:"))
    for i in range(start + 1, len(lines)):
        if lines[i].startswith("Requested fields:"):
            j = i + 1
            while j < len(lines) and re.match(r"^(customfield_\d+|versions):", lines[j]):
                j += 1
            while j < len(lines) and not lines[j].strip():
                j += 1
            if j < len(lines) and lines[j].startswith("Comments:"):
                return True
    return False


class TriageEngine(Engine):
    """Bug triage (decision 0026): picks the team's new bugs (at most :data:`TRIAGE_CAP`), finds
    their empty fields, sets QA Contact, Release Blocker and the USHIFT component by rule, asks
    chai-bot for the fields that need judgement (``judge``), then returns the exact Jira writes
    (``write``) and confirms them by reading each bug again. Writes only when the inputs say
    ``"writes": true``; otherwise (the test task) it returns no write request and records
    nothing, and posts what it would set."""

    def run(self):
        q, tq = self.q, triage_queries()
        writes = self.inputs.get("writes") is True
        roster_call = ("github_file_content", {"repo": q.roster[0], "path": q.roster[1]}, 1)
        ws_call = ("github_file_content", {"repo": WORKSTREAMS_FILE[0], "path": WORKSTREAMS_FILE[1]}, 1)
        self.ask([roster_call, ws_call] + [self._page_call(ad.page_jql(j), "triage", 1) for j in tq.values()])
        try:
            self.roster = self.read_roster()
        except Incomplete as exc:
            return self.stop(f"{TRIAGE_NOT_RUN}: {exc}")
        leads = br.parse_workstreams(self._roster_text(self.ask_retrying(
            [ws_call[:2]], lambda t: bool(br.parse_workstreams(self._roster_text(t) or "")))[0]) or "")
        missing = [w for w in br.WORKSTREAM_NAMES if not (leads.get(w) or {}).get("team_lead")]
        if missing:
            return self.stop(f"{TRIAGE_NOT_RUN}: about/workstreams.md names no team lead for {', '.join(missing)}")
        fetched = self.wave([{"name": n, "kind": "triage", "jql": j} for n, j in tq.items()])
        for name, out in fetched.items():
            if not out["fetch"]["complete"]:
                return self.stop(f"{TRIAGE_NOT_RUN}: the {name} query was not read whole: "
                                 f"{'; '.join(out['fetch']['problems'])}")
        roster_names = {br.normalize_name(c["display_name"]) for c in self.roster.get("contacts", [])}
        today = dt.date.fromisoformat(str(self.today)[:10])

        def page_plans(name):
            return [br.plan(page_bug(i), roster_names, leads, today, ushift=i["key"].startswith("USHIFT-"))
                    for i in fetched[name]["issues"]]
        plans = page_plans("triage_ocpbugs") + page_plans("triage_ushift")
        picked, waiting = br.queue(plans, TRIAGE_CAP)
        # Bugs with chai-bot's comment but no label that triage would not pick (every field set):
        # read with the others, and only labelled when the read shows the comment.
        chosen = {p["key"] for p in picked}
        check = [p for p in page_plans("triage_relabel") if p["key"] not in chosen][:TRIAGE_CAP]
        # One round reads every bug and finds the Jira accounts of the leads the page values name
        # (a lead first named by a bug's full text is looked up after it, rarely).
        people = sorted({n for p in picked for n in p["tag"] + ([p["qa"]] if p["qa"] else [])})
        details, accounts = self.bugs_and_accounts([p["key"] for p in picked + check], people)
        final, unread, relabel = [], [], []
        for p in picked + check:
            text = details.get(p["key"])
            if text is None:
                unread.append((p, "not read whole after its retry"))
                continue
            bug, record = parse_detail(text, p["key"])
            if record["fields_missing"]:
                unread.append((p, "its triage fields were not in the answer (" + ", ".join(record["fields_missing"])
                               + ")"))
                continue
            status = TRIAGE_STATUS.get(p["key"].split("-")[0])
            if bug.get("issue_type") != "Bug" or bug.get("status") != status:
                unread.append((p, f"no longer a {status} bug (now {bug.get('issue_type') or '?'}, "
                                  f"{bug.get('status') or '?'}): left alone"))
                continue
            if record["triaged_before"]:  # its comment was posted but the label never added
                relabel.append(p)
                continue
            if p in check:  # the text search matched, but the read shows no triage comment of chai-bot's
                continue
            again = br.plan(bug, roster_names, leads, today, ushift=p["key"].startswith("USHIFT-"))
            if again["action"] == "list":
                final.append(dict(again, brief=""))
            elif again["action"] == "triage":
                final.append(dict(again, brief=bug_brief(text)))
        final = [p for p in final if p["action"] == "triage"][:TRIAGE_CAP] + [p for p in final if p["action"] != "triage"]
        need = [p for p in final if p["action"] == "triage" and p["judge"]]
        judgements = load_judgements(self.dir)
        if need and judgements is None:
            return judge_request(need)
        decisions = {p["key"]: br.decide(p, judgements or {}) for p in final if p["action"] == "triage"}
        more = sorted({n for p in final for n in p["tag"] + ([p["qa"]] if p["qa"] else [])} - set(people))
        if more:
            accounts = dict(accounts, **self.jira_accounts(more))
        for p in final:
            d = decisions.get(p["key"])
            if d and p["qa"] and p["qa"] not in accounts:
                d["set"] = [s for s in d["set"] if s[0] != br.QA_CONTACT]
                d["left"].append((br.QA_CONTACT, f"no Jira account found for {p['qa']}"))
                d["complete"] = False
        listed = [p for p in plans if p["action"] == "list"] + [p for p in final if p["action"] == "list"]
        if not writes:
            return {"status": "report", "text": triage_text(final, decisions, accounts, listed, waiting, unread,
                                                            writes=False, relabel=relabel)}
        if not self.writes_started() and self.elapsed() > WRITE_BY_SECONDS:
            return {"status": "report", "text": triage_text(final, decisions, accounts, listed, waiting, unread,
                                                            writes=True, out_of_time=True)}
        results = self.write_all(final, decisions, accounts, relabel)
        return {"status": "report", "text": triage_text(final, decisions, accounts, listed, waiting, unread,
                                                        writes=True, results=results, relabel=relabel)}

    def elapsed(self):
        """Seconds since the run started (its first step)."""
        started = self.inputs.get("started_at")
        return time.time() - started if isinstance(started, (int, float)) else 0.0

    def writes_started(self):
        """Whether a write round was asked for already: once updates are made, the comments and
        the reads that confirm them are always made too, however late."""
        return any(r["tool"] in JIRA_WRITES for rnd in load_state(self.dir)["rounds"] for r in rnd["requests"])

    def _account_ids(self, people):
        """Display name (from about/workstreams.md) → kerberos id, by the roster: an exact name, or
        the only roster contact with the same first initial whose surnames include that last name.
        A lead not on the roster has none."""
        contacts = (self.roster or {}).get("contacts", [])
        by_name = {br.normalize_name(c["display_name"]): c for c in contacts}
        ids = {}
        for name in people:
            c = by_name.get(br.normalize_name(name))
            if c is None:
                # "Jay Poulin" is "Jeremy Poulin" on the roster, "Pablo Acevedo" is "Pablo Acevedo
                # Montserrat". The first initial must match too: a surname alone could pick another
                # person (Riley Smith for Avery Smith).
                words = br.normalize_name(name).split(" ")
                same = [x for x in contacts if (lambda w: w[0][:1] == words[0][:1] and words[-1] in w[1:])(
                    br.normalize_name(x["display_name"]).split(" "))]
                c = same[0] if len(same) == 1 else None
            if c and c.get("email"):
                ids[name] = c["email"].split("@")[0]
        return ids

    @staticmethod
    def _account(text, ident):
        value = parse_json_answer(text) if identity_answered(text, ident) else None
        account = value.get("jira_account_id") if isinstance(value, dict) else None
        return account if isinstance(account, str) and re.fullmatch(r"[\w:-]{10,}", account) else None

    def bugs_and_accounts(self, keys, people):
        """get_jira_issue with the triage fields per key and resolve_identity per lead, in one
        round (calls made at once); each answer not whole, or not for its person, sent again once.
        Returns (key → text, or None when still not whole; name → Jira account id)."""
        ids = self._account_ids(people)
        calls = [("get_jira_issue", {"issue_key": k, "fields": detail_fields()}) for k in dict.fromkeys(keys)]
        calls += [("resolve_identity", {"identifier": i, "kind": "kerberos"}) for i in dict.fromkeys(ids.values())]
        if not calls:
            return {}, {}

        def ok(text, n):
            tool, args = calls[n]
            if tool == "resolve_identity":
                return identity_answered(text, args["identifier"])
            page = as_page(text)
            return not isinstance(page, dict) and ad.issue_text_complete(ad.unwrap(page), args["issue_key"])
        answers = self.ask_retrying(calls, ok)
        details, by_ident = {}, {}
        for n, ((tool, args), text) in enumerate(zip(calls, answers, strict=True)):
            if tool == "get_jira_issue":
                details[args["issue_key"]] = ad.unwrap(as_page(text)) if ok(text, n) else None
            else:
                by_ident[args["identifier"]] = self._account(text, args["identifier"])
        return details, {name: by_ident[i] for name, i in ids.items() if by_ident.get(i)}

    def jira_accounts(self, people):
        """Display name → Jira account id, by the roster's Rover id and ``resolve_identity``. A lead
        not on the roster, or not found, has none: tagged as plain text and never set as QA Contact."""
        ids = self._account_ids(people)
        if not ids:
            return {}
        calls = [("resolve_identity", {"identifier": i, "kind": "kerberos"}) for i in dict.fromkeys(ids.values())]
        answers = self.ask_retrying(calls, lambda t, n: identity_answered(t, calls[n][1]["identifier"]))
        by_ident = {args["identifier"]: self._account(text, args["identifier"])
                    for (_, args), text in zip(calls, answers, strict=True)}
        return {name: by_ident[i] for name, i in ids.items() if by_ident.get(i)}

    def fresh_values(self, todo, decisions, relabel=()):
        """Read each bug to write to once more, just before the writes: one that is no longer a Bug
        in its triage status is left alone, and every field someone set since the first read is
        dropped (triage fills empty fields only). Returns key → why nothing is written to it this run
        (not read again, or out of scope now)."""
        keys = [p["key"] for p in todo] + [p["key"] for p in relabel]
        if not keys:
            return {}
        plans = {p["key"]: p for p in todo}
        calls = [("get_jira_issue", {"issue_key": k, "fields": detail_fields(), "comment_limit": 1}) for k in keys]

        def ok(text, n):
            page = as_page(text)
            return not isinstance(page, dict) and ad.issue_text_complete(ad.unwrap(page), keys[n])
        skip = {}
        # Attempts 3 and 4: the same call as the read that confirms the update afterwards (attempt 1),
        # which must be a new request.
        for n, (key, text) in enumerate(zip(keys, self.ask_retrying(calls, ok, attempt=3), strict=True)):
            bug, record = parse_detail(ad.unwrap(as_page(text)), key) if ok(text, n) else ({}, None)
            if record is None or record["fields_missing"]:
                skip[key] = "the bug could not be read again just before writing"
                continue
            status = TRIAGE_STATUS.get(key.split("-")[0])
            if bug.get("issue_type") != "Bug" or bug.get("status") != status:
                skip[key] = (f"no longer a {status} bug just before writing (now {bug.get('issue_type') or '?'}, "
                             f"{bug.get('status') or '?'})")
                continue
            if key not in decisions:  # a relabel bug: only its scope is checked
                continue
            if record["triaged_before"]:  # another run (a Run Now beside the scheduled one) commented first
                skip[key] = "another chai-bot run triaged it since this run read it: that run adds the label"
                continue
            planned = plans[key]["workstreams"]
            now = ["USHIFT"] if key.startswith("USHIFT-") else br.bug_workstreams(br.names(bug.get("components")))
            if set(now) != set(planned):  # its rule values (Release Blocker, QA Contact) were for the old ones
                skip[key] = ("its components changed since chai-bot read the bug (now "
                             f"{', '.join(br.names(bug.get('components'))) or 'none'}): the next run triages it again")
                continue
            d = decisions[key]
            # Set by someone since the first read: kept as they are, and not "left for people".
            d["kept"] = [s[0] for s in d["set"] if not br.empty_now(s[0], bug)]
            d["set"] = [s for s in d["set"] if br.empty_now(s[0], bug)]
            d["left"] = [x for x in d["left"] if br.empty_now(x[0], bug)]  # filled since: not "left empty"
            if br.has_customer_case(bug):  # a case added since the first read: these stay with the team lead
                lead = [s for s in d["set"] if s[0] in (br.SEVERITY, "priority", br.RELEASE_BLOCKER)]
                d["set"] = [s for s in d["set"] if s not in lead]
                d["left"] = [(f, "customer case: for the team lead") for f, _, _ in lead] + d["left"]
        return skip

    def write_all(self, final, decisions, accounts, relabel=()):
        """The writes, each round's calls made at once: a last read of the fields to set (only
        still-empty fields are written); the updates; each bug's comment (built from what its
        update did, its stored text placed by ``embeds``) with a read that confirms its fields;
        then the triaged label on each bug whose comment was posted, and on each bug ``relabel``
        names (its comment was posted on an earlier run, its label never added). A bug whose
        update failed gets no comment and no label, so the next run triages it again. Returns
        key → result."""
        todo = [p for p in final if p["action"] == "triage"]
        skip = self.fresh_values(todo, decisions, relabel)
        updates = {}
        for p in todo:
            args = br.update_args(p["key"], decisions[p["key"]]["set"], accounts)
            if args and p["key"] not in skip:
                updates[p["key"]] = ("priv_jira_update_issue", args, 1)
        answered = dict(zip(updates, self.ask(list(updates.values())), strict=True)) if updates else {}
        results, done = {}, []
        for p in todo:
            key = p["key"]
            if key in skip:
                results[key] = {"update": f"not made: {skip[key]} (nothing written)"}
                continue
            if key in answered:
                failed = update_failed(answered[key], key)
                if failed:
                    results[key] = {"update": f"{failed} (nothing else written: the next run tries again)"}
                    continue
            results[key] = {"update": "done" if key in answered else "nothing to set"}
            done.append(p)
        self.comment_texts = {comment_name(p["key"]): br.comment(p, decisions[p["key"]], accounts) for p in done}
        comments = [("comment_on_jira_issue", {"issue_key": p["key"], "comment_text": "{embed:" + COMMENT_EMBED + "}",
                                               "embeds": {COMMENT_EMBED: COMMENT_REF + comment_name(p["key"])}}, 1)
                    for p in done]
        checks = [("get_jira_issue", {"issue_key": p["key"], "fields": detail_fields(), "comment_limit": 1}, 1)
                  for p in done if decisions[p["key"]]["set"]]
        try:
            got = self.ask(comments + checks) if done else []
        except NeedRound as need:
            need.texts = self.comment_texts  # stored by the coordinator, placed by embeds
            raise
        for (tool, args, _), text in zip(comments, got[:len(comments)], strict=True):
            results[args["issue_key"]]["comment"] = write_outcome(tool, text, args["issue_key"]) or "done"
        for (_, args, _), text in zip(checks, got[len(comments):], strict=True):
            key = args["issue_key"]
            page = as_page(text)
            body = ad.unwrap(page) if not isinstance(page, dict) else ""
            if answer_name("get_jira_issue", body) != key or not ad.issue_text_complete(body, key):
                results[key]["confirmed"] = "not confirmed: the read did not return this bug whole"
                continue
            bug, record = parse_detail(body, key)
            if record["fields_missing"]:
                results[key]["confirmed"] = "not confirmed: the read did not show this bug's fields unambiguously"
                continue
            wrong = [br.FIELD_NAMES[f] for f, v, _ in decisions[key]["set"]
                     if not br.confirmed(f, v, bug.get(f) if f != "components" else bug["components"],
                                         accounts)]
            results[key]["confirmed"] = "all fields" if not wrong else f"not shown: {', '.join(wrong)}"
        for p in relabel:
            if p["key"] in skip:
                results[p["key"]] = {"label": f"not added: {skip[p['key']]}"}
        to_label = ([p["key"] for p in done if results[p["key"]].get("comment") == "done"]
                    + [p["key"] for p in relabel if p["key"] not in skip])
        for p in done:
            if results[p["key"]].get("comment") != "done":
                results[p["key"]]["label"] = "not added, as the comment was not posted"
        labels = [("add_free_jira_labels", {"issue_key": k, "labels": br.TRIAGED_LABEL}, 1) for k in to_label]
        for (tool, args, _), text in zip(labels, self.ask(labels) if labels else [], strict=True):
            results.setdefault(args["issue_key"], {})["label"] = write_outcome(tool, text, args["issue_key"]) or "done"
        return results


def comment_name(key):
    """The name a bug's comment text is stored under (``texts`` of the write round)."""
    return f"comment-{key}"


def page_bug(issue):
    """An adapted triage page issue → the values :func:`_bug_rules.plan` reads."""
    raw = issue.get("triage_raw") or {}
    assignee = issue.get("assignee") or {}
    return dict(raw, key=issue["key"], summary=issue.get("summary") or "",
                issue_type=(issue.get("issue_type") or {}).get("name") or "",
                status=(issue.get("status") or {}).get("name") or "",
                priority=(issue.get("priority") or {}).get("name") or "",
                assignee=assignee.get("display_name") or "" if isinstance(assignee, dict) else "",
                components=", ".join(c["name"] for c in issue.get("components") or []),
                created=issue.get("created") or "")


_BRIEF_HEAD = ("Type:", "Components:", "Affects Versions:", "Labels:", "Target Version:")


TEST_PLAN_PR = "test_plan_pr"
TEST_PLAN_REPO = "openshift-eng/edge-context"  # where test plans are written (test-plans/)
_COMMENTED = re.compile(r"(?m)^\s*Comments: [1-9]\d* total")
# A comment that may say no test plan is needed: only these spikes are judged (any wording is
# then read by chai-bot; a spike with no such comment has no test plan PR yet).
_NO_PLAN_HINT = re.compile(r"(?i)\b(not (?:needed|required|necessary|applicable)|no (?:new )?(?:test ?plan|qe|qa)\b|"
                           r"unnecessary|won.?t do|net.new|no need|existing (?:test ?)?plan|already covered)")
NO_TEST_PLAN_PR, TEST_PLAN_NOT_NEEDED = "none", "not needed"  # "not needed": a spike comment says why


def test_plan_brief(text):
    """What chai-bot reads to judge a test plan spike's PRs: :func:`bug_brief`, then every line
    that names a pull request (cut short), wherever it is: the description's end is often where
    a plan's PR is cited."""
    lines = [" ".join(ln.split())[:300] for ln in (text or "").splitlines() if _PR_URL.search(ln)]
    return bug_brief(text) + ("\n\nLines naming a pull request:\n" + "\n".join(dict.fromkeys(lines)) if lines else "")


def bug_brief(text):
    """What chai-bot reads to judge a bug, at most :data:`BRIEF_CHARS` characters: its title, type
    and versions lines, the titles of its remote links (pull requests), its attachment names, the
    head of its description and its 3 newest comments (each cut short). Enough to judge Severity,
    Priority, Affects Version and Story Points; reading the whole text of 10 bugs is what made
    judging slow."""
    lines = (text or "").splitlines()
    head, links, files, desc, comments = [], [], [], [], []
    part = "head"
    for line in lines:
        bare = line.strip()
        if part in ("head", "links", "files"):
            if re.match(r"^\[" + ad.KEY_PATTERN + r"\]", bare) or bare.startswith(_BRIEF_HEAD):
                head.append(bare)
                part = "head"
            elif bare.startswith("Remote Links:"):
                part = "links"
            elif bare.startswith("Attachments ("):
                part = "files"
            elif bare.startswith("Description:"):
                part = "description"
                rest = bare[len("Description:"):].strip()
                if rest and rest != "(empty)":
                    desc.append(rest)
            elif part == "links" and bare.startswith("- "):
                links.append(bare[2:].rsplit(": http", 1)[0])
            elif part == "files" and bare.startswith("- "):
                files.append(bare[2:].split(" (")[0].split(",")[0])
            elif bare.startswith(("Linked Jira Issues:", "URL:")):
                part = "head"
            continue
        if bare.startswith(("Requested fields:", "Description for edits:", "Description ADF:")):
            part = "skip"
            continue
        if re.match(r"^Comments:", bare):
            part = "comments"
            continue
        if part == "description":
            desc.append(line)
        elif part == "comments":
            m = re.match(r"^(\d+)\. (.*)$", bare)
            if m:
                comments.append(m.group(2))
            elif comments and bare:
                comments[-1] += " " + bare
    out = head[:]
    if links:
        out.append("Pull requests and links: " + "; ".join(links[:5]))
    if files:
        out.append("Attachments: " + ", ".join(files[:8]))
    body = " ".join(" ".join(desc).split())
    out.append("Description: " + (body[:1200] + " …" if len(body) > 1200 else body or "(empty)"))
    for c in comments[:3]:
        c = " ".join(c.split())
        out.append("Comment: " + (c[:300] + " …" if len(c) > 300 else c))
    brief = "\n".join(out)
    return brief if len(brief) <= BRIEF_CHARS else brief[:BRIEF_CHARS - 2] + " …"


JUDGEMENTS_FILE = "judgements.json"
JUDGE_ASKED_FILE = "judge_asked.json"  # the test plan spikes already sent to chai-bot this run


def load_judgements(state_dir):
    path = os.path.join(state_dir, JUDGEMENTS_FILE)
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as fh:
        value = json.load(fh)
    return value if isinstance(value, dict) else {}


def judge_request(plans):
    """The ``judge`` result: for each bug, the fields chai-bot judges, with their allowed values,
    and the bug's text to judge from."""
    allowed = {br.SEVERITY: list(br.SEVERITIES), "priority": list(br.PRIORITIES),
               "versions": "one or more X.Y versions the description names (e.g. 4.22, 5.0.z)",
               br.STORY_POINTS: list(br.BUG_POINTS), br.RELEASE_BLOCKER: list(br.BLOCKER_VALUES)}
    return {"status": "judge", "bugs": [
        {"key": p["key"], "summary": p["summary"], "customer_case": p["customer"],
         "fields": [{"field": f, "name": br.FIELD_NAMES[f], "allowed": allowed[f]} for f in p["judge"]],
         "bug_text": p["brief"]} for p in plans],
        "points_scale": {str(k): v for k, v in br.POINTS_MEANING.items()}}


def write_failed(text):
    """Why a write call failed, or None when it did."""
    if text is None:
        return "no answer"
    value = parse_json_answer(text)
    if isinstance(value, dict) and value.get("error") is not None:
        return " ".join(str(value["error"]).split())[:200]
    body = text if isinstance(text, str) else json.dumps(text)
    if body.strip().startswith("Error"):
        return " ".join(body.split())[:200]
    return None


def update_failed(text, key):
    """Why an update answer is not a success for ``key``, or None: only "Updated <key>" is."""
    failed = write_failed(text)
    body = ad.unwrap(text) if isinstance(text, (str, dict)) else ""
    if failed:
        return failed
    if answer_name("priv_jira_update_issue", body) != key or not str(body).lstrip().startswith("Updated "):
        return "the answer does not confirm the update: " + " ".join(str(body).split())[:150]
    return None


def write_outcome(tool, text, key):
    """Why a comment or label answer is not a success for ``key``, or None."""
    failed = write_failed(text)
    if failed:
        return failed
    if answer_name(tool, text) != key:
        return "the answer does not name this bug: " + " ".join(str(ad.unwrap(text)).split())[:150]
    return None


def triage_text(final, decisions, accounts, listed, waiting, unread, writes, results=None, out_of_time=False,
                relabel=()):
    """The triage run's Slack post: one top post and a thread reply per triaged bug. Bugs only
    listed for the team leads (nothing changed) are a count: the weekly report's Bugs section names
    them. ``out_of_time``: the run reached its write deadline before writing, so nothing was written."""
    triaged = [p for p in final if p["action"] == "triage"]
    head = ("🧪 *Bug triage test (nothing written)*" if not writes else "*Bug triage by chai-bot*")
    count = (f"{len(listed)} bug{'' if len(listed) == 1 else 's'} listed for the team leads "
             f"(nothing changed: see the weekly report's Bugs section)")
    if out_of_time:
        top = (f"{head} · ⚠️ out of time before writing: nothing written; the next run triages these "
               f"{len(triaged)} bug{'' if len(triaged) == 1 else 's'}" + (f" · {count}" if listed else ""))
        return thread_marked(top, [])
    # With writes, a bug counts as triaged once its comment is posted; the rest are named apart.
    done = (len(triaged) if not writes
            else sum((results or {}).get(p["key"], {}).get("comment") == "done" for p in triaged))
    top = (f"{head} · {done} bug{'' if done == 1 else 's'} "
           f"{'would be ' if not writes else ''}triaged"
           + (f", {len(triaged) - done} not (reason in the thread)" if len(triaged) > done else "")
           + (f", {len(waiting)} waiting for the next run" if waiting else "")
           + (f" · {count}" if listed else ""))
    replies = []
    for p in triaged:
        d = decisions[p["key"]]
        lines = [f"<{JIRA_BROWSE}{p['key']}|{p['key']}> {slack_text(p['summary'])}"
                 + (" · Customer case" if p["customer"] else "")]
        if not writes:
            lines += [f"• {slack_text(x)}" for x in br.would_set_lines(p, d)]
            lines.append(f"Comment it would add (and the label {br.TRIAGED_LABEL}):")
            lines.append("```" + slack_text(br.comment(p, d, accounts)) + "```")
        else:
            r = (results or {}).get(p["key"], {})
            if "comment" not in r:
                lines.append(f"• update: {r.get('update')}")
            else:
                lines.append(f"• update: {r.get('update')} · comment: {r.get('comment')} · label: "
                             f"{r.get('label')} · re-read: {r.get('confirmed', 'nothing to confirm')}")
                if d.get("kept"):
                    lines.append("• already set by someone since chai-bot read it (kept): "
                                 + ", ".join(br.FIELD_NAMES[f] for f in d["kept"]))
                lines += [f"• left for people: {br.FIELD_NAMES[f]} ({slack_text(why)})" for f, why in d["left"]]
        replies.append("\n".join(lines))
    if relabel:
        rows = []
        for p in relabel:
            outcome = (results or {}).get(p["key"], {}).get("label") if writes else f"would add {br.TRIAGED_LABEL}"
            rows.append(f"• <{JIRA_BROWSE}{p['key']}|{p['key']}>: {outcome}")
        replies.append("*Triaged on an earlier run, label missing (no new comment; the label's outcome is on each line)*\n" + "\n".join(rows))
    if unread:
        replies.append("*Not triaged*\n" + "\n".join(
            f"• <{JIRA_BROWSE}{p['key']}|{p['key']}>: {why}" for p, why in unread))
    return thread_marked(top, replies)
