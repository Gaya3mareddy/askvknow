"""Bot Framework endpoint for the AskVKnow Teams app (see app/teams_bot.py for the security model).
Off (404) unless BOT_APP_ID and BOT_APP_SECRET are set."""
from __future__ import annotations

import logging
import time

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from .. import audit, teams_bot as bot
from ..answer import ask
from ..config import get_settings
from ..db import get_db
from .employee import _hits

router = APIRouter(tags=["teams"])
log = logging.getLogger("askvknow.teams")


def _rate_ok(oid: str) -> bool:
    now, q = time.time(), _hits[oid]
    while q and now - q[0] > 60:
        q.popleft()
    if len(q) >= get_settings().rate_limit_per_minute:
        return False
    q.append(now)
    return True


@router.post("/api/messages", include_in_schema=False)
def messages(request: Request, activity: dict = Body(...), db: Session = Depends(get_db)):
    if not bot.enabled():
        raise HTTPException(404, "Not found")
    try:
        bot.validate_request(request.headers.get("Authorization", ""), activity)
    except bot.BotAuthError as exc:
        log.warning("Rejected /api/messages: %s", exc)
        raise HTTPException(401, "Unauthorized") from exc
    if not bot.service_url_ok(activity.get("serviceUrl", "")) or not (activity.get("conversation") or {}).get("id"):
        raise HTTPException(400, "Bad activity")
    if bot.tenant_of(activity) != get_settings().tenant_id:
        audit.record(db, action="teams.message", decision="deny", reason="conversation from another tenant",
                     detail={"tenant": bot.tenant_of(activity)})
        raise HTTPException(403, "Tenant not allowed")

    kind = activity.get("type")
    if kind == "conversationUpdate":
        me = (activity.get("recipient") or {}).get("id")
        if any(m.get("id") != me for m in activity.get("membersAdded") or []):
            bot.send({**activity, "id": None}, bot.WELCOME)
        return {}
    if kind != "message":
        return {}
    text = bot.clean_text(activity.get("text", ""))
    if not text:
        return {}

    p = bot.principal_for(db, activity)
    if p is None or p.employee is None:
        audit.record(db, action="teams.message", decision="deny", principal=p, reason="account not linked to an employee")
        bot.send(activity, bot.NOT_LINKED)
        return {}
    if not _rate_ok(p.oid):
        bot.send(activity, "You're sending messages very quickly - please wait a minute and try again.")
        return {}
    try:
        ans = ask(db, p, text, bot.conversation_key(activity)).to_dict()
        bot.send(activity, bot.format_answer(ans))
    except Exception:  # noqa: BLE001 - always answer the user, details go to the log
        log.exception("Teams message failed")
        bot.send(activity, "Sorry, something went wrong on my side. Please try again, or ask me to raise a ticket with HR or IT.")
    return {}
