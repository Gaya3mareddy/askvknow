"""Microsoft Teams bot channel: Teams talks to AskVKnow directly through the Bot Framework,
without Copilot Studio (so no Copilot Credits are needed).

Security model:
  * Every request to /api/messages must carry a Bot Framework token: RS256, issuer
    https://api.botframework.com, audience = our bot's app ID, signed by a key endorsed for
    the "msteams" channel, and its `serviceurl` claim must match the activity. Only Microsoft's
    Bot Connector can produce such a token, so the activity (including the sender's Entra
    object ID) is trusted the same way a validated user token is.
  * The conversation must belong to our tenant (ENTRA_TENANT_ID).
  * The sender is mapped to an employee with the same rules as the API (auth.resolve_employee):
    by Entra object ID, or on first contact by their sign-in name, then bound to the object ID.
    Nothing in the message text can change who the user is.
  * HR / IT / Admin roles come from the user's real app-role assignments on the AskVKnow API
    enterprise app, read from Microsoft Graph with the bot's credentials (needs the Graph
    application permission Application.Read.All on the bot's app registration). If Graph isn't
    available, the user gets employee/manager access only (never more).
  * Replies go only to Bot Connector hosts, so the bot's token can't be sent anywhere else.
Every question goes through answer.ask(): the same gateway, RBAC and audit log as the API.
"""
from __future__ import annotations

import hashlib
import html
import logging
import re
import threading
import time
from urllib.parse import urlparse

import httpx
import jwt
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .auth import APP_ROLE_MAP, Principal, resolve_employee
from .config import get_settings
from .models import Employee

log = logging.getLogger("askvknow.teams")

BF_ISSUER = "https://api.botframework.com"
BF_JWKS = "https://login.botframework.com/v1/.well-known/keys"
GRAPH = "https://graph.microsoft.com/v1.0"
# Bot Connector service URLs (public cloud and Microsoft's government clouds).
SERVICE_HOST_SUFFIXES = (".trafficmanager.net", ".botframework.com", ".teams.microsoft.com", ".teams.microsoft.us")
SYNTHETIC_NOTE = "(Demo: synthetic test data, not real employee records)"


class BotAuthError(Exception):
    pass


def enabled() -> bool:
    s = get_settings()
    return bool(s.bot_app_id and s.bot_app_secret)


# ------------------------------------------------------------------ inbound token validation
class _BotKeys:
    """Bot Framework signing keys with their channel endorsements; refreshed daily or on an unknown kid."""

    def __init__(self) -> None:
        self._keys: dict[str, tuple[object, set[str]]] = {}
        self._fetched = 0.0
        self._lock = threading.Lock()

    def _load(self) -> None:
        data = httpx.get(BF_JWKS, timeout=10).json()
        self._keys = {k["kid"]: (jwt.PyJWK(k).key, set(k.get("endorsements") or []))
                      for k in data.get("keys", []) if "kid" in k}
        self._fetched = time.time()

    def get(self, kid: str):
        with self._lock:
            if time.time() - self._fetched > 86400 or (kid not in self._keys and time.time() - self._fetched > 60):
                self._load()
            return self._keys.get(kid)


bot_keys = _BotKeys()


def validate_request(auth_header: str, activity: dict) -> dict:
    s = get_settings()
    if not auth_header.lower().startswith("bearer "):
        raise BotAuthError("missing bearer token")
    token = auth_header.split(" ", 1)[1].strip()
    try:
        header = jwt.get_unverified_header(token)
    except jwt.PyJWTError as exc:
        raise BotAuthError("malformed token") from exc
    if header.get("alg") != "RS256":
        raise BotAuthError("unsupported algorithm")
    entry = bot_keys.get(header.get("kid", ""))
    if entry is None:
        raise BotAuthError("unknown signing key")
    key, endorsements = entry
    if "msteams" not in endorsements:
        raise BotAuthError("key not endorsed for Teams")
    try:
        claims = jwt.decode(token, key=key, algorithms=["RS256"], audience=s.bot_app_id, issuer=BF_ISSUER,
                            options={"require": ["exp", "aud", "iss"]}, leeway=300)
    except jwt.PyJWTError as exc:
        raise BotAuthError(f"invalid token: {exc.__class__.__name__}") from exc
    if str(claims.get("serviceurl", "")).rstrip("/") != str(activity.get("serviceUrl", "")).rstrip("/"):
        raise BotAuthError("serviceUrl doesn't match the token")
    return claims


