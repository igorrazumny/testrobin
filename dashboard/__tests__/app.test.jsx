/**
 * Frontend state-transition tests for RunRobin dashboard.
 *
 * These catch render crashes (white screen bugs) that backend tests cannot detect.
 * Components are loaded from app.js via globalThis — see test-setup.js.
 */
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { vi, describe, test, expect } from 'vitest';

// Side-effectful import: defines components + assigns them to globalThis
import '../app.jsx';

const { App, ErrorBoundary, UnifiedStepView, ScriptEditorPanel } = globalThis;

const mockSteps = [
  { step_number: 1, intent: 'Click Login', action_type: 'click', target: 'Login', value: null, expected_result: '' },
  { step_number: 2, intent: 'Enter admin', action_type: 'type', target: 'username', value: 'admin', expected_result: '' },
];

// ── ErrorBoundary ──────────────────────────────────────────────────────────
describe('ErrorBoundary', () => {
  test('renders children when no error', () => {
    render(<ErrorBoundary><div>Hello</div></ErrorBoundary>);
    expect(screen.getByText('Hello')).toBeDefined();
  });

  test('catches render error and shows recovery UI', () => {
    const Bomb = () => { throw new Error('Test explosion'); };
    const spy = vi.spyOn(console, 'error').mockImplementation(() => {});
    render(<ErrorBoundary><Bomb /></ErrorBoundary>);
    expect(screen.getByText('Something went wrong')).toBeDefined();
    expect(screen.getByText(/Test explosion/)).toBeDefined();
    expect(screen.getByText('Try Again')).toBeDefined();
    expect(screen.getByText('Reload Page')).toBeDefined();
    spy.mockRestore();
  });

  test('Try Again button resets error state', () => {
    let shouldThrow = true;
    const MaybeBomb = () => {
      if (shouldThrow) throw new Error('Boom');
      return <div>Recovered</div>;
    };
    const spy = vi.spyOn(console, 'error').mockImplementation(() => {});
    render(<ErrorBoundary><MaybeBomb /></ErrorBoundary>);
    expect(screen.getByText('Something went wrong')).toBeDefined();
    shouldThrow = false;
    fireEvent.click(screen.getByText('Try Again'));
    expect(screen.getByText('Recovered')).toBeDefined();
    spy.mockRestore();
  });
});

// ── UnifiedStepView ────────────────────────────────────────────────────────
describe('UnifiedStepView', () => {
  const baseProps = {
    title: 'Test Case',
    sourceFile: 'script',
    steps: mockSteps,
    runId: null,
    runStatus: null,
    onExecute: vi.fn(),
    onReset: vi.fn(),
    onBackToEditor: vi.fn(),
  };

  test('renders step list', () => {
    render(<UnifiedStepView {...baseProps} />);
    expect(screen.getByText('Test Case')).toBeDefined();
    expect(screen.getByText(/2 steps/)).toBeDefined();
  });

  test('no crash when runId is set but runStatus is null', () => {
    // This was the exact crash from today: runStatus.current_step on null
    render(<UnifiedStepView {...baseProps} runId="abc-123" runStatus={null} />);
    expect(screen.getByText('Test Case')).toBeDefined();
  });

  test('shows running state when runStatus has data', () => {
    render(<UnifiedStepView {...baseProps} runId="abc-123"
      runStatus={{ status: 'running', current_step: 1, total_steps: 2, results: [] }} />);
    expect(screen.getByText(/Running step 1 of 2/)).toBeDefined();
  });

  test('shows ALL PASSED on success (status=passed from backend)', () => {
    render(<UnifiedStepView {...baseProps} runId="abc-123"
      runStatus={{
        status: 'completed', current_step: 2, total_steps: 2,
        results: [{ step_number: 1, status: 'passed' }, { step_number: 2, status: 'passed' }],
        summary: { passed: 2, failed: 0, total: 2 },
      }} />);
    expect(screen.getByText('ALL PASSED')).toBeDefined();
  });

  test('shows failure count and error message', () => {
    render(<UnifiedStepView {...baseProps} runId="abc-123"
      runStatus={{
        status: 'completed', current_step: 2, total_steps: 2,
        results: [
          { step_number: 1, status: 'done' },
          { step_number: 2, status: 'failed', error: 'Element not found' },
        ],
        summary: { passed: 1, failed: 1, total: 2 },
      }} />);
    expect(screen.getByText('1 FAILED')).toBeDefined();
    expect(screen.getByText('Element not found')).toBeDefined();
  });

  test('Back to Editor button calls handler', () => {
    const handler = vi.fn();
    render(<UnifiedStepView {...baseProps} onBackToEditor={handler} />);
    fireEvent.click(screen.getByText('Back to Editor'));
    expect(handler).toHaveBeenCalledOnce();
  });

  test('shows session input when not running', () => {
    render(<UnifiedStepView {...baseProps} />);
    expect(screen.getByPlaceholderText(/Session ID/)).toBeDefined();
  });
});

// ── ScriptEditorPanel ──────────────────────────────────────────────────────
describe('ScriptEditorPanel', () => {
  const baseProps = {
    onAccept: vi.fn(),
    appId: null,
    text: '',
    onTextChange: vi.fn(),
    title: '',
    onTitleChange: vi.fn(),
  };

  test('renders with empty text', () => {
    render(<ScriptEditorPanel {...baseProps} />);
    expect(screen.getByText('Script Editor')).toBeDefined();
  });

  test('renders with text content', () => {
    render(<ScriptEditorPanel {...baseProps} text="1. Click Login\n2. Enter credentials" />);
    expect(screen.getByText('Script Editor')).toBeDefined();
  });

  test('compile button disabled when text is empty', () => {
    render(<ScriptEditorPanel {...baseProps} />);
    expect(screen.getByText('Compile to Steps').disabled).toBe(true);
  });

  test('compile button enabled when text present', () => {
    render(<ScriptEditorPanel {...baseProps} text="Click Login" />);
    expect(screen.getByText('Compile to Steps').disabled).toBe(false);
  });

  test('shows error on server 500 (not crash)', async () => {
    globalThis.fetch = vi.fn(() => Promise.resolve({
      ok: false, status: 500,
      json: () => Promise.resolve({ detail: 'Internal Server Error' }),
    }));
    render(<ScriptEditorPanel {...baseProps} text="Click Login" />);
    fireEvent.click(screen.getByText('Compile to Steps'));
    await waitFor(() => {
      expect(screen.getByText(/Internal Server Error/)).toBeDefined();
    });
    expect(baseProps.onAccept).not.toHaveBeenCalled();
  });

  test('shows error when compile returns empty steps', async () => {
    globalThis.fetch = vi.fn(() => Promise.resolve({
      ok: true, status: 200,
      json: () => Promise.resolve({ title: 'Test', steps: [] }),
    }));
    render(<ScriptEditorPanel {...baseProps} text="Click Login" />);
    fireEvent.click(screen.getByText('Compile to Steps'));
    await waitFor(() => {
      expect(screen.getByText(/returned no steps/)).toBeDefined();
    });
  });
});

// ── App integration ────────────────────────────────────────────────────────
describe('App', () => {
  test('renders without crash', async () => {
    render(<App />);
    await waitFor(() => {
      expect(screen.getAllByText('Script Editor').length).toBeGreaterThan(0);
    });
  });
});
