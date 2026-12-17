"""Offline integration coverage for collection, MCP enrichment and fallbacks."""

import asyncio
import json
import logging
import sys
from copy import deepcopy
from types import SimpleNamespace

import httpx2
import pytest
import requests
from click.testing import CliRunner
from edge_ocp_ci_monitor import __main__ as cli
from edge_ocp_ci_monitor import analysis, collection
from edge_ocp_ci_monitor import report as report_rendering
from edge_ocp_ci_monitor.analysis import (
    ChaiUnavailable,
    InvalidAnalysis,
    Settings,
    analyze_targets,
    ask_chai,
    build_prompt,
    build_targets,
    validate_batch,
)
from edge_ocp_ci_monitor.collectors import release_controller
from edge_ocp_ci_monitor.models import (
    ComponentRegression,
    DeepAnalysis,
    JobResult,
    JobRun,
    JobType,
    MonitorReport,
    Payload,
    PayloadStatus,
    PreviousAttempt,
    Regression,
    StreamReport,
)
from edge_ocp_ci_monitor.report import generate_html as generate_chai_html
from edge_ocp_ci_monitor.report import generate_json
from jinja2 import FileSystemLoader


@pytest.fixture
def report():
    job = JobRun("job-sno", "https://prow.example/latest", JobResult.FAILURE, JobType.BLOCKING, "SNO",
                 previous_attempts=[PreviousAttempt("https://prow.example/previous", JobResult.FAILURE)])
    payload = Payload("4.19.0-0.nightly-2026-11-13-070000", "nightly", "4.19", PayloadStatus.REJECTED, jobs=[job])
    regression = Regression("job-sno", "id", "", "", 80, 20, topology="SNO", current_runs=5,
                            version="4.19", triage_url="https://sippy.example/job")
    return MonitorReport(generated_at="2026-11-13 07:00 UTC", streams=[
        StreamReport("nightly", "4.19", payloads=[payload], regressions=[regression]),
    ])


@pytest.fixture
def collected_report(report, monkeypatch):
    monkeypatch.setattr(collection, "configured_stream_names", lambda config: ["4.19.0-0.nightly"])
    monkeypatch.setattr(collection, "collect_payloads", lambda *args: report.streams)
    monkeypatch.setattr(collection.sippy, "collect", lambda *args: {"4.19": report.streams[0].regressions})
    monkeypatch.setattr(collection.timing, "fetch_job_runs", lambda *args: [])
    monkeypatch.setattr(collection.component_readiness, "collect", lambda *args: ([], []))
    return report


def answer(name="job-sno", **updates):
    return {
        "job_name": name, "root_cause": "Observed test regression in the Prow logs.",
        "failure_type": "Test regression", "impact": "SNO payload acceptance is blocked.",
        "suspect_prs": [], "recommendation": "Investigate the failing test.",
        "same_root_cause": True, "attempt_analyses": [], **updates,
    }


def settings(**updates):
    return Settings("https://chai.example/personas/edge/mcp", "synthetic-secret", **updates)


def prompt_targets(prompt):
    return json.JSONDecoder().raw_decode(prompt.split("Targets:\n", 1)[1])[0]


def batch_answer(prompt, **updates):
    targets = prompt_targets(prompt)
    sippy = "analysis_key" in targets[0]
    key = "analysis_key" if sippy else "prow_url"
    group = "by_sippy_job" if sippy else "by_prow_url"
    return json.dumps({group: {t[key]: answer(name=t["job_name"] if sippy else t["name"], **updates)
                              for t in targets}})


def deferred_answer(prompt, *, completed=0):
    targets = prompt_targets(prompt)
    key = "analysis_key" if "analysis_key" in targets[0] else "prow_url"
    data = json.loads(batch_answer(prompt))
    group = next(iter(data))
    data[group] = {t[key]: data[group][t[key]] for t in targets[:completed]}
    data["deferred"] = {t[key]: {
        "reason": "budget_exhausted", "notes": "Read install logs; next check https://prow.example/evidence",
    } for t in targets[completed:]}
    return json.dumps(data)


def test_missing_endpoint_warning_does_not_expose_token(monkeypatch):
    monkeypatch.setenv("CHAI_MCP_TOKEN", "synthetic-secret")
    monkeypatch.delenv("CHAI_MCP_URL", raising=False)
    config, warnings = Settings.from_environment()
    assert config is None
    assert "CHAI_MCP_URL" in warnings[0]
    assert "synthetic-secret" not in warnings[0]


@pytest.mark.parametrize("url", ["ftp://example/mcp", "https://host:broken/mcp"])
def test_invalid_url_falls_back(monkeypatch, url):
    monkeypatch.setenv("CHAI_MCP_TOKEN", "synthetic-secret")
    monkeypatch.setenv("CHAI_MCP_URL", url)
    config, warnings = Settings.from_environment()
    assert config is None
    assert "CHAI_MCP_URL" in warnings[0]


def test_token_not_in_settings_repr():
    assert "synthetic-secret" not in repr(settings())


@pytest.mark.parametrize("sippy", [False, True])
def test_concise_prompt_keeps_targets_and_one_complete_response_schema(report, sippy):
    report.streams[0].payloads[0].jobs[0].error_summary = "Synthetic local error excerpt"
    selected = build_targets(report)["sippy_jobs" if sippy else "blocking_jobs"]
    key = "analysis_key" if sippy else "prow_url"
    targets = [{**selected[0], key: f"{selected[0][key]}-{n}"} for n in range(4)]
    prompt = build_prompt(targets, sippy=sippy, evidence={})
    assert prompt_targets(prompt) == targets
    assert "distinguish the root cause from downstream failures" in prompt
    assert "Include evidence links and flag anything uncertain" in prompt
    assert "Synthetic local error excerpt" not in prompt
    if sippy:
        assert "step results" not in prompt
    else:
        assert prompt.startswith("Analyze these Prow job failures.")
    assert "Previously completed investigations" not in prompt
    shape, _ = json.JSONDecoder().raw_decode(prompt.split("Return only JSON in this format:\n", 1)[1])
    group = "by_sippy_job" if sippy else "by_prow_url"
    assert set(shape) == {group, "deferred"}
    schema = next(iter(shape[group].values()))
    assert set(schema) == set(answer()) | {"jira"}
    # The response schema is supplied once, rather than duplicated per target.
    assert prompt.count('"suspect_prs":') == 1
    assert "with no extra keys" in prompt
    assert "Compare supplied attempts." in prompt
    assert "prow_url, root_cause and failure_type" in prompt
    assert "do not omit targets" in prompt
    assert "stop investigating within 2400 seconds" in prompt
    assert "hard timeout of 2700 seconds" in prompt
    assert "reason=budget_exhausted" in prompt
    assert "final attempt" not in prompt


def test_selection_prioritizes_sippy_and_deduplicates_blocking_runs(report):
    report.streams[0].payloads.append(deepcopy(report.streams[0].payloads[0]))
    report.streams[0].regressions.extend(
        Regression(f"job-{n}", str(n), "", "", 80, n, topology="TNF", current_runs=4, version="4.19")
        for n in range(7)
    )
    targets = build_targets(report)
    assert len(targets["blocking_jobs"]) == 1
    assert [target["analysis_key"] for target in targets["sippy_jobs"]] == [f"4.19/job-{n}" for n in range(5)]


def test_sippy_analysis_runs_without_blockers(report):
    report.streams[0].payloads = []
    seen = []

    async def ask(config, prompt):
        seen.append(prompt)
        return batch_answer(prompt)

    result = asyncio.run(analyze_targets(build_targets(report), settings(), ask=ask))
    assert result.completed == 1
    assert len(seen) == 1
    assert "4.19/job-sno" in result.data["by_sippy_job"]
    assert "job health, not a Component Readiness" in seen[0]


def test_serial_batches_reuse_completed_blocking_evidence(report):
    seen = []

    async def ask(config, prompt):
        seen.append(prompt)
        return batch_answer(prompt)

    result = asyncio.run(analyze_targets(build_targets(report), settings(concurrency=1), ask=ask))
    assert result.completed == 2
    assert result.status == "complete"
    assert "Observed test regression" in seen[1]
    assert "https://prow.example/previous" in seen[0]


