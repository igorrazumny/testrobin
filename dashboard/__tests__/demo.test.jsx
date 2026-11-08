/**
 * REQ-598: the live demo's visitor in the dashboard. The demo user's login carries the role
 * "demo"; the dashboard then shows the Live demo mark, hides what the server would refuse and
 * keeps the pre-filled test case read-only, with Execute still there.
 */
import { render, screen, waitFor, fireEvent } from '@testing-library/react';
import { vi, describe, test, expect } from 'vitest';

import '../app.jsx';

const { App, ScriptEditorPanel } = globalThis;

const APPS = [{ id: 'a1', name: 'Practice shop (Swag Labs)', url: 'https://www.saucedemo.com/',
                description: 'The practice shop', test_case_count: 0, document_count: 0 }];

function signedIn(role) {
  localStorage.setItem('runrobin_token', 'a-token');
  localStorage.setItem('runrobin_user', JSON.stringify({ email: 'x@example.com', role }));
}

function dbFetch(url) {
  const routes = {
    '/health': { status: 'ok', version: 'test', db_mode: true },
    '/sessions': { sessions: [] },
    '/applications': { applications: APPS },
    '/folders': { folders: [{ id: 'f1', name: 'Proprietary solutions', parent_id: null }, { id: 'f2', name: 'External solutions', parent_id: null }] },
    // REQ-492: the server confirms the login with its user (the dashboard opens only on a confirmed user)
    '/auth/me': { user: { id: 'u1', ...JSON.parse(localStorage.getItem('runrobin_user') || '{}') } },
  };
  const match = Object.keys(routes).find(k => String(url).includes(k));
  return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(match ? routes[match] : {}) });
}

const editorProps = { onExecute: vi.fn(), appId: 'a1', text: 'Open https://www.saucedemo.com/', onTextChange: vi.fn(),
                      title: 'Buy a backpack', onTitleChange: vi.fn(), sessionCount: 0 };

