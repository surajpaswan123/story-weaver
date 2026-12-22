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

test('checkGenerationStatus handles older-page refresh without ReferenceError and does not lock idle story on error', async () => {
    const start = html.indexOf('async function checkGenerationStatus(');
    const end = html.indexOf('let recoveredStopBusy =', start);
    assert.ok(start > 0 && end > start);
    const script = html.slice(start, end);

    const input = { disabled: false };
    const notices = [];
    const context = {
        isGuestMode: false,
        currentStoryId: 's1',
        isGenerating: false,
        generationStatusRequest: null,
        generationStatusTimer: null,
        storyViewEpoch: 1,
        historyEnd: 5,
        historyTotal: 10,
        historyGenerationRunId: 'old-run',
        observedGeneration: { active: false, state: 'idle' },
        generationStatusFailures: 0,
        input,
        setTimeout: () => 1,
        clearTimeout() {},
        beginStoryRead() { return { storyId: 's1', epoch: 1, controller: { abort() {} } }; },
        isCurrentStoryRead() { return true; },
        updateSendButtonState() {},
        applyGenerationStatus(s) { context.observedGeneration = s; },
        showGenerationRecovery(msg, active) { notices.push({ msg, active }); },
        scheduleGenerationCheck() {},
        async loadStory() { throw new Error('must not reload older page'); },
        async requireJsonResponse(res) { return res.json(); },
        async authFetch() { return { ok: true, async json() { return { active: false, run_id: 'new-run' }; } }; }
    };
    vm.runInNewContext(script, context);
    await context.checkGenerationStatus(true);
    assert.equal(context.historyGenerationRunId, 'new-run');

    // Idle fetch error must NOT lock input or mark observedGeneration active
    context.authFetch = async () => { throw new Error('network hiccup'); };
    await context.checkGenerationStatus(true);
    assert.equal(context.input.disabled, false);
    assert.equal(context.observedGeneration.active, false);
    assert.equal(notices[notices.length - 1].active, false);
});

test('runLocalGeneration releases local-turn-end before done, keeps plain thoughts, normalizes audio format, and cancels on reader abort', async () => {
    const start = html.indexOf('async function runLocalGeneration(');
    const end = html.indexOf('// ===== GUEST MODE:', start);
    const script = html.slice(start, end);

    const callOrder = [];
    let finishBody = null;
    let audioFormatSent = null;
    let localAborted = false;

    const ssePayload = [
        'data: {"choices":[{"delta":{"reasoning_content":"step 1 "}}]}\n\n',
        'data: {"choices":[{"delta":{"reasoning_content":"step 2"}}]}\n\n',
        'data: {"choices":[{"delta":{"content":"Story line."}}]}\n\n',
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
        Response, Headers, ReadableStream, TextEncoder, TextDecoder, AbortController, FormData,
        Map, console,
        currentStoryId: 's1',
        storyViewEpoch: 1,
        currentUserSettings: { masked_keys: {} },
        activeLocalAborts: new Map(),
        document: { getElementById() { return { checked: true }; } },
        getLocalServerConfig() { return { baseUrl: 'http://localhost:11434/v1', apiKey: '' }; },
        async requireJsonResponse(res) { return res.json(); },
        async readFileAsDataURL() { return 'data:audio/mpeg;base64,AAAA'; },
        async runLocalAnalysis() { callOrder.push('local-analyze'); },
        async authFetch(url, opts) {
            if (url.endsWith('/local-audio-begin')) {
                callOrder.push('local-audio-begin');
                return { ok: true, async json() { return { turn_token: 'tok-a', run_id: 'run-a', system_msg: 'sys', user_msg: 'usr' }; } };
            }
            if (url.endsWith('/local-finish')) {
                callOrder.push('local-finish');
                finishBody = JSON.parse(opts.body);
                return { ok: true, async json() { return { ok: true, saved: true }; } };
            }
            if (url.endsWith('/local-turn-end')) {
                callOrder.push('local-turn-end');
                return { ok: true, async json() { return { ok: true }; } };
            }
            return { ok: true, async json() { return {}; } };
        },
        async fetch(_url, opts) {
            const body = JSON.parse(opts.body);
            audioFormatSent = body.messages[1].content[1].input_audio.format;
            if (opts.signal) opts.signal.addEventListener('abort', () => { localAborted = true; });
            return { ok: true, body: makeStream(ssePayload) };
        }
    };

    vm.runInNewContext(script, context);
    const res = await context.runLocalGeneration('usr', 'gemma3', { file: { name: 'a.mp3' }, name: 'a.mp3', mime: 'audio/mpeg' }, null);
    const events = [];
    await consume(res, (ev) => {
        if (ev.type === 'done') callOrder.push('sse-done');
        events.push(ev);
    }, new AbortController().signal);

    assert.equal(audioFormatSent, 'mp3');
    assert.equal(finishBody.model_thoughts, 'step 1 step 2');
    assert.ok(callOrder.indexOf('local-turn-end') < callOrder.indexOf('sse-done'));
    assert.equal(events.filter(e => e.type === 'chunk' && e.text === '<thought>').length, 1);
    assert.equal(events.filter(e => e.type === 'chunk' && e.text === '</thought>').length, 1);

    // Reader cancel must abort the underlying local fetch
    context.fetch = (_url, opts) => new Promise((_resolve, reject) => {
        opts.signal.addEventListener('abort', () => {
            localAborted = true;
            const err = new Error('aborted');
            err.name = 'AbortError';
            reject(err);
        });
    });
    const res2 = await context.runLocalGeneration('usr', 'gemma3', { file: { name: 'a.mp3' }, name: 'a.mp3', mime: 'audio/mpeg' }, null);
    await new Promise(r => setImmediate(r));
    await res2.body.cancel();
    assert.equal(localAborted, true);
});

