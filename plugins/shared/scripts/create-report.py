#!/usr/bin/env python3
"""
Generate an HTML report from CI analysis JSON files.

Shared across components (MicroShift, LVMS, etc.) via symlinks in each
plugin's scripts/ directory.

Usage:
    create-report.py --component <component> [--workdir DIR] <release1,release2,...>
"""

import json
import math
import sys
import os
import re
import glob as glob_mod
from datetime import datetime, timezone
from pathlib import Path
from filter_images import tag_matches_release

sys.path.insert(0, str(Path(__file__).resolve().parent))
from flake_hunter.doctor_report import load_presubmit_flakes  # noqa: E402

_FLAKES_ASSETS = Path(__file__).resolve().parent / "flake_hunter"
_FLAKES_JS = (_FLAKES_ASSETS / "doctor_report.js").read_text(encoding="utf-8")
_FLAKES_CSS = (_FLAKES_ASSETS / "doctor_report.css").read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# Threshold for fuzzy matching issue titles to bug candidate signatures.
# Uses asymmetric formula: overlap / len(sig_tokens) — measures what fraction
# of the bug candidate's signature is covered by the issue title. This differs
# from the symmetric min-based formula in aggregate.py/search-bugs.py because
# issue titles are short summaries while signatures are detailed.
MATCH_THRESHOLD = 0.50

STOP_WORDS = frozenset({
    "the", "a", "an", "in", "on", "at", "to", "for", "of", "with", "by",
    "is", "was", "are", "were", "be", "been", "and", "or", "not", "no",
    "but", "from", "that", "this", "all", "has", "have", "had", "do",
    "does", "did", "will", "would", "could", "should", "may", "might",
})

COMPONENT_TITLES = {
    "microshift": "MicroShift",
    "lvm-operator": "LVMS",
}

JIRA_BASE = "https://issues.redhat.com"

# Per-component settings for the "Create Bug in JIRA" button shown next to
# every issue for quick manual bug filing. Fields mirror what the component's
# bug search would use (search-bugs.py --pipeline), so manually filed bugs stay
# trackable by the existing tooling (Bugs tab query, close-stale-bugs). Components
# without an entry get no button.
COMPONENT_JIRA_CREATE = {
    "microshift": {
        "pid": "10417",
        "issuetype": "10016",
        "component": "83330",
        "labels": "microshift-ci-ai-generated",
        "summary_prefix": "MicroShift CI: ",
        "reporter": "712020:dc2a5866-d3bd-4f61-a413-4daef5b032b7",
    },
    "lvm-operator": {
        "pid": "10325",
        "issuetype": "10016",
        "component": "14941",
        "labels": "lvms-ci-ai-generated",
        "summary_prefix": "LVMS CI: ",
    },
}


_GRADE_ORDER = {"A": 0, "B": 1, "C": 2, "D": 3, "F": 4}
_GRADE_CSS = {"A": "grade-a", "B": "grade-b", "C": "grade-c", "D": "grade-d", "F": "grade-f"}

CSS = """\
        :root {
            color-scheme: light;
            --page: #f5f5f5; --surface: #fff; --subtle: #f8f9fa;
            --text: #333; --heading: #1a1a2e; --muted: #6c757d;
            --border: #dee2e6; --divider: #eee; --link: #0366d6;
            --accent: #e94560; --success: #218838; --error: #b42318;
            --info-bg: #f0f4ff; --warning-bg: #fff3cd; --warning-text: #856404;
        }
        :root[data-theme="dark"] {
            color-scheme: dark;
            --page: #141820; --surface: #202630; --subtle: #2a323e;
            --text: #e3e7ed; --heading: #f0f3f8; --muted: #aab4c2;
            --border: #4b5666; --divider: #384250; --link: #83baff;
            --accent: #ff8198; --success: #75d99b; --error: #ff9994;
            --info-bg: #23344b; --warning-bg: #40351f; --warning-text: #f5d482;
        }
        body { font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; margin: 0; padding: 20px; background: var(--page); color: var(--text); }
        .container { max-width: 1200px; margin: 0 auto; transition: max-width 0.2s; }
        .container.wide { max-width: 1800px; }
        h1 { color: var(--heading); border-bottom: 3px solid var(--accent); padding-bottom: 8px; font-size: 1.4em; margin: 10px 0; }
        h2 { font-size: 1.15em; margin: 0; }
        h3 { font-size: 1.05em; margin: 0 0 8px 0; }
        .release-section h3 { margin: 18px 0 4px 0; }
        .release-section { background: var(--surface); border-radius: 8px; padding: 15px; margin: 15px 0; box-shadow: 0 2px 4px rgba(0,0,0,0.1); }
        .release-header { display: flex; justify-content: space-between; align-items: center; }
        .release-header h2 { color: var(--heading); margin: 0; }
        .diagnostics-banner { background: var(--warning-bg); border: 1px solid #ffc107; border-radius: 8px; padding: 12px 16px; margin: 10px 0 15px 0; }
        .diagnostics-banner summary { font-weight: 600; color: var(--warning-text); cursor: pointer; font-size: 0.95em; }
        .diagnostics-banner pre { margin: 8px 0 0 0; white-space: pre-wrap; font-size: 0.85em; color: var(--warning-text); }
        .badge { padding: 4px 12px; border-radius: 12px; font-size: 0.85em; font-weight: 600; }
        .badge-ok { background: #d4edda; color: #155724; }
        .badge-issues { background: #fff3cd; color: #856404; }
        .badge-critical { background: #f8d7da; color: #721c24; }
        .badge-nodata { background: #e2e3e5; color: #383d41; }
        .root-cause { background: var(--warning-bg); color: var(--warning-text); border-left: 3px solid #ffc107; padding: 8px 12px; margin: 8px 0; font-size: 0.9em; }
        .status-pass { color: var(--success); }
        .status-fail { color: var(--error); }
        .overview-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 10px; margin: 15px 0; }
        .overview-card { background: var(--surface); border-radius: 8px; padding: 12px; text-align: center; box-shadow: 0 2px 4px rgba(0,0,0,0.1); }
        .overview-card .number { font-size: 1.6em; font-weight: 700; }
        .overview-card .label { color: var(--muted); font-size: 0.9em; }
        .job-date { font-weight: 400; color: var(--muted); font-size: 0.85em; }
        .issues-table { width: 100%; border-collapse: collapse; margin: 15px 0; }
        .issues-table th { text-align: left; padding: 8px 6px; border-bottom: 2px solid var(--border); font-size: 0.85em; color: var(--muted); text-transform: uppercase; }
        .issues-table td { padding: 5px 6px; vertical-align: middle; }
        .issues-table .col-link { width: 24px; text-align: center; }
        .issues-table .col-sev { width: 78px; }
        .issues-table .col-ftype { width: 58px; }
        .issues-table .col-title { cursor: pointer; user-select: none; }
        .issues-table .col-title::before { content: '\\25B6  '; font-size: 0.7em; color: var(--muted); }
        .issues-table .col-title.active::before { content: '\\25BC  '; }
        .issues-table .col-jobs { width: 70px; text-align: center; color: var(--muted); font-size: 0.85em; white-space: nowrap; }
        .issues-table .detail-row td { padding: 0 6px 12px 40px; }
        .issues-table .detail-row { display: none; }
        .issues-table .detail-row.show { display: table-row; }
        .issues-table tr.issue-row { border-top: 1px solid var(--divider); }
        .issues-table tr.issue-row:first-child { border-top: none; }
        .bug-links { margin: 8px 0; padding: 8px 12px; background: var(--info-bg); border-left: 3px solid var(--link); font-size: 0.9em; }
        .bug-links .bug-tag { display: inline-block; padding: 2px 8px; border-radius: 4px; font-size: 0.85em; font-weight: 600; margin: 2px 4px 2px 0; text-decoration: none; }
        .bug-tag-open { background: #fff3cd; color: #856404; border: 1px solid #ffc107; }
        .bug-tag-regression { background: #f8d7da; color: #721c24; border: 1px solid #f5c6cb; }
        .create-bug-btn { background: #198754; color: #fff; border: 1px solid #157347; }
        .decision-skip { background: #e2e3e5; color: #383d41; border: 1px solid #d6d8db; }
        .no-bugs { color: var(--muted); font-style: italic; font-size: 0.85em; }
        .toc { background: var(--surface); border-radius: 8px; padding: 15px; margin: 15px 0; box-shadow: 0 2px 4px rgba(0,0,0,0.1); overflow-x: auto; }
        .toc a { color: var(--link); text-decoration: none; }
        .toc a:hover { text-decoration: underline; }
        .toc-header { display: flex; justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap; }
        .toc-header h3 { margin: 0; }
        .filter-toggle { cursor: pointer; user-select: none; font-size: 0.9em; color: var(--muted); font-weight: 400; }
        .filter-toggle input[type="checkbox"] { margin-right: 5px; vertical-align: middle; }
        .hidden-job-count { margin-left: 6px; font-size: 0.9em; color: var(--muted); }
        .recent-filter { display: inline-flex; align-items: center; flex-wrap: wrap; gap: 4px; }
        .recent-filter label { cursor: pointer; }
        .recent-filter input[type="number"] { width: 4.5em; padding: 2px 4px; border: 1px solid var(--border); border-radius: 4px; font-size: 1em; background: var(--surface); color: var(--text); cursor: text; }
        .recent-filter input[aria-invalid="true"] { border-color: var(--error); }
        .sr-only { position: absolute; width: 1px; height: 1px; padding: 0; margin: -1px; overflow: hidden; clip: rect(0, 0, 0, 0); white-space: nowrap; border: 0; }
        .timestamp { color: var(--muted); font-size: 0.9em; }
        a { color: var(--link); }
        .tab-bar { display: flex; gap: 0; margin: 20px 0 0 0; border-bottom: 2px solid var(--border); }
        .tab-btn { padding: 12px 24px; border: none; background: transparent; font-size: 1em; font-weight: 600;
            color: var(--muted); cursor: pointer; border-bottom: 3px solid transparent;
            margin-bottom: -2px; transition: color 0.2s, border-color 0.2s; }
        .tab-btn:hover { color: var(--text); }
        .tab-btn.active { color: var(--accent); border-bottom-color: var(--accent); }
        .tab-content { display: none; }
        .tab-content.active { display: block; }
        .breakdown { display: flex; gap: 15px; margin: 10px 0; flex-wrap: wrap; }
        .breakdown-item { font-size: 0.9em; color: var(--muted); }
        .breakdown-item strong { color: var(--text); }
        .severity-badge { display: inline-block; padding: 2px 8px; border-radius: 4px; font-size: 0.75em; font-weight: 700; text-transform: uppercase; }
        .severity-high { background: #f8d7da; color: #721c24; }
        .severity-medium { background: #fff3cd; color: #856404; }
        .severity-low { background: #d4edda; color: #155724; }
        .severity-critical { background: #721c24; color: #fff; }
        .ftype-badge { display: inline-block; padding: 2px 8px; border-radius: 4px; font-size: 0.75em; font-weight: 700; text-transform: uppercase; }
        .ftype-test { background: #cce5ff; color: #004085; }
        .ftype-build { background: #e2d5f1; color: #4a235a; }
        .ftype-infra { background: #fde2cc; color: #7d4e24; }
        .confidence-badge { display: inline-block; padding: 1px 7px; border-radius: 4px; font-size: 0.7em; font-weight: 700; text-transform: uppercase; margin-left: 6px; vertical-align: middle; }
        .confidence-high { background: #d4edda; color: #155724; }
        .confidence-medium { background: #fff3cd; color: #856404; }
        .confidence-low { background: #f8d7da; color: #721c24; }
        .causal-chain { margin: 6px 0; }
        .causal-chain ol { margin: 4px 0 4px 20px; padding: 0; }
        .causal-chain li { margin: 2px 0; font-size: 0.9em; }
        .causal-chain .evidence { color: var(--muted); font-family: monospace; font-size: 0.9em; }
        .causal-chain code { background: var(--subtle); padding: 1px 4px; border-radius: 3px; font-size: 0.85em; }
        .analysis-gaps { color: var(--muted); font-style: italic; font-size: 0.85em; margin: 4px 0; }
        .scenario-chip { display: inline-block; padding: 1px 8px; border-radius: 10px; font-size: 0.78em; background: var(--subtle); color: var(--text); margin: 0 3px 2px 0; font-family: monospace; }
        .graph-source { font-size: 0.8em; color: var(--muted); font-style: italic; margin-bottom: 4px; }
        .graph-toggle { cursor: pointer; text-decoration: none; font-size: 1em; margin-left: 4px; }
        .graph-toggle:hover { opacity: 0.7; }
        .perf-graphs { margin: 6px 0 6px 0; padding: 8px 12px; background: var(--subtle); border-left: 3px solid var(--muted); }
        .pcp-chart-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; margin-top: 6px; }
        .pcp-chart-card { background: var(--surface); border-radius: 8px; padding: 12px; box-shadow: 0 1px 3px rgba(0,0,0,0.1); }
        .pcp-chart-card h4 { font-size: 0.9em; color: var(--heading); margin: 0 0 6px 0; }
        .pcp-chart-card canvas { width: 100% !important; height: 240px !important; }
        .pcp-chart-card:fullscreen { display: flex; flex-direction: column; justify-content: center; padding: 32px; }
        .pcp-chart-card:fullscreen canvas { height: 70vh !important; }
        .pcp-fs-btn { background: none; border: 1px solid var(--border); border-radius: 4px; cursor: pointer; font-size: 1.1em; color: var(--muted); padding: 2px 6px; line-height: 1; }
        .pcp-fs-btn:hover { background: var(--subtle); color: var(--text); }
        .pcp-stats-row { display: flex; gap: 12px; flex-wrap: wrap; margin-top: 6px; font-size: 0.75em; color: var(--muted); }
        .pcp-stats-row .val { font-weight: 600; color: var(--text); }
        @media (max-width: 900px) { .pcp-chart-grid { grid-template-columns: 1fr; } }
        .anchor-link, .section-anchor { color: #adb5bd; text-decoration: none; cursor: pointer; }
        .anchor-link:hover, .section-anchor:hover { color: var(--link); }
        .anchor-link { font-size: 0.85em; }
        .section-anchor { font-size: 0.75em; margin-left: 8px; vertical-align: middle; }
        .copy-toast { position: fixed; bottom: 20px; left: 50%; transform: translateX(-50%); background: #333; color: #fff; padding: 8px 16px; border-radius: 6px; font-size: 0.85em; z-index: 1000; opacity: 0; transition: opacity 0.3s; pointer-events: none; }
        .copy-toast.show { opacity: 1; }
        .data-table { width: 100%; border-collapse: collapse; margin: 15px 0; }
        .data-table th { text-align: left; padding: 8px 6px; border-bottom: 2px solid var(--border); font-size: 0.85em; color: var(--muted); text-transform: uppercase; cursor: pointer; user-select: none; white-space: nowrap; }
        .data-table th:hover { color: var(--text); }
        .data-table th:after { content: ' \\25B2\\25BC'; font-size: 0.7em; opacity: 0.35; letter-spacing: -2px; }
        .data-table th.sort-asc:after { content: ' \\25B2'; font-size: 0.8em; opacity: 1; color: var(--link); letter-spacing: normal; }
        .data-table th.sort-desc:after { content: ' \\25BC'; font-size: 0.8em; opacity: 1; color: var(--link); letter-spacing: normal; }
        .data-table td { padding: 6px; border-bottom: 1px solid var(--divider); font-size: 0.9em; vertical-align: middle; }
        .data-table tr:hover { background: var(--subtle); }
        /* Summary tables (Periodics, Pull Requests, Image Health) */
        .summary-table td.num { text-align: left; font-variant-numeric: tabular-nums; white-space: nowrap; }
        .summary-grades { display: flex; flex-wrap: wrap; gap: 4px 14px; }
        .summary-arch-grade { display: inline-flex; align-items: center; gap: 5px; white-space: nowrap; }
        .grade-matrix th { cursor: default; }
        .grade-matrix th:after { content: none; }
        .summary-zero { color: var(--muted); font-weight: 400; }
        .summary-na { color: var(--muted); }
        .summary-hot { color: var(--error); font-weight: 700; }
        .summary-error { color: var(--error); font-weight: 600; }
        .summary-note { color: var(--muted); font-size: 0.85em; }
        .rate-bar { display: inline-block; width: 64px; height: 8px; border-radius: 4px; background: var(--subtle); vertical-align: middle; overflow: hidden; }
        .rate-fill { display: block; height: 100%; border-radius: 4px; }
        .rate-good { background: var(--success); }
        .rate-warn { background: #ffc107; }
        .rate-bad { background: var(--error); }
        .link-badge { display: inline-block; padding: 2px 8px; border-radius: 4px; font-size: 0.75em; font-weight: 700; text-transform: uppercase; }
        .link-badge-unlinked { background: #fff3cd; color: #856404; }
        .grade-badge { display: inline-block; padding: 2px 10px; border-radius: 4px; font-size: 0.85em; font-weight: 700; min-width: 24px; text-align: center; }
        .grade-a { background: #d4edda; color: #155724; }
        .grade-b { background: #cce5ff; color: #004085; }
        .grade-c { background: #fff3cd; color: #856404; }
        .grade-d { background: #f8d7da; color: #721c24; }
        .grade-f { background: #721c24; color: #fff; }
        .grade-na { background: #e2e3e5; color: #383d41; }
        .index-image-info { background: var(--info-bg); border-left: 3px solid var(--link); padding: 8px 12px; margin: 8px 0; font-size: 0.9em; }
        .index-image-info code { background: var(--subtle); padding: 2px 4px; border-radius: 3px; font-size: 0.9em; }
        .section-toggle { margin: 12px 0; }
        .section-toggle summary { font-size: 1.05em; font-weight: 600; cursor: pointer; padding: 6px 0; user-select: none; list-style: none; }
        .section-toggle summary::before { content: '\\25B6  '; font-size: 0.8em; color: var(--muted); }
        .section-toggle[open] summary::before { content: '\\25BC  '; }
        .section-toggle summary::-webkit-details-marker { display: none; }
        .filter-bar { display: flex; align-items: center; gap: 12px; margin: 12px 0 0 0; }
        .filter-bar input[type="text"] { flex: 1; max-width: 360px; padding: 6px 12px; border: 1px solid var(--border); border-radius: 6px; font-size: 0.9em; outline: none; background: var(--surface); color: var(--text); }
        .filter-bar input[type="text"]:focus { border-color: var(--accent); box-shadow: 0 0 0 2px rgba(233,69,96,0.15); }
        .filter-bar .filter-count { font-size: 0.85em; color: var(--muted); white-space: nowrap; }
        .filter-error { color: var(--error); font-size: 0.85em; }
        .export-bar { display: inline-flex; gap: 6px; margin-left: auto; }
        .export-btn, .theme-btn { padding: 5px 12px; border: 1px solid var(--border); border-radius: 6px; background: var(--surface); font-size: 0.85em; cursor: pointer; color: var(--text); font-weight: 600; }
        .export-btn:hover, .theme-btn:hover { background: var(--subtle); border-color: var(--muted); }
        .theme-controls { display: flex; justify-content: flex-end; flex-wrap: wrap; gap: 6px; margin-bottom: 12px; }
        .theme-btn { display: inline-flex; align-items: center; justify-content: center; width: 36px; height: 34px; padding: 6px; }
        .theme-btn[aria-pressed="true"] { border-color: var(--accent); color: var(--accent); background: var(--subtle); }
        .theme-btn:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
        .release-section.side-by-side .section-panels { display: flex; gap: 20px; }
        .release-section.side-by-side .section-panels > .section-toggle { flex: 1; min-width: 0; }
        @media (max-width: 1200px) { .release-section.side-by-side .section-panels { flex-direction: column; } }"""

