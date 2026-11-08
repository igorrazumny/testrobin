/**
 * REQ-492: nothing of the dashboard shows before the server has confirmed the login, and nothing of one
 * account stays in the browser for another (TC-REQ-492-01 to 07).
 */
import { render, screen, waitFor, fireEvent } from '@testing-library/react';
import { describe, test, expect, vi, beforeEach, afterEach } from 'vitest';
import fs from 'node:fs';
import path from 'node:path';

import '../app.jsx';

const { App } = globalThis;
const LEFTOVER = 'SECRET-DRAFT-OF-ANOTHER-ACCOUNT';
const APPS = [{ id: 'app-a', name: 'Application A', url: 'https://a.example', description: '', test_case_count: 0, document_count: 0 },
              { id: 'app-b', name: 'Application B', url: 'https://b.example', description: '', test_case_count: 0, document_count: 0 }];
let replace, calls;

function respond(status, body) {
  return Promise.resolve({ ok: status >= 200 && status < 300, status, json: () => Promise.resolve(body) });
}

// the server: /health says database mode; /auth/me answers per `me` (a status, or a user); drafts per application
function server({ me = 200, user = { id: 'u1', role: 'admin', email: 'a@example.com' }, drafts = {} } = {}) {
  calls = [];
  return vi.fn((url, opts = {}) => {
    const u = String(url), method = opts.method || 'GET';
    calls.push({ method, url: u, body: opts.body });
    if (u.includes('/health')) return respond(200, { status: 'ok', version: 'test', db_mode: true });
    if (u.includes('/auth/me')) return me === 200 ? respond(200, { user }) : respond(me, { detail: 'refused' });
    const d = u.match(/\/applications\/([^/]+)\/draft$/);
    if (d) return method === 'PUT' ? respond(200, {}) : respond(200, drafts[d[1]] || { script: '', title: '' });
    if (u.includes('/folders')) return respond(200, { folders: [{ id: 'f1', name: 'Demo folder', parent_id: null }] });
    if (u.includes('/applications')) return respond(200, { applications: APPS });
    if (u.includes('/sessions')) return respond(200, { sessions: [] });
    return respond(200, {});
  });
}

beforeEach(() => {
  localStorage.clear();
  replace = vi.fn();
  Object.defineProperty(window, 'location', { configurable: true, value: { origin: 'http://localhost:8080', search: '', replace, reload: vi.fn() } });
});
afterEach(() => vi.useRealTimers());