describe('REQ-598 the live demo visitor', () => {
  test('sees the Live demo mark and its folders, without editing controls', async () => {
    signedIn('demo');
    globalThis.fetch = vi.fn(dbFetch);
    render(<App />);
    await waitFor(() => expect(screen.getByText('Proprietary solutions')).toBeDefined());
    expect(screen.getByText('Live demo')).toBeDefined();
    expect(screen.queryByText('New System')).toBeNull();
    expect(screen.queryByText('Folders')).toBeNull();
    expect(screen.queryByText('Systems')).toBeNull();
    expect(screen.queryByText('Edit')).toBeNull();
    expect(screen.queryByText('Delete')).toBeNull();
  });

  test('a start refused by a busy browser is a notice with a manual try again, and the test stays in view', async () => {
    signedIn('admin');
    let starts = 0;
    globalThis.fetch = vi.fn((url, opts) => {
      const u = String(url), json = v => Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(v) });
      if (u.includes('/compile-text')) return json({ title: 'T', steps: [{ intent: 'Open the shop' }] });
      if (u.includes('/runs/start')) {
        starts += 1;
        return starts === 1 ? Promise.resolve({ ok: false, status: 403, json: () => Promise.resolve({ error: 'held', busy: true }) }) : json({ run_id: 'r1' });
      }
      if (u.includes('/draft')) return json({ script: 'Open the shop', title: 'T' });
      return dbFetch(url);
    });
    render(<App />);
    fireEvent.click(await screen.findByText('Systems'));
    fireEvent.click(await screen.findByText('Practice shop (Swag Labs)'));
    fireEvent.click(await waitFor(() => { const b = screen.getByText('Execute'); expect(b.disabled).toBe(false); return b; }));
    const notice = await screen.findByRole('status');
    expect(notice.textContent).toContain('did not start');
    expect(screen.queryByText('held')).toBeNull();
    expect(screen.getByText('Open the shop')).toBeDefined();
    await new Promise(r => setTimeout(r, 30));
    expect(starts).toBe(1);  // nothing retries by itself
    fireEvent.click(screen.getByText('Try again'));
    await waitFor(() => expect(starts).toBe(2));
    await waitFor(() => expect(screen.queryByRole('status')).toBeNull());
  });

  test('an older poll answering after the finished one never puts the run back to running', async () => {
    signedIn('admin');
    const done = { status: 'completed', total_steps: 1, current_step: 1, results: [{ step_number: 1, status: 'pass' }], summary: { passed: 1, failed: 0 } };
    const running = { status: 'running', total_steps: 1, current_step: 1, results: [] };
    const answer = v => ({ ok: true, status: 200, json: () => Promise.resolve(v) });
    window.HTMLElement.prototype.scrollIntoView = () => {};
    let polls = 0, releaseOld;
    const old = new Promise(r => { releaseOld = () => r(answer(running)); });
    globalThis.fetch = vi.fn(url => {
      const u = String(url), json = v => Promise.resolve(answer(v));
      if (u.includes('/compile-text')) return json({ title: 'T', steps: [{ intent: 'Open the shop' }] });
      if (u.includes('/runs/start')) return json({ run_id: 'r1' });
      if (u.endsWith('/runs/r1')) { polls += 1; return polls === 1 ? old : json(done); }
      if (u.includes('/evidence/')) return json({ steps: [] });
      if (u.includes('/draft')) return json({ script: 'Open the shop', title: 'T' });
      return dbFetch(url);
    });
    render(<App />);
    fireEvent.click(await screen.findByText('Systems'));
    fireEvent.click(await screen.findByText('Practice shop (Swag Labs)'));
    fireEvent.click(await waitFor(() => { const b = screen.getByText('Execute'); expect(b.disabled).toBe(false); return b; }));
    await screen.findByText('ALL PASSED', {}, { timeout: 3000 });
    releaseOld();
    await new Promise(r => setTimeout(r, 50));
    expect(screen.queryByText('ALL PASSED')).not.toBeNull();
    expect(screen.queryByText(/Running step/)).toBeNull();
  });

  test('coming back from Systems refreshes the suite counts', async () => {
    signedIn('admin');
    let count = 1, reads = 0;
    globalThis.fetch = vi.fn((url) => {
      if (/\/folders$/.test(String(url))) { reads += 1; return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ folders: [{ id: 'f1', name: 'Suite', parent_id: null, test_count: count }] }) }); }
      return dbFetch(url);
    });
    const { container } = render(<App />);
    await screen.findByLabelText('Run all tests in Suite');
    expect(screen.getAllByText('1').length).toBeGreaterThan(0);
    fireEvent.click(await screen.findByText('Systems'));
    count = 2;
    fireEvent.click(container.querySelector('.topbar-logo'));
    await screen.findAllByText('2');
    expect(reads).toBeGreaterThan(1);
  });

  describe('saved-case results in this visit', () => {
    function world(starts) {
      const held = {}, asked = {}, notYet = {}, snap = (id, results, status = 'completed') => ({ run_id: id, status, total_steps: results.length, results, started_at: 100, finished_at: 112 });
      const cases = ['A', 'B'].map(id => ({ id, title: 'Case ' + id, app_id: 'a1', application_name: 'Sys', folder_id: 'f1', version: 1, steps: [{ description: 'Go' }] }));
      const json = v => Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(v) });
      let n = 0;
      globalThis.fetch = vi.fn((url, opts = {}) => {
        const u = String(url);
        if (/\/folders$/.test(u)) return json({ folders: [{ id: 'f1', name: 'Suite', parent_id: null, test_count: 2 }] });
        if (u.endsWith('/folders/f1/cases')) return json({ test_cases: cases });
        const c = u.match(/\/test-cases\/([AB])(\/prepare)?$/);
        if (c && c[2] && held.prepare) { const p = held.prepare; held.prepare = null; return p; }
        if (c) return c[2] ? json({ title: 'x', steps: [{ intent: 'x' }], version: 1 }) : json(cases.find(x => x.id === c[1]));
        if (u.includes('/runs/start')) { const s = starts[n++]; return s.then ? s.then(json) : json(s); }
        const r = u.match(/\/runs\/(r\d)$/);
        if (r && notYet[r[1]] > 0) { notYet[r[1]] -= 1; return json({ error: 'Run not found' }); }
        if (r) { asked[r[1]] = (asked[r[1]] || 0) + 1; return held[r[1]] ? held[r[1]].promise : json(snap(r[1], [{ status: 'done' }])); }
        return dbFetch(url);
      });
      return { held, snap, asked, notYet };
    }
    async function runRow(container, id) {
      if (!screen.queryByLabelText('Run Case A')) fireEvent.click(await screen.findByRole('button', { name: /^Suite/ }));
      fireEvent.click(await screen.findByLabelText('Run Case ' + id));
      await waitFor(() => expect(container.querySelector('.path')).not.toBeNull());
    }
    const back = (container) => fireEvent.click(container.querySelector('.path button'));
    const row = (id) => screen.getByTestId('folder-case-' + id).textContent;

    test('a late answer for one run is never shown as another test case', async () => {
      signedIn('admin');
      const { held, snap } = world([{ run_id: 'r1' }, { run_id: 'r2' }]);
      let release; held.r1 = { promise: new Promise(r => { release = r; }) };
      const { container } = render(<App />);
      await runRow(container, 'A');
      await new Promise(r => setTimeout(r, 30));
      back(container);
      await runRow(container, 'B');
      await new Promise(r => setTimeout(r, 30));
      release({ ok: true, status: 200, json: () => Promise.resolve(snap('r1', [{ status: 'failed' }], 'aborted')) });
      await new Promise(r => setTimeout(r, 1200));
      back(container);
      await waitFor(() => { expect(row('A')).toContain('Failed'); expect(row('B')).toContain('Passed'); });
    });

    test('a run is polled one request at a time', async () => {
      signedIn('admin');
      const { held, asked } = world([{ run_id: 'r1' }]);
      held.r1 = { promise: new Promise(() => {}) };
      const { container } = render(<App />);
      await runRow(container, 'A');
      await waitFor(() => expect(asked.r1).toBeGreaterThan(0));
      back(container);  // the execution screen polls too; after leaving it only the result tracker remains
      await new Promise(r => setTimeout(r, 50));
      const before = asked.r1;
      await new Promise(r => setTimeout(r, 1300));
      expect(asked.r1).toBe(before);
    });

    test('an older attempt answering late never replaces a newer one', async () => {
      signedIn('admin');
      let release; const first = new Promise(r => { release = r; });
      const { snap, held } = world([first, { run_id: 'r2' }]);
      held.r1 = { promise: Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(snap('r1', [{ status: 'failed' }], 'aborted')) }) };
      const { container } = render(<App />);
      await runRow(container, 'A');
      await new Promise(r => setTimeout(r, 30));
      back(container);
      await runRow(container, 'A');
      await new Promise(r => setTimeout(r, 30));
      back(container);
      await waitFor(() => expect(row('A')).toContain('Passed'));
      release({ run_id: 'r1' });
      await new Promise(r => setTimeout(r, 60));
      expect(row('A')).toContain('Passed');
    });

    test('a preparation answering after the user left neither replaces a newer result nor starts a run', async () => {
      signedIn('admin');
      const { held } = world([{ run_id: 'r1' }]);
      let release; held.prepare = new Promise(r => { release = r; });
      const { container } = render(<App />);
      await runRow(container, 'A');
      await new Promise(r => setTimeout(r, 30));
      back(container);
      await runRow(container, 'A');
      await new Promise(r => setTimeout(r, 30));
      back(container);
      await waitFor(() => expect(row('A')).toContain('Passed'));
      release({ ok: false, status: 403, json: () => Promise.resolve({ error: 'Refused late' }) });
      await new Promise(r => setTimeout(r, 60));
      expect(row('A')).toContain('Passed');
    });

    test('a run not readable yet right after its start is still followed to its result', async () => {
      signedIn('admin');
      const { notYet } = world([{ run_id: 'r1' }]);
      notYet.r1 = 1;
      const { container } = render(<App />);
      await runRow(container, 'A');
      back(container);
      await waitFor(() => expect(row('A')).toContain('Passed'), { timeout: 3000 });
    });

    test('a refused later attempt reads Not run with its reason, not the earlier success', async () => {
      signedIn('admin');
      world([{ run_id: 'r1' }, { error: 'Demo allowance reached' }]);
      const { container } = render(<App />);
      await runRow(container, 'A');
      await new Promise(r => setTimeout(r, 30));
      back(container);
      await waitFor(() => expect(row('A')).toContain('Passed'));
      await runRow(container, 'A');
      await waitFor(() => expect(screen.getByText('Demo allowance reached')).toBeDefined());
      back(container);
      await waitFor(() => { expect(row('A')).toContain('Not run'); expect(row('A')).not.toContain('Passed'); });
      fireEvent.click(screen.getByLabelText('Expand Case A'));
      expect(row('A')).toContain('Demo allowance reached');
    });
  });

  test("a demo visitor's pictures are fetched with the login and no address carries a credential", async () => {
    signedIn('demo');
    localStorage.setItem('runrobin_token', 'a-token');
    globalThis.URL.createObjectURL = vi.fn(() => 'blob:picture');
    globalThis.URL.revokeObjectURL = vi.fn();
    const seen = [];
    globalThis.fetch = vi.fn((url, opts = {}) => { seen.push([String(url), opts.headers?.Authorization]); return Promise.resolve({ ok: true, status: 200, blob: () => Promise.resolve(new Blob(['x'])) }); });
    const { container } = render(<globalThis.RunImage src="/evidence/r1/screenshots/1/after" alt="After" />);
    await waitFor(() => expect(container.querySelector('img').getAttribute('src')).toBe('blob:picture'));
    expect(seen[0]).toEqual(['/evidence/r1/screenshots/1/after', 'Bearer a-token']);
    expect(seen[0][0]).not.toContain('vk=');
  });

  test('a run outcome follows the evidence report, not an absence of failures', () => {
    const { runOutcome } = globalThis, r = (status, results, total = results.length) => runOutcome({ status, results, total_steps: total });
    expect(r('running', [])).toBe('running');
    expect(r('aborted', [{ status: 'done' }, { status: 'failed' }])).toBe('failed');
    expect(r('completed', [{ status: 'skipped' }])).toBe('inconclusive');
    expect(r('completed', [{ status: 'done' }])).toBe('passed');
    expect(r('aborted', [{ status: 'done' }], 2)).toBe('inconclusive');
    expect(r('completed', [{ status: 'error' }])).toBe('error');
    expect(r('failed', [])).toBe('error');
  });

  test('gets a read-only script editor with Execute and without import, save or the own-browser option', () => {
    signedIn('demo');
    render(<ScriptEditorPanel {...editorProps} />);
    expect(screen.getByDisplayValue('Open https://www.saucedemo.com/').readOnly).toBe(true);
    expect(screen.getByDisplayValue('Buy a backpack').readOnly).toBe(true);
    expect(screen.queryByText('Import')).toBeNull();
    expect(screen.queryByText(/Save/)).toBeNull();
    expect(screen.queryByText(/Use my own browser/)).toBeNull();
    expect(screen.getByText('Execute').disabled).toBe(false);
    expect(screen.getByText(/this test case is read-only/)).toBeDefined();
  });

  test('a signed-in user keeps every control', async () => {
    signedIn('admin');
    globalThis.fetch = vi.fn(dbFetch);
    render(<App />);
    fireEvent.click(await screen.findByText('Systems'));
    await waitFor(() => expect(screen.getByText('New System')).toBeDefined());
    expect(screen.queryByText('Live demo')).toBeNull();
    expect(screen.getByText('Delete')).toBeDefined();
    render(<ScriptEditorPanel {...editorProps} />);
    expect(screen.getByDisplayValue('Open https://www.saucedemo.com/').readOnly).toBe(false);
    expect(screen.getByText('Import')).toBeDefined();
    expect(screen.getAllByText(/Use my own browser/).length).toBeGreaterThan(0);
  });
});
