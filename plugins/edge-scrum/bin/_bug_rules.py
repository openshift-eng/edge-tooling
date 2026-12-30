"""Bug triage rules for chai-bot (edge-context decision 0026, procedures/triaging-bugs.md).

Pure functions: nothing here fetches data or calls Jira. The triage engine
(``weekly_report_files.TriageEngine``) reads the bugs, asks chai-bot only for the
fields that need judgement, and uses these rules for everything else:

* which bugs are in scope (the team's OCPBUGS components in New, USHIFT bugs in
  To Do), which are skipped (backport clones, CVE trackers, older than 6 months)
  and which are only listed (SNO bugs with nobody from the team roster assigned);
* which of the procedure's step 1 fields are empty, and the values set by rule
  (Release Blocker, QA Contact, the USHIFT component);
* the checks on chai-bot's judgements (allowed values, a reason, sure), so a
  value chai-bot is not sure of, or one outside the allowed values, is never
  written;
* the exact Jira update and the comment text.

chai-bot fills only empty fields and never overwrites one. A bug with a
customer case keeps Severity, Priority and Release Blocker for people.
"""

import datetime as dt
import json
import re
import unicodedata

# Field ids (OCPBUGS and USHIFT share them).
SEVERITY = "customfield_10840"
RELEASE_BLOCKER = "customfield_10847"
QA_CONTACT = "customfield_10470"
STORY_POINTS = "customfield_10028"
CASE_FIELDS = ("customfield_10978", "customfield_10979", "customfield_10501", "customfield_10816")
TRIAGE_FIELDS = (SEVERITY, RELEASE_BLOCKER, QA_CONTACT, STORY_POINTS, "versions") + CASE_FIELDS

FIELD_NAMES = {SEVERITY: "Severity", "priority": "Priority", "versions": "Affects Version",
               RELEASE_BLOCKER: "Release Blocker", QA_CONTACT: "QA Contact", STORY_POINTS: "Story Points",
               "components": "Component"}

# Allowed values (OCPBUGS, 2026-12-16).
SEVERITIES = ("Critical", "Important", "Moderate", "Low", "Informational")
PRIORITIES = ("Blocker", "Critical", "Major", "Normal", "Minor")
BUG_POINTS = (1, 2, 3, 5)  # the team's bug scale; bigger is left for the assignee
# The team's bar (decision 0026): 1 easy, 2 medium, 3 medium-hard, 5 extreme work (rare).
POINTS_MEANING = {1: "easy: under 25% of a sprint", 2: "medium: 25–40% of a sprint",
                  3: "medium-hard: 40–60% of a sprint", 5: "extreme work: 60–90% of a sprint (rare)"}
# Affects Version: an OpenShift release only (4.x or 5.x). A Kubernetes, RHEL or component version
# named in a bug ("1.36 origin tests") is no Jira version, and Jira refuses the whole update for it.
_VERSION_RE = re.compile(r"^[45]\.\d{1,2}(?:\.(?:\d+|z))?$")
NOT_OCP_VERSION = "not an OpenShift version (4.x or 5.x)"

# The team's components → workstream (about/workstreams.md acronyms).
COMPONENT_WORKSTREAM = {
    "Installer / Single Node OpenShift": "SNO",
    "Two Node with Arbiter": "TNA",
    "Two Node Fencing": "TNF",
    "Logical Volume Manager Storage": "LVMS",
    "MicroShift": "USHIFT",
    "MicroShift / Networking": "USHIFT",
    "MicroShift / Storage": "USHIFT",
}
TEAM_COMPONENTS = tuple(COMPONENT_WORKSTREAM)
WORKSTREAM_NAMES = {"SNO": "SNO", "TNA": "TNA", "TNF": "TNF", "LVMS": "LVMS", "USHIFT": "MicroShift"}
# The two release-blocker groups: LVMS never blocks an OCP release (the procedure), MicroShift
# follows it (law 10); for SNO, TNA and TNF chai-bot judges it (Proposed only when it could block).
REJECTED_GROUP = {"LVMS", "USHIFT"}
PROPOSED_GROUP = {"SNO", "TNA", "TNF"}  # Release Blocker judged by chai-bot (Proposed or Rejected)
BLOCKER_VALUES = ("Proposed", "Rejected")

NEW_STATUSES = {"OCPBUGS": "New", "USHIFT": "To Do"}
OLD_DAYS = 183  # bugs open in New for over 6 months are listed to keep or close, not triaged
SNO = "SNO"

# A triaged bug carries this label (added only, the bug's other labels kept): the triage queries
# leave it out, so each bug is triaged once (decision 0026). Listed and skipped bugs get none.
TRIAGED_LABEL = "chai-bot-edge-triaged"
NOT_TRIAGED = f'(labels is EMPTY OR labels not in ("{TRIAGED_LABEL}"))'  # "labels !=" drops unlabelled bugs
COMMENT_HEAD = "Triaged by chai-bot"  # the triage comment's first words
REASON_CHARS = 200
_MENTION_RE = re.compile(r"\[@[^\]]*\]\(mention:[^)]*\)|@\S+")
_URL_RE = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)
_MARKUP_RE = re.compile(r"[`*_\[\]{}<>|#]")


