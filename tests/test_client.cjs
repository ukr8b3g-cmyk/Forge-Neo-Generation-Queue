// Portable tests of the real client script; only Node's standard library is used.
const assert = require('node:assert/strict');
const {webcrypto} = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const {test} = require('node:test');
const source = fs.readFileSync(path.join(__dirname, '../javascript/generation_queue.js'), 'utf8');

test('model inputs are separate from native inputs and output trimming', () => {
    const {context, api} = client();
    context.create_submit_args = args => Array.from(args).slice(0, -5);
    const modules = ['vae.safetensors', 'encoder.safetensors'];
    const values = api.submitSnapshot(3, 'old', 'prompt A', 42, 'model A', modules, 'Automatic', [], null, '', '', '');
    modules.length = 0;
    assert.deepEqual(JSON.parse(JSON.stringify(values.slice(1))),
        ['prompt A', 42, 'model A', ['vae.safetensors', 'encoder.safetensors'], 'Automatic']);
    assert.match(values[0], /^fq:/);
});

test('model inputs keep click-time values while waiting for options', async () => {
    const c = client({options: {}});
    const modules = ['old.safetensors'];
    const pending = c.api.submitSnapshot(2, 'old', 'prompt', 'model A', modules, 'FP8');
    modules[0] = 'new.safetensors';
    c.loadOptions({forge_generation_queue_enabled: true});
    assert.deepEqual(JSON.parse(JSON.stringify((await pending).slice(1))),
        ['prompt', 'model A', ['old.safetensors'], 'FP8']);
});

test('OFF native submit does not receive appended model inputs', () => {
    const {context, api} = client({options: {forge_generation_queue_enabled: false}});
    let received;
    context.submit = (...args) => { received = args; return ['task(native)', args[1]]; };
    const result = api.submitSnapshot(2, 'old', 'prompt', 'model B', [], 'Automatic', [], null, '', '', '');
    assert.deepEqual(received, ['old', 'prompt', [], null, '', '', '']);
    assert.deepEqual(JSON.parse(JSON.stringify(result)), ['task(native)', 'prompt', 'model B', [], 'Automatic']);
});

function client({stored = null, storageDenied = false, navigationType = 'navigate', historyState = null, locks, nodes = {},
    options = {forge_generation_queue_enabled: true}, load = true} = {}) {
    let interval;
    let intervalMs;
    let polls = 0;
    let timerId = 0;
    let clock = Date.now();
    let optionsAvailable;
    const timers = new Map();
    const requests = [];
    const context = {
        // Deliberately omit randomUUID, as on an HTTP LAN origin.
        crypto: {getRandomValues: values => webcrypto.getRandomValues(values)},
        sessionStorage: {
            getItem() { if (storageDenied) throw Error('denied'); return stored; },
            setItem(key, value) { stored = value; },
        },
        Date: {now: () => clock},
        performance: {getEntriesByType: () => [{type: navigationType}]},
        navigator: {locks},
        history: {state: historyState, replaceState(state) { this.state = state; }},
        addEventListener() {},
        opts: {...options},
        gradioApp: () => ({getElementById: id => nodes[id] || (id === 'fq_poll' ? {click() {
            polls++;
            requests.push(JSON.parse(context.forgeGenerationQueue.pollArgs()));
        }} : null)}),
        onUiLoaded() {}, onOptionsChanged() {},
        onOptionsAvailable(fn) { optionsAvailable = fn; if (Object.keys(context.opts).length) fn(); },
        setInterval(fn, delay) { interval = fn; intervalMs = delay; }, clearInterval() {},
        setTimeout(fn, delay) { timers.set(++timerId, {fn, delay}); return timerId; },
        clearTimeout(id) { timers.delete(id); },
        create_submit_args: args => [...args],
        submit: (...args) => ['native', ...args], requestProgress() {},
    };
    // Capture the normal timer without starting a service or an actual interval.
    context.onUiLoaded = fn => { context.loaded = fn; };
    context.window = context;
    vm.runInNewContext(source, context);
    context.loaded();
    const beginLoad = () => requests.push(JSON.parse(context.forgeGenerationQueue.pollArgs()));
    if (load) beginLoad();
    return {context, api: context.forgeGenerationQueue, stored: () => stored,
        tick: () => interval(), polls: () => polls,
        intervalMs: () => intervalMs,
        beginLoad, lastRequest: () => requests.at(-1),
        advance: ms => { clock += ms; },
        loadOptions: value => { context.opts = value; optionsAvailable(); },
        runTimeouts: delay => { for (const [id, timer] of [...timers]) if (timer.delay === delay) { timers.delete(id); timer.fn(); } }};
}

