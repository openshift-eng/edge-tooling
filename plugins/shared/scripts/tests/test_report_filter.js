const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const {Worker: ThreadWorker} = require('node:worker_threads');

async function main() {

function descendants(element) {
    return element.children.flatMap(child => [child, ...descendants(child)]);
}
function matches(element, token) {
    const attributes = [...token.matchAll(/\[([^=\]]+)(?:="([^"]*)")?\]/g)];
    if (!attributes.every(([, name, value]) => element.hasAttribute(name) &&
        (value === undefined || element.getAttribute(name) === value))) return false;
    token = token.replace(/\[[^\]]*\]/g, '');
    const tag = token.match(/^[a-z][\w-]*/i);
    const id = token.match(/#([\w-]+)/);
    const classes = [...token.matchAll(/\.([\w-]+)/g)];
    return (!tag || element.tag === tag[0]) && (!id || element.id === id[1]) &&
        classes.every(([, name]) => element.classList.contains(name));
}
function select(root, selector) {
    return descendants(root).filter(element => selector.split(',').some(group => {
        const tokens = group.trim().split(/\s+/);
        if (!matches(element, tokens.pop())) return false;
        let ancestor = element.parent;
        while (tokens.length) {
            const token = tokens.pop();
            while (ancestor && !matches(ancestor, token)) ancestor = ancestor.parent;
            if (!ancestor) return false;
            ancestor = ancestor.parent;
        }
        return true;
    }));
}
class Element {
    constructor(tag) {
        this.tag = tag;
        this.children = [];
        this.attributes = {};
        this.style = {};
        this.listeners = {};
        this.dataset = {};
        this.nodeType = 1;
        this.text = '';
        this.className = '';
        this.value = '';
        this.checked = false;
        this.classList = {
            contains: name => this.className.split(' ').includes(name),
            add: (...names) => { this.className = [...new Set([...this.className.split(' ').filter(Boolean), ...names])].join(' '); },
            remove: (...names) => { this.className = this.className.split(' ').filter(name => !names.includes(name)).join(' '); },
            toggle: (name, force) => {
                const enabled = force === undefined ? !this.classList.contains(name) : force;
                this.classList[enabled ? 'add' : 'remove'](name);
            }
        };
    }
    appendChild(child) {
        if (child.parent) child.parent.removeChild(child);
        child.parent = this;
        this.children.push(child);
        return child;
    }
    removeChild(child) {
        const index = this.children.indexOf(child);
        if (index === -1) throw new Error('Cannot remove a non-child element');
        this.children.splice(index, 1);
        child.parent = null;
        return child;
    }
    setAttribute(name, value) { this.attributes[name] = String(value); }
    getAttribute(name) { return this.attributes[name] ?? this[name] ?? null; }
    hasAttribute(name) { return this.getAttribute(name) !== null; }
    addEventListener(name, handler) { (this.listeners[name] ||= []).push(handler); }
    dispatch(name) { (this.listeners[name] || []).forEach(handler => handler.call(this, {target: this, currentTarget: this})); }
    click() { this.dispatch('click'); }
    querySelectorAll(selector) { return select(this, selector); }
    querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
    closest(selector) { return matches(this, selector) ? this : this.parent?.closest(selector) || null; }
    scrollIntoView() {}
    get cells() { return this.children; }
    get nextElementSibling() { return this.parent?.children[this.parent.children.indexOf(this) + 1] || null; }
    set textContent(text) {
        this.text = String(text);
        this.children.forEach(child => { child.parent = null; });
        this.children = [];
    }
    get textContent() { return this.text + this.children.map(child => child.textContent).join(''); }
}

function testElementParentage() {
    const parent = new Element('div');
    const oldChild = new Element('span');
    const oldSibling = new Element('span');
    const descendant = new Element('b');
    oldChild.appendChild(descendant);
    parent.appendChild(oldChild);
    parent.appendChild(oldSibling);
    parent.textContent = 'replacement';
    const newChild = new Element('i');
    parent.appendChild(newChild);
    const destination = new Element('div');
    destination.appendChild(oldChild);
    assert.deepEqual(parent.children, [newChild]);
    assert.equal(parent.textContent, 'replacement');
    assert.equal(newChild.parent, parent);
    assert.equal(oldChild.parent, destination);
    assert.equal(oldSibling.parent, null);
    assert.deepEqual(destination.children, [oldChild]);
    assert.equal(descendant.parent, oldChild);
    assert.deepEqual(oldChild.children, [descendant]);
    assert.equal(parent.appendChild(oldSibling), oldSibling);
    assert.deepEqual(parent.children, [newChild, oldSibling]);
    assert.equal(oldSibling.parent, parent);
    assert.equal(destination.appendChild(newChild), newChild);
    assert.deepEqual(parent.children, [oldSibling]);
    assert.deepEqual(destination.children, [oldChild, newChild]);
    assert.equal(newChild.parent, destination);
    assert.equal(destination.appendChild(oldChild), oldChild);
    assert.deepEqual(destination.children, [newChild, oldChild]);
    assert.equal(oldChild.parent, destination);
    assert.throws(() => parent.removeChild(newChild), /non-child/);
    assert.deepEqual(parent.children, [oldSibling]);
    assert.deepEqual(destination.children, [newChild, oldChild]);
    assert.equal(newChild.parent, destination);
    assert.throws(() => destination.removeChild(oldSibling), /non-child/);
    assert.deepEqual(destination.children, [newChild, oldChild]);
    assert.equal(oldSibling.parent, parent);
    assert.equal(parent.removeChild(oldSibling), oldSibling);
    assert.equal(oldSibling.parent, null);
    assert.deepEqual(parent.children, []);
    assert.throws(() => parent.removeChild(oldSibling), /non-child/);
    assert.deepEqual(parent.children, []);
    console.log('PASS Element parentage: text clearing detaches children, reuse preserves siblings, reparenting and non-child removal');
}
testElementParentage();

// A fixed old report day: the Last N hours window counts back from the embedded generation
// instant, so the fixtures never depend on the clock running the test.
const reportDay = '2021-06-15';
const generatedAt = reportDay + 'T18:00:00Z';
const oldDay = '2020-01-01';
function affected(name, suffix, date = reportDay) { return {name, url: 'https://example.invalid/' + suffix, date}; }
function issue(number, title, jobs, extra = {}) {
    return {number, title, affected_jobs: jobs, job_count: jobs.length, severity: 'HIGH', failure_type: 'test', ...extra};
}
function release(issues) {
    return {issues, total_failed: issues.reduce((total, entry) => total + entry.job_count, 0), breakdown: {build: 0, test: issues.length, infrastructure: 0}};
}
const addIssue = issue(1, 'add capability', [affected('repeated-job', 'current'), affected('legacy-job', 'old', oldDay)], {
    root_cause: 'rootneedle', causal_chain: [null, {cause: 'chaincause', evidence: 'chainevidence', quote: 'chainquote'}],
    severity: 'SEVERITY_ONLY', failure_type: 'TYPE_ONLY', next_steps: 'REMEDIATION_ONLY', scenarios: ['SCENARIO_ONLY'],
    bug_match: {duplicates: [{key: 'BUG_ONLY', summary: 'bug-only description', status: 'New'}]},
});
const issues = [addIssue, issue(2, 'remove capability', [affected('other-job', 'other')]), issue(3, 'historical', [affected('past-job', 'past', oldDay)]),
    issue(4, 'separate run', [affected('repeated-job', 'rival')], {root_cause: 'rivalneedle'})];
const crossIssue = issue(1, 'cross release', [affected('repeated-job', 'cross')], {root_cause: 'crossneedle', severity: 'CRITICAL'});
function status(job) {
    const iso = job.date.substring(0, 10) + 'T12:00:00Z';
    const finished = job.name === 'repeated-job' ? iso : String(Date.parse(iso) / 1000);
    return {job: job.name, url: job.url, finished, duration: '60', status: 'failure'};
}
const periodicJobs = issues.flatMap(entry => entry.affected_jobs).map(status);
periodicJobs.push(status(affected('passing-job', 'passing')));
periodicJobs.push(status({...affected('repeated-job', 'missing'), url: undefined}));
const data = {
    component_title: 'Probe', timestamp: reportDay + ' 18:00:00', generated_at: generatedAt, date: reportDay, commit_version: 'probe', commit_subject: '<subject>', commit_date: reportDay,
    releases_data: {'4.20': release(issues), '4.21': release([crossIssue])},
    status_data: {'4.20': periodicJobs, '4.21': crossIssue.affected_jobs.map(status)},
    pr_data: {has_content: true, prs: [{number: 7, title: 'PR', failed: 1, issues: [issue(1, 'add PR capability', [affected('pr-only-job', 'pr', oldDay)])]}]},
    bugs_tab_data: {linked: [{key: 'BUG_ONLY', summary: 'add hidden bug', status: 'New'}], unlinked: [], jira_query_available: false},
};
const originalFilterData = JSON.parse(JSON.stringify(data));
const finishedTests = process.argv[6] === '--finished-tests' ? require('./test_report_finished.js')(data, reportDay, release) : null;
const body = new Element('body');
const document = {
    body, createElement: tag => new Element(tag),
    createTextNode: text => Object.assign(new Element('#text'), {textContent: text}),
    getElementById: id => descendants(body).find(element => element.id === id) || null,
    querySelectorAll: selector => select(body, selector),
    querySelector: selector => select(body, selector)[0] || null,
    addEventListener() {},
};
function skeleton(tag, id, cls, parent = body) {
    const element = new Element(tag);
    element.id = id;
    element.className = cls || '';
    parent.appendChild(element);
    return element;
}
const container = skeleton('div', 'container', 'container');
['report-title', 'report-timestamp', 'diagnostics-slot', 'overview-slot', 'loading', 'filter-count', 'report-filter', 'report-filter-error', 'export-json', 'export-csv'].forEach(id => skeleton('div', id, '', container));
const reportHTML = fs.readFileSync(process.argv[5], 'utf8');
const jobsTableTests = process.argv[6] === '--jobs-table-tests' ? require('./test_report_jobs_table.js')(data, reportHTML, process.argv[7]) : null;
const recentTests = process.argv[6] === '--recent-tests' ? require('./test_report_recent.js')(data, reportHTML) : null;
const hiddenJobsTests = process.argv[6] === '--hidden-jobs-tests' ? require('./test_report_hidden_jobs.js')(data, reportHTML, process.argv[7]) : null;
assert(!reportHTML.includes('id="filter-regex"'));
assert.equal(document.getElementById('filter-regex'), null);
['periodics', 'pull-requests', 'bugs', 'images'].forEach((tab, index) => {
    const button = skeleton('button', 'button-' + tab, 'tab-btn' + (index ? '' : ' active'), container);
    button.setAttribute('data-tab', tab);
    skeleton('div', 'tab-' + tab, 'tab-content' + (index ? '' : ' active'), container);
});
const downloads = [];
const handlers = {};
const location = {hash: '', href: 'https://example.invalid/report'};
const context = vm.createContext({
    document, window: {REPORT_DATA: data, addEventListener: (event, callback) => {handlers[event] = callback;}},
    location, navigator: {}, setTimeout: (callback, delay) => delay === 1000 ? setTimeout(callback, delay) : (callback(), 1), clearTimeout, requestAnimationFrame: callback => callback(),
    Blob: class {constructor(parts) {this.content = parts.join('');}}, URL: {createObjectURL(blob) {downloads.push(blob); return 'blob:test';}, revokeObjectURL() {}},
    Worker: class {
        constructor() {
            this.thread = new ThreadWorker("const {parentPort} = require('node:worker_threads'); global.self = {postMessage: data => parentPort.postMessage(data)}; parentPort.on('message', data => self.onmessage({data}));" + downloads.at(-1).content, {eval: true});
            this.thread.on('message', data => this.onmessage?.({data}));
            this.thread.on('error', error => this.onerror?.(error));
        }
        postMessage(data) { this.thread.postMessage(data); }
        terminate() { this.thread.terminate(); }
    },
    alert() {alerts++;}
});
let alerts = 0;
const renderer = fs.readFileSync(process.argv[2], 'utf8');
const rendererEnd = renderer.lastIndexOf('} catch (error)');
const testExports = 'window.reportTest = {data: D, renderOverview, renderPeriodics, renderPRs, renderBugLinks, applyReportFilter, get appliedFilter() { return appliedFilter; }, get pendingRegex() { return pendingRegex; }};\n';
vm.runInContext(renderer.slice(0, rendererEnd) + testExports + renderer.slice(rendererEnd), context);
const reportTest = context.window.reportTest;
function assertFailureHeaders(parent) {
    parent.querySelectorAll('.issues-table').forEach(table => {
        assert(!table.classList.contains('data-table'));
        const headers = table.querySelectorAll('thead th');
        assert.deepEqual(headers.map(header => header.textContent), ['Severity', 'Type', 'Failure', 'Jobs', 'Link']);
        headers.forEach(header => {
            assert.equal(header.getAttribute('scope'), 'col');
            assert.equal((header.listeners.click || []).length, 0);
        });
        const rows = table.querySelectorAll('tbody tr');
        assert.equal(rows.length, table.querySelectorAll('.issue-row').length * 2);
        rows.forEach((row, index) => {
            if (index % 2 === 0) {
                assert(row.classList.contains('issue-row'));
                assert.equal(row.cells.length, headers.length);
                assert.equal(row.cells[0].textContent, (row.reportIssue.severity || 'UNKNOWN').toUpperCase());
                assert.equal(row.cells[2].textContent, row.reportIssue.title);
                assert.equal(row.cells[3].textContent, `${row.reportIssue.job_count} ${row.reportIssue.job_count === 1 ? 'job' : 'jobs'}`);
                const detail = row.nextElementSibling;
                row.cells[2].click(); assert(detail.classList.contains('show'));
                row.cells[2].click(); assert(!detail.classList.contains('show'));
            } else {
                assert(row.classList.contains('detail-row'));
                assert.equal(row.cells.length, 1);
                assert.equal(row.cells[0].colSpan, headers.length);
            }
        });
    });
}
assertFailureHeaders(document.getElementById('tab-periodics'));
assertFailureHeaders(document.getElementById('tab-pull-requests'));
if (finishedTests) {
    await finishedTests({document, reportTest});
    return;
}
if (jobsTableTests) {
    await jobsTableTests({document, reportTest});
    return;
}
if (recentTests) {
    await recentTests({document, reportTest});
    return;
}
if (hiddenJobsTests) {
    await hiddenJobsTests({document, reportTest});
    return;
}
assert(document.querySelector('#tab-periodics .issues-table'));
assert(document.querySelector('#tab-pull-requests .issues-table'));
console.log('PASS failure headers: periodic and PR semantic columns, aligned cells, detail spans, expansion and no added sorting');
const input = document.getElementById('report-filter');
const counts = () => document.getElementById('filter-count').textContent;
const visible = selector => document.querySelectorAll(selector).filter(row => row.style.display !== 'none');
const query = text => {input.value = text; input.dispatch('input');};
async function filterQuery(text) {
    query(text);
    const deadline = Date.now() + 5000;
    while (reportTest.pendingRegex) {
        assert(Date.now() < deadline, 'filter did not settle');
        await new Promise(resolve => setTimeout(resolve, 5));
    }
}
const visibleJobUrls = () => visible('#tab-periodics .job-row').map(row => row.reportJob.url).sort();
assert.equal(document.getElementById('filter-regex'), null);
assert.equal(reportTest.appliedFilter.query, '');
const crossBadge = document.querySelector('.release-badge[data-release="4.21"]');
assert(crossBadge.classList.contains('badge-critical'));
const jobTotal = periodicJobs.length + 1;
const failureTotal = issues.length + 1;
assert.equal(counts(), `Jobs: ${jobTotal}/${jobTotal}, Failures: ${failureTotal}/${failureTotal}`);
await filterQuery('add');
assert.equal(counts(), `Jobs: ${addIssue.affected_jobs.length}/${jobTotal}, Failures: 1/${failureTotal}`);
assert.equal(visible('#tab-periodics .issue-row').length, 1);
for (const forbidden of ['SEVERITY_ONLY', 'BUG_ONLY', 'bug-only description', 'REMEDIATION_ONLY', 'SCENARIO_ONLY', 'TYPE_ONLY']) {
    await filterQuery(forbidden);
    assert.equal(counts(), `Jobs: 0/${jobTotal}, Failures: 0/${failureTotal}`, forbidden);
    document.getElementById('export-json').click();
    assert.equal(JSON.parse(downloads.at(-1).content).issues.length, 0, forbidden);
    const beforeCsv = downloads.length;
    document.getElementById('export-csv').click();
    assert.equal(downloads.length, beforeCsv, forbidden);
}
for (const term of ['rootneedle', 'chaincause', 'chainevidence', 'chainquote', '  ROOTNEEDLE  ']) {
    await filterQuery(term);
    assert.equal(counts(), `Jobs: 2/${jobTotal}, Failures: 1/${failureTotal}`, term);
    assert.deepEqual(visibleJobUrls(), addIssue.affected_jobs.map(job => job.url).sort(), term);
}
await filterQuery('rivalneedle');
assert.deepEqual(visibleJobUrls(), [issues[3].affected_jobs[0].url]);
await filterQuery('crossneedle');
assert.deepEqual(visibleJobUrls(), [crossIssue.affected_jobs[0].url]);
assert(crossBadge.classList.contains('badge-critical'));
await filterQuery('rootneedle');
assert(crossBadge.classList.contains('badge-ok'));
await filterQuery('other-job');
assert.equal(counts(), `Jobs: 1/${jobTotal}, Failures: 1/${failureTotal}`);
await filterQuery('legacy-job');
assert.equal(counts(), `Jobs: 1/${jobTotal}, Failures: 1/${failureTotal}`);
await filterQuery('repeated-job');
assert.equal(counts(), `Jobs: ${periodicJobs.filter(job => job.job === 'repeated-job').length + 1}/${jobTotal}, Failures: 3/${failureTotal}`);
await filterQuery('passing-job');
assert.equal(counts(), `Jobs: 1/${jobTotal}, Failures: 0/${failureTotal}`);
await filterQuery('does-not-match');
assert.equal(visible('#tab-periodics .detail-row').length, 0);
await filterQuery('');
assert.equal(visible('#tab-periodics .detail-row').length, failureTotal);
assert.equal(counts(), `Jobs: ${jobTotal}/${jobTotal}, Failures: ${failureTotal}/${failureTotal}`);
const recentToggle = document.getElementById('filter-recent');
recentToggle.checked = true;
recentToggle.dispatch('change');
// Last 24 hours of a report generated at 18:00 UTC: the reportDay noon runs, never oldDay.
const finishedTime = job => /^\d+$/.test(job.finished) ? Number(job.finished) * 1000 : Date.parse(job.finished);
const inLastDay = job => finishedTime(job) >= Date.parse(generatedAt) - 24 * 3600000 && finishedTime(job) <= Date.parse(generatedAt);
const dayJobs = periodicJobs.filter(inLastDay).length + 1;
const dayFailures = issues.filter(entry => entry.affected_jobs.some(job => inLastDay(periodicJobs.find(run => run.url === job.url)))).length + 1;
assert.deepEqual([dayJobs, dayFailures], [6, 4]);
await filterQuery('add');
assert.equal(counts(), `Jobs: 1/${dayJobs}, Failures: 1/${dayFailures}`);
await filterQuery('legacy-job');
assert.equal(counts(), `Jobs: 0/${dayJobs}, Failures: 0/${dayFailures}`);
await filterQuery('rootneedle');
assert.equal(counts(), `Jobs: 1/${dayJobs}, Failures: 1/${dayFailures}`);
await filterQuery('add');
document.getElementById('button-pull-requests').click();
assert.equal(counts(), 'Failures: 1/1');
document.getElementById('button-bugs').click();
assert.equal(counts(), '');
assert.equal(visible('#tab-bugs tbody tr').length, 1);
document.getElementById('button-images').click();
assert.equal(counts(), '');
document.getElementById('button-periodics').click();
assert.equal(counts(), `Jobs: 1/${dayJobs}, Failures: 1/${dayFailures}`);
recentToggle.checked = false;
recentToggle.dispatch('change');
assert.equal(counts(), `Jobs: 2/${jobTotal}, Failures: 1/${failureTotal}`);
await filterQuery('rootneedle');
recentToggle.checked = true;
recentToggle.dispatch('change');
assert.equal(counts(), `Jobs: 1/${dayJobs}, Failures: 1/${dayFailures}`);
await filterQuery('add');
document.getElementById('export-json').click();
assert.equal(JSON.parse(downloads.at(-1).content).issues.length, 2);
document.getElementById('export-csv').click();
assert(downloads.at(-1).content.includes('add capability'));
document.getElementById('button-images').click();
await filterQuery('legacy-job');
document.getElementById('export-json').click();
assert.deepEqual(JSON.parse(downloads.at(-1).content).issues.map(entry => entry.title), [addIssue.title]);
document.getElementById('export-csv').click();
assert(downloads.at(-1).content.includes(addIssue.title));
await filterQuery('add');
location.hash = '#pr-7-1';
handlers.hashchange();
assert.equal(counts(), 'Failures: 1/1');
assert.equal(alerts, 6);
function renderGroupFixture(releases, statuses = {}) {
    query('');
    document.getElementById('button-periodics').click();
    reportTest.data.releases_data = releases;
    reportTest.data.status_data = statuses;
    const periodics = document.getElementById('tab-periodics');
    periodics.textContent = '';
    const overview = document.getElementById('overview-slot');
    overview.textContent = '';
    reportTest.renderOverview(overview);
    reportTest.renderPeriodics(periodics);
    assertFailureHeaders(periodics);
    Object.entries(releases).filter(([, entry]) => entry && !(entry.issues || []).length).forEach(([version]) => {
        assert.equal(document.getElementById('release-' + version).querySelector('.issues-table'), null);
    });
}
function assertGroupSummary(version, groupCount, runCount, breakdown, suffix = '') {
    const section = document.getElementById('release-' + version);
    const expected = `${groupCount} failure${groupCount === 1 ? '' : 's'} in ${runCount}${suffix ? ' identified' : ''} job${runCount === 1 ? '' : 's'}${suffix}`;
    assert.equal(section.querySelector('.release-badge').textContent, expected);
    const heading = section.querySelector('.failure-analysis-summary');
    assert.equal(Boolean(heading), Boolean(reportTest.data.releases_data[version].issues.length));
    if (heading) assert.equal(heading.textContent, 'Failure Analysis — ' + expected);
    const toc = document.querySelector(`.toc-counts[data-release="${version}"]`);
    const types = ['build', 'test', 'infrastructure'];
    const categories = breakdown.map((count, index) => `${count} ${types[index]}`).join(', ');
    assert.equal(toc.textContent, `${expected} (${categories})`);
    assert(!/\bgroup(?:s)?\b/i.test(section.querySelector('.breakdown').textContent));
    assert.equal(section.querySelector('.bd-build').textContent, String(breakdown[0]));
    assert.equal(section.querySelector('.bd-test').textContent, String(breakdown[1]));
    assert.equal(section.querySelector('.bd-infra').textContent, String(breakdown[2]));
    assert(section.querySelector('.breakdown').textContent.includes('Build'));
    assert.equal(document.querySelector(`.overview-count[data-release="${version}"]`).textContent, String(groupCount));
    assert.equal(document.querySelector(`.overview-summary[data-release="${version}"]`).textContent, expected);
}
const sameName = (run, date = reportDay) => affected('same-job-name', run, date);
const sharedRun = sameName('shared');
const groupedIssues = [
    issue(1, 'historical build', [sameName('old-run', oldDay)], {failure_type: 'build'}),
    issue(2, 'shared primary', [sharedRun]),
    issue(3, 'shared secondary', [{...sharedRun, name: 'same-job-name-alias'}]),
    issue(4, 'independent run', [sameName('independent')]),
    issue(5, 'shared tertiary', [sharedRun]),
    issue(6, 'two run infrastructure', [sameName('new-run'), sameName('another-old-run', oldDay)], {failure_type: 'infrastructure'}),
];
const groupRelease = release(groupedIssues);
const otherRelease = release([issue(1, 'different release', [sameName('different-release')])]);
assert.equal(groupedIssues.reduce((total, entry) => total + entry.job_count, 0), 7);
const groupStatuses = [...new Map(groupedIssues.flatMap(entry => entry.affected_jobs).map(job => [job.url, status(job)])).values()];
renderGroupFixture({'5.0': groupRelease, 'other': otherRelease, 'empty': release([])}, {'5.0': groupStatuses, 'other': otherRelease.issues[0].affected_jobs.map(status), 'empty': []});
assertGroupSummary('5.0', 6, 5, [1, 4, 1]);
assertGroupSummary('other', 1, 1, [0, 1, 0]);
assertGroupSummary('empty', 0, 0, [0, 0, 0]);
assert.equal(document.getElementById('release-5.0').querySelector('.release-badge').textContent, '6 failures in 5 jobs');
assert.equal(document.getElementById('release-other').querySelector('.release-badge').textContent, '1 failure in 1 job');
assert.equal(document.getElementById('release-empty').querySelector('.release-badge').textContent, '0 failures in 0 jobs');
assert(document.querySelector('#tab-periodics .toc').textContent.includes('no job data'));
reportTest.applyReportFilter();
assertGroupSummary('5.0', 6, 5, [1, 4, 1]);
await filterQuery('shared');
assertGroupSummary('5.0', 3, 1, [0, 3, 0]);
assert.equal(document.getElementById('release-5.0').querySelector('.release-badge').textContent, '3 failures in 1 job');
assert.equal(counts(), `Jobs: 1/${groupStatuses.length + 1}, Failures: 3/${groupedIssues.length + 1}`);
await filterQuery('two run');
assertGroupSummary('5.0', 1, 2, [0, 0, 1]);
assert.equal(document.getElementById('release-5.0').querySelector('.release-badge').textContent, '1 failure in 2 jobs');
const groupRecent = document.getElementById('filter-recent');
groupRecent.checked = true;
groupRecent.dispatch('change');
assertGroupSummary('5.0', 1, 1, [0, 0, 1]);
await filterQuery('');
assertGroupSummary('5.0', 5, 3, [0, 4, 1]);
document.getElementById('button-bugs').click();
assert.equal(counts(), '');
assertGroupSummary('5.0', 5, 3, [0, 4, 1]);
document.getElementById('button-periodics').click();
await filterQuery('same-job-name');
assertGroupSummary('5.0', 5, 3, [0, 4, 1]);
assertGroupSummary('other', 1, 1, [0, 1, 0]);
await filterQuery('no-group-matches');
assertGroupSummary('5.0', 0, 0, [0, 0, 0]);
groupRecent.checked = false;
groupRecent.dispatch('change');
await filterQuery('');
assertGroupSummary('5.0', 6, 5, [1, 4, 1]);
const unidentified = release([issue(1, 'unknown one', [{name: 'same-name'}]), issue(2, 'unknown two', [{name: 'same-name'}])]);
renderGroupFixture({'unknown': unidentified});
assertGroupSummary('unknown', 2, 0, [0, 2, 0], ' (+2 associations without run URLs)');
await filterQuery('unknown one');
assertGroupSummary('unknown', 1, 0, [0, 1, 0], ' (+1 associations without run URLs)');
// No status rows here, so each association's own full timestamp places it in the window.
const mixed = release([issue(1, 'mixed known', [sameName('known', reportDay + 'T12:00:00Z'), {name: 'missing old URL', date: oldDay + 'T12:00:00Z'}]), issue(2, 'mixed unknown', [{name: 'missing URL', date: reportDay + 'T12:00:00Z'}])]);
renderGroupFixture({'mixed': mixed});
assertGroupSummary('mixed', 2, 1, [0, 2, 0], ' (+2 associations without run URLs)');
const mixedRecent = document.getElementById('filter-recent');
mixedRecent.checked = true;
mixedRecent.dispatch('change');
assertGroupSummary('mixed', 2, 1, [0, 2, 0], ' (+1 associations without run URLs)');
await filterQuery('mixed known');
assertGroupSummary('mixed', 1, 1, [0, 1, 0]);
renderGroupFixture({'no-jobs': release([issue(1, 'no references', [])])});
assertGroupSummary('no-jobs', 1, 0, [0, 1, 0]);
const tocJobs = [affected('build-job', 'toc-build', oldDay), affected('infra-one', 'toc-i1'), affected('infra-two', 'toc-i2'), affected('infra-three', 'toc-i3')];
const tocIssues = [issue(1, 'build failure', [tocJobs[0]], {failure_type: 'build'}),
    issue(2, 'infra shared', [tocJobs[1], tocJobs[2]], {failure_type: 'infrastructure'}),
    issue(3, 'infra last', [tocJobs[3]], {failure_type: 'infrastructure'})];
const tocStatuses = [...tocJobs.map(status), ...[1, 2, 3].map(number => ({...status(affected('passing-' + number, 'toc-pass-' + number)), status: 'success'}))];
renderGroupFixture({'main': release(tocIssues), 'unavailable': null, 'zero': null, 'clean': null, 'confirmed': release([]), 'pending': null}, {
    main: tocStatuses, unavailable: [tocStatuses[0], tocStatuses[4]], zero: [],
    clean: [tocStatuses[4]], confirmed: [], pending: [{...tocStatuses[4], status: 'pending'}],
});
reportTest.data.pr_data = {has_content: true, prs: [{number: 99, issues: tocIssues}, {number: 100, issues: []}, {number: 105, issues: groupedIssues}]};
reportTest.data.pr_status = [
    {pr_number: 99, passed: 3, failed: 4, total: 7},
    {pr_number: 100, passed: 1, failed: 0, pending: 0, total: 1},
    {pr_number: 101, passed: 1, failed: 1, total: 2},
    {pr_number: 102, passed: 0, failed: 0, total: 0},
    {pr_number: 103, passed: 1, failed: 0, pending: 0, total: 1},
    {pr_number: 104, passed: 1, failed: 0, pending: 1, total: 2},
    {pr_number: 105, passed: 4, failed: 5, total: 9},
    {pr_number: 106, passed: 0, failed: 0, pending: 2, total: 2},
    {pr_number: 107, passed: 1, failed: 1, other: 1, total: 3},
];
const prTab = document.getElementById('tab-pull-requests');
prTab.textContent = '';
reportTest.renderPRs(prTab);
function periodicTOC(version) {
    return document.querySelector(`.toc-counts[data-release="${version}"]`).parent.textContent;
}
function prTOC(number) {
    return document.querySelectorAll('.toc-pr-counts').find(entry => entry.reportPR.number === number).parent.textContent;
}
const alignedSummary = '3 failures in 4 jobs (1 build, 0 test, 2 infrastructure) — 3/7 passed (43%)';
const alignedPRSummary = alignedSummary.replace(' — ', ' — All PR jobs: ');
assert.equal(periodicTOC('main'), 'Release main — ' + alignedSummary);
assert.equal(prTOC(99), 'PR# 99 — ' + alignedPRSummary);
assert.equal(periodicTOC('unavailable'), 'Release unavailable — failure analysis unavailable — 1/2 passed (50%)');
assert.equal(prTOC(101), 'PR# 101 — failure analysis unavailable — All PR jobs: 1/2 passed (50%)');
assert.equal(periodicTOC('zero'), 'Release zero — failure analysis unavailable — no job data');
assert.equal(prTOC(102), 'PR# 102 — failure analysis unavailable — All PR jobs: no job data');
assert(periodicTOC('confirmed').includes('0 failures in 0 jobs (0 build, 0 test, 0 infrastructure) — no job data'));
assert(periodicTOC('clean').includes('0 failures in 0 jobs (0 build, 0 test, 0 infrastructure) — 1/1 passed (100%)'));
assert(prTOC(100).includes('0 failures (0 build, 0 test, 0 infrastructure) — All PR jobs: 1/1 passed (100%)'));
assert(prTOC(103).includes('0 failures (0 build, 0 test, 0 infrastructure) — All PR jobs: 1/1 passed (100%)'));
assert(periodicTOC('pending').includes('failure analysis unavailable — 0/1 passed (0%) — 1 running'));
assert(prTOC(104).includes('failure analysis unavailable — All PR jobs: 1/2 passed (50%) — 1 running'));
assert(prTOC(105).includes('6 failures in 5 jobs (1 build, 4 test, 1 infrastructure) — All PR jobs: 4/9 passed (44%)'));
assert.equal(prTOC(106), 'PR# 106 — failure analysis unavailable — All PR jobs: 0/2 passed (0%) — 2 running');
assert.equal(prTOC(107), 'PR# 107 — failure analysis unavailable — All PR jobs: 1/3 passed (33%)');
reportTest.applyReportFilter();
assert.equal(periodicTOC('main'), 'Release main — ' + alignedSummary);
assert.equal(prTOC(99), 'PR# 99 — ' + alignedPRSummary);
await filterQuery('build failure');
assert(periodicTOC('main').includes('1 failure in 1 job (1 build, 0 test, 0 infrastructure) — 0/1 passed (0%)'));
assert(prTOC(99).includes('1 failure in 1 job (1 build, 0 test, 0 infrastructure) — All PR jobs: 3/7 passed (43%)'));
assert(prTOC(105).includes('0 failures in 0 jobs (0 build, 0 test, 0 infrastructure) — All PR jobs: 4/9 passed (44%)'));
document.getElementById('button-pull-requests').click();
assert.equal(counts(), 'Failures: 1/9');
const tocRecent = document.getElementById('filter-recent');
tocRecent.checked = true;
tocRecent.dispatch('change');
assert(periodicTOC('main').includes('0 failures in 0 jobs (0 build, 0 test, 0 infrastructure) — no job data'));
assert(prTOC(99).includes('1 failure in 1 job'));
assert(prTOC(99).includes('All PR jobs: 3/7 passed (43%)'));
await filterQuery('');
assert(periodicTOC('main').includes('2 failures in 3 jobs (0 build, 0 test, 2 infrastructure) — 3/6 passed (50%)'));
assert.equal(prTOC(99), 'PR# 99 — ' + alignedPRSummary);
document.getElementById('button-periodics').click();
assert(periodicTOC('main').includes('3/6 passed (50%)'));
tocRecent.checked = false;
tocRecent.dispatch('change');
assert.equal(periodicTOC('main'), 'Release main — ' + alignedSummary);
await filterQuery('no matches');
assert(periodicTOC('main').includes('0 failures in 0 jobs'));
assert(prTOC(99).includes('0 failures in 0 jobs'));
await filterQuery('');
assert.equal(periodicTOC('main'), 'Release main — ' + alignedSummary);
assert.equal(prTOC(99), 'PR# 99 — ' + alignedPRSummary);
console.log('PASS aligned TOCs: ' + alignedSummary + '; unavailable analysis, no job data, confirmed zero, pending, search/Last N hours/tab/reset');
const savedPRData = reportTest.data.pr_data;
const savedPRStatus = reportTest.data.pr_status;
const compactZero = '0 failures (0 build, 0 test, 0 infrastructure)';
const collectedZeroPRs = [3873, 3823, 3813, 3802, 3730].map(pr_number =>
    ({pr_number, passed: 0, failed: 0, pending: 0, total: 0}));
reportTest.data.pr_data = null;
reportTest.data.pr_status = collectedZeroPRs.concat([
    {pr_number: 200},
    {pr_number: 201, passed: 0, failed: 0, total: 0},
    {pr_number: 202, passed: 0, failed: 1, pending: 0, total: 1},
    {pr_number: 203, passed: 0, failed: 0, pending: 1, total: 1},
    {pr_number: 204, passed: 1, failed: 0, pending: 0, total: 2},
    {pr_number: 206, passed: 1, failed: 0, total: 1},
    {pr_number: 207, passed: 1, failed: 1, pending: 0, total: 1},
    {pr_number: 208, passed: '0', failed: 0, pending: 0, total: 0},
    {pr_number: 209, passed: 0, failed: -1, pending: 0, total: 0},
    {pr_number: 210, passed: 0, failed: 0, pending: 0.5, total: 0},
]);
prTab.textContent = ''; reportTest.renderPRs(prTab);
function assertCollectedZeros() {
    collectedZeroPRs.forEach(entry => assert.equal(prTOC(entry.pr_number), `PR# ${entry.pr_number} — ${compactZero}`));
    for (const number of [200, 201, 202, 203, 204, 206, 207, 208, 209, 210]) {
        assert(prTOC(number).includes('failure analysis unavailable'));
    }
    for (const number of [208, 209, 210]) assert(!prTOC(number).includes('passed ('));
    assert(document.getElementById('pr-207').querySelector('.badge').textContent.includes('1 failure'));
    assert(prTOC(203).includes('1 running'));
}
assertCollectedZeros();
await filterQuery('no matches'); assertCollectedZeros();
tocRecent.checked = true; tocRecent.dispatch('change'); assertCollectedZeros();
document.getElementById('button-pull-requests').click(); assertCollectedZeros();
await filterQuery(''); assertCollectedZeros();
tocRecent.checked = false; tocRecent.dispatch('change');
reportTest.data.pr_data = {prs: [{number: 205, issues: []}]};
reportTest.data.pr_status = null;
prTab.textContent = ''; reportTest.renderPRs(prTab);
assert.equal(prTOC(205), `PR# 205 — ${compactZero} — All PR jobs: no job data`);
reportTest.data.pr_status = [{pr_number: 205, passed: 0, failed: 0, pending: 0, total: 0}];
prTab.textContent = ''; reportTest.renderPRs(prTab);
assert.equal(prTOC(205), `PR# 205 — ${compactZero}`);
reportTest.data.pr_data = null; reportTest.data.pr_status = null;
prTab.textContent = ''; reportTest.renderPRs(prTab);
assert(!prTab.textContent.includes(compactZero));
reportTest.data.pr_error = 'collection failed';
prTab.textContent = ''; reportTest.renderPRs(prTab);
assert(prTab.textContent.includes('collection error'));
assert(!prTab.textContent.includes(compactZero));
reportTest.data.pr_error = null;
reportTest.data.pr_data = savedPRData; reportTest.data.pr_status = savedPRStatus;
prTab.textContent = ''; reportTest.renderPRs(prTab);
document.getElementById('button-periodics').click();
console.log('PASS PR zero summaries: supplied five explicit zero records, missing/partial status, pending, failed, analysis-empty, collection error and filter/Last N hours/tab/reset');

// === Create Bug button and categorization decision badges (test_report_create_bug.js) ===
require('./test_report_create_bug.js')({reportTest, Element, document, renderGroupFixture, prTab,
    reportFiles: process.argv.filter(arg => arg.startsWith('--create-bug-report=')).map(arg => arg.slice('--create-bug-report='.length))});

if (process.argv[3]) {
    const supplied = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));
    renderGroupFixture(supplied.releases_data, supplied.status_data);
    reportTest.data.pr_data = supplied.pr_data;
    reportTest.data.pr_status = supplied.pr_status;
    prTab.textContent = '';
    reportTest.renderPRs(prTab);
    (supplied.pr_status || []).forEach(entry => {
        const text = prTOC(entry.pr_number);
        if (entry.total > 0) {
            assert(text.includes('All PR jobs: '));
            assert(text.includes(`${entry.passed}/${entry.total} passed (${Math.round(entry.passed / entry.total * 100)}%)`));
        } else {
            assert(!text.includes('passed ('));
            const analysis = (supplied.pr_data?.prs || []).find(pr => pr.number === entry.pr_number);
            if ((!analysis || (Array.isArray(analysis.issues) && !analysis.issues.length)) &&
                ['passed', 'failed', 'pending', 'total'].every(field => entry[field] === 0)) {
                assert.equal(text, `PR# ${entry.pr_number} — ${compactZero}`);
            } else assert(text.includes('no job data'));
        }
        console.log('SUPPLIED TOC ' + text);
    });
    Object.entries(supplied.releases_data).forEach(([version, releaseData]) => {
        if (!releaseData || releaseData.collection_error) return;
        const groups = releaseData.issues || [];
        const jobs = groups.flatMap(entry => entry.affected_jobs || []);
        const runs = new Set(jobs.filter(job => job.url).map(job => job.url));
        const types = ['build', 'test', 'infrastructure'].map(type => groups.filter(entry =>
            (['build', 'infrastructure'].includes(entry.failure_type) ? entry.failure_type : 'test') === type).length);
        const unidentified = jobs.filter(job => !job.url).length;
        const suffix = unidentified ? ` (+${unidentified} associations without run URLs)` : '';
        assertGroupSummary(version, groups.length, runs.size, types, suffix);
        reportTest.applyReportFilter();
        assertGroupSummary(version, groups.length, runs.size, types, suffix);
        console.log(`SUPPLIED release ${version}: ${document.getElementById('release-' + version).querySelector('.release-badge').textContent}; ${jobs.length} associations; producer total_failed=${releaseData.total_failed}`);
        console.log('SUPPLIED TOC ' + periodicTOC(version));
    });
}
console.log('PASS failure summaries: initial and dynamic 6 groups/5 distinct runs/7 associations, shared runs, multi-run groups, release scope, zero/empty, missing URLs and Last N hours/search/tab reset');
console.log('PASS renderer filter regressions: allowed fields, excluded fields, group/job relationships, empty reset, tabs, Last N hours intersection, counters, exports and deep links');
if (process.argv[4] === '--regex-tests') {
    await require('./test_report_regex.js')({context, document, reportTest, query, counts, visible, visibleJobUrls,
        renderGroupFixture, originalFilterData, downloads, issue, affected, status, release});
}
const prsParent = document.getElementById('tab-pull-requests');
reportTest.data.pr_data = originalFilterData.pr_data;
for (const prStatus of [null, [{pr_number: 7, passed: 0, failed: 1, pending: 0, total: 1}]]) {
    reportTest.data.pr_status = prStatus;
    prsParent.textContent = '';
    reportTest.renderPRs(prsParent);
    assert(prsParent.querySelector('.issues-table'));
    assertFailureHeaders(prsParent);
}
reportTest.data.pr_data = {prs: [{number: 7, issues: []}]};
prsParent.textContent = '';
reportTest.renderPRs(prsParent);
assert.equal(prsParent.querySelector('.issues-table'), null);
reportTest.data.pr_data = null;
reportTest.data.pr_status = null;
prsParent.textContent = '';
reportTest.renderPRs(prsParent);
assert.equal(prsParent.querySelector('.issues-table'), null);
console.log('PASS failure headers: PR status and analysis-only fallback, empty analysis and absent jobs');
if (process.argv.includes('--transport-tests')) {
    require('./test_report_transport.js')({context, document, renderer, reportHTML});
}

}
main().catch(error => { console.error(error); process.exitCode = 1; });
