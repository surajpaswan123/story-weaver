const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const { Draft, consume } = require('../static/live-generation.js');

const html = fs.readFileSync(path.join(__dirname, '..', 'static', 'index.html'), 'utf8');

test('Draft.apply(done) flushes partial tag buffer in both story and thought modes', () => {
    const storyDraft = new Draft();
    storyDraft.apply({ type: 'chunk', text: 'She waited by the door<' });
    assert.equal(storyDraft.text, 'She waited by the door');
    assert.equal(storyDraft.buffer, '<');
    storyDraft.apply({ type: 'done' });
    assert.equal(storyDraft.text, 'She waited by the door<');
    assert.equal(storyDraft.buffer, '');
    assert.equal(storyDraft.stage, 'finalizing');

    const thoughtDraft = new Draft();
    thoughtDraft.apply({ type: 'chunk', text: '<thought>Thinking<</th' });
    assert.equal(thoughtDraft.inThought, true);
    assert.equal(thoughtDraft.thoughts, 'Thinking<');
    thoughtDraft.apply({ type: 'done' });
    assert.equal(thoughtDraft.thoughts, 'Thinking<</th');
    assert.equal(thoughtDraft.buffer, '');
    assert.equal(thoughtDraft.stage, 'finalizing');
});

test('switchTab keeps focus on tab button during arrow/Home/End navigation and moves to panel on click', () => {
    const start = html.indexOf('function switchTab(');
    const end = html.indexOf('function escapeHtml(', start);
    assert.ok(start > 0 && end > start);
    const script = html.slice(start, end);

    const tabs = ['story', 'elements', 'summary', 'style', 'rules', 'consistency', 'files'];
    const listeners = {};
    const focusLog = [];
    let activeElement = null;

    function makeNode(id, tabName = null) {
        const classes = new Set();
        const attrs = {};
        const node = {
            id,
            dataset: tabName ? { tab: tabName } : {},
            classList: {
                add(c) { classes.add(c); },
                remove(c) { classes.delete(c); },
                toggle(c, force) { if (force) classes.add(c); else classes.delete(c); },
                contains(c) { return classes.has(c); }
            },
            setAttribute(k, v) { attrs[k] = String(v); },
            getAttribute(k) { return attrs[k]; },
            addEventListener(type, fn) { (listeners[id + ':' + type] ||= []).push(fn); },
            focus(opts) { activeElement = node; focusLog.push({ id, opts: opts || null }); }
        };
        return node;
    }

    const tabBtns = tabs.map((t, i) => {
        const b = makeNode(`btn-${t}`, t);
        if (i === 0) b.classList.add('active');
        return b;
    });
    const panels = Object.fromEntries(tabs.map(t => [`tab-${t}`, makeNode(`tab-${t}`)]));
    const tablist = makeNode('tablist');
    const announcements = [];

    const context = {
        document: {
            querySelectorAll(sel) { return sel === '.tab-btn' ? tabBtns : []; },
            querySelector(sel) {
                if (sel === '[role="tablist"]') return tablist;
                const m = /^\[data-tab="([^"]+)"\]$/.exec(sel);
                if (m) return tabBtns.find(b => b.dataset.tab === m[1]) || null;
                if (sel === '.tab-btn.active') return tabBtns.find(b => b.classList.contains('active')) || null;
                return null;
            },
            getElementById(id) { return panels[id] || null; },
            get activeElement() { return activeElement; }
        },
        announceStatus(msg) { announcements.push(msg); },
        loadElements() {}, loadSummary() {}, loadStyle() {},
        loadRules() {}, loadConsistency() {}, loadFileList() {}
    };

    vm.runInNewContext(script, context);

    activeElement = tabBtns[0];
    tablist._keydown = listeners['tablist:keydown'][0];
    tablist._keydown({ key: 'ArrowRight', preventDefault() {} });
    assert.equal(activeElement, tabBtns[1]);
    assert.equal(tabBtns[1].getAttribute('aria-selected'), 'true');
    assert.equal(tabBtns[1].getAttribute('tabindex'), '0');
    assert.equal(tabBtns[0].getAttribute('tabindex'), '-1');
    assert.equal(panels['tab-elements'].classList.contains('hidden'), false);
    assert.deepEqual(focusLog, [{ id: 'btn-elements', opts: null }]);

    tablist._keydown({ key: 'End', preventDefault() {} });
    assert.equal(activeElement, tabBtns[tabs.length - 1]);

    tablist._keydown({ key: 'Home', preventDefault() {} });
    assert.equal(activeElement, tabBtns[0]);

    listeners['btn-rules:click'][0]();
    assert.equal(activeElement, panels['tab-rules']);
    assert.equal(focusLog[focusLog.length - 1].id, 'tab-rules');
});