test('HTTP origin initializes and creates distinct cryptographic IDs', () => {
    const {api, stored} = client();
    api.receive(JSON.stringify({ready: true, rows: [], busy: false}));
    const ids = Array.from({length: 100}, () => api.submit('old', 'prompt')[0]);
    assert.match(stored(), /^[a-f0-9]{32}$/);
    ids.forEach(id => assert.match(id, /^fq:[a-f0-9]{32}:[a-f0-9]{32}$/));
    assert.equal(new Set(ids).size, 100);
    assert.notEqual(JSON.parse(api.pollArgs()).poll_id, JSON.parse(api.pollArgs()).poll_id);
});

test('denied session storage still allows submission', () => {
    const {api} = client({storageDenied: true});
    api.receive(JSON.stringify({ready: true, rows: [], busy: false}));
    assert.match(api.submit('old')[0], /^fq:[a-f0-9]{32}:[a-f0-9]{32}$/);
});

test('same-tab reload reuses client identity', () => {
    const first = client();
    const next = client({stored: first.stored(), navigationType: 'reload'});
    assert.equal(next.stored(), first.stored());
    assert.equal(JSON.parse(first.api.pollArgs()).token, JSON.parse(next.api.pollArgs()).token);
});

test('OFF uses native submission when the queue is idle', () => {
    const {context, api} = client();
    context.opts.forge_generation_queue_enabled = false;
    api.receive(JSON.stringify({ready: true, rows: [], busy: false}));
    assert.deepEqual(Array.from(api.submit('task', 'prompt')), ['native', 'task', 'prompt']);
});

test('an opener child gets its own queue and reconnects to it after reload', () => {
    const parent = client();
    const child = client({stored: parent.stored()});
    assert.notEqual(child.lastRequest().token, parent.lastRequest().token);
    const refreshed = client({stored: child.stored(), navigationType: 'reload'});
    assert.equal(refreshed.lastRequest().token, child.lastRequest().token);
});

test('confirmed unavailable stops retries and leaves Generate native', () => {
    const c = client();
    c.api.pollFinished(JSON.stringify({...c.lastRequest(), ready: false, unavailable: true, message: 'Check the startup log.'}));
    c.advance(30000); c.tick();
    assert.equal(c.polls(), 0);
    assert.equal(c.api.submit('task', 'prompt')[0], 'native');
});

test('HTTP history back restores the owner without giving it to an opener child', () => {
    const a = client({historyState: {hostPage: 7}});
    const token = a.lastRequest().token;
    const returned = client({stored: token, navigationType: 'back_forward', historyState: a.context.history.state});
    assert.equal(returned.lastRequest().token, token);
    assert.equal(returned.context.history.state.hostPage, 7);
    const child = client({stored: token, navigationType: 'navigate'});
    assert.notEqual(child.lastRequest().token, token);
    const revisited = client({stored: child.stored(), navigationType: 'back_forward', historyState: a.context.history.state});
    assert.equal(revisited.stored(), token);
});

