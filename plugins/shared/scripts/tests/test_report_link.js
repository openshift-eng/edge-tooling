const assert = require('node:assert/strict');
const vm = require('node:vm');

// Loads REPORT_DATA from a generated report and checks the header link to the run's full HTML
// report artifact. expectedHref is the link the header must show; an empty value means the
// header must show no link (no URL, or one the renderer must refuse).
module.exports = function(data, reportHTML, expectedHref) {
    const sandbox = {window: {}};
    vm.runInNewContext(reportHTML.match(/<script>(window\.REPORT_DATA = [\s\S]*?;)<\/script>/)[1], sandbox);
    Object.keys(data).forEach(key => delete data[key]);
    Object.assign(data, JSON.parse(JSON.stringify(sandbox.window.REPORT_DATA)));
    return async function({document}) {
        const slot = document.getElementById('report-link');
        const links = slot.querySelectorAll('a');
        if (!expectedHref) {
            assert.equal(links.length, 0);
            assert.equal(slot.textContent, '');
            console.log('PASS report link: omitted for ' + JSON.stringify(data.report_url));
            return;
        }
        assert.equal(links.length, 1);
        const [link] = links;
        assert.equal(link.getAttribute('href'), expectedHref);
        assert.equal(link.getAttribute('target'), '_blank');
        assert.equal(link.getAttribute('rel'), 'noopener');
        assert.equal(link.getAttribute('title'), expectedHref);
        assert.equal(link.textContent, 'Open full report');
        assert.equal(slot.textContent, 'Open full report — this run’s HTML report artifact, in a new tab. ' +
            'To keep a local copy, right-click the link and choose Save Link As.');
        console.log('PASS report link: new-tab link to ' + expectedHref + ' with local copy guidance');
    };
};
