// Run one of the page scripts (app/static/js/*.js) in Node with a minimal
// fake browser, feed it Socket.IO events and calls, and print what it did.
//
// Usage: node page_harness.js <script.js> <scenario.json>
// scenario: {
//   pageConfig: {...},                 // the page's <script id="page-config">
//   responses: {"<url prefix>": json}, // fetch() answers (longest prefix wins);
//                                      // an object with "__status" answers with that HTTP status;
//                                      // {"__hang": true} never answers (until its signal aborts)
//   steps: [["event", name, payload] | ["call", fnName, [args]] | ["set", elementId, value]
//           | ["timers"]],             // "timers": run the setTimeout callbacks queued so far
//   runTimeouts: false                 // true: setTimeout callbacks run on the next tick
// }
// Output (JSON): text and classes of every element touched, active views,
// fetch calls, socket emits, alerts and navigation; `created` lists every
// element made with document.createElement (tag, text, innerHTML, className, href).
'use strict';
const fs = require('fs');
const vm = require('vm');

const [scriptPath, scenarioPath] = process.argv.slice(2);
const scenario = JSON.parse(fs.readFileSync(scenarioPath, 'utf8'));
const elements = new Map();
const fetches = [];
const emits = [];
const alerts = [];
const confirms = [];
const handlers = {};
const created = [];
const pendingTimeouts = [];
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

function respond(url, opts) {
    let best = null;
    for (const prefix of Object.keys(scenario.responses || {})) {
        if (url.startsWith(prefix) && (best === null || prefix.length > best.length)) best = prefix;
    }
    let body = best === null ? {} : scenario.responses[best];
    if (body && typeof body === 'object' && body.__hang) {
        return new Promise((resolve, reject) => {
            const signal = opts && opts.signal;
            if (signal) signal.addEventListener('abort', () => {
                const err = new Error('The operation was aborted');
                err.name = 'AbortError';
                reject(err);
            });
        });
    }
    let status = 200;
    if (body && typeof body === 'object' && !Array.isArray(body) && '__status' in body) {
        status = body.__status;
        body = Object.assign({}, body);
        delete body.__status;
    }
    return Promise.resolve({ ok: status >= 200 && status < 300, status, json: () => Promise.resolve(body) });
}

const storage = new Map();
const document = {
    referrer: '',
    documentElement: makeElement('html'),
    head: makeElement('head'),
    body: makeElement('body'),
    getElementById,
    createElement: tag => {
        const e = makeElement(null);
        e.tagName = String(tag || '').toUpperCase();
        created.push(e);
        return e;
    },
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
    confirm: msg => { confirms.push(String(msg)); return true; },
    // scenario.runTimeouts: run setTimeout callbacks (once, on the next tick)
    setTimeout: fn => {
        if (typeof fn !== 'function') return 0;
        if (scenario.runTimeouts) setImmediate(fn);
        else pendingTimeouts.push(fn);
        return 0;
    },
    clearTimeout() {},
    setInterval: () => 0,
    clearInterval() {},
    requestAnimationFrame: () => 0,
    fetch(url, opts) {
        opts = opts || {};
        fetches.push({ url, method: opts.method || 'GET', body: opts.body ? JSON.parse(opts.body) : null });
        return respond(url, opts);
    },
    io: () => ({
        on(name, fn) { handlers[name] = fn; },
        emit(name, payload) { emits.push([name, payload]); },
    }),
    AbortController, JSON, Math, Date, Promise, Number, String, Array, Object, Set, Map, Error, parseInt, parseFloat, isNaN,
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
        } else if (kind === 'timers') {
            pendingTimeouts.splice(0).forEach(fn => fn());
        }
        for (let i = 0; i < 5; i++) await flush();
    }
    const out = { elements: {}, activeViews: [], fetches, emits, alerts, location: location.href,
                  reloaded: !!location.reloaded, confirms,
                  created: created.map(e => ({
                      tag: e.tagName, text: e.textContent, html: e.innerHTML,
                      className: typeof e.className === 'string' ? e.className : '',
                      href: typeof e.href === 'string' ? e.href : '',
                  })) };
    for (const [id, el] of elements) {
        out.elements[id] = { text: el.textContent, classes: [...el._classes] };
        if (id.startsWith('view-') && el._classes.has('active')) out.activeViews.push(id);
    }
    process.stdout.write(JSON.stringify(out));
})().catch(err => {
    process.stderr.write(String(err && err.stack || err));
    process.exit(1);
});
