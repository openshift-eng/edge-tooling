const assert = require('node:assert/strict');
const vm = require('node:vm');

// Loads REPORT_DATA from a generated report into the harness data before rendering, then
// records the "Show hidden jobs" checkbox, the hidden job tables and every periodic metric
// while the checkbox, the Last N hours toggle and the search query change.
module.exports = function(data, reportHTML, searchQuery) {
    const sandbox = {window: {}};
    vm.runInNewContext(reportHTML.match(/<script>(window\.REPORT_DATA = [\s\S]*?;)<\/script>/)[1], sandbox);
    Object.keys(data).forEach(key => delete data[key]);
    Object.assign(data, JSON.parse(JSON.stringify(sandbox.window.REPORT_DATA)));
    return async function({document, reportTest}) {
        const periodics = document.getElementById('tab-periodics');
        function metrics() {
            return {
                overview: document.getElementById('overview-slot').querySelectorAll('.overview-card')
                    .map(card => [card.textContent, card.querySelector('.number').className]),
                summary: periodics.querySelectorAll('.summary-row').map(row => ({
                    release: row.getAttribute('data-release'),
                    cells: ['passed', 'rate', 'running', 'failures', 'jobs', 'build', 'test', 'infra']
                        .map(key => row.querySelector('.sum-' + key).textContent),
                })),
                passRates: periodics.querySelectorAll('.jobs-pass-rate').map(el => [el.parent.textContent, el.className]),
                badges: periodics.querySelectorAll('.release-badge').map(el => [el.textContent, el.className]),
                breakdowns: periodics.querySelectorAll('.breakdown').map(el => el.textContent),
                jobRows: periodics.querySelectorAll('.job-row').map(row => [row.reportJob.job, row.style.display !== 'none']),
                failures: periodics.querySelectorAll('.issue-row').map(row => row.style.display !== 'none'),
                filterCount: document.getElementById('filter-count').textContent,
            };
        }
        function hidden() {
            const toggle = document.getElementById('toggle-hidden-jobs');
            const count = toggle && document.getElementById(toggle.getAttribute('aria-describedby'));
            return {
                toggle: toggle && {
                    type: toggle.type, checked: toggle.checked, label: toggle.parent.tag,
                    name: toggle.parent.textContent.trim(), inToc: !!toggle.closest('.toc-header'),
                    controls: toggle.getAttribute('aria-controls'),
                    describedBy: toggle.getAttribute('aria-describedby'),
                    count: count && count.textContent, countOutsideLabel: count && count.parent !== toggle.parent,
                },
                panels: periodics.querySelectorAll('.hidden-jobs-panel').map(panel => ({
                    id: panel.id, section: panel.parent.id, visible: panel.style.display !== 'none',
                    inSectionPanels: !!panel.closest('.section-panels'),
                    heading: panel.querySelector('h3').textContent,
                    labelledBy: panel.querySelector('table').getAttribute('aria-labelledby') === panel.querySelector('h3').id
                        ? panel.querySelector('h3').id : null,
                    headers: panel.querySelectorAll('th').map(th => [th.textContent, th.getAttribute('scope')]),
                    rows: panel.querySelectorAll('tr').filter(row => row.classList.contains('hidden-job-row')).map(row => {
                        const link = row.cells[1].querySelector('a');
                        return {
                            status: row.cells[0].textContent, job: row.cells[1].textContent,
                            href: link ? link.href : null, target: link ? link.target : null,
                            finished: row.cells[2].textContent, reason: row.cells[3].textContent,
                            ownStyle: row.style.display === undefined ? '' : row.style.display,
                        };
                    }),
                })),
            };
        }
        const toggle = document.getElementById('toggle-hidden-jobs');
        function showHidden(checked) {
            if (!toggle) return;
            toggle.checked = checked;
            toggle.dispatch('change');
        }
        const recentToggle = document.getElementById('filter-recent');
        function recent(checked) {
            recentToggle.checked = checked;
            recentToggle.dispatch('change');
        }
        async function search(text) {
            const input = document.getElementById('report-filter');
            input.value = text;
            input.dispatch('input');
            const deadline = Date.now() + 5000;
            while (reportTest.pendingRegex) {
                assert(Date.now() < deadline, 'hidden jobs search did not settle');
                await new Promise(resolve => setTimeout(resolve, 5));
            }
        }
        const states = {};
        async function record(name, change) {
            await change();
            states[name] = {metrics: metrics(), hidden: hidden()};
        }
        await record('initial', () => {});
        await record('shown', () => showHidden(true));
        await record('hiddenAgain', () => showHidden(false));
        await record('recent', () => recent(true));
        await record('recentShown', () => showHidden(true));
        await record('recentSearchShown', () => search(searchQuery));
        await record('recentSearch', () => showHidden(false));
        await record('search', () => recent(false));
        await record('searchShown', () => showHidden(true));
        await record('cleared', () => search(''));
        await record('clearedHidden', () => showHidden(false));
        console.log('HIDDEN JOBS ' + JSON.stringify(states));
        const rows = states.initial.hidden.panels.reduce((total, panel) => total + panel.rows.length, 0);
        console.log(`PASS hidden jobs: ${rows} hidden rows, checkbox ${toggle ? 'present' : 'absent'}, ${Object.keys(states).length} checkbox/Last N hours/search states`);
    };
};