@pytest.mark.parametrize("change", [
    {"same_root_cause": "true"}, {"root_cause": ""}, {"failure_type": "Unproven flake"},
    {"suspect_prs": ["https://[malformed"]}, {"attempt_analyses": [None]}, {"same_root_cause": False},
])
def test_malformed_contract_rejected(report, change):
    target = build_targets(report)["blocking_jobs"][0]
    url = target["prow_url"]
    response = {"by_prow_url": {url: answer(**change)}}
    result = validate_batch(json.dumps(response), [target], sippy=False)
    assert not result.accepted
    assert set(result.errors) == {url}


def test_attempt_coverage_and_json_fence(report):
    target = build_targets(report)["blocking_jobs"][0]
    url = target["prow_url"]
    data = answer(same_root_cause=False, attempt_analyses=[
        {"prow_url": attempt_url, "root_cause": "Different failure", "failure_type": "Install failure"}
        for attempt_url in [*target["previous_attempt_urls"], url]
    ])
    response = {"by_prow_url": {url: data}}
    result = validate_batch("```json\n" + json.dumps(response) + "\n```", [target], sippy=False)
    assert result.accepted == {url: data}
    assert not result.errors

    data["attempt_analyses"].reverse()
    result = validate_batch(json.dumps(response), [target], sippy=False)
    assert not result.accepted
    assert "does not cover the requested attempts in order" in result.errors[url]


def test_batch_validation_retains_good_entries_and_explains_every_failure(report):
    base = build_targets(report)["blocking_jobs"][0]
    targets = [{**base, "prow_url": f"https://prow.example/{name}"}
               for name in ("good", "missing", "wrong", "unavailable")]
    response = {"by_prow_url": {
        "https://prow.example/good": answer(),
        "https://prow.example/wrong": answer(name="another-job"),
        "https://prow.example/unavailable": answer(failure_type="Analysis error", root_cause="Missing artifacts"),
        "https://prow.example/invented": answer(),
    }}
    validated = validate_batch(json.dumps(response), targets, sippy=False)
    accepted, errors = validated.accepted, validated.errors
    assert set(accepted) == {"https://prow.example/good"}
    assert "omitted" in errors["https://prow.example/missing"]
    assert "different job" in errors["https://prow.example/wrong"]
    assert "Missing artifacts" in errors["https://prow.example/unavailable"]
    assert "Unexpected response key" in errors["by_prow_url response"]


@pytest.mark.parametrize("response", [
    "[]", '{"by_prow_url": []}', '{"by_sippy_job": {}}',
])
def test_wrong_batch_shape_is_rejected(report, response):
    with pytest.raises(InvalidAnalysis):
        validate_batch(response, build_targets(report)["blocking_jobs"], sippy=False)


def test_batch_rejects_duplicate_json_keys(report):
    with pytest.raises(InvalidAnalysis, match="duplicate JSON keys"):
        validate_batch('{"by_prow_url": {}, "by_prow_url": {}}', build_targets(report)["blocking_jobs"], sippy=False)


def test_partial_batch_results_are_merged_without_additional_calls(report):
    targets = build_targets(report)
    base = targets["blocking_jobs"][0]
    targets["blocking_jobs"] = [{**base, "prow_url": f"https://prow.example/{name}"}
                                for name in ("good", "missing", "wrong")]
    calls = []

    async def ask(config, prompt):
        calls.append(prompt)
        if "prow_url" in prompt_targets(prompt)[0]:
            return json.dumps({"by_prow_url": {"https://prow.example/good": answer(),
                                              "https://prow.example/wrong": answer(name="wrong-job")}})
        return batch_answer(prompt)

    result = asyncio.run(analyze_targets(targets, settings(), ask=ask))
    assert len(calls) == 2
    assert result.completed == 2
    assert result.requested == 4
    assert result.status == "partial"
    assert len(result.warnings) == 2
    assert set(result.data["by_prow_url"]) == {"https://prow.example/good"}
    assert result.data["by_sippy_job"]


def test_malformed_batch_has_no_retry_and_other_batch_is_retained(report):
    seen = []

    async def ask(config, prompt):
        seen.append((config.timeout, prompt))
        return "Not JSON" if "prow_url" in prompt_targets(prompt)[0] else batch_answer(prompt)

    result = asyncio.run(analyze_targets(build_targets(report), settings(), ask=ask))
    assert result.completed == 1
    assert result.status == "partial"
    assert len(seen) == 2
    assert all(timeout == 2700 for timeout, _ in seen)
    assert result.data["by_sippy_job"]
    assert not result.data["by_prow_url"]
    assert "non-JSON" in result.warnings[0]



def test_batch_timeout_preserves_other_batch(report):
    calls = []

    async def ask(config, prompt):
        calls.append(prompt)
        if "prow_url" in prompt_targets(prompt)[0]:
            await asyncio.sleep(1)
        return batch_answer(prompt)

    result = asyncio.run(analyze_targets(build_targets(report), settings(timeout=0.02), ask=ask))
    assert result.completed == 1
    assert result.status == "partial"
    assert len(calls) == 2
    assert "batch exceeded" in result.warnings[0]


def test_clean_budget_deferrals_get_one_final_request_per_category(report):
    targets = build_targets(report)
    for category, key in (("blocking_jobs", "prow_url"), ("sippy_jobs", "analysis_key")):
        base = targets[category][0]
        targets[category] = [{**base, key: base[key] + str(n)} for n in range(2)]
    calls = {"blocking_jobs": [], "sippy_jobs": []}
    snapshots = []

    async def ask(config, prompt):
        selected = prompt_targets(prompt)
        category = "sippy_jobs" if "analysis_key" in selected[0] else "blocking_jobs"
        key = "analysis_key" if category == "sippy_jobs" else "prow_url"
        calls[category].append(selected)
        await asyncio.sleep(0)
        if len(calls[category]) == 1:
            return deferred_answer(prompt, completed=1)
        assert selected == targets[category][1:]
        group = "by_sippy_job" if category == "sippy_jobs" else "by_prow_url"
        first = targets[category][0][key]
        assert any(first in snapshot[group] for snapshot in snapshots)
        assert "Previously completed investigations" in prompt
        assert first in prompt
        assert "Read install logs; next check" in prompt
        assert "This is the final attempt" in prompt
        return batch_answer(prompt)

    result = asyncio.run(analyze_targets(
        targets, settings(), ask=ask, on_update=lambda partial: snapshots.append(deepcopy(partial.data)),
    ))
    assert result.completed == result.requested == 4
    assert result.status == "complete"
    assert not result.warnings
    assert [len(category) for category in calls.values()] == [2, 2]
    assert snapshots[0] == {"by_prow_url": {}, "by_sippy_job": {}}


def test_repeated_deferral_stops_after_final_request(report):
    targets = build_targets(report)
    targets["blocking_jobs"] = []
    calls = []

    async def ask(config, prompt):
        calls.append(prompt)
        return deferred_answer(prompt)

    result = asyncio.run(analyze_targets(targets, settings(), ask=ask))
    assert len(calls) == 2
    assert result.completed == 0
    assert result.status == "unavailable"
    assert len(result.warnings) == 1
    assert "Final attempt exhausted" in result.warnings[0]
    assert "Read install logs; next check" in result.warnings[0]


@pytest.mark.parametrize("failure", ["timeout", "transport", "cancel"])
def test_failed_final_request_preserves_checkpointed_results(report, failure):
    targets = build_targets(report)
    targets["sippy_jobs"] = []
    base = targets["blocking_jobs"][0]
    targets["blocking_jobs"] = [{**base, "prow_url": base["prow_url"] + str(n)} for n in range(2)]
    calls = []
    saved = []

    async def ask(config, prompt):
        calls.append(prompt)
        if len(calls) == 1:
            return deferred_answer(prompt, completed=1)
        assert len(saved[-1]["by_prow_url"]) == 1
        if failure == "cancel":
            raise asyncio.CancelledError
        if failure == "transport":
            raise ChaiUnavailable("Disconnected")
        await asyncio.sleep(10)

    async def run():
        call = analyze_targets(targets, settings(timeout=0.02), ask=ask,
                               on_update=lambda partial: saved.append(deepcopy(partial.data)))
        if failure == "cancel":
            with pytest.raises(asyncio.CancelledError):
                await call
        else:
            result = await call
            assert result.completed == 1
            assert result.status == "partial"
            assert len(result.warnings) == 1
        assert len(calls) == 2
        assert set(saved[-1]["by_prow_url"]) == {base["prow_url"] + "0"}

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["processing", "missing", "overlap"])
def test_initial_errors_prevent_followup_but_retain_good_entries(report, failure):
    targets = build_targets(report)
    targets["sippy_jobs"] = []
    base = targets["blocking_jobs"][0]
    targets["blocking_jobs"] = [{**base, "prow_url": f"https://prow.example/{name}"}
                                for name in ("good", "deferred", "bad")]
    calls = []

    async def ask(config, prompt):
        calls.append(prompt)
        data = json.loads(deferred_answer(prompt, completed=1))
        bad = "https://prow.example/bad"
        if failure == "processing":
            del data["deferred"][bad]
            data["by_prow_url"][bad] = answer(failure_type="Analysis error")
        elif failure == "missing":
            del data["deferred"][bad]
        else:
            data["by_prow_url"][bad] = answer()
        return json.dumps(data)

    result = asyncio.run(analyze_targets(targets, settings(), ask=ask))
    assert len(calls) == 1
    assert result.completed == 1
    assert result.status == "partial"
    assert set(result.data["by_prow_url"]) == {"https://prow.example/good"}
    assert any("Follow-up skipped because the batch had errors" in warning for warning in result.warnings)


