// Run app/static/js/ipad.js (or another controller script) in Node with a
// fake browser whose Socket.IO connection supports acknowledgements, timeouts
// and disconnects, and whose clock can be moved.
//
// Usage: node ipad_harness.js <script.js> <scenario.json>
// scenario: {
//   pageConfig: {...},
//   now: 1700000000000,                 // Date.now() at start (ms)
//   connected: true,                    // socket.connected at start
//   confirmAnswer: true,                // what confirm() answers
//   responses: {"<url prefix>": json | [json, json, ...]},
//       // longest prefix wins; a list is answered in order (the last repeats);
//       // {"__status": 409, ...} answers with that status; {"__network": true} rejects;
//       // {"__hang": true} never answers until a "release" step
//   steps: [
//     ["event", name, payload]          // a server event reaches the page
//     ["call", fnName, [args]]          // the operator taps something
//     ["set", elementId, value]         // type into an input
//     ["ack", eventName, response]      // the server answers the oldest pending emit of that event
//     ["ackTimeout", eventName]         // ... or never answers (the emit times out)
//     ["disconnect"] | ["connect"]      // the socket drops / comes back
//     ["advance", ms]                   // time passes (no timers run)
//     ["timers"]                        // run the setTimeout callbacks queued so far
//     ["eval", expression]              // record the value of an expression (in `evals`)
//     ["release", urlPrefix, json]      // answer the oldest hanging fetch to that URL
//   ]
// }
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
const ioHandlers = {};
const windowHandlers = {};
const pendingTimeouts = [];
const pendingAcks = [];
const evals = [];
const location = { href: '', pathname: '/input/tournament/1/ipad', reload() { this.reloaded = true; } };
let fakeNow = scenario.now || 1700000000000;
const responseCounters = {};
const hanging = [];

function makeElement(id) {
    const classes = new Set();
    const el = {
        id,
        textContent: '',
        innerHTML: '',
        value: '',
        disabled: false,
        className: '',
        style: {},
        dataset: {},
        children: [],
        classList: {
            add: (...c) => c.forEach(x => classes.add(x)),
            remove: (...c) => c.forEach(x => classes.delete(x)),
            contains: c => classes.has(c),
            toggle: (c, force) => {
                const on = force === undefined ? !classes.has(c) : !!force;
                if (on) classes.add(c); else classes.delete(c);
                return on;
            },
        },
        _classes: classes,
        appendChild(child) { this.children.push(child); return child; },
        remove() {},
        querySelector: () => makeElement(null),
        querySelectorAll: () => [],
        addEventListener() {},
        setAttribute() {},
    };
    return new Proxy(el, {
        get(target, prop) {
            if (prop in target || typeof prop === 'symbol') return target[prop];
            return () => {};
        },
    });
}

function getElementById(id) {
    if (id === 'page-config') return { textContent: JSON.stringify(scenario.pageConfig) };
    if (!elements.has(id)) elements.set(id, makeElement(id));
    return elements.get(id);
}

function respond(url) {
    let best = null;
    for (const prefix of Object.keys(scenario.responses || {})) {
        if (url.startsWith(prefix) && (best === null || prefix.length > best.length)) best = prefix;
    }
    let body = best === null ? {} : scenario.responses[best];
    if (Array.isArray(body) && body.length && body.every(b => b && typeof b === 'object' && !Array.isArray(b) && '__seq' in b)) {
        const n = responseCounters[best] = (responseCounters[best] || 0) + 1;
        body = body[Math.min(n, body.length) - 1].__seq;
    }
    if (body && typeof body === 'object' && body.__network) {
        return Promise.reject(new TypeError('Failed to fetch'));
    }
    if (body && typeof body === 'object' && body.__hang) {
        return new Promise(resolve => hanging.push({ url, resolve }));
    }
    let status = 200;
    if (body && typeof body === 'object' && !Array.isArray(body) && '__status' in body) {
        status = body.__status;
        body = Object.assign({}, body);
        delete body.__status;
    }
    return Promise.resolve({ ok: status >= 200 && status < 300, status, json: () => Promise.resolve(body) });
}

const storage = new Map(Object.entries(scenario.localStorage || {}));
const document = {
    getElementById,
    createElement: () => makeElement(null),
    querySelector: () => null,
    querySelectorAll: () => [],
    addEventListener() {},
};

