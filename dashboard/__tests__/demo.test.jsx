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
