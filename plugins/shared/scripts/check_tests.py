#!/usr/bin/env python3
"""check_tests.py — mechanical checker for the edge test criteria (ADR 0025 draft).

Checks the mechanically-checkable subset of the criteria on test files:
  C1  intent     — documentation present, states what is verified, no doc placeholders
  C2  traceability — traceability markers cite specific tests; AC map built from code
  C3  topology   — test names the topology (or from->to transition) it exercises
  C7  dedupe     — duplicate suspects: same AC claimed + similar names
  C8  cost       — declared only if a CI window is configured (warning, not failure)

Framework support via swappable extractors: Robot Framework (.robot) and
Ginkgo (.go). New target = new extractor.

Usage:
  check_tests.py [options] <files-or-dirs>...

Options:
  --topologies SNO,TNA,TNF,compact   known topology tags (default: the union set)
  --ticket-acs "1,2,3"               acceptance-criterion numbers to check coverage against
  --ci-window MINUTES                emit a C8 note (suite runtime estimation is the
                                     skill's job; this only carries the declaration)

Output: per-test PASS/FAIL/WARN lines, a summary, and the AC->test map.
Every run ends with WHAT THIS CHECK DOES NOT PROVE — read it.

Exit code: 0 if no FAIL, 1 otherwise.
"""

import argparse
import os
import re
import sys

DEFAULT_TOPOLOGIES = ["SNO", "TNA", "TNF", "compact", "single-node", "HA"]

DOC_PLACEHOLDER = re.compile(r"\bsee\s+\S+\.(md|txt)\b", re.IGNORECASE)
VERIFY_SENTENCE = re.compile(r"verify\s+that", re.IGNORECASE)
JIRA_KEY = re.compile(r"\b([A-Z][A-Z0-9]+-\d+)\b")


# ---------------------------------------------------------------- extractors

class Test:
    """Framework-neutral representation of one test case."""

    def __init__(self, name, doc, tags, markers, file, line, kind="robot"):
        self.name = name          # test title
        self.doc = doc            # documentation text ('' if none)
        self.tags = tags          # list of tags
        self.markers = markers    # list of (ticket, ac_number) traceability markers
        self.file = file
        self.line = line
        self.kind = kind          # robot | ginkgo | shell

    @property
    def location(self):
        return f"{self.file}:{self.line}"


def extract_robot(path):
    """Robot Framework extractor: test cases with [Documentation], [Tags],
    and 'Fulfills <TICKET> AC #n' traceability lines."""
    tests = []
    in_cases = False
    current = None
    doc_buf, tag_buf = [], []
    active_setting = None
    with open(path, encoding="utf-8") as fh:
        for lineno, raw in enumerate(fh, 1):
            line = raw.rstrip("\n")
            stripped = line.strip()
            if line.startswith("***"):
                in_cases = stripped.lower().startswith("*** test cases")
                _flush(tests, current, doc_buf, tag_buf)
                current = None
                continue
            if not in_cases or not stripped:
                continue
            if not line[0].isspace():
                if stripped.startswith("#"):
                    # a comment line, not a test name
                    continue
                _flush(tests, current, doc_buf, tag_buf)
                current = Test(stripped, "", [], [], path, lineno)
                doc_buf, tag_buf = [], []
                active_setting = None
                continue
            if current is None:
                continue
            m = re.match(r"\[(Documentation|Tags)\]\s*(.*)", stripped, re.IGNORECASE)
            if m:
                active_setting = m.group(1).lower()
                (doc_buf if active_setting == "documentation" else tag_buf).append(m.group(2))
            elif stripped.startswith("..."):
                # Continuations belong to the setting they follow; a
                # continuation with no active setting is keyword-body text,
                # not documentation
                if active_setting == "documentation":
                    doc_buf.append(stripped[3:].strip())
                elif active_setting == "tags":
                    tag_buf.append(stripped[3:].strip())
            else:
                # a keyword call: the test body starts; docs/tags are done
                # and later continuations belong to the body, not a setting
                active_setting = None
                if doc_buf and current.doc == "":
                    current.doc = " ".join(doc_buf)
                if tag_buf and not current.tags:
                    current.tags = [t for t in " ".join(tag_buf).split() if t]
    _flush(tests, current, doc_buf, tag_buf)
    return tests


