// Presubmit Flakes uses the report's DOM helpers and regex worker.
var flakeFailureLabels = {failed: 'Failed', interrupted: 'Interrupted', mixed: 'Mixed'};
var flakeCICategories = {
    ci_step: ['CI step', 'ftype-test'],
    build: ['Build', 'ftype-build'],
    setup: ['Setup', 'severity-medium'],
    infrastructure: ['Infra', 'ftype-infra'],
    teardown: ['Teardown', 'severity-high']
};

function flakeFailureType(items) {
    var types = new Set(items.flatMap(function(item) {
        return item.observations.map(function(obs) { return obs.failure_type; }).filter(Boolean);
    }));
    return types.size > 1 ? 'mixed' : Array.from(types)[0] || '';
}

function flakePhase(obs) {
    return obs.test_phase && (obs.test_scope === 'suite' ? 'Suite ' : 'Test ') + obs.test_phase;
}

function flakesSearchFields(finding, item) {
    return [finding.name, finding.group, finding.scenario, finding.test_case,
        finding.category.replace('_', ' '), (flakeCICategories[finding.category] || [])[0],
        finding.reason, String(item.pr), '#' + item.pr,
        item.job, item.branch, item.architecture, item.architecture === 'unknown' ? 'Not recorded' : '']
        .concat(item.observations.flatMap(function(obs) {
            return [obs.scenario, obs.suite, obs.detail, obs.source, obs.hook, flakePhase(obs),
                flakeFailureLabels[obs.failure_type]]
                .concat((obs.related || []).flatMap(function(related) { return [related.name, related.detail]; }));
        })).filter(Boolean);
}