# Applied in the head before the body paints, independently of report rendering.
THEME_JS = """\
(function() {
    var key = 'ci-doctor-theme';
    var mode = 'system';
    var system = window.matchMedia('(prefers-color-scheme: dark)');
    try {
        var saved = localStorage.getItem(key);
        if (['light', 'dark', 'system'].indexOf(saved) !== -1) mode = saved;
    } catch (e) { /* Storage may be unavailable for downloaded reports. */ }
    function apply() {
        document.documentElement.dataset.theme = mode === 'system' ? (system.matches ? 'dark' : 'light') : mode;
        document.querySelectorAll('.theme-btn').forEach(function(button) {
            button.setAttribute('aria-pressed', String(button.dataset.theme === mode));
        });
        if (typeof Chart !== 'undefined') {
            Object.values(Chart.instances).forEach(window.themeReportChart);
        }
    }
    window.themeReportChart = function(chart) {
        var style = getComputedStyle(document.documentElement);
        var text = style.getPropertyValue('--muted').trim();
        var border = style.getPropertyValue('--divider').trim();
        chart.options.plugins.legend.labels.color = text;
        Object.values(chart.options.scales).forEach(function(axis) {
            axis.ticks.color = text;
            axis.title.color = text;
            axis.grid.color = border;
            axis.border.color = border;
        });
        chart.data.datasets.forEach(function(dataset) {
            if (dataset.label === 'Total') dataset.borderColor = style.getPropertyValue('--text').trim();
        });
        chart.update('none');
    };
    apply();
    system.addEventListener('change', function() { if (mode === 'system') apply(); });
    document.addEventListener('DOMContentLoaded', function() {
        document.querySelectorAll('.theme-btn').forEach(function(button) {
            button.addEventListener('click', function() {
                mode = button.dataset.theme;
                try { localStorage.setItem(key, mode); } catch (e) { /* Keep the selection for this page. */ }
                apply();
            });
        });
        apply();
    });
})();
"""

# ---------------------------------------------------------------------------
# Client-side JS renderer — builds all DOM from window.REPORT_DATA
# ---------------------------------------------------------------------------