def test_malformed_deferral_wrapper_retains_valid_analyses(report):
    target = build_targets(report)["blocking_jobs"][0]
    response = {"by_prow_url": {target["prow_url"]: answer()}, "deferred": "unfinished"}
    result = validate_batch(json.dumps(response), [target], sippy=False)
    assert set(result.accepted) == {target["prow_url"]}
    assert result.errors
    assert not result.deferred


@pytest.mark.parametrize("update", [
    {"reason": "processing_failed"}, {"notes": " "}, {"notes": "x" * 4001}, {"extra": "unsupported"},
])
def test_only_explicit_budget_deferrals_are_eligible(report, update):
    target = build_targets(report)["blocking_jobs"][0]
    response = {"by_prow_url": {}, "deferred": {target["prow_url"]: {
        "reason": "budget_exhausted", "notes": "Evidence and next step", **update,
    }}}
    result = validate_batch(json.dumps(response), [target], sippy=False)
    assert not result.deferred
    assert target["prow_url"] in result.errors


def test_custom_timeout_reserves_time_for_json_response(report):
    prompt = build_prompt(build_targets(report)["blocking_jobs"], sippy=False, evidence={}, timeout=900)
    assert "stop investigating within 800 seconds" in prompt
    assert "hard timeout of 900 seconds" in prompt



@pytest.mark.parametrize("limit,defer_first", [(1, False), (6, True)])
def test_bounded_category_calls_and_at_most_two_active_calls(report, limit, defer_first):
    targets = build_targets(report)
    targets["blocking_jobs"] = [{**targets["blocking_jobs"][0], "prow_url": f"https://prow.example/{n}"}
                                for n in range(7)]
    targets["sippy_jobs"] = [{**targets["sippy_jobs"][0], "analysis_key": f"4.19/job-{n}"}
                            for n in range(5)]

    async def run():
        ready = asyncio.Event()
        release = asyncio.Event()
        active = 0
        peak = 0
        calls = []

        async def ask(config, prompt):
            nonlocal active, peak
            calls.append(prompt_targets(prompt))
            active += 1
            peak = max(peak, active)
            if active == min(limit, 2):
                ready.set()
            await release.wait()
            active -= 1
            if defer_first and "This is the final attempt" not in prompt:
                return deferred_answer(prompt)
            return batch_answer(prompt)

        task = asyncio.create_task(analyze_targets(targets, settings(concurrency=limit), ask=ask))
        try:
            async with asyncio.timeout(1):
                await ready.wait()
                assert peak == min(limit, 2)
                release.set()
                result = await task
            assert len(calls) == (4 if defer_first else 2)
            assert sorted(map(len, calls)) == ([5, 5, 7, 7] if defer_first else [5, 7])
            assert peak <= min(limit, 2)
            assert result.completed == 12
            assert set(result.data["by_prow_url"]) == {t["prow_url"] for t in targets["blocking_jobs"]}
            assert set(result.data["by_sippy_job"]) == {t["analysis_key"] for t in targets["sippy_jobs"]}
        finally:
            release.set()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())







def test_explicit_analysis_error_never_marked_as_analyzed(report):
    async def ask(config, prompt):
        return batch_answer(prompt, failure_type="Analysis error", root_cause="Prow artifacts are inaccessible.",
                            recommendation="Check access to the artifact bucket.")

    result = asyncio.run(analyze_targets(build_targets(report), settings(), ask=ask))
    assert result.status == "unavailable"
    assert result.completed == 0
    assert result.data == {"by_prow_url": {}, "by_sippy_job": {}}
    assert all("Prow artifacts are inaccessible" in warning for warning in result.warnings)
    assert all("Check access to the artifact bucket" in warning for warning in result.warnings)


def test_real_sdk_forwards_progress_for_both_batches(report, monkeypatch, caplog):
    import fastmcp
    from fastmcp import Client, Context, FastMCP

    server = FastMCP("test-chai-progress")

    @server.tool()
    async def ask_persona(question: str, ctx: Context) -> str:
        await ctx.report_progress(progress=1, message="Thinking")
        await ctx.report_progress(progress=2, message=(
            "Reading artifacts synthetic-secret https://prow.example/log?signature=hidden-query "
            "Bearer hidden-bearer\n\x1b[31mworking"
        ))
        return batch_answer(question)

    monkeypatch.setattr(fastmcp, "Client", lambda *args, **kwargs: Client(server, mode=kwargs["mode"]))
    with caplog.at_level(logging.INFO, logger="edge_ocp_ci_monitor"):
        result = asyncio.run(analyze_targets(build_targets(report), settings(timeout=3)))
    assert result.completed == 2
    for category in ("blocking-jobs", "Sippy-tests"):
        assert f"Chai [{category}]: Thinking" in caplog.text
        assert f"Chai [{category}]: Reading artifacts [REDACTED]" in caplog.text
        assert f"Chai [{category}]: completed batch" in caplog.text
    for secret in ("synthetic-secret", "hidden-query", "hidden-bearer", "\x1b"):
        assert secret not in caplog.text


@pytest.mark.parametrize("ending", ["success", "cancel"])
def test_heartbeat_during_silent_batches_and_cleanup(report, monkeypatch, caplog, ending):
    monkeypatch.setattr(analysis, "_HEARTBEAT_SECONDS", 0.005)

    async def ask(config, prompt):
        await asyncio.sleep(0.025 if ending == "success" else 10)
        return batch_answer(prompt)

    async def run():
        task = asyncio.create_task(analyze_targets(build_targets(report), settings(timeout=3), ask=ask))
        if ending == "cancel":
            await asyncio.sleep(0.025)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            result = await task
            assert result.completed == 2
        count = len(caplog.records)
        await asyncio.sleep(0.015)
        assert len(caplog.records) == count
        assert not any(t.get_name().startswith("chai-heartbeat-") for t in asyncio.all_tasks())

    with caplog.at_level(logging.INFO, logger="edge_ocp_ci_monitor"):
        asyncio.run(run())
    for category in ("blocking-jobs", "Sippy-tests"):
        assert f"Chai [{category}]: waiting; elapsed" in caplog.text
    assert "last Chai update none received" in caplog.text


def test_heartbeat_reports_elapsed_and_last_update_age(monkeypatch, caplog):
    monkeypatch.setattr(analysis, "_HEARTBEAT_SECONDS", 0.005)
    now = [100.0]
    monkeypatch.setattr(analysis, "time", SimpleNamespace(monotonic=lambda: now[0]))

    async def run():
        async with analysis._BatchProgress("blocking-jobs", settings()) as progress:
            now[0] = 110.0
            await progress.on_progress(1, None, "Thinking")
            now[0] = 190.0
            await asyncio.sleep(0.012)

    with caplog.at_level(logging.INFO, logger="edge_ocp_ci_monitor"):
        asyncio.run(run())
    assert "elapsed 01:30 / 45:00; last Chai update 01:20 ago" in caplog.text


