const assert = require('node:assert/strict');

module.exports = function(data, html) {
    const payload = JSON.parse(html.split('window.REPORT_DATA = ')[1].split(';</script>')[0]);
    data.presubmit_flakes = payload.presubmit_flakes;
    return async function({document, downloads, reportTest}) {
        const tab = document.getElementById('tab-presubmit-flakes');
        const sections = tab.querySelectorAll('.flake-section');
        const openSections = (open) => sections.forEach(section => {
            section.open = open;
            section.dispatch('toggle');
        });
        const headings = () => sections.map(section => section.children[0].textContent);
        const testTable = () => sections[0].querySelector('.flake-table');
        const page = () => testTable().querySelector('tbody');
        const testRows = () => page().children.filter(row => !row.classList.contains('flake-detail-row'));
        document.getElementById('button-presubmit-flakes').click();
        assert(tab.classList.contains('active'));
        assert(!tab.textContent.includes('Partial evidence'));
        assert.equal(tab.querySelectorAll('select').length, 0);
        assert.equal(tab.querySelectorAll('input[type="checkbox"]').length, 2);
        const lvms = payload.presubmit_flakes.component === 'lvm-operator';
        const familyCount = lvms ? 2 : 1;
        assert.deepEqual(headings(), [`Test Failures (${familyCount})`, 'CI Failures (5)']);
        assert.deepEqual(tab.querySelectorAll('h2').map(heading => heading.textContent), ['Presubmit Summary']);
        const summary = tab.querySelector('.flake-summary-grid');
        assert.equal(summary.closest('details'), null, 'summary has no collapse control');
        assert.match(tab.querySelector('.flake-scan-scope').textContent,
            /PRs merged during the selected period.*all revisions/);
        const cards = summary.querySelectorAll('.overview-card');
        assert.deepEqual(cards.map(card => card.querySelector('.label').textContent),
            ['Merged PRs', 'Presubmit runs', 'Failed runs inspected']);
        assert.deepEqual(cards.map(card => card.querySelector('.number').textContent), ['2', '15', '4']);
        assert.deepEqual(cards.map(card => card.querySelector('.summary-note').textContent),
            ['2 affected', '6 failed', '3 complete · 1 partial · 0 unavailable']);
        assert.equal(cards[1].querySelector('.summary-note .status-fail').textContent, '6');
        assert.equal(cards[2].querySelector('.summary-note .status-pass').textContent, '3');
        assert.equal(cards[2].querySelector('.summary-note .flake-summary-warn').textContent, '1');
        assert(sections.every(section => !section.open));
        assert.equal(tab.querySelectorAll('table').length, 0, 'the summary tiles are visible before tables are expanded');
        assert(!tab.textContent.includes('Expand all'));
        openSections(true);
        assert(sections.every(section => section.open));
        const testNote = sections[0].querySelector('.flake-section-note');
        const ciNote = sections[1].querySelector('.flake-section-note');
        assert.match(testNote.textContent, lvms ? /same CI job without a code change/ : /same CI job and scenario/);
        assert.match(ciNote.textContent, /same step also worked/);
        for (const note of [testNote, ciNote]) {
            assert.match(note.textContent, /overrode/);
            assert.match(note.nextElementSibling.textContent, /Recurring across multiple PRs/);
        }
        assert.equal(tab.querySelectorAll('table').length, 2);
        const columns = testTable().querySelectorAll('thead th').map(cell => cell.textContent);
        for (const section of sections) {
            const header = section.querySelectorAll('thead th').find(th => th.textContent === 'Failed runs');
            assert.equal(header.getAttribute('aria-sort'), 'descending');
        }
        assert.deepEqual(columns, [lvms ? 'Functional area' : 'Scenario family', 'Tests', 'Failed runs', 'PRs', 'Branches']);
        assert.match(testTable().querySelectorAll('th')[2].getAttribute('title'), /Distinct failed Prow runs/);
        assert(!tab.textContent.includes('fixture-author'));
        const family = testRows().find(row => row.cells[0].textContent === (lvms ? 'Volume Management' : 'standard'));
        assert.equal(family.cells[1].textContent, lvms ? '1' : '3');
        assert.equal(family.cells[2].textContent, lvms ? '2' : '4', 'count distinct builds across tests');
        assert(family.nextElementSibling.hidden);
        family.querySelector('.flake-title').click();
        const nested = family.nextElementSibling.querySelector('table');
        assert.deepEqual(nested.querySelectorAll('thead th').map(cell => cell.textContent),
            (lvms ? ['Test case'] : []).concat(['Test', 'Failed runs', 'PRs', 'Branches']));
        assert.equal(nested.querySelectorAll('thead th').find(th => th.textContent === 'Failed runs')
            .getAttribute('aria-sort'), 'descending');
        const first = nested.querySelector('tbody').children[0];
        const badges = new Map(sections[1].querySelectorAll('tbody .flake-badge')
            .map(badge => [badge.textContent, badge]));
        for (const [name, color] of Object.entries({
            Build: 'ftype-build', Setup: 'severity-medium', Infra: 'ftype-infra',
            Teardown: 'severity-high', 'CI step': 'ftype-test'
        })) {
            assert(badges.get(name)?.classList.contains(color), `missing color for ${name}`);
        }
        assert(first.nextElementSibling.hidden);
        const title = first.querySelector('.flake-title');
        assert.equal(title.textContent, 'Volume resize');
        title.click();
        assert(!first.nextElementSibling.hidden);
        assert.equal(title.getAttribute('aria-expanded'), 'true');
        assert(first.nextElementSibling.querySelector('table'));
        assert.equal(first.nextElementSibling.querySelector('tbody').children.length, 2);
        assert(!first.nextElementSibling.querySelectorAll('th').some(cell => cell.textContent === 'Failure type'));
        if (!lvms) assert(first.nextElementSibling.textContent.includes('scenario@standard'));
        assert(first.nextElementSibling.textContent.includes('<example assertion>'));
        assert(first.nextElementSibling.textContent.includes('Execution terminated by signal'));
        assert(first.nextElementSibling.querySelectorAll('a').some(link => link.href.startsWith('https://prow.ci.openshift.org/')));
        openSections(false);
        assert(sections.every(section => !section.open));
        const source = document.getElementById('report-filter');
        source.value = 'example assertion';
        source.dispatch('input');
        const matched = lvms ? 'Test Failures (1 / 2)' : 'Test Failures (1)';
        for (let attempts = 0; attempts < 100 && reportTest.appliedFilter.query !== source.value; attempts++) {
            await new Promise(resolve => setTimeout(resolve, 10));
        }
        assert.equal(reportTest.appliedFilter.query, source.value);
        assert.equal(headings()[0], matched);
        assert(sections.every(section => !section.open), 'filtering does not open sections');
        document.getElementById('export-json').click();
        const exported = JSON.parse(downloads.at(-1).content);
        assert.equal(exported.findings.length, 1);
        assert.equal(exported.findings[0].evidence.length, 1);
        assert.equal(exported.findings[0].failure_type, 'mixed');
        document.getElementById('export-csv').click();
        assert.equal(downloads.at(-1).content.split('\n').length, 2);
        assert(downloads.at(-1).content.includes('"Mixed"'));
        source.value = '';
        source.dispatch('input');
        openSections(true);
        testTable().querySelectorAll('thead th').find(th => th.textContent === 'Failed runs').querySelector('button').click();
        assert.equal(testTable().querySelectorAll('thead th').find(th => th.textContent === 'Failed runs')
            .getAttribute('aria-sort'), 'ascending');
        assert.equal(testRows().map(row => row.cells.at(-3).textContent).join(','), lvms ? '2,2' : '4');
        source.value = 'Not recorded';
        source.dispatch('input');
        for (let attempts = 0; attempts < 100 &&
            (testRows().length !== 1 || testRows()[0].cells[2].textContent !== '2'); attempts++) {
            await new Promise(resolve => setTimeout(resolve, 10));
        }
        assert.equal(testRows().length, 1);
        assert.equal(testRows()[0].cells[1].textContent, '2');
        source.value = 'release-5\\.1';
        source.dispatch('input');
        for (let attempts = 0; attempts < 100 && testRows()[0]?.cells[2].textContent !== '1'; attempts++) {
            await new Promise(resolve => setTimeout(resolve, 10));
        }
        assert.equal(testRows().length, 1);
        assert.equal(testRows()[0].cells.at(-3).textContent, '1', 'top-level search counts only matching builds');
        source.value = '';
        source.dispatch('input');
        const recurring = sections[0].querySelector('input[type="checkbox"]');
        recurring.checked = true;
        recurring.dispatch('change');
        assert.equal(headings()[0], lvms ? 'Test Failures (0 / 2)' : 'Test Failures (1)');
        assert.equal(headings()[1], 'CI Failures (5)', 'recurrence is scoped to its section');
        recurring.checked = false;
        recurring.dispatch('change');
        assert.equal(headings()[0], `Test Failures (${familyCount})`);
    };
};