test('runLocalGeneration emits SSE error on saved=false and strips thoughts before rules check', async () => {
    const start = html.indexOf('async function runLocalGeneration(');
    const end = html.indexOf('// ===== GUEST MODE:', start);
    const script = html.slice(start, end);

    const fetchCalls = [];
    const elements = {
        'skip-rules-check': { checked: false }
    };
    const ssePayload = [
        'data: {"choices":[{"delta":{"content":"<thought>secret plan</thought>Hello world."}}]}\n\n',
        'data: [DONE]\n\n'
    ].join('');

    function makeStream(str) {
        let sent = false;
        return {
            getReader() {
                return {
                    async read() {
                        if (!sent) { sent = true; return { done: false, value: new TextEncoder().encode(str) }; }
                        return { done: true, value: undefined };
                    },
                    async cancel() {}
                };
            }
        };
    }

    const context = {
        Response, Headers, ReadableStream, TextEncoder, TextDecoder, AbortController,
        Map, console,
        currentStoryId: 's1',
        currentUserSettings: { masked_keys: {} },
        activeLocalAborts: new Map(),
        document: { getElementById(id) { return elements[id] || null; } },
        getLocalServerConfig() { return { baseUrl: 'http://localhost:11434/v1', apiKey: '' }; },
        async requireJsonResponse(res) { return res.json(); },
        async runLocalAnalysis() { throw new Error('runLocalAnalysis must not run when saved=false'); },
        async authFetch(url, opts) {
            fetchCalls.push({ url, opts });
            if (url.endsWith('/local-begin')) {
                return {
                    ok: true,
                    async json() {
                        return {
                            turn_token: 'tok-1',
                            run_id: 'run-1',
                            system_msg: 'sys',
                            user_msg: 'usr',
                            rules_system_prompt: 'Edit by rules',
                            rules_prefix: 'Prefix:\n'
                        };
                    }
                };
            }
            if (url.endsWith('/local-finish')) {
                return {
                    ok: true,
                    async json() { return { ok: true, saved: false, error: 'Database offline' }; }
                };
            }
            return { ok: true, async json() { return {}; } };
        },
        async fetch(url, opts) {
            fetchCalls.push({ url, opts });
            const body = JSON.parse(opts.body);
            if (!body.stream) {
                assert.doesNotMatch(body.messages[1].content, /secret plan/);
                return {
                    ok: true,
                    async json() { return { choices: [{ message: { content: '<thought>editor note</thought>Clean sentence.' } }] }; }
                };
            }
            return { ok: true, body: makeStream(ssePayload) };
        }
    };

    vm.runInNewContext(script, context);
    const res = await context.runLocalGeneration('usr', 'llama3', null, null);
    assert.equal(res.headers.get('X-Story-Run-Id'), 'run-1');

    const events = [];
    const controller = new AbortController();
    await consume(res, (ev) => events.push(ev), controller.signal);

    const replaceEv = events.find(e => e.type === 'replace');
    assert.equal(replaceEv.text, 'Clean sentence.');
    const errorEv = events.find(e => e.type === 'error');
    assert.equal(errorEv.message, 'Database offline');
    assert.equal(fetchCalls.filter(c => c.url.endsWith('/local-finish')).length, 1);
    assert.equal(fetchCalls.some(c => c.url.endsWith('/local-turn-end')), false);
});

test('audio upload XHR resolves on HEADERS_RECEIVED, exposes X-Story-Run-Id, and aborts cleanly on cancel', async () => {
    const xhrPos = html.indexOf('const xhr = new XMLHttpRequest();');
    assert.ok(xhrPos > 0);
    const fnStart = html.lastIndexOf('response = await new Promise', xhrPos);
    const sendPos = html.indexOf('xhr.send(formData);', fnStart);
    const fnEnd = html.indexOf('});', sendPos) + 3;
    assert.ok(fnStart > 0 && fnEnd > sendPos);
    const xhrBlock = html.slice(fnStart, fnEnd);

    let lastXhr = null;
    class FakeXHR {
        constructor() {
            this.readyState = 0;
            this.status = 0;
            this.statusText = '';
            this.responseText = '';
            this.headers = {};
            this.aborted = false;
            this.upload = {};
            this._resHeaders = { 'Content-Type': 'text/event-stream', 'X-Story-Run-Id': 'aud-42' };
            lastXhr = this;
        }
        open(method, url) { this.method = method; this.url = url; }
        setRequestHeader(k, v) { this.headers[k] = v; }
        getResponseHeader(k) { return this._resHeaders[k] || null; }
        send(fd) { this.sentBody = fd; }
        abort() { this.aborted = true; if (this.onabort) this.onabort(); }
    }

    const progressBar = { style: {}, setAttribute() {} };
    const context = {
        XMLHttpRequest: FakeXHR,
        Response, Headers, ReadableStream, TextEncoder,
        activeReader: null,
        freshToken: 'tok-xyz',
        formData: { kind: 'fd' },
        progressBar,
        generationIsCurrent() { return true; },
        announceStatus() {},
        progressFill: { style: {} },
        progressLabel: { textContent: '' }
    };

    const resPromise = vm.runInNewContext(`(async () => {\nlet response;\n${xhrBlock}\nreturn response;\n})()`, context);
    await new Promise(r => setImmediate(r));
    assert.equal(lastXhr.url, '/generate-audio');
    assert.equal(lastXhr.headers.Authorization, 'Bearer tok-xyz');

    lastXhr.readyState = 2;
    lastXhr.status = 200;
    lastXhr.statusText = 'OK';
    lastXhr.onreadystatechange();

    const response = await resPromise;
    assert.equal(response.headers.get('X-Story-Run-Id'), 'aud-42');

    lastXhr.responseText = 'data: {"type":"thinking"}\n\n';
    lastXhr.onprogress();
    const reader = response.body.getReader();
    const first = await reader.read();
    assert.equal(new TextDecoder().decode(first.value), 'data: {"type":"thinking"}\n\n');

    await context.activeReader.cancel();
    assert.equal(lastXhr.aborted, true);
});
