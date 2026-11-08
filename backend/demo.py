"""REQ-598: a live demo of TestRobin that anyone can enter without credentials.

app.testrobin.ai/demo shows the sign-in page in its demo form (dashboard/demo.html): nothing to
type, one button enters the app as the demo user of the demo organization, which holds the
pre-filled practice tests (APPS below). The demo user runs those tests headless, with the live
view, and reads their reports; it changes nothing. A request with the demo user's login (its
token carries the role "demo") may only: read what the demo shows (the demo organization's
applications and test cases, which the app scopes to it, and the demo's own runs, reports and
evidence, checked here by run id), prepare and start one of the pre-filled tests within the caps
(HOURLY an hour and DAILY a day over all visitors together, one at a time), and stop one of the
demo's own runs. Everything else is refused with a short message. A request without that login
passes through unchanged, so real users and the agents' ways in are not touched.

Preparing a demo test never depends on the visitor's text or on the compiler's best-effort cache:
the guard compiles the stored script itself, once, under its lock, keeps the compiled steps with
the application (Application.settings["demo_prepared"], keyed by the script's hash) and serves
them to every later visitor; a start runs exactly those steps with the stored script and title.
The model is called only for a test not yet prepared, at most HOURLY times an hour and DAILY a day
in this process (ATTEMPTS), whatever the visitors do.

The content lives here. seed_demo() creates or restores it; the app runs it at every start
(backend.main, next to the first user's seed) and `make demo-seed` runs it by hand against the
database DATABASE_URL names, so a deploy neither loses nor duplicates the demo. It never touches
an account that is not the demo's: a user with the demo's address outside the demo organization
stops the seed with an error.

Mounted in backend/asgi.py like backend.login_guard, because backend/main.py is at the
file-size cap.
"""
import asyncio
import hashlib
import json
import logging
import re
from http.cookies import SimpleCookie
from weakref import WeakKeyDictionary
from datetime import datetime, timedelta, timezone
from pathlib import Path

from starlette.concurrency import run_in_threadpool
from starlette.responses import FileResponse, JSONResponse

from backend import auth_local, demo_visitors

logger = logging.getLogger("runrobin")

ORG_SLUG = "testrobin-demo"
ORG_NAME = "TestRobin live demo"
EMAIL = "demo@testrobin.ai"
NAME = "Live demo visitor"
ROLE = "demo"                      # the demo user's role; its login token carries it
HOURLY, DAILY = 3, 12              # runs, and model calls for preparing, over all visitors together
HOUR, DAY = timedelta(hours=1), timedelta(days=1)
PAGE = Path(__file__).resolve().parent.parent / "dashboard" / "demo.html"
STOP = re.compile(r"/runs/[^/]+/stop")
RUN_PATH = re.compile(r"/(?:runs|reports|evidence)/([^/]+)(?:/.*)?")   # a run, by id, however it is read
FOLDER_START = re.compile(r"/folders/[^/]+/run")
FOLDER_RUN = re.compile(r"/folder-runs/([^/]+)(/stop)?")
_LOCKS = WeakKeyDictionary()


def operation_lock():
    """REQ-606: public and folder-driven demo starts share one lock per server loop."""
    loop = asyncio.get_running_loop()
    if loop not in _LOCKS:
        _LOCKS[loop] = asyncio.Lock()
    return _LOCKS[loop]


PREPARED = "demo_prepared"         # Application.settings key: {"hash": ..., "steps": [...]}
ATTEMPTS = []                      # when this process called the model to prepare a demo test (aware UTC)
# What the demo user may read: the routes the dashboard needs. The app scopes applications and test
# cases to the caller's organization; a run, report or evidence is checked here against the demo's
# own runs. /traces (every organization's trace export, REQ-596) and /training are not in the demo.
READS = ("/health", "/sessions", "/applications", "/test-cases", "/runs", "/reports", "/evidence",
         "/auth/me", "/folders", "/folder-runs")  # REQ-492/606: the dashboard confirms the login before it shows anything

READ_ONLY = ("This is the live demo: its test cases are read-only. Run them with Execute, or sign in "
             "with your own account to change anything.")