# ---------------------------------------------------------------- reading values

def empty(value):
    """A field with no value: missing, blank, or a placeholder chai-bot prints."""
    text = str(value if value is not None else "").strip()
    return text.casefold() in ("", "none", "null", "unassigned", "(empty, or not a field of this issue)")


def names(value):
    """A comma-separated list value → its names."""
    return [] if empty(value) else [v.strip() for v in str(value).split(",") if v.strip()]


_ACCOUNT_RE = re.compile(r"^\[@([^\]]*)\]\(mention:([^)]+)\)$")


def user(value):
    """A user value (``[@Name](mention:<accountId>)`` or a display name) → ``(name, account_id)``."""
    if empty(value):
        return None, None
    m = _ACCOUNT_RE.match(str(value).strip())
    return (m.group(1).strip(), m.group(2).strip()) if m else (str(value).strip(), None)


def team_account(name):
    """Whether an assignee is a team account ("MicroShift Team"), which counts as no person."""
    return bool(name) and bool(re.search(r"\bteam\b", str(name), re.IGNORECASE))


def has_customer_case(bug):
    """A customer support case is linked: any case field set (a counter above 0)."""
    for field in CASE_FIELDS:
        value = bug.get(field)
        if empty(value):
            continue
        try:
            if float(str(value).strip()) <= 0:
                continue
        except ValueError:
            pass
        return True
    return False


def is_backport_clone(bug):
    """A "[release-x.y] …" clone: chai-bot triages the original bug only."""
    return bool(re.match(r"^\s*\[release-\d+\.\d+\]", str(bug.get("summary") or ""), re.IGNORECASE))


def normalize_name(name):
    """A name for comparing: Unicode-normalized (a precomposed and a combining accent are the
    same name), spaces collapsed, case folded."""
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", str(name or ""))).strip().casefold()


def empty_now(field, bug):
    """Whether ``field`` is still empty on a bug read again just before the update, by the
    rules :func:`plan` used to pick it (Priority Undefined counts as empty)."""
    if field == "priority":
        return empty(bug.get("priority")) or str(bug.get("priority")).strip() == "Undefined"
    if field == "components":
        return not names(bug.get("components"))
    return empty(bug.get(field))


# ---------------------------------------------------------------- workstream leads

def parse_workstreams(markdown):
    """edge-context ``about/workstreams.md`` → ``{acronym: {"team_lead", "qe_lead"}}``."""
    out, header = {}, None
    for line in (markdown or "").splitlines():
        if not line.strip().startswith("|"):
            header = None  # a table ends at any other line (a blank line, a heading, text)
            continue
        row = line.strip()
        row = row[1:] if row.startswith("|") else row  # one outer pipe each side: an empty last cell stays
        row = row[:-1] if row.endswith("|") and not row.endswith("\\|") else row
        cells = [c.strip().replace("\\|", "|") for c in re.split(r"(?<!\\)\|", row)]  # "\|" is a pipe in a cell
        if set("".join(cells)) <= set("-: "):
            continue
        low = [c.casefold() for c in cells]
        if "acronym" in low and "team lead" in low:
            # A repeated column name makes the table ambiguous: none of its rows is read.
            header = {name: i for i, name in enumerate(low)} if len(set(low)) == len(low) else None
            continue
        if header is None or len(cells) < len(header):
            continue
        acronym = cells[header["acronym"]]
        lead = cells[header["team lead"]]
        qe = cells[header["qe workstream lead"]] if "qe workstream lead" in header else ""
        if acronym:
            out[acronym] = {"team_lead": lead or None, "qe_lead": qe or None}
    return out


# ---------------------------------------------------------------- the plan for one bug

def bug_workstreams(components):
    """The team workstreams of a bug's components, in a stable order."""
    order = list(WORKSTREAM_NAMES)
    found = {COMPONENT_WORKSTREAM[c] for c in components if c in COMPONENT_WORKSTREAM}
    return [w for w in order if w in found]