JS = """\
(function() {
try {
var D = window.REPORT_DATA;
if (!D) throw new Error('Report data unavailable');
var JIRA_BASE = 'https://issues.redhat.com';
var _gc = 0;

// === DOM helpers ===
function h(tag, cls, children) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (children == null) return e;
    if (typeof children === 'string') { e.textContent = children; return e; }
    if (children.nodeType) { e.appendChild(children); return e; }
    if (Array.isArray(children)) children.forEach(function(c) {
        if (c == null) return;
        e.appendChild(typeof c === 'string' ? document.createTextNode(c) : c);
    });
    return e;
}
function setAttr(el, obj) { for (var k in obj) if (obj[k] != null) el.setAttribute(k, obj[k]); return el; }
function makeLink(href, text, cls, target) {
    var a = h('a', cls || '', text);
    a.href = href;
    if (target) a.target = target;
    return a;
}
function anchorLink(id) {
    var a = makeLink('#' + id, '\\u{1F517}', 'anchor-link');
    a.title = 'Copy link';
    return a;
}
function sectionAnchor(id) {
    var a = makeLink('#' + id, '\\u{1F517}', 'section-anchor');
    a.title = 'Copy link to this section';
    return a;
}

// === Formatters ===
function finishedISO(v) {
    var timestamp;
    if (typeof v === 'number') timestamp = v * 1000;
    else if (typeof v === 'string') {
        var value = v.trim();
        if (/^[+-]?\\d+(?:\\.\\d+)?$/.test(value)) timestamp = Number(value) * 1000;
        else if (/^\\d{4}-\\d{2}-\\d{2}T(?:[01]\\d|2[0-3]):[0-5]\\d:[0-5]\\d(?:\\.\\d+)?(?:Z|[+-](?:[01]\\d|2[0-3]):[0-5]\\d)$/.test(value)) {
            var calendar = new Date(value.substring(0, 10) + 'T00:00:00Z');
            if (!Number.isFinite(calendar.getTime()) || calendar.toISOString().substring(0, 10) !== value.substring(0, 10)) return '';
            timestamp = Date.parse(value);
        }
    }
    if (!Number.isFinite(timestamp)) return '';
    var date = new Date(timestamp);
    return Number.isFinite(date.getTime()) ? date.toISOString() : '';
}
function fmtEpoch(v) {
    return finishedISO(v).replace('T', ' ').substring(0, 16);
}
var DURATION_UNIT_SECONDS = {h: 3600, m: 60, s: 1, ms: 1e-3, us: 1e-6, '\\u00b5s': 1e-6, '\\u03bcs': 1e-6, ns: 1e-9};
function durationSeconds(v) {
    if (typeof v === 'number') return v;
    if (typeof v !== 'string') return NaN;
    var value = v.trim();
    if (/^\\d+(?:\\.\\d+)?$/.test(value)) return Number(value);
    var seconds = 0;
    var rest = value.replace(/(\\d+(?:\\.\\d+)?)(h|ms|m|us|\\u00b5s|\\u03bcs|ns|s)/g, function(match, amount, unit) {
        seconds += Number(amount) * DURATION_UNIT_SECONDS[unit];
        return '';
    });
    return value && !rest ? seconds : NaN;
}
// Seconds for a duration the table can show, or null when it shows a dash.
function knownDurationSeconds(v) {
    var seconds = durationSeconds(v);
    return seconds >= 0 && Number.isSafeInteger(Math.floor(seconds)) ? seconds : null;
}
function fmtDuration(v) {
    var seconds = knownDurationSeconds(v);
    if (seconds === null) return '\\u2014';
    var s = Math.floor(seconds);
    if (s >= 3600) return Math.floor(s/3600) + 'h ' + Math.floor((s%3600)/60) + 'm';
    return Math.floor(s/60) + 'm ' + (s%60) + 's';
}
function showJobPassRate(el, jobs) {
    var total = jobs.length, passed = jobs.filter(function(j){return j.status==='success';}).length;
    var rate = total ? Math.round(passed/total*100) : null;
    el.textContent = passed + '/' + total + ' passed' + (rate === null ? '' : ' (' + rate + '%)');
    el.className = 'jobs-pass-rate' + (rate === null ? '' : rate >= 90 ? ' status-pass' : (rate < 70 ? ' status-fail' : ''));
}
function badgeClass(total, hasCritical) {
    if (total === 0) return 'badge-ok';
    if (total >= 5 || hasCritical) return 'badge-critical';
    return 'badge-issues';
}

// === Shared helpers (used by filter + export) ===
var appliedFilter = {query: '', matches: null};
var pendingRegex = null;
var rejectedRegex = null;
function issueSearchFields(iss) {
    var fields = [iss.title || '', iss.root_cause || ''];
    (iss.causal_chain || []).forEach(function(link) {
        if (link) fields.push(link.cause || '', link.evidence || '', link.quote || '');
    });
    return fields.map(String);
}
function matchSearch(text, query) {
    if (!query) return true;
    return appliedFilter.matches.has(text);
}
function matchIssueText(iss, q) {
    var fields = issueSearchFields(iss);
    return fields.some(function(field) { return matchSearch(field, q); });
}
function matchIssue(iss, q, recent) {
    return matchIssueText(iss, q) || (iss.affected_jobs || []).some(function(job) {
        return recentAffectedJob(job, recent) && matchSearch(job.name || '', q);
    });
}
// === Last N hours window ===
// The window ends at the report's embedded UTC generation instant, never the viewer's clock,
// and includes both ends. While it is active, times that are missing, malformed or after
// generation are outside it.
var DEFAULT_RECENT_HOURS = 24;
var recentHours = DEFAULT_RECENT_HOURS;
function eventTime(value) {
    var iso = finishedISO(value);
    return iso ? Date.parse(iso) : NaN;
}
function reportGeneratedTime() {
    var value = D.generated_at;
    return typeof value === 'string' && /^\\d{4}-\\d{2}-\\d{2}T\\d{2}:\\d{2}:\\d{2}Z$/.test(value) ? eventTime(value) : NaN;
}
function parseRecentHours(value) {
    var text = String(value == null ? '' : value).trim();
    var hours = /^\\d+$/.test(text) ? Number(text) : NaN;
    return Number.isSafeInteger(hours) && hours >= 1 ? hours : null;
}
function recentHoursText(hours) {
    return hours + (hours === 1 ? ' hour' : ' hours');
}
// Reads the hours box. An invalid count is reported and the last valid count stays in
// effect, so an edit in progress never hides every row. The checkbox is named after the
// count in effect.
function syncRecentHours(toggle, input) {
    var hours = parseRecentHours(input.value);
    if (hours !== null) recentHours = hours;
    input.setAttribute('aria-invalid', hours === null ? 'true' : 'false');
    toggle.setAttribute('aria-label', 'Last ' + recentHoursText(recentHours));
    var error = document.getElementById('filter-recent-error');
    if (error) error.textContent = hours === null ?
        'Enter a whole number of hours (1 or more). Using ' + recentHoursText(recentHours) + '.' : '';
    var unit = document.getElementById('filter-recent-unit');
    if (unit && hours !== null) unit.textContent = hours === 1 ? 'hour' : 'hours';
}
// The active Last N hours window, or null when the filter is off or the report has no
// generation instant. Status rows are read each time because the report data is not cached.
function recentWindow() {
    var toggle = document.getElementById('filter-recent');
    var input = document.getElementById('filter-recent-hours');
    if (!toggle || !input) return null;
    syncRecentHours(toggle, input);
    var end = reportGeneratedTime();
    if (!toggle.checked || !Number.isFinite(end)) return null;
    var runTimes = new Map();
    Object.keys(D.status_data || {}).forEach(function(version) {
        var jobs = D.status_data[version];
        if (!Array.isArray(jobs)) return;
        jobs.forEach(function(job) {
            var time = job && job.url ? eventTime(job.finished) : NaN;
            if (Number.isFinite(time) && !runTimes.has(job.url)) runTimes.set(job.url, time);
        });
    });
    return {start: end - recentHours * 3600000, end: end, runTimes: runTimes};
}
function inRecentWindow(time, recent) {
    return !recent || (Number.isFinite(time) && time >= recent.start && time <= recent.end);
}
// A failure association records only the day its run finished; the run's Prow status entry
// (matched by run URL) has the finish time. Without one, the association's own value is used
// when it is a full timestamp.
function recentAffectedJob(job, recent) {
    if (!recent) return true;
    var time = job.url && recent.runTimes.has(job.url) ? recent.runTimes.get(job.url) : eventTime(job.date);
    return inRecentWindow(time, recent);
}
function relatedIssues(job, issues) {
    return issues.filter(function(issue) {
        return (issue.affected_jobs || []).some(function(affected) {
            return job.url || affected.url ? job.url === affected.url : job.job === affected.name;
        });
    });
}
function failureGroupCounts(issues, recent) {
    var runs = new Set();
    var counts = {groups: issues.length, runs: 0, unidentified: 0, build: 0, test: 0, infrastructure: 0, hasCritical: false};
    issues.forEach(function(issue) {
        var type = issue.failure_type;
        counts[type === 'build' || type === 'infrastructure' ? type : 'test']++;
        if ((issue.severity || '').toUpperCase() === 'CRITICAL') counts.hasCritical = true;
        (issue.affected_jobs || []).forEach(function(job) {
            if (!recentAffectedJob(job, recent)) return;
            if (job.url) runs.add(job.url);
            else counts.unidentified++;
        });
    });
    counts.runs = runs.size;
    return counts;
}
function failureGroupSummary(counts) {
    var groups = counts.groups + (counts.groups === 1 ? ' failure' : ' failures');
    var runs = counts.runs + (counts.unidentified ? ' identified' : '') +
        (counts.runs === 1 ? ' job' : ' jobs');
    return groups + ' in ' + runs + (counts.unidentified ?
        ' (+' + counts.unidentified + ' associations without run URLs)' : '');
}
// === Summary table cells (Periodics and Pull Requests tabs) ===
// Job execution status (Passed, Pass rate, Running) and failure analysis
// (Failures, Affected jobs, Build/Test/Infra) are separate metrics: a job can
// fail without an analyzed failure group and vice versa. Unavailable metrics
// show an em dash with a title explaining why, never a misleading zero.
var SUMMARY_NA = '\\u2014';
var SUMMARY_JOB_COLS = ['passed', 'rate', 'running'];
var SUMMARY_ANALYSIS_COLS = ['failures', 'jobs', 'build', 'test', 'infra'];
function setSummaryCell(row, key, value, title) {
    var td = row.querySelector('.sum-' + key);
    td.className = 'num sum-' + key;
    if (value == null) {
        td.textContent = SUMMARY_NA;
        td.classList.add('summary-na');
        td.removeAttribute('data-sort-value');
        td.setAttribute('title', title);
    } else {
        td.textContent = String(value);
        td.setAttribute('data-sort-value', value);
        td.removeAttribute('title');
        if (!value) td.classList.add('summary-zero');
        else if (key === 'failures') td.classList.add('summary-hot');
    }
    return td;
}
function setSummaryJobCells(row, stats) {
    // Partial PR records may have a total but no passed or pending count.
    function count(key) {
        return stats && Number.isInteger(stats.total) && stats.total > 0 &&
            Number.isInteger(stats[key]) && stats[key] >= 0 && stats[key] <= stats.total ? stats[key] : null;
    }
    var passed = count('passed');
    var rate = passed === null ? null : Math.round(passed / stats.total * 100);
    var passedTd = setSummaryCell(row, 'passed', passed, 'no job data');
    var rateTd = setSummaryCell(row, 'rate', rate, 'no job data');
    setSummaryCell(row, 'running', count('pending'), 'no job data');
    if (passed === null) return;
    passedTd.textContent = passed + '/' + stats.total;
    var color = rate >= 90 ? 'rate-good' : (rate < 70 ? 'rate-bad' : 'rate-warn');
    var fill = h('span', 'rate-fill ' + color);
    fill.style.width = rate + '%';
    rateTd.textContent = '';
    rateTd.appendChild(h('span', 'rate-bar', fill));
    rateTd.appendChild(document.createTextNode(rate + '%'));
    rateTd.setAttribute('title', passedTd.textContent + ' passed');
}
function setSummaryAnalysisCells(row, counts) {
    var values = counts && {failures: counts.groups, jobs: counts.runs,
        build: counts.build, test: counts.test, infra: counts.infrastructure};
    SUMMARY_ANALYSIS_COLS.forEach(function(key) {
        setSummaryCell(row, key, values && values[key], 'failure analysis unavailable');
    });
    if (counts && counts.unidentified) {
        var note = h('span', 'summary-note', ' +' + counts.unidentified);
        note.title = counts.unidentified + ' association' + (counts.unidentified === 1 ? '' : 's') + ' without run URLs';
        row.querySelector('.sum-jobs').appendChild(note);
    }
}
function confirmedPRZeroStatus(status) {
    return status && ['passed', 'failed', 'pending', 'total'].every(function(field) {
        return Number.isInteger(status[field]) && status[field] >= 0;
    }) && status.failed === 0 && status.pending === 0 && status.passed === status.total;
}
function periodicTocStatus(version, query, recent) {
    var jobs = (D.status_data || {})[version];
    if (!Array.isArray(jobs)) return null;
    var issues = ((D.releases_data || {})[version] || {}).issues || [];
    jobs = jobs.filter(function(job) {
        return inRecentWindow(eventTime(job.finished), recent) &&
            (matchSearch(job.job || '', query) ||
            relatedIssues(job, issues).some(function(issue) { return matchIssueText(issue, query); }));
    });
    return {total: jobs.length, passed: jobs.filter(function(job) { return job.status === 'success'; }).length,
        pending: jobs.filter(function(job) { return ['pending', 'running', 'triggered'].indexOf(job.status) !== -1; }).length};
}
function issueToRow(iss, source, release) {
    var dates = (iss.affected_jobs||[]).map(function(j){return j.date||'';}).filter(Boolean).sort();
    return {
        source: source, release: release, issue_number: iss.number,
        title: iss.title||'', severity: iss.severity||'', failure_type: iss.failure_type||'',
        root_cause: iss.root_cause||'', confidence: iss.confidence||'',
        affected_job_count: iss.job_count||0,
        first_seen: dates.length ? dates[0] : '', last_seen: dates.length ? dates[dates.length-1] : '',
        bug_match_count: (iss.bug_match && iss.bug_match.duplicates) ? iss.bug_match.duplicates.length : 0
    };
}

// === JIRA bug URL builder ===
function jiraEscape(text) {
    return (text || '').replace(/[\\\\{}\\[\\]|*^~_]/g, '\\\\$&');
}
function createBugUrl(issue, sourceLabel) {
    var cfg = D.jira_cfg;
    if (!cfg) return null;
    var summary = ((cfg.summary_prefix || '') + (issue.title || '')).substring(0, 100);
    var rc = jiraEscape(issue.root_cause || '');
    var ns = jiraEscape(issue.next_steps || '');
    var sev = issue.severity || 'UNKNOWN';
    var ft = issue.failure_type || 'test';
    var conf = issue.confidence || '';
    var scenarios = issue.scenarios || [];
    var chain = issue.causal_chain || [];
    var jobs = (issue.affected_jobs || []).slice(0, 5);
    var lines = ['h2. Description of problem', '', 'CI job failures detected: ' + sourceLabel, '', rc || '', '',
        'h2. How reproducible', '', 'N/A', '', 'h2. Steps to Reproduce', '',
        '# Run the CI job(s) listed below', '# Observe failure in step: ' + ft, '',
        'h2. Expected results', '', 'CI job should pass successfully.', '',
        'h2. Additional info', '', '*Error Severity:* ' + sev];
    if (conf) lines.push('*Analysis confidence:* ' + conf);
    if (scenarios.length) lines.push('*Affected scenarios:* ' + scenarios.join(', '));
    lines.push('*Number of affected jobs:* ' + (issue.job_count || jobs.length));
    if (jobs.length) {
        var dates = jobs.map(function(j) { return j.date || ''; }).filter(Boolean).sort();
        if (dates.length) lines.push('*Last observed:* ' + dates[dates.length - 1]);
    }
    if (chain.length) {
        lines.push(''); lines.push('*Root cause chain:*');
        chain.forEach(function(link) { if (link && link.cause) lines.push('# ' + jiraEscape(link.cause)); });
    }
    if (ns) { lines.push(''); lines.push('*Remediation:* ' + ns); }
    if (jobs.length) {
        lines.push(''); lines.push('*Affected Jobs:*');
        jobs.forEach(function(j) {
            var n = j.name || 'unknown';
            lines.push(j.url ? '- [' + n + '|' + j.url + ']' : '- ' + n);
        });
    }
    lines.push(''); lines.push('Prefilled by the CI Doctor report.');
    var params = {pid: cfg.pid, issuetype: cfg.issuetype, components: cfg.component,
        labels: cfg.labels, reporter: cfg.reporter || '', summary: summary, description: lines.join('\\n')};
    var qs = Object.keys(params).filter(function(k) { return params[k]; }).map(function(k) {
        return encodeURIComponent(k) + '=' + encodeURIComponent(params[k]);
    }).join('&');
    var url = JIRA_BASE + '/secure/CreateIssueDetails!init.jspa?' + qs;
    if (url.length > 3800 && params.description) {
        var over = url.length - 3800;
        var desc = params.description;
        var suffix = '\\n\\n(truncated \\u2014 open the bug to add more detail)';
        params.description = desc.substring(0, Math.max(0, desc.length - over - suffix.length)) + suffix;
        qs = Object.keys(params).filter(function(k) { return params[k]; }).map(function(k) {
            return encodeURIComponent(k) + '=' + encodeURIComponent(params[k]);
        }).join('&');
        url = JIRA_BASE + '/secure/CreateIssueDetails!init.jspa?' + qs;
    }
    return url;
}

// === Bug links rendering ===
// Categorization decision (loaded from bug-results-*.json): rendered as a
// badge for linked/skip candidates, next to the Create Bug button when the
// component has one; the decision never hides the button.
function renderDecision(decision) {
    if (decision.action === 'linked' && decision.jira_key) {
        var a = makeLink(JIRA_BASE + '/browse/' + decision.jira_key,
            'Linked \\u2192 ' + decision.jira_key, 'bug-tag bug-tag-open', '_blank');
        a.title = decision.reason || '';
        return a;
    }
    if (decision.action === 'skip') {
        var label = decision.skip_category === 'infrastructure'
            ? 'Skipped \\u2014 infrastructure failure'
            : 'Skipped \\u2014 stale regression';
        var badge = h('span', 'bug-tag decision-skip', label);
        badge.title = decision.reason || '';
        return badge;
    }
    return null;
}
function renderBugLinks(parent, bugMatch, issue, sourceLabel) {
    var div = h('div', 'bug-links');
    var decision = bugMatch && bugMatch.decision;
    // Manual filing is offered for every failure of a component with a Jira
    // create configuration, whatever the matches or decision: the operator
    // may still choose to file another bug. The decision only adds a badge.
    var url = createBugUrl(issue, sourceLabel);
    if (url) {
        var btn = makeLink(url, '+ Create Bug in JIRA', 'bug-tag create-bug-btn', '_blank');
        div.appendChild(btn);
    }
    var decisionBadge = decision ? renderDecision(decision) : null;
    if (decisionBadge) div.appendChild(decisionBadge);
    var hasDups = bugMatch && bugMatch.duplicates && bugMatch.duplicates.length;
    var hasRegs = bugMatch && bugMatch.regressions && bugMatch.regressions.length;
    if (!hasDups && !hasRegs) {
        if (url || decisionBadge) div.appendChild(document.createElement('br'));
        var nb = h('span', 'no-bugs', 'No tracked bugs');
        div.appendChild(nb);
        parent.appendChild(div); return;
    }
    if (url || decisionBadge) div.appendChild(document.createElement('br'));
    if (hasDups) {
        div.appendChild(h('strong', '', 'Bugs:')); div.appendChild(document.createElement('br'));
        bugMatch.duplicates.forEach(function(d) {
            var a = makeLink(JIRA_BASE + '/browse/' + d.key, d.key, 'bug-tag bug-tag-open', '_blank');
            div.appendChild(a);
            var info = ' ' + (d.summary || '') + ' (' + (d.status || '');
            if (d.assignee) info += ', ' + d.assignee;
            info += ')';
            var sp = h('span', 'job-date', info); div.appendChild(sp);
            div.appendChild(document.createElement('br'));
        });
    }
    if (hasRegs) {
        // Closed bugs sharing the failure context; whether their fixes were
        // in the tested code is unknown, so they are not called regressions.
        div.appendChild(h('strong', '', 'Possibly related closed bugs (fix inclusion unverified):'));
        div.appendChild(document.createElement('br'));
        bugMatch.regressions.forEach(function(r) {
            var a = makeLink(JIRA_BASE + '/browse/' + r.key, r.key + ' \\u27F2', 'bug-tag bug-tag-regression', '_blank');
            div.appendChild(a);
            var info = ' ' + (r.summary || '') + ' (' + (r.status || '');
            if (r.assignee) info += ', ' + r.assignee;
            info += ')';
            var terms = (r.match_evidence && r.match_evidence.matched_terms) || [];
            info += terms.length ? ' \\u2014 matched: ' + terms.join(', ') : ' \\u2014 match evidence unavailable';
            div.appendChild(h('span', 'job-date', info));
            div.appendChild(document.createElement('br'));
        });
    }
    parent.appendChild(div);
}

// === Investigation rendering ===
function renderInvestigation(parent, issue) {
    var scenarios = issue.scenarios || [];
    if (scenarios.length) {
        var sd = h('div', 'scenarios');
        sd.appendChild(h('strong', '', 'Scenarios: '));
        scenarios.forEach(function(s) { sd.appendChild(h('span', 'scenario-chip', s)); });
        parent.appendChild(sd);
    }
    var chain = (issue.causal_chain || []).filter(function(l) { return l && l.cause; });
    if (chain.length) {
        var cd = h('div', 'causal-chain');
        cd.appendChild(h('strong', '', 'Causal chain:'));
        var ol = document.createElement('ol');
        chain.forEach(function(link) {
            var li = document.createElement('li');
            li.appendChild(document.createTextNode(link.cause));
            if (link.evidence) { li.appendChild(document.createTextNode(' \\u2014 ')); var ev = h('span', 'evidence', link.evidence); li.appendChild(ev); }
            if (link.quote) { li.appendChild(document.createTextNode(' ')); li.appendChild(h('code', '', link.quote)); }
            ol.appendChild(li);
        });
        cd.appendChild(ol); parent.appendChild(cd);
    }
    var gaps = (issue.analysis_gaps || []).filter(Boolean).map(function(gap) {
        if (typeof gap === 'string') return gap;
        if (!gap.gap) return '';
        var parts = [gap.reason, gap.detail].filter(Boolean);
        return gap.gap + (parts.length ? ' (' + parts.join('; ') + ')' : '');
    }).filter(Boolean);
    if (gaps.length) parent.appendChild(h('div', 'analysis-gaps', 'Evidence gaps: ' + gaps.join(', ')));
}

// === Affected jobs list with PCP charts ===
function renderAffectedJobs(parent, jobs) {
    if (!jobs || !jobs.length) return;
    parent.appendChild(h('p', '', h('strong', '', 'Affected Jobs:')));
    var ul = document.createElement('ul');
    jobs.forEach(function(job) {
        var li = document.createElement('li');
        var dateSpan = h('span', 'job-date', '[' + (job.date || '') + ']');
        li.setAttribute('data-date', (job.date || '').substring(0, 10));
        li.reportAffectedJob = job;
        li.appendChild(dateSpan); li.appendChild(document.createTextNode(' '));
        if (job.url) { li.appendChild(makeLink(job.url, job.name || '', '', '_blank')); }
        else { li.appendChild(document.createTextNode(job.name || '')); }
        // PCP chart toggle
        if (job.metrics && typeof pcpCharts !== 'undefined') {
            _gc++;
            var gid = 'gp' + _gc;
            var toggle = document.createElement('a');
            toggle.className = 'graph-toggle'; toggle.textContent = '\\u{1F4CA}';
            toggle.title = 'Host performance graphs'; toggle.href = 'javascript:void(0)';
            var panel = h('div', 'perf-graphs');
            panel.id = gid; panel.style.display = 'none';
            panel.appendChild(h('div', 'graph-source', 'Host metrics (PCP)'));
            var grid = h('div', 'pcp-chart-grid');
            panel.appendChild(grid);
            (function(pid, m, g) {
                toggle.addEventListener('click', function() {
                    var el = document.getElementById(pid);
                    if (!el) return;
                    var show = el.style.display === 'none';
                    el.style.display = show ? 'block' : 'none';
                    if (show && !el.dataset.rendered) {
                        el.dataset.rendered = '1';
                        pcpCharts.init({cardClass:'pcp-chart-card',headingTag:'h4',statsClass:'pcp-stats-row',onChart:window.themeReportChart});
                        if (m.cpu) pcpCharts.renderCpu(g, m.cpu);
                        if (m.mem) pcpCharts.renderMem(g, m.mem);
                        if (m.io) pcpCharts.renderIo(g, m.io);
                        if (m.disk) pcpCharts.renderDisk(g, m.disk);
                    }
                });
            })(gid, job.metrics, grid);
            li.appendChild(document.createTextNode(' ')); li.appendChild(toggle);
            li.appendChild(panel);
        }
        ul.appendChild(li);
    });
    parent.appendChild(ul);
}

// === Issue table rendering (shared by periodics + PRs) ===
function renderIssueTable(parent, issues, anchorPrefix, sourceLabel) {
    if (!issues || !issues.length) return;
    var table = h('table', 'issues-table');
    var thead = document.createElement('thead');
    var headerRow = document.createElement('tr');
    ['Severity', 'Type', 'Failure', 'Jobs', 'Link'].forEach(function(label) {
        headerRow.appendChild(setAttr(h('th', '', label), {scope: 'col'}));
    });
    thead.appendChild(headerRow); table.appendChild(thead);
    var tbody = document.createElement('tbody');
    issues.forEach(function(issue) {
        var jc = issue.job_count || 0;
        var sev = (issue.severity || 'UNKNOWN').toUpperCase();
        var sevCss = ({HIGH:1,MEDIUM:1,LOW:1,CRITICAL:1})[sev] ? 'severity-' + sev.toLowerCase() : '';
        var ftype = issue.failure_type || 'test';
        var ftypeLabel = ftype === 'infrastructure' ? 'INFRA' : ftype.toUpperCase();
        var ftypeCss = ftype === 'infrastructure' ? 'ftype-infra' : 'ftype-' + ftype;
        var jobDates = [];
        (issue.affected_jobs || []).forEach(function(j) { if (j.date) jobDates.push(j.date.substring(0, 10)); });
        jobDates = jobDates.filter(function(v, i, a) { return a.indexOf(v) === i; }).sort();
        var anchorId = anchorPrefix + '-' + issue.number;
        // Issue row
        var tr = h('tr', 'issue-row');
        tr.id = anchorId;
        tr.reportIssue = issue;
        if (jobDates.length) tr.setAttribute('data-dates', jobDates.join(' '));
        var tdSev = h('td', 'col-sev', h('span', 'severity-badge ' + sevCss, sev));
        var tdFtype = h('td', 'col-ftype', h('span', 'ftype-badge ' + ftypeCss, ftypeLabel));
        var tdTitle = h('td', 'col-title', issue.title || '');
        var tdJobs = h('td', 'col-jobs', jc + ' ' + (jc === 1 ? 'job' : 'jobs'));
        var tdLink = h('td', 'col-link', anchorLink(anchorId));
        tr.appendChild(tdSev); tr.appendChild(tdFtype); tr.appendChild(tdTitle);
        tr.appendChild(tdJobs); tr.appendChild(tdLink);
        tbody.appendChild(tr);
        // Expand/collapse
        tdTitle.addEventListener('click', function() {
            this.classList.toggle('active');
            var next = this.closest('tr').nextElementSibling;
            if (next && next.classList.contains('detail-row')) next.classList.toggle('show');
        });
        // Detail row
        var dtr = h('tr', 'detail-row');
        var dtd = document.createElement('td'); dtd.colSpan = 5;
        if (issue.root_cause) {
            var rc = h('div', 'root-cause');
            rc.appendChild(h('strong', '', 'Root Cause: '));
            var conf = (issue.confidence || '').toLowerCase();
            if (['high','medium','low'].indexOf(conf) !== -1) {
                var cb = h('span', 'confidence-badge confidence-' + conf, conf);
                cb.title = 'Root cause analysis confidence';
                rc.appendChild(cb); rc.appendChild(document.createTextNode(' '));
            }
            rc.appendChild(document.createTextNode(issue.root_cause));
            dtd.appendChild(rc);
        }
        renderInvestigation(dtd, issue);
        renderBugLinks(dtd, issue.bug_match, issue, sourceLabel);
        renderAffectedJobs(dtd, issue.affected_jobs);
        if (issue.next_steps) {
            var p = document.createElement('p');
            p.appendChild(h('em', '', 'Next Steps: ')); p.appendChild(document.createTextNode(issue.next_steps));
            dtd.appendChild(p);
        }
        dtr.appendChild(dtd); tbody.appendChild(dtr);
    });
    table.appendChild(tbody);
    parent.appendChild(table);
}

// === Index image info (LVMS-specific) ===
function renderIndexImage(parent, info) {
    if (!info) return;
    var div = h('div', 'index-image-info');
    if (info.image) { div.appendChild(h('strong', '', 'Catalog Index Image: ')); div.appendChild(h('code', '', info.image)); div.appendChild(document.createElement('br')); }
    if (info.digest) { div.appendChild(h('strong', '', 'Digest: ')); div.appendChild(h('code', '', info.digest)); div.appendChild(document.createElement('br')); }
    if (info.built) { div.appendChild(h('strong', '', 'Built: ')); div.appendChild(document.createTextNode(info.built)); div.appendChild(document.createElement('br')); }
    if (info.commit) {
        var short = info.commit.length >= 12 ? info.commit.substring(0, 12) : info.commit;
        div.appendChild(h('strong', '', 'Source Commit: '));
        div.appendChild(makeLink('https://github.com/openshift/lvm-operator/commit/' + info.commit, short, '', '_blank'));
    }
    if (info.error) {
        div.appendChild(document.createElement('br'));
        var em = h('em', '', 'Inspect failed: ' + info.error);
        em.style.color = 'var(--warning-text)'; div.appendChild(em);
    }
    parent.appendChild(div);
}

// === Build job-issue map for cross-referencing status table → issues ===
function buildJobIssueMap() {
    var result = {};
    var rd = D.releases_data || {};
    for (var ver in rd) {
        if (!rd[ver] || !rd[ver].issues) continue;
        rd[ver].issues.forEach(function(issue) {
            var anchor = 'release-' + ver + '-' + issue.number;
            (issue.affected_jobs || []).forEach(function(j) {
                if (j.name) {
                    if (!result[j.name]) result[j.name] = [];
                    result[j.name].push({anchor: anchor, title: issue.title || ''});
                }
            });
        });
    }
    return result;
}

// === Diagnostics banner ===
function renderDiagnostics(parent) {
    var text = D.diagnostics_text;
    if (!text || !text.trim()) return;
    var details = document.createElement('details');
    details.className = 'diagnostics-banner';
    var summary = document.createElement('summary');
    summary.textContent = 'Pipeline Diagnostics';
    details.appendChild(summary);
    var pre = document.createElement('pre');
    pre.textContent = text.trim();
    details.appendChild(pre);
    parent.appendChild(details);
}

// === Overview cards ===
function renderOverview(parent) {
    var rd = D.releases_data || {};
    var sd = D.status_data || {};
    var versions = Object.keys(rd);
    versions.forEach(function(ver) {
        var rdata = rd[ver]; var status = sd[ver];
        var card = h('div', 'overview-card');
        var numDiv = h('div', 'number');
        var sub = '';
        if (rdata && rdata.collection_error) { numDiv.textContent = '!'; numDiv.className = 'number status-fail'; }
        else if (rdata) {
            var counts = failureGroupCounts(rdata.issues || []);
            var failed = counts.groups;
            numDiv.setAttribute('data-release', ver);
            numDiv.className = 'number ' + (failed > 0 ? 'status-fail' : 'status-pass');
            numDiv.classList.add('overview-count');
            numDiv.textContent = String(counts.groups);
            if (status) {
                var total = status.length, passed = status.filter(function(j){return j.status==='success';}).length;
                var rate = total > 0 ? Math.round(passed/total*100) : 0;
                sub = rate + '% pass rate';
            }
        } else { numDiv.textContent = '?'; }
        card.appendChild(numDiv);
        card.appendChild(h('div', 'label', 'Release ' + ver));
        if (rdata && !rdata.collection_error) {
            var groupInfo = h('div', 'overview-summary', failureGroupSummary(counts));
            groupInfo.setAttribute('data-release', ver);
            card.appendChild(groupInfo);
        }
        if (sub) { var sd2 = document.createElement('div'); sd2.style.cssText = 'font-size:0.8em;color:var(--muted)'; sd2.textContent = sub; card.appendChild(sd2); }
        parent.appendChild(card);
    });
    // PR overview card
    var prCard = h('div', 'overview-card');
    var prNum = h('div', 'number');
    if (D.pr_error) { prNum.textContent = '!'; prNum.className = 'number status-fail'; }
    else if (D.pr_status) {
        var f = D.pr_status.reduce(function(a,p){return a+(p.failed||0);},0);
        prNum.textContent = String(f); prNum.className = 'number ' + (f > 0 ? 'status-fail' : 'status-pass');
    } else if (D.pr_data) {
        var f2 = D.pr_data.total_failed || 0;
        prNum.textContent = String(f2); prNum.className = 'number ' + (f2 > 0 ? 'status-fail' : 'status-pass');
    } else { prNum.textContent = '0'; prNum.className = 'number status-pass'; }
    prCard.appendChild(prNum); prCard.appendChild(h('div', 'label', 'Pull Requests'));
    parent.appendChild(prCard);
}

// === Last N hours control ===
function renderRecentFilter() {
    var generated = reportGeneratedTime();
    var available = Number.isFinite(generated);
    var tip = available ? 'Shows periodic jobs and failures whose runs finished within the chosen number of hours up to when this report was generated (' +
        new Date(generated).toISOString().replace('T', ' ').substring(0, 19) + ' UTC). Counts back from report generation, not from when you view the report.' :
        'Unavailable: this report does not record when it was generated.';
    var group = setAttr(h('span', 'filter-toggle recent-filter'), {title: tip});
    var toggle = document.createElement('input');
    toggle.type = 'checkbox'; toggle.id = 'filter-recent'; toggle.disabled = !available;
    setAttr(toggle, {'aria-label': 'Last ' + recentHoursText(DEFAULT_RECENT_HOURS),
        'aria-describedby': 'filter-recent-help', title: tip});
    var label = setAttr(h('label', '', 'Last'), {'for': 'filter-recent'});
    label.id = 'filter-recent-label';
    var hours = document.createElement('input');
    hours.type = 'number'; hours.id = 'filter-recent-hours'; hours.value = String(DEFAULT_RECENT_HOURS); hours.disabled = !available;
    setAttr(hours, {min: 1, step: 1, inputmode: 'numeric', 'aria-label': 'Hours to look back from report generation',
        'aria-describedby': 'filter-recent-help filter-recent-error', 'aria-invalid': 'false', title: tip});
    var unit = h('span', '', 'hours');
    unit.id = 'filter-recent-unit';
    var help = h('span', 'sr-only', tip);
    help.id = 'filter-recent-help';
    var error = setAttr(h('span', 'filter-error'), {'aria-live': 'polite'});
    error.id = 'filter-recent-error';
    [toggle, label, hours, unit, help, error].forEach(function(el) { group.appendChild(el); });
    return {group: group, toggle: toggle, hours: hours};
}

// === Summary tables (Periodics and Pull Requests tabs) ===
// Shared metric table: job execution status (Passed, Pass rate, Running) plus
// failure analysis (Failures, Affected jobs, Build/Test/Infra). Rows keep the
// report's order until a column is sorted (data-default-sort="keep").
function buildSummaryTable(nameLabel) {
    var table = h('table', 'data-table summary-table');
    table.setAttribute('data-default-sort', 'keep');
    var thead = document.createElement('thead');
    var tr = document.createElement('tr');
    var nameTh = setAttr(h('th', '', nameLabel), {scope: 'col'});
    tr.appendChild(nameTh);
    ['Passed', 'Pass rate', 'Running', 'Failures', 'Affected jobs', 'Build', 'Test', 'Infra'].forEach(function(label) {
        var th = setAttr(h('th', 'num', label), {scope: 'col', 'data-sort-type': 'number'});
        tr.appendChild(th);
    });
    thead.appendChild(tr);
    table.appendChild(thead);
    table.appendChild(document.createElement('tbody'));
    return table;
}
function buildSummaryRow(anchor, nameText) {
    var tr = h('tr', 'summary-row');
    var nameTd = document.createElement('td');
    nameTd.appendChild(makeLink(anchor, nameText));
    tr.appendChild(nameTd);
    SUMMARY_JOB_COLS.concat(SUMMARY_ANALYSIS_COLS).forEach(function(key) {
        tr.appendChild(h('td', 'num sum-' + key + ' summary-na', SUMMARY_NA));
    });
    return tr;
}
// Fills one periodic summary row. counts comes from the currently visible
// failure rows; stats from the filtered periodic job status. The initial fill
// passes the unfiltered counts, an empty query and no recent window.
function updatePeriodicSummaryRow(row, id, counts, recent, query) {
    var rdata = (D.releases_data || {})[id];
    if (rdata && rdata.collection_error) {
        SUMMARY_JOB_COLS.concat(SUMMARY_ANALYSIS_COLS).forEach(function(key) {
            setSummaryCell(row, key, null, 'Data collection failed: ' + rdata.collection_error);
        });
        var error = row.querySelector('.sum-failures');
        error.textContent = 'Collection error';
        error.className = 'num sum-failures summary-error';
        return;
    }
    var stats = periodicTocStatus(id, query === undefined ? appliedFilter.query : query, recent);
    setSummaryJobCells(row, stats);
    if (rdata && Array.isArray(rdata.issues)) {
        setSummaryAnalysisCells(row, counts);
    } else if (stats && stats.total > 0 && stats.passed === stats.total) {
        // Every collected job passed, so there are no failures even though
        // the analysis itself is unavailable.
        setSummaryAnalysisCells(row, failureGroupCounts([]));
    } else {
        setSummaryAnalysisCells(row, null);
    }
}

// === Periodics tab ===
function renderPeriodics(parent) {
    var rd = D.releases_data || {};
    var sd = D.status_data || {};
    var versions = Object.keys(rd);
    var jim = buildJobIssueMap();
    // Release Summary
    var toc = h('div', 'toc');
    var tocHeader = h('div', 'toc-header');
    tocHeader.appendChild(h('h3', '', 'Release Summary'));
    var recentControl = renderRecentFilter();
    tocHeader.appendChild(recentControl.group);
    var sbsLabel = document.createElement('label'); sbsLabel.className = 'filter-toggle';
    var sbsCb = document.createElement('input'); sbsCb.type = 'checkbox'; sbsCb.id = 'toggle-side-by-side';
    sbsLabel.appendChild(sbsCb); sbsLabel.appendChild(document.createTextNode(' Side by side'));
    tocHeader.appendChild(sbsLabel);
    toc.appendChild(tocHeader);
    var summaryTable = buildSummaryTable('Release');
    var summaryTbody = summaryTable.querySelector('tbody');
    versions.forEach(function(ver) {
        var rdata = rd[ver];
        var tr = buildSummaryRow('#release-' + ver, ver);
        tr.setAttribute('data-release', ver);
        summaryTbody.appendChild(tr);
        var counts = rdata && Array.isArray(rdata.issues) ? failureGroupCounts(rdata.issues) : null;
        updatePeriodicSummaryRow(tr, ver, counts, null, '');
    });
    toc.appendChild(summaryTable);
    parent.appendChild(toc);
    // Release sections
    versions.forEach(function(ver) {
        renderReleaseSection(parent, ver, rd[ver], sd[ver], jim);
    });
    renderHiddenJobsToggle(tocHeader);
    // Event handlers
    recentControl.toggle.addEventListener('change', applyReportFilter);
    recentControl.hours.addEventListener('input', applyReportFilter);
    recentControl.hours.addEventListener('change', applyReportFilter);
    sbsCb.addEventListener('change', function() { toggleSideBySide(this.checked); });
}

function jobStatusBadge(status) {
    var st = String(status || 'unknown');
    var stBadge = h('span', 'severity-badge', '');
    if (st === 'success') { stBadge.className = 'severity-badge severity-low'; stBadge.style.background = '#d4edda'; stBadge.style.color = '#155724'; stBadge.textContent = 'PASS'; }
    else if (st === 'failure') { stBadge.className = 'severity-badge severity-high'; stBadge.textContent = 'FAIL'; }
    else if (st === 'pending') { stBadge.className = 'severity-badge'; stBadge.style.background = '#cce5ff'; stBadge.style.color = '#004085'; stBadge.textContent = 'RUNNING'; }
    else { stBadge.className = 'severity-badge'; stBadge.style.background = '#e2e3e5'; stBadge.style.color = '#383d41'; stBadge.textContent = st.toUpperCase(); }
    return stBadge;
}
function jobNameCell(job) {
    var td = document.createElement('td');
    if (job.url) { td.appendChild(makeLink(job.url, job.job || '', '', '_blank')); }
    else { td.textContent = job.job || ''; }
    return td;
}
function finishedCell(job) {
    return setAttr(h('td', '', fmtEpoch(job.finished)), {'data-sort-value': finishedISO(job.finished)});
}

// === Hidden jobs ===
// Jobs the component's CI doctor does not analyze (hidden_jobs.py) are listed per release in
// their own table, shown only while "Show hidden jobs" is checked. They are not in
// status_data, so job counts, pass rates, filters and health badges never include them.
function hiddenJobs(version) {
    var jobs = (D.hidden_data || {})[version];
    return Array.isArray(jobs) ? jobs.filter(function(job) { return job && typeof job === 'object'; }) : [];
}
function hiddenJobsText(count) {
    return count + ' not analyzed';
}
function renderHiddenJobs(parent, version) {
    var jobs = hiddenJobs(version);
    if (!jobs.length) return;
    var panel = h('div', 'hidden-jobs-panel');
    panel.id = 'hidden-jobs-' + version;
    panel.style.display = 'none';
    var heading = h('h3', '', 'Hidden Jobs \\u2014 ' + hiddenJobsText(jobs.length));
    heading.id = 'hidden-jobs-heading-' + version;
    panel.appendChild(heading);
    var table = setAttr(h('table', 'data-table'), {'data-default-sort': '2,asc', 'aria-labelledby': heading.id});
    var thead = document.createElement('thead');
    var thRow = document.createElement('tr');
    ['Status', 'Job Name', 'Finished', 'Reason Analysis Was Skipped'].forEach(function(t) {
        thRow.appendChild(setAttr(h('th', '', t), {scope: 'col'}));
    });
    thead.appendChild(thRow); table.appendChild(thead);
    var tbody = document.createElement('tbody');
    jobs.forEach(function(job) {
        var tr = h('tr', 'hidden-job-row');
        tr.appendChild(h('td', '', jobStatusBadge(job.status)));
        tr.appendChild(jobNameCell(job));
        tr.appendChild(finishedCell(job));
        tr.appendChild(h('td', '', String(job.reason || '')));
        tbody.appendChild(tr);
    });
    table.appendChild(tbody); panel.appendChild(table);
    parent.appendChild(panel);
}
// The checkbox only shows or hides the hidden job tables; it never re-runs the filters.
function showHiddenJobs(on) {
    document.querySelectorAll('#tab-periodics .hidden-jobs-panel').forEach(function(panel) {
        panel.style.display = on ? '' : 'none';
    });
}
function renderHiddenJobsToggle(parent) {
    var panels = Array.from(document.querySelectorAll('#tab-periodics .hidden-jobs-panel'));
    var count = document.querySelectorAll('#tab-periodics .hidden-job-row').length;
    if (!count) return;
    var group = h('span');
    var label = h('label', 'filter-toggle');
    var toggle = document.createElement('input');
    toggle.type = 'checkbox'; toggle.id = 'toggle-hidden-jobs'; toggle.checked = false;
    setAttr(toggle, {'aria-controls': panels.map(function(panel) { return panel.id; }).join(' '),
        'aria-describedby': 'hidden-job-count'});
    label.appendChild(toggle); label.appendChild(document.createTextNode(' Show hidden jobs'));
    var countEl = h('span', 'hidden-job-count', '(' + hiddenJobsText(count) + ')');
    countEl.id = 'hidden-job-count';
    group.appendChild(label); group.appendChild(countEl);
    parent.appendChild(group);
    toggle.addEventListener('change', function() { showHiddenJobs(this.checked); });
}

function renderReleaseSection(parent, version, rdata, status, jim) {
    var sec = h('div', 'release-section');
    sec.id = 'release-' + version;
    if (!rdata) {
        var hdr = h('div', 'release-header');
        hdr.appendChild(h('h2', '', 'Release ' + version));
        hdr.appendChild(h('span', 'badge badge-nodata', 'no data'));
        sec.appendChild(hdr);
        sec.appendChild(h('p', '', 'Analysis failed to produce results.'));
        renderHiddenJobs(sec, version);
        parent.appendChild(sec); return;
    }
    if (rdata.collection_error) {
        var hdr2 = h('div', 'release-header');
        hdr2.appendChild(h('h2', '', 'Release ' + version));
        hdr2.appendChild(h('span', 'badge badge-nodata', 'collection error'));
        sec.appendChild(hdr2);
        var pre = document.createElement('pre');
        pre.textContent = 'Data collection failed: ' + rdata.collection_error;
        sec.appendChild(pre); parent.appendChild(sec); return;
    }
    var counts = failureGroupCounts(rdata.issues || []);
    var hdr3 = h('div', 'release-header');
    var heading = h('h2', '', ['Release ' + version]);
    heading.appendChild(sectionAnchor('release-' + version));
    hdr3.appendChild(heading);
    var badge = h('span', 'badge ' + badgeClass(counts.groups, counts.hasCritical) + ' release-badge', failureGroupSummary(counts));
    badge.setAttribute('data-release', version);
    hdr3.appendChild(badge);
    sec.appendChild(hdr3);
    // Index image
    var idxData = (D.index_data || {})[version];
    renderIndexImage(sec, idxData);
    // Breakdown
    var b = counts;
    var bd = h('div', 'breakdown');
    bd.appendChild(h('span', 'breakdown-item', [h('strong', 'bd-build', String(b.build || 0)), ' Build']));
    bd.appendChild(h('span', 'breakdown-item', [h('strong', 'bd-test', String(b.test || 0)), ' Test']));
    bd.appendChild(h('span', 'breakdown-item', [h('strong', 'bd-infra', String(b.infrastructure || 0)), ' Infrastructure']));
    sec.appendChild(bd);
    var panels = h('div', 'section-panels');
    // All Jobs table
    if (status && status.length) {
        var jobsDet = document.createElement('details'); jobsDet.className = 'section-toggle';
        var jobsSum = document.createElement('summary');
        jobsSum.appendChild(document.createTextNode('All Jobs \\u2014 '));
        var rateSpan = h('span');
        showJobPassRate(rateSpan, status);
        jobsSum.appendChild(rateSpan);
        jobsDet.appendChild(jobsSum);
        var jTable = h('table', 'data-table jobs-table');
        jTable.setAttribute('data-default-sort', '2,asc');
        var thead = document.createElement('thead');
        var thRow = document.createElement('tr');
        ['Status','Job Name','Finished','Duration','Issues'].forEach(function(t) {
            thRow.appendChild(setAttr(h('th', '', t), {'data-sort-type': t === 'Duration' ? 'number' : null}));
        });
        thead.appendChild(thRow); jTable.appendChild(thead);
        var tbody = document.createElement('tbody');
        var sorted = status.slice().sort(function(a,b) { return finishedISO(a.finished).localeCompare(finishedISO(b.finished)); });
        sorted.forEach(function(sj) {
            var tr = h('tr', 'job-row');
            tr.reportJob = sj;
            tr.reportIssues = relatedIssues(sj, rdata.issues || []);
            tr.appendChild(h('td', '', jobStatusBadge(sj.status)));
            tr.appendChild(jobNameCell(sj));
            tr.appendChild(finishedCell(sj));
            tr.appendChild(setAttr(h('td', '', fmtDuration(sj.duration)), {'data-sort-value': knownDurationSeconds(sj.duration)}));
            // Issues cross-reference
            var issTd = document.createElement('td'); issTd.style.fontSize = '0.85em';
            var refs = jim[sj.job || ''];
            if (refs && refs.length) {
                var refUl = document.createElement('ul');
                refUl.style.cssText = 'margin:0;padding-left:1.2em;display:flex;flex-direction:column;gap:4px';
                refs.forEach(function(ref) {
                    var rli = document.createElement('li');
                    var short = ref.title.length > 60 ? ref.title.substring(0, 60) + '...' : ref.title;
                    var ra = makeLink('#' + ref.anchor, short, 'issue-ref');
                    ra.title = ref.title;
                    rli.appendChild(ra); refUl.appendChild(rli);
                });
                issTd.appendChild(refUl);
            }
            tr.appendChild(issTd);
            tbody.appendChild(tr);
        });
        jTable.appendChild(tbody); jobsDet.appendChild(jTable);
        panels.appendChild(jobsDet);
    }
    // Failure analysis
    if (rdata.issues && rdata.issues.length) {
        var faDet = document.createElement('details'); faDet.className = 'section-toggle';
        var faSum = h('summary', 'failure-analysis-summary', 'Failure Analysis \\u2014 ' + failureGroupSummary(counts));
        faDet.appendChild(faSum);
        renderIssueTable(faDet, rdata.issues, 'release-' + version, 'Release ' + version);
        panels.appendChild(faDet);
    }
    sec.appendChild(panels);
    renderHiddenJobs(sec, version);
    parent.appendChild(sec);
}

// === PRs tab ===
function renderPRs(parent) {
    if (D.pr_error) {
        var sec = h('div', 'release-section');
        sec.appendChild(h('div', 'release-header', [h('h2', '', 'Pull Requests'), h('span', 'badge badge-nodata', 'collection error')]));
        var pre = document.createElement('pre'); pre.textContent = 'Data collection failed: ' + D.pr_error;
        sec.appendChild(pre); parent.appendChild(sec); return;
    }
    var analyzed = {};
    if (D.pr_data) {
        (D.pr_data.prs || []).forEach(function(pr) { analyzed[pr.number] = pr; });
    }
    var allPrs = [];
    if (D.pr_status) {
        D.pr_status.forEach(function(s) {
            var entry = {number: s.pr_number, title: s.title || '', url: s.url || '', passed: s.passed || 0, failed: s.failed || 0, pending: s.pending || 0, total: s.total || 0, status: s};
            if (analyzed[s.pr_number]) entry.analysis = analyzed[s.pr_number];
            allPrs.push(entry);
        });
    } else if (Object.keys(analyzed).length) {
        (D.pr_data.prs || []).forEach(function(pr) {
            allPrs.push({number: pr.number, title: pr.title || '', url: pr.url || '', passed: 0, failed: pr.failed || 0, pending: 0, total: pr.failed || 0, analysis: pr});
        });
    }
    if (!allPrs.length) {
        var sec2 = h('div', 'release-section');
        sec2.appendChild(h('div', 'release-header', [h('h2', '', 'Pull Requests'), h('span', 'badge badge-ok', '0 failures')]));
        sec2.appendChild(h('p', '', 'No open pull requests found.'));
        parent.appendChild(sec2); return;
    }
    // PR Summary
    var toc = h('div', 'toc');
    var tocHeader = h('div', 'toc-header');
    tocHeader.appendChild(h('h3', '', 'PR Summary'));
    toc.appendChild(tocHeader);
    var summaryTable = buildSummaryTable('Pull request');
    summaryTable.querySelector('th').setAttribute('data-sort-type', 'number');
    var summaryTbody = summaryTable.querySelector('tbody');
    allPrs.forEach(function(pr) {
        var tr = buildSummaryRow('#pr-' + pr.number, '#' + pr.number);
        tr.cells[0].setAttribute('data-sort-value', pr.number);
        tr.setAttribute('data-pr', String(pr.number));
        tr.reportPR = pr;
        summaryTbody.appendChild(tr);
        updatePRSummaryRow(tr, pr);
    });
    toc.appendChild(summaryTable); parent.appendChild(toc);
    // PR sections
    allPrs.forEach(function(pr) {
        var sec3 = h('div', 'release-section');
        sec3.id = 'pr-' + pr.number;
        var hdr = h('div', 'release-header');
        var heading = document.createElement('h2');
        if (pr.url) { heading.appendChild(setAttr(makeLink(pr.url, 'PR# ' + pr.number, '', '_blank'), {title: pr.title})); }
        else { var sp = h('span', '', 'PR# ' + pr.number); sp.title = pr.title; heading.appendChild(sp); }
        var prRelM = (pr.title || '').match(/rebase-(release-[0-9.]+|main)/);
        if (prRelM) heading.appendChild(document.createTextNode(' (rebase ' + prRelM[1] + ')'));
        else if (pr.title) heading.appendChild(document.createTextNode(': ' + pr.title));
        heading.appendChild(sectionAnchor('pr-' + pr.number));
        hdr.appendChild(heading);
        var totalFailed = pr.failed;
        var lbl = totalFailed === 1 ? 'failure' : 'failures';
        hdr.appendChild(h('span', 'badge ' + badgeClass(totalFailed, false), totalFailed + ' ' + lbl));
        sec3.appendChild(hdr);
        var b2 = (pr.analysis && pr.analysis.breakdown) || {build:0,test:0,infrastructure:0};
        var bd = h('div', 'breakdown');
        bd.appendChild(h('span', 'breakdown-item', [h('strong', '', String(b2.build||0)), ' Build']));
        bd.appendChild(h('span', 'breakdown-item', [h('strong', '', String(b2.test||0)), ' Test']));
        bd.appendChild(h('span', 'breakdown-item', [h('strong', '', String(b2.infrastructure||0)), ' Infrastructure']));
        if (pr.passed) bd.appendChild(h('span', 'breakdown-item', [h('strong', '', String(pr.passed)), ' Passed']));
        if (pr.pending) bd.appendChild(h('span', 'breakdown-item', [h('strong', '', String(pr.pending)), ' Running']));
        sec3.appendChild(bd);
        if (pr.analysis && pr.analysis.issues && pr.analysis.issues.length) {
            renderIssueTable(sec3, pr.analysis.issues, 'pr-' + pr.number, 'PR #' + pr.number);
        }
        parent.appendChild(sec3);
    });
}

// === Bugs tab ===
function renderBugs(parent) {
    var bd = D.bugs_tab_data;
    var linked = (bd && bd.linked) || [];
    var unlinked = (bd && bd.unlinked) || [];
    if (!bd || (!linked.length && !unlinked.length)) {
        var sec = h('div', 'release-section');
        sec.appendChild(h('p', '', 'No bug data available. Run the full doctor workflow to populate bug information.'));
        parent.appendChild(sec); return;
    }
    var sec2 = h('div', 'release-section');
    sec2.appendChild(h('div', 'release-header', h('h2', '', 'AI-Generated Bugs')));
    var grid = h('div', 'overview-grid');
    var totalLinked = linked.length, totalUnlinked = unlinked.length;
    var total = bd.jira_query_available ? bd.total_open : totalLinked;
    grid.appendChild(h('div', 'overview-card', [h('div', 'number', String(total)), h('div', 'label', 'Total Open')]));
    var lnCss = totalLinked > 0 ? 'status-pass' : '';
    grid.appendChild(h('div', 'overview-card', [h('div', 'number ' + lnCss, String(totalLinked)), h('div', 'label', 'Linked to Failures')]));
    if (bd.jira_query_available) {
        var ulCss = totalUnlinked > 0 ? 'status-fail' : '';
        grid.appendChild(h('div', 'overview-card', [h('div', 'number ' + ulCss, String(totalUnlinked)), h('div', 'label', 'Not Linked')]));
    }
    sec2.appendChild(grid);
    if (!bd.jira_query_available) {
        sec2.appendChild(h('p', 'job-date', 'Only bugs linked to current failures are shown. Run the full doctor workflow to include all open AI-generated bugs.'));
    }
    var PRIO = {blocker:0,critical:1,major:2,normal:3,minor:4,trivial:5};
    function sortBugs(a,b) { var pa = PRIO[(a.priority||'').toLowerCase()]||99, pb = PRIO[(b.priority||'').toLowerCase()]||99; return pa-pb || (a.key||'').localeCompare(b.key||''); }
    function renderBugTable(bugs, showReleases) {
        var table = h('table', 'data-table');
        var thead = document.createElement('thead'); var tr = document.createElement('tr');
        var cols = ['JIRA','Status','Assignee','Summary'];
        if (showReleases) cols.push('Releases');
        cols.push('Updated','');
        cols.forEach(function(c) { var th2 = document.createElement('th'); th2.textContent = c; tr.appendChild(th2); });
        thead.appendChild(tr); table.appendChild(thead);
        var tbody = document.createElement('tbody');
        bugs.sort(sortBugs).forEach(function(bug) {
            var btr = document.createElement('tr');
            btr.id = 'bug-' + bug.key;
            var tdKey = document.createElement('td');
            tdKey.appendChild(makeLink(JIRA_BASE + '/browse/' + bug.key, bug.key, '', '_blank'));
            btr.appendChild(tdKey);
            btr.appendChild(h('td', '', bug.status || ''));
            btr.appendChild(h('td', '', bug.assignee || ''));
            btr.appendChild(h('td', '', bug.summary || ''));
            if (showReleases) {
                var rlTd = document.createElement('td');
                if (bug.links) {
                    var byRel = {};
                    bug.links.forEach(function(l) { byRel[l.release] = (byRel[l.release]||0) + (l.affected_jobs||0); });
                    var parts = [];
                    Object.keys(byRel).sort().forEach(function(r) {
                        var anchor = r === 'PRs' ? 'tab-pull-requests' : 'release-' + r;
                        var a2 = makeLink('#' + anchor, r);
                        rlTd.appendChild(a2);
                        rlTd.appendChild(document.createTextNode(' (' + byRel[r] + ') '));
                    });
                }
                btr.appendChild(rlTd);
            }
            btr.appendChild(h('td', '', bug.updated || ''));
            var linkTd = h('td', '', anchorLink('bug-' + bug.key));
            btr.appendChild(linkTd);
            tbody.appendChild(btr);
        });
        table.appendChild(tbody);
        return table;
    }
    if (linked.length) {
        sec2.appendChild(h('h3', '', 'Linked to Failures'));
        sec2.appendChild(renderBugTable(linked.slice(), true));
    }
    if (unlinked.length && bd.jira_query_available) {
        sec2.appendChild(h('h3', '', 'Not Linked'));
        sec2.appendChild(renderBugTable(unlinked.slice(), false));
    }
    parent.appendChild(sec2);
}

// === Images tab ===
function renderImages(parent) {
    var id = D.images_tab_data;
    if (!id || !id.has_data) {
        var sec = h('div', 'release-section');
        sec.appendChild(h('p', '', 'No container image data available. Run the full doctor workflow to populate image health data.'));
        parent.appendChild(sec); return;
    }
    var releases = Object.keys(id.releases).sort().reverse();
    // Image Health Summary: one row per release, one column per repository,
    // showing the latest version's grade for each architecture, as in the
    // per-release tables below.
    var repoCols = new Map();
    releases.forEach(function(rel) {
        id.releases[rel].repos.forEach(function(repo) {
            // A repository can move namespaces between release streams.
            if (!repoCols.has(repo.display_name)) repoCols.set(repo.display_name, new Set());
            repoCols.get(repo.display_name).add(repo.name);
        });
    });
    var toc = h('div', 'toc');
    var tocHdr = h('div', 'toc-header');
    tocHdr.appendChild(h('h3', '', 'Image Health Summary'));
    var latestLabel = document.createElement('label'); latestLabel.className = 'filter-toggle';
    var latestCb = document.createElement('input'); latestCb.type = 'checkbox'; latestCb.id = 'filter-latest-images';
    latestLabel.appendChild(latestCb); latestLabel.appendChild(document.createTextNode(' Latest only'));
    tocHdr.appendChild(latestLabel);
    toc.appendChild(tocHdr);
    var summaryTable = h('table', 'data-table summary-table grade-matrix');
    var sumThead = document.createElement('thead');
    var sumThRow = document.createElement('tr');
    sumThRow.appendChild(setAttr(h('th', '', 'Release'), {scope: 'col'}));
    repoCols.forEach(function(paths, name) {
        sumThRow.appendChild(setAttr(h('th', 'grade-cell', name),
            {scope: 'col', title: Array.from(paths).join(', ')}));
    });
    sumThead.appendChild(sumThRow); summaryTable.appendChild(sumThead);
    var sumTbody = document.createElement('tbody');
    releases.forEach(function(rel) {
        var relData = id.releases[rel];
        var tr = h('tr', 'summary-row');
        tr.setAttribute('data-release', rel);
        var nameTd = document.createElement('td');
        nameTd.appendChild(makeLink('#images-' + rel, rel));
        tr.appendChild(nameTd);
        repoCols.forEach(function(paths, name) {
            var td = h('td', 'grade-cell');
            var repos = relData.repos.filter(function(repo) { return repo.display_name === name; });
            if (!repos.length) {
                td.textContent = SUMMARY_NA;
                td.className = 'grade-cell summary-na';
                td.setAttribute('title', 'no images for this release');
            } else {
                repos.forEach(function(repo) {
                    if (repos.length > 1) td.appendChild(h('div', '', repo.name));
                    var archs = repo.versions.length ? repo.versions[0].archs : [];
                    if (archs.length) {
                        td.appendChild(h('div', 'summary-grades', archs.map(function(arch) {
                            return h('span', 'summary-arch-grade', [arch.arch, ' ', imageGradeBadge(arch)]);
                        })));
                    } else td.appendChild(imageGradeBadge({}));
                });
            }
            tr.appendChild(td);
        });
        sumTbody.appendChild(tr);
    });
    summaryTable.appendChild(sumTbody);
    toc.appendChild(summaryTable); parent.appendChild(toc);
    // Sections
    releases.forEach(function(rel) {
        var relData = id.releases[rel];
        var sec2 = h('div', 'release-section');
        sec2.id = 'images-' + rel;
        var hdr = h('div', 'release-header');
        var heading = h('h2', '', 'Release ' + rel);
        heading.appendChild(sectionAnchor('images-' + rel));
        hdr.appendChild(heading); sec2.appendChild(hdr);
        relData.repos.forEach(function(repo) {
            var repoUrl = repo.catalog_id ? 'https://catalog.redhat.com/en/software/containers/' + repo.name + '/' + repo.catalog_id : '';
            var latestArchs = repo.versions.length ? repo.versions[0].archs : [];
            var latestArch = latestArchs.find(function(arch) { return arch.image_id; });
            var headingUrl = latestArch ? repoUrl + '?image=' + latestArch.image_id : repoUrl;
            if (repoUrl) { sec2.appendChild(h('h3', '', makeLink(headingUrl, repo.display_name, '', '_blank'))); }
            else { sec2.appendChild(h('h3', '', repo.display_name)); }
            var table = h('table', 'data-table versions-table');
            var thead = document.createElement('thead'); var thRow = document.createElement('tr');
            ['Version','Architectures','Image Created','Grade Updated'].forEach(function(t) { var th2 = document.createElement('th'); th2.textContent = t; thRow.appendChild(th2); });
            thead.appendChild(thRow); table.appendChild(thead);
            var tbody = document.createElement('tbody');
            repo.versions.forEach(function(ver, vi) {
                var tr = document.createElement('tr');
                if (vi === 0) tr.setAttribute('data-latest', '1');
                tr.appendChild(h('td', '', ver.tag));
                var archTd = document.createElement('td');
                ver.archs.forEach(function(a, ai) {
                    if (ai > 0) archTd.appendChild(document.createTextNode(' '));
                    if (repoUrl && a.image_id) {
                        archTd.appendChild(makeLink(repoUrl + '?image=' + a.image_id + '&architecture=' + a.arch, a.arch, '', '_blank'));
                    } else { archTd.appendChild(document.createTextNode(a.arch)); }
                    archTd.appendChild(document.createTextNode('\\u00A0'));
                    archTd.appendChild(imageGradeBadge(a));
                });
                tr.appendChild(archTd);
                tr.appendChild(h('td', '', ver.creation_date || ''));
                tr.appendChild(h('td', '', ver.last_update_date || ''));
                tbody.appendChild(tr);
            });
            table.appendChild(tbody); sec2.appendChild(table);
        });
        parent.appendChild(sec2);
    });
    latestCb.addEventListener('change', function() {
        var on = this.checked;
        document.querySelectorAll('#tab-images .versions-table tbody tr').forEach(function(row) {
            row.style.display = (!on || row.hasAttribute('data-latest')) ? '' : 'none';
        });
    });
}

function imageGradeBadge(arch) {
    return h('span', 'grade-badge ' + (arch.grade_css || 'grade-na'), arch.grade || 'N/A');
}

// === Tab switching ===
document.querySelectorAll('.tab-btn').forEach(function(btn) {
    btn.addEventListener('click', function() {
        var name = this.getAttribute('data-tab');
        document.querySelectorAll('.tab-content').forEach(function(el) { el.classList.remove('active'); });
        document.querySelectorAll('.tab-btn').forEach(function(el) { el.classList.remove('active'); });
        document.getElementById('tab-' + name).classList.add('active');
        this.classList.add('active');
        applyReportFilter();
    });
});

// === Filtered periodic summaries ===
function updatePeriodicSummaries(recent) {
    document.querySelectorAll('#tab-periodics .release-section').forEach(function(sec) {
        var id = sec.id.replace('release-', '');
        var rows = sec.querySelectorAll('.issue-row');
        var issues = Array.from(rows).filter(function(row) { return row.style.display !== 'none'; })
            .map(function(row) { return row.reportIssue; });
        var counts = failureGroupCounts(issues, recent);
        var summary = failureGroupSummary(counts);
        var summaryRow = document.querySelector('#tab-periodics .summary-row[data-release="' + id + '"]');
        if (summaryRow) updatePeriodicSummaryRow(summaryRow, id, counts, recent);
        var passRate = sec.querySelector('.jobs-pass-rate');
        if (passRate) {
            showJobPassRate(passRate, Array.from(sec.querySelectorAll('.job-row')).filter(function(row) {
                return row.style.display !== 'none';
            }).map(function(row) { return row.reportJob; }));
        }
        var badge = sec.querySelector('.release-badge');
        if (badge) { badge.textContent = summary; badge.className = 'badge release-badge ' + badgeClass(counts.groups, counts.hasCritical); }
        var analysis = sec.querySelector('.failure-analysis-summary');
        if (analysis) analysis.textContent = 'Failure Analysis \\u2014 ' + summary;
        var overview = document.querySelector('.overview-count[data-release="' + id + '"]');
        if (overview) {
            overview.textContent = String(counts.groups);
            overview.className = 'number overview-count ' + (counts.groups ? 'status-fail' : 'status-pass');
        }
        var overviewSummary = document.querySelector('.overview-summary[data-release="' + id + '"]');
        if (overviewSummary) overviewSummary.textContent = summary;
        var bdb = sec.querySelector('.bd-build'), bdt = sec.querySelector('.bd-test'), bdi = sec.querySelector('.bd-infra');
        if (bdb) bdb.textContent = counts.build;
        if (bdt) bdt.textContent = counts.test;
        if (bdi) bdi.textContent = counts.infrastructure;
    });
}
// Fills one PR summary row. PR job status is collected data, never filtered;
// only the failure analysis follows the visible issue rows.
function updatePRSummaryRow(row, pr) {
    setSummaryJobCells(row, pr.status);
    var section = document.getElementById('pr-' + pr.number);
    var issues = section ? Array.from(section.querySelectorAll('.issue-row')).filter(function(r) {
        return r.style.display !== 'none';
    }).map(function(r) { return r.reportIssue; }) : (pr.analysis && pr.analysis.issues) || [];
    if (pr.analysis && Array.isArray(pr.analysis.issues)) setSummaryAnalysisCells(row, failureGroupCounts(issues));
    else if (confirmedPRZeroStatus(pr.status)) setSummaryAnalysisCells(row, failureGroupCounts([]));
    else setSummaryAnalysisCells(row, null);
}
function updatePRSummaries() {
    document.querySelectorAll('#tab-pull-requests .summary-row[data-pr]').forEach(function(row) {
        if (row.reportPR) updatePRSummaryRow(row, row.reportPR);
    });
}

// === Side-by-side toggle ===
function toggleSideBySide(on) {
    document.querySelector('.container').classList.toggle('wide', on);
    document.querySelectorAll('#tab-periodics .release-section').forEach(function(sec) {
        sec.classList.toggle('side-by-side', on);
    });
}

// === Issue-ref click handler (side-by-side cross-reference) ===
document.addEventListener('click', function(e) {
    var link = e.target.closest('a.issue-ref');
    if (!link) return;
    var sec = link.closest('.release-section');
    if (!sec || !sec.classList.contains('side-by-side')) return;
    e.preventDefault();
    var id = link.getAttribute('href').substring(1);
    var row = document.getElementById(id);
    if (!row) return;
    var title = row.querySelector('.col-title');
    var detail = row.nextElementSibling;
    if (!detail || !detail.classList.contains('detail-row')) return;
    if (!detail.classList.contains('show')) {
        if (title) title.classList.add('active');
        detail.classList.add('show');
    } else {
        if (title) title.classList.remove('active');
        detail.classList.remove('show');
    }
});

// PRESUBMIT_FLAKES_RENDERER

// === Render everything ===
document.getElementById('report-title').textContent = D.component_title + ' CI Doctor Report';
var reportTimestamp = document.getElementById('report-timestamp');
reportTimestamp.textContent = 'Generated: ' + D.timestamp + ' UTC | edge-tooling commit: ';
var commitSpan = h('span', '', D.commit_version);
commitSpan.title = D.commit_subject + ' (' + D.commit_date + ')';
reportTimestamp.appendChild(commitSpan);
renderDiagnostics(document.getElementById('diagnostics-slot'));
renderOverview(document.getElementById('overview-slot'));
renderPeriodics(document.getElementById('tab-periodics'));
renderPRs(document.getElementById('tab-pull-requests'));
renderBugs(document.getElementById('tab-bugs'));
renderImages(document.getElementById('tab-images'));
var flakesTab = renderPresubmitFlakes(document.getElementById('tab-presubmit-flakes'), D.presubmit_flakes);

// Show container, hide loading
document.getElementById('loading').style.display = 'none';
document.querySelector('.container').style.display = '';

// === Table sorting ===
// Numeric columns (th data-sort-type="number") compare data-sort-value as numbers;
// cells without a finite value sort after the others in both directions.
function numericSortValue(cell) {
    var value = cell.getAttribute('data-sort-value');
    // Number('') is 0, so an empty value must not become a zero duration.
    var number = value === null || value === '' ? NaN : Number(value);
    return Number.isFinite(number) ? number : null;
}
document.querySelectorAll('.data-table').forEach(function(table) {
    if (table.classList.contains('grade-matrix')) return;
    var headers = table.querySelectorAll('th');
    function sortBy(colIdx, asc) {
        headers.forEach(function(h2) { h2.classList.remove('sort-asc', 'sort-desc'); });
        headers[colIdx].classList.add(asc ? 'sort-asc' : 'sort-desc');
        var tbody = table.querySelector('tbody');
        var rows = Array.from(tbody.querySelectorAll('tr'));
        var numeric = headers[colIdx].getAttribute('data-sort-type') === 'number';
        rows.sort(function(a, b) {
            if (numeric) {
                var an = numericSortValue(a.cells[colIdx]), bn = numericSortValue(b.cells[colIdx]);
                if (an === null) return bn === null ? 0 : 1;
                if (bn === null) return -1;
                return asc ? an - bn : bn - an;
            }
            var av = (a.cells[colIdx].getAttribute('data-sort-value') || a.cells[colIdx].textContent).trim().toLowerCase();
            var bv = (b.cells[colIdx].getAttribute('data-sort-value') || b.cells[colIdx].textContent).trim().toLowerCase();
            var options = table.classList.contains('summary-table') ? {numeric: true} : undefined;
            return (asc ? 1 : -1) * av.localeCompare(bv, undefined, options);
        });
        rows.forEach(function(r) { tbody.appendChild(r); });
    }
    headers.forEach(function(th, colIdx) {
        if (!th.textContent.trim()) return;
        th.addEventListener('click', function() {
            var asc = !th.classList.contains('sort-asc');
            sortBy(colIdx, asc);
            if (table.classList.contains('summary-table')) {
                table.refreshSort = function() { sortBy(colIdx, asc); };
            }
        });
    });
    var ds = table.getAttribute('data-default-sort');
    if (ds === 'keep') return;
    if (ds) { var parts = ds.split(','); sortBy(parseInt(parts[0], 10), parts[1] === 'asc'); }
    else if (headers.length >= 2) { sortBy(headers.length - 2, false); }
});

// === Anchor link copy-to-clipboard ===
(function() {
    var toast = h('div', 'copy-toast', 'Link copied');
    document.body.appendChild(toast);
    var timer;
    function copyAnchor(e) {
        e.preventDefault(); e.stopPropagation();
        var href = e.currentTarget.getAttribute('href');
        var url = location.href.split('#')[0] + href;
        if (!navigator.clipboard || !navigator.clipboard.writeText) { location.hash = href.slice(1); return; }
        navigator.clipboard.writeText(url).then(function() {
            toast.classList.add('show'); clearTimeout(timer);
            timer = setTimeout(function() { toast.classList.remove('show'); }, 1500);
        }).catch(function() { location.hash = href.slice(1); });
    }
    document.querySelectorAll('.anchor-link, .section-anchor').forEach(function(el) { el.addEventListener('click', copyAnchor); });
})();

// === Hash-based deep linking ===
(function() {
    function openAnchor() {
        var hash = location.hash;
        if (!hash) return;
        var target = document.getElementById(hash.substring(1));
        if (!target) return;
        if (target.classList.contains('issue-row')) {
            var title = target.querySelector('.col-title');
            if (title && !title.classList.contains('active')) {
                title.classList.add('active');
                var detail = target.nextElementSibling;
                if (detail && detail.classList.contains('detail-row')) detail.classList.add('show');
            }
        }
        var section = target.closest('.tab-content');
        if (section && !section.classList.contains('active')) {
            document.querySelectorAll('.tab-content').forEach(function(el) { el.classList.remove('active'); });
            document.querySelectorAll('.tab-btn').forEach(function(el) { el.classList.remove('active'); });
            section.classList.add('active');
            var tabId = section.id.replace('tab-', '');
            document.querySelectorAll('.tab-btn').forEach(function(el) {
                if (el.getAttribute('data-tab') === tabId) el.classList.add('active');
            });
            applyReportFilter();
        }
        requestAnimationFrame(function() { target.scrollIntoView({behavior: 'smooth'}); });
    }
    openAnchor();
    window.addEventListener('hashchange', openAnchor);
})();

// === Text and Last N hours filters ===
function regexWorker() {
    self.onmessage = function(event) {
        try {
            var pattern = new RegExp(event.data.pattern, 'i');
            var matches = event.data.texts.filter(function(text) { return pattern.test(text); });
            self.postMessage({matches: matches});
        } catch (error) {
            self.postMessage({error: 'Invalid regular expression: ' + error.message});
        }
    };
}
function regexTexts() {
    var texts = new Set();
    function addIssue(issue) {
        issueSearchFields(issue).forEach(function(text) { texts.add(text); });
        (issue.affected_jobs || []).forEach(function(job) { texts.add(job.name || ''); });
    }
    Object.keys(D.releases_data || {}).forEach(function(version) {
        ((D.releases_data[version] || {}).issues || []).forEach(addIssue);
    });
    (((D.pr_data || {}).prs) || []).forEach(function(pr) { (pr.issues || []).forEach(addIssue); });
    document.querySelectorAll('.issue-row').forEach(function(row) { addIssue(row.reportIssue); });
    Object.keys(D.status_data || {}).forEach(function(version) {
        (D.status_data[version] || []).forEach(function(job) { texts.add(job.job || ''); });
    });
    ((D.presubmit_flakes || {}).findings || []).forEach(function(finding) {
        finding.evidence.forEach(function(item) {
            flakesSearchFields(finding, item).forEach(function(text) { texts.add(text); });
        });
    });
    return Array.from(texts);
}
function filterError(message) {
    document.getElementById('report-filter').setAttribute('aria-invalid', message ? 'true' : 'false');
    document.getElementById('report-filter-error').textContent = message;
}
function cancelRegex() {
    if (!pendingRegex) return;
    var request = pendingRegex;
    pendingRegex = null;
    clearTimeout(request.timer);
    if (request.worker) request.worker.terminate();
    if (request.url) URL.revokeObjectURL(request.url);
}
function applyReportFilter() {
    var input = document.getElementById('report-filter');
    if (!input) return;
    var query = input.value.trim();
    if (!query) {
        cancelRegex(); rejectedRegex = null;
        appliedFilter = {query: '', matches: null};
        filterError('');
    } else if (appliedFilter.query === query) {
        cancelRegex(); rejectedRegex = null; filterError('');
    } else if ((!pendingRegex || pendingRegex.query !== query) && rejectedRegex !== query) {
        cancelRegex(); rejectedRegex = null; filterError('');
        var request = {query: query};
        pendingRegex = request;
        function fail(message) {
            if (pendingRegex !== request) return;
            cancelRegex(); rejectedRegex = query;
            filterError(message + ' Previous filter retained.');
            renderAppliedFilter();
        }
        try {
            if (query.length > 4096) throw new Error('Regular expression is too long (maximum 4096 characters).');
            if (typeof Worker === 'undefined') throw new Error('Regex filtering requires Web Worker support.');
            request.url = URL.createObjectURL(new Blob(['(' + regexWorker.toString() + ')()'], {type: 'text/javascript'}));
            request.worker = new Worker(request.url);
            request.timer = setTimeout(function() { fail('Regular expression timed out.'); }, 1000);
            request.worker.onmessage = function(event) {
                if (pendingRegex !== request) return;
                if (event.data.error) { fail(event.data.error); return; }
                var matches = new Set(event.data.matches);
                cancelRegex(); rejectedRegex = null;
                appliedFilter = {query: query, matches: matches};
                filterError(''); renderAppliedFilter();
            };
            request.worker.onerror = function() { fail('Regex worker could not run.'); };
            request.worker.postMessage({pattern: query, texts: regexTexts()});
        } catch (error) { fail(error.message); }
    }
    renderAppliedFilter();
}
function renderAppliedFilter() {
    var input = document.getElementById('report-filter');
    var countEl = document.getElementById('filter-count');
    if (!input || !countEl) return;
    var query = appliedFilter.query;
    var recent = recentWindow();
    document.querySelectorAll('.issue-row').forEach(function(row) {
        var issue = row.reportIssue;
        var issueRecent = row.closest('#tab-periodics') ? recent : null;
        row.reportEligible = !issueRecent || (issue.affected_jobs || []).some(function(job) {
            return recentAffectedJob(job, issueRecent);
        });
        var visible = row.reportEligible && matchIssue(issue, query, issueRecent);
        row.style.display = visible ? '' : 'none';
        var detail = row.nextElementSibling;
        if (detail && detail.classList.contains('detail-row')) {
            detail.style.display = visible ? '' : 'none';
            if (!visible) detail.classList.remove('show');
        }
    });
    document.querySelectorAll('#tab-periodics .job-row').forEach(function(row) {
        var job = row.reportJob;
        row.reportEligible = inRecentWindow(eventTime(job.finished), recent);
        var matches = matchSearch(job.job || '', query) ||
            row.reportIssues.some(function(issue) { return matchIssueText(issue, query); });
        row.style.display = row.reportEligible && matches ? '' : 'none';
    });
    document.querySelectorAll('#tab-periodics .detail-row li[data-date]').forEach(function(item) {
        item.style.display = recentAffectedJob(item.reportAffectedJob, recent) ? '' : 'none';
    });
    updatePeriodicSummaries(recent);
    updatePRSummaries();
    document.querySelectorAll('#tab-periodics .summary-table, #tab-pull-requests .summary-table').forEach(function(table) {
        if (table.refreshSort) table.refreshSort();
    });
    var active = document.querySelector('.tab-content.active');
    countEl.textContent = '';
    if (flakesTab) flakesTab.refresh(appliedFilter);
    input.setAttribute('placeholder', active && active.id === 'tab-presubmit-flakes'
        ? 'Filter… (regex: test, scenario, PR, job, failure message)'
        : 'Filter… (regex: title, root cause, causal chain, job name)');
    if (active && active.id === 'tab-presubmit-flakes') return;
    if (!active || ['tab-periodics', 'tab-pull-requests'].indexOf(active.id) === -1) return;
    function counter(selector, label) {
        var rows = Array.from(active.querySelectorAll(selector)).filter(function(row) { return row.reportEligible; });
        var matched = rows.filter(function(row) { return row.style.display !== 'none'; }).length;
        return label + ': ' + matched + '/' + rows.length;
    }
    var counts = [];
    if (active.querySelector('.jobs-table')) counts.push(counter('.job-row', 'Jobs'));
    counts.push(counter('.issue-row', 'Failures'));
    countEl.textContent = counts.join(', ');
}
(function() {
    var input = document.getElementById('report-filter');
    if (!input) return;
    var debounceTimer;
    input.addEventListener('input', function() {
        cancelRegex();
        clearTimeout(debounceTimer);
        debounceTimer = setTimeout(applyReportFilter, 300);
    });
    applyReportFilter();
})();

// === JSON / CSV export ===
(function() {
    function download(content, filename, mime) {
        var blob = new Blob([content], {type: mime});
        var url = URL.createObjectURL(blob);
        var a = document.createElement('a');
        a.href = url; a.download = filename;
        document.body.appendChild(a); a.click();
        document.body.removeChild(a);
        URL.revokeObjectURL(url);
    }
    function collectIssues() {
        var rows = [];
        var q = appliedFilter.query;
        var rd = D.releases_data || {};
        for (var ver in rd) {
            if (!rd[ver] || !rd[ver].issues) continue;
            rd[ver].issues.forEach(function(iss) {
                if (q && !matchIssue(iss, q)) return;
                rows.push(issueToRow(iss, 'periodic', ver));
            });
        }
        var prData = D.pr_data;
        if (prData && prData.prs) {
            prData.prs.forEach(function(pr) {
                (pr.issues||[]).forEach(function(iss) {
                    if (q && !matchIssue(iss, q)) return;
                    rows.push(issueToRow(iss, 'pr', 'PR#' + pr.number));
                });
            });
        }
        return rows;
    }
    function exportingFlakes() {
        var active = document.querySelector('.tab-content.active');
        return flakesTab && active && active.id === 'tab-presubmit-flakes';
    }
    document.getElementById('export-json').addEventListener('click', function() {
        if (exportingFlakes()) {
            var flakes = D.presubmit_flakes || {};
            download(JSON.stringify({component: flakes.component, window: flakes.window,
                scan_status: flakes.scan_status, evidence_status: flakes.evidence_status,
                findings: flakesTab.exportFindings()}, null, 2), 'presubmit-flakes.json', 'application/json');
            return;
        }
        var q = appliedFilter.query;
        var data = q ? {filter: q, filter_mode: 'regex', issues: collectIssues(), exported: new Date().toISOString()} : D;
        var json = JSON.stringify(data, null, 2);
        var name = (D.component_title || 'report').toLowerCase().replace(/\\s+/g, '-') + '-' + (D.date || 'export') + '.json';
        download(json, name, 'application/json');
    });
    document.getElementById('export-csv').addEventListener('click', function() {
        if (exportingFlakes()) {
            var columns = ['category', 'group', 'name', 'scenario', 'test_case', 'reason', 'failure_type',
                'pr', 'branch', 'architecture', 'job', 'detail', 'pr_url', 'prow_url', 'artifact_url'];
            var csv = [columns.join(',')];
            flakesTab.exportFindings().forEach(function(finding) {
                finding.evidence.forEach(function(item) {
                    var type = flakeFailureType([item]);
                    var row = Object.assign({}, item, {
                        failure_type: flakeFailureLabels[type] || '',
                        scenario: Array.from(new Set(item.observations.map(function(obs) {
                            return obs.scenario;
                        }).filter(Boolean))).join(' | ') || finding.scenario,
                        detail: item.observations.map(function(obs) {
                            var label = type === 'mixed' ? flakeFailureLabels[obs.failure_type] + ': ' : '';
                            return label + obs.detail;
                        }).filter(Boolean).join(' | '),
                        artifact_url: Array.from(new Set(item.observations.map(function(obs) {
                            return obs.artifact_url;
                        }).filter(Boolean))).join(' | ')
                    });
                    csv.push(columns.map(function(col) {
                        var value = String(row[col] ?? finding[col] ?? '');
                        if (/^[\\s]*[=+@-]|^[\\t\\r\\n]/.test(value)) value = "'" + value;
                        return '"' + value.replace(/"/g, '""') + '"';
                    }).join(','));
                });
            });
            download(csv.join('\\n'), 'presubmit-flakes.csv', 'text/csv');
            return;
        }
        var rows = collectIssues();
        if (!rows.length) { alert('No issues to export.'); return; }
        var cols = ['source','release','issue_number','title','severity','failure_type','root_cause','confidence','affected_job_count','first_seen','last_seen','bug_match_count'];
        function esc(v) { var s = String(v); return s.indexOf(',') !== -1 || s.indexOf('"') !== -1 || s.indexOf('\\n') !== -1 ? '"' + s.replace(/"/g, '""') + '"' : s; }
        var lines = [cols.join(',')];
        rows.forEach(function(r) { lines.push(cols.map(function(c){return esc(r[c]);}).join(',')); });
        var name = (D.component_title || 'report').toLowerCase().replace(/\\s+/g, '-') + '-' + (D.date || 'export') + '.csv';
        download(lines.join('\\n'), name, 'text/csv');
    });
})();
} catch (error) {
    var loading = document.getElementById('loading');
    loading.style.display = 'flex';
    loading.setAttribute('role', 'alert');
    loading.textContent = 'Unable to display this report. Report data may be damaged or incomplete. Please retry with a newly generated report.';
    document.querySelector('.container').style.display = 'none';
}
})();"""
JS = JS.replace("// PRESUBMIT_FLAKES_RENDERER", _FLAKES_JS)