const socket = {
    connected: scenario.connected !== false,
    on(name, fn) { handlers[name] = fn; },
    emit(name, payload, cb) {
        emits.push([name, payload]);
        if (typeof cb === 'function') pendingAcks.push({ name, cb, timeout: false });
    },
    timeout() {
        return {
            emit(name, payload, cb) {
                emits.push([name, payload]);
                pendingAcks.push({ name, cb, timeout: true });
            },
        };
    },
    io: { on(name, fn) { ioHandlers[name] = fn; } },
    // For "eval" steps that need a server event in the middle of a call
    _fire(name, payload) { if (handlers[name]) handlers[name](payload); },
};

class FakeDate extends Date {
    constructor(...args) { super(...(args.length ? args : [fakeNow])); }
    static now() { return fakeNow; }
}

const context = {
    document,
    window: { location, addEventListener(name, fn) { windowHandlers[name] = fn; } },
    location,
    navigator: {},
    console: { log() {}, warn() {}, error() {}, info() {} },
    localStorage: {
        getItem: k => (storage.has(k) ? storage.get(k) : null),
        setItem: (k, v) => storage.set(k, String(v)),
        removeItem: k => storage.delete(k),
    },
    alert: msg => alerts.push(String(msg)),
    confirm: msg => { confirms.push(String(msg)); return scenario.confirmAnswer !== false; },
    setTimeout: fn => { if (typeof fn === 'function') pendingTimeouts.push(fn); return pendingTimeouts.length; },
    clearTimeout() {},
    setInterval: () => 0,
    clearInterval() {},
    fetch(url, opts) {
        opts = opts || {};
        fetches.push({ url, method: opts.method || 'GET', body: opts.body ? JSON.parse(opts.body) : null });
        return respond(url);
    },
    io: () => socket,
    Date: FakeDate,
    JSON, Math, Promise, Number, String, Array, Object, Set, Map, Error, TypeError, parseInt, parseFloat, isNaN,
};
context.window.document = document;
vm.createContext(context);

const flush = () => new Promise(resolve => setImmediate(resolve));

function takeAck(name) {
    const i = pendingAcks.findIndex(a => a.name === name);
    if (i < 0) throw new Error('no pending ack for ' + name);
    return pendingAcks.splice(i, 1)[0];
}

(async () => {
    vm.runInContext(fs.readFileSync(scriptPath, 'utf8'), context, { filename: scriptPath });
    if (socket.connected && handlers.connect) handlers.connect();
    for (let i = 0; i < 8; i++) await flush();
    for (const [kind, name, arg] of scenario.steps || []) {
        if (kind === 'event') {
            if (handlers[name]) handlers[name](arg);
        } else if (kind === 'call') {
            vm.runInContext(name, context)(...(arg || []));
        } else if (kind === 'set') {
            getElementById(name).value = arg;
        } else if (kind === 'ack') {
            const ack = takeAck(name);
            if (ack.timeout) ack.cb(null, arg); else ack.cb(arg);
        } else if (kind === 'ackTimeout') {
            const ack = takeAck(name);
            if (ack.timeout) ack.cb(new Error('operation has timed out'));
        } else if (kind === 'disconnect') {
            socket.connected = false;
            if (handlers.disconnect) handlers.disconnect('transport close');
        } else if (kind === 'connect') {
            socket.connected = true;
            if (handlers.connect) handlers.connect();
        } else if (kind === 'advance') {
            fakeNow += name;
        } else if (kind === 'timers') {
            pendingTimeouts.splice(0).forEach(fn => fn());
        } else if (kind === 'release') {
            const i = hanging.findIndex(h => h.url.startsWith(name));
            if (i < 0) throw new Error('no hanging fetch for ' + name);
            const h = hanging.splice(i, 1)[0];
            let status = 200;
            let body = arg;
            if (body && typeof body === 'object' && '__status' in body) {
                status = body.__status;
                body = Object.assign({}, body);
                delete body.__status;
            }
            h.resolve({ ok: status >= 200 && status < 300, status, json: () => Promise.resolve(body) });
        } else if (kind === 'eval') {
            evals.push(vm.runInContext(name, context));
        }
        for (let i = 0; i < 8; i++) await flush();
    }
    const out = { elements: {}, fetches, emits, alerts, confirms, evals, location: location.href,
                  reloaded: !!location.reloaded, pendingAcks: pendingAcks.map(a => a.name),
                  queuedTimeouts: pendingTimeouts.length };
    for (const [id, el] of elements) {
        out.elements[id] = { text: String(el.textContent), classes: [...el._classes], display: el.style.display,
                             disabled: !!el.disabled, html: String(el.innerHTML || '') };
    }
    process.stdout.write(JSON.stringify(out));
})().catch(err => {
    process.stderr.write(String(err && err.stack || err));
    process.exit(1);
});
