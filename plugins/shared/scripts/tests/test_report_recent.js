const assert = require('node:assert/strict');
const vm = require('node:vm');

// Loads REPORT_DATA from a report generated at a fixed old instant (2021-06-15T01:30:00Z, see
// test_report_filter.py) and drives the Last N hours filter. The test clock is years later, so
// any row in the window shows the filter counts back from report generation, not from now.
module.exports = function(data, reportHTML) {
    const sandbox = {window: {}};
    vm.runInNewContext(reportHTML.match(/<script>(window\.REPORT_DATA = [\s\S]*?;)<\/script>/)[1], sandbox);
    Object.keys(data).forEach(key => delete data[key]);
    Object.assign(data, JSON.parse(JSON.stringify(sandbox.window.REPORT_DATA)));
    return async function({document, reportTest}) {
        assert.equal(data.generated_at, '2021-06-15T01:30:00Z');
        const shown = element => element.style.display !== 'none';
        const counts = () => document.getElementById('filter-count').textContent;
        const toggle = () => document.getElementById('filter-recent');
        const hours = () => document.getElementById('filter-recent-hours');
        const error = () => document.getElementById('filter-recent-error');
        const jobs = () => document.querySelectorAll('#tab-periodics .job-row').filter(shown).map(row => row.reportJob.job).sort();
        const failures = () => document.querySelectorAll('#tab-periodics .issue-row').filter(shown).map(row => row.reportIssue.title).sort();
        function recent(checked) { toggle().checked = checked; toggle().dispatch('change'); }
        function edit(value, event = 'input') { hours().value = value; hours().dispatch(event); }
        async function search(text) {
            const input = document.getElementById('report-filter');
            input.value = text; input.dispatch('input');
            const deadline = Date.now() + 5000;
            while (reportTest.pendingRegex) {
                assert(Date.now() < deadline, 'search did not settle');
                await new Promise(resolve => setTimeout(resolve, 5));
            }
        }
        function summary(version) {
            const section = document.getElementById('release-' + version);
            const row = document.querySelector(`#tab-periodics .summary-row[data-release="${version}"]`);
            const cells = {};
            ['passed', 'rate', 'running', 'failures', 'jobs', 'build', 'test', 'infra'].forEach(key => {
                cells[key] = row.querySelector('.sum-' + key).textContent;
            });
            return {
                badge: section.querySelector('.release-badge').textContent,
                cells,
                overview: document.querySelector(`.overview-count[data-release="${version}"]`).textContent,
                breakdown: ['.bd-build', '.bd-test', '.bd-infra'].map(selector => section.querySelector(selector).textContent).join('/'),
                passRate: section.querySelector('.jobs-pass-rate').textContent,
            };
        }
        function affectedItems(title) {
            const row = document.querySelectorAll('#tab-periodics .issue-row').find(entry => entry.reportIssue.title === title);
            return row.nextElementSibling.querySelectorAll('li[data-date]').map(item => [item.reportAffectedJob.name, shown(item)]);
        }

        // Control: initially unchecked Last [24] hours with an accessible name, tooltip and error slot.
        assert.equal(document.getElementById('filter-today'), null);
        assert(!document.querySelector('#tab-periodics .toc-header').textContent.includes('Today'));
        assert.equal(toggle().type, 'checkbox');
        assert.equal(toggle().checked, false);
        assert.equal(toggle().disabled, false);
        assert.equal(hours().type, 'number');
        assert.equal(hours().value, '24');
        assert.equal(hours().getAttribute('min'), '1');
        assert.equal(hours().getAttribute('step'), '1');
        assert.equal(hours().getAttribute('inputmode'), 'numeric');
        assert.equal(hours().getAttribute('aria-invalid'), 'false');
        assert(hours().getAttribute('aria-label').startsWith('Hours'));
        // An explicit name: browsers and accessibility tools differ on whether a name taken
        // from aria-labelledby includes a referenced number box's value.
        const name = () => toggle().getAttribute('aria-label');
        assert.equal(toggle().getAttribute('aria-labelledby'), null);
        assert.equal(name(), 'Last 24 hours');
        assert.equal(document.getElementById('filter-recent-label').getAttribute('for'), 'filter-recent');
        const help = document.getElementById('filter-recent-help');
        assert(help.textContent.includes('(2021-06-15 01:30:00 UTC)'));
        assert(help.textContent.includes('Counts back from report generation, not from when you view the report.'));
        for (const control of [toggle(), hours()]) {
            assert.equal(control.getAttribute('title'), help.textContent);
            assert(control.getAttribute('aria-describedby').split(' ').includes('filter-recent-help'));
        }
        assert.deepEqual(hours().getAttribute('aria-describedby').split(' '), ['filter-recent-help', 'filter-recent-error']);
        assert.equal(error().getAttribute('role'), null);
        assert.equal(error().getAttribute('aria-live'), 'polite');
        assert.equal(error().textContent, '');

        const allJobs = ['after-midnight', 'at-generation', 'before-midnight', 'before-window', 'date-only', 'future',
            'just-before', 'malformed', 'offset-zone', 'old', 'other-release-old', 'other-release-recent', 'running', 'window-start'];
        const allFailures = ['future failure', 'malformed time failure', 'midnight failure', 'mixed failure', 'other release failure',
            'other release old failure', 'own timestamp failure', 'stale failure', 'unknown time failure', 'unmatched day failure',
            'window start failure'];
        const unfiltered = 'Jobs: 14/14, Failures: 11/11';
        const unfilteredSummary = {
            badge: '9 failures in 10 identified jobs (+1 associations without run URLs)',
            cells: {passed: '6/12', rate: '50%', running: '1', failures: '9', jobs: '10 +1', build: '1', test: '7', infra: '1'},
            overview: '9', breakdown: '1/7/1', passRate: '6/12 passed (50%)',
        };
        function assertUnfiltered() {
            assert.equal(counts(), unfiltered);
            assert.deepEqual(jobs(), allJobs);
            assert.deepEqual(failures(), allFailures);
            assert.deepEqual(summary('4.20'), unfilteredSummary);
            assert.deepEqual(affectedItems('mixed failure'), [['just-before', true], ['old', true]]);
        }
        assertUnfiltered();

        // Last 24 hours: 2021-06-14T01:30:00Z through 2021-06-15T01:30:00Z, both ends included,
        // across UTC midnight. Future, date-only, malformed and missing times are left out.
        const day = ['after-midnight', 'at-generation', 'before-midnight', 'just-before', 'offset-zone',
            'other-release-recent', 'window-start'];
        const dayFailures = ['midnight failure', 'mixed failure', 'other release failure', 'own timestamp failure', 'window start failure'];
        function assertLastDay() {
            assert.equal(counts(), 'Jobs: 7/7, Failures: 5/5');
            assert.deepEqual(jobs(), day);
            assert.deepEqual(failures(), dayFailures);
            assert.deepEqual(summary('4.20'), {
                badge: '4 failures in 5 jobs',
                cells: {passed: '3/6', rate: '50%', running: '0', failures: '4', jobs: '5', build: '0', test: '3', infra: '1'},
                overview: '4', breakdown: '0/3/1', passRate: '3/6 passed (50%)',
            });
            assert.deepEqual(summary('4.21'), {
                badge: '1 failure in 1 job',
                cells: {passed: '1/1', rate: '100%', running: '0', failures: '1', jobs: '1', build: '0', test: '1', infra: '0'},
                overview: '1', breakdown: '0/1/0', passRate: '1/1 passed (100%)',
            });
            assert.deepEqual(affectedItems('mixed failure'), [['just-before', true], ['old', false]]);
            assert.deepEqual(affectedItems('midnight failure'), [['before-midnight', true], ['after-midnight', true]]);
        }
        recent(true);
        assertLastDay();
        const hiddenDetails = document.querySelectorAll('#tab-periodics .detail-row').filter(row => !shown(row));
        assert.equal(hiddenDetails.length, allFailures.length - dayFailures.length);

        // Changing the hours moves the window start; the end stays at report generation.
        edit('25');
        assert.equal(counts(), 'Jobs: 8/8, Failures: 6/6');
        assert.deepEqual(jobs(), [...day, 'before-window'].sort());
        assert.deepEqual(failures(), [...dayFailures, 'stale failure'].sort());
        edit('1', 'change');
        assert.equal(counts(), 'Jobs: 3/3, Failures: 2/2');
        assert.equal(name(), 'Last 1 hour');
        assert.deepEqual(jobs(), ['at-generation', 'just-before', 'offset-zone']);
        assert.deepEqual(failures(), ['mixed failure', 'own timestamp failure']);
        assert.equal(summary('4.21').badge, '0 failures in 0 jobs');
        const oneHour = summary('4.21').cells;
        assert.deepEqual([oneHour.passed, oneHour.rate, oneHour.running], ['\u2014', '\u2014', '\u2014']);
        assert.equal(oneHour.failures, '0');
        assert.equal(summary('4.21').passRate, '0/0 passed');

        // Invalid or empty hours: flagged, and the last valid count stays in effect.
        for (const [index, value] of ['', ' ', '0', '-1', '1.5', 'abc', '1e3', '99999999999999999999'].entries()) {
            edit(value, index % 2 ? 'change' : 'input');
            assert.equal(hours().getAttribute('aria-invalid'), 'true', value);
            assert.equal(error().textContent, 'Enter a whole number of hours (1 or more). Using 1 hour.', value);
            assert.equal(counts(), 'Jobs: 3/3, Failures: 2/2', value);
            assert.equal(name(), 'Last 1 hour', value);
        }
        edit('025');
        assert.equal(hours().getAttribute('aria-invalid'), 'false');
        assert.equal(error().textContent, '');
        assert.equal(counts(), 'Jobs: 8/8, Failures: 6/6');
        edit('24');
        assertLastDay();
        assert.equal(name(), 'Last 24 hours');

        // Unchecked: nothing is hidden, whatever the hours say, and an invalid edit is still flagged.
        recent(false);
        assertUnfiltered();
        edit('1');
        assertUnfiltered();
        edit('');
        assert.equal(error().textContent, 'Enter a whole number of hours (1 or more). Using 1 hour.');
        assertUnfiltered();
        recent(true);
        assert.equal(counts(), 'Jobs: 3/3, Failures: 2/2');
        edit('24');
        assertLastDay();

        // Search intersects with the window, including failures found by affected job name.
        await search('midnight');
        assert.equal(counts(), 'Jobs: 2/7, Failures: 1/5');
        await search('^old$');
        assert.equal(counts(), 'Jobs: 0/7, Failures: 0/5');
        recent(false);
        assert.equal(counts(), 'Jobs: 1/14, Failures: 1/11');
        assert.deepEqual(failures(), ['mixed failure']);
        recent(true);
        await search('');
        assertLastDay();

        // Pull request failures ignore the window, as they did for Today only; tabs keep the state.
        document.getElementById('button-pull-requests').click();
        assert.equal(counts(), 'Failures: 1/1');
        edit('1');
        assert.equal(counts(), 'Failures: 1/1');
        document.getElementById('button-periodics').click();
        assert.equal(counts(), 'Jobs: 3/3, Failures: 2/2');
        edit('24');
        assertLastDay();
        recent(false);
        assertUnfiltered();

        // Without a valid embedded generation instant the control is disabled and filters nothing,
        // rather than falling back to the viewer's clock.
        const periodics = document.getElementById('tab-periodics');
        for (const value of [undefined, '', '2021-06-15 01:30:00', '2021-06-15T01:30:00+00:00', '2021-06-15T01:30:00.000Z',
            '2021-02-30T01:30:00Z', 'garbage', 1623720600]) {
            reportTest.data.generated_at = value;
            periodics.textContent = ''; reportTest.renderPeriodics(periodics);
            assert.equal(toggle().disabled, true, String(value));
            assert.equal(hours().disabled, true, String(value));
            assert(toggle().getAttribute('title').startsWith('Unavailable'), String(value));
            recent(true);
            assert.equal(counts(), unfiltered, String(value));
        }
        reportTest.data.generated_at = '2021-06-15T01:30:00Z';
        periodics.textContent = ''; reportTest.renderPeriodics(periodics);
        assert.equal(toggle().disabled, false);
        assert.equal(toggle().checked, false);
        assert.equal(hours().value, '24');
        recent(true);
        assertLastDay();
        console.log('PASS Last N hours filter: fixed old generation instant, inclusive bounds, across midnight, future/date-only/malformed/missing excluded, hours edits, invalid input keeps last valid, unchecked default, search/tab/PR scope, summaries, accessibility and missing anchor');
    };
};
