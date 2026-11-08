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
    await waitFor(() => expect(screen.getByText('Application A')).toBeDefined());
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
    await waitFor(() => expect(screen.getByText('Application A')).toBeDefined());
    fireEvent.click(screen.getByText('Application A'));
    await waitFor(() => expect(screen.getByDisplayValue('A-SCRIPT')).toBeDefined());
    fireEvent.click(container.querySelector('.topbar-breadcrumb-prefix'));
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