def plan(bug, roster_names, leads, today, ushift=False):
    """What triage does with one bug from the candidate query.

    ``bug``: the raw page values (``key``, ``summary``, ``status``, ``issue_type``,
    ``created``, ``assignee``, ``priority``, ``components``, the TRIAGE_FIELDS);
    ``roster_names``: normalized names of the team roster; ``leads``:
    :func:`parse_workstreams` output. Returns ``{"key", "action", "why",
    "workstreams", "customer", "rule", "judge", "left", "notes", "tag", "qa"}``:

    * ``action``: ``"triage"``, ``"list"`` (listed for the team lead, nothing changed),
      ``"skip"`` (not triage's: a clone, a CVE tracker, already complete) or
      ``"old"`` (open over 6 months: keep or close);
    * ``rule``: fields set by rule (``{field: value}``; QA Contact as a name);
    * ``judge``: the fields chai-bot judges (Severity, Priority, Affects Version, Story Points, and
      Release Blocker for SNO, TNA and TNF);
    * ``left``: ``[(field, why)]`` empty fields left for people;
    * ``notes``: set values that disagree with the procedure (listed, never changed);
    * ``tag``: the team leads to tag; ``qa``: the QE lead set as QA Contact, or None.
    """
    key = bug["key"]
    out = {"key": key, "action": "triage", "why": None, "workstreams": [], "customer": has_customer_case(bug),
           "rule": {}, "judge": [], "left": [], "notes": [], "tag": [], "qa": None,
           "summary": str(bug.get("summary") or ""), "created": str(bug.get("created") or "")}
    if str(bug.get("issue_type") or "").casefold() in ("vulnerability", "weakness"):
        return dict(out, action="skip", why="CVE tracker")
    if is_backport_clone(bug):
        return dict(out, action="skip", why="backport clone")
    components = names(bug.get("components"))
    workstreams = ["USHIFT"] if ushift else bug_workstreams(components)
    out["workstreams"] = workstreams
    if not workstreams:
        return dict(out, action="skip", why="no team component")
    created = _day(bug.get("created"))
    if created and (today - created).days > OLD_DAYS:
        return dict(out, action="old", why=f"open since {created.isoformat()}")
    assignee, _ = user(bug.get("assignee"))
    on_roster = bool(assignee) and normalize_name(assignee) in roster_names
    if workstreams == [SNO] and not on_roster:
        return dict(out, action="list", why="SNO: nobody from the team is assigned")
    for w in workstreams:
        lead = (leads.get(w) or {}).get("team_lead")
        if lead and lead not in out["tag"]:
            out["tag"].append(lead)
    customer = out["customer"]
    # Fields chai-bot judges.
    if empty(bug.get(SEVERITY)):
        (out["left"].append((SEVERITY, "customer case: for the team lead")) if customer
         else out["judge"].append(SEVERITY))
    if empty(bug.get("priority")) or str(bug.get("priority")).strip() == "Undefined":
        out["priority_was"] = "(empty)" if empty(bug.get("priority")) else "Undefined"
        (out["left"].append(("priority", "customer case: for the team lead")) if customer
         else out["judge"].append("priority"))
    if empty(bug.get("versions")):
        out["judge"].append("versions")
    if empty(bug.get(STORY_POINTS)):
        out["judge"].append(STORY_POINTS)
    # Release Blocker: Rejected by rule for LVMS and MicroShift (they never block an OCP release);
    # judged by chai-bot for SNO, TNA and TNF (most are Rejected; Proposed only when it could block).
    groups = {w in REJECTED_GROUP for w in workstreams}
    blocker = bug.get(RELEASE_BLOCKER)
    if empty(blocker):
        if customer:
            out["left"].append((RELEASE_BLOCKER, "customer case: for the team lead"))
        elif len(groups) > 1:
            out["left"].append((RELEASE_BLOCKER, "components from LVMS/MicroShift and SNO/TNA/TNF: "
                                                 "for the team leads"))
        elif groups == {True}:
            out["rule"][RELEASE_BLOCKER] = "Rejected"
        else:
            out["judge"].append(RELEASE_BLOCKER)
    elif groups == {True} and str(blocker).strip() in ("Proposed", "Approved"):
        out["notes"].append(f"Release Blocker is {str(blocker).strip()}, but LVMS and MicroShift bugs are "
                            "Rejected by the procedure")
    # QA Contact by rule.
    if empty(bug.get(QA_CONTACT)):
        named = [str((leads.get(w) or {}).get("qe_lead") or "").strip() for w in workstreams]
        qe = set(named) - {""}
        if len(qe) == 1 and all(named):  # every workstream of the bug has that same QE lead
            out["qa"] = qe.pop()
            out["rule"][QA_CONTACT] = out["qa"]
        else:
            out["left"].append((QA_CONTACT, "the workstreams' QE leads differ: for the team leads"
                                if len(qe) > 1 else "no QE Workstream Lead found for every workstream" if qe
                                else "no QE Workstream Lead found"))
    if ushift and not components:
        out["rule"]["components"] = "MicroShift"
    if not out["judge"] and not out["rule"]:
        if out["left"] or out["notes"]:
            return dict(out, action="list", why="nothing chai-bot may set; left for the team lead")
        return dict(out, action="skip", why="already triaged")
    return out


def _day(value):
    text = str(value or "")[:10]
    try:
        return dt.date.fromisoformat(text)
    except ValueError:
        return None


def queue(plans, cap):
    """Bugs to triage this run: customer cases first, then oldest first (by creation date: key
    numbers of two projects say nothing about age; the key breaks ties), at most ``cap``.
    Returns ``(picked, waiting)``."""
    todo = [p for p in plans if p["action"] == "triage"]
    todo.sort(key=lambda p: (not p["customer"], str(p.get("created") or "9999"), _key_number(p["key"])))
    return todo[:cap], todo[cap:]


def _key_number(key):
    m = re.search(r"-(\d+)$", str(key))
    return int(m.group(1)) if m else 0


# ---------------------------------------------------------------- chai-bot's judgements

