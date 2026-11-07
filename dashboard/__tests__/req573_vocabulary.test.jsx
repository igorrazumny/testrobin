/**
 * REQ-573 (amended 2026-11-07), clause 8: the dashboard's step list uses the report's vocabulary
 * (Passed, Failed, Execution error, Not run), never PASS/FAIL or "done" (TC-REQ-573-27).
 */
import { render, screen } from '@testing-library/react';
import { describe, test, expect, vi } from 'vitest';

import '../app.jsx';

const { UnifiedStepView } = globalThis;

const steps = [1, 2, 3, 4].map(n => ({ step_number: n, user_text: `Step ${n} of the test` }));

describe("REQ-573 the step list speaks the report's vocabulary", () => {
  test("passed, failed, errored and skipped steps carry the report's words", () => {
    globalThis.fetch = vi.fn(() => Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ steps: [] }) }));
    render(<UnifiedStepView title="A test" sourceFile="script" steps={steps} runId="run-1" headless
      onExecute={vi.fn()} onReset={vi.fn()} onBackToEditor={vi.fn()}
      runStatus={{ status: 'failed', current_step: 4, total_steps: 4,
                   results: [{ step_number: 1, status: 'passed' }, { step_number: 2, status: 'failed' },
                             { step_number: 3, status: 'error' }, { step_number: 4, status: 'skipped' }],
                   summary: { passed: 1, failed: 2, total: 4 } }} />);
    expect(screen.getByText('Passed')).toBeDefined();
    expect(screen.getByText('Failed')).toBeDefined();
    expect(screen.getByText('Execution error')).toBeDefined();
    expect(screen.getByText('Not run')).toBeDefined();
    expect(screen.queryByText('PASS')).toBeNull();
    expect(screen.queryByText('FAIL')).toBeNull();
  });
});