describe('REQ-492 the gate', () => {
  test('TC-01 no login: only the loading state, then sign-in; a leftover draft is never drawn and is removed', async () => {
    localStorage.setItem('testrobin.scriptDraft', LEFTOVER);
    globalThis.fetch = server();
    const { container } = render(<App />);
    expect(screen.getByText(/Checking your sign-in/)).toBeDefined();
    await waitFor(() => expect(replace).toHaveBeenCalledWith('/login.html'));
    expect(container.textContent).not.toContain(LEFTOVER);
    expect(screen.queryByText('Application A')).toBeNull();
    expect(screen.queryByText('New Application')).toBeNull();
    expect(localStorage.getItem('testrobin.scriptDraft')).toBeNull();
  });

  test('TC-02 a refused or expired login: no content, signed out, sign-in', async () => {
    localStorage.setItem('runrobin_token', 'expired-token');
    localStorage.setItem('testrobin.scriptTitle', LEFTOVER);
    globalThis.fetch = server({ me: 401 });
    const { container } = render(<App />);
    await waitFor(() => expect(replace).toHaveBeenCalledWith('/login.html'));
    expect(container.textContent).not.toContain('Application A');
    expect(container.textContent).not.toContain(LEFTOVER);
    expect(localStorage.getItem('runrobin_token')).toBeNull();
    expect(localStorage.getItem('testrobin.scriptTitle')).toBeNull();
  });

  test('TC-03 a confirmed login: the applications, never the leftover draft, which is removed', async () => {
    localStorage.setItem('runrobin_token', 'good-token');
    localStorage.setItem('testrobin.scriptDraft', LEFTOVER);
    globalThis.fetch = server();
    const { container } = render(<App />);
    expect(container.textContent).not.toContain('Application A');  // first frame: the loading state only
    fireEvent.click(await screen.findByText('Systems'));
    await waitFor(() => expect(screen.getByText('Application A')).toBeDefined());
    expect(container.textContent).not.toContain(LEFTOVER);
    expect(localStorage.getItem('testrobin.scriptDraft')).toBeNull();
    expect(replace).not.toHaveBeenCalled();
    const firstGate = calls.findIndex(c => c.url.includes('/auth/me'));
    const firstList = calls.findIndex(c => /\/applications$/.test(c.url));
    expect(firstGate).toBeGreaterThanOrEqual(0);
    expect(firstList).toBeGreaterThan(firstGate);  // nothing of the account is asked for before the login is confirmed
  });

  test('TC-04 the demo: the loading state, then the demo dashboard straight away', async () => {
    localStorage.setItem('runrobin_token', 'demo-token');
    localStorage.setItem('runrobin_user', JSON.stringify({ role: 'demo' }));
    globalThis.fetch = server({ user: { id: 'u-demo', role: 'demo', email: 'demo@testrobin.ai' } });
    const { container } = render(<App />);
    expect(screen.getByText(/Checking your sign-in/)).toBeDefined();
    expect(container.querySelector('textarea')).toBeNull();  // no editor of another view first
    await waitFor(() => expect(screen.getByText('Demo folder')).toBeDefined());
    expect(screen.getByText('Live demo')).toBeDefined();
    expect(screen.queryByText('New Application')).toBeNull();
  });

  test('TC-05 the server cannot be reached: still nothing of TestRobin, a neutral message', async () => {
    localStorage.setItem('runrobin_token', 'good-token');
    globalThis.fetch = vi.fn(() => Promise.reject(new Error('offline')));
    const { container } = render(<App />);
    await waitFor(() => expect(screen.getByText(/cannot be reached/)).toBeDefined());
    expect(container.textContent).not.toContain('Application A');
  });
});

describe('REQ-492 drafts belong to their application', () => {
  test('TC-06 switching shows each application its own draft, and nothing is written across', async () => {
    localStorage.setItem('runrobin_token', 'good-token');
    globalThis.fetch = server({ drafts: { 'app-a': { script: 'A-SCRIPT', title: 'A title' } } });
    const { container } = render(<App />);
    fireEvent.click(await screen.findByText('Systems'));
    await waitFor(() => expect(screen.getByText('Application A')).toBeDefined());
    fireEvent.click(screen.getByText('Application A'));
    await waitFor(() => expect(screen.getByDisplayValue('A-SCRIPT')).toBeDefined());
    fireEvent.click(container.querySelector('.path span button'));
    await waitFor(() => expect(screen.getByText('Application B')).toBeDefined());
    fireEvent.click(screen.getByText('Application B'));
    await waitFor(() => expect(calls.some(c => c.url.endsWith('/applications/app-b/draft'))).toBe(true));
    await new Promise(r => setTimeout(r, 700));  // past the save delay
    expect(container.textContent).not.toContain('A-SCRIPT');
    expect(screen.queryByDisplayValue('A-SCRIPT')).toBeNull();
    const puts = calls.filter(c => c.method === 'PUT');
    expect(puts.filter(c => c.url.includes('app-b') && String(c.body).includes('A-SCRIPT'))).toEqual([]);
    expect(puts).toEqual([]);  // opening applications writes nothing; only an edit does
  });
});