NOT_IN_DEMO = "This is the live demo: that part of TestRobin is not in it. Sign in with your own account to use it."
ONLY_PREFILLED = "This is the live demo: only its pre-filled tests can run, headless, as they are."
NOT_PREPARED = "This is the live demo: this test is not prepared yet. Click Execute again in a minute."
BUSY = ("TestRobin's browser is busy with another test, so this test did not start. Nothing is wrong with this "
        "test. One test runs at a time on this browser; start it again once the browser is free.")
LIMIT = ("This is the live demo: it runs at most {hourly} tests an hour and {daily} a day for all "
         "visitors together. It is open again at {when} UTC.")
PREPARING_PAUSED = "This is the live demo: its tests could not be prepared for now. Try again at {when} UTC."
NOT_SET_UP = "The live demo is not set up on this TestRobin."
SESSION_ENDED = "This live demo session has ended. Enter the demo again for a fresh start."
POLLS = ("/sessions", "/health")
UNAVAILABLE = "The live demo could not check its limits; try again in a minute."
NOT_PREPARABLE = "The live demo could not prepare the test; try again in a minute."

APPS = [
    {
        "name": "Practice shop (Swag Labs)",
        "url": "https://www.saucedemo.com/",
        "description": "Sauce Labs' public practice shop: log in, put a backpack in the cart and check out.",
        "title": "Buy a backpack and check out",
        "script": "\n".join([
            "Open https://www.saucedemo.com/",
            "Type 'standard_user' into the 'Username' field",
            "Type 'secret_sauce' into the 'Password' field",
            "Click 'Login'",
            "Click 'Add to cart' under 'Sauce Labs Backpack'",
            "Click the shopping cart icon in the top right corner",
            "Click 'Checkout'",
            "Type 'Test' into the 'First Name' field",
            "Type 'Robin' into the 'Last Name' field",
            "Type '8000' into the 'Zip/Postal Code' field",
            "Click 'Continue'",
            "Click 'Finish'",
            "Check that the page says 'Thank you for your order!'",
        ]),
    },
    {
        "name": "Practice web form (Selenium)",
        "url": "https://www.selenium.dev/selenium/web/web-form.html",
        "description": "Selenium's public practice form: fill every kind of field and submit.",
        "title": "Fill the form and submit",
        "script": "\n".join([
            "Open https://www.selenium.dev/selenium/web/web-form.html",
            "Type 'Test Robin' into the 'Text input' field",
            "Type 'demo' into the 'Password' field",
            "Type 'Hello from the TestRobin live demo' into the 'Textarea' field",
            "Tick the 'Default checkbox' checkbox",
            "Select the 'Default radio' option",
            "Click 'Submit'",
            "Check that the page says 'Form submitted'",
        ]),
    },
]


# REQ-606: entry/reading checks only; no question submission, private login or model comparison.
APPS.extend([
    {"name": "GlassHood", "url": "https://app.glasshood.ai/demo", "group": "Proprietary solutions",
     "description": "Enter the public read-only monitoring demo.",
     "title": "Open the GlassHood read-only demo",
     "script": "\n".join(["Open https://app.glasshood.ai/demo",
         "If the entry page shows 'Live demo', click it; if the read-only workspace is already open "
         "with 'Read-only' and 'All systems', do not click anything",
         "Check that the page shows 'Read-only' and 'All systems'"])},
    {"name": "ColdVault", "url": "https://coldvault.ai/", "group": "Proprietary solutions",
     "description": "Open the anonymous entry screen without sending a question.",
     "title": "Open the ColdVault anonymous workspace",
     "script": "\n".join(["Open https://coldvault.ai/",
         "If a security confirmation dialog is shown, choose 'Continue to ColdVault'",
         "Check that the page shows 'Multiple AIs. One answer. Encrypted.' and an empty question field"])},
])


class DemoSeedError(Exception):
    """The demo cannot be seeded without touching an account that is not the demo's."""


def normalize(text):
    """A script as the compiler reads it: one step per non-empty line, without surrounding blanks."""
    return "\n".join(line.strip() for line in str(text or "").splitlines() if line.strip())


def script_hash(script):
    return hashlib.sha256(normalize(script).encode("utf-8")).hexdigest()


def parsed_steps(script):
    """A script's steps as the app's compile route parses them (backend.main.compile_text)."""
    return [{"step_number": i, "description": re.sub(r"^\d+[\.\)]\s*", "", line)}
            for i, line in enumerate(normalize(script).splitlines(), 1)]