def clean_reason(text):
    """A judgement's reason, safe for a Jira comment: one line, no mention, link or markup, at
    most ``REASON_CHARS``."""
    text = str(text or "")
    for _ in range(2):  # again after the markup is gone: markup inside a link must not leave a link
        text = _MARKUP_RE.sub("", _MENTION_RE.sub("", _URL_RE.sub("", text)))
    text = " ".join(text.split())
    return text if len(text) <= REASON_CHARS else text[:REASON_CHARS - 1].rstrip() + "…"


def jira_versions(key, versions):
    """Affects Version names as the bug's project lists them: USHIFT names its versions
    ``openshift-<X.Y>`` (and ``openshift-<X.Y>.z``) and has no patch versions, so ``4.22.3`` is
    ``openshift-4.22`` there; OCPBUGS keeps the names as given."""
    if not str(key).startswith("USHIFT-"):
        return versions
    out = []
    for v in versions:
        major, minor, *rest = v.split(".")
        name = f"openshift-{major}.{minor}" + (".z" if rest == ["z"] else "")
        if name not in out:
            out.append(name)
    return out


def check_judgement(field, entry, key=""):
    """One judgement ``{"value", "reason", "sure"}`` → ``(value, reason, None)`` when it may be
    written, else ``(None, reason, why_not)``. ``key``: the bug's key (its project names the
    Affects Version values)."""
    if not isinstance(entry, dict):
        return None, "", "no judgement given"
    reason = clean_reason(entry.get("reason"))
    if entry.get("sure") is not True:
        return None, reason, "chai-bot was not sure"
    if not reason:
        return None, "", "no reason given"
    value = entry.get("value")
    if field == SEVERITY:
        ok = value in SEVERITIES
    elif field == "priority":
        ok = value in PRIORITIES
    elif field == "versions":
        # Text or a list of text only: a number (5.10 decodes to 5.1) is refused, never converted.
        items = value if isinstance(value, list) else value.split(",") if isinstance(value, str) else [value]
        ok = all(isinstance(v, str) for v in items)
        value = [v.strip() for v in items if isinstance(v, str) and v.strip()] if ok else value
        ok = ok and bool(value)
        if ok and not all(_VERSION_RE.match(v) for v in value):
            return None, reason, NOT_OCP_VERSION
        value = jira_versions(key, value) if ok else value
    elif field == RELEASE_BLOCKER:
        ok = value in BLOCKER_VALUES
    elif field == STORY_POINTS:
        ok = type(value) is int and value in BUG_POINTS
        if type(value) is int and value > max(BUG_POINTS):
            return None, reason, "too big to size automatically"
    else:
        ok = False
    if not ok:  # the value itself stays out of the Jira comment (it is not cleaned like the reason)
        return None, reason, "not an allowed value"
    return value, reason, None


def decide(p, judgements):
    """A bug's plan with chai-bot's judgements → ``{"set": [(field, value, reason)], "left":
    [(field, why)], "complete"}``. ``complete``: every step 1 field set after triage (Story
    Points is not a step 1 field)."""
    sets, left = [], list(p["left"])
    given = judgements.get(p["key"]) if isinstance(judgements, dict) else None
    given = given if isinstance(given, dict) else {}
    for field in p["judge"]:
        value, reason, why = check_judgement(field, given.get(field), p["key"])
        if why:
            left.append((field, f"{why}: {reason}" if reason else why))
        else:
            sets.append((field, value, reason))
    for field, value in p["rule"].items():
        sets.append((field, value, rule_reason(field, value, p)))
    step1 = {SEVERITY, "priority", "versions", RELEASE_BLOCKER, QA_CONTACT}
    complete = not any(f in step1 for f, _ in left)
    return {"set": sets, "left": left, "complete": complete}


def rule_reason(field, value, p):
    names_ = ", ".join(WORKSTREAM_NAMES[w] for w in p["workstreams"])
    if field == RELEASE_BLOCKER:
        return "LVMS and MicroShift never block an OCP release."
    if field == QA_CONTACT:
        return f"QE Workstream Lead for {names_}."
    if field == "components":
        return "USHIFT's only component."
    return ""


# ---------------------------------------------------------------- the Jira writes

def update_args(key, sets, accounts):
    """The ``priv_jira_update_issue`` arguments for the fields to set, or None when a value cannot be
    written (QA Contact with no Jira account id: left out of ``sets`` by the caller)."""
    args, custom = {"issue_key": key}, {}
    for field, value, _ in sets:
        if field == "priority":
            args["priority"] = value
        elif field == "versions":
            args["affects_version"] = ",".join(value)
        elif field == "components":
            args["components"] = value
        elif field in (SEVERITY, RELEASE_BLOCKER):
            custom[field] = {"value": value}
        elif field == STORY_POINTS:
            custom[field] = value
        elif field == QA_CONTACT:
            custom[field] = {"accountId": accounts[value]}
    if custom:
        args["custom_fields"] = json.dumps(custom, sort_keys=True)
    return args if len(args) > 1 else None


def mention(name, accounts):
    account = (accounts or {}).get(name)
    return f"[@{name}](mention:{account})" if account else f"@{name}"


def shown(field, value):
    if field == "versions":
        return ", ".join(value)
    if field == STORY_POINTS:
        return f"{value}, chai-bot's initial sizing ({POINTS_MEANING[value]})"
    return str(value)


