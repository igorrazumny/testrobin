"""REQ-598: a live demo of TestRobin that anyone can enter without credentials.

app.testrobin.ai/demo shows the sign-in page in its demo form (dashboard/demo.html): nothing to
type, one button enters the app as the demo user of the demo organization, which holds the
pre-filled practice tests (APPS below). The demo user runs those tests headless, with the live
view, and reads their reports; it changes nothing. A request with the demo user's login (its
token carries the role "demo") may only: read what the demo shows (the demo organization's
applications and test cases, which the app scopes to it, and the demo's own runs, reports and
evidence, checked here by run id), prepare and start one of the pre-filled tests, headless and
as stored here (the stored script and title are what the app receives, whatever the visitor
sent, so the compile cache holds and a run is always the pre-filled test), within the caps
(HOURLY an hour and DAILY a day over all visitors together, one at a time), and stop one of the
demo's own runs. Everything else is refused with a short message. A request without that login
passes through unchanged, so real users and the agents' ways in are not touched.

The content lives here. seed_demo() creates or restores it; the app runs it at every start
(backend.main, next to the first user's seed) and `make demo-seed` runs it by hand against the
database DATABASE_URL names, so a deploy neither loses nor duplicates the demo. It never touches
an account that is not the demo's: a user with the demo's address outside the demo organization
stops the seed with an error.

Mounted in backend/asgi.py like backend.login_guard, because backend/main.py is at the
file-size cap.
"""
import asyncio
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from starlette.concurrency import run_in_threadpool
from starlette.responses import FileResponse, JSONResponse

from backend import auth_local

logger = logging.getLogger("runrobin")

ORG_SLUG = "testrobin-demo"
ORG_NAME = "TestRobin live demo"
EMAIL = "demo@testrobin.ai"
NAME = "Live demo visitor"
ROLE = "demo"                      # the demo user's role; its login token carries it
HOURLY, DAILY = 3, 12              # runs over all visitors together
HOUR, DAY = timedelta(hours=1), timedelta(days=1)
PAGE = Path(__file__).resolve().parent.parent / "dashboard" / "demo.html"
STOP = re.compile(r"/runs/[^/]+/stop")
RUN_PATH = re.compile(r"/(?:runs|reports|evidence)/([^/]+)(?:/.*)?")   # a run, by id, however it is read
# What the demo user may read: the routes the dashboard needs. The app scopes applications and test
# cases to the caller's organization; a run, report or evidence is checked here against the demo's
# own runs. /traces (every organization's trace export, REQ-596) and /training are not in the demo.
READS = ("/health", "/sessions", "/applications", "/test-cases", "/runs", "/reports", "/evidence", "/consumption")

READ_ONLY = ("This is the live demo: its test cases are read-only. Run them with Execute, or sign in "
             "with your own account to change anything.")
NOT_IN_DEMO = "This is the live demo: that part of TestRobin is not in it. Sign in with your own account to use it."
ONLY_PREFILLED = "This is the live demo: only its pre-filled tests can run, headless, as they are."
BUSY = ("This is the live demo: a test is running in TestRobin's browser right now, and one runs at a time. "
        "Try again in a minute.")
LIMIT = ("This is the live demo: it runs at most {hourly} tests an hour and {daily} a day for all "
         "visitors together. It is open again at {when} UTC.")
NOT_SET_UP = "The live demo is not set up on this TestRobin."
UNAVAILABLE = "The live demo could not check its limits; try again in a minute."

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


class DemoSeedError(Exception):
    """The demo cannot be seeded without touching an account that is not the demo's."""


def normalize(text):
    """A script as the compiler reads it: one step per non-empty line, without surrounding blanks."""
    return "\n".join(line.strip() for line in str(text or "").splitlines() if line.strip())


# --- the content -------------------------------------------------------------------------------

def seed_demo(db):
    """Create or restore the demo organization, its user and its applications; safe to repeat.

    The user has no password (no password login exists for the demo; /demo/enter mints its
    login) and the role "demo". Each application's script and title are set back to APPS, and a
    soft-deleted one is active again. Nothing else in the database is touched: a user with the
    demo's address that is not in the demo organization is never changed; the seed raises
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
            app = Application(org_id=org.id, name=spec["name"])
            db.add(app)
        app.url, app.description = spec["url"], spec["description"]
        app.draft_script, app.draft_title = spec["script"], spec["title"]
        app.draft_updated_at = datetime.now(timezone.utc)
        app.is_active = True
        apps.append(app)
    db.commit()
    for app in apps:
        db.refresh(app)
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


def enter():
    """POST /demo/enter: the demo user's login, as /auth/login answers, without credentials."""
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
        token = auth_local.create_access_token(user.id, user.org_id, user.email, user.role)
        log_action(db, user.org_id, user.id, "demo_enter", "user", user.id)
        return JSONResponse({"token": token, "user": user.to_dict()})
    finally:
        db.close()


# --- what the demo may read and run, and how often ---------------------------------------------