# ---------------------------------------------------------------------------
# File discovery
# ---------------------------------------------------------------------------

def discover_files(workdir, releases):
    result = {"releases": {}, "prs": {"summary": None, "status": None, "bugs": [], "error": None}}

    jobs_dir = os.path.join(workdir, "jobs")
    bugs_dir = os.path.join(workdir, "bugs")

    for version in releases:
        entry = {"summary": None, "bugs": None, "jobs": None, "status": None, "hidden": None, "error": None}
        path = os.path.join(jobs_dir, f"release-{version}-summary.json")
        if os.path.exists(path):
            entry["summary"] = path
        path = os.path.join(bugs_dir, f"bug-matches-{version}.json")
        if os.path.exists(path):
            entry["bugs"] = path
        path = os.path.join(jobs_dir, f"release-{version}-jobs.json")
        if os.path.exists(path):
            entry["jobs"] = path
        path = os.path.join(jobs_dir, f"release-{version}-status.json")
        if os.path.exists(path):
            entry["status"] = path
        path = os.path.join(jobs_dir, f"release-{version}-hidden.json")
        if os.path.exists(path):
            entry["hidden"] = path
        path = os.path.join(jobs_dir, f"release-{version}-error.txt")
        if os.path.exists(path):
            with open(path) as f:
                entry["error"] = f.read().strip()
        result["releases"][version] = entry

    path = os.path.join(jobs_dir, "prs-summary.json")
    if os.path.exists(path):
        result["prs"]["summary"] = path

    path = os.path.join(jobs_dir, "prs-status.json")
    if os.path.exists(path):
        result["prs"]["status"] = path

    for path in glob_mod.glob(os.path.join(bugs_dir, "bug-matches-rebase-release-*.json")):
        result["prs"]["bugs"].append(path)

    # Categorization decisions (suggest/linked/skip) written by search-bugs.py
    result["bug_results"] = sorted(glob_mod.glob(os.path.join(bugs_dir, "bug-results-*.json")))

    path = os.path.join(jobs_dir, "prs-error.txt")
    if os.path.exists(path):
        with open(path) as f:
            result["prs"]["error"] = f.read().strip()

    return result