# --- the content -------------------------------------------------------------------------------

def seed_demo(db):
    """Create or restore the demo organization, its user and its applications; safe to repeat.

    The user has no password (no password login exists for the demo; /demo/enter mints its
    login) and the role "demo". Each application's script and title are set back to APPS, and a
    soft-deleted one is active again; prepared steps stay (they are keyed by the script's hash,
    so a changed script is prepared again). Nothing else in the database is touched: a user with
    the demo's address that is not in the demo organization is never changed; the seed raises
    DemoSeedError and leaves everything as it was."""
    from backend.db.models import Application, Organization, User

    org = db.query(Organization).filter_by(slug=ORG_SLUG).first()
    user = db.query(User).filter_by(email=EMAIL).first()
    if user is not None and (org is None or user.org_id != org.id):
        raise DemoSeedError(f"REQ-598: a user with the demo's address {EMAIL} exists outside the demo "
                            "organization; the demo was not seeded and nothing was changed")
    if org is None:
        org = Organization(name=ORG_NAME, slug=ORG_SLUG)
        db.add(org)
        db.commit()
        db.refresh(org)
        logger.info("REQ-598: seeded the demo organization")
    if user is None:
        user = User(org_id=org.id, email=EMAIL, name=NAME, role=ROLE, password_hash=None)
        db.add(user)
        logger.info("REQ-598: seeded the demo user")
    else:
        user.role, user.password_hash, user.is_active = ROLE, None, True
    db.commit()
    apps = []
    for spec in APPS:
        app = db.query(Application).filter_by(org_id=org.id, name=spec["name"]).first()
        if app is None:
            from backend.demo_folders import new_application
            app = new_application(db, org.id, spec["name"])
        app.url, app.description = spec["url"], spec["description"]
        app.draft_script, app.draft_title = spec["script"], spec["title"]
        app.draft_updated_at = datetime.now(timezone.utc)
        app.is_active = True
        apps.append(app)
    db.commit()
    for app in apps:
        db.refresh(app)
    from backend.demo_folders import seed_cases
    seed_cases(db, org, apps, APPS)
    demo_visitors.purge_stored(db, org.id)  # REQ-612: no visitor exists at a start, so none of their data may
    return org, user, apps


def main():
    """`make demo-seed`: seed or restore the demo in the database DATABASE_URL names."""
    from sqlalchemy.engine import make_url

    from backend.db import _get_db_url, get_db, init_db
    where = make_url(_get_db_url()).render_as_string(hide_password=True)
    init_db()
    db = next(get_db())
    try:
        try:
            org, user, apps = seed_demo(db)
        except DemoSeedError as exc:
            raise SystemExit(str(exc)) from None
        print(f"REQ-598: the live demo is in place in {where}")
        print(f"  organization {org.name} ({org.slug}), user {user.email} (role {user.role}, no password)")
        for app in apps:
            print(f"  application {app.name}: {len(normalize(app.draft_script).splitlines())} steps")
    finally:
        db.close()


# --- the demo user's login -----------------------------------------------------------------------

def demo_claims(authorization):
    """The login's claims when the request comes from the demo user, else None."""
    if not isinstance(authorization, str) or not authorization.startswith("Bearer "):
        return None
    try:
        claims = auth_local.decode_access_token(authorization[7:])
    except ValueError:
        return None
    return claims if claims.get("role") == ROLE else None


def enter(secure=False):
    """POST /demo/enter: a new visitor's login, as /auth/login answers, without credentials (REQ-612)."""
    from backend.db import get_db, use_db
    if not use_db():
        return JSONResponse(status_code=501, content={"error": "DB not enabled"})
    from backend.audit import log_action
    from backend.db.queries import get_user_by_email
    db = next(get_db())
    try:
        user = get_user_by_email(db, EMAIL)
        if user is None or not user.is_active or user.role != ROLE:
            return JSONResponse(status_code=503, content={"error": NOT_SET_UP})
        visitor = demo_visitors.register()
        token = auth_local.create_access_token(user.id, user.org_id, user.email, user.role, extra={"visitor": visitor})
        log_action(db, user.org_id, user.id, "demo_enter", "user", user.id)
        answer = JSONResponse({"token": token, "user": user.to_dict()})
        answer.set_cookie(demo_visitors.COOKIE, visitor, httponly=True, samesite="lax", secure=secure, path="/")
        return answer
    finally:
        db.close()


