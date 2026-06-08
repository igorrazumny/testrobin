"""REQ-572: a StaticFiles subclass that serves the dashboard HTML/JS with
`Cache-Control: no-cache` so the browser REVALIDATES on every load.

Why: the work-laptop iframes the Cloud Run URL directly and won't hard-refresh, so after a
deploy the browser kept serving a STALE cached `app.compiled.js`. The data was fresh (the
API returned the new step `user_text`), but the *rendering code* wasn't — making REQ-571
look unshipped. `no-cache` is "revalidate, don't blindly refetch": StaticFiles still sends an
ETag, so an unchanged file returns a cheap 304 and a changed file (after a deploy) is
re-fetched automatically. Non-HTML/JS assets (icons, images) keep their default caching.

Kept in its own module (not main.py) so it's unit-testable without importing the full app
(which triggers DB init)."""

from starlette.staticfiles import StaticFiles


class NoCacheStaticFiles(StaticFiles):
    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        # path is the normalized relative path; "." is the directory root (-> index.html in
        # html mode). Force revalidation for the entrypoint HTML and the JS bundle only.
        if path == "." or path.endswith((".html", ".js")):
            response.headers["Cache-Control"] = "no-cache, must-revalidate"
        return response