function renderPresubmitFlakes(parent, data) {
    if (!parent) return null;
    data = data || {scan_status: 'not_collected', evidence_status: 'unavailable',
        window: {}, metrics: {}, test_coverage: {}, findings: []};
    var lvms = data.component === 'lvm-operator';
    var groups = [];
    var applied = {query: '', matches: null};
    function button(text, action, cls) {
        var el = setAttr(h('button', cls || 'export-btn', text), {type: 'button'});
        el.addEventListener('click', action);
        return el;
    }
    function section(title) {
        var heading = h('summary', '', title);
        var body = h('div', 'flake-section-body');
        var el = h('details', 'flake-section section-toggle', [heading, body]);
        parent.appendChild(h('div', 'release-section flake-card', el));
        return {el: el, heading: heading, body: body, title: title};
    }
    function table(headers, classes) {
        var tr = h('tr');
        headers.forEach(function(name) {
            tr.appendChild(setAttr(h('th', '', name), {scope: 'col'}));
        });
        var tbody = h('tbody');
        return {el: h('table', 'data-table flake-table ' + (classes || 'flake-static-table'), [
            h('thead', '', tr), tbody]),
            head: tr, body: tbody};
    }
    function wrap(tbl) { return h('div', 'flake-table-scroll', tbl.el); }
    function textCell(value) { return h('td', '', value == null || value === '' ? '—' : String(value)); }
    function countCell(value) {
        var cell = textCell(value);
        cell.className = 'num' + (value === 0 ? ' summary-zero' : value == null ? ' summary-na' : '');
        return cell;
    }
    function detailLink(url, name) {
        return url ? setAttr(makeLink(url, name, '', '_blank'), {rel: 'noopener noreferrer'}) : null;
    }
    function addLink(cell, url, name) {
        if (!url) return;
        if (cell.children.length) cell.appendChild(document.createTextNode(' · '));
        cell.appendChild(detailLink(url, name));
    }
    function artifactLabel(url) {
        if (/\/(lvms-(sno|mno)-integration-test|e2e-test(?:-aws)?)\/build-log\.txt$/.test(url)) return 'Ginkgo';
        if (/\.xml$/.test(url)) return 'JUnit';
        if (/\/ci-operator\.log$/.test(url)) return 'CI operator log';
        return 'Artifact';
    }
    function message(detail) {
        if (!detail || detail.length <= 120) return h('span', 'flake-failure-message', detail || '—');
        return h('details', 'flake-message', [
            h('summary', '', detail.slice(0, 120) + '…'), h('pre', '', detail)
        ]);
    }
    function evidenceTable(items, isTest) {
        var showScenario = isTest && !lvms;
        var columns = ['PR', 'Branch', 'Job'];
        if (showScenario) columns.push('Scenario');
        columns.push('Architecture');
        var result = table(columns.concat(['Failure message', 'Evidence']));
        items.forEach(function(item) {
            var links = h('td');
            addLink(links, item.prow_url, 'Prow');
            var scenarios = new Set(item.observations.map(function(obs) { return obs.scenario; }).filter(Boolean));
            var artifacts = new Map(item.observations.map(function(obs) { return [obs.artifact_url, obs.scenario]; }));
            artifacts.forEach(function(scenario, url) {
                addLink(links, url, artifactLabel(url) + (showScenario && scenarios.size > 1 && scenario ? ' (' + scenario + ')' : ''));
            });
            new Set(item.observations.flatMap(function(obs) { return obs.passing_artifacts || []; }))
                .forEach(function(url) { addLink(links, url, 'Pass evidence'); });
            new Set(item.observations.map(function(obs) { return obs.override_url; }).filter(Boolean))
                .forEach(function(url) { addLink(links, url, 'Job override'); });
            var cells = [
                h('td', '', detailLink(item.pr_url, '#' + item.pr)), textCell(item.branch),
                textCell(item.job)
            ];
            if (showScenario) {
                cells.push(scenarios.size ? h('td', '', Array.from(scenarios).sort().map(function(scenario) {
                    return h('code', 'scenario-chip', scenario);
                })) : textCell(''));
            }
            cells.push(textCell(item.architecture === 'unknown' ? 'Not recorded' : item.architecture));
            cells.push(h('td', '', item.observations.map(function(obs) {
                var label = showScenario && scenarios.size > 1 && obs.scenario ? obs.scenario + ': ' : '';
                var location = [flakePhase(obs), obs.hook, obs.source].filter(Boolean).join(' — ');
                var related = obs.related && obs.related.length ? h('details', 'flake-message', [
                    h('summary', '', (obs.test_scope === 'suite' ? 'Affected tests (' : 'Related errors (')
                        + obs.related.length + ')'),
                    h('ul', '', obs.related.map(function(error) {
                        return h('li', '', [
                            error.name, error.detail && error.detail !== obs.detail ? h('div', '', message(error.detail)) : null,
                            error.artifact_url && error.artifact_url !== obs.artifact_url
                                ? detailLink(error.artifact_url, 'Artifact') : null
                        ]);
                    }))
                ]) : null;
                return h('div', '', [label, message(obs.detail),
                    location ? h('div', '', h('code', '', location)) : null, related]);
            })), links);
            result.body.appendChild(h('tr', '', cells));
        });
        return wrap(result);
    }
    var scan = data.scan_status;
    var coverage = data.evidence_status;
    var status = scan === 'not_collected' ? 'Flake Hunter not run'
        : scan === 'unavailable' ? 'Data unavailable'
        : scan === 'partial' ? 'Partial scan'
        : data.no_attempts ? 'No presubmit attempts found'
        : data.no_failures ? 'No presubmit failures found'
        : coverage === 'unavailable' ? 'Job history available; failure details unavailable'
        : data.comparison_status === 'unavailable' ? 'Pass evidence unavailable; run a fresh scan'
        : !data.findings.length ? 'No flake candidates verified' : '';
    var badge = data.no_failures ? 'badge-ok'
        : data.no_attempts || scan === 'not_collected' || scan === 'unavailable' ? 'badge-nodata' : 'badge-issues';
    function timestamp(value) { return value.replace('T', ' ').replace(/Z$/, ''); }
    function summaryTile(metric, label, notes) {
        var count = data.metrics[metric];
        var detail = [];
        notes.forEach(function(pair) {
            var value = data.metrics[pair[0]];
            if (value == null) return;
            if (detail.length) detail.push(' · ');
            detail.push(h('span', '', [
                h('strong', value > 0 ? pair[2] : '', String(value)), ' ' + pair[1]
            ]));
        });
        var complete = metric === 'failed_builds' && count > 0 && count === data.metrics.complete_builds;
        return h('div', 'overview-card', [
            h('div', complete ? 'number status-pass' : 'number', count == null ? '—' : String(count)),
            h('div', 'label', label),
            detail.length ? h('div', 'summary-note', detail) : null
        ]);
    }
    var overview = h('div', 'overview-grid flake-summary-grid', [
        summaryTile('merged_prs', 'Merged PRs', [['affected_prs', 'affected', 'flake-summary-warn']]),
        summaryTile('presubmit_attempts', 'Presubmit runs', [['failed_attempts', 'failed', 'status-fail']]),
        summaryTile('failed_builds', 'Failed runs inspected', [
            ['complete_builds', 'complete', 'status-pass'], ['partial_builds', 'partial', 'flake-summary-warn'],
            ['unavailable_builds', 'unavailable', 'flake-summary-warn']
        ])
    ]);
    parent.appendChild(h('div', 'release-section flake-card', [
        h('div', 'release-header toc-header', [
            h('h2', '', 'Presubmit Summary'),
            data.window.start && data.window.end
                ? h('span', 'timestamp', timestamp(data.window.start) + ' — ' + timestamp(data.window.end) + ' UTC') : null
        ]),
        status ? h('p', '', h('span', 'badge ' + badge, status)) : null,
        data.comparison_status === 'partial'
            ? h('p', 'summary-note', 'Some comparison artifacts were unavailable or unreadable.') : null,
        data.notice ? h('p', 'summary-note', data.notice) : null,
        h('p', 'summary-note flake-scan-scope',
            'Covers PRs merged during the selected period, across all authors and target branches. '
            + 'Includes presubmit runs from all revisions of those PRs.'),
        overview
    ]));

    var countsColumns = [['builds', 'Failed runs'], ['prs', 'PRs'], ['branches', 'Branches']];
    var testColumns = (lvms ? [['test_case', 'Test case'], ['name', 'Test']]
        : [['name', 'Test']]).concat(countsColumns);
    function addGroup(title, type, columns, description) {
        var group = section(title);
        group.type = type;
        group.columns = columns.concat(countsColumns);
        group.sort = null;
        group.rows = [];
        group.findings = data.findings.map(function(finding, id) {
            return {finding: finding, id: id};
        }).filter(function(entry) { return (entry.finding.category === 'test') === (type === 'test'); });
        group.recurring = setAttr(h('input'), {type: 'checkbox'});
        group.recurring.addEventListener('change', function() { refresh(applied); });
        group.body.appendChild(h('p', 'summary-note flake-section-note', description));
        if (group.findings.length) {
            group.body.appendChild(h('label', 'filter-toggle', [group.recurring, 'Recurring across multiple PRs']));
        }
        group.results = h('div', 'flake-results');
        group.body.appendChild(group.results);
        group.openRows = new Set();
        group.el.addEventListener('toggle', function() { if (group.el.open && !group.results.children.length) render(group); });
        groups.push(group);
    }
    addGroup('Test Failures', 'test', [['name', lvms ? 'Functional area' : 'Scenario family'], ['tests', 'Tests']],
        'A test appears here if it both failed and passed in the same CI job'
        + (lvms ? '' : ' and scenario') + ' without a code change. '
        + 'A failed test can also appear if someone overrode the job instead of getting a passing result.'
        + ' Shared test-suite setup and teardown failures also appear here.');
    addGroup('CI Failures', 'ci', [['category', 'Category'], ['name', 'Failure'], ['reason', 'Reason']],
        'This section is about the CI job itself: building, setting up, running, or cleaning up. '
        + 'A failure appears here if the same step also worked without a code change, '
        + 'if a retry got past the failed setup, or if someone overrode the failed job. Related errors are grouped.');

    function cellValue(row, key) {
        if (key === 'category') return flakeCICategories[row.finding.category][0];
        if (key === 'test_case') return row.finding[key] || '';
        return row[key] == null ? row.finding[key] || '' : row[key];
    }
    function emptyText(group) {
        if (scan === 'not_collected') return 'Flake Hunter was not run for this report.';
        if (scan === 'unavailable') return 'Presubmit data unavailable.';
        if (data.no_attempts) return 'No presubmit attempts found.';
        if (data.no_failures) return 'No presubmit failures found.';
        if (coverage === 'unavailable') return 'Failure details unavailable.';
        if (group.total) return 'No matching findings.';
        if (group.type !== 'ci' && !data.test_coverage.available && !data.test_coverage.partial) {
            return 'Test results unavailable for the inspected builds.';
        }
        var text = group.type === 'test' ? 'No test flake candidates identified.' : 'No CI flake candidates identified.';
        if (group.type !== 'ci' && (data.test_coverage.unavailable || data.test_coverage.partial)) {
            return text + ' Some builds have incomplete or unavailable test results.';
        }
        return text;
    }
    function render(group) {
        group.results.textContent = '';
        if (!group.rows.length) {
            group.results.appendChild(h('p', 'summary-note', emptyText(group)));
            return;
        }
        var sort = group.sort || {key: 'builds', direction: -1};
        var t = table(group.columns.map(function(col) { return col[1]; }), 'summary-table');
        group.columns.forEach(function(col, i) {
            var key = col[0], numeric = ['prs', 'builds', 'tests', 'test_case'].includes(key);
            var th = t.head.children[i];
            if (key === 'category') th.classList.add('flake-badge-cell');
            if (key === 'builds') {
                th.setAttribute('title', 'Distinct failed Prow runs with this finding. A run can appear in multiple rows.');
            }
            th.textContent = '';
            if (sort.key === key) {
                th.setAttribute('aria-sort', sort.direction === 1 ? 'ascending' : 'descending');
                th.classList.add(sort.direction === 1 ? 'sort-asc' : 'sort-desc');
            }
            th.appendChild(button(col[1], function() {
                group.sort = {key: key, direction: sort.key === key ? -sort.direction : numeric ? -1 : 1};
                render(group);
                var replacement = group.results.querySelectorAll('.flake-sort')[i];
                if (replacement && replacement.focus) replacement.focus();
            }, 'flake-sort'));
        });
        var rows = group.rows.slice().sort(function(a, b) {
            var key = sort.key;
            var x = cellValue(a, key), y = cellValue(b, key);
            var order = ['prs', 'builds', 'tests'].includes(key) ? x - y
                : key === 'test_case' && x && y ? Number(x) - Number(y)
                : String(x).localeCompare(String(y));
            return sort.direction * order || b.builds - a.builds || b.prs - a.prs
                || a.finding.name.localeCompare(b.finding.name) || String(a.id).localeCompare(String(b.id));
        });
        rows.forEach(function(row) {
            var detailsId = 'flake-evidence-' + row.id;
            var detail = setAttr(h('tr', 'detail-row flake-detail-row'), {id: detailsId});
            var content = setAttr(h('td'), {colspan: group.columns.length});
            detail.appendChild(content);
            var toggle = setAttr(button(row.finding.name, function() {
                if (group.openRows.has(row.id)) group.openRows.delete(row.id);
                else group.openRows.add(row.id);
                showDetails();
            }, 'flake-title'), {'aria-controls': detailsId});
            function showDetails() {
                var open = group.openRows.has(row.id);
                toggle.setAttribute('aria-expanded', String(open));
                detail.hidden = !open;
                if (open && !content.children.length) {
                    if (row.tests) {
                        row.nested.results = content;
                        render(row.nested);
                    } else {
                        content.appendChild(evidenceTable(row.evidence, row.finding.category === 'test'));
                    }
                }
            }
            t.body.appendChild(h('tr', '', group.columns.map(function(col) {
                var key = col[0], value = cellValue(row, key);
                if (key === 'name') return h('td', 'col-title', toggle);
                if (key === 'category') {
                    var style = flakeCICategories[row.finding.category][1];
                    return h('td', 'flake-badge-cell', h('span', 'ftype-badge flake-badge ' + style, value));
                }
                if (['builds', 'prs', 'tests'].includes(key)) return countCell(value);
                return textCell(value);
            })));
            t.body.appendChild(detail);
            showDetails();
        });
        group.results.appendChild(wrap(t));
    }
    // Family rows are presentation only. Exports still contain individual
    // tests and their evidence, including the original scenario and suite.
    var familyStates = new Map();
    var allFamilies = new Set(groups[0].findings.map(function(entry) { return entry.finding.group; }));
    function counts(items) {
        return {prs: new Set(items.map(function(item) { return item.pr; })).size,
            builds: new Set(items.map(function(item) { return item.prow_url; })).size,
            branches: Array.from(new Set(items.map(function(item) { return item.branch; }).filter(Boolean))).sort().join(', ')};
    }
    function byFamily(rows, recurringOnly) {
        var families = new Map();
        rows.forEach(function(row) {
            var name = row.finding.group;
            if (!families.has(name)) families.set(name, []);
            families.get(name).push(row);
        });
        var result = [];
        families.forEach(function(tests, name) {
            var metrics = counts(tests.flatMap(function(test) { return test.evidence; }));
            if (recurringOnly && metrics.prs < 2) return;
            if (!familyStates.has(name)) {
                familyStates.set(name, {id: 'family-' + familyStates.size, columns: testColumns,
                    openRows: new Set(), sort: null});
            }
            var nested = familyStates.get(name);
            nested.rows = tests;
            result.push(Object.assign({finding: {name: name}, id: nested.id, tests: tests.length, nested: nested}, metrics));
        });
        return result;
    }
    function refresh(filter) {
        applied = filter;
        function groupRows(group) {
            var rows = [];
            group.findings.forEach(function(entry) {
                var finding = entry.finding;
                var items = finding.evidence.filter(function(item) {
                    return !filter.matches ||
                        flakesSearchFields(finding, item).some(function(text) {
                            return filter.matches.has(text);
                        });
                });
                var failureType = flakeFailureType(items);
                if (!items.length) return;
                var metrics = counts(items);
                if (group.type === 'ci' && group.recurring.checked && metrics.prs < 2) return;
                rows.push(Object.assign({finding: finding, evidence: items, id: entry.id,
                    failure_type: failureType}, metrics));
            });
            return rows;
        }
        groups.forEach(function(group) {
            var rows = groupRows(group);
            group.total = group.type === 'test' ? allFamilies.size : group.findings.length;
            group.rows = group.type === 'test' ? byFamily(rows, group.recurring.checked) : rows;
            group.heading.textContent = group.title + ' (' + group.rows.length
                + (group.total === group.rows.length ? '' : ' / ' + group.total) + ')';
            group.results.textContent = '';
            if (group.el.open) render(group);
        });
    }
    return {
        refresh: refresh,
        exportFindings: function() {
            return groups.flatMap(function(group) {
                var rows = group.type === 'test' ? group.rows.flatMap(function(row) { return row.nested.rows; }) : group.rows;
                return rows.map(function(row) {
                    return Object.assign({}, row.finding, {evidence: row.evidence,
                        failure_type: row.failure_type || null, affected_pr_count: row.prs, failed_run_count: row.builds});
                });
            });
        }
    };
}