# --- what the demo may read and run, and how often ---------------------------------------------

def demo_org_id(db):
    from backend.db.models import Organization
    org = db.query(Organization).filter_by(slug=ORG_SLUG).first()
    return org.id if org else None


def demo_apps(db, org_id):
    """{application id: {"script", "title", "prepared"}} for the demo's active applications; "prepared"
    is the stored compiled steps when they belong to the stored script, else None."""
    from backend.db.models import Application
    out = {}
    for a in db.query(Application).filter_by(org_id=org_id, is_active=True).all():
        kept = (a.settings or {}).get(PREPARED) or {}
        prepared = kept.get("steps") if kept.get("hash") == script_hash(a.draft_script) else None
        out[a.id] = {"script": a.draft_script or "", "title": a.draft_title or "", "prepared": prepared or None}
    return out


def store_prepared(db, app_id, script, steps):
    """Keep a demo test's compiled steps with its application, keyed by the script's hash."""
    from backend.db.models import Application
    app = db.query(Application).filter_by(id=app_id).first()
    if app is None:
        raise LookupError(f"REQ-598: no application {app_id} to keep the prepared steps with")
    app.settings = {**(app.settings or {}), PREPARED: {"hash": script_hash(script), "steps": steps}}
    db.commit()


def compile_script(script):
    """The app's own compiler on the stored script (a model call; the compile cache may hit)."""
    from backend.compiler import compile_steps
    return compile_steps(parsed_steps(script))


def run_times(db, org_id):
    """When the demo's newest DAILY runs started (aware UTC), newest first."""
    from backend.db.models import Run
    rows = (db.query(Run.created_at).filter_by(org_id=org_id)
            .order_by(Run.created_at.desc()).limit(DAILY).all())
    return [_utc(r[0]) for r in rows if r[0] is not None]


def run_org(db, run_id):
    """The organization a run belongs to, from its row; None for a run the database does not know."""
    from backend.db.models import Run
    row = db.query(Run.org_id).filter_by(id=run_id).first()
    return row[0] if row else None


def browser_busy():
    """True while a headless run holds TestRobin's one browser (from any way in)."""
    from backend import headless_driver
    from backend import execution_slots
    return bool(headless_driver.RESERVED) or execution_slots.blocked()


def _utc(dt):
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _lookups():
    """The demo's applications and run times in one database session (a worker thread)."""
    from backend.db import get_db
    db = next(get_db())
    try:
        org_id = demo_org_id(db)
        if org_id is None:
            return {}, []
        return demo_apps(db, org_id), run_times(db, org_id)
    finally:
        db.close()


def _keep(app_id, script, steps):
    """Store a demo test's prepared steps (a worker thread)."""
    from backend.db import get_db
    db = next(get_db())
    try:
        store_prepared(db, app_id, script, steps)
    finally:
        db.close()


def open_again(times, now):
    """None when one more may happen now; else when the window is open again (aware UTC).

    `times` are the newest events (runs started, or model calls made). The caps hold over sliding
    windows: with HOURLY events in the last hour, the next may happen when the oldest of those
    leaves the hour."""
    when = None
    for limit, window in ((HOURLY, HOUR), (DAILY, DAY)):
        recent = sorted((_utc(t) for t in times if now - _utc(t) < window), reverse=True)
        if len(recent) >= limit:
            candidate = recent[limit - 1] + window
            when = candidate if when is None or candidate > when else when
    return when


def refuse(message, status=403):
    return JSONResponse(status_code=status, content={"error": message})


def _match(apps, text, app_id=None):
    """The (id, app) whose stored script is `text` as the compiler reads it; of `app_id` when given."""
    wanted = normalize(text)
    for aid, app in apps.items():
        if wanted and normalize(app["script"]) == wanted and (app_id is None or aid == app_id):
            return aid, app
    return None, None


def _data(body):
    try:
        data = json.loads(body or b"{}")
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


