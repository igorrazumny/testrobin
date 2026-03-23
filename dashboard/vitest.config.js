import { defineConfig } from 'vitest/config';

export default defineConfig({
  esbuild: {
    jsx: 'transform',
    jsxFactory: 'React.createElement',
    jsxFragment: 'React.Fragment',
  },
  define: {
    // app.jsx expects React/ReactDOM as globals (loaded via CDN in browser).
    // In Vitest (ESM), unqualified globals don't resolve — remap to globalThis.
    React: 'globalThis.React',
    ReactDOM: 'globalThis.ReactDOM',
  },
  test: {
    environment: 'jsdom',
    globals: true,
    setupFiles: ['./test-setup.js'],
    environmentOptions: {
      jsdom: { url: 'http://localhost:8080' },
    },
  },
});