test('a copied reload identity must acquire its own lock before submitting or polling', async () => {
    const held = new Set();
    const locks = {async request(name, options, callback) {
        await Promise.resolve();
        if (held.has(name)) return callback(null);
        held.add(name);
        try { return await callback({name}); }
        finally { held.delete(name); }
    }};
    const stored = 'b'.repeat(32);
    const first = client({stored, locks, navigationType: 'reload', load: false});
    const child = client({stored, locks, navigationType: 'reload', load: false});
    const pending = child.api.submit('task', 'clicked');
    const [original, duplicate] = await Promise.all([first.api.pollArgs(), child.api.pollArgs()]);
    assert.equal(JSON.parse(original).token, stored);
    const owner = JSON.parse(duplicate).token;
    assert.notEqual(owner, stored);
    assert.equal((await pending)[0].split(':')[1], owner);
});

test('enabled idle polling slows down and a submit bypasses the idle deadline', () => {
    const c = client();
    const empty = () => c.api.pollFinished(JSON.stringify({...c.lastRequest(), ready: true, enabled: true, rows: [], busy: false}));
    empty();
    for (let i = 0; i < 80; i++) {
        c.advance(750);
        const previous = c.polls();
        c.tick();
        if (c.polls() > previous) empty();
    }
    assert.equal(c.polls(), 11);
    c.api.submit('task', 'prompt');
    c.runTimeouts(100);
    assert.equal(c.polls(), 12);
});

test('startup submits three distinct jobs before the first status reply', () => {
    const c = client();
    const args = ['old', 'original prompt'];
    const submitted = Array.from({length: 3}, () => c.api.submit(...args));
    args[1] = 'later prompt';
    assert.ok(submitted.every(values => Array.isArray(values) && values[1] === 'original prompt'));
    assert.equal(new Set(submitted.map(values => values[0])).size, 3);
    submitted.forEach(values => assert.match(values[0], /^fq:[a-f0-9]{32}:[a-f0-9]{32}$/));
    c.runTimeouts(10000); // A slow status response no longer expires a Generate click.
    c.runTimeouts(100);
    assert.equal(c.polls(), 0, 'Do not overlap the load request');
    c.api.receive(JSON.stringify({ready: true, rows: [], busy: false}));
    assert.equal(submitted.length, 3);
});

test('UI hooks do not click the poll button before Gradio load', () => {
    const c = client({load: false});
    c.tick();
    assert.equal(c.polls(), 0);
    assert.match(c.api.submit('old', 'prompt')[0], /^fq:/);
    c.runTimeouts(100);
    assert.equal(c.polls(), 0);
    c.beginLoad();
    c.api.receive(JSON.stringify({ready: true, rows: [], busy: false}));
    c.tick();
    assert.equal(c.polls(), 1);
});

test('only missing local settings delay submission and clicked inputs are preserved', async () => {
    const c = client({options: {}});
    const args = ['old', 'original prompt'];
    const submitted = c.api.submit(...args);
    assert.equal(typeof submitted.then, 'function');
    args[1] = 'later prompt';
    c.loadOptions({forge_generation_queue_enabled: true});
    const values = await submitted;
    assert.match(values[0], /^fq:/);
    assert.equal(values[1], 'original prompt');
    assert.equal(c.polls(), 0, 'No status response is needed to submit');
});

test('settings timeout rejects without submitting when settings arrive late', async () => {
    const c = client({options: {}});
    const submitted = c.api.submit('old', 'prompt');
    const rejected = assert.rejects(submitted, /settings did not finish loading/);
    c.runTimeouts(10000);
    await rejected;
    c.loadOptions({forge_generation_queue_enabled: true});
    c.runTimeouts(100);
    assert.equal(c.polls(), 0, 'The expired click must not schedule a delayed submission');
    assert.match(c.api.submit('new', 'manual retry')[0], /^fq:/);
});

test('initial OFF settings choose native generation once options are known', async () => {
    const c = client({options: {}});
    const submitted = c.api.submit('old', 'prompt');
    c.loadOptions({forge_generation_queue_enabled: false});
    assert.deepEqual(Array.from(await submitted), ['native', 'old', 'prompt']);
});

test('known OFF is native even before the first status reply', () => {
    const c = client({options: {forge_generation_queue_enabled: false}});
    assert.deepEqual(Array.from(c.api.submit('old', 'prompt')), ['native', 'old', 'prompt']);
});

