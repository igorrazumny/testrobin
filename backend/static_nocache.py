"""REQ-572: a StaticFiles subclass that serves the dashboard HTML/JS with
`Cache-Control: no-cache` so the browser REVALIDATES on every load.

Why: the work-laptop iframes the Cloud Run URL directly and won't hard-refresh, so after a
deploy the browser kept serving a STALE cached `app.compiled.js`. The data was fresh (the
API returned the new step `user_text`), but the *rendering code* wasn't — making REQ-571
look unshipped. `no-cache` is "revalidate, don't blindly refetch": StaticFiles still sends an
ETag, so an unchanged file returns a cheap 304 and a changed file (after a deploy) is
re-fetched automatically. Non-HTML/JS assets (icons, images) keep their default caching.

REQ-589 extension (2026-07-01): the architecture page's `styles.css` is a static, un-hashed
filename versioned manually via a `?v=N` query string in the page's own `<link>` tag — unlike
the main app's build output (hashed filenames, no manual versioning needed). A browser that
cached `architecture/styles.css?v=N` before a CSS-only edit keeps serving the STALE rules
indefinitely (the HTML is always fresh per the rule above, but an unchanged `?v=N` query
string looks identical to the browser, so it never revalidates). This bit production: a
3-day-stale cached stylesheet, paired with the same day's freshly-revalidated new HTML,
produced a visually broken page (an old sizing rule blowing up an icon that didn't exist in
the old markup) even though the deployed source was already correct. Force revalidation for
`architecture/*.css` specifically — NOT the main app's CSS, which keeps its own hashed-filename
cache-busting strategy and shouldn't lose its default caching for no reason.

Kept in its own module (not main.py) so it's unit-testable without importing the full app
(which triggers DB init)."""

from starlette.staticfiles import StaticFiles


class NoCacheStaticFiles(StaticFiles):
    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        # path is the normalized relative path; "." is the directory root (-> index.html in
        # html mode). Force revalidation for the entrypoint HTML, the JS bundle, and the
        # architecture page's manually-versioned CSS.
        if path == "." or path.endswith((".html", ".js")) or (
            path.startswith("architecture/") and path.endswith(".css")
        ):
            response.headers["Cache-Control"] = "no-cache, must-revalidate"
        return response