@pytest.mark.parametrize("valid_tool_list", [True, False])
def test_http_mcp_stateless_progress_and_response(monkeypatch, caplog, valid_tool_list):
    requests = []

    async def respond(request):
        assert request.method == "POST"
        assert request.headers["Authorization"] == "Bearer synthetic-secret"
        assert request.headers["MCP-Protocol-Version"] == "2026-07-28"
        assert "Mcp-Session-Id" not in request.headers
        body = json.loads(request.content)
        requests.append(body)
        assert request.headers["Mcp-Method"] == body["method"]
        meta = body["params"]["_meta"]
        assert meta["io.modelcontextprotocol/protocolVersion"] == "2026-07-28"
        result = {
            "resultType": "complete",
            "_meta": {"io.modelcontextprotocol/serverInfo": {"name": "chai-test", "version": "1"}},
        }
        if body["method"] == "tools/list":
            if valid_tool_list:
                result.update(cacheScope="private", ttlMs=300_000)
            result["tools"] = [{"name": "ask_persona", "inputSchema": {
                "type": "object", "properties": {"question": {"type": "string"}}, "required": ["question"],
            }}]
            return httpx2.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})

        assert body["method"] == "tools/call"
        assert request.headers["Mcp-Name"] == body["params"]["name"] == "ask_persona"
        assert body["params"]["arguments"] == {"question": "investigate"}
        progress = {"jsonrpc": "2.0", "method": "notifications/progress", "params": {
            "progressToken": meta["progressToken"], "progress": 1, "message": "Reading artifacts",
        }}
        result["content"] = [{"type": "text", "text": json.dumps(answer())}]
        reply = {"jsonrpc": "2.0", "id": body["id"], "result": result}
        return httpx2.Response(200, headers={"Content-Type": "text/event-stream"}, text=(
            ": keepalive\n\n"
            f"event: message\ndata: {json.dumps(progress)}\n\n"
            f"event: message\ndata: {json.dumps(reply)}\n\n"
        ))

    real_http_client = httpx2.AsyncClient
    monkeypatch.setattr(httpx2, "AsyncClient", lambda **options: real_http_client(
        transport=httpx2.MockTransport(respond), **options,
    ))

    async def run():
        config = settings(timeout=3)
        async with analysis._BatchProgress("blocking-jobs", config) as progress:
            return await ask_chai(config, "investigate", progress=progress)

    with caplog.at_level(logging.INFO, logger="edge_ocp_ci_monitor"):
        if valid_tool_list:
            assert json.loads(asyncio.run(run())) == answer()
        else:
            with pytest.raises(ChaiUnavailable, match="Invalid MCP response"):
                asyncio.run(run())
    assert [request["method"] for request in requests] == ["tools/call", "tools/list"]
    assert "Chai [blocking-jobs]: Reading artifacts" in caplog.text


def test_http_mcp_unsupported_version_does_not_fall_back(monkeypatch):
    requests = []

    async def respond(request):
        body = json.loads(request.content)
        requests.append(body["method"])
        return httpx2.Response(400, json={
            "jsonrpc": "2.0", "id": body["id"],
            "error": {"code": -32022, "message": "Unsupported protocol version: 2026-07-28"},
        })

    real_http_client = httpx2.AsyncClient
    monkeypatch.setattr(httpx2, "AsyncClient", lambda **options: real_http_client(
        transport=httpx2.MockTransport(respond), **options,
    ))
    with pytest.raises(ChaiUnavailable, match="Unsupported protocol version: 2026-07-28"):
        asyncio.run(ask_chai(settings(timeout=3), "investigate"))
    assert requests == ["tools/call"]


def test_missing_mcp_dependency_does_not_stop_analysis_pipeline(report, monkeypatch):
    import builtins

    original_import = builtins.__import__

    def import_without_sdk(name, *args, **kwargs):
        if name == "fastmcp":
            raise ModuleNotFoundError("No module named 'fastmcp'", name="fastmcp")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", import_without_sdk)
    result = asyncio.run(analyze_targets(build_targets(report), settings()))
    assert result.completed == 0
    assert all("dependencies are missing" in warning for warning in result.warnings)
    assert all("No module named 'fastmcp'" in warning for warning in result.warnings)
    assert all(sys.executable in warning for warning in result.warnings)
    assert list(result.reason_counts.values()) == [2]


@pytest.mark.parametrize("failure", ["transport", "auth", "protocol"])
def test_mcp_failures_have_safe_warnings(monkeypatch, failure):
    import fastmcp
    from fastmcp.exceptions import McpError

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            if failure == "transport":
                raise httpx2.ConnectError("synthetic-secret must not be displayed")
            return self

        async def __aexit__(self, *args):
            pass

        async def call_tool(self, *args, **kwargs):
            if failure == "protocol":
                raise McpError(code=-32603, message="Protocol failure: synthetic-secret")
            return SimpleNamespace(is_error=False, content=[
                SimpleNamespace(type="text", text="Authentication failed: synthetic-secret"),
            ])

    monkeypatch.setattr(fastmcp, "Client", FakeClient)
    with pytest.raises(ChaiUnavailable) as exc:
        asyncio.run(ask_chai(settings(), "test"))
    assert "synthetic-secret" not in str(exc.value)
    assert "Reason:" in str(exc.value)
    expected = {"transport": "ConnectError", "protocol": "Protocol failure"}.get(failure, "Authentication failed")
    assert expected in str(exc.value)


@pytest.mark.parametrize("status", [401, 429])
def test_http_failure_exposes_status_without_body_or_credentials(monkeypatch, status):
    import fastmcp

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            request = httpx2.Request("POST", "https://chai.example/mcp?token=synthetic-secret")
            response = httpx2.Response(status, request=request, text="sensitive-server-body")
            raise httpx2.HTTPStatusError("synthetic-secret", request=request, response=response)

        async def __aexit__(self, *args):
            pass

    monkeypatch.setattr(fastmcp, "Client", FakeClient)
    with pytest.raises(ChaiUnavailable) as exc:
        asyncio.run(ask_chai(settings(), "test"))
    message = str(exc.value)
    assert f"HTTP {status}" in message
    assert "synthetic-secret" not in message
    assert "sensitive-server-body" not in message


def test_nested_transport_reason_redacts_url_and_bearer_credentials(monkeypatch):
    import fastmcp

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            cause = ExceptionGroup("connection errors", [httpx2.ConnectError(
                "DNS lookup failed for https://name:hidden-password@chai.example/mcp?signature=hidden-query#hidden-fragment "
                "Authorization: Bearer synthetic-secret",
            )])
            raise RuntimeError("Client failed to connect") from cause

        async def __aexit__(self, *args):
            pass

    monkeypatch.setattr(fastmcp, "Client", FakeClient)
    with pytest.raises(ChaiUnavailable) as exc:
        asyncio.run(ask_chai(settings(), "test"))
    message = str(exc.value)
    assert "DNS lookup failed" in message
    assert "ConnectError" in message
    for secret in ("hidden-password", "hidden-query", "hidden-fragment", "synthetic-secret"):
        assert secret not in message


def test_cli_fallback_retains_fresh_dashboard_markers_and_sidecars(collected_report, tmp_path, monkeypatch, caplog):
    monkeypatch.delenv("CHAI_MCP_TOKEN", raising=False)
    monkeypatch.delenv("CHAI_MCP_URL", raising=False)
    monkeypatch.setattr(collection.timing, "fetch_job_runs", lambda name, version: [
        {"overall_result": "S", "timestamp": 200_000},
        {"overall_result": "I", "timestamp": 100_000},
        {"overall_result": "F", "timestamp": "1970-01-01T00:00:20Z"},
        {"overall_result": "F", "timestamp": "invalid"},
    ])
    out = tmp_path / "report.html"
    result = CliRunner().invoke(cli.main, ["--output", str(out), "--skip-prow", "--json"])
    assert result.exit_code == 0, result.exception
    assert "BLOCKING_JOBS_START" in result.output
    assert "BLOCKING|job-sno|https://prow.example/latest|SNO|4.19|" in result.output
    html = out.read_text()
    assert "CHAI_MCP_TOKEN" in html and "CHAI_MCP_URL" in html
    assert "Chai AI analysis unavailable" in html
    assert "AI-enriched via Chai" not in html
    assert "use Claude directly" not in html
    assert "CHAI_MCP_TOKEN" in caplog.text
    assert out.with_suffix(".sippy-summary.json").exists()
    assert not out.with_suffix(".chai-targets.json").exists()
    assert not out.with_suffix(".analysis.json").exists()
    assert not out.with_suffix(".chai-status.json").exists()
    assert not out.with_suffix(".ai-targets.json").exists()
    snapshot = json.loads(out.with_suffix(".json").read_text())
    assert snapshot["streams"][0]["payloads"]
    assert snapshot["streams"][0]["regressions"][0]["latest_failure_ms"] == 100_000
    assert set(tmp_path.iterdir()) == {out, out.with_suffix(".json"), out.with_suffix(".sippy-summary.json")}


