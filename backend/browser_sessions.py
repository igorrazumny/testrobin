"""REQ-597 clause 1: every connection on TestRobin's browser channel (/ws) identifies its caller.

A connection registers with {"type": "register", "session_id": ..., "authorization": "Bearer <login>"}:
the login comes with the registration, never in the address. It is checked exactly as the protected
routes check it (backend.auth_local.get_current_user), in a worker thread because it may read the user
from the database; without a database every login is the dev user, as for every route (local
development). The kind of client a registration states (the extension, or the local agent in agent/)
does not matter: every one needs the login.

A session's name belongs to the organization whose user registered it first, until the app restarts.
Another organization's registration of that name is refused, and a reconnect by the same organization
is accepted, so a run's commands, which look the name up for every send, never reach another
organization. The run routes start runs only on sessions of the caller's organization (owned_by).
"""
from fastapi import HTTPException
from starlette.concurrency import run_in_threadpool

REFUSED = "Registration refused: a valid TestRobin login is needed, for a session of your organization."

owners = {}  # session name -> id of the organization whose user registered it first (until a restart)


async def claim(session_id, authorization, check=None):
    """(organization id, None) when this login may register the session name; (None, why) otherwise.
    `check` is get_current_user unless a test injects one."""
    if check is None:
        from backend.auth_local import get_current_user as check
    if not isinstance(authorization, str):
        authorization = None  # a login that is not text is no login
    try:
        user = await run_in_threadpool(check, authorization)  # it may read the user from the database
    except HTTPException:
        return None, "no valid login"
    if getattr(user, "role", None) == "demo":  # REQ-612: visitors run only in TestRobin's browser, so no shared channel
        return None, "the live demo does not connect a browser"
    org = str(user.org_id)
    if owners.setdefault(session_id, org) != org:
        return None, "the session belongs to another organization"
    return org, None


def owned_by(session_id, org_id):
    """True when the session's name was registered by a user of this organization."""
    return session_id in owners and owners[session_id] == str(org_id)