COMMENT_TAIL = "Anything wrong? Change it in Jira; chai-bot never sets a field again on this bug."


def comment(p, decision, accounts):
    """The triage comment: every field changed with its old value, new value and reason, what is
    left for people, and the team leads and the QA Contact tagged."""
    tags = " ".join(mention(n, accounts) for n in p["tag"])
    lines = [f"{COMMENT_HEAD} (team procedure: edge-context procedures/triaging-bugs.md; "
             f"approved by decision 0026). {tags} please check.".replace("  ", " ")]
    if p["customer"]:
        lines.append("Customer case: Severity, Priority and Release Blocker are left for the team lead.")
    if decision["set"]:
        lines.append("Changed:")
        for field, value, reason in decision["set"]:
            old = p.get("priority_was", "Undefined") if field == "priority" else "(empty)"
            extra = " Assignee: adjust it when you pick this up." if field == STORY_POINTS else ""
            lines.append(f"• {FIELD_NAMES[field]}: {old} → {shown(field, value)}. {reason}{extra}".rstrip())
    if decision.get("kept"):
        lines.append("Already set by someone since chai-bot read the bug (not changed): "
                     + ", ".join(FIELD_NAMES[f] for f in decision["kept"]) + ".")
    if decision["left"]:
        lines.append(LEFT_HEADING)
        lines += [f"• {FIELD_NAMES[f]}: {why}" for f, why in decision["left"]]
    for note in p["notes"]:
        lines.append(f"Check: {note}.")
    lines.append("Not changed (for people): Assignee, the final Release Blocker decision, Target Version.")
    if p["qa"] and any(f == QA_CONTACT for f, _, _ in decision["set"]):
        lines.append(f"{mention(p['qa'], accounts)} is set as QA Contact. If someone else should verify this "
                     "bug, change the QA Contact or clear it.")
    lines.append(COMMENT_TAIL)
    return "\n".join(lines)


def would_set_lines(p, decision):
    """The test task's lines for one bug: "would set Severity: (empty) → Moderate (reason)"."""
    out = []
    for field, value, reason in decision["set"]:
        old = p.get("priority_was", "Undefined") if field == "priority" else "(empty)"
        out.append(f"would set {FIELD_NAMES[field]}: {old} → {shown(field, value)} ({reason})")
    out += [f"would leave {FIELD_NAMES[f]} empty: {why}" for f, why in decision["left"]]
    return out


def confirmed(field, value, text_value, accounts=None):
    """Whether a re-read shows the value written (QA Contact: by its Jira account id)."""
    if field == "versions":
        return set(names(text_value)) >= set(value)
    if field == QA_CONTACT:
        return bool(user(text_value)[1]) and user(text_value)[1] == (accounts or {}).get(value)
    if field == STORY_POINTS:
        try:
            return float(str(text_value).strip()) == float(value)
        except ValueError:
            return False
    if field == "components":
        return value in names(text_value)
    return str(text_value or "").strip() == str(value)


# ---------------------------------------------------------------- the weekly report's Bugs section

ON_QA_DAYS = 5  # a bug ON_QA this long without being verified is listed for its QA contact
WEEK_DAYS = 7
CVE_DUE_DAYS = 14
STEP1_FIELDS = (SEVERITY, "priority", "versions", RELEASE_BLOCKER, QA_CONTACT)
# Title words that suggest a bug filed under another component is the team's (decision 2026-12-15:
# SNO left out, since most SNO mentions under other components are those teams' bugs).
MAYBE_OURS_WORDS = {"TNF": "Two Node Fencing", "two node": "Two Node Fencing", "DualReplica": "Two Node Fencing",
                    "TNA": "Two Node with Arbiter", "arbiter": "Two Node with Arbiter",
                    "MicroShift": "MicroShift", "LVMS": "Logical Volume Manager Storage"}
DOC_COMPONENT = re.compile(r"\bdocumentation\b", re.IGNORECASE)
CVE_WORKSTREAMS = {"MicroShift": ("MicroShift", "MicroShift / Networking", "MicroShift / Storage"),
                   "LVMS": ("Logical Volume Manager Storage",)}
BUG_LISTS = (
    ("triaged", "Bugs chai-bot triaged this week", "team lead: check the fields chai-bot set (see its comment)"),
    ("untriaged", "Bugs chai-bot couldn't triage", "team lead: set the fields named in the note"),
    ("on_qa", f"Bugs in ON_QA for over {ON_QA_DAYS} days, not verified", "QA contact: verify the fix or move it back"),
    ("no_person", "Triaged bugs with no person assigned (team account or empty)", "team lead: assign someone"),
    ("old", "Bugs still New after 6 months", "team lead: plan it (set a release and an assignee) or close it"),
    ("maybe_ours", "New bugs this week that may be ours (no component, or another team's)",
     "team lead: if it is ours, move it to our component; if not, leave it"),
    ("sno", "SNO bugs with nobody from the team assigned", "SNO team lead: assign someone or route it to its team"),
    ("urgent", "Blocker or Critical bugs with no assignee", "team lead: assign someone this week"),
)
_COMMENT_HEAD_RE = re.compile(r"^(\d+)\. \(comment id (\d+), ([0-9T:.+\-Z]+), [^)]*\)", re.M)
LEFT_HEADING = "Left empty (for people):"
_COMMENTS_AREA_RE = re.compile(r"^Comments: \d+ total\b.*$", re.M)