@pytest.mark.parametrize("versions,expected_versions", [
    (None, None),
    (" 4.19, 5.1 ", ["4.19", "5.1"]),
])
def test_component_readiness_receives_selected_versions_or_all_by_default(
    collected_report, tmp_path, monkeypatch,
    versions, expected_versions,
):
    monkeypatch.delenv("CHAI_MCP_TOKEN", raising=False)
    monkeypatch.delenv("CHAI_MCP_URL", raising=False)
    finding = ComponentRegression(
        component="arbiter-component", test_name="arbiter-regression", test_suite="s",
        test_id="arbiter-test", capability="", version="5.1", comparison="TNA",
    )
    requested_versions = []

    def collect(selected_versions):
        requested_versions.append(selected_versions)
        return [finding], ["View 5.1-ha-vs-single unavailable: synthetic timeout"]

    monkeypatch.setattr(collection.component_readiness, "collect", collect)
    out = tmp_path / "report.html"

    arguments = ["--skip-prow", "--json", "--output", str(out)]
    if versions is not None:
        arguments.extend(["--versions", versions])
    result = CliRunner().invoke(cli.main, arguments)

    assert result.exit_code == 0, result.exception
    assert requested_versions == [expected_versions]
    data = json.loads(out.with_suffix(".json").read_text())
    assert [stream["version"] for stream in data["streams"]] == ["4.19"]
    assert data["component_regressions"][0]["version"] == "5.1"
    assert data["component_regressions"][0]["comparison"] == "TNA"
    html = out.read_text()
    assert 'data-crcomparison="TNA"' in html
    assert 'data-crversion="5.1"' in html
    assert "arbiter-regression" in html
    assert "Component Readiness: View 5.1-ha-vs-single unavailable" in html


@pytest.mark.parametrize("available,command", [
    ({"gcloud", "gsutil"}, ["/bin/gcloud", "storage", "cat"]),
    ({"gsutil"}, ["/bin/gsutil", "cat"]),
    (set(), None),
])
def test_cli_selects_storage_command_for_prow_attempts(collected_report, tmp_path, monkeypatch, available, command):
    monkeypatch.delenv("CHAI_MCP_TOKEN", raising=False)
    monkeypatch.delenv("CHAI_MCP_URL", raising=False)
    job = collected_report.streams[0].payloads[0].jobs[0]
    prefix = "https://prow.example/view/gs/bucket/logs/job-sno/"
    job.prow_url = prefix + "latest"
    job.previous_attempts[0].prow_url = prefix + "previous"
    monkeypatch.setattr(collection.shutil, "which", lambda name: f"/bin/{name}" if name in available else None)
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        return SimpleNamespace(returncode=0, stdout='<testsuite><testcase name="junit-test">'
                               '<failure message="synthetic"/></testcase></testsuite>')

    monkeypatch.setattr(collection.prow, "subprocess", SimpleNamespace(run=run))
    out = tmp_path / "report.html"
    result = CliRunner().invoke(cli.main, ["--skip-sippy", "--output", str(out), "--json"])
    assert result.exit_code == 0, result.exception
    html = out.read_text()
    if command is None:
        assert calls == []
        assert "Prow artifacts unavailable" in html
    else:
        assert sorted(calls) == [
            [*command, f"gs://bucket/logs/job-sno/{build}/artifacts/junit_operator.xml"]
            for build in ("latest", "previous")
        ]
        exported = json.loads(out.with_suffix(".json").read_text())["streams"][0]["payloads"][0]["edge_jobs"][0]
        assert exported["failing_tests"][0]["name"] == "junit-test"
        assert exported["previous_attempts"][0]["failing_tests"][0]["name"] == "junit-test"


def test_cli_empty_stream_is_unavailable(collected_report, tmp_path, monkeypatch):
    monkeypatch.delenv("CHAI_MCP_TOKEN", raising=False)
    monkeypatch.delenv("CHAI_MCP_URL", raising=False)
    collected_report.streams[0].payloads.clear()
    out = tmp_path / "report.html"
    result = CliRunner().invoke(cli.main, ["--skip-sippy", "--skip-prow", "--output", str(out)])
    assert result.exit_code == 0, result.exception
    html = out.read_text()
    assert 'class="health-status unavailable"' in html
    assert "Payload data unavailable" in html
    assert "No terminal payload data for 4.19" in html
    assert "No blocking failures found" not in html
    assert "All edge jobs are passing across all monitored payloads" not in html
    assert "UNAVAILABLE|4.19|" in result.stdout.splitlines()


RC_TAGS = ("4.19.0-0.nightly-2026-12-02-000000", "4.19.0-0.nightly-2026-12-01-000000")
RC_SNO_FAILURE = {"results": {"blockingJobs": {
    "periodic-ci-example-e2e-sno": {"url": "https://prow.example/sno/1", "state": "Failed"},
}}}
RC_NON_EDGE_ONLY = {"results": {"blockingJobs": {
    "periodic-ci-example-e2e-aws": {"url": "https://prow.example/aws/1", "state": "Succeeded"},
}}}


def run_with_release_controller(tmp_path, monkeypatch, details):
    """Drive the shared collector offline; a None detail exhausts retries like repeated 500s."""
    def get(url, timeout=None):
        response = SimpleNamespace(raise_for_status=lambda: None)
        if url.endswith("/tags"):
            response.json = lambda: {"tags": [{"name": tag, "phase": "Rejected"} for tag in details]}
        elif (detail := details[url.rsplit("/", 1)[1]]) is None:
            raise requests.exceptions.RetryError("too many 500 error responses")
        else:
            response.json = lambda: detail
        return response

    monkeypatch.delenv("CHAI_MCP_TOKEN", raising=False)
    monkeypatch.delenv("CHAI_MCP_URL", raising=False)
    monkeypatch.setattr(release_controller, "_session", SimpleNamespace(get=get))
    out = tmp_path / "report.html"
    result = CliRunner().invoke(cli.main, [
        "--versions", "4.19", "--payloads", "2", "--skip-sippy", "--skip-prow", "--json", "--output", str(out),
    ])
    assert result.exit_code == 0, result.exception
    return result.stdout, out.read_text(), json.loads(out.with_suffix(".json").read_text())


def test_cli_partial_release_controller_failure_keeps_results_and_warns(tmp_path, monkeypatch):
    stdout, html, data = run_with_release_controller(
        tmp_path, monkeypatch, {RC_TAGS[0]: None, RC_TAGS[1]: RC_SNO_FAILURE},
    )
    assert stdout.splitlines() == [
        "BLOCKING_JOBS_START",
        f"BLOCKING|periodic-ci-example-e2e-sno|https://prow.example/sno/1|SNO|4.19|{RC_TAGS[1]}|",
        "BLOCKING_JOBS_END",
        "UNAVAILABLE_PAYLOADS_START",
        f"UNAVAILABLE|4.19|{RC_TAGS[0]}",
        "UNAVAILABLE_PAYLOADS_END",
    ]
    assert f"Release Controller: Job results unavailable for 1 of 2 payloads in 4.19: {RC_TAGS[0]}" in html
    assert "Payload coverage is incomplete" in html
    assert "timeline-dot edge-unavailable" in html
    assert '<span class="payload-tip-note">Job results unavailable</span>' in html
    assert [p["job_data_available"] for p in data["streams"][0]["payloads"]] == [False, True]
    # One collected payload cannot establish a trend against an unobserved older half.
    trend = html.split('<div class="health-trend">', 1)[1].split("</div>", 1)[0]
    assert "insufficient data" in trend
    assert "worsening" not in trend and "0.0 older" not in trend


@pytest.mark.parametrize("availability,failing,expected", [
    ((True, False, False), (True, False, False), "insufficient data"),
    ((True,), (True,), "insufficient data"),
    ((True, True), (True, False), "trend-indicator worsening"),
    ((True, False, True), (True, False, False), "trend-indicator worsening"),
    ((True, True), (False, True), "trend-indicator improving"),
])
def test_trend_requires_observed_recent_and_older_payloads(availability, failing, expected):
    job = JobRun("job-sno", "https://prow.example/latest", JobResult.FAILURE, JobType.BLOCKING, "SNO")
    payloads = [
        Payload(f"4.19.0-0.nightly-2026-11-1{i}-070000", "nightly", "4.19", PayloadStatus.REJECTED,
                jobs=[job] if fails else [], job_data_available=available)
        for i, (available, fails) in enumerate(zip(availability, failing, strict=True))
    ]
    html = generate_chai_html(MonitorReport(generated_at="now", streams=[StreamReport("nightly", "4.19", payloads)]))
    trend = html.split('<div class="health-trend">', 1)[1].split("</div>", 1)[0]
    assert expected in trend
    if expected == "insufficient data":
        assert "&#9660;" not in trend and "&#9650;" not in trend and "0.0 older" not in trend
    else:
        assert "insufficient data" not in trend