def _flush(tests, current, doc_buf, tag_buf):
    if current is not None:
        if not current.doc and doc_buf:
            current.doc = " ".join(doc_buf)
        if not current.tags and tag_buf:
            current.tags = [t for t in " ".join(tag_buf).split() if t]
        current.markers = _markers_from_text(current.name + " " + current.doc + " " + " ".join(current.tags))
        if current not in tests:
            tests.append(current)


FULFILLS = re.compile(r"Fulfills?\s+([A-Z][A-Z0-9]+-\d+)\s+AC\s*#?(\d+)", re.IGNORECASE)
AC_MENTION = re.compile(r"AC\s*#?(\d+)", re.IGNORECASE)


def _markers_from_text(text):
    markers = []
    # Line-based so a multi-AC claim ("Fulfills X AC #1 and AC #2")
    # records every AC, not just the first; multiple Fulfills matches
    # on one line each own only the ACs up to the next match
    for line in text.splitlines():
        matches = list(FULFILLS.finditer(line))
        for i, m in enumerate(matches):
            ticket = m.group(1).upper()
            seg_end = matches[i + 1].start() if i + 1 < len(matches) else len(line)
            acs = AC_MENTION.findall(line[m.start():seg_end]) or [m.group(2)]
            markers.extend((ticket, int(a)) for a in acs)
    if markers:
        return markers
    # Ginkgo-style titles sometimes carry "OCPEDGE-1234" + "AC 3" separately
    tickets = JIRA_KEY.findall(text)
    acs = AC_MENTION.findall(text)
    if len(tickets) == 1 and acs:
        return [(tickets[0].upper(), int(a)) for a in acs]
    return []


GINKGO_SPEC = re.compile(
    r'(?:^|[\s(])(?:\w+\.)?(?:It|PIt|FIt|Entry|PEntry|FEntry)\(\s*'
    r'(?:"((?:[^"\\]|\\.)*)"|`([^`]*)`)')


def _strip_go_comment(line):
    """Remove a // comment, respecting double-quoted and raw (backtick)
    strings — a title like "GET https://example.test" keeps its slashes."""
    out = []
    in_dq = False
    in_raw = False
    i = 0
    while i < len(line):
        c = line[i]
        if in_raw:
            if c == '`':
                in_raw = False
            out.append(c)
        elif c == '"' and (i == 0 or line[i - 1] != '\\'):
            in_dq = not in_dq
            out.append(c)
        elif c == '`' and not in_dq:
            in_raw = True
            out.append(c)
        elif not in_dq and line[i:i + 2] == '//':
            break
        else:
            out.append(c)
        i += 1
    return ''.join(out)


def _decode_title(raw):
    """Decode a title literal: unicode_escape only when escapes are present
    (it corrupts UTF-8 — 'café' would become 'cafÃ©' without this guard)."""
    if '\\' in raw:
        return raw.encode('utf-8').decode('unicode_escape')
    return raw


def extract_ginkgo(path):
    """Ginkgo extractor: It()/Entry() titles (double-quoted or raw-string);
    tags are bracket prefixes; traceability from Label() calls on the spec
    or the comment line directly above it."""
    tests = []
    with open(path, encoding="utf-8") as fh:
        lines = fh.readlines()
    stripped = [_strip_go_comment(l) for l in lines]
    # Per-line offsets into the joined text, so two specs sharing a title
    # each locate their own call (and a title containing 'func(' cannot
    # derail the body search, which starts after the title's closing quote)
    offsets = []
    pos = 0
    for sline in stripped:
        offsets.append(pos)
        pos += len(sline) + 1  # +1 for the newline join
    joined = "\n".join(stripped)
    for lineno, code in enumerate(stripped):
        for m in GINKGO_SPEC.finditer(code):
            raw_title = m.group(1) if m.group(1) is not None else m.group(2)
            title = _decode_title(raw_title)
            tags = re.findall(r"\[([^\]]+)\]", title)
            # Traceability convention (ADR 0025): Label("<ticket>", "ac-<n>")
            # on the spec — labels may sit on continuation lines, so scan
            # from this spec's title end to its function body
            spec_start = offsets[lineno] + m.start()
            end = offsets[lineno] + m.end()
            func_at = joined.find("func(", end)
            call_text = joined[spec_start:func_at] if func_at > end else code
            markers = _markers_from_labels(call_text)
            if not markers:
                # fallback: markers in the title, or in the comment line
                # directly above — only when that line IS a comment (an
                # adjacent spec's code must not donate its markers)
                markers = _markers_from_text(title)
                if not markers and lineno > 0:
                    preceding = lines[lineno - 1]
                    if preceding.strip().startswith("//"):
                        markers = _markers_from_text(preceding)
            if not markers:
                # fallback: the real openshift-tests-private convention —
                # a numeric test-case ID embedded in the title
                legacy = LEGACY_TEST_ID.search(title)
                if legacy:
                    markers = [(LEGACY_ID_TICKET, int(legacy.group(1)))]
            tests.append(Test(title, "", tags, markers, path, lineno + 1, kind="ginkgo"))
    return tests