describe('REQ-492 failed answers keep everything shut', () => {
  // the same server, with one route answered differently
  function serverWith(route, handler, opts) {
    const base = server(opts);
    return vi.fn((url, o = {}) => {
      const r = handler(String(url), o.method || 'GET', o);
      if (r) { calls.push({ method: o.method || 'GET', url: String(url), body: o.body }); return r; }
      return base(url, o);
    });
  }
  async function openApp(container, name) {
    const systems = await waitFor(() => { const b = container.querySelector('.tree-head .link-row button:last-child'); expect(b).toBeTruthy(); return b; });
    if (!systems.closest('[hidden]')) fireEvent.click(systems);
    await waitFor(() => expect(screen.getByText(name)).toBeDefined());
    fireEvent.click(screen.getByText(name));
  }

  test('TC-08a /health answers an error with JSON: no content, no leftover draft, the neutral message', async () => {
    localStorage.setItem('testrobin.scriptDraft', LEFTOVER);
    globalThis.fetch = serverWith('/health', (u) => u.includes('/health') ? respond(503, { detail: 'temporarily unavailable' }) : null);
    const { container } = render(<App />);
    await waitFor(() => expect(screen.getByText(/cannot be reached/)).toBeDefined());
    expect(container.textContent).not.toContain(LEFTOVER);
    expect(container.querySelector('textarea')).toBeNull();
  });

  test('TC-08b /health without a stated mode, and /auth/me without a user: the gate stays shut', async () => {
    localStorage.setItem('runrobin_token', 'good-token');
    localStorage.setItem('testrobin.scriptDraft', LEFTOVER);
    globalThis.fetch = serverWith('/health', (u) => u.includes('/health') ? respond(200, { status: 'ok' }) : null);
    let r = render(<App />);
    await waitFor(() => expect(screen.getByText(/cannot be reached/)).toBeDefined());
    expect(r.container.textContent).not.toContain(LEFTOVER);
    expect(r.container.querySelector('textarea')).toBeNull();
    r.unmount();

    globalThis.fetch = serverWith('/auth/me', (u) => u.includes('/auth/me') ? respond(200, {}) : null);
    r = render(<App />);
    await waitFor(() => expect(screen.getByText(/cannot be reached/)).toBeDefined());
    expect(r.container.textContent).not.toContain('Application A');
  });

  test('TC-08c a failed draft load: typing saves nothing over the draft the server may still hold', async () => {
    localStorage.setItem('runrobin_token', 'good-token');
    globalThis.fetch = serverWith('draft', (u, m) => (u.endsWith('/applications/app-a/draft') && m === 'GET') ? respond(500, { detail: 'boom' }) : null);
    const { container } = render(<App />);
    await openApp(container, 'Application A');
    await waitFor(() => expect(calls.some(c => c.method === 'GET' && c.url.endsWith('/applications/app-a/draft'))).toBe(true));
    const editor = await waitFor(() => { const t = container.querySelector('textarea'); expect(t).not.toBeNull(); return t; });
    fireEvent.change(editor, { target: { value: 'TYPED-AFTER-A-FAILED-LOAD' } });
    await new Promise(r => setTimeout(r, 700));
    expect(calls.filter(c => c.method === 'PUT')).toEqual([]);
  });

  test('TC-08d a late save answer from application A does not stop B\'s own save', async () => {
    localStorage.setItem('runrobin_token', 'good-token');
    let releaseA;
    const heldA = new Promise(res => { releaseA = () => res({ ok: true, status: 200, json: () => Promise.resolve({}) }); });
    globalThis.fetch = serverWith('put-a', (u, m) => (m === 'PUT' && u.endsWith('/applications/app-a/draft')) ? heldA : null,
      { drafts: { 'app-a': { script: 'A-SCRIPT', title: '' }, 'app-b': { script: 'B-SCRIPT', title: '' } } });
    const { container } = render(<App />);
    await openApp(container, 'Application A');
    await waitFor(() => expect(screen.getByDisplayValue('A-SCRIPT')).toBeDefined());
    fireEvent.change(screen.getByDisplayValue('A-SCRIPT'), { target: { value: 'COMMON-DRAFT' } });
    await waitFor(() => expect(calls.some(c => c.method === 'PUT' && c.url.includes('app-a'))).toBe(true), { timeout: 2000 });
    fireEvent.click(container.querySelector('.path span button'));
    await openApp(container, 'Application B');
    await waitFor(() => expect(screen.getByDisplayValue('B-SCRIPT')).toBeDefined());
    fireEvent.change(screen.getByDisplayValue('B-SCRIPT'), { target: { value: 'COMMON-DRAFT' } });
    releaseA();                     // A's answer arrives before B's save delay ends
    await new Promise(r => setTimeout(r, 700));
    const putsB = calls.filter(c => c.method === 'PUT' && c.url.includes('app-b'));
    expect(putsB.length).toBe(1);
    expect(JSON.parse(putsB[0].body).script).toBe('COMMON-DRAFT');
  });
});