async def prepare(body, now=None):
    """The answer to a demo compile: the stored title and the prepared steps of the pre-filled test the
    visitor's text names, or a refusal. Called under the guard's lock.

    A test not yet prepared is compiled from the stored script, once, and kept; the model is called
    at most HOURLY times an hour and DAILY a day for this, whatever the visitors send."""
    data = _data(body)
    if data is None:
        return refuse(ONLY_PREFILLED)
    try:
        apps, times = await run_in_threadpool(_lookups)
    except Exception as exc:  # noqa: BLE001 - a failed read is never a pass
        logger.warning("REQ-598: the demo's lookups failed: %r", exc)
        return refuse(UNAVAILABLE, status=503)
    now = now or datetime.now(timezone.utc)
    app_id, app = _match(apps, data.get("text"))
    if app is None:
        return refuse(ONLY_PREFILLED)
    when = open_again(times, now)
    if when is not None:  # preparing a test is the first half of a run: the same caps apply
        return refuse(LIMIT.format(hourly=HOURLY, daily=DAILY, when=when.strftime("%H:%M")))
    if app["prepared"] is None:
        paused = open_again(ATTEMPTS, now)
        if paused is not None:
            return refuse(PREPARING_PAUSED.format(when=paused.strftime("%H:%M")), status=503)
        ATTEMPTS.append(now)
        try:
            steps = await run_in_threadpool(compile_script, app["script"])
        except Exception as exc:  # noqa: BLE001 - the model or the compiler failed; the attempt counts
            logger.warning("REQ-598: preparing the demo test %s failed: %r", app_id, exc)
            return refuse(NOT_PREPARABLE, status=503)
        try:
            await run_in_threadpool(_keep, app_id, app["script"], steps)
        except Exception as exc:  # noqa: BLE001 - the answer stands; the next compile prepares again, bounded
            logger.warning("REQ-598: keeping the prepared demo test %s failed: %r", app_id, exc)
        app["prepared"] = steps
    return JSONResponse({"title": app["title"], "steps": app["prepared"]})


async def decide(body, now=None):
    """(refusal, body) for a demo start: the refusal, or None and the body to pass on, which carries
    the stored script and title and the prepared steps, so the app runs exactly the pre-filled test."""
    data = _data(body)
    if data is None:
        return refuse(ONLY_PREFILLED), body
    try:
        apps, times = await run_in_threadpool(_lookups)
    except Exception as exc:  # noqa: BLE001 - a failed read is never a pass
        logger.warning("REQ-598: the demo's lookups failed: %r", exc)
        return refuse(UNAVAILABLE, status=503), body
    if data.get("headless") is not True:
        return refuse(ONLY_PREFILLED), body
    app_id, app = _match(apps, data.get("script_text"), data.get("app_id"))
    if app is None:
        return refuse(ONLY_PREFILLED), body
    if app["prepared"] is None:
        return refuse(NOT_PREPARED), body
    if browser_busy():  # "busy" tells the dashboard this is a temporary condition, not an error (REQ-606 clause 5)
        return JSONResponse(status_code=403, content={"error": BUSY, "busy": True}), body
    when = open_again(times, now or datetime.now(timezone.utc))
    if when is not None:
        return refuse(LIMIT.format(hourly=HOURLY, daily=DAILY, when=when.strftime("%H:%M"))), body
    # The body the app gets is built here from the matched test, never from the visitor's fields (F-BG-1,
    # A start without app_id was forwarded without one, and the app writes the run
    # row, which the caps count and the ownership check reads, only when app_id is set). The visitor's
    # session name stays: the dashboard's headless runs carry one.
    forward = {"session_id": str(data.get("session_id") or ""), "steps": app["prepared"], "app_id": app_id,
               "title": app["title"], "script_text": app["script"], "headless": True}
    return None, json.dumps(forward).encode("utf-8")


# --- the ASGI wrapper ----------------------------------------------------------------------------

def _authorization(scope):
    for name, value in scope.get("headers") or []:
        if name.lower() == b"authorization":
            return value.decode("latin-1")
    return None


def _reads(path):
    return any(path == p or path.startswith(p + "/") for p in READS)


async def _read_body(receive):
    body = b""
    while True:
        message = await receive()
        if message.get("type") == "http.disconnect":
            return body
        body += message.get("body", b"")
        if not message.get("more_body"):
            return body


def _replay(body):
    """A receive() that hands the app the body the guard already read."""
    sent = False

    async def receive():
        nonlocal sent
        if sent:
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    return receive