LABEL_CALL = re.compile(r'Label\(\s*("[^"]*"(?:\s*,\s*"[^"]*")*)\s*,?\s*\)')
AC_LABEL = re.compile(r'^ac-(\d+)$', re.IGNORECASE)

# The real, dominant traceability convention in openshift-tests-private
# (ginkgo.Label() has zero occurrences in origin or openshift-tests-private
# as of 2026-12-10, confirmed by grep against both repos at HEAD; this
# pattern is used in 1,783 of 3,248 It() titles there — Label() is a
# forward-looking recommendation with no current adoption, not a
# replacement for this). test-porter strips this ID when porting to
# origin and does not substitute another identifier, so a ported test
# with no marker is correctly reported as a C2 gap, not a bug here.
LEGACY_TEST_ID = re.compile(
    r'Author:\w+-(?:[A-Za-z0-9_]+-)*(?:Critical|High|Medium|Low)-(\d+)-')
LEGACY_ID_TICKET = "LEGACY-TEST-ID"


def _marker_label(ticket, ac):
    """Render a marker for messages: a real ticket reads "TICKET AC #n";
    a legacy numeric test ID (no AC semantics) reads "test-id #n"."""
    if ticket == LEGACY_ID_TICKET:
        return f"test-id #{ac}"
    return f"{ticket} AC #{ac}"


def _markers_from_labels(call_text):
    """Parse Label("OCPEDGE-3272", "ac-1") style traceability labels."""
    markers = []
    for args_m in LABEL_CALL.finditer(call_text):
        labels = re.findall(r'"([^"]*)"', args_m.group(1))
        ticket = next((lbl for lbl in labels if JIRA_KEY.fullmatch(lbl.upper())), None)
        acs = [int(AC_LABEL.match(lbl).group(1)) for lbl in labels if AC_LABEL.match(lbl)]
        if ticket and acs:
            markers.extend((ticket.upper(), ac) for ac in acs)
    return markers


SHELL_CHECK = re.compile(r'\b(pass|fail)\s+["\']([^"\']+)["\']')


def extract_shell(path):
    """Shell verification-script extractor (the two-node-toolbox
    verify_prNNNN.sh pattern): checks are the quoted names passed to the
    pass/fail helpers. Traceability comes from a sibling manifest,
    <script>.trace.json: {"checks": {"<name>": {"ticket": ..., "ac": ...}}}
    — validated bidirectionally (a manifest entry with no matching script
    check is reported; a script check with no manifest entry warns)."""
    tests = []
    with open(path, encoding="utf-8") as fh:
        lines = fh.readlines()
    # The script's leading comment block carries the intent (what the
    # script verifies and why); individual check names are sub-assertions
    header = []
    for line in lines:
        if line.startswith("#"):
            header.append(line.lstrip("# ").rstrip())
        elif line.strip():
            break
    header_doc = " ".join(header)
    for lineno, line in enumerate(lines):
        if line.lstrip().startswith("#"):
            continue  # a commented-out check is not a check
        for m in SHELL_CHECK.finditer(line):
            name = m.group(2)
            if any(t.name == name for t in tests):
                continue  # pass "x" / fail "x" across branches is one logical check
            tests.append(Test(name, header_doc, [], [], path, lineno + 1, kind="shell"))
    manifest_path = os.path.splitext(path)[0] + ".trace.json"
    if os.path.exists(manifest_path):
        import json
        with open(manifest_path, encoding="utf-8") as mf:
            manifest = json.load(mf)
        by_name = {t.name: t for t in tests}
        for name, entry in manifest.get("checks", {}).items():
            ac = entry["ac"]
            if not isinstance(ac, int):
                raise ValueError(
                    f"manifest AC for {name!r} is not an integer: {ac!r} — "
                    "fractional values would silently misreport coverage")
            if name in by_name:
                by_name[name].markers = [(str(entry["ticket"]).upper(), ac)]
            else:
                # manifest names a check the script does not contain
                tests.append(Test(name, "", [], [(str(entry["ticket"]).upper(), ac)],
                                  manifest_path, 1, kind="shell-phantom"))
    return tests