describe('REQ-492 an edit made while a save is unanswered is saved too', () => {
  // a draft endpoint that keeps what it was sent; the first PUT is committed at once but answered only on release
  async function undoCase(holdFirst) {
    localStorage.setItem('runrobin_token', 'good-token');
    let stored = { script: 'ORIGINAL', title: '' }, release = () => {}, n = 0;
    const base = server();
    globalThis.fetch = vi.fn((url, o = {}) => {
      const u = String(url), m = o.method || 'GET';
      if (u.endsWith('/applications/app-a/draft')) {
        calls.push({ method: m, url: u, body: o.body });
        if (m === 'GET') return respond(200, stored);
        stored = { script: JSON.parse(o.body).script, title: '' };
        const ok = { ok: true, status: 200, json: () => Promise.resolve({}) };
        if (holdFirst && n++ === 0) return new Promise(res => { release = () => res(ok); });
        return Promise.resolve(ok);
      }
      return base(url, o);
    });
    const { container } = render(<App />);
    fireEvent.click(await screen.findByText('Systems'));
    await waitFor(() => expect(screen.getByText('Application A')).toBeDefined());
    fireEvent.click(screen.getByText('Application A'));
    await waitFor(() => expect(screen.getByDisplayValue('ORIGINAL')).toBeDefined());
    fireEvent.change(screen.getByDisplayValue('ORIGINAL'), { target: { value: 'EDITED' } });
    await waitFor(() => expect(calls.some(c => c.method === 'PUT')).toBe(true), { timeout: 2000 });
    fireEvent.change(screen.getByDisplayValue('EDITED'), { target: { value: 'ORIGINAL' } });  // the undo
    await new Promise(r => setTimeout(r, 700));
    release();
    await new Promise(r => setTimeout(r, 700));
    return { puts: calls.filter(c => c.method === 'PUT').map(c => JSON.parse(c.body).script), stored, container };
  }

  test('TC-08e an undo while the edit\'s save is unanswered reaches the server', async () => {
    const { puts, stored } = await undoCase(true);
    expect(puts).toEqual(['EDITED', 'ORIGINAL']);
    expect(stored.script).toBe('ORIGINAL');
  });

  test('TC-08f control: the same undo with the save answered at once', async () => {
    const { puts, stored } = await undoCase(false);
    expect(puts).toEqual(['EDITED', 'ORIGINAL']);
    expect(stored.script).toBe('ORIGINAL');
  });
});

