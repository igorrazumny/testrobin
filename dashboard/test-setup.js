import './folders.jsx';  // REQ-606: the separate browser script loads before app.compiled.js
import './panels.jsx';   // the panels moved out of app.jsx: loaded before it, as in the page
import React from 'react';
import * as ReactDOMClient from 'react-dom/client';
import { cleanup } from '@testing-library/react';
import { afterEach, vi } from 'vitest';

// app.js expects React and ReactDOM as browser globals
globalThis.React = React;
globalThis.ReactDOM = ReactDOMClient;

// Default fetch mock — returns healthy responses for common endpoints
function mockFetch(url) {
  const routes = {
    '/health': { status: 'ok', version: 'test', db_mode: false },
    '/sessions': { sessions: [] },
    '/applications': { applications: [] },
  };
  const match = Object.keys(routes).find(k => String(url).includes(k));
  return Promise.resolve({
    ok: true, status: 200,
    json: () => Promise.resolve(match ? routes[match] : {}),
  });
}
globalThis.fetch = vi.fn(mockFetch);

// Clean up after each test
afterEach(() => {
  cleanup();
  globalThis.fetch = vi.fn(mockFetch);
  localStorage.clear();
});
