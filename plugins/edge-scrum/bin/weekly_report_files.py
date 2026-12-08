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

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import chai_jira_adapter as ad  # noqa: E402

BIN = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = "state.json"

# Tools the coordinator calls for this script; the compact ``match`` names them all.
TOOLS = ("query_jira", "get_jira_issue", "list_jira_board_sprints", "list_product_pages_entities",
         "browse_product_pages_schedule", "github_file_content", "resolve_identity",
         "get_jira_create_meta", "github_pr_checks")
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
            packed = [e for e in entries if isinstance(e, dict) and e.get("tool") == PAGE_TOOL]
            others = [e for e in entries if not (isinstance(e, dict) and e.get("tool") == PAGE_TOOL)]
            compact_obj = {f"T{n}": e for n, e in enumerate(others, 1)} if others or not packed else None
        _file_pages(state_dir, state, rnd, pages, loaded, answers, packed)
        if calls or compact_obj is not None:
            _file_compact(state, rnd, calls, compact_obj, answers)
    except StateError:
        # Whatever failed, this attempt's pages are not this round's on a redo: it takes
        # only pages numbered above them.
        given = pages.values() if isinstance(pages, dict) else (pages or [])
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


def _file_pages(state_dir, state, rnd, pages, loaded, answers, packed=()):
    """File each query_jira page under its request. ``pages`` maps each query_jira request's id to
    the result_id its call returned (the coordinator writes it from its own calls, so call order
    and timing do not matter). A list (a skill copy from before the mapping) is filed as before:
    the handles numbered above every earlier round's, in call order. Every request that found issues needs one result_id, all different
    and newer than every earlier round's (and than a failed attempt of this round). Anything else
    is a call left out, added or mismatched: :class:`StateError`, and the round is asked again,
    never guessed. (A page that does not honor its ``key <`` bound is caught by the paging check,
    which sends that page again once.)"""
    reqs = [r for r in rnd["requests"] if r["tool"] == PAGE_TOOL]
    # A search with no match has no result_id: compact packed it, and its text names the JQL.
    for entry in packed:
        result = entry.get("result")
        text = ad.unwrap(result if isinstance(result, (str, dict)) else json.dumps(result))
        m = _NO_ISSUES.match(text.strip()) if isinstance(text, str) else None
        req = next((r for r in reqs if m and r["args"].get("jql") == m.group(1).strip()), None)
        if req is None:  # a failed call: which request it answers is not known
            raise StateError(f"round {rnd['round']}: a query_jira answer without a result_id cannot be matched to "
                             f"its request: {' '.join(str(text)[:150].split())}")
        reqs.remove(req)
        name = f"{req['id']}.txt"
        with open(os.path.join(answers, name), "w", encoding="utf-8") as fh:
            fh.write(text)
        state["answers"][req["key"]] = name
    floor = max(state.get("last_page_seq", -1), rnd.get("page_floor", -1))
    if not (isinstance(pages, (list, tuple)) and pages):
        mapping = {str(k).strip(): str(v or "").strip() for k, v in pages.items()} if isinstance(pages, dict) else {}
    else:
        # A skill copy from before the request-ID mapping (chai-bot caches a skill for up to 30
        # minutes, the scripts are fetched fresh) passes every stored result ID as a list: its
        # pages are the handles numbered above every earlier round's, in call order.
        new = [h for h in page_handles(pages) if int(_PAGE_HANDLE.match(h).group(1)) > floor]
        if len(new) != len(reqs):
            raise StateError(f"round {rnd['round']}: {len(new)} new query_jira page(s) were loaded, "
                             f"{len(reqs)} were requested")
        mapping = {req["id"]: handle for req, handle in zip(reqs, new, strict=True)}
    chosen, seqs = [], {}
    for req in reqs:
        handle = mapping.get(req["id"], "")
        m = _PAGE_HANDLE.match(handle)
        if not m:
            raise StateError(f"round {rnd['round']}: no query_jira result_id was given for request {req['id']}"
                             + (f" ({handle!r} is not one)" if handle else ""))
        seqs[handle] = int(m.group(1))
        chosen.append((req, handle))
    stale = [h for h, n in seqs.items() if n <= floor]
    if len(seqs) != len(chosen) or stale:
        raise StateError(f"round {rnd['round']}: the query_jira result_ids given are "
                         + ("not all different" if len(seqs) != len(chosen) else f"from an earlier round ({stale[0]})"))
    texts = {}
    for req, handle in chosen:
        got = json.loads(_loaded_answer(loaded, handle))
        if "value" in got:
            why = sprint_page_gap(req["args"], got["value"])
            if why:  # load_round records this attempt's pages as the floor: a redo takes only newer ones
                raise StateError(f"round {rnd['round']}: the page given for request {req['id']} is not its "
                                 f"answer ({why})")
            texts[req["id"]] = got["value"]
        else:
            texts[req["id"]] = json.dumps({"error": f"query_jira result {handle} could not be loaded: {got.get('error')}"})
    for req, handle in chosen:
        state.setdefault("page_seqs", {})[req["key"]] = seqs[handle]
        name = f"{req['id']}.txt"
        with open(os.path.join(answers, name), "w", encoding="utf-8") as fh:
            fh.write(texts[req["id"]])
        state["answers"][req["key"]] = name
    if seqs:
        state["last_page_seq"] = max([floor, *seqs.values()])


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
    if len(labels) != len(calls):
        raise StateError(f"round {rnd['round']}: the compact object holds {len(labels)} result(s), "
                         f"{len(calls)} were requested")
    for label, req in zip(labels, calls, strict=True):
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