# ---------------------------------------------------------------------------
# JSON loading (replaces all text parsers)
# ---------------------------------------------------------------------------

def load_json(filepath):
    if not filepath or not os.path.exists(filepath):
        return None
    try:
        with open(filepath, "r") as f:
            return json.load(f)
    except (json.JSONDecodeError, IOError) as exc:
        print(f"WARNING: failed to load {filepath}: {exc}", file=sys.stderr)
        return None


def load_bug_candidates(filepath):
    data = load_json(filepath)
    if not data:
        return []
    return data.get("candidates", [])


def load_bug_decisions(paths):
    """Load suggest/linked/skip decisions from search-bugs.py result files.

    Returns {error_signature: {action, jira_key, skip_category, reason}}.
    Files are processed in name order and the first file containing a
    signature wins, keeping the mapping stable when result files from
    several runs are present in the same workdir.
    """
    decisions = {}
    for path in paths:
        data = load_json(path)
        if not data:
            continue
        for entry in data.get("results", []):
            signature = entry.get("error_signature", "")
            if signature and signature not in decisions:
                decisions[signature] = {
                    "action": entry.get("action", ""),
                    "jira_key": entry.get("jira_key", ""),
                    "skip_category": entry.get("skip_category", ""),
                    "reason": entry.get("reason", ""),
                }
    return decisions


