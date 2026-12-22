"""Test harness.

Tokens are real RS256 JWTs with Entra-format claims, signed by a test key that is
installed into the same KeyProvider the production code uses - so the full
validation path (signature, audience, issuer, tenant, expiry, scope) runs.
What this does NOT prove: that your real tenant issues matching tokens. Use the
admin Diagnostics page after deployment for that (see DEPLOY.md section 7).
"""
import os
import tempfile
import time
import uuid

TENANT = "11111111-2222-3333-4444-555555555555"
API_ID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
_db = os.path.join(tempfile.mkdtemp(), "test.db")
os.environ.update({
    "SHOW_SOURCES": "true",
    "ENVIRONMENT": "test", "DATABASE_URL": os.getenv("TEST_DATABASE_URL", f"sqlite:///{_db}"), "ENTRA_TENANT_ID": TENANT,
    "ENTRA_API_CLIENT_ID": API_ID, "SEED_SYNTHETIC_DATA": "true", "RATE_LIMIT_PER_MINUTE": "1000",
    "LLM_PROVIDER": "none", "DIRECTORY_SOURCE": "hr",
    "BOT_APP_ID": "bbbbbbbb-0000-1111-2222-333333333333", "BOT_APP_SECRET": "test-bot-secret",
})

import jwt  # noqa: E402
import pytest  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import rsa  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.auth import key_provider  # noqa: E402
from app.main import app  # noqa: E402

KID = "test-kid-1"
PRIVATE = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_PRIVATE = rsa.generate_private_key(public_exponent=65537, key_size=2048)
key_provider._keys = {KID: PRIVATE.public_key()}
key_provider._fetched = time.time() + 10**6  # never refetch during tests
key_provider._load = lambda: None

OIDS: dict[str, str] = {}


def make_token(email: str, *, roles=(), scp="access_as_user", aud=f"api://{API_ID}", tid=TENANT,
               iss=None, exp_in=3600, key=PRIVATE, kid=KID, oid=None, alg="RS256", extra=None) -> str:
    oid = oid or OIDS.setdefault(email, str(uuid.uuid5(uuid.NAMESPACE_DNS, email)))
    now = int(time.time())
    claims = {"aud": aud, "iss": iss or f"https://login.microsoftonline.com/{tid}/v2.0", "tid": tid, "oid": oid,
              "preferred_username": email, "name": email.split("@")[0].replace(".", " ").title(),
              "iat": now, "nbf": now, "exp": now + exp_in, "ver": "2.0"}
    if scp:
        claims["scp"] = scp
    if roles:
        claims["roles"] = list(roles)
    claims.update(extra or {})
    return jwt.encode(claims, key, algorithm=alg, headers={"kid": kid})


D = "northwind.example"
ANANYA = f"ananya.rao@{D}"        # new joiner, Engineering, reports to Vikram
VIKRAM = f"vikram.iyer@{D}"       # manager of Ananya, Rahul, Priya, Arjun
RAHUL = f"rahul.sharma@{D}"       # Ananya's teammate
SNEHA = f"sneha.kulkarni@{D}"     # a different engineering manager
FARHAN = f"farhan.qureshi@{D}"    # HR business partner (gets AskVKnow.HR role)
SURESH = f"suresh.babu@{D}"       # IT manager (gets AskVKnow.Admin role in tests)
DIVYA = f"divya.joshi@{D}"        # reports to Sneha


@pytest.fixture(scope="session")
def client():
    with TestClient(app) as c:
        yield c


def auth(email, **kw):
    return {"Authorization": f"Bearer {make_token(email, **kw)}"}


@pytest.fixture
def ask(client):
    def _ask(email, q, conv=None, locale=None, **kw):
        r = client.post("/api/v1/ask", json={"question": q, "conversation_id": conv, "locale": locale},
                        headers=auth(email, **kw))
        assert r.status_code == 200, r.text
        return r.json()
    return _ask