def test_cli_total_release_controller_failure_is_unavailable(tmp_path, monkeypatch):
    stdout, html, data = run_with_release_controller(tmp_path, monkeypatch, dict.fromkeys(RC_TAGS))
    assert "BLOCKING_JOBS_START" not in stdout
    assert [line for line in stdout.splitlines() if line.startswith("UNAVAILABLE|")] == [
        f"UNAVAILABLE|4.19|{tag}" for tag in RC_TAGS
    ]
    assert 'class="health-status unavailable"' in html
    assert 'title="No job results collected"' in html
    assert "Payload data unavailable" in html
    assert "Rejected for non-edge reasons" not in html
    assert "All edge jobs are passing across all monitored payloads" not in html
    assert "No failing blocking jobs found across monitored payloads." not in html
    assert "No blocking failures found" not in html
    assert not any(p["job_data_available"] for p in data["streams"][0]["payloads"])


def test_cli_partial_release_controller_failure_without_failures_is_incomplete(tmp_path, monkeypatch):
    stdout, html, data = run_with_release_controller(
        tmp_path, monkeypatch, {RC_TAGS[0]: None, RC_TAGS[1]: RC_NON_EDGE_ONLY},
    )
    assert stdout.splitlines() == [
        "UNAVAILABLE_PAYLOADS_START",
        f"UNAVAILABLE|4.19|{RC_TAGS[0]}",
        "UNAVAILABLE_PAYLOADS_END",
    ]
    assert 'class="health-status incomplete"' in html
    assert 'title="Job results unavailable for 1 of 2 payloads"' in html
    assert "No failing blocking jobs found in available payload data." in html
    assert "&#9675;</span> job results unavailable" in html
    assert "Payload coverage is incomplete" in html
    assert "All edge jobs are passing across all monitored payloads" not in html
    assert [p["job_data_available"] for p in data["streams"][0]["payloads"]] == [False, True]


def test_cli_collector_crash_reports_every_release_unavailable(collected_report, tmp_path, monkeypatch):
    monkeypatch.delenv("CHAI_MCP_TOKEN", raising=False)
    monkeypatch.delenv("CHAI_MCP_URL", raising=False)

    def crash(*args):
        raise RuntimeError("synthetic collector failure")

    monkeypatch.setattr(collection, "collect_payloads", crash)
    out = tmp_path / "report.html"
    result = CliRunner().invoke(cli.main, ["--output", str(out), "--skip-prow"])
    assert result.exit_code == 0, result.exception
    assert result.stdout.splitlines() == [
        "UNAVAILABLE_PAYLOADS_START",
        "UNAVAILABLE|4.19|",
        "UNAVAILABLE_PAYLOADS_END",
    ]
    html = out.read_text()
    assert "Release Controller: synthetic collector failure" in html
    assert "Release Controller: No terminal payload data for 4.19" in html
    assert 'class="health-status unavailable"' in html
    assert "All edge jobs are passing across all monitored payloads" not in html
    # Sippy results collected alongside the failed payload collection stay in the report.
    assert "job-sno" in html


def test_cli_valid_results_without_edge_jobs_remain_healthy(tmp_path, monkeypatch):
    stdout, html, data = run_with_release_controller(
        tmp_path, monkeypatch, {RC_TAGS[0]: RC_NON_EDGE_ONLY, RC_TAGS[1]: {"results": {}}},
    )
    assert stdout == ""
    assert "Release Controller:" not in html
    assert "Payload coverage is incomplete" not in html
    assert 'class="health-status healthy"' in html
    assert "All edge jobs are passing across all monitored payloads" in html
    assert "No failing blocking jobs found across monitored payloads." in html
    assert all(p["job_data_available"] for p in data["streams"][0]["payloads"])


@pytest.mark.parametrize("available,export_json", [(True, True), (False, False)])
def test_cli_enrichment_and_remote_failure(report, collected_report, tmp_path, monkeypatch, available, export_json):
    monkeypatch.setenv("CHAI_MCP_TOKEN", "synthetic-secret")
    monkeypatch.setenv("CHAI_MCP_URL", "https://chai.example/mcp")

    async def ask(config, prompt, **kwargs):
        assert config.timeout == 2700
        assert config.concurrency == 2
        if not available:
            raise ChaiUnavailable("Endpoint unavailable.")
        return batch_answer(prompt)

    monkeypatch.setattr("edge_ocp_ci_monitor.analysis.ask_chai", ask)
    out = tmp_path / "report.html"
    arguments = ["--skip-prow", "--output", str(out)] + (["--json"] if export_json else [])
    result = CliRunner().invoke(cli.main, arguments)
    assert result.exit_code == 0, result.exception
    html = out.read_text()
    assert ("AI-enriched via Chai" in html) == available
    assert ("Chai AI analysis unavailable" in html) != available
    assert "synthetic-secret" not in html
    assert bool(report.streams[0].payloads[0].jobs[0].deep_analysis) == available
    assert bool(report.streams[0].regressions[0].deep_analysis) == available
    if export_json:
        export = json.loads(out.with_suffix(".json").read_text())
        stream = export["streams"][0]
        assert bool(stream["payloads"][0]["edge_jobs"][0]["deep_analysis"]) == available
        assert bool(stream["regressions"][0]["deep_analysis"]) == available
    assert not out.with_suffix(".analysis.json").exists()
    assert not out.with_suffix(".chai-targets.json").exists()
    assert not out.with_suffix(".chai-status.json").exists()
    assert not out.with_suffix(".ai-targets.json").exists()
    expected = {out, out.with_suffix(".sippy-summary.json")}
    if export_json:
        expected.add(out.with_suffix(".json"))
    assert set(tmp_path.iterdir()) == expected


@pytest.mark.parametrize("interrupted", [False, True])
def test_cli_checkpoints_html_and_json_before_followup(report, collected_report, tmp_path, monkeypatch, interrupted):
    monkeypatch.setenv("CHAI_MCP_TOKEN", "synthetic-secret")
    monkeypatch.setenv("CHAI_MCP_URL", "https://chai.example/mcp")
    report.streams[0].regressions = []
    first = report.streams[0].payloads[0].jobs[0]
    second = deepcopy(first)
    second.prow_url = "https://prow.example/second"
    report.streams[0].payloads[0].jobs.append(second)
    out = tmp_path / "report.html"
    calls = []
    environment = report_rendering._JINJA_ENV
    template = tmp_path / "dashboard.html"
    template.write_text(environment.loader.get_source(environment, template.name)[0])
    loader = FileSystemLoader([str(tmp_path), *environment.loader.searchpath])
    monkeypatch.setattr(report_rendering, "_JINJA_ENV", environment.overlay(loader=loader))

    async def ask(config, prompt, **kwargs):
        calls.append(prompt)
        assert not out.with_suffix(".analysis.json").exists()
        assert not out.with_suffix(".chai-targets.json").exists()
        if len(calls) == 1:
            export = json.loads(out.with_suffix(".json").read_text())
            assert all(job["deep_analysis"] is None
                       for job in export["streams"][0]["payloads"][0]["edge_jobs"])
            template.write_text("{{ context_added_in_another_revision | tojson }}")
            return deferred_answer(prompt, completed=1)
        html = out.read_text()
        assert "Observed test regression" in html
        assert "Chai analysis is in progress (1/2 targets completed)" in html
        export = json.loads(out.with_suffix(".json").read_text())
        jobs = export["streams"][0]["payloads"][0]["edge_jobs"]
        assert jobs[0]["deep_analysis"]["root_cause"] == answer()["root_cause"]
        assert jobs[1]["deep_analysis"] is None
        if interrupted:
            raise asyncio.CancelledError
        return batch_answer(prompt)

    monkeypatch.setattr("edge_ocp_ci_monitor.analysis.ask_chai", ask)
    arguments = ["--skip-prow", "--output", str(out), "--json"]
    if interrupted:
        with pytest.raises(asyncio.CancelledError):
            CliRunner().invoke(cli.main, arguments)
    else:
        result = CliRunner().invoke(cli.main, arguments)
        assert result.exit_code == 0, result.exception
        assert "analysis is in progress" not in out.read_text()
        assert "Chai AI analysis unavailable" not in out.read_text()
    data = json.loads(out.with_suffix(".json").read_text())
    jobs = data["streams"][0]["payloads"][0]["edge_jobs"]
    assert sum(job["deep_analysis"] is not None for job in jobs) == (1 if interrupted else 2)
    assert not out.with_suffix(".analysis.json").exists()
    assert not out.with_suffix(".chai-targets.json").exists()
    assert len(calls) == 2
    assert not out.with_suffix(".analysis.json.tmp").exists()