def _team_scope():
    comps = ", ".join(f'"{c}"' for c in TEAM_COMPONENTS)
    return f"((project = OCPBUGS AND component in ({comps})) OR project = USHIFT OR project = OCPEDGE)"


def weekly_bug_queries():
    """The weekly report's bug queries, name → JQL: each small (one or two pages), all optional (a
    query not read whole leaves only its list out)."""
    comps = ", ".join(f'"{c}"' for c in TEAM_COMPONENTS)
    waiting = (f'((project = OCPBUGS AND component in ({comps}) AND status = New) '
               f'OR (project = USHIFT AND status = "To Do")) AND issuetype = Bug')
    marker = f'labels = "{TRIAGED_LABEL}"'
    words = " OR ".join(f'summary ~ "\\"{w}\\""' for w in MAYBE_OURS_WORDS)
    open_bug = 'issuetype = Bug AND statusCategory != Done AND status not in (Verified, "Release Pending")'

    def cve(comps_):
        names_ = ", ".join(f'"{c}"' for c in comps_)
        return (f"project = OCPBUGS AND issuetype = Vulnerability AND component in ({names_}) "
                "AND statusCategory != Done")
    return {
        "bugs_waiting": waiting,  # New / To Do: older than 6 months, SNO to check
        "bugs_recorded": f"{waiting} AND {marker}",  # triaged and still waiting: no person assigned
        "bugs_week": f"{_team_scope()} AND issuetype = Bug AND {marker} AND updated >= -{WEEK_DAYS}d",
        # ON_QA for over 5 days since it last entered ON_QA: a bug that came back to ON_QA lately is not.
        "bugs_on_qa": f"{_team_scope()} AND issuetype = Bug AND status = ON_QA "
                      f"AND status changed to ON_QA before -{ON_QA_DAYS}d "
                      f"AND NOT status changed to ON_QA after -{ON_QA_DAYS}d",
        "bugs_urgent": f"{_team_scope()} AND {open_bug} AND priority in (Blocker, Critical)",
        "bugs_maybe_ours": (f"project = OCPBUGS AND issuetype = Bug AND status = New AND created >= -{WEEK_DAYS}d "
                            f"AND (component is EMPTY OR component not in ({comps})) AND ({words})"),
        **{f"cve_{w.casefold()}": f"{cve(c)} AND duedate <= {CVE_DUE_DAYS}d" for w, c in CVE_WORKSTREAMS.items()},
    }


def cve_open_jql(workstream):
    names_ = ", ".join(f'"{c}"' for c in CVE_WORKSTREAMS[workstream])
    return (f"project = OCPBUGS AND issuetype = Vulnerability AND component in ({names_}) "
            "AND statusCategory != Done")


def _workstream_text(bug):
    ws = bug_workstreams(names(bug.get("components")))
    if not ws and str(bug.get("key", "")).startswith("USHIFT-"):
        ws = ["USHIFT"]
    if not ws and str(bug.get("key", "")).startswith("OCPEDGE-"):
        return "OCPEDGE"
    return ", ".join(WORKSTREAM_NAMES[w] for w in ws)


def _lead_of(bug, leads):
    ws = bug_workstreams(names(bug.get("components")))
    if not ws and str(bug.get("key", "")).startswith("USHIFT-"):
        ws = ["USHIFT"]
    found = [(leads.get(w) or {}).get("team_lead") for w in ws]
    found = [n for n in dict.fromkeys(found) if n]
    return ", ".join(found) or None


def _item(bug, leads, note="", owner=None, comment_url=""):
    return {"key": bug["key"], "summary": bug.get("summary") or "", "workstream": _workstream_text(bug),
            "owner": owner if owner is not None else _lead_of(bug, leads), "note": note, "comment_url": comment_url}


def newest_record(text):
    """The newest chai-bot triage comment (its first words :data:`COMMENT_HEAD`) in a
    get_jira_issue text (comments newest first):
    ``{"id", "date", "left"}`` (``left``: the fields it left for people, with why) or None.
    Read only from the comments area, never a transcript quoted in the description: with
    more than one area heading, which one is real is not known, so None."""
    areas = list(_COMMENTS_AREA_RE.finditer(text or ""))
    if len(areas) != 1:
        return None
    text = text[areas[0].end():]
    heads = list(_COMMENT_HEAD_RE.finditer(text))
    for n, head in enumerate(heads):
        body = text[head.end():heads[n + 1].start() if n + 1 < len(heads) else len(text)]
        if not body.lstrip().startswith(COMMENT_HEAD):
            continue
        lines = [ln.strip() for ln in body.splitlines() if ln.strip()]
        if COMMENT_TAIL not in lines:  # cut off before its last line: what it left is not known
            return None
        # Chai Bot adds its own footer after the last line ("----", "AI-generated. Review for
        # accuracy.", "Requested from Slack via Chai Bot (...)"): not part of the record.
        lines = lines[:len(lines) - lines[::-1].index(COMMENT_TAIL)]
        left = []
        if LEFT_HEADING in lines:  # the heading on its own line, never a reason quoting it
            for ln in lines[lines.index(LEFT_HEADING) + 1:]:
                ln = ln.strip()
                if not ln.startswith("•"):
                    break
                name, _, why = ln.lstrip("•").partition(":")
                field = next((f for f, nm in FIELD_NAMES.items() if nm == name.strip()), None)
                if field:
                    left.append((field, why.strip()))
        return {"id": head.group(2), "date": head.group(3)[:10], "left": left}
    return None


