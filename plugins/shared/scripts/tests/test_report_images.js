const assert = require('node:assert/strict');
const vm = require('node:vm');

// Loads REPORT_DATA from a report generated with container image health data and
// drives the Image Health tab: the release-by-repository grade matrix (columns,
// existing grade badges, missing repositories), its column sorting, the Latest
// only control scoping and the per-release detail sections.
module.exports = function(data, reportHTML) {
    const sandbox = {window: {}};
    vm.runInNewContext(reportHTML.match(/<script>(window\.REPORT_DATA = [\s\S]*?;)<\/script>/)[1], sandbox);
    Object.keys(data).forEach(key => delete data[key]);
    Object.assign(data, JSON.parse(JSON.stringify(sandbox.window.REPORT_DATA)));
    return async function({document, reportTest}) {
        const imagesTab = document.getElementById('tab-images');
        const matrix = () => document.querySelector('#tab-images .grade-matrix');
        const rows = () => Array.from(matrix().querySelectorAll('tbody .summary-row'));
        const names = () => rows().map(row => row.querySelector('td a').textContent);

        // Matrix instead of the former list: one row per release, one column per repository.
        assert.equal(document.querySelector('#tab-images .toc-header h3').textContent, 'Image Health Summary');
        assert.equal(matrix().getAttribute('data-default-sort'), 'keep');
        const headers = matrix().querySelectorAll('thead th');
        assert.deepEqual(headers.map(th => th.textContent), ['Release', 'microshift', 'greenboot']);
        assert.equal(headers[1].getAttribute('title'),
            'registry.example/microshift/microshift, registry.example/old-namespace/microshift');
        assert.equal(headers[1].getAttribute('scope'), 'col');
        assert.equal(headers[1].getAttribute('data-sort-type'), 'number');
        assert.deepEqual(names(), ['main', '4.20', '4.19']);

        // Rows link to their per-release section and show the latest grades by architecture with the
        // same colored letter badges the detail tables use.
        const [main, four20, four19] = rows();
        const mainLink = main.querySelector('td a');
        assert.equal(mainLink.textContent, 'main');
        assert.equal(mainLink.getAttribute('href'), '#images-main');
        assert.equal(main.getAttribute('data-release'), 'main');
        const expectGrades = (row, index, sortValue, expected) => {
            const cell = row.cells[index + 1];
            assert.equal(cell.className, 'grade-cell');
            assert.equal(cell.getAttribute('data-sort-value'), sortValue);
            const grades = cell.querySelectorAll('.summary-arch-grade').map(pair => {
                const badge = pair.querySelector('.grade-badge');
                return [pair.textContent, badge.className];
            });
            assert.deepEqual(grades, expected);
        };
        expectGrades(main, 0, '4', [['x86_64 F', 'grade-badge grade-f']]);
        expectGrades(main, 1, '1', [['x86_64 B', 'grade-badge grade-b']]);
        expectGrades(four20, 0, '1', [['arm64 B', 'grade-badge grade-b'], ['x86_64 A', 'grade-badge grade-a']]);
        // A repository without a grade keeps an explicit N/A badge.
        expectGrades(four20, 1, null, [['x86_64 N/A', 'grade-badge grade-na']]);
        expectGrades(four19, 0, '3', [['x86_64 D', 'grade-badge grade-d']]);
        // A repository missing from a release is a dash, not a misleading grade.
        const missing = four19.cells[2];
        assert.equal(missing.textContent, '\u2014');
        assert.equal(missing.className, 'grade-cell summary-na');
        assert.equal(missing.getAttribute('title'), 'no images for this release');
        assert.equal(missing.getAttribute('data-sort-value'), null);

        // Grade columns sort numerically, best grade first ascending.
        headers[1].click();
        assert.deepEqual(names(), ['4.20', '4.19', 'main']);
        headers[1].click();
        assert.deepEqual(names(), ['main', '4.19', '4.20']);
        headers[0].click();
        assert.deepEqual(names(), ['4.19', '4.20', 'main']);

        // Latest only filters the per-repository version tables, never the matrix.
        const latest = document.getElementById('filter-latest-images');
        const versionRows = () => Array.from(imagesTab.querySelectorAll('.versions-table tbody tr'));
        assert.equal(versionRows().length, 6);
        latest.checked = true;
        latest.dispatch('change');
        assert.deepEqual(versionRows().map(row => row.style.display !== 'none'),
            [true, true, true, false, true, true]);
        assert(rows().every(row => row.style.display !== 'none'));
        assert.deepEqual(names(), ['4.19', '4.20', 'main']);
        latest.checked = false;
        latest.dispatch('change');
        assert(versionRows().every(row => row.style.display !== 'none'));

        // Detail sections still show every repository of their release.
        const section419 = document.getElementById('images-4.19');
        assert.deepEqual(Array.from(section419.querySelectorAll('h3')).map(el => el.textContent), ['microshift']);
        const section420 = document.getElementById('images-4.20');
        assert.deepEqual(Array.from(section420.querySelectorAll('h3')).map(el => el.textContent), ['microshift', 'greenboot']);
        assert(section420.querySelector('.versions-table'));

        // Without image data the tab explains itself instead of showing an empty matrix.
        reportTest.data.images_tab_data = null;
        imagesTab.textContent = '';
        reportTest.renderImages(imagesTab);
        assert(imagesTab.textContent.includes('No container image data available.'));
        assert.equal(matrix(), null);
        console.log('PASS Image Health summary matrix: dynamic repository columns, latest-grade letter badges, N/A and missing repositories, grade sorting, Latest only scoping and empty state');
    };
};