EXTRACTORS = {".robot": extract_robot, ".go": extract_ginkgo, ".sh": extract_shell}


# ------------------------------------------------------------------- checks

class Report:
    def __init__(self):
        self.lines = []
        self.fails = 0
        self.warns = 0
        self.tests = []

    def fail(self, test, criterion, msg):
        self.fails += 1
        self.lines.append(f"FAIL  [{criterion}] {test.location} {test.name!r}: {msg}")

    def warn(self, test, criterion, msg):
        self.warns += 1
        self.lines.append(f"WARN  [{criterion}] {test.location} {test.name!r}: {msg}")

    def ok(self, test, criterion):
        self.lines.append(f"pass  [{criterion}] {test.location} {test.name!r}")


GINKGO_INTENT = re.compile(r"^(should|verify|it\b|when\b)", re.IGNORECASE)


def check_c1(report, test):
    if test.kind == "ginkgo":
        # Convention (ADR 0025): the Ginkgo title IS the documentation —
        # BDD style ("should ...") or an explicit "Verify that ..."
        if VERIFY_SENTENCE.search(test.name) or GINKGO_INTENT.match(test.name.strip()):
            report.ok(test, "C1")
            return
        report.fail(test, "C1",
                    'Ginkgo title states no intent — use BDD "should ..." or "Verify that ..."')
        return
    if not test.doc and not test.name_has_intent():
        report.fail(test, "C1", "no documentation and the title states no intent")
        return
    text = (test.doc or "") + " " + test.name
    if not VERIFY_SENTENCE.search(text):
        report.fail(test, "C1", 'documentation does not state what is verified ("Verify that ...")')
        return
    if DOC_PLACEHOLDER.search(text):
        report.fail(test, "C1", "documentation references a document instead of stating content")
        return
    report.ok(test, "C1")


def _name_has_intent(self):
    return bool(VERIFY_SENTENCE.search(self.name))


Test.name_has_intent = _name_has_intent


def check_c2_c7(report, tests):
    by_marker = {}
    for t in tests:
        if not t.markers:
            report.warn(t, "C2", "no traceability marker (Fulfills <TICKET> AC #n / Jira key + AC #n)")
            continue
        for ticket, ac in t.markers:
            group = by_marker.setdefault((ticket, ac), [])
            if t not in group:
                group.append(t)
    # C7 duplicate suspects: same (ticket, ac) claimed by tests with similar
    # names — only the tests forming a similar pair fail; an unrelated test
    # claiming the same AC warns as intentional-sharing candidate
    for (ticket, ac), group in by_marker.items():
        if len(group) > 1:
            members = _similar_members([g.name.lower() for g in group])
            label = _marker_label(ticket, ac)
            for idx, g in enumerate(group):
                if idx in members:
                    report.fail(g, "C7", f"duplicate suspect: also claims {label}")
                else:
                    report.warn(g, "C7", f"multiple tests claim {label} — confirm intentional")
    return by_marker


def _similar_members(names):
    """Return the set of indices belonging to any similar-name pair."""
    def tokens(n):
        return set(re.findall(r"[a-z0-9]+", n))
    toks = [tokens(n) for n in names]
    members = set()
    for i in range(len(toks)):
        for j in range(i + 1, len(toks)):
            overlap = len(toks[i] & toks[j]) / max(1, len(toks[i] | toks[j]))
            if overlap > 0.4:
                members.update((i, j))
    return members


TRANSITION = re.compile(
    r"(?:\b(\w[\w-]*)\s*(?:->|→)\s*(\w[\w-]*)\b)"   # arrow form: SNO->3-node
    r"|(?:\b(\w[\w-]*)\s+to\s+(\w[\w-]*)\b)",        # word form: SNO to 3-node
    re.IGNORECASE)


def check_c3(report, test, topologies):
    text = " ".join(test.tags) + " " + test.name + " " + (test.doc or "")
    m = TRANSITION.search(text)
    if m:
        # A transition only counts when its endpoints are known topology
        # identifiers — "fail to recover" is prose, not a transition
        endpoints = [e for e in m.groups() if e]
        known = {t.lower() for t in topologies}
        if all(e.lower() in known for e in endpoints):
            report.ok(test, "C3")
            return
    for topo in topologies:
        if re.search(rf"\b{re.escape(topo)}\b", text, re.IGNORECASE):
            report.ok(test, "C3")
            return
    report.warn(test, "C3", f"no topology named (known: {', '.join(topologies)}, or a from->to transition)")


