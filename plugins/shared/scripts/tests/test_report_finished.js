const assert = require('node:assert/strict');
const fs = require('node:fs');

function suppliedFinishedLabel(value) {
    let date;
    if (typeof value === 'number' ||
        (typeof value === 'string' && /^[+-]?\d+(?:\.\d+)?$/.test(value.trim()))) {
        const seconds = Number(value);
        if (!Number.isFinite(seconds)) return '';
        date = new Date(seconds * 1000);
    } else if (typeof value === 'string') {
        const iso = /^(\d{4})-(\d{2})-(\d{2})T(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d(?:\.\d+)?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)$/.exec(value.trim());
        if (!iso) return '';
        const year = Number(iso[1]);
        const month = Number(iso[2]);
        const day = Number(iso[3]);
        const leap = year % 4 === 0 && (year % 100 !== 0 || year % 400 === 0);
        const days = [31, leap ? 29 : 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31];
        if (month < 1 || month > 12 || day < 1 || day > days[month - 1]) return '';
        date = new Date(value.trim());
    } else return '';
    return Number.isFinite(date.getTime()) ? date.toISOString().replace('T', ' ').slice(0, 16) : '';
}

module.exports = function(data, reportDay, release) {
    const sourceISO = '2026-10-15T01:21:52Z';
    const epoch = Date.parse(sourceISO) / 1000;
    const yesterday = new Date(Date.parse(reportDay) - 86400000).toISOString().slice(0, 10);
    const fixtures = [
        [sourceISO, sourceISO], [epoch, sourceISO], [String(epoch), sourceISO],
        [0, '1970-01-01T00:00:00Z'], ['0', '1970-01-01T00:00:00Z'],
        [-1, '1969-12-31T23:59:59Z'],
        ['', ''], [null, ''], [undefined, ''], ['not-a-date', ''],
        ['2026junk', ''], ['2026-13-15T01:21:52Z', ''], ['2026-02-30T01:21:52Z', ''],
        ['2026-10-15T01:21:52', ''], [Infinity, ''], [1e30, ''], [true, ''], [{}, ''],
        [reportDay + 'T00:00:01Z', reportDay + 'T00:00:01Z'],
        [Date.parse(reportDay + 'T00:00:02Z') / 1000, reportDay + 'T00:00:02Z'],
        [reportDay + 'T00:30:00+02:00', yesterday + 'T22:30:00Z'],
        [yesterday + 'T23:30:00-02:00', reportDay + 'T01:30:00Z'],
    ].map(([finished, iso], index) => ({job: 'timestamp-' + index, url: 'https://example.invalid/time-' + index,
        status: 'success', duration: 60, finished, iso}));
    fixtures.forEach(job => assert.equal(suppliedFinishedLabel(job.finished),
        job.iso ? job.iso.replace('T', ' ').slice(0, 16) : '', job.job));
    data.releases_data = {'timestamps': release([])};
    data.status_data = {'timestamps': fixtures};
    data.pr_data = null; data.pr_status = null;
    let suppliedJobs = [];
    if (process.argv[3]) {
        const supplied = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));
        suppliedJobs = Object.values(supplied.status_data || {}).flatMap(jobs => jobs || []);
        data.releases_data.supplied = release([]);
        data.status_data.supplied = suppliedJobs;
    }
    return async function({document, reportTest}) {
        const table = document.getElementById('release-timestamps').querySelector('.jobs-table');
        const rows = () => table.querySelectorAll('.job-row');
        const order = () => rows().map(row => row.reportJob.iso || '');
        const expectedOrder = fixtures.map(job => job.iso || '').sort();
        assert.deepEqual(order(), expectedOrder);
        rows().forEach(row => assert.equal(row.cells[2].textContent,
            row.reportJob.iso ? row.reportJob.iso.replace('T', ' ').slice(0, 16) : '', row.reportJob.job));
        const sourceRow = rows().find(row => row.reportJob.finished === sourceISO);
        assert.equal(sourceRow.cells[2].textContent, '2026-10-15 01:21');
        const header = table.querySelectorAll('th')[2];
        header.click(); assert.deepEqual(order(), expectedOrder.slice().reverse());
        header.click(); assert.deepEqual(order(), expectedOrder);
        if (suppliedJobs.length) {
            const suppliedRows = document.getElementById('release-supplied').querySelectorAll('.job-row');
            assert.equal(suppliedRows.length, suppliedJobs.length);
            suppliedRows.forEach(row => {
                const value = row.reportJob.finished;
                const expected = suppliedFinishedLabel(value);
                assert.equal(row.cells[2].textContent, expected);
            });
            console.log('PASS supplied Finished timestamps: ' + suppliedRows.length + ' actual job rows');
        }
        // Last 24 hours before generation: both reportDay times and the run that finished the
        // evening before, across UTC midnight.
        const recentToggle = document.getElementById('filter-recent');
        recentToggle.checked = true; recentToggle.dispatch('change');
        const generated = Date.parse(data.generated_at);
        const expectedRecent = fixtures.filter(job => job.iso &&
            Date.parse(job.iso) >= generated - 24 * 3600000 && Date.parse(job.iso) <= generated);
        assert.deepEqual(expectedRecent.map(job => job.iso).sort(),
            [yesterday + 'T22:30:00Z', reportDay + 'T00:00:01Z', reportDay + 'T00:00:02Z', reportDay + 'T01:30:00Z']);
        const visible = () => rows().filter(row => row.style.display !== 'none');
        assert.deepEqual(visible().map(row => row.reportJob.job).sort(), expectedRecent.map(job => job.job).sort());
        const summaryRow = document.querySelector('#tab-periodics .summary-row[data-release="timestamps"]');
        const passedCell = summaryRow.querySelector('.sum-passed');
        assert.equal(passedCell.textContent, `${expectedRecent.length}/${expectedRecent.length}`);
        assert.equal(summaryRow.querySelector('.sum-rate').textContent, '100%');
        const input = document.getElementById('report-filter');
        input.value = '^timestamp-18$'; input.dispatch('input');
        const deadline = Date.now() + 5000;
        while (reportTest.pendingRegex) {
            assert(Date.now() < deadline, 'timestamp regex did not settle');
            await new Promise(resolve => setTimeout(resolve, 5));
        }
        assert.equal(visible().length, 1);
        assert.equal(document.getElementById('filter-count').textContent, 'Jobs: 1/' + expectedRecent.length + ', Failures: 0/0');
        input.value = ''; input.dispatch('input');
        assert.equal(visible().length, expectedRecent.length);
        recentToggle.checked = false; recentToggle.dispatch('change');
        assert.equal(visible().length, fixtures.length);
        console.log('PASS Finished regressions: ISO/epoch seconds/zero/invalid, UTC boundaries, full-precision initial/click sorting, Last N hours across midnight/regex/reset and summary counts');
    };
};
