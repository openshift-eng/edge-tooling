// Render the PCP memory chart with the vendored Chart.js (no npm dependencies) and check
// the plotted stack, legend, tooltip, Total line and stats.
// Run with: python3 plugins/microshift-ci/scripts/tests/test_pcp_charts.py
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const PCP_GRAPHS = path.resolve(__dirname, '../pcp-graphs');

class Element {
    constructor(tag) {
        this.tagName = tag;
        this.children = [];
        this.style = {};
        this.attributes = {};
        this.text = '';
    }
    appendChild(child) { this.children.push(child); return child; }
    setAttribute(name, value) { this.attributes[name] = String(value); }
    addEventListener() {}
    get textContent() { return this.text + this.children.map(child => child.textContent).join(''); }
    set textContent(value) { this.text = String(value); this.children = []; }
}

class Canvas extends Element {
    constructor() {
        super('canvas');
        this.width = 800;
        this.height = 320;
    }
    getContext() {
        // Chart.js computes layout and stacking itself; drawing calls only need to exist.
        this.context = this.context || new Proxy({canvas: this}, {
            get(target, name) {
                if (name in target) return target[name];
                if (name === 'measureText') return text => ({width: String(text).length * 6});
                if (name === 'getLineDash') return () => [];
                return () => {};
            },
            set(target, name, value) { target[name] = value; return true; }
        });
        return this.context;
    }
}

function loadPcpCharts() {
    const context = vm.createContext({console});
    vm.runInContext(fs.readFileSync(path.join(PCP_GRAPHS, 'vendor/chart.umd.min.js'), 'utf8'), context,
        {filename: 'chart.umd.min.js'});
    const RealChart = context.Chart;
    const charts = [];
    context.document = {
        createElement: tag => tag === 'canvas' ? new Canvas() : new Element(tag),
        createTextNode: text => ({textContent: String(text)})
    };
    context.Chart = function(canvas, config) {
        const options = Object.assign({}, config.options, {animation: false});
        const chart = new RealChart(canvas, Object.assign({}, config, {options, platform: RealChart.BasicPlatform}));
        charts.push(chart);
        return chart;
    };
    vm.runInContext(fs.readFileSync(path.join(PCP_GRAPHS, 'pcp-charts.js'), 'utf8'), context,
        {filename: 'pcp-charts.js'});
    return {pcpCharts: context.pcpCharts, charts};
}

function plotted(chart, label) {
    const index = chart.data.datasets.findIndex(dataset => dataset.label === label);
    return Array.from(chart.getDatasetMeta(index).data,
        point => Math.round(chart.scales.y.getValueForPixel(point.y) * 100) / 100);
}

function main() {
    const {pcpCharts, charts} = loadPcpCharts();
    const grid = new Element('div');
    const used = [4, 10, 30, 50, 60, 60];
    const cached = [20, 30, 20, 8, 3, 3];
    const total = [64, 64, 64, 64, 64, 64];
    pcpCharts.renderMem(grid, {timestamps: used.map((_, i) => 't' + i), used_gb: used, cached_gb: cached, total_gb: total});
    assert.equal(charts.length, 1);
    const chart = charts[0];

    assert.deepEqual(plotted(chart, 'Used'), used, 'Used is the base of the memory stack');
    assert.deepEqual(plotted(chart, 'Cached'), used.map((value, i) => value + cached[i]), 'Cached is stacked on Used');
    assert.deepEqual(plotted(chart, 'Total'), total, 'Total is plotted at its raw value');

    assert.deepEqual(Array.from(chart.data.datasets, dataset => [dataset.label, dataset.fill, dataset.borderColor, dataset.backgroundColor]), [
        ['Used', 'origin', '#ef4444', 'rgba(239,68,68,0.4)'],
        ['Cached', '-1', '#f59e0b', 'rgba(245,158,11,0.4)'],
        ['Total', false, '#333', 'transparent']
    ]);
    assert.deepEqual(Array.from(chart.data.datasets[2].borderDash), [5, 3]);
    assert.deepEqual(Array.from(chart.legend.legendItems, item => [item.text, item.fillStyle, item.strokeStyle]), [
        ['Total', 'transparent', '#333'],
        ['Cached', 'rgba(245,158,11,0.4)', '#f59e0b'],
        ['Used', 'rgba(239,68,68,0.4)', '#ef4444']
    ]);
    const topMeta = chart.getSortedVisibleDatasetMetas()[0];
    assert.equal(chart.data.datasets[topMeta.index].label, 'Total', 'Total is drawn last, on top');

    const last = used.length - 1;
    const active = chart.getElementsAtEventForMode({type: 'mousemove', native: null,
        x: chart.scales.x.getPixelForValue(last), y: chart.chartArea.top + 1}, 'index', {intersect: false}, false);
    chart.tooltip.setActiveElements(active, {x: 0, y: 0});
    assert.deepEqual(Array.from(chart.tooltip.dataPoints, point => point.dataset.label + ': ' + point.formattedValue),
        ['Total: 64', 'Cached: 3', 'Used: 60']);

    const stats = grid.children[0].textContent;
    for (const expected of ['Peak Used: 60.00 GB', 'Peak Cached: 30.00 GB', 'Total: 64.00 GB']) {
        assert(stats.includes(expected), expected + ' in ' + stats);
    }
    console.log('PASS pcp memory chart: Used base, Cached on Used, raw Total on top, legend/tooltip order and raw values, stats');
}

try {
    main();
} catch (error) {
    console.error(error.stack || error);
    process.exit(1);
}