test('refreshLocalModelDropdown and populateLocalPipelineModelDropdowns use independent version counters', async () => {
    const start = html.indexOf('let localDropdownRequestVersion = 0;');
    const end = html.indexOf('function readFileAsDataURL(', start);
    assert.ok(start > 0 && end > start);
    const script = html.slice(start, end);

    function makeSelect(id) {
        return {
            id, innerHTML: '', value: '', dataset: {}, options: [],
            appendChild(opt) { this.options.push(opt); }
        };
    }
    const modelSelect = makeSelect('model-select');
    const pipeSelects = Object.fromEntries(
        ['input-local-story-model', 'input-local-background-model', 'input-local-rules-model', 'input-local-audio-model']
            .map(id => [id, Object.assign(makeSelect(id), { dataset: { val: 'saved-model' } })])
    );

    const pending = [];
    const context = {
        providersData: {},
        console,
        document: {
            createElement() { return { value: '', textContent: '', selected: false }; },
            getElementById(id) {
                if (id === 'provider-select') return { value: 'local' };
                return pipeSelects[id] || null;
            }
        },
        getLocalServerConfig() { return { enabled: true, baseUrl: 'http://localhost:11434/v1', name: 'Local' }; },
        fetchLocalModels() {
            return new Promise((resolve, reject) => pending.push({ resolve, reject }));
        }
    };

    vm.runInNewContext(script, context);
    const p1 = context.refreshLocalModelDropdown(modelSelect, 'llama3');
    const p2 = context.populateLocalPipelineModelDropdowns();
    pending[0].resolve(['llama3', 'qwen']);
    await p1;
    assert.deepEqual(modelSelect.options.map(o => o.value), ['llama3', 'qwen']);

    // Offline pipeline refresh replaces stale options with saved dataset.val custom entry
    pending[1].reject(new Error('offline'));
    await p2;
    assert.equal(pipeSelects['input-local-story-model'].options.some(o => o.value === 'saved-model' && o.selected), true);
});

