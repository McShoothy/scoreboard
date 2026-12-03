// Run one of the page scripts (app/static/js/*.js) in Node with a minimal
// fake browser, feed it Socket.IO events and calls, and print what it did.
//
// Usage: node page_harness.js <script.js> <scenario.json>
// scenario: {
//   pageConfig: {...},                 // the page's <script id="page-config">
//   responses: {"<url prefix>": json}, // fetch() answers (longest prefix wins)
//   steps: [["event", name, payload] | ["call", fnName, [args]] | ["set", elementId, value]]
// }
// Output (JSON): text and classes of every element touched, active views,
// fetch calls, socket emits, alerts and navigation.
'use strict';
const fs = require('fs');
const vm = require('vm');

const [scriptPath, scenarioPath] = process.argv.slice(2);
const scenario = JSON.parse(fs.readFileSync(scenarioPath, 'utf8'));
const elements = new Map();
const fetches = [];
const emits = [];
const alerts = [];
const handlers = {};
const location = { href: '', reload() { this.reloaded = true; } };

function makeElement(id) {
    const classes = new Set();
    const el = {
        id,
        textContent: '',
        innerHTML: '',
        value: '',
        style: {},
        dataset: {},
        children: [],
        firstChild: null,
        classList: {
            add: (...c) => c.forEach(x => classes.add(x)),
            remove: (...c) => c.forEach(x => classes.delete(x)),
            contains: c => classes.has(c),
            toggle: c => (classes.has(c) ? classes.delete(c) : classes.add(c)),
        },
        _classes: classes,
        appendChild(child) { this.children.push(child); return child; },
        insertBefore(child) { this.children.push(child); return child; },
        remove() {},
        querySelector: () => makeElement(null),
        querySelectorAll: () => [],
        addEventListener() {},
        setAttribute() {},
        getBoundingClientRect: () => ({ width: 0, height: 0, top: 0, left: 0 }),
        // Like a browser without a user gesture: the request is refused
        requestFullscreen: () => Promise.reject(new Error('no user gesture')),
    };
    // Anything else a page calls on an element is a no-op
    return new Proxy(el, {
        get(target, prop) {
            if (prop in target || typeof prop === 'symbol') return target[prop];
            return () => {};
        },
    });
}

function getElementById(id) {
    if (id === 'page-config') {
        return { textContent: JSON.stringify(scenario.pageConfig) };
    }
    if (!elements.has(id)) elements.set(id, makeElement(id));
    return elements.get(id);
}

function respond(url) {
    let best = null;
    for (const prefix of Object.keys(scenario.responses || {})) {
        if (url.startsWith(prefix) && (best === null || prefix.length > best.length)) best = prefix;
    }
    const body = best === null ? {} : scenario.responses[best];
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(body) });
}

const storage = new Map();
const document = {
    referrer: '',
    documentElement: makeElement('html'),
    head: makeElement('head'),
    body: makeElement('body'),
    getElementById,
    createElement: () => makeElement(null),
    querySelector: () => null,
    querySelectorAll: sel => (sel === '.view'
        ? [...elements.values()].filter(e => e.id && e.id.startsWith('view-'))
        : []),
    addEventListener() {},
};

const context = {
    document,
    window: { location, addEventListener() {} },
    location,
    navigator: {},
    console: { log() {}, warn() {}, error() {}, info() {} },
    localStorage: {
        getItem: k => (storage.has(k) ? storage.get(k) : null),
        setItem: (k, v) => storage.set(k, String(v)),
        removeItem: k => storage.delete(k),
    },
    alert: msg => alerts.push(String(msg)),
    confirm: () => true,
    setTimeout: () => 0,
    clearTimeout() {},
    setInterval: () => 0,
    clearInterval() {},
    requestAnimationFrame: () => 0,
    fetch(url, opts) {
        opts = opts || {};
        fetches.push({ url, method: opts.method || 'GET', body: opts.body ? JSON.parse(opts.body) : null });
        return respond(url);
    },
    io: () => ({
        on(name, fn) { handlers[name] = fn; },
        emit(name, payload) { emits.push([name, payload]); },
    }),
    JSON, Math, Date, Promise, Number, String, Array, Object, Set, Map, Error, parseInt, parseFloat, isNaN,
};
context.window.document = document;
vm.createContext(context);

const flush = () => new Promise(resolve => setImmediate(resolve));

(async () => {
    vm.runInContext(fs.readFileSync(scriptPath, 'utf8'), context, { filename: scriptPath });
    if (handlers.connect) handlers.connect();
    for (let i = 0; i < 5; i++) await flush();
    for (const [kind, name, arg] of scenario.steps || []) {
        if (kind === 'event') {
            if (handlers[name]) handlers[name](arg);
        } else if (kind === 'call') {
            vm.runInContext(name, context)(...(arg || []));
        } else if (kind === 'set') {
            getElementById(name).value = arg;
        }
        for (let i = 0; i < 5; i++) await flush();
    }
    const out = { elements: {}, activeViews: [], fetches, emits, alerts, location: location.href };
    for (const [id, el] of elements) {
        out.elements[id] = { text: el.textContent, classes: [...el._classes] };
        if (id.startsWith('view-') && el._classes.has('active')) out.activeViews.push(id);
    }
    process.stdout.write(JSON.stringify(out));
})().catch(err => {
    process.stderr.write(String(err && err.stack || err));
    process.exit(1);
});
