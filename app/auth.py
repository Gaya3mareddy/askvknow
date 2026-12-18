"""Microsoft Entra ID token validation and identity resolution.

Every AskVKnow request carries the *user's* delegated access token (issued for this
API's app registration). Identity is taken ONLY from the validated token's
`oid`/`tid` claims - never from request parameters or from what the AI says.
"""
from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field

import httpx
import jwt
from fastapi import Depends, HTTPException, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .config import get_settings
from .db import get_db
from .models import Employee

APP_ROLE_MAP = {"AskVKnow.Admin": "admin", "AskVKnow.SuperAdmin": "admin", "AskVKnow.HR": "hr", "AskVKnow.IT": "it",
                "AskVKnow.BranchAdmin": "branch_admin"}
# Roles come ONLY from the signed Entra token (app roles) and the HR record (manager = has direct reports).
# Anything a user claims in chat ("I'm the admin") is ignored. "admin" is the super administrator.


class KeyProvider:
    """Fetches and caches Entra signing keys (JWKS). Refreshes on unknown `kid`."""

    def __init__(self) -> None:
        self._keys: dict[str, object] = {}
        self._fetched = 0.0
        self._lock = threading.Lock()

    def _jwks_url(self) -> str:
        return f"https://login.microsoftonline.com/{get_settings().tenant_id}/discovery/v2.0/keys"

    def _load(self) -> None:
        s = get_settings()
        if s.dev_auth and s.dev_jwks_path:
            with open(s.dev_jwks_path, encoding="utf-8") as fh:
                data = json.load(fh)
        else:
            data = httpx.get(self._jwks_url(), timeout=10).json()
        self._keys = {k["kid"]: jwt.PyJWK(k).key for k in data.get("keys", []) if "kid" in k}
        self._fetched = time.time()

    def get(self, kid: str):
        with self._lock:
            stale = time.time() - self._fetched > 3600
            if stale or (kid not in self._keys and time.time() - self._fetched > 60):
                self._load()
            return self._keys.get(kid)


key_provider = KeyProvider()


@dataclass
class Principal:
    oid: str
    tid: str
    email: str
    name: str
    token_roles: set[str] = field(default_factory=set)
    scopes: set[str] = field(default_factory=set)
    raw_token: str = ""
    employee: Employee | None = None
    roles: set[str] = field(default_factory=set)
    channel: str = "api"

    def has(self, role: str) -> bool:
        return role in self.roles


class AuthError(HTTPException):
    def __init__(self, detail: str, code: int = 401):
        super().__init__(status_code=code, detail=detail, headers={"WWW-Authenticate": "Bearer"} if code == 401 else None)


def validate_token(token: str) -> dict:
    s = get_settings()
    try:
        header = jwt.get_unverified_header(token)
    except jwt.PyJWTError as exc:
        raise AuthError("Malformed token") from exc
    if header.get("alg") != "RS256":
        raise AuthError("Unsupported token algorithm")
    key = key_provider.get(header.get("kid", ""))
    if key is None:
        raise AuthError("Unknown signing key")
    try:
        claims = jwt.decode(
            token, key=key, algorithms=["RS256"], audience=s.audiences, issuer=s.issuers,
            options={"require": ["exp", "iat", "aud", "iss", "oid", "tid"]}, leeway=60,
        )
    except jwt.ExpiredSignatureError as exc:
        raise AuthError("Token expired") from exc
    except jwt.PyJWTError as exc:
        raise AuthError(f"Invalid token: {exc.__class__.__name__}") from exc

    allowed_tenants = {s.tenant_id, *s.allowed_tenants}
    if claims.get("tid") not in allowed_tenants:
        raise AuthError("Tenant not allowed", 403)
    scopes = set(str(claims.get("scp", "")).split())
    if claims.get("idtyp") == "app" or not scopes:
        raise AuthError("A delegated user token is required", 403)
    if s.required_scope and s.required_scope not in scopes:
        raise AuthError("Missing required scope", 403)
    return claims


def resolve_employee(db: Session, claims: dict) -> Employee | None:
    oid = claims["oid"]
    emp = db.scalar(select(Employee).where(Employee.entra_oid == oid))
    if emp:
        return emp if emp.is_active else None
    email = (claims.get("preferred_username") or claims.get("upn") or claims.get("email") or "").lower()
    if not email:
        return None
    emp = db.scalar(select(Employee).where(func.lower(Employee.email) == email))
    if emp and emp.is_active and not emp.entra_oid:
        emp.entra_oid = oid  # first sign-in binds the HR record to the Entra object id
        db.commit()
        return emp
    return None  # record bound to a different oid -> refuse (possible account confusion)


def _bearer(request: Request) -> str:
    auth = request.headers.get("Authorization", "")
    if not auth.lower().startswith("bearer "):
        raise AuthError("Missing bearer token")
    return auth.split(" ", 1)[1].strip()


def get_principal(request: Request, db: Session = Depends(get_db)) -> Principal:
    token = _bearer(request)
    claims = validate_token(token)
    p = Principal(
        oid=claims["oid"], tid=claims["tid"],
        email=(claims.get("preferred_username") or claims.get("upn") or "").lower(),
        name=claims.get("name", ""), token_roles=set(claims.get("roles", []) or []),
        scopes=set(str(claims.get("scp", "")).split()), raw_token=token,
        channel=request.headers.get("X-AskVKnow-Channel", "api")[:40],
    )
    p.roles = {APP_ROLE_MAP[r] for r in p.token_roles if r in APP_ROLE_MAP}
    if "admin" in p.roles:
        p.roles.add("super_admin")
    p.employee = resolve_employee(db, claims)
    if p.employee is not None:
        p.roles.add("employee")
        has_reports = db.scalar(select(func.count()).select_from(Employee).where(
            Employee.manager_id == p.employee.id, Employee.is_active.is_(True)))
        if has_reports:
            p.roles.add("manager")
    request.state.principal = p
    return p


def require_employee(p: Principal = Depends(get_principal)) -> Principal:
    if p.employee is None:
        raise AuthError("Your account is not linked to an employee record. Contact HR.", 403)
    return p


def require_role(*roles: str):
    def dep(p: Principal = Depends(get_principal)) -> Principal:
        if not p.roles.intersection(roles):
            raise AuthError("Insufficient role", 403)
        return p
    return dep