test('clearAuthenticatedSession increments split local request counters and finishes cleanup', () => {
    const start = html.indexOf('function clearAuthenticatedSession()');
    const end = html.indexOf('async function handleGoogleLogout()', start);
    assert.ok(start > 0 && end > start);
    const fn = html.slice(start, end);
    assert.equal(fn.includes('localModelRequestVersion'), false);

    let aborted = 0;
    let shownLogin = false;
    const context = {
        resetStoryView() {},
        currentUser: { uid: 'u1' },
        currentUserToken: 'tok',
        currentUserSettings: {},
        providersData: { openai: {} },
        currentStoryId: 's1',
        lastUserPrompt: 'hi',
        isGuestMode: true,
        settingsRequestVersion: 0,
        localDropdownRequestVersion: 0,
        localPipelineRequestVersion: 0,
        activeLocalAborts: new Map([['s1:r1', () => { aborted++; }]]),
        invalidateProviderModels() {},
        clearKeyListInputs() {},
        storyTitle: { textContent: '' },
        hideGuestBanner() {},
        removeGuestRestrictions() {},
        logsPollingInterval: null,
        _settingsModalOpener: null,
        _overrideModalOpener: null,
        _guestNagOpener: null,
        _logsDrawerOpener: null,
        document: {
            getElementById(id) {
                return {
                    dataset: {}, innerHTML: '', value: '', checked: true, textContent: '',
                    classList: {
                        add() {},
                        remove() { if (id === 'login-screen') shownLogin = true; }
                    },
                    setAttribute() {},
                    remove() {},
                    focus() {}
                };
            }
        }
    };

    vm.runInNewContext(`${fn}; clearAuthenticatedSession();`, context);
    assert.equal(context.localDropdownRequestVersion, 1);
    assert.equal(context.localPipelineRequestVersion, 1);
    assert.equal(aborted, 1);
    assert.equal(shownLogin, true);
});

test('deleteStory focuses sibling story-select-btn inside next sidebar item', async () => {
    const start = html.indexOf('async function deleteStory(storyId)');
    const end = html.indexOf('let _analysisPollTimer = null;', start);
    assert.ok(start > 0 && end > start);
    const fn = html.slice(start, end);

    let focusedTarget = '';
    const context = {
        isGuestMode: false,
        currentStoryId: 's2',
        openFileName: '',
        fileEditorIsDirty: () => false,
        confirm: () => true,
        alert() {},
        console,
        announceToScreenReader() {},
        resetStoryView() {},
        rememberSelectedStory() {},
        switchStory() {},
        loadStory() {},
        loadStoryList: async () => {},
        storyTitle: { textContent: '' },
        storyList: {
            querySelectorAll() {
                return [
                    {
                        dataset: { id: 's1' },
                        querySelector(sel) {
                            return sel === '.story-select-btn' ? { focus() { focusedTarget = 'story-select-btn'; } } : null;
                        },
                        focus() { focusedTarget = 'sidebar-item'; }
                    }
                ];
            }
        },
        authFetch: async () => ({ ok: true, json: async () => ({ stories: [{ id: 's1', name: 'One' }] }) }),
        document: { getElementById() { return null; } }
    };

    vm.runInNewContext(fn, context);
    await context.deleteStory('s1');
    assert.equal(focusedTarget, 'story-select-btn');
});

test('triggerAnalysis confirms before calling beginStoryRead', async () => {
    const start = html.indexOf('async function triggerAnalysis()');
    const end = html.indexOf('function switchStory(', start);
    assert.ok(start > 0 && end > start);
    const fn = html.slice(start, end);

    let beginCalled = false;
    let announced = '';
    const context = {
        currentStoryId: 's1',
        confirm: () => false,
        beginStoryRead() { beginCalled = true; },
        announceStatus(msg) { announced = msg; },
        document: {
            getElementById() {
                return { innerHTML: 'Analyze', getAttribute() { return 'Analyze'; } };
            }
        }
    };

    vm.runInNewContext(fn, context);
    await context.triggerAnalysis();
    assert.equal(beginCalled, false);
    assert.equal(announced, 'Analysis cancelled.');
});