NOT_PROVEN = """
WHAT THIS CHECK DOES NOT PROVE (read this before trusting green):
  - that documentation claims match the test's actual behavior
  - that assertions assert enough, or anything
  - that the test is worth writing (importance is not checkable)
  - testability against harness constraints, grounding against source,
    freshness of the feature (criteria C4-C6: the generate-tests skill's job)
  - runtime cost / CI-window fit beyond what is declared to this tool
"""


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("paths", nargs="+")
    ap.add_argument("--topologies", default=",".join(DEFAULT_TOPOLOGIES))
    ap.add_argument("--ticket-acs", default="", help="comma-separated AC numbers to check coverage against, e.g. '1,2,3'")
    ap.add_argument("--ticket", default="", help="ticket key the --ticket-acs numbers belong to (e.g. OCPSTRAT-2899); ACs count as covered only for this ticket")
    ap.add_argument("--ci-window", type=int, default=None, help="CI scenario window in minutes (declares C8)")
    args = ap.parse_args()

    topologies = [t.strip() for t in args.topologies.split(",") if t.strip()]
    report = Report()
    all_tests = []

    # Reject nonexistent input paths: a misspelled filename must not
    # silently pass validation with "0 tests checked"
    for p in args.paths:
        if not os.path.exists(p):
            print(f"FAIL  [input] {p}: path does not exist")
            report.fails += 1

    extracted_any = False
    for path in _iter_files(args.paths):
        ext = os.path.splitext(path)[1]
        extractor = EXTRACTORS.get(ext)
        if not extractor:
            print(f"skip  {path}: no extractor for {ext}")
            continue
        extracted_any = True
        try:
            tests = extractor(path)
        except Exception as e:  # noqa: BLE001
            print(f"ERROR parsing {path}: {e}")
            report.fails += 1
            continue
        all_tests.extend(tests)
    if not extracted_any:
        # an empty directory or an unsupported file passed the existence
        # check — that is a validation bypass, not a green result
        print("FAIL  [input] no test files could be checked in the given "
              "paths (supported: .robot, .go, .sh)")
        report.fails += 1

    for t in all_tests:
        if t.kind == "shell-phantom":
            report.fail(t, "C2", "manifest names a check that does not exist in the script")
            continue
        check_c1(report, t)
        check_c3(report, t, topologies)
    by_marker = check_c2_c7(report, all_tests)

    # C2 coverage against a provided AC list
    if args.ticket_acs:
        wanted = [int(a) for a in args.ticket_acs.split(",") if a.strip()]
        if args.ticket:
            ticket = args.ticket.upper()
            covered = {ac for (t, ac) in by_marker if t == ticket}
            missing_scope = f" for {ticket}"
        else:
            covered = {ac for (_, ac) in by_marker}
            missing_scope = ""
        for ac in wanted:
            if ac not in covered:
                print(f"FAIL  [C2] acceptance criterion AC #{ac}{missing_scope}: no test claims it — GAP")
                report.fails += 1

    for line in report.lines:
        print(line)
    if args.ci_window:
        print(f"[C8] CI scenario window declared: {args.ci_window} minutes "
              "(declaration only — suite runtime estimation is the "
              "generate-tests skill's job)")
    print(f"\n{len(all_tests)} tests checked: {report.fails} FAIL, {report.warns} WARN")

    if by_marker:
        print("\nAC -> test map (computed from code):")
        for (ticket, ac) in sorted(by_marker):
            names = "; ".join(t.name for t in by_marker[(ticket, ac)])
            print(f"  {_marker_label(ticket, ac)}: {names}")

    print(NOT_PROVEN)
    sys.exit(1 if report.fails else 0)


def _iter_files(paths):
    seen = set()
    def yield_once(path):
        canonical = os.path.realpath(path)
        if canonical not in seen:
            seen.add(canonical)
            yield path
    for p in paths:
        if os.path.isfile(p):
            yield from yield_once(p)
        elif os.path.isdir(p):
            for root, _dirs, files in os.walk(p):
                for f in sorted(files):
                    if os.path.splitext(f)[1] in EXTRACTORS:
                        yield from yield_once(os.path.join(root, f))


if __name__ == "__main__":
    main()