def test_collected_report_does_not_relabel_stale_analysis_as_chai(report, collected_report, tmp_path, monkeypatch):
    monkeypatch.delenv("CHAI_MCP_TOKEN", raising=False)
    monkeypatch.delenv("CHAI_MCP_URL", raising=False)
    report.streams[0].payloads[0].jobs[0].deep_analysis = DeepAnalysis(root_cause="Old Claude output")
    out = tmp_path / "report.html"
    result = CliRunner().invoke(cli.main, ["--skip-prow", "--output", str(out)])
    assert result.exit_code == 0, result.exception
    assert "Old Claude output" not in out.read_text()
    assert "AI-enriched via Chai" not in out.read_text()


def test_chai_keeps_explicit_local_analysis_import(report, tmp_path, monkeypatch):
    out = tmp_path / "report.html"
    generate_chai_html(report, out)
    source = tmp_path / "external-analysis.json"
    source.write_text(json.dumps({"by_prow_url": {"https://prow.example/latest": answer()}}))

    async def unexpected_call(*args, **kwargs):
        pytest.fail("Explicit local merge must not call Chai")

    monkeypatch.setattr(analysis, "ask_chai", unexpected_call)
    result = CliRunner().invoke(cli.main, ["--merge-analysis", str(source), "--output", str(out)])
    assert result.exit_code == 0, result.exception
    assert "Observed test regression" in out.read_text()
    assert "AI-enriched via Chai" in out.read_text()
    assert "AI-enriched via Claude" not in out.read_text()
    assert set(tmp_path.iterdir()) == {out, source}


def test_manual_prow_prompt_includes_retry_guidance_and_omits_local_logs(report):
    report.streams[0].payloads[0].jobs[0].error_summary = "Synthetic local error excerpt"
    html = generate_chai_html(report, ai_warnings=["<missing evidence>"])
    _, _, prompt = html.partition("<code>Investigate this failing Prow job:")
    prompt, _, _ = prompt.partition("</code>")
    assert "https://prow.example/latest" in prompt
    assert "Previous attempts: https://prow.example/previous" in prompt
    assert "Start with the latest run's step results" in prompt
    assert "Inspect the previous attempts independently" in prompt
    assert "State which comparisons you could verify" in prompt
    assert "Include a suspect PR only when the payload diff and failure evidence connect it" in prompt
    assert "Synthetic local error excerpt" not in prompt
    assert "&lt;missing evidence&gt;" in html


def test_no_targets_does_not_connect():
    async def ask(config, prompt):
        pytest.fail("No MCP request should be made without targets")

    result = asyncio.run(analyze_targets(build_targets(MonitorReport()), settings(), ask=ask))
    assert result.status == "not_needed"
    assert result.requested == 0


# Jira recommendations must come from a validated Chai decision, never failure thresholds.
def jira_decision(**updates):
    return {
        "search_status": "checked",
        "search_summary": "Searched OCPBUGS by failed test and root-cause signature; no covering issue found.",
        "existing_bugs": [],
        "new_bug": {
            "title": "[SNO] API unavailable after reboot",
            "description": "SNO loses API access after reboot.\nEvidence: https://prow.example/latest\n"
                           "Reproduce by rebooting the node; API readiness never recovers.\n"
                           "Searched OCPBUGS for the readiness signature; no covering bug exists.",
            "target_versions": [{"name": "4.19.0", "id": "19400"}],
        }, **updates,
    }


def test_jira_prompt_requires_read_only_duplicate_check_and_edge_scope(report):
    prompt = build_prompt(build_targets(report)["blocking_jobs"], sippy=False, evidence={})
    for requirement in ("never create", "existing_bugs", "new_bug=null", "two node fencing",
                        "two node arbiter", "Single Node OpenShift", "never invent IDs",
                        "low pass rate or blocking/persistent status alone"):
        assert requirement in prompt
    assert "[OCPBUGS-123](https://redhat.atlassian.net/browse/OCPBUGS-123)" in prompt
    assert "Never invent an issue key or URL for an unfiled proposal" in prompt


@pytest.mark.parametrize("sippy,topology", [(False, "SNO"), (False, "TNA"), (True, "TNF")])
def test_chai_recommended_draft_prefills_jira_link(report, sippy, topology):
    from urllib.parse import parse_qs, urlparse

    from edge_ocp_ci_monitor.report import merge_analysis_data

    report.streams[0].payloads[0].jobs[0].topology = topology
    report.streams[0].regressions[0].topology = topology
    targets = build_targets(report)
    targets["blocking_jobs" if sippy else "sippy_jobs"] = []

    async def ask(config, prompt):
        return batch_answer(prompt, jira=jira_decision())

    result = asyncio.run(analyze_targets(targets, settings(), ask=ask))
    assert result.completed == 1 and not result.warnings
    merge_analysis_data(report, result.data)
    assert len(report.suggested_bugs) == 1
    bug = report.suggested_bugs[0]
    assert bug.topology == topology
    assert bug.versions == ["4.19.0"]
    params = parse_qs(urlparse(bug.create_url).query)
    assert params["summary"] == [bug.title]
    assert params["description"] == [bug.full_description]
    assert params["customfield_10855"] == ["19400"]
    assert params["labels"] == ["issue-for-agent"]
    assert "fixVersions" not in params


@pytest.mark.parametrize("decision", [
    jira_decision(new_bug=None),
    jira_decision(search_status="unavailable", new_bug=None),
    jira_decision(existing_bugs=["OCPBUGS-123"], new_bug=None),
])
def test_no_draft_without_explicit_recommendation(report, decision):
    from edge_ocp_ci_monitor.report import merge_analysis_data

    async def ask(config, prompt):
        return batch_answer(prompt, jira=decision)

    result = asyncio.run(analyze_targets(build_targets(report), settings(), ask=ask))
    assert result.completed == 2 and not result.warnings
    merge_analysis_data(report, result.data)
    assert not report.suggested_bugs


@pytest.mark.parametrize("decision", [
    [],
    jira_decision(search_status="unavailable"),
    jira_decision(search_summary=""),
    jira_decision(existing_bugs=["OCPBUGS-123"]),
    jira_decision(new_bug={}),
    jira_decision(new_bug={**jira_decision()["new_bug"], "target_versions": []}),
    jira_decision(new_bug={**jira_decision()["new_bug"], "target_versions": [{"name": "4.20.0", "id": "2000"}]}),
    jira_decision(new_bug={**jira_decision()["new_bug"], "target_versions": [{"name": "4.19.0", "id": "invented"}]}),
])
def test_invalid_jira_decisions_preserve_diagnosis_but_never_show_draft(report, decision):
    from edge_ocp_ci_monitor.report import merge_analysis_data

    async def ask(config, prompt):
        return batch_answer(prompt, jira=decision)

    result = asyncio.run(analyze_targets(build_targets(report), settings(), ask=ask))
    assert result.completed == 2
    assert result.warnings
    assert not result.dashboard_warnings
    merge_analysis_data(report, result.data)
    assert report.streams[0].payloads[0].jobs[0].deep_analysis.root_cause == answer()["root_cause"]
    assert not report.suggested_bugs