def _cookie(scope, name):
    for key, value in scope.get("headers") or []:
        if key.lower() == b"cookie":
            jar = SimpleCookie(value.decode("latin-1"))
            return jar[name].value if name in jar else None
    return None


def _is_https(scope):
    forwarded = dict(scope.get("headers") or []).get(b"x-forwarded-proto", b"")
    return scope.get("scheme") == "https" or forwarded == b"https"


def _remember(send, field, keep):
    """Pass a JSON answer on, and note the id in it that makes it this visitor's."""
    started = {}

    async def wrapped(message):
        if message["type"] == "http.response.start":
            started["status"] = message["status"]
        elif message["type"] == "http.response.body" and started.get("status") == 200:
            data = _data(message.get("body"))
            if data and data.get(field):
                keep(data[field])
        await send(message)

    return wrapped


def mount(inner, page=PAGE):
    """Wrap the app: /demo and /demo/enter exist; each demo visitor is a separate sandbox (REQ-612) that
    may only read what the demo shows and its own runs, prepare and start a pre-filled test within the
    caps, and stop its own run. A run of a visitor is closed to everyone else, with or without a login."""

    async def app(scope, receive, send):
        if scope["type"] != "http":
            await inner(scope, receive, send)
            return
        path, method = scope.get("path", ""), (scope.get("method") or "GET").upper()
        if path == "/demo" and method in ("GET", "HEAD"):
            await FileResponse(str(page))(scope, receive, send)
            return
        if path == "/demo/enter" and method == "POST":
            await (await run_in_threadpool(enter, _is_https(scope)))(scope, receive, send)
            demo_visitors.ensure_sweeper()
            return
        claims = demo_claims(_authorization(scope))
        visitor = claims.get("visitor") if claims else None
        run = RUN_PATH.fullmatch(path)
        owner = demo_visitors.owner(run.group(1)) if run else None
        if owner is not None and owner not in (visitor, _cookie(scope, demo_visitors.COOKIE)):
            await refuse(NOT_IN_DEMO)(scope, receive, send)  # another visitor's, whoever asks and however
            return
        if claims is None:
            await inner(scope, receive, send)
            return
        if not demo_visitors.known(visitor):
            await refuse(SESSION_ENDED, status=401)(scope, receive, send)
            return
        if path == "/demo/leave" and method == "POST":
            await run_in_threadpool(demo_visitors.scrub, demo_visitors.leave(visitor))
            await JSONResponse({"left": True})(scope, receive, send)
            return
        job = FOLDER_RUN.fullmatch(path)
        if not (method == "GET" and (path in POLLS or run or job)):  # an open tab's polling is not activity
            demo_visitors.touch(visitor)
        if job is not None:
            allowed = demo_visitors.owns_job(visitor, job.group(1)) and (method == "GET" or (method == "POST" and job.group(2)))
            await (inner if allowed else refuse(NOT_IN_DEMO))(scope, receive, send)
            return
        if method == "POST" and FOLDER_START.fullmatch(path):
            # The folder route checks organization ownership; every child passes prepare/decide.
            await inner(scope, receive, _remember(send, "id", lambda j: demo_visitors.add_job(visitor, j)))
            return
        if method == "POST" and path == "/test-cases/compile-text":
            body = await _read_body(receive)
            async with operation_lock():
                answer = await prepare(body)
            await answer(scope, _replay(body), send)  # the demo's compile never reaches the app
            return
        if method == "POST" and path == "/runs/start":
            body = await _read_body(receive)
            async with operation_lock():
                refusal, body = await decide(body)
                await (refusal or inner)(scope, _replay(body), _remember(send, "run_id", lambda r: demo_visitors.add_run(visitor, r)))
            return
        if method not in ("GET", "HEAD", "OPTIONS") and not (method == "POST" and STOP.fullmatch(path)):
            await refuse(READ_ONLY)(scope, receive, send)
            return
        if path == "/runs":  # the demo's organization is shared; a visitor's own runs are on its own page
            await JSONResponse({"runs": []})(scope, receive, send)
            return
        if run is not None:  # a run, report or evidence by id: only the visitor's own, also for a stop
            await (inner if owner == visitor else refuse(NOT_IN_DEMO))(scope, receive, send)
            return
        await (inner if _reads(path) else refuse(NOT_IN_DEMO))(scope, receive, send)

    return app


if __name__ == "__main__":
    main()