def service_url_ok(url: str) -> bool:
    u = urlparse(url or "")
    host = (u.hostname or "").lower()
    return u.scheme == "https" and any(host.endswith(sfx) for sfx in SERVICE_HOST_SUFFIXES)


# ------------------------------------------------------------------ outbound: tokens, replies, members
_tokens: dict[str, tuple[str, float]] = {}
_token_lock = threading.Lock()


def _app_token(scope: str, tenant: str) -> str:
    s = get_settings()
    with _token_lock:
        cached = _tokens.get(scope)
        if cached and cached[1] - 120 > time.time():
            return cached[0]
        r = httpx.post(f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token", timeout=15, data={
            "grant_type": "client_credentials", "client_id": s.bot_app_id, "client_secret": s.bot_app_secret,
            "scope": scope})
        r.raise_for_status()
        body = r.json()
        _tokens[scope] = (body["access_token"], time.time() + int(body.get("expires_in", 3600)))
        return body["access_token"]


def _connector_headers() -> dict:
    s = get_settings()
    return {"Authorization": "Bearer " + _app_token("https://api.botframework.com/.default", s.bot_token_tenant)}


def send(activity: dict, text: str) -> bool:
    base = activity["serviceUrl"].rstrip("/")
    conv = activity["conversation"]["id"]
    body = {"type": "message", "text": text, "textFormat": "markdown"}
    url = f"{base}/v3/conversations/{conv}/activities"
    if activity.get("id"):
        url += f"/{activity['id']}"
        body["replyToId"] = activity["id"]
    try:
        r = httpx.post(url, json=body, headers=_connector_headers(), timeout=15)
        if r.status_code >= 300:
            log.warning("Teams reply failed: %s %s", r.status_code, r.text[:300])
        return r.status_code < 300
    except httpx.HTTPError as exc:
        log.warning("Teams reply failed: %s", exc)
        return False


def member_upn(activity: dict) -> str:
    """The sender's sign-in name, asked from Teams itself (only when the oid isn't bound yet)."""
    base = activity["serviceUrl"].rstrip("/")
    frm = activity.get("from") or {}
    try:
        r = httpx.get(f"{base}/v3/conversations/{activity['conversation']['id']}/members/{frm.get('id', '')}",
                      headers=_connector_headers(), timeout=15)
        if r.status_code >= 300:
            return ""
        m = r.json()
    except (httpx.HTTPError, ValueError):
        return ""
    if m.get("aadObjectId") and m["aadObjectId"] != frm.get("aadObjectId"):
        return ""
    return (m.get("userPrincipalName") or m.get("email") or "").lower()


_roles_cache: dict[str, tuple[set[str], float]] = {}


def entra_roles(oid: str) -> set[str]:
    """App roles (AskVKnow.Admin / HR / IT) assigned to this user on the AskVKnow API enterprise app."""
    s = get_settings()
    if not s.bot_graph_roles or not s.api_client_id:
        return set()
    hit = _roles_cache.get(oid)
    if hit and hit[1] > time.time():
        return hit[0]
    try:
        h = {"Authorization": "Bearer " + _app_token("https://graph.microsoft.com/.default", s.tenant_id)}
        sp = httpx.get(f"{GRAPH}/servicePrincipals(appId='{s.api_client_id}')?$select=id,appRoles",
                       headers=h, timeout=15)
        sp.raise_for_status()
        sp = sp.json()
        values = {r["id"]: r.get("value", "") for r in sp.get("appRoles", [])}
        url = f"{GRAPH}/servicePrincipals/{sp['id']}/appRoleAssignedTo?$top=999"
        roles: set[str] = set()
        while url:
            r = httpx.get(url, headers=h, timeout=15)
            r.raise_for_status()
            page = r.json()
            for a in page.get("value", []):
                if a.get("principalId") == oid and values.get(a.get("appRoleId")) in APP_ROLE_MAP:
                    roles.add(values[a["appRoleId"]])
            url = page.get("@odata.nextLink")
    except (httpx.HTTPError, KeyError, ValueError) as exc:
        log.warning("Couldn't read app roles from Graph (%s); continuing with employee/manager access only", exc)
        return set()
    _roles_cache[oid] = (roles, time.time() + 300)
    return roles