def test_cli_rejected_jira_draft_has_no_analysis_warning(report, collected_report, tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("CHAI_MCP_TOKEN", "synthetic-secret")
    monkeypatch.setenv("CHAI_MCP_URL", "https://chai.example/mcp")

    async def ask(config, prompt, **kwargs):
        if "analysis_key" not in prompt_targets(prompt)[0]:
            return batch_answer(prompt)
        return batch_answer(prompt, jira=jira_decision(existing_bugs=["OCPBUGS-123"]))

    monkeypatch.setattr("edge_ocp_ci_monitor.analysis.ask_chai", ask)
    out = tmp_path / "report.html"
    with caplog.at_level(logging.WARNING, logger="edge_ocp_ci_monitor"):
        result = CliRunner().invoke(cli.main, ["--skip-prow", "--output", str(out)])
    assert result.exit_code == 0, result.exception
    html = out.read_text()
    reason = "Chai recommended a new bug without ruling out existing bugs."
    assert reason in caplog.text
    assert reason not in html
    assert 'id="chai-analysis-warning"' not in html
    assert answer()["root_cause"] in html
    assert report.streams[0].regressions[0].deep_analysis
    assert not report.suggested_bugs


def test_drafts_outside_allowed_topologies_rejected(report):
    target = {**build_targets(report)["blocking_jobs"][0], "topology": "HA"}
    result = validate_batch(json.dumps({"by_prow_url": {
        target["prow_url"]: answer(jira=jira_decision()),
    }}), [target], sippy=False)
    assert target["prow_url"] in result.accepted
    assert "outside SNO, TNA and TNF" in next(iter(result.errors.values()))
    assert result.accepted[target["prow_url"]]["jira"]["new_bug"] is None


def test_known_bug_from_collector_prevents_new_drafts_in_both_categories(report):
    from edge_ocp_ci_monitor.report import merge_analysis_data

    report.streams[0].regressions[0].jira_bug = "OCPBUGS-123"
    targets = build_targets(report)
    assert all(t["known_existing_bugs"] == ["OCPBUGS-123"] for values in targets.values() for t in values)

    async def ask(config, prompt):
        return batch_answer(prompt, jira=jira_decision())

    result = asyncio.run(analyze_targets(targets, settings(), ask=ask))
    assert result.completed == 2 and result.warnings
    merge_analysis_data(report, result.data)
    assert not report.suggested_bugs


def test_later_existing_bug_retracts_earlier_draft(report):
    from edge_ocp_ci_monitor.report import merge_analysis_data

    snapshots = []

    async def ask(config, prompt):
        if "analysis_key" in prompt_targets(prompt)[0]:
            return batch_answer(prompt, jira=jira_decision(existing_bugs=["OCPBUGS-123"], new_bug=None))
        return batch_answer(prompt, jira=jira_decision())

    def save(result):
        merge_analysis_data(report, result.data)
        snapshots.append(len(report.suggested_bugs))

    result = asyncio.run(analyze_targets(build_targets(report), settings(concurrency=1), ask=ask, on_update=save))
    assert result.completed == 2 and not result.warnings
    assert snapshots == [0, 1, 0]


def test_duplicate_recommendations_merge_versions_and_preserve_json_export(report, tmp_path):
    from urllib.parse import parse_qs, urlparse

    from edge_ocp_ci_monitor.report import merge_analysis_data

    other = deepcopy(report.streams[0])
    other.version = "4.20"
    other.regressions[0].version = "4.20"
    report.streams.append(other)
    targets = build_targets(report)
    assert targets["blocking_jobs"][0]["versions"] == ["4.19", "4.20"]

    async def ask(config, prompt):
        data = json.loads(batch_answer(prompt))
        group = next(iter(data))
        for target in prompt_targets(prompt):
            key = target.get("analysis_key", target.get("prow_url"))
            decision = jira_decision()
            decision["new_bug"]["target_versions"] = [
                {"name": version + ".0", "id": "19400" if version == "4.19" else "20400"}
                for version in target.get("versions", [target["version"]])
            ]
            data[group][key]["jira"] = decision
        return json.dumps(data)

    result = asyncio.run(analyze_targets(targets, settings(), ask=ask))
    assert not result.warnings
    merge_analysis_data(report, result.data)
    assert len(report.suggested_bugs) == 1
    bug = report.suggested_bugs[0]
    assert bug.versions == ["4.19.0", "4.20.0"]
    assert parse_qs(urlparse(bug.create_url).query)["customfield_10855"] == ["19400", "20400"]
    path = tmp_path / "report.json"
    generate_json(report, path)
    assert json.loads(path.read_text())["suggested_bugs"][0]["versions"] == bug.versions


def test_collection_without_chai_never_suggests_threshold_based_bugs(collected_report, tmp_path, monkeypatch):
    monkeypatch.delenv("CHAI_MCP_TOKEN", raising=False)
    monkeypatch.delenv("CHAI_MCP_URL", raising=False)
    out = tmp_path / "report.html"
    result = CliRunner().invoke(cli.main, ["--skip-prow", "--output", str(out), "--json"])
    assert result.exit_code == 0, result.exception
    html = out.read_text()
    assert "No new bugs recommended for this run." in html
    assert "Chai analysis is incomplete or unavailable." in html
    assert 'class="jira-draft-summary"' not in html
    assert json.loads(out.with_suffix(".json").read_text())["suggested_bugs"] == []
    assert collected_report.streams[0].payloads[0].jobs[0].job_type == JobType.BLOCKING


def test_jira_draft_escapes_model_html_without_losing_description(report):
    from html.parser import HTMLParser

    from edge_ocp_ci_monitor.report import merge_analysis_data

    target = build_targets(report)["blocking_jobs"][0]
    decision = jira_decision()
    decision["new_bug"]["title"] = '<img src=x onerror="alert(1)"> & title'
    decision["new_bug"]["description"] = '</textarea><script>alert(1)</script> &amp; evidence'
    data = {"by_prow_url": {target["prow_url"]: answer(jira=decision)}}
    merge_analysis_data(report, data)
    html = generate_chai_html(report)
    assert '&lt;/textarea&gt;&lt;script&gt;alert(1)&lt;/script&gt; &amp;amp; evidence' in html

    class Images(HTMLParser):
        count = 0

        def handle_starttag(self, tag, attrs):
            if tag == "img":
                self.count += 1

    parser = Images()
    parser.feed(html)
    assert parser.count == 0


def test_local_analysis_import_removes_prior_jira_drafts(report, tmp_path):
    from edge_ocp_ci_monitor.report import merge_analysis_data, patch_analysis_html

    out = tmp_path / "report.html"
    source = tmp_path / "analysis.json"
    merge_analysis_data(report, {"by_sippy_job": {
        "4.19/job-sno": answer(jira=jira_decision()),
    }})
    generate_chai_html(report, out)
    assert "Review draft in Jira" in out.read_text()
    source.write_text(json.dumps({"by_prow_url": {
        "https://prow.example/latest": answer(root_cause="Updated diagnosis from external analysis"),
    }}))
    patch_analysis_html(out, source)
    html = out.read_text()
    assert 'id="section-suggested-bugs"' not in html
    assert "Review draft in Jira" not in html
    assert 'id="tab-payload-health"' in html
    assert "Updated diagnosis from external analysis" in html


def test_local_analysis_import_without_matching_cards_preserves_drafts(report, tmp_path):
    from edge_ocp_ci_monitor.report import merge_analysis_data, patch_analysis_html

    merge_analysis_data(report, {"by_sippy_job": {"4.19/job-sno": answer(jira=jira_decision())}})
    out, source = tmp_path / "report.html", tmp_path / "analysis.json"
    generate_chai_html(report, out, ai_warnings=["Original request failed"])
    original = out.read_text()
    assert 'id="section-suggested-bugs"' in original
    for entries in ({}, {"https://prow.example/no-match": answer()}):
        source.write_text(json.dumps({"by_prow_url": entries}))
        patch_analysis_html(out, source)
        assert out.read_text() == original


def test_partial_and_complete_analysis_imports_update_saved_warning(report, tmp_path):
    from edge_ocp_ci_monitor.report import patch_analysis_html

    out, source = tmp_path / "report.html", tmp_path / "analysis.json"
    generate_chai_html(report, out, ai_warnings=["Original request failed"])
    target_url = report.streams[0].payloads[0].jobs[0].prow_url
    sippy_key = report.streams[0].regressions[0].analysis_key

    def replace(group, key, **updates):
        source.write_text(json.dumps({group: {key: answer(**updates)}}))
        patch_analysis_html(out, source)
        return out.read_text()

    html = replace("by_prow_url", target_url)
    assert "Chai analysis remains incomplete for 1 requested target." in html
    assert "Diagnostics from the original Chai run" in html

    html = replace("by_prow_url", target_url, failure_type="Analysis error")
    assert "Chai analysis remains incomplete for 2 requested targets." in html
    html = replace("by_sippy_job", sippy_key)
    assert "Chai analysis remains incomplete for 1 requested target." in html

    html = replace("by_prow_url", target_url)
    assert 'id="chai-analysis-warning"' not in html
    assert "Original request failed" not in html

    html = replace("by_sippy_job", sippy_key, failure_type="Analysis error")
    assert "Chai analysis remains incomplete for 1 requested target." in html
    assert 'id="chai-analysis-warning"' not in replace("by_sippy_job", sippy_key)
