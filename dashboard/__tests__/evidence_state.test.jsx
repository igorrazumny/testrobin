/** REQ-481 clause 7b: the evidence state of an ended run, on the page. */
import React from 'react';
import { render, screen, waitFor, cleanup } from '@testing-library/react';
import { test, expect, vi, afterEach, beforeEach } from 'vitest';
import '../panels.jsx';

const { EvidenceState } = globalThis;
const answer = (data, ok = true) => Promise.resolve({ ok, status: ok ? 200 : 500, json: () => Promise.resolve(data) });
let calls;
function serve(reply) {
  calls = [];
  globalThis.API_BASE = '';
  globalThis.authFetch = vi.fn((url, opts) => { calls.push({ url, opts }); return reply(calls.length); });
}
beforeEach(() => { Object.defineProperty(globalThis, '_signingOut', { value: false, configurable: true, writable: true }); });
afterEach(() => { cleanup(); vi.useRealTimers(); });

const FAILED = "Evidence incomplete: a save of this run's evidence failed. The test's result is unchanged. The report holds what was recorded; steps or pictures may be missing.";

test('a run that has not ended asks nothing and shows nothing', async () => {
  serve(() => answer({ state: 'failed', text: FAILED }));
  render(<EvidenceState runId="run-1" done={false} />);
  await new Promise(r => setTimeout(r, 20));
  expect(calls).toEqual([]);
  expect(screen.queryByTestId('evidence-state')).toBeNull();
});

test.each([['complete'], ['not_kept']])('%s evidence shows nothing', async (state) => {
  serve(() => answer({ state, text: null, warnings_recorded: true, note: null }));
  render(<EvidenceState runId="run-1" done={true} />);
  await waitFor(() => expect(calls.length).toBe(1));
  await new Promise(r => setTimeout(r, 20));
  expect(screen.queryByTestId('evidence-state')).toBeNull();
  expect(calls[0].url).toBe('/evidence/run-1/state');
  expect(calls[0].opts.headers['X-TestRobin-Background']).toBe('1');     // REQ-594: showing a state is not use
});

test('incomplete evidence is an alert with the server\'s sentence, and the note about warnings when there is one', async () => {
  serve(() => answer({ state: 'failed', text: FAILED, warnings_recorded: false, note: 'Warnings raised during this run were not recorded.' }));
  render(<EvidenceState runId="run-1" done={true} />);
  const box = await screen.findByRole('alert');
  expect(box.textContent).toContain(FAILED);
  expect(box.textContent).toContain('Warnings raised during this run were not recorded.');
  expect(calls.length).toBe(1);                                          // settled: not asked again
});

test('evidence that is being saved is a quiet status, asked again every 5 seconds until it settles', async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  serve(n => answer(n < 3 ? { state: 'saving', text: 'Evidence is being saved.' } : { state: 'complete', text: null }));
  render(<EvidenceState runId="run-1" done={true} />);
  const box = await screen.findByRole('status');
  expect(box.textContent).toBe('Evidence is being saved.');
  await vi.advanceTimersByTimeAsync(4000);
  expect(calls.length).toBe(1);
  await vi.advanceTimersByTimeAsync(6500);
  await waitFor(() => expect(calls.length).toBe(3));
  await waitFor(() => expect(screen.queryByTestId('evidence-state')).toBeNull());   // complete: nothing is shown
  await vi.advanceTimersByTimeAsync(20000);
  expect(calls.length).toBe(3);
  expect(calls.every(c => c.opts.headers['X-TestRobin-Background'] === '1')).toBe(true);
});

test.each([
  ['an answer without a state', () => answer({ error: 'TestRobin is waking' }, false)],
  ['an answer that is not JSON', () => Promise.resolve({ ok: true, json: () => Promise.reject(new Error('not json')) })],
  ['a request that fails', () => Promise.reject(new Error('offline'))],
])('%s reads as unreadable, never as complete or incomplete', async (_name, reply) => {
  serve(reply);
  render(<EvidenceState runId="run-1" done={true} />);
  const box = await screen.findByRole('alert');
  expect(box.textContent).toBe("This run's evidence state could not be read. Reload the page to try again.");
});

test.each([
  ['a failed response with a complete-shaped body', () => answer({ state: 'complete', text: null }, false)],
  ['a state this page does not know', () => answer({ state: 'archived', text: null })],
  ['an incomplete state without its sentence', () => answer({ state: 'failed' })],
  ['an incomplete state with an empty sentence', () => answer({ state: 'failed', text: '' })],
])('%s reads as unreadable, never as nothing', async (_name, reply) => {
  serve(reply);
  render(<EvidenceState runId="run-1" done={true} />);
  const box = await screen.findByRole('alert');
  expect(box.textContent).toBe("This run's evidence state could not be read. Reload the page to try again.");
});

test('another run\'s late answer never shows on this run, and leaving stops the asking', async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  let release;
  const held = new Promise(r => { release = r; });
  serve(n => (n === 1 ? held : answer({ state: 'complete', text: null })));
  const view = render(<EvidenceState runId="run-1" done={true} />);
  view.rerender(<EvidenceState runId="run-2" done={true} />);
  await waitFor(() => expect(calls.length).toBe(2));
  release({ ok: true, json: () => Promise.resolve({ state: 'failed', text: FAILED }) });
  await vi.advanceTimersByTimeAsync(50);
  expect(screen.queryByTestId('evidence-state')).toBeNull();
  serve(() => answer({ state: 'saving', text: 'Evidence is being saved.' }));
  view.rerender(<EvidenceState runId="run-3" done={true} />);
  await screen.findByRole('status');
  view.unmount();
  await vi.advanceTimersByTimeAsync(20000);
  expect(calls.length).toBe(1);
});