def round_out(number, requests, redo=None):
    """A round as the coordinator makes it: its tool calls in order, and the stored values
    the sandbox loads by handle."""
    out = {"status": "fetch", "round": number,
           "requests": [{k: r[k] for k in ("id", "tool", "args")} for r in requests if r["tool"] != LOAD],
           "loads": [r["args"]["result_id"] for r in requests if r["tool"] == LOAD],
           "pages": sum(r["tool"] == PAGE_TOOL for r in requests),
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
    return ("Sprint-end check-in not posted" if inputs.get("mode") == "checkin"
            else "Weekly health report not posted")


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
    if len(redone) >= REDOS:
        return None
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
        value = lists[0]
    if not isinstance(value, list):
        return {"error": "schedule answer not readable"}
    keep = ("name", "date", "date_start", "date_finish", "start", "end")
    return [{k: t.get(k) for k in keep if t.get(k) is not None} for t in value if isinstance(t, dict)]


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
GATE_JQL = ('project = OCPSTRAT AND issuetype = Feature AND labels in ("ocpedge-plan", "microshift") '
            'AND status != Closed AND "Target Version" is not EMPTY')
FEATURES_JQL = ('project = OCPSTRAT AND issuetype = Feature AND labels in ("ocpedge-plan", "microshift") '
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


class Queries:
    """The report's Jira queries. One place, so tests can point them at synthetic projects."""

    def __init__(self, board_id=BOARD_ID, sprint_projects=SPRINT_PROJECTS, epic_projects=EPIC_PROJECTS,
                 gate_jql=GATE_JQL, features_jql=FEATURES_JQL, bugs_jql=BUGS_JQL,
                 field_epics_jql=FIELD_EPICS_JQL, story_projects=SPRINT_PROJECTS, spike_projects=EPIC_PROJECTS,
                 roster=(ROSTER_REPO, ROSTER_PATH)):
        self.board_id, self.sprint_projects, self.epic_projects = board_id, sprint_projects, epic_projects
        self.gate, self.features, self.bugs, self.field_epics = gate_jql, features_jql, bugs_jql, field_epics_jql
        self.story_projects, self.spike_projects, self.roster = story_projects, spike_projects, roster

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


def _complete(name, adapted):
    if not adapted["fetch"]["complete"]:
        raise Incomplete(f"{name} fetch incomplete: {'; '.join(adapted['fetch']['problems'])}")
    return adapted


class Engine:
    """One weekly report, replayed from the answers received so far.

    The steps are the weekly report's shared fetch plan, ported from the chain
    test's ``WeeklyRun``: the board listing, roster, Product Pages and release Feature
    gate; then waves of Jira fetches, each built from the last one's results. Each call
    of :meth:`ask` is one round: the answers it needs are used if they were received,
    else the round is asked for (:class:`NeedRound`)."""

    def __init__(self, state_dir, inputs, queries=None):
        self.dir, self.q = state_dir, queries or Queries()
        self.answers = Answers(state_dir)
        self.today = inputs["today"]
        self.inputs = inputs
        self.work = os.path.join(state_dir, "work")
        os.makedirs(self.work, exist_ok=True)
        self.missing, self.left, self.read_cache = [], {}, {}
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

    def with_whole_values(self, pages, page_seqs=None):
        """Each page with its shortened field values read whole (Jira paging step 7): one more
        round for the reads, each sent again once when it fails. A value still not read whole
        stays shortened, and the adapter makes its fetch incomplete."""
        page_seqs = page_seqs or [None] * len(pages)
        wanted = [(i, n, call) for i, text in enumerate(pages) if isinstance(text, str)
                  for n, call in shortened_value_calls(ad.unwrap(text), page_seqs[i])]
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
                                                               [seqs.get(request_key(*c)) for c in page_calls])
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

    def ask_retrying(self, calls, ok):
        """Answers for ``calls`` (``(tool, args)``): each call whose answer is not ``ok`` is sent
        again once, and its second answer is used. ``ok(text)``, or ``ok(text, index)`` when the
        check depends on the call (an answer that must be for that call's release)."""
        def is_ok(text, i):
            try:
                return ok(text, i)
            except TypeError:
                return ok(text)
        first = self.ask([(t, a, 1) for t, a in calls])
        again = [i for i, text in enumerate(first) if not is_ok(text, i)]
        if not again:
            return first
        second = self.ask([(calls[i][0], calls[i][1], 2) for i in again])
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
        needed = set(candidates)
        for release in candidates:
            lower = [r for r in listed if sc.parse_version(r) < sc.parse_version(release)]
            if lower:
                needed.add(max(lower, key=sc.parse_version))
        needed = sorted(needed, key=sc.parse_version)
        asked = [r for r in needed if r in listed]
        calls = [("browse_product_pages_schedule", {"entity_id": listed[r]}) for r in asked]
        # Answers are matched to calls by order, and all are the same tool, so each answer must
        # show it is that release's schedule; one that does not is asked for again once.
        answers = (dict(zip(asked, self.ask_retrying(
            calls, lambda t, i: not isinstance(release_schedule(t, asked[i]), dict)), strict=True))
                   if calls else {})
        out = {}
        for r in needed:
            if r not in listed:
                out[r] = []
                continue
            out[r] = release_schedule(answers[r], r)
        return out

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
                                links_problems=links_problems)

    def spikes_from(self, tag, features_fetch, spikes_fetch, refinement_closed):
        _complete("refinement-sprint spikes", spikes_fetch)
        spikes = json.loads(json.dumps(spikes_fetch))
        problems = ad.attach_issue_links(spikes, {i["key"]: self.read_cache.get(i["key"]) for i in spikes["issues"]})
        if problems:
            raise Incomplete(f"spike links incomplete: {'; '.join(problems)}")
        self.take_left(*self.linked_batches)
        linked = {f["key"]: self.linked[f["key"]] for f in features_fetch["issues"]}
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
                                  week=self.ctx["current_sprint"]["week"], epic_issue_counts_why=why)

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
        bc = window["branch_cut_sprint"]["number"]
        entries = [s for s in self.release_results[tag]["sprint_availability"] if s["number"] <= bc]
        capacity = cr.release_capacity(velocity, entries, self.today)
        self.take_left(data["names"]["ref_spikes"][tag])
        features, spikes = self.spikes_from(tag, f, data["fetched"][data["names"]["ref_spikes"][tag]], True)
        args = ["--features", os.path.join(self.work, f"features_{tag}.json"), "--epics", epics_file,
                "--stories", stories_file, "--bugs", bugs_file, "--roster", self.roster_file,
                "--remaining-sprints", str(capacity["remaining_sprints"]),
                "--availability", capacity["availability_csv"],
                "--version", tag, "--today", self.today, "--first-sprint", str(window["refinement_sprint"]["number"]),
                "--pencils-down", str(bc), "--focus-priorities", "Blocker,Critical,Major",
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
                                 links_problems=problems)

    # -- the report
    def run(self):
        """The report: ``{"status": "report", "text"}`` or ``{"status": "incomplete", "text"}``.
        Raises NeedRound while answers are missing."""
        q = self.q
        # Round 1: everything that needs nothing else (one tool round).
        self.ask([("list_jira_board_sprints", {"board_id": str(q.board_id), "max_results": 100}, 1),
                  ("github_file_content", {"repo": q.roster[0], "path": q.roster[1]}, 1),
                  ("list_product_pages_entities", {"kind": "product", "shortname": "openshift"}, 1),
                  self._page_call(ad.page_jql(q.gate), "feature_gate", 1)])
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
        self.release_results = {r: sc.build_context(dict(base, release=r)) for r in candidates}
        windows = [result["release"] for result in self.release_results.values()]
        sections, missing = cr.select_sections(self.ctx, windows, gate)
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
        specs = ([{"name": f"velocity_{s['number']}", "kind": "velocity", "jql": q.sprint(s["id"])}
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
        feats = {}
        for sec in sections:
            tag = sec["release"]
            feats[tag] = (cr.gate_features(gate_fetch, tag) if sec["kind"] == cr.REFINEMENT
                          else fetched[names["features"][tag]])
        # Wave 2: one release epics fetch, the decision 0024 epics, the spikes blocking each
        # feature, and the links of the blocked candidates and refinement-sprint spikes.
        keys_by_rel = {t: [i["key"] for i in f["issues"]] for t, f in feats.items() if f["fetch"]["complete"]}
        all_keys = sorted(set().union(*keys_by_rel.values()), key=cr._key_number) if keys_by_rel else []
        chunks = [all_keys[n:n + EPIC_KEY_BATCH] for n in range(0, len(all_keys), EPIC_KEY_BATCH)]
        specs = [{"name": f"epics_{n + 1}" if n else "epics", "logical": "epics", "kind": "epics",
                  "jql": q.epics(chunk)} for n, chunk in enumerate(chunks)]
        specs.append({"name": "field_epics", "kind": "field_epics", "jql": q.field_epics})
        linked_chunks, seen = [], set()
        for t in keys_by_rel:
            mine = [i["key"] for i in feats[t]["issues"] if i["key"] not in seen]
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
        scrum_master = self.inputs.get("scrum_master")
        mentions = self.mentions(sprint, computed, gaps, scrum_master)
        failure = cr.sprint_health_failure(sprint, self.missing)
        if failure is not None:
            return {"status": "incomplete", "text": failure}
        report = cr.build_report(sprint, computed, self.missing, mentions, team_owner=scrum_master, epic_gaps=gaps,
                                 attached=True)
        page = html_report.render(report, sprint, computed, gaps, self.issue_index, self.today)
        return {"status": "report", "text": weekly_post(report), "html": page}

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
    asked = (value.get("input") or {}).get("identifier") if isinstance(value, dict) else None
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


def weekly_post(report):
    """What the weekly report posts in Slack: the top post, and in its thread the CC line naming
    everyone with items. Each section's detail is in the HTML report attached after it."""
    return thread_marked(report["top_post_text"], list(report.get("cc") or []))


def thread_marked(top_post, replies):
    """One text the scheduler posts as a top post and its thread replies."""
    if not replies:
        return top_post
    return f"{top_post}\n{THREAD_DETAILS}\n" + f"\n{THREAD_BREAK}\n".join(replies)


# ---------------------------------------------------------------- entry point


RUN_FILES = (STATE_FILE, "inputs.json", "answers", "work")


def step(state_dir, compact_obj=None, inputs=None, queries=None, mode=None, loaded=None, pages=None):
    """One turn of the loop: file the last round's results (``compact_obj``, and the values
    ``loaded`` by handle), then return the next round, the report, or the reason it cannot
    be posted. Called with ``inputs`` and no results, it starts a new run: an earlier run's
    rounds and answers in ``state_dir`` are removed."""
    os.makedirs(state_dir, exist_ok=True)
    if inputs is not None and compact_obj is None and loaded is None and pages is None:
        for name in RUN_FILES:
            path = os.path.join(state_dir, name)
            if os.path.isdir(path):
                shutil.rmtree(path)
            elif os.path.exists(path):
                os.remove(path)
    inputs_file = os.path.join(state_dir, "inputs.json")
    if inputs is not None and mode:
        inputs = dict(inputs, mode=mode)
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
                return {"status": "incomplete", "text": f"{_not_posted(inputs)}: {exc}"}
            return redo
    mode = mode or inputs.get("mode") or "weekly"
    engine = CheckinEngine if mode == "checkin" else Engine
    try:
        return engine(state_dir, inputs, queries).run()
    except NeedRound as need:
        return new_round(state_dir, need.requests)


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
        got = self.wave(specs)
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
        details = self.issue_details(cand_keys)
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
        mentions = self.owner_mentions(owners + ([{"assignee": {"email": sm_email}}] if sm_email else []))
        later = [s for s in sc.board_sprints(listing, q.board_id)
                 if str(s.get("state")).lower() == "future" and s["start"] >= sprint["start"]]
        next_sprint = min(later, key=lambda s: (s["start"], s["end"]))["name"] if later else None
        return self.render(sprint, next_sprint, issues("not_started"), looks_done, why, not_checked, carrying,
                           unassigned, no_sprint, comp_epics, comp_issues, components, mentions,
                           (scrum_master, mentions.get(sm_email) if sm_email else None))

    def stop(self, line):
        return {"status": "incomplete", "text": line}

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
               no_sprint, comp_epics, comp_issues, components, mentions, scrum_master):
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
        top = [f":spiral_calendar_pad: *{this} {ends}: please update your Jira tickets before {then} planning*", "",
               "chai-bot changed nothing in Jira; each owner makes the changes.", ""]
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
                tickets.setdefault(r["person"], set()).add(r["key"])
        for i in not_started + looks_done + not_checked + carrying + no_sprint + comp_epics + [i for i, _, _ in comp_issues]:
            email_of.setdefault(person(i), (i.get("assignee") or {}).get("email"))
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
                  "no component": n_epics + n_tickets, "not checked": len(not_checked), "no owner": len(unassigned)}
        page = html_report.render_checkin(
            title=f"{this} check-in",
            lead=[f"{this} {ends}{'' if ' on ' in ends else ' (' + str(sprint['end'])[:10] + ')'}. Before {then} planning, each owner updates their tickets in "
                  "Jira: chai-bot changed nothing.",
                  f"Once per sprint, on the weekday before planning, chai-bot lists the open {this} tickets that need their owner. "
                  "A ticket can be in two sections; each person is counted once."],
            sections=[s for s in sections if s["rows"]], today=self.today, search=JIRA_SEARCH)
        return {"status": "checkin", "sprint": {"id": sprint["id"], "name": sprint["name"]},
                "next_sprint": next_sprint, "counts": counts, "text": thread_marked("\n".join(top), cc), "html": page,
                "empty": not any(counts.values())}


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