def load_open_bugs(filepath):
    data = load_json(filepath)
    if not data:
        return []
    return data.get("open_bugs", [])


# ---------------------------------------------------------------------------
# Fuzzy matching
# ---------------------------------------------------------------------------

def _tokenize(text):
    words = re.findall(r"[a-z0-9][a-z0-9_.-]*[a-z0-9]|[a-z0-9]", text.lower())
    return {w for w in words if w not in STOP_WORDS and len(w) >= 2}


def match_issue_to_bugs(issue_title, bug_candidates):
    if not bug_candidates:
        return None
    issue_tokens = _tokenize(issue_title)
    if not issue_tokens:
        return None
    matches = []
    for cand in bug_candidates:
        sig_tokens = _tokenize(cand["error_signature"])
        if not sig_tokens:
            continue
        score = len(issue_tokens & sig_tokens) / len(sig_tokens)
        if score >= MATCH_THRESHOLD:
            matches.append((score, cand))
    if not matches:
        return None
    matches.sort(key=lambda x: x[0], reverse=True)
    # Merge duplicates/regressions from all matching candidates (de-duped by key)
    merged = dict(matches[0][1])
    seen_dup_keys = {d["key"] for d in merged.get("duplicates", [])}
    seen_reg_keys = {r["key"] for r in merged.get("regressions", [])}
    all_dups = list(merged.get("duplicates", []))
    all_regs = list(merged.get("regressions", []))
    for _, cand in matches[1:]:
        for d in cand.get("duplicates", []):
            if d["key"] not in seen_dup_keys:
                seen_dup_keys.add(d["key"])
                all_dups.append(d)
        for r in cand.get("regressions", []):
            if r["key"] not in seen_reg_keys:
                seen_reg_keys.add(r["key"])
                all_regs.append(r)
    merged["duplicates"] = all_dups
    merged["regressions"] = all_regs
    return merged