def weekly_bug_lists(fetched, reads, roster_names, leads, today, browse):
    """The Bugs section's lists and the Monday post's bug lines.

    ``fetched``: query name (:func:`weekly_bug_queries`) → ``{"issues": [page values], "problem":
    None or why it was not read}``, each issue as the triage engine reads a page (``key``,
    ``summary``, ``status``, ``assignee``, ``components``, ``priority``, ``created``, ``duedate``
    and the triage fields); ``reads``: key → get_jira_issue text (None when not read) of the
    ``bugs_week`` bugs. Returns ``{"lists", "cve", "cve_not_read", "left_out", "lines"}``."""
    today = today if isinstance(today, dt.date) else dt.date.fromisoformat(str(today)[:10])
    lists = {lid: {"id": lid, "title": t, "who": w, "items": [], "not_read": None} for lid, t, w in BUG_LISTS}
    left_out = []

    def take(name, *lids):
        got = fetched.get(name) or {"issues": [], "problem": "not fetched"}
        if got.get("problem"):
            for lid in lids:  # a list fed by several queries keeps the reasons of each one that failed
                lists[lid]["not_read"] = "; ".join(filter(None, (lists[lid]["not_read"], got["problem"])))
            left_out.append(f"{name.replace('_', ' ')}: {got['problem']}")
            return []
        return got["issues"]

    # Triaged this week: the newest triage comment is from the last 7 days.
    week_start = today - dt.timedelta(days=WEEK_DAYS)
    unread = []
    for bug in take("bugs_week", "triaged", "untriaged"):
        rec = newest_record(reads.get(bug["key"]))
        if rec is None:
            # Labelled, but no triage comment read: the read failed, or it shows only the newest
            # comments. Its comment's date is unknown: not counted either way, and said so.
            unread.append(bug["key"])
            continue
        try:
            when = dt.date.fromisoformat(rec["date"])
        except ValueError:
            continue
        if when < week_start:
            continue
        url = f"{browse}{bug['key']}?focusedCommentId={rec['id']}"
        # Couldn't triage: only the fields it left that are still empty (a lead may have set one since).
        step1 = [(f, why) for f, why in rec["left"] if f in STEP1_FIELDS and empty_now(f, bug)]
        notes = (["Customer case"] if has_customer_case(bug) else []) + [
            f"left for people: {', '.join(FIELD_NAMES[f] for f, _ in rec['left'])}"] if rec["left"] else (
            ["Customer case"] if has_customer_case(bug) else [])
        lists["triaged"]["items"].append(_item(bug, leads, note="; ".join(notes), comment_url=url))
        if step1:
            lists["untriaged"]["items"].append(_item(bug, leads, comment_url=url, note="; ".join(
                f"{FIELD_NAMES[f]}: {why}" if why else FIELD_NAMES[f] for f, why in step1)))
    if unread:
        left_out.append(f"triaged this week: {len(unread)} labelled bug{'' if len(unread) == 1 else 's'} updated "
                        f"this week whose triage comment could not be read, not counted ({', '.join(unread)})")
    # Triaged and still waiting with no person (a team account counts as no person).
    for bug in take("bugs_recorded", "no_person"):
        if empty(bug.get("assignee")) or team_account(bug.get("assignee")):
            who = bug.get("assignee") if team_account(bug.get("assignee")) else ""
            lists["no_person"]["items"].append(_item(bug, leads, note=f"assigned to {who}" if who else "unassigned"))
    # Waiting bugs: older than 6 months (keep or close), SNO with nobody from the team assigned.
    listed = {i["key"] for i in lists["untriaged"]["items"]}
    for bug in take("bugs_waiting", "old", "sno", "untriaged"):
        ushift = bug["key"].startswith("USHIFT-")
        p = plan(bug, roster_names, leads, today, ushift=ushift)
        if p["action"] == "old":
            lists["old"]["items"].append(_item(bug, leads, note=f"filed {str(bug.get('created'))[:10]}"))
        elif p["action"] == "list" and SNO in p.get("workstreams", []) and "SNO" in str(p.get("why")):
            lists["sno"]["items"].append(_item(bug, leads, note=p["why"],
                                               owner=(leads.get(SNO) or {}).get("team_lead")))
        elif p["action"] == "list" and (p["left"] or p["notes"]) and bug["key"] not in listed:
            # Nothing chai-bot may set, but fields only a team lead sets (a customer case's Severity,
            # Priority and Release Blocker): listed for the team lead, whether or not it was triaged.
            listed.add(bug["key"])
            lists["untriaged"]["items"].append(_item(bug, leads, note="; ".join(
                (["Customer case"] if p["customer"] else [])
                + [f"{FIELD_NAMES[f]}: {why}" for f, why in p["left"] if f in STEP1_FIELDS]
                + list(p["notes"]))))
    for bug in take("bugs_on_qa", "on_qa"):
        qa, _ = user(bug.get(QA_CONTACT))
        lists["on_qa"]["items"].append(_item(bug, leads, owner=qa or None, note="" if qa else "no QA Contact"))
    for bug in take("bugs_urgent", "urgent"):
        if empty(bug.get("assignee")) or team_account(bug.get("assignee")):
            lists["urgent"]["items"].append(_item(bug, leads, note=f"{bug.get('priority')}"
                                                  + (f", assigned to {bug['assignee']}" if bug.get("assignee") else "")))
    for bug in take("bugs_maybe_ours", "maybe_ours"):
        comps = names(bug.get("components"))
        if any(DOC_COMPONENT.search(c) for c in comps) or set(comps) & set(TEAM_COMPONENTS):
            continue
        # "Two Node with Arbiter" names only TNA: its "two node" is no Fencing signal.
        title = re.sub(r"\btwo node with arbiter\b", "arbiter", str(bug.get("summary") or ""), flags=re.IGNORECASE)
        ours = [c for w, c in MAYBE_OURS_WORDS.items() if re.search(rf"\b{re.escape(w)}\b", title, re.IGNORECASE)]
        if not ours:
            continue
        suggested = ", ".join(dict.fromkeys(ours))
        lists["maybe_ours"]["items"].append(_item(bug, leads, owner=None, note=(
            f"filed under {', '.join(comps) or 'no component'}. If it is ours, add our component (suggested: "
            f"{suggested}), keeping the other one if that team is involved too: chai-bot then triages it")))
    cve, cve_not_read = [], None
    for ws in CVE_WORKSTREAMS:
        name = f"cve_{ws.casefold()}"
        got = fetched.get(name) or {"issues": [], "problem": "not fetched"}
        if got.get("problem"):
            cve_not_read = "; ".join(filter(None, (cve_not_read, f"{ws}: {got['problem']}")))
            left_out.append(f"{ws} CVE trackers: {got['problem']}")
            continue
        overdue = sum(1 for b in got["issues"] if str(b.get("duedate") or "")[:10] and
                      str(b.get("duedate"))[:10] < today.isoformat())
        cve.append({"workstream": ws, "overdue": overdue, "due_soon": len(got["issues"]) - overdue,
                    "jql_open": cve_open_jql(ws), "jql_due": weekly_bug_queries()[name]})
    for lst in lists.values():
        lst["items"].sort(key=lambda i: (i["key"].split("-")[0], _key_number(i["key"])))
    return {"lists": list(lists.values()), "cve": cve, "cve_not_read": cve_not_read, "left_out": left_out,
            "lines": bug_lines(lists)}