test('OFF while accepted jobs remain never falls back to native generation', () => {
    const c = client({options: {forge_generation_queue_enabled: false}});
    c.api.receive(JSON.stringify({ready: true, rows: [], busy: true}));
    assert.throws(() => c.api.submit('old', 'prompt'), /switched OFF/);
});

test('stale empty status cannot stop polling after a startup submission and OFF', () => {
    const c = client();
    c.api.submit('old', 'prompt');
    c.runTimeouts(100);
    c.context.opts.forge_generation_queue_enabled = false;
    c.api.receive(JSON.stringify({ready: true, enabled: false, rows: [], busy: false}));
    assert.equal(c.polls(), 1, 'The deferred check must run immediately even after OFF');
    c.api.receive(JSON.stringify({ready: true, enabled: false, rows: [], busy: false, result_seq: 3}));
    c.tick();
    assert.equal(c.lastRequest().ack, 3);
    c.api.receive(JSON.stringify({ready: true, enabled: false, rows: [], busy: false, result_seq: 0}));
    c.tick();
    assert.equal(c.polls(), 2);
});

test('server ON status prevents stopping before an OFF change is confirmed', () => {
    const c = client({options: {forge_generation_queue_enabled: false}});
    c.api.receive(JSON.stringify({ready: true, enabled: true, rows: [], busy: false}));
    c.tick();
    assert.equal(c.polls(), 1);
});

test('stalled status requests report timeout without overlapping or automatic resubmission', () => {
    const c = client();
    c.advance(16000);
    c.tick();
    c.tick();
    assert.equal(c.polls(), 0);
    assert.match(c.api.submit('old', 'prompt')[0], /^fq:/, 'A delayed status request must not disable manual Generate');
    c.api.receive(JSON.stringify({ready: true, rows: [], busy: false}));
    assert.match(c.api.submit('old', 'manual retry')[0], /^fq:/);
});

test('failed status completes, backs off, and recovers without replaying generation', () => {
    const c = client();
    const first = {...c.lastRequest(), ready: true, rows: [], busy: false};
    c.api.pollFinished(JSON.stringify(first));
    c.tick();
    c.api.pollFinished(JSON.stringify(first)); // Gradio retains the old value on failure.
    const before = c.polls();
    const id = c.api.submit('old', 'manual click')[0];
    c.runTimeouts(100);
    c.advance(1499); c.tick();
    assert.equal(c.polls(), before);
    c.advance(1); c.tick();
    assert.equal(c.polls(), before + 1);
    c.api.pollFinished(JSON.stringify({...c.lastRequest(), ready:true, rows:[], busy:false}));
    assert.match(id, /^fq:/);
    c.advance(750); c.tick();
    assert.equal(c.polls(), before + 2);
});

test('repeated failures have bounded backoff and invalid replies recover', () => {
    const c = client();
    for (const delay of [1500, 3000, 6000, 12000, 15000, 15000]) {
        c.api.pollFinished('invalid');
        const before = c.polls();
        c.advance(delay - 1); c.tick();
        assert.equal(c.polls(), before);
        c.advance(1); c.tick();
        assert.equal(c.polls(), before + 1);
    }
    c.api.pollFinished(JSON.stringify({...c.lastRequest(), ready:true, rows:[], busy:false}));
    assert.match(c.api.submit('old', 'after recovery')[0], /^fq:/);
});

test('OFF recovers failed status and delivers final acknowledgement before stopping', () => {
    const c = client();
    c.context.opts.forge_generation_queue_enabled = false;
    c.api.pollFinished('');
    c.advance(1500); c.tick();
    c.api.pollFinished(JSON.stringify({...c.lastRequest(), ready:true, enabled:false, busy:false, rows:[], result_seq:7}));
    c.tick();
    assert.equal(c.lastRequest().ack, 7);
    c.api.pollFinished(JSON.stringify({...c.lastRequest(), ready:true, enabled:false, busy:false, rows:[], result_seq:0}));
    const before=c.polls(); c.tick();
    assert.equal(c.polls(),before);
});