def demo_org_id(db):
    from backend.db.models import Organization
    org = db.query(Organization).filter_by(slug=ORG_SLUG).first()
    return org.id if org else None


def demo_apps(db, org_id):
    """{application id: {"script", "title"}} as stored, for the demo's active applications."""
    from backend.db.models import Application
    rows = db.query(Application).filter_by(org_id=org_id, is_active=True).all()
    return {a.id: {"script": a.draft_script or "", "title": a.draft_title or ""} for a in rows}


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
    return bool(headless_driver.RESERVED)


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


def _owned(run_id):
    """True when the run is one of the demo's own (a worker thread)."""
    from backend.db import get_db
    db = next(get_db())
    try:
        org_id = demo_org_id(db)
        return org_id is not None and run_org(db, run_id) == org_id
    finally:
        db.close()


def open_again(times, now):
    """None when a run may start now; else when the demo is open again (aware UTC).

    `times` are the starts of the newest runs. The caps hold over sliding windows: with HOURLY
    runs in the last hour, the next one may start when the oldest of those leaves the hour."""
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


async def decide(path, body, now=None):
    """(refusal, body) for a demo compile or start: the refusal, or None and the body to pass on.

    The body passed on carries the stored script and title, so the app compiles the same text every
    time (one compile-cache entry per test, REQ-438) and runs exactly the pre-filled test."""
    try:
        data = json.loads(body or b"{}")
    except ValueError:
        data = None
    if not isinstance(data, dict):
        return refuse(ONLY_PREFILLED), body
    try:
        apps, times = await run_in_threadpool(_lookups)
    except Exception as exc:  # noqa: BLE001 - a failed read is never a pass
        logger.warning("REQ-598: the demo's lookups failed: %r", exc)
        return refuse(UNAVAILABLE, status=503), body
    when = open_again(times, now or datetime.now(timezone.utc))
    if path == "/test-cases/compile-text":
        _, app = _match(apps, data.get("text"))
        if app is None:
            return refuse(ONLY_PREFILLED), body
        if when is not None:  # preparing a test is the first half of a run: the same caps apply
            return refuse(LIMIT.format(hourly=HOURLY, daily=DAILY, when=when.strftime("%H:%M"))), body
        # The app records a test case for a compile that names an application; the demo's content
        # is fixed, so the demo's compile names none and only prepares the steps.
        forward = {**data, "text": app["script"], "title": app["title"], "app_id": ""}
        return None, json.dumps(forward).encode("utf-8")
    if data.get("headless") is not True:
        return refuse(ONLY_PREFILLED), body
    _, app = _match(apps, data.get("script_text"), data.get("app_id"))
    if app is None:
        return refuse(ONLY_PREFILLED), body
    if browser_busy():
        return refuse(BUSY), body
    if when is not None:
        return refuse(LIMIT.format(hourly=HOURLY, daily=DAILY, when=when.strftime("%H:%M"))), body
    forward = {**data, "script_text": app["script"], "title": app["title"]}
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


def mount(inner, page=PAGE):
    """Wrap the app: /demo and /demo/enter exist, and a request with the demo user's login may only
    read what the demo shows, prepare and start a pre-filled test within the caps, and stop its own run."""
    lock = asyncio.Lock()  # one demo start at a time, so the count the cap reads includes the last start

    async def app(scope, receive, send):
        if scope["type"] != "http":
            await inner(scope, receive, send)
            return
        path, method = scope.get("path", ""), (scope.get("method") or "GET").upper()
        if path == "/demo" and method in ("GET", "HEAD"):
            await FileResponse(str(page))(scope, receive, send)
            return
        if path == "/demo/enter" and method == "POST":
            await (await run_in_threadpool(enter))(scope, receive, send)
            return
        if demo_claims(_authorization(scope)) is None:
            await inner(scope, receive, send)
            return
        if method == "POST" and path == "/runs/start":
            body = await _read_body(receive)
            async with lock:
                refusal, body = await decide(path, body)
                await (refusal or inner)(scope, _replay(body), send)
            return
        if method == "POST" and path == "/test-cases/compile-text":
            refusal, body = await decide(path, await _read_body(receive))
            await (refusal or inner)(scope, _replay(body), send)
            return
        if method not in ("GET", "HEAD", "OPTIONS") and not (method == "POST" and STOP.fullmatch(path)):
            await refuse(READ_ONLY)(scope, receive, send)
            return
        run = RUN_PATH.fullmatch(path)
        if run is not None:  # a run, report or evidence by id: only the demo's own runs, also for a stop
            try:
                owned = await run_in_threadpool(_owned, run.group(1))
            except Exception as exc:  # noqa: BLE001 - a failed read is never a pass
                logger.warning("REQ-598: the demo's run lookup failed: %r", exc)
                await refuse(UNAVAILABLE, status=503)(scope, receive, send)
                return
            await (inner if owned else refuse(NOT_IN_DEMO))(scope, receive, send)
            return
        await (inner if _reads(path) else refuse(NOT_IN_DEMO))(scope, receive, send)

    return app


if __name__ == "__main__":
    main()
