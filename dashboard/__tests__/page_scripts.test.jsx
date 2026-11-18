/**
 * The page loads folders, panels and app as three classic scripts that share one script scope (index.html). The
 * other tests load each file as a module of its own, where a name declared twice at the top level, or a script
 * missing from the page or the image, would not show. This loads them as the page does.
 */
import { test, expect } from 'vitest';
import vm from 'node:vm';
import fs from 'node:fs';
import path from 'node:path';
import { execFileSync } from 'node:child_process';

const here = path.resolve(__dirname, '..');
// esbuild's own program, as a process of its own: its library refuses to run inside the tests' browser stand-in
const cache = {};
const compiled = name => cache[name] ??= execFileSync(path.join(here, 'node_modules', '.bin', 'esbuild'),
  [path.join(here, name + '.jsx'), '--loader:.jsx=jsx', '--jsx=transform', '--log-level=error'], { encoding: 'utf8' });

function page() {
  const store = {};
  const s = { console, setTimeout, clearTimeout, setInterval, clearInterval, URL, fetch: () => Promise.reject(new Error('no network')),
    React: { useState: () => [null, () => {}], useCallback: f => f, useRef: () => ({ current: null }), useEffect: () => {},
             createElement: () => ({}), Component: class {}, Fragment: 'f' },
    ReactDOM: { createRoot: () => ({ render: () => { s.rendered = true; } }) },
    localStorage: { getItem: k => store[k] ?? null, setItem: (k, v) => { store[k] = v; }, removeItem: k => { delete store[k]; } },
    document: { getElementById: id => (id === 'root' ? {} : null), addEventListener: () => {}, createElement: () => ({}) },
    navigator: {}, location: { origin: 'https://example.test', search: '', href: 'https://example.test/' } };
  s.window = s; s.self = s; s.top = s; s.globalThis = s;
  return vm.createContext(s);
}
const order = () => [...fs.readFileSync(path.join(here, 'index.html'), 'utf8').matchAll(/<script src="(\w+)\.compiled\.js">/g)].map(m => m[1]);

test('the page names its three scripts, the panels before the app', () => {
  expect(order()).toEqual(['folders', 'panels', 'app']);
});

test('the three scripts load into one shared scope in the page\'s order, and the app renders', () => {
  const s = page();
  for (const name of order()) vm.runInContext(compiled(name), s, { filename: name + '.compiled.js' });
  expect(s.rendered).toBe(true);
  const parts = ['GeneratePanel', 'GapAnalysisPanel', 'RunHistoryPanel', 'AppDocuments', 'TestCaseEditor', 'TestCasePanel',
                 'ScriptEditorPanel', 'ApplicationList', 'EditApplicationForm', 'CreateApplicationForm', 'FolderPanel', 'App', 'runOutcome'];
  expect(parts.filter(n => vm.runInContext(`typeof ${n}`, s) !== 'function')).toEqual([]);
  // what the panels read of app.jsx is in the shared scope once the app has loaded
  expect(vm.runInContext('[typeof API_BASE, typeof authFetch, typeof fetchReport, typeof isDemo, typeof randomPlaceholder, typeof _signingOut].join()', s))
    .toBe('string,function,function,function,function,boolean');
});

test('a name declared at the top level of two scripts stops the page, and this check sees it', () => {
  const s = page();
  vm.runInContext(compiled('folders'), s);
  vm.runInContext('const { useState } = React;\n' + compiled('panels'), s);      // what a careless edit of panels.jsx would do
  let refused = null;
  try { vm.runInContext(compiled('app'), s); } catch (e) { refused = e; }
  expect(refused && refused.name).toBe('SyntaxError');                             // the page's own error class, by name
  expect(String(refused.message)).toContain('useState');
});

test('the image compiles and ships every script the page names', () => {
  const docker = fs.readFileSync(path.join(here, '..', 'Dockerfile'), 'utf8');
  for (const name of order()) {
    expect(docker).toContain(`npx babel ${name}.jsx `);
    expect(docker).toContain(`COPY --from=jsx-build /build/${name}.compiled.js /app/dashboard/${name}.compiled.js`);
    expect(docker).toMatch(new RegExp(`COPY dashboard/[^\\n]*dashboard/${name}\\.jsx|COPY dashboard/${name}\\.jsx`));
  }
});

test('neither script is over the repository\'s 1500-line limit', () => {
  for (const name of ['app', 'panels', 'folders'])
    expect(fs.readFileSync(path.join(here, name + '.jsx'), 'utf8').split('\n').length).toBeLessThan(1500);
});
