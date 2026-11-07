/**
 * REQ-573 (amended 2026-11-07), clause 8: the dashboard's step list uses the report's vocabulary
 * (Passed, Failed, Execution error, Not run, Inconclusive) from the engine's real result shape (status plus
 * verification method), and labels a checking step's picture Checked (TC-REQ-573-27).
 */
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { describe, test, expect, vi } from 'vitest';

import '../app.jsx';

const { UnifiedStepView } = globalThis;

const steps = [1, 2, 3, 4, 5, 6].map(n => ({ step_number: n, user_text: `Step ${n} of the test` }));
const results = [
  { step_number: 1, status: 'passed', result_data: { status: 'done', verification_method: 'agent_done_pass' } },
  { step_number: 2, status: 'failed', result_data: { status: 'failed', verification_method: 'agent_done_fail' } },
  { step_number: 3, status: 'failed', result_data: { status: 'failed', verification_method: 'screenshot_timeout' } },
  { step_number: 4, status: 'failed', result_data: { status: 'failed', verification_method: 'ai_error' } },
  { step_number: 5, status: 'skipped', result_data: { status: 'skipped', verification_method: 'padded_skipped' } },
  { step_number: 6, status: 'unknown', result_data: { status: 'unknown' } },
];
const evidence = { steps: [{ step_number: 1, has_before_screenshot: true, has_after_screenshot: false, actions: 0 }] };

describe("REQ-573 the step list speaks the report's vocabulary", () => {
  test("the engine's results carry the report's words, and a checking step's picture is Checked", async () => {
    globalThis.fetch = vi.fn(() => Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(evidence) }));
    render(<UnifiedStepView title="A test" sourceFile="script" steps={steps} runId="run-1" headless
      onExecute={vi.fn()} onReset={vi.fn()} onBackToEditor={vi.fn()}
      runStatus={{ status: 'failed', current_step: 6, total_steps: 6, results, summary: { passed: 1, failed: 3, total: 6 } }} />);
    expect(screen.getByText('Passed')).toBeDefined();
    expect(screen.getByText('Failed')).toBeDefined();
    expect(screen.getAllByText('Execution error')).toHaveLength(2);  // a screenshot timeout and a failed AI call
    expect(screen.getByText('Not run')).toBeDefined();
    expect(screen.getByText('Inconclusive')).toBeDefined();
    expect(screen.queryByText('PASS')).toBeNull();
    expect(screen.queryByText('FAIL')).toBeNull();
    await waitFor(() => expect(screen.getByText('[img]')).toBeDefined());
    fireEvent.click(screen.getByText('Step 1 of the test'));
    expect(screen.getByText('Checked')).toBeDefined();
    expect(screen.queryByText('Before')).toBeNull();
  });
});
