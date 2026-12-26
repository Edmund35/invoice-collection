const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../static/js/app.js'), 'utf8');

function functionsBetween(start, end) {
  return source.slice(source.indexOf(start), source.indexOf(end, source.indexOf(start)));
}

function createContext(api) {
  const elements = new Map();
  const context = vm.createContext({
    state: { invoices: [], collectionResult: null },
    _progressES: { close() { context.streamClosed = true; } },
    _collectionTaskId: 'task-1',
    _progressSSEIntentionalClose: false,
    streamClosed: false,
    renders: [],
    phases: [],
    messages: [],
    modalsClosed: [],
    fileInput: { value: 'selected.pdf' },
    api,
    t: (key, values) => key + (values?.error ? ' ' + values.error : ''),
    document: {
      getElementById(id) {
        if (!elements.has(id)) {
          const classes = new Set();
          elements.set(id, {
            style: { display: id === 'progressFooter' ? 'none' : '' },
            textContent: '',
            disabled: false,
            classList: {
              add(...names) { names.forEach(name => classes.add(name)); },
              remove(...names) { names.forEach(name => classes.delete(name)); },
              contains(name) { return classes.has(name); },
            },
          });
        }
        return elements.get(id);
      },
    },
    FormData: class { append() {} },
    setTimeout(callback) { callback(); },
    showUploadOverlay() { context.uploadOverlay = true; },
    hideUploadOverlay() { context.uploadOverlay = false; },
    setUploadOverlayPhase(phase) { context.phases.push(phase); },
    pruneArchiveEntries() {},
    renderBoard() { context.renders.push({ invoices: context.state.invoices, result: context.state.collectionResult }); },
    renderArchivePanel() {},
    progressModalSteps: () => [],
    appendLog() {},
    closeProgressModal() { context.modalsClosed.push('progressModal'); },
    toast(message, type) { context.messages.push({ message, type }); },
  });
  vm.runInContext(functionsBetween('async function refreshInvoiceData()', 'async function loadInvoices()'), context);
  vm.runInContext(functionsBetween('async function handleFiles(', '// ─── Load & Render Invoices'), context);
  vm.runInContext(functionsBetween('async function handleProgressEvent(', 'function appendLog('), context);
  return context;
}

const uploaded = [{ id: 18, filename: 'new-invoice.pdf', extract_status: 'done', total_amount: 236 }];
const unclassified = { categories: [], unclassified_invoices: uploaded };
const classified = {
  categories: [{ category_id: 'material', groups: [], ungrouped_invoices: uploaded }],
  unclassified_invoices: [],
};

test('upload immediately updates the list and unclassified board in the same render', async () => {
  const context = createContext(async (method, endpoint) => endpoint.endsWith('/result') ? unclassified : uploaded);
  context.uploadInvoicesXHR = async () => uploaded;
  await context.handleFiles([{}]);
  assert.deepEqual(context.state.invoices, uploaded);
  assert.equal(context.state.collectionResult, unclassified);
  assert.equal(context.renders.length, 1);
  assert.equal(context.renders[0].invoices, uploaded);
  assert.equal(context.renders[0].result, unclassified);
  assert.deepEqual(context.phases, ['upload', 'extract', 'done']);
  assert.equal(context.uploadOverlay, false);
  assert.equal(context.fileInput.value, '');
});

test('recognition stays active while the upload response is pending without a simulated timer', async () => {
  const context = createContext(async () => ({}));
  context.XMLHttpRequest = class {
    constructor() { this.upload = {}; context.request = this; }
    open() {}
    send() { this.upload.onload(); }
  };
  context.setTimeout = () => { throw new Error('Upload recognition must not use a simulated timer'); };
  vm.runInContext(functionsBetween('function uploadInvoicesXHR(', '// ─── Modal'), context);
  const pending = context.uploadInvoicesXHR({});
  assert.deepEqual(context.phases, ['classify']);
  context.request.status = 200;
  context.request.response = uploaded;
  context.request.onload();
  assert.deepEqual(await pending, uploaded);
});

test('completed collection waits for fresh data before showing the result button', async () => {
  let finishResult;
  const context = createContext(async (method, endpoint) => {
    if (endpoint.endsWith('/result')) return new Promise(resolve => { finishResult = resolve; });
    return uploaded;
  });
  const pending = context.handleProgressEvent({ step: 4, total: 4, percent: 100, status: 'done', message: 'Complete' });
  assert.equal(context.streamClosed, true);
  assert.equal(context.document.getElementById('progressFooter').style.display, 'none');
  assert.equal(context.renders.length, 0);
  finishResult(classified);
  await pending;
  assert.equal(context.state.collectionResult, classified);
  assert.deepEqual(context.state.invoices, uploaded);
  assert.equal(context.document.getElementById('progressFooter').style.display, 'flex');
  assert.equal(context.document.getElementById('progressCurrent').textContent, 'Complete');
});

test('failed automatic refresh leaves a retry action and keeps the previous complete snapshot', async () => {
  const context = createContext(async (method, endpoint) => {
    if (endpoint.endsWith('/result')) throw new Error('Temporary network failure');
    return uploaded;
  });
  const previous = { categories: [], unclassified_invoices: [] };
  context.state.collectionResult = previous;
  await context.handleProgressEvent({ step: 4, percent: 100, status: 'done', message: 'Complete' });
  assert.equal(context.state.collectionResult, previous);
  assert.equal(context.state.invoices.length, 0);
  assert.equal(context.document.getElementById('progressFooter').style.display, 'flex');
  assert.match(context.document.getElementById('progressCurrent').textContent, /collectionRefreshFailed/);
});

test('View Results retries both snapshots before closing the progress modal', async () => {
  let finishResult;
  const context = createContext(async (method, endpoint) => {
    if (endpoint.endsWith('/result')) return new Promise(resolve => { finishResult = resolve; });
    return uploaded;
  });
  const pending = context.viewCollectionResult();
  assert.equal(context.document.getElementById('btnViewResult').disabled, true);
  assert.equal(context.modalsClosed.length, 0);
  finishResult(classified);
  await pending;
  assert.equal(context.state.collectionResult, classified);
  assert.deepEqual(context.modalsClosed, ['progressModal']);
  assert.equal(context.document.getElementById('btnViewResult').disabled, false);
});

test('failed View Results refresh keeps the modal open for another retry', async () => {
  const context = createContext(async () => { throw new Error('Offline'); });
  await context.viewCollectionResult();
  assert.equal(context.modalsClosed.length, 0);
  assert.equal(context.document.getElementById('btnViewResult').disabled, false);
  assert.equal(context.messages.at(-1).type, 'warning');
});

test('saved upload is reported accurately when refreshing the page data fails', async () => {
  const context = createContext(async () => { throw new Error('Offline'); });
  context.uploadInvoicesXHR = async () => uploaded;
  await context.handleFiles([{}]);
  assert.match(context.messages.at(-1).message, /uploadRefreshFailed/);
  assert.equal(context.uploadOverlay, false);
});

test('cancelled collection also refreshes the current invoice list and board', async () => {
  const context = createContext(async (method, endpoint) => endpoint.endsWith('/result') ? unclassified : uploaded);
  await context.handleProgressEvent({ step: 1, percent: 30, status: 'cancelled' });
  assert.equal(context.state.collectionResult, unclassified);
  assert.deepEqual(context.state.invoices, uploaded);
});