def _attach_bug_decision(issue, bug_decisions):
    """Attach the categorization decision to an issue's bug match, if any.

    Decisions are keyed by error_signature; the bug match carries the
    signature of its top-matching candidate, which is the candidate used
    for the lookup. Issues without a match (or without a decision) are
    left unchanged and keep the default suggest affordances.
    """
    match = issue.get("bug_match")
    if not match or "decision" in match or not bug_decisions:
        return
    decision = bug_decisions.get(match.get("error_signature", ""))
    if decision:
        match["decision"] = decision


# ---------------------------------------------------------------------------
# Bugs tab data
# ---------------------------------------------------------------------------

def _collect_linked_bugs(bug_data, pr_bug_paths, ignore_keys=None):
    """Extract all JIRA keys from bug mapping duplicates, with release associations.

    Returns (linked, details) where:
    - linked: dict mapping JIRA key to list of {release, error_signature, affected_jobs}
    - details: dict mapping JIRA key to {summary, status, updated} from the mapping file
    """
    linked = {}
    details = {}

    def _add(cand, release_label):
        for dup in cand.get("duplicates", []):
            key = dup.get("key", "")
            if not key or (ignore_keys and key in ignore_keys):
                continue
            existing = linked.get(key, [])
            if any(link["release"] == release_label for link in existing):
                continue
            linked.setdefault(key, []).append({
                "release": release_label,
                "error_signature": cand.get("error_signature", ""),
                "affected_jobs": cand.get("affected_jobs", 0),
            })
            if key not in details:
                details[key] = {"summary": dup.get("summary", ""), "status": dup.get("status", ""), "assignee": dup.get("assignee", ""), "updated": dup.get("updated", "")}

    for version, candidates in bug_data.items():
        for cand in candidates:
            _add(cand, version)

    for path in pr_bug_paths:
        for cand in load_bug_candidates(path):
            _add(cand, "PRs")

    return linked, details


def _pick_bug_fields(issue, links=None):
    entry = {
        "key": issue.get("key", ""),
        "summary": issue.get("summary", ""),
        "status": issue.get("status", ""),
        "assignee": issue.get("assignee", ""),
        "updated": issue.get("updated", ""),
    }
    if links is not None:
        entry["links"] = links
    return entry


def _add_matched_links(linked_map, linked_details, releases_data, pr_data, all_bug_candidates, ignore_keys=None):
    """Add release/PR associations discovered by pooled candidate matching.

    Walks each release's and PR's issues, runs match_issue_to_bugs against the
    pooled candidates, and records new (key, release) associations in linked_map.
    Only processes duplicates (open bugs), not regressions (closed bugs).
    """
    def _scan_issues(issues, release_label):
        for issue in issues:
            match = match_issue_to_bugs(issue.get("title", ""), all_bug_candidates)
            if not match:
                continue
            for entry in match.get("duplicates", []):
                key = entry.get("key", "")
                if not key or (ignore_keys and key in ignore_keys):
                    continue
                existing = linked_map.get(key, [])
                if any(link["release"] == release_label for link in existing):
                    continue
                linked_map.setdefault(key, []).append({
                    "release": release_label,
                    "error_signature": match.get("error_signature", ""),
                    "affected_jobs": issue.get("job_count", 0),
                })
                if key not in linked_details:
                    linked_details[key] = {"summary": entry.get("summary", ""), "status": entry.get("status", ""), "assignee": entry.get("assignee", ""), "updated": entry.get("updated", "")}

    for version, rdata in (releases_data or {}).items():
        if rdata and rdata.get("issues"):
            _scan_issues(rdata["issues"], version)

    if pr_data and pr_data.get("prs"):
        for pr in pr_data["prs"]:
            if pr.get("issues"):
                _scan_issues(pr["issues"], "PRs")


def build_bugs_tab_data(open_bugs_data, bug_data, pr_bug_paths, releases_data=None, pr_data=None, all_bug_candidates=None, ignore_keys=None):
    """Cross-reference open bugs query with bug mapping files."""
    linked_map, linked_details = _collect_linked_bugs(bug_data, pr_bug_paths, ignore_keys)

    if all_bug_candidates and (releases_data or pr_data):
        _add_matched_links(linked_map, linked_details, releases_data, pr_data, all_bug_candidates, ignore_keys)

    if open_bugs_data and open_bugs_data.get("issues"):
        linked = []
        unlinked = []
        seen_keys = set()

        for issue in open_bugs_data["issues"]:
            key = issue["key"]
            seen_keys.add(key)
            if key in linked_map:
                linked.append(_pick_bug_fields(issue, linked_map[key]))
            else:
                unlinked.append(_pick_bug_fields(issue))

        # Keys in mapping files but not in open bugs query
        for key, links in linked_map.items():
            if key not in seen_keys:
                det = dict(linked_details.get(key, {}), key=key)
                linked.append(_pick_bug_fields(det, links))

        return {
            "total_open": len(linked) + len(unlinked),
            "linked": linked,
            "unlinked": unlinked,
            "jira_query_available": True,
        }

    # Graceful degradation: no open bugs file, use mapping files only
    linked = []
    for key, links in linked_map.items():
        det = dict(linked_details.get(key, {}), key=key)
        linked.append(_pick_bug_fields(det, links))
    return {
        "total_open": 0,
        "linked": linked,
        "unlinked": [],
        "jira_query_available": False,
    }


# ---------------------------------------------------------------------------
# Images (Image Health) tab
# ---------------------------------------------------------------------------

def _load_catalog_id(images_dir, repo_slug):
    """Load cached catalog repository ID from a text file."""
    path = os.path.join(images_dir, f"{repo_slug}-id.txt")
    if os.path.exists(path):
        with open(path) as f:
            return f.read().strip()
    return None


def load_images_data(workdir, releases):
    """Load cached image JSON files from ${WORKDIR}/images/.

    Each repo has a single {repo_slug}.json containing all images.
    Images are filtered into per-release buckets here in Python.
    """
    images_dir = os.path.join(workdir, "images")
    if not os.path.isdir(images_dir):
        return None

    result = {}
    for fname in sorted(os.listdir(images_dir)):
        if not fname.endswith(".json") or fname.endswith("-id.txt"):
            continue
        repo_slug = fname[:-len(".json")]
        path = os.path.join(images_dir, fname)
        all_images = load_json(path)
        if not all_images:
            continue
        repo = repo_slug.replace("@", "/", 1)
        repo_data = {}
        for release in releases:
            filtered = [img for img in all_images
                        if any(tag_matches_release(t, release) for t in img.get("tags", []))]
            if filtered:
                repo_data[release] = filtered
        if repo_data:
            catalog_id = _load_catalog_id(images_dir, repo_slug)
            result[repo] = {"releases": repo_data, "catalog_id": catalog_id}

    return result if result else None


_ZSTREAM_RE = re.compile(r'^v?\d+\.\d+\.\d+$')
_ASSEMBLY_RE = re.compile(r'assembly\.(\d+\.\d+\.\d+)(?:\.|$)')


def _pick_zstream_tag(tags, release):
    """Pick the z-stream version tag (e.g. v4.18.42) for display."""
    if not tags:
        return ""
    matching = [t for t in tags if tag_matches_release(t, release) and _ZSTREAM_RE.match(t)]
    if matching:
        return max(matching, key=len).lstrip("v")
    # Extract z-stream from assembly tag (e.g. "assembly.4.19.7.el9" → "4.19.7").
    # Filter by release to avoid picking an assembly tag from a different release
    # when an image carries tags for multiple versions.
    for t in tags:
        if not tag_matches_release(t, release):
            continue
        m = _ASSEMBLY_RE.search(t)
        if m:
            return m.group(1)
    matching = [t for t in tags if tag_matches_release(t, release)]
    tag = min(matching, key=len) if matching else min(tags, key=len)
    return tag.lstrip("v")


def _worst_grade(grades):
    """Return the worst freshness grade from a list of grade strings."""
    worst = -1
    worst_label = None
    for grade in grades:
        if grade and _GRADE_ORDER.get(grade, -1) > worst:
            worst = _GRADE_ORDER[grade]
            worst_label = grade
    return worst_label


def _group_repo_images(images, release):
    """Group raw images by z-stream version, merging architectures."""
    groups = {}
    for img in images:
        tag = _pick_zstream_tag(img.get("tags", []), release)
        if tag not in groups:
            groups[tag] = {
                "tag": tag,
                "_archs": {},
                "creation_date": (img.get("creation_date") or "")[:10],
                "last_update_date": (img.get("last_update_date") or "")[:10],
            }
        arch = img.get("architecture", "")
        image_id = img.get("_id", "")
        grade = img.get("freshness_grade")
        archs = groups[tag]["_archs"]
        grade_rank = _GRADE_ORDER.get(grade, -1)
        # One badge per architecture: keep the worst known grade and its image link.
        if arch not in archs or grade_rank > _GRADE_ORDER.get(archs[arch]["grade"], -1):
            archs[arch] = {
                "arch": arch,
                "image_id": image_id,
                "grade": grade if grade_rank >= 0 else "N/A",
                "grade_css": _GRADE_CSS.get(grade, "grade-na"),
            }

    versions = []
    for g in groups.values():
        archs = sorted(g["_archs"].values(), key=lambda a: a["arch"])
        worst = _worst_grade(a["grade"] for a in archs)
        versions.append({
            "tag": g["tag"],
            "archs": archs,
            "freshness_grade": worst or "N/A",
            "creation_date": g["creation_date"],
            "last_update_date": g["last_update_date"],
        })
    versions.sort(key=lambda v: tuple(int(p) for p in v["tag"].split(".") if p.isdigit()), reverse=True)
    return versions


def build_images_tab_data(images_data, releases):
    """Structure raw image data for rendering.

    Top-level grouping is by release (like the Periodics tab), with each
    release containing per-repository tables of z-stream versions.
    """
    if not images_data:
        return {"has_data": False, "releases": {}}

    releases_out = {}
    for release in releases:
        repos = []
        for repo, repo_info in images_data.items():
            release_map = repo_info["releases"]
            catalog_id = repo_info.get("catalog_id") or ""
            images = release_map.get(release, [])
            if not images:
                continue
            versions = _group_repo_images(images, release)
            latest_grade = versions[0]["freshness_grade"] if versions else None
            if latest_grade == "N/A":
                latest_grade = None
            repos.append({
                "name": repo,
                "display_name": repo.split("/")[-1],
                "catalog_id": catalog_id,
                "versions": versions,
                "latest_grade": latest_grade,
            })
        if repos:
            all_grades = [r["latest_grade"] for r in repos if r["latest_grade"]]
            worst = _worst_grade(all_grades)
            releases_out[release] = {"repos": repos, "latest_grade": worst}

    return {"has_data": bool(releases_out), "releases": releases_out}


# ---------------------------------------------------------------------------
# Index image extraction (LVMS-specific)
# ---------------------------------------------------------------------------

def extract_index_image(workdir, version):
    """Load index image info from the index-image subdirectory.

    Reads ${WORKDIR}/index-image/release-<version>.json produced by
    extract-index-image.sh. Returns None when the file does not exist
    (non-LVMS component or script has not run).
    """
    path = os.path.join(workdir, "index-image", f"release-{version}.json")
    return load_json(path)


# ---------------------------------------------------------------------------
# Graph / metrics helpers (pre-compute PCP data for JSON model)
# ---------------------------------------------------------------------------

# Graph workdir and Chart.js source — set by main() before rendering
_GRAPHS_DIR = None
_CHARTJS_SRC = ""
_PCP_CHARTS_SRC = ""


def _extract_build_id(url):
    """Extract build_id (last numeric path component) from a Prow job URL."""
    if not url:
        return None
    m = re.search(r"/(\d+)/?$", url)
    return m.group(1) if m else None


_graph_cache = {}

_METRIC_FILES = [("cpu.json", "cpu"), ("mem.json", "mem"),
                 ("io.json", "io"), ("disk.json", "disk")]


def _metric_transport(value):
    """Keep metric numbers readable and valid JSON after substring censoring."""
    if isinstance(value, dict):
        return {key: _metric_transport(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_metric_transport(item) for item in value]
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value) if not isinstance(value, float) or math.isfinite(value) else None
    return value


def _sanitize_metric_array(arr):
    """
    Sanitize a metric array, replacing non-numeric values with None.

    Returns a sanitized copy of the array where all values are guaranteed
    to be valid numbers (int or float) or None.
    """
    if not isinstance(arr, list):
        return arr

    sanitized = []
    changed = False
    for val in arr:
        # Exclude booleans from numeric check (isinstance(True, int) is True in Python)
        # Also exclude non-finite floats (NaN, Infinity, -Infinity)
        if (isinstance(val, (int, float)) and not isinstance(val, bool)
                and (not isinstance(val, float) or math.isfinite(val))):
            sanitized.append(val)
        else:
            sanitized.append(None)
            changed = True

    return sanitized, changed


def _sanitize_metrics(metrics_dict):
    """
    Sanitize numeric samples, including those in disk partition records.

    Replaces any non-numeric values in metric arrays with None (null in JSON).
    Preserves the 'timestamps' array unchanged as it contains string labels for charts.
    Preserves the 'partitions' records and their scalar device/mount/capacity metadata.
    """
    if not isinstance(metrics_dict, dict):
        return metrics_dict

    # Sanitize numeric metric arrays only, preserve timestamps
    for key, value in metrics_dict.items():
        if key == 'timestamps':
            # Skip timestamps - they are string labels for charts
            continue
        if isinstance(value, list):
            if key == 'partitions':
                metrics_dict[key] = [_sanitize_metrics(partition) for partition in value]
                continue
            sanitized, changed = _sanitize_metric_array(value)
            if changed:
                print(f"WARNING: Sanitized corrupted values in metric '{key}'", file=sys.stderr)
            metrics_dict[key] = sanitized

    return metrics_dict


def _load_job_metrics(build_id):
    """Load and cache parsed PCP metric JSON files for a build_id."""
    if build_id in _graph_cache:
        return _graph_cache[build_id]
    metrics = {}
    if _GRAPHS_DIR:
        graph_dir = os.path.join(_GRAPHS_DIR, build_id)
        if os.path.isdir(graph_dir):
            for fname, key in _METRIC_FILES:
                fpath = os.path.join(graph_dir, fname)
                if os.path.isfile(fpath):
                    try:
                        with open(fpath) as f:
                            raw_metrics = json.load(f)
                            # Sanitize metrics to handle corrupted values
                            metrics[key] = _sanitize_metrics(raw_metrics)
                    except (json.JSONDecodeError, IOError) as e:
                        print(f"WARNING: skipping {fpath}: {e}", file=sys.stderr)
    _graph_cache[build_id] = metrics
    return metrics


# ---------------------------------------------------------------------------
# HTML generation — emits skeleton + embedded data + JS renderer
# ---------------------------------------------------------------------------

def _read_commit_info():
    """Read commit metadata from files baked into the container image."""
    info = {"sha": "unknown", "subject": "", "date": ""}
    etd = os.environ.get("EDGE_TOOLING_DIR", os.path.dirname(os.path.abspath(__file__)))
    print(f"Commit info: looking in {etd}", file=sys.stderr)
    for key, filename in (
        ("sha", ".commit-sha"),
        ("subject", ".commit-subject"),
        ("date", ".commit-date"),
    ):
        try:
            with open(os.path.join(etd, filename), encoding="utf-8") as f:
                info[key] = f.read().strip()
            print(f"Commit info: {filename} = {info[key]}", file=sys.stderr)
        except OSError as exc:
            print(f"Commit info: {filename} not found ({type(exc).__name__})", file=sys.stderr)
    print(f"Commit info: result: sha={info['sha']}, subject={info['subject']}, date={info['date']}", file=sys.stderr)
    return info