test('ready submission schedules one early status check', () => {
    const c = client();
    c.api.receive(JSON.stringify({ready: true, rows: [], busy: false}));
    const before = c.polls();
    c.api.submit('old', 'prompt');
    c.runTimeouts(100);
    assert.equal(c.polls(), before + 1);
});

test('blocked early checks coalesce and run once after the current response', () => {
    const c = client();
    const sent = Array.from({length: 3}, () => c.api.submit('old', 'prompt')[0]);
    c.runTimeouts(100);
    c.tick();
    c.tick();
    assert.equal(c.polls(), 0, 'Do not overlap the initial load request');
    c.api.receive(JSON.stringify({ready: true, rows: [], busy: false}));
    assert.equal(c.polls(), 1, 'One follow-up must start without a periodic tick');
    c.tick();
    assert.equal(c.polls(), 1, 'The follow-up is still in flight');
    c.api.receive(JSON.stringify({ready: true, rows: [], busy: false}));
    assert.equal(c.polls(), 1, 'Do not keep polling at response speed');
    assert.equal(new Set(sent).size, 3, 'Status refreshes never resubmit Generate');
    assert.equal(c.intervalMs(), 750);
});

test('an early check after the current response sends only once at its scheduled time', () => {
    const c = client();
    c.api.submit('old', 'prompt');
    c.api.receive(JSON.stringify({ready: true, rows: [], busy: false}));
    assert.equal(c.polls(), 0, 'The early timer has not fired yet');
    c.runTimeouts(100);
    assert.equal(c.polls(), 1);
    c.api.receive(JSON.stringify({ready: true, rows: [], busy: false}));
    assert.equal(c.polls(), 1);
});

test('blocked periodic ticks alone do not request an immediate follow-up', () => {
    const c = client();
    c.tick();
    c.tick();
    c.api.receive(JSON.stringify({ready: true, rows: [], busy: false}));
    assert.equal(c.polls(), 0);
    assert.equal(c.intervalMs(), 750);
    c.tick();
    assert.equal(c.polls(), 1);
});

test('waits for each queued result and acknowledges it before looking for the next', () => {
    const c = client();
    const reply = (rows, result_seq, enabled = true) => c.api.pollFinished(JSON.stringify({
        ...c.lastRequest(), ready: true, supports_result_wait: true,
        enabled, busy: rows.length > 0, rows, result_seq,
    }));
    const job = (id, state) => ({id, state});
    reply([job('a', 'running'), job('b', 'pending'), job('c', 'pending')], 0);
    assert.equal(c.polls(), 1);
    assert.equal(c.lastRequest().wait_for, 'a');
    c.tick();
    assert.equal(c.polls(), 1, 'A result wait is already in flight');
    reply([job('b', 'waiting'), job('c', 'pending')], 1);
    assert.equal(c.lastRequest().wait_for, 'b');
    assert.equal(c.lastRequest().ack, 1);
    c.context.opts.forge_generation_queue_enabled = false;
    reply([job('c', 'running')], 2, false);
    assert.equal(c.lastRequest().wait_for, 'c', 'Keep waiting for accepted work after OFF');
    assert.equal(c.lastRequest().ack, 2);
    reply([], 3, false);
    const before = c.polls();
    c.tick();
    assert.equal(c.polls(), before + 1);
    assert.equal(c.lastRequest().wait_for, undefined);
    assert.equal(c.lastRequest().ack, 3);
    reply([], 0, false);
    c.tick();
    assert.equal(c.polls(), before + 1, 'OFF and idle should stop polling after acknowledgement');
});

test('pending early refresh survives invalid replies without retrying a stalled request', () => {
    const c = client();
    c.api.submit('old', 'prompt');
    c.runTimeouts(100);
    c.api.receive('invalid JSON');
    assert.equal(c.polls(), 0);
    c.advance(16000);
    c.tick();
    assert.equal(c.polls(), 0, 'A timeout must not overlap the stalled request');
    c.api.receive(JSON.stringify({ready: true, rows: [], busy: false}));
    assert.equal(c.polls(), 1, 'A valid late response releases the deferred check');
    c.api.receive(JSON.stringify({ready: true, rows: [], busy: false}));
    assert.equal(c.polls(), 1);
});