# ------------------------------------------------------------------ identity and message handling
def principal_for(db: Session, activity: dict) -> Principal | None:
    frm = activity.get("from") or {}
    oid = frm.get("aadObjectId") or ""
    if not oid:
        return None
    emp = db.scalar(select(Employee).where(Employee.entra_oid == oid))
    upn = ""
    if emp is None:
        upn = member_upn(activity)
    employee = resolve_employee(db, {"oid": oid, "preferred_username": upn}) if (emp or upn) else None
    token_roles = entra_roles(oid)
    p = Principal(oid=oid, tid=get_settings().tenant_id, email=(employee.email if employee else upn),
                  name=frm.get("name", ""), token_roles=token_roles, channel="teams")
    p.roles = {APP_ROLE_MAP[r] for r in token_roles}
    p.employee = employee
    if employee is not None:
        p.roles.add("employee")
        if db.scalar(select(func.count()).select_from(Employee).where(Employee.manager_id == employee.id,
                                                                       Employee.is_active.is_(True))):
            p.roles.add("manager")
    return p


def tenant_of(activity: dict) -> str:
    return ((activity.get("conversation") or {}).get("tenantId")
            or ((activity.get("channelData") or {}).get("tenant") or {}).get("id") or "")


def clean_text(text: str) -> str:
    text = re.sub(r"<at>.*?</at>", " ", text or "", flags=re.S)
    text = html.unescape(re.sub(r"<[^>]+>", " ", text))
    return re.sub(r"\s+", " ", text).strip()[:2000]


def _teams_blocks(md: str) -> str:
    """Teams bot messages render markdown but not tables, and need blank lines between lines.
    Tables become "label: value" bullets; list items stay one per line."""
    from .render import plain
    out = []
    for block in re.split(r"\n\s*\n", md or ""):
        lines = block.splitlines()
        if lines and all(l.strip().startswith("|") for l in lines):
            out.append(plain(block))
        elif lines and all(re.match(r"\s*([-*]|\d+\.)\s", l) for l in lines):
            out.append("\n".join(lines))
        else:
            out.append("\n\n".join(lines))
    return "\n\n".join(out)


def format_answer(ans: dict) -> str:
    text = re.sub(r"\n{3,}", "\n\n", _teams_blocks(ans.get("answer", "")))
    cites = [c.get("title", "") + (f" - {c['section']}" if c.get("section") else "") for c in ans.get("citations") or []]
    if cites:
        text += "\n\n_Sources: " + "; ".join(dict.fromkeys(c for c in cites if c)) + "_"
    if str(ans.get("dataset", "")).startswith("SYNTHETIC"):
        text += f"\n\n_{SYNTHETIC_NOTE}_"
    return text


WELCOME = ("Hi! I'm **WellB**, your HR and IT assistant. Ask me things like *Who is my manager?*, "
           "*How many leaves do I have?* or *Where do I collect my laptop?*")
NOT_LINKED = ("Your Microsoft account isn't linked to an employee record in WellB yet, so I can't answer "
              "personal questions. Please ask your WellB admin to link it.")


def conversation_key(activity: dict) -> str:
    return hashlib.sha256(activity["conversation"]["id"].encode()).hexdigest()[:40]