def generate_html(component_title, releases_data, all_bug_candidates, pr_data, pr_status, timestamp, pr_error=None, bugs_tab_data=None, images_tab_data=None, index_data=None, jira_cfg=None, status_data=None, diagnostics_text=None, bug_decisions=None, commit_version="unknown", commit_subject="", commit_date="", hidden_data=None, presubmit_flakes=None):
    # The report states its generation time in UTC, and the Last N hours filter counts back
    # from that instant (generated_at). A naive timestamp is already UTC.
    generated = (timestamp if timestamp.tzinfo else timestamp.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
    date_str = generated.strftime("%Y-%m-%d")
    time_str = generated.strftime("%Y-%m-%d %H:%M:%S")
    generated_at = generated.strftime("%Y-%m-%dT%H:%M:%SZ")

    # --- Pre-compute bug matches and metrics for JSON data model ---
    for _ver, _rd in releases_data.items():
        if _rd and _rd.get("issues"):
            for iss in _rd["issues"]:
                if "bug_match" not in iss:
                    iss["bug_match"] = match_issue_to_bugs(
                        iss.get("title", ""), all_bug_candidates)
                _attach_bug_decision(iss, bug_decisions)
                for ajob in iss.get("affected_jobs", []):
                    if "metrics" not in ajob:
                        bid = _extract_build_id(ajob.get("url", ""))
                        if bid:
                            met = _load_job_metrics(bid)
                            if met:
                                ajob["metrics"] = met
                    if "metrics" in ajob:
                        ajob["metrics"] = _metric_transport(ajob["metrics"])

    if pr_data and pr_data.get("prs"):
        for pr_item in pr_data["prs"]:
            for iss in pr_item.get("issues", []):
                if "bug_match" not in iss:
                    iss["bug_match"] = match_issue_to_bugs(
                        iss.get("title", ""), all_bug_candidates)
                _attach_bug_decision(iss, bug_decisions)
                for ajob in iss.get("affected_jobs", []):
                    if "metrics" not in ajob:
                        bid = _extract_build_id(ajob.get("url", ""))
                        if bid:
                            met = _load_job_metrics(bid)
                            if met:
                                ajob["metrics"] = met
                    if "metrics" in ajob:
                        ajob["metrics"] = _metric_transport(ajob["metrics"])

    # --- Build unified data model for client-side rendering ---
    report_data = {
        "component_title": component_title,
        "timestamp": time_str,
        "generated_at": generated_at,
        "commit_version": commit_version,
        "commit_subject": commit_subject,
        "commit_date": commit_date,
        "date": date_str,
        "releases_data": releases_data,
        "pr_data": pr_data,
        "pr_status": pr_status,
        "pr_error": pr_error,
        "bugs_tab_data": bugs_tab_data,
        "images_tab_data": images_tab_data,
        "index_data": index_data,
        "jira_cfg": jira_cfg,
        "status_data": status_data,
        "hidden_data": hidden_data or {},
        "presubmit_flakes": presubmit_flakes,
        "diagnostics_text": diagnostics_text,
        "has_chartjs": bool(_CHARTJS_SRC),
    }
    report_json_str = json.dumps(report_data, default=str, separators=(",", ":"), allow_nan=False)
    safe_report_json = report_json_str.replace("</", "<\\/").replace("<!--", "<\\!--")

    chartjs_tags = f'<script>{_CHARTJS_SRC}</script><script>{_PCP_CHARTS_SRC}</script>' if _CHARTJS_SRC else ''

    return f"""\
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <title>{component_title} CI Doctor Report - {date_str}</title>
    <style>
{CSS}
{_FLAKES_CSS}
    </style>
    <script>{THEME_JS}</script>
    <script>window.REPORT_DATA = {safe_report_json};</script>
</head>
<body>
<div id="loading" style="display:flex;align-items:center;justify-content:center;height:80vh;font-family:sans-serif;color:var(--muted);font-size:1.2em;">Loading report&hellip;</div>
<div class="container" style="display:none">
    <div class="theme-controls" role="group" aria-label="Report theme">
        <button type="button" class="theme-btn" data-theme="light" aria-pressed="false" aria-label="Light theme" title="Light theme">
            <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" aria-hidden="true" focusable="false"><circle cx="12" cy="12" r="4"/><path d="M12 2v2m0 16v2M2 12h2m16 0h2M5 5l1.5 1.5m11 11L19 19M5 19l1.5-1.5m11-11L19 5"/></svg>
        </button>
        <button type="button" class="theme-btn" data-theme="dark" aria-pressed="false" aria-label="Dark theme" title="Dark theme">
            <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false"><path d="M20.5 13A8.5 8.5 0 0 1 11 3.5 8.5 8.5 0 1 0 20.5 13Z"/></svg>
        </button>
        <button type="button" class="theme-btn" data-theme="system" aria-pressed="true" aria-label="System theme" title="System theme">
            <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false"><rect x="3" y="4" width="18" height="13" rx="2"/><path d="M12 17v4m-4 0h8"/></svg>
        </button>
    </div>
    <h1 id="report-title"></h1>
    <p class="timestamp" id="report-timestamp"></p>
    <div id="diagnostics-slot"></div>
    <div id="overview-slot" class="overview-grid"></div>

    <div class="tab-bar">
        <button class="tab-btn active" data-tab="periodics">Periodics</button>
        <button class="tab-btn" data-tab="pull-requests">Pull Requests</button>
        <button class="tab-btn" data-tab="presubmit-flakes">Presubmit Flakes</button>
        <button class="tab-btn" data-tab="bugs">Bugs</button>
        <button class="tab-btn" data-tab="images">Image Health</button>
    </div>
    <div class="filter-bar">
        <input type="text" id="report-filter" placeholder="Filter… (regex: title, root cause, causal chain, job name)" aria-describedby="report-filter-error" aria-invalid="false">
        <span id="report-filter-error" class="filter-error" role="alert" aria-live="polite"></span>
        <span class="filter-count" id="filter-count"></span>
        <span class="export-bar">
            <button class="export-btn" id="export-json" title="Download report data as JSON">Export JSON</button>
            <button class="export-btn" id="export-csv" title="Download issues as CSV">Export CSV</button>
        </span>
    </div>

    <div id="tab-periodics" class="tab-content active"></div>
    <div id="tab-pull-requests" class="tab-content"></div>
    <div id="tab-presubmit-flakes" class="tab-content"></div>
    <div id="tab-bugs" class="tab-content"></div>
    <div id="tab-images" class="tab-content"></div>

    <p>&nbsp;</p><p>&nbsp;</p><p>&nbsp;</p><p>&nbsp;</p>
</div>
{chartjs_tags}
<script>
{JS}
</script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    workdir = None
    releases_arg = None
    component = None
    ignore_keys = set()

    args = sys.argv[1:]
    i = 0
    while i < len(args):
        if args[i] == "--workdir":
            if i + 1 >= len(args):
                print("Error: --workdir requires an argument", file=sys.stderr)
                sys.exit(1)
            workdir = args[i + 1]
            i += 2
        elif args[i] == "--component":
            if i + 1 >= len(args):
                print("Error: --component requires an argument", file=sys.stderr)
                sys.exit(1)
            component = args[i + 1]
            i += 2
        elif args[i] == "--ignore":
            if i + 1 >= len(args):
                print("Error: --ignore requires an argument", file=sys.stderr)
                sys.exit(1)
            ignore_keys = {k.strip() for k in args[i + 1].split(",") if k.strip()}
            i += 2
        elif args[i].startswith("-"):
            print(f"Unknown option: {args[i]}", file=sys.stderr)
            sys.exit(1)
        else:
            releases_arg = args[i]
            i += 1

    if not releases_arg:
        print("Usage: create-report.py --component <component> [--workdir DIR] <release1,release2,...>", file=sys.stderr)
        sys.exit(1)

    if not component:
        print("Error: --component is required", file=sys.stderr)
        sys.exit(1)

    if component not in COMPONENT_TITLES:
        print(f"Error: unsupported component '{component}'. Supported: {', '.join(COMPONENT_TITLES)}", file=sys.stderr)
        sys.exit(1)

    component_title = COMPONENT_TITLES[component]

    releases = [v.strip() for v in releases_arg.split(",") if v.strip()]
    if not releases:
        print("Error: at least one release version is required", file=sys.stderr)
        sys.exit(1)

    if workdir is None:
        workdir = f"/tmp/{component}-ci-claude-workdir.{datetime.now().strftime('%y%m%d')}"

    if not os.path.isdir(workdir):
        print(f"Error: work directory does not exist: {workdir}", file=sys.stderr)
        sys.exit(1)

    files = discover_files(workdir, releases)

    # Jobs the component hides (hidden_jobs.py): listed in the report on
    # request, never part of status_data or its counts. They come from
    # prepare, not analysis, so a release whose only failures are hidden has
    # no summary but still has jobs to list.
    hidden_data = {}
    for version in releases:
        hidden = load_json(files["releases"][version].get("hidden"))
        if isinstance(hidden, list) and hidden:
            hidden_data[version] = hidden
    # Hidden job records are JSON objects; other entries are not counted.
    hidden_counts = {version: sum(1 for job in jobs if isinstance(job, dict))
                     for version, jobs in hidden_data.items()}

    def _hidden_jobs_text(count):
        return f"{count} hidden {'job' if count == 1 else 'jobs'}"

    # Report discovery
    print("Files discovered:")
    found_any = False
    for version in releases:
        entry = files["releases"][version]
        parts = []
        if entry["summary"]:
            parts.append("summary found")
            found_any = True
        else:
            parts.append("summary MISSING")
        parts.append("bug mapping found" if entry["bugs"] else "no bug mapping")
        if hidden_counts.get(version):
            parts.append(_hidden_jobs_text(hidden_counts[version]))
            found_any = True
        print(f"  Release {version}: {', '.join(parts)}")

    pr_entry = files["prs"]
    if pr_entry["summary"] or pr_entry["status"]:
        found_any = True
        parts = []
        if pr_entry["summary"]:
            parts.append("summary found")
        if pr_entry["status"]:
            parts.append("status found")
        parts.append(f'{len(pr_entry["bugs"])} bug mapping files')
        print(f"  PRs: {', '.join(parts)}")
    else:
        print("  PRs: no data")

    if files["bug_results"]:
        print(f"  Bug categorization: {len(files['bug_results'])} result file(s)")

    if not found_any:
        print(f"\nError: no analysis files found in {workdir}", file=sys.stderr)
        sys.exit(1)

    # Load everything via json.load
    releases_data = {}
    bug_data = {}
    _EMPTY_BREAKDOWN = {"build": 0, "test": 0, "infrastructure": 0}
    for version in releases:
        entry = files["releases"][version]
        rdata = load_json(entry["summary"])
        if rdata is None:
            if entry.get("error"):
                rdata = {
                    "total_failed": 0,
                    "issues": [],
                    "breakdown": _EMPTY_BREAKDOWN,
                    "collection_error": entry["error"],
                }
            else:
                # Distinguish "no failures" from "analysis failed" by checking the jobs file
                jobs = load_json(entry["jobs"])
                if jobs is not None and len(jobs) == 0:
                    rdata = {
                        "total_failed": 0,
                        "issues": [],
                        "breakdown": _EMPTY_BREAKDOWN,
                    }
        releases_data[version] = rdata
        bug_data[version] = load_bug_candidates(entry["bugs"])

    status_data = {}
    for version in releases:
        entry = files["releases"][version]
        status_data[version] = load_json(entry.get("status"))

    index_data = {}
    for version in releases:
        index_data[version] = extract_index_image(workdir, version)

    pr_data = load_json(pr_entry["summary"])
    pr_status = load_json(pr_entry["status"])
    pr_error = pr_entry.get("error")

    # Pool all bug candidates from every source for cross-release correlation
    all_bug_candidates = []
    for version in releases:
        all_bug_candidates.extend(bug_data[version])
    for path in pr_entry["bugs"]:
        all_bug_candidates.extend(load_bug_candidates(path))

    # Collect open bugs from mapping files (deduplicated)
    all_open_bugs = []
    seen_open_keys = set()
    bug_file_paths = [files["releases"][v]["bugs"] for v in releases if files["releases"].get(v, {}).get("bugs")]
    bug_file_paths.extend(pr_entry["bugs"])
    for path in bug_file_paths:
        for bug in load_open_bugs(path):
            if bug.get("key") and bug["key"] not in seen_open_keys:
                seen_open_keys.add(bug["key"])
                all_open_bugs.append(bug)

    open_bugs_data = {"date": datetime.now(timezone.utc).strftime("%Y-%m-%d"), "total": len(all_open_bugs), "issues": all_open_bugs} if all_open_bugs else None

    if ignore_keys:
        print(f"  Ignoring {len(ignore_keys)} closed bug(s): {', '.join(sorted(ignore_keys))}")
        if open_bugs_data and open_bugs_data.get("issues"):
            open_bugs_data["issues"] = [b for b in open_bugs_data["issues"] if b.get("key") not in ignore_keys]
            open_bugs_data["total"] = len(open_bugs_data["issues"])
        for version in bug_data:
            for cand in bug_data[version]:
                cand["duplicates"] = [d for d in cand.get("duplicates", []) if d.get("key") not in ignore_keys]

    bugs_tab_data = build_bugs_tab_data(open_bugs_data, bug_data, pr_entry["bugs"], releases_data, pr_data, all_bug_candidates, ignore_keys)

    bugs_dir = os.path.join(workdir, "bugs")
    os.makedirs(bugs_dir, exist_ok=True)
    bugs_summary_path = os.path.join(bugs_dir, "bug-matches-summary.json")
    with open(bugs_summary_path, "w") as f:
        json.dump(bugs_tab_data, f, indent=2)

    # Load container image health data
    images_data = load_images_data(workdir, releases)
    images_tab_data = build_images_tab_data(images_data, releases) if images_data else None

    # Set graphs directory and load Chart.js for rendering
    global _GRAPHS_DIR, _CHARTJS_SRC, _PCP_CHARTS_SRC
    graphs_dir = os.path.join(workdir, "graphs")
    if os.path.isdir(graphs_dir):
        search_dirs = [
            os.path.dirname(os.path.abspath(sys.argv[0])),
            os.path.dirname(os.path.abspath(__file__)),
        ]
        for sdir in search_dirs:
            chartjs_path = os.path.join(sdir, "pcp-graphs", "vendor", "chart.umd.min.js")
            charts_path = os.path.join(sdir, "pcp-graphs", "pcp-charts.js")
            if os.path.isfile(chartjs_path) and os.path.isfile(charts_path):
                with open(chartjs_path) as f:
                    _CHARTJS_SRC = f.read()
                with open(charts_path) as f:
                    _PCP_CHARTS_SRC = f.read()
                _GRAPHS_DIR = graphs_dir
                break
        else:
            print("WARNING: Chart.js or pcp-charts.js not found, "
                  "interactive PCP charts will not render", file=sys.stderr)

    # Read diagnostics
    diagnostics_path = os.path.join(workdir, "diagnostics.txt")
    diagnostics_text = None
    if os.path.isfile(diagnostics_path):
        try:
            with open(diagnostics_path, encoding="utf-8", errors="replace") as f:
                diagnostics_text = f.read()
        except OSError as e:
            print(f"WARNING: could not read {diagnostics_path}: {e}", file=sys.stderr)

    # Load categorization decisions (suggest/linked/skip) from search-bugs.py
    bug_decisions = load_bug_decisions(files["bug_results"])
    if ignore_keys:
        # A linked bug that close-stale-bugs has since closed no longer
        # tracks the failure; drop the stale decision so the report falls
        # back to the suggest affordances for that candidate.
        bug_decisions = {
            sig: dec for sig, dec in bug_decisions.items()
            if not (dec["action"] == "linked" and dec["jira_key"] in ignore_keys)
        }

    # Generate HTML
    timestamp = datetime.now(timezone.utc)
    commit_info = _read_commit_info()
    html_content = generate_html(component_title, releases_data, all_bug_candidates, pr_data, pr_status, timestamp, pr_error, bugs_tab_data, images_tab_data, index_data, COMPONENT_JIRA_CREATE.get(component), status_data=status_data, diagnostics_text=diagnostics_text, bug_decisions=bug_decisions, commit_version=commit_info["sha"], commit_subject=commit_info["subject"], commit_date=commit_info["date"], hidden_data=hidden_data, presubmit_flakes=load_presubmit_flakes(workdir, component))

    output_path = os.path.join(workdir, f"report-{component}-ci-doctor.html")
    with open(output_path, "w", encoding="utf-8") as f:
        f.write(html_content)

    # Summary
    print("\nSummary:")
    print("  Periodics:")
    for version in releases:
        rdata = releases_data[version]
        status = status_data.get(version)
        if rdata and rdata.get("collection_error"):
            print(f"    Release {version}: ERROR - data collection failed")
        elif rdata:
            extra = ""
            if status:
                total = len(status)
                passed = sum(1 for j in status if j.get("status") == "success")
                rate = round(passed / total * 100) if total > 0 else 0
                extra = f" ({passed}/{total} passed, {rate}% pass rate)"
            if hidden_counts.get(version):
                extra += f"; {_hidden_jobs_text(hidden_counts[version])} not analyzed"
            print(f"    Release {version}: {len(rdata.get('issues', []))} "
                  f"{'failure' if len(rdata.get('issues', [])) == 1 else 'failures'} "
                  f"({rdata['total_failed']} producer job/entry associations){extra}")
        else:
            print(f"    Release {version}: no data")
    print("  Pull Requests:")
    if pr_error:
        print("    ERROR - data collection failed")
    elif pr_status:
        pr_total_failed = sum(p.get("failed", 0) for p in pr_status)
        pr_total_pending = sum(p.get("pending", 0) for p in pr_status)
        parts = [f"{len(pr_status)} PRs", f"{pr_total_failed} failed jobs"]
        if pr_total_pending:
            parts.append(f"{pr_total_pending} running")
        print(f"    {', '.join(parts)}")
    elif pr_data and pr_data.get("has_content"):
        print(f"    {len(pr_data['prs'])} PRs with {pr_data['total_failed']} total failed jobs")
    else:
        print("    No PR data")
    print("  Bugs:")
    if bugs_tab_data["jira_query_available"]:
        print(f"    {bugs_tab_data['total_open']} open AI-generated bugs"
              f" ({len(bugs_tab_data['linked'])} linked, {len(bugs_tab_data['unlinked'])} not linked)")
    elif bugs_tab_data["linked"]:
        print(f"    {len(bugs_tab_data['linked'])} linked bugs (JIRA query not available)")
    else:
        print("    No bug data")
    print("  Image Health:")
    if images_tab_data and images_tab_data.get("has_data"):
        for release, rel in sorted(images_tab_data["releases"].items()):
            worst = rel["latest_grade"]
            grade_str = f" (grade {worst})" if worst else ""
            repo_names = ", ".join(r["display_name"] for r in rel["repos"])
            print(f"    Release {release}: {repo_names}{grade_str}")
    else:
        print("    No container image data")
    print(f"\nHTML report generated: {output_path}")


if __name__ == "__main__":
    main()