def _plural(n, one, many=None):
    return f"{n} {one if n == 1 else (many or one + 's')}"


def bug_lines(lists):
    """The Monday post's bug lines: counts and who acts, no keys (the HTML page has them), except a
    Blocker or Critical bug with no assignee, named. A list not read says so."""
    out = []

    def items(lid):
        return lists[lid]["items"]
    triaged = items("triaged")
    if triaged:
        by_ws = {}
        for i in triaged:
            for w in (i["workstream"] or "other").split(", "):
                by_ws[w] = by_ws.get(w, 0) + 1
        out.append(f"• {_plural(len(triaged), 'bug')} triaged by chai-bot this week: team leads, check them ("
                   + ", ".join(f"{w} {n}" for w, n in by_ws.items()) + ")")
    if items("untriaged"):
        out.append(f"• {_plural(len(items('untriaged')), 'bug')} couldn't be triaged by chai-bot: team leads needed")
    if items("no_person"):
        n = len(items("no_person"))
        out.append(f"• {_plural(n, 'triaged bug has', 'triaged bugs have')} no person assigned (team account or "
                   "empty): team lead, assign them")
    urgent = items("urgent")
    if urgent:
        shown = ", ".join(f"{i['key']} ({i['workstream'] or 'team'})" for i in urgent[:5])
        more = f" and {len(urgent) - 5} more" if len(urgent) > 5 else ""
        out.append(f"• {_plural(len(urgent), 'Blocker or Critical bug has', 'Blocker or Critical bugs have')} "
                   f"no assignee: {shown}{more}")
    if items("on_qa"):
        out.append(f"• {_plural(len(items('on_qa')), 'bug')} ON_QA for over {ON_QA_DAYS} days, not verified: "
                   "QA contacts, verify or move back")
    if items("maybe_ours"):
        out.append(f"• {_plural(len(items('maybe_ours')), 'new bug')} may be ours (filed under another component): "
                   "team leads, take a look")
    unread = [lst["title"] for lst in lists.values() if lst["not_read"]]
    if unread:
        out.append(f"• ⚠️ {_plural(len(unread), 'bug list')} not read ({', '.join(unread)}): reason in the attached page")
    return out
