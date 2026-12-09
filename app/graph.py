"""Microsoft Graph integration (directory data: manager, teammates, job title,
department, office) using the On-Behalf-Of flow, so Graph enforces the signed-in
user's own permissions.

Enabled with DIRECTORY_SOURCE=graph. Requires on the API app registration:
  delegated Microsoft Graph permissions User.Read and User.ReadBasic.All (admin
  consent granted) and a client secret (ENTRA_API_CLIENT_SECRET).
If any Graph call fails, callers fall back to the HR data service and say so.
"""
from __future__ import annotations

import logging

import httpx
import msal

from .config import get_settings

log = logging.getLogger("askvknow.graph")
GRAPH = "https://graph.microsoft.com/v1.0"
SCOPES = ["https://graph.microsoft.com/User.Read", "https://graph.microsoft.com/User.ReadBasic.All"]
SELECT = "id,displayName,jobTitle,department,mail,userPrincipalName,officeLocation,businessPhones"

_app: msal.ConfidentialClientApplication | None = None


class GraphUnavailable(Exception):
    pass


def enabled() -> bool:
    s = get_settings()
    return s.directory_source == "graph" and bool(s.api_client_secret and s.tenant_id)


def _client() -> msal.ConfidentialClientApplication:
    global _app
    if _app is None:
        s = get_settings()
        _app = msal.ConfidentialClientApplication(
            s.api_client_id, client_credential=s.api_client_secret,
            authority=f"https://login.microsoftonline.com/{s.tenant_id}")
    return _app


def obo_token(user_token: str) -> str:
    result = _client().acquire_token_on_behalf_of(user_assertion=user_token, scopes=SCOPES)
    if "access_token" not in result:
        raise GraphUnavailable(f"OBO failed: {result.get('error')}: {result.get('error_description', '')[:200]}")
    return result["access_token"]


def _get(token: str, path: str) -> dict:
    r = httpx.get(f"{GRAPH}{path}", headers={"Authorization": f"Bearer {token}"}, timeout=10)
    if r.status_code == 404:
        return {}
    if r.status_code >= 400:
        raise GraphUnavailable(f"Graph {path} -> {r.status_code}: {r.text[:200]}")
    return r.json()


def _card(u: dict) -> dict:
    return {"name": u.get("displayName"), "designation": u.get("jobTitle"), "department": u.get("department"),
            "email": u.get("mail") or u.get("userPrincipalName"), "office": u.get("officeLocation"),
            "work_phone": (u.get("businessPhones") or [""])[0]}


def me_bundle(user_token: str) -> dict:
    """Profile, manager and teammates (manager's other direct reports) from Entra."""
    tok = obo_token(user_token)
    me = _get(tok, f"/me?$select={SELECT}")
    mgr = _get(tok, f"/me/manager?$select={SELECT}")
    peers = []
    if mgr.get("id"):
        data = _get(tok, f"/users/{mgr['id']}/directReports?$select={SELECT}")
        peers = [_card(u) for u in data.get("value", []) if u.get("id") != me.get("id")]
    reports = _get(tok, f"/me/directReports?$select={SELECT}").get("value", [])
    return {"profile": _card(me), "manager": _card(mgr) if mgr else None, "teammates": peers,
            "direct_reports": [_card(u) for u in reports], "source": "Microsoft Entra ID (Graph)"}


def diagnose(user_token: str) -> dict:
    """Used by the admin diagnostics page to prove the integration really works."""
    s = get_settings()
    out = {"directory_source": s.directory_source, "client_secret_set": bool(s.api_client_secret)}
    try:
        tok = obo_token(user_token)
        out["obo"] = "ok"
        me = _get(tok, "/me?$select=displayName,userPrincipalName")
        out["graph_me"] = me.get("userPrincipalName", "?")
        mgr = _get(tok, "/me/manager?$select=displayName")
        out["graph_manager"] = mgr.get("displayName", "(no manager set in Entra)")
    except Exception as exc:  # noqa: BLE001 - report any failure to the admin
        out["error"] = str(exc)[:400]
    return out
