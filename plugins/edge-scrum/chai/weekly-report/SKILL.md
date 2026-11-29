---
name: weekly-report
description: Read-only coordinator skill that runs the OpenShift Edge weekly health report (edge-context decision 0018) and the sprint-end check-in's data as a script in the code sandbox — chai-bot fetches what the script asks for, round by round, and posts the result exactly as returned
---

# Weekly report and sprint-end check-in (chai-bot coordinator)

This playbook is for the **chai-bot coordinator**. The report is computed by
`plugins/edge-scrum/bin/weekly_report_files.py` in the **code sandbox**; you
only fetch what it asks for and post what it returns. It is read-only in Jira.

The script decides every query (and its paging, retries and order). You take turns:
it returns a **round** of tool calls, you make them, it reads the results and returns
the next round, until it returns the report. Results reach the sandbox by reference
through `compact`, so you never retype a Jira page.

## 1. Inputs

- `today`: today's date, `YYYY-MM-DD` (UTC).
- `mode`: `"weekly"` (the weekly health report) or `"checkin"` (the sprint-end check-in's data).
- Weekly only: `scrum_master`, the Scrum Master's display name as the team roster or the
  edge-context role documents name it (team actions are theirs). Leave it out when neither
  names one: team actions then say "no owner set".
- Weekly only, for team availability: `absences`, `absence_window` and
  `engineer_count`, built exactly as the **scrum-context** skill's step 3 says (calendar
  absences mapped to anonymized ids outside the sandbox; never names, emails or event
  titles in the sandbox), including its fixed rules for calendar entries (a Recharge Day
  is a team-wide day off, ShiftWeek is not time off, anything else unclear is not an
  absence). Leave out a key whose source was not available.

## 2. Start

The code sandbox has no network: the scripts reach it as a stored result, a bundle of
`plugins/edge-scrum/bin/*.py` whose SHA-256 this skill names. Make these three calls as
written; never decide without making one that it cannot work. Only an error a call
returned or the code raised is a failure.

1. `fetch_web_content(url="https://raw.githubusercontent.com/openshift-eng/edge-tooling/main/plugins/edge-scrum/bundle/weekly-report.json", head=1)`.
   Its `result_id` is the bundle. If it returns an error, the run cannot start: say so as
   in section 5 with `Weekly health report not posted: the edge-scrum scripts could not be
   fetched: <the error>` (`Sprint-end check-in not posted: ...` for `mode: "checkin"`).
2. `compact(notes="weekly report: earlier results", match="query_jira*,get_jira_issue*,list_jira_board_sprints*,list_product_pages_entities*,browse_product_pages_schedule*,github_file_content*,resolve_identity*,get_jira_create_meta*,github_pr_checks*", min_size=1)`.
   This packs away the results of these tools made earlier in this conversation (for
   example a roster read for the inputs), so round 1's `compact` holds only round 1's
   results. Its object is not used; an answer that there was nothing to compact is fine.
3. One `sandbox_exec` with `load_result_ids=[<the bundle's result_id>]`, running:

```python
import hashlib, json, os, re, sys, uuid
BUNDLE_SHA256 = "f50fefab8f4b06391f18083dd458f6d94ad6082536587433f34d6ad61d34fe22"
BUNDLE = "<the bundle's result_id>"
INPUTS = {}  # the dict of section 1
STATE = os.path.join(os.getcwd(), "weekly-report")  # the session directory (/tmp is not writable)
SRC = os.path.join(os.getcwd(), "edge-scrum-bin")
NOT_POSTED = "Sprint-end check-in not posted" if INPUTS.get("mode") == "checkin" else "Weekly health report not posted"
RUN, STEP = uuid.uuid4().hex[:8], 0


def bundle_sha256(files):
    manifest = {name: hashlib.sha256(text.encode("utf-8")).hexdigest() for name, text in files.items()}
    return hashlib.sha256(json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def save(out):
    # Each step's whole JSON under its own label; only this summary goes to stdout.
    global STEP
    STEP += 1
    label = results.store(json.dumps(out), label=f"weekly-report-{RUN}-{STEP}", kind="text")
    print(json.dumps({"status": out["status"], "round": out.get("round"), "redo": bool(out.get("redo")),
                      "requests": len(out.get("requests", [])), "loads": out.get("loads", []), "stored": label}))


try:
    bundle = results.get(BUNDLE)
    files = (json.loads(bundle) if isinstance(bundle, (str, bytes)) else bundle)["files"]
    got = bundle_sha256(files)
except Exception as exc:
    files, got = None, f"unreadable ({type(exc).__name__})"
if got != BUNDLE_SHA256:
    shown = got[:16] if re.fullmatch(r"[0-9a-f]{64}", got) else got
    out = {"status": "incomplete", "text": f"{NOT_POSTED}: the edge-scrum scripts do not match this skill "
                                           f"(bundle SHA-256 {shown}, expected {BUNDLE_SHA256[:16]})"}
else:
    os.makedirs(SRC, exist_ok=True)
    for name, text in files.items():
        if not re.fullmatch(r"[\w.-]+\.py", name):
            raise ValueError(f"unexpected file name in the bundle: {name!r}")
        with open(os.path.join(SRC, name), "w", encoding="utf-8") as fh:
            fh.write(text)
    sys.path.insert(0, SRC)
    import weekly_report_files as wr
    out = wr.step(STATE, inputs=INPUTS)
save(out)
```