describe('REQ-492 a later edit is saved whatever happened to an earlier save', () => {
  // A's first PUT is held and then answered with `firstAnswer` (a status, or 'reject'); later PUTs answer 200 at once
  async function laterEdit(firstAnswer, { leaveForB = false } = {}) {
    localStorage.setItem('runrobin_token', 'good-token');
    let stored = 'ORIGINAL', release = () => {}, n = 0;
    const base = server({ drafts: { 'app-b': { script: 'B-SCRIPT', title: '' } } });
    globalThis.fetch = vi.fn((url, o = {}) => {
      const u = String(url), m = o.method || 'GET';
      if (!u.endsWith('/applications/app-a/draft')) return base(url, o);
      calls.push({ method: m, url: u, body: o.body });
      if (m === 'GET') return respond(200, { script: stored, title: '' });
      const script = JSON.parse(o.body).script;
      if (n++ === 0) {
        if (firstAnswer === 200) stored = script;  // the real endpoint commits, then answers; only the answer is held
        return new Promise((res, rej) => { release = () => {
        if (firstAnswer === 'reject') return rej(new Error('network'));
        res({ ok: firstAnswer === 200, status: firstAnswer, json: () => Promise.resolve({}) }); }; });
      }
      stored = script;
      return respond(200, {});
    });
    const { container } = render(<App />);
    fireEvent.click(await screen.findByText('Systems'));
    await waitFor(() => expect(screen.getByText('Application A')).toBeDefined());
    fireEvent.click(screen.getByText('Application A'));
    await waitFor(() => expect(screen.getByDisplayValue('ORIGINAL')).toBeDefined());
    fireEvent.change(screen.getByDisplayValue('ORIGINAL'), { target: { value: 'FIRST-EDIT' } });
    await waitFor(() => expect(calls.some(c => c.method === 'PUT')).toBe(true), { timeout: 2000 });
    fireEvent.change(screen.getByDisplayValue('FIRST-EDIT'), { target: { value: 'FINAL-EDIT' } });
    await new Promise(r => setTimeout(r, 700));  // FINAL-EDIT has waited past the save delay
    if (leaveForB) {
      fireEvent.click(container.querySelector('.path span button'));
      await waitFor(() => expect(screen.getByText('Application B')).toBeDefined());
      fireEvent.click(screen.getByText('Application B'));
      await waitFor(() => expect(screen.getByDisplayValue('B-SCRIPT')).toBeDefined());
    }
    release();
    await new Promise(r => setTimeout(r, 700));
    const putsA = calls.filter(c => c.method === 'PUT' && c.url.includes('app-a')).map(c => JSON.parse(c.body).script);
    const putsB = calls.filter(c => c.method === 'PUT' && c.url.includes('app-b'));
    return { putsA, putsB, stored };
  }

  test('TC-08g the first save answers 500: the later edit is still saved', async () => {
    const { putsA, stored } = await laterEdit(500);
    expect(putsA).toEqual(['FIRST-EDIT', 'FINAL-EDIT']);
    expect(stored).toBe('FINAL-EDIT');
  });

  test('TC-08h the first save is rejected (network): the later edit is still saved', async () => {
    const { putsA, stored } = await laterEdit('reject');
    expect(putsA).toEqual(['FIRST-EDIT', 'FINAL-EDIT']);
    expect(stored).toBe('FINAL-EDIT');
  });

  test('TC-08i leaving for B after the later edit waited: A keeps it, B keeps its own', async () => {
    const { putsA, putsB, stored } = await laterEdit(200, { leaveForB: true });
    expect(putsA).toEqual(['FIRST-EDIT', 'FINAL-EDIT']);
    expect(putsB).toEqual([]);
    expect(stored).toBe('FINAL-EDIT');
  });
});

describe('REQ-492 the sign-in page', () => {
  const html = fs.readFileSync(path.resolve(__dirname, '../login.html'), 'utf8');
  const body = html.slice(html.indexOf('<body>') + 6, html.lastIndexOf('<script>'));
  const script = html.slice(html.lastIndexOf('<script>') + 8, html.lastIndexOf('</script>'));
  function run(fetchImpl) {
    document.body.innerHTML = body;
    const win = { location: { replace } };
    new Function('window', 'fetch', 'localStorage', 'document', script)(win, fetchImpl, localStorage, document);
  }

  test('TC-07 a stored login goes on only when the server accepts it; a refused one is removed; a new sign-in starts clean', async () => {
    localStorage.setItem('runrobin_token', 'expired-token');
    run(vi.fn(() => respond(401, {})));
    await waitFor(() => expect(localStorage.getItem('runrobin_token')).toBeNull());
    expect(replace).not.toHaveBeenCalled();

    localStorage.setItem('runrobin_token', 'good-token');
    run(vi.fn(() => respond(200, { user: { id: 'u1' } })));
    await waitFor(() => expect(replace).toHaveBeenCalledWith('/'));

    replace.mockReset(); localStorage.clear();
    localStorage.setItem('testrobin.scriptDraft', LEFTOVER);
    run(vi.fn(() => respond(200, { token: 'new-token', user: { id: 'u2' } })));
    document.getElementById('email').value = 'b@example.com';
    document.getElementById('pwd').value = 'not-a-real-one';
    fireEvent.submit(document.getElementById('loginForm'));
    await waitFor(() => expect(replace).toHaveBeenCalledWith('/'));
    expect(localStorage.getItem('runrobin_token')).toBe('new-token');
    expect(localStorage.getItem('testrobin.scriptDraft')).toBeNull();
  });
});