test('deferred refresh acknowledges a result received after OFF before stopping', () => {
    const c = client();
    c.api.submit('old', 'prompt');
    c.runTimeouts(100);
    c.context.opts.forge_generation_queue_enabled = false;
    c.api.receive(JSON.stringify({ready: true, enabled: false, busy: false, rows: [], result_seq: 3}));
    assert.equal(c.polls(), 1);
    assert.equal(c.lastRequest().ack, 3, 'Process the result before starting the follow-up');
    c.api.receive(JSON.stringify({ready: true, enabled: false, busy: false, rows: [], result_seq: 0}));
    c.tick();
    assert.equal(c.polls(), 1, 'OFF idle must stop after the result is acknowledged');
});

test('OFF sends the final acknowledgement then stops idle polling', () => {
    const c = client();
    c.context.opts.forge_generation_queue_enabled = false;
    c.api.receive(JSON.stringify({ready: true, rows: [], busy: false, result_seq: 5}));
    const before = c.polls();
    c.tick();
    assert.equal(c.polls(), before + 1);
    assert.equal(c.lastRequest().ack, 5);
    c.api.receive(JSON.stringify({ready: true, rows: [], busy: false, result_seq: 0}));
    c.tick();
    assert.equal(c.polls(), before + 1);
});

test('native progress updates the heading and current row without another monitor or poll', () => {
    const attrs = new Map();
    const bar = {dataset: {taskId: 'a'}, style: {},
        setAttribute: (name, value) => attrs.set(name, String(value)),
        removeAttribute: name => attrs.delete(name)};
    let headingWidth;
    const heading = {dataset: {taskId: 'a'}, style: {
        setProperty: (name, value) => { assert.equal(name, '--fq-heading-progress'); headingWidth = value; }
    }};
    const c = client({nodes: {fq_content: {querySelector: selector => selector === '.fq-heading-running' ? heading : bar}}});
    const monitors = [];
    c.context.requestProgress = (id, container, gallery, atEnd, onProgress) => monitors.push({id, onProgress});
    const update = id => c.api.receive(JSON.stringify({ready: true, busy: true,
        rows: [{id, number: 1, state: 'running', label: 'Prompt'}]}));
    update('a');
    update('a');
    assert.equal(monitors.length, 1);
    const polls = c.polls();
    const progress = monitors[0].onProgress;
    progress({active: true, progress: 0.4});
    assert.equal(bar.style.width, '40%');
    assert.equal(headingWidth, '40%');
    assert.equal(attrs.get('aria-valuenow'), '40');
    for (const value of [null, undefined, NaN, Infinity, '0.8']) progress({active: true, progress: value});
    progress({active: false, progress: 0.9});
    assert.equal(bar.style.width, '40%');
    assert.equal(headingWidth, '40%');
    progress({active: true, progress: 2});
    assert.equal(bar.style.width, '100%');
    assert.equal(headingWidth, '100%');
    progress({active: true, progress: -1});
    assert.equal(bar.style.width, '0%');
    assert.equal(headingWidth, '0%');
    assert.equal(c.polls(), polls);

    bar.dataset.taskId = 'b';
    heading.dataset.taskId = 'b';
    update('b');
    progress({active: true, progress: 0.9});
    assert.equal(bar.style.width, '0%');
    assert.equal(headingWidth, '0%');
    monitors[1].onProgress({active: true, progress: 0.25});
    assert.equal(bar.style.width, '25%');
    assert.equal(headingWidth, '25%');
    c.api.receive(JSON.stringify({ready: true, busy: false, rows: []}));
    monitors[1].onProgress({active: true, progress: 1});
    assert.equal(bar.style.width, '25%');
    assert.equal(headingWidth, '25%');
});