The printed line is only a summary; `out` stays in the sandbox for the next step. The step's
whole JSON is stored under the printed `stored` label: its result ID is in this
`sandbox_exec` result's `stored` map under that label. Read it with
`result_head(<that result ID>, count=200000, as_chars=True)` when you need a request's
`tool` and `args`, and copy them exactly. It holds Jira data and names: never print it.

## 3. Each round

While `out["status"] == "fetch"`:

1. If the round has requests (`requests` above 0): make its tool calls. For each entry of
   `out["requests"]`, **in the listed order, one at a time**, call `<tool>(**args)` with
   exactly those arguments. Do not add, skip, reorder or repeat a call, and make no other
   call to these tools during the round. A call that fails is fine: its error is the result.
   Then call `compact(notes="weekly report round <n>", match=out["compact_match"], min_size=1)`.
   It stores the round's results as one object in call order; note its object ID. A round
   with no requests has no calls and no `compact`.
2. One `sandbox_exec` with `load_result_ids` = the compact object ID (if the round had
   calls) and every handle of the printed `loads`, exactly as printed. A load is a field
   value `query_jira` shortened: the sandbox reads it whole from the stored result.

```python
OBJ = "<the compact object ID, or empty if the round had no calls>"
loaded = {}
for handle in out["loads"]:
    try:
        loaded[handle] = results.get(handle)
    except Exception as exc:  # a value that cannot be loaded stays shortened
        loaded[handle] = {"error": f"{type(exc).__name__}: {exc}"}
out = wr.step(STATE, results.get(OBJ) if OBJ else None, loaded=loaded)
save(out)
```

If `sandbox_exec` refuses because a handle cannot be loaded, run the same code again with
`load_result_ids` holding only the compact object ID: the script then knows that value was
not loaded.

If the printed line says `"redo": true`, the round's results did not match its requests (a
call was left out, added or made for another tool). Make **all** of the round's calls again,
in order, then `compact` and the `sandbox_exec` above. The script asks for a round again only
once.

## 4. The result

- `"status": "report"` (weekly): `out["text"]` is the whole report: the top post, then
  `---THREAD_DETAILS---` and the thread replies separated by `---THREAD_BREAK---`, with
  the owners' mentions already in it. Post it **exactly as returned**: no edits, no
  reformatting, nothing added or left out. In a scheduled run, register it as the one
  response element and call `send_response(mode="report", result_ids=[])`; in a DM, reply
  with it. Read it from the step's stored result with `result_head`.
- `"status": "checkin"`: the sprint-end check-in's data: `sprint`, `counts`,
  `first_message_parts`, `replies` (each with `kind`, `key`, `buttons` and its `text`) and
  `component_candidates`. Follow the `sprint_end_checkin` task's instructions for the
  planning-day check, the records, the component choices and posting; use each reply's
  `text` exactly as returned.
- `"status": "incomplete"`: `out["text"]` is the one line to deliver, as section 5 says.

## 5. When the report cannot be posted

`failure` is the line itself, for example `Weekly health report not posted: Sprint health
incomplete: sprint issue fetch incomplete: fetch: page 1: query_jira call failed: <error>`.
Post no figures and no partial report. End the run with these coordinator steps (not in
the sandbox), in order:

```text
scheduled run: 1. register one response element, its whole content: failure
scheduled run: 2. send_response(mode="report", result_ids=[])
interactive run (DM): 1. no_action_required(reason=failure)
```

## Rules

- Never skip a step because you expect it to fail: run it, and report only an error it raised.
- Never pause to ask a question: a scheduled run has nobody to answer. Decide by these
  rules and the scrum-context skill's; what they cannot decide is left out (an input
  key) or reported by the script under Left out.
- Never retype or summarize a Jira page, a script output or the report.
- Never change a request's arguments, and never fetch anything the script did not ask for
  (besides the bundle of section 2).
- The script's line is the whole explanation of a failure; do not add figures or guesses.
