"""Authentication: only valid Entra delegated tokens for our API and tenant are accepted."""
from .conftest import ANANYA, OTHER_PRIVATE, auth, make_token


def get(client, headers):
    return client.get("/api/v1/me/profile", headers=headers)


def test_no_token_rejected(client):
    assert get(client, {}).status_code == 401


def test_valid_token_accepted_and_identity_from_token(client):
    r = get(client, auth(ANANYA))
    assert r.status_code == 200
    assert r.json()["data"]["name"] == "Ananya Rao"


def test_expired_token(client):
    assert get(client, auth(ANANYA, exp_in=-3600)).status_code == 401


def test_wrong_audience(client):
    assert get(client, auth(ANANYA, aud="api://some-other-app")).status_code == 401


def test_wrong_issuer(client):
    assert get(client, auth(ANANYA, iss="https://evil.example/v2.0")).status_code == 401


def test_foreign_tenant(client):
    other = "99999999-0000-0000-0000-000000000000"
    r = get(client, auth(ANANYA, tid=other, iss=f"https://login.microsoftonline.com/{other}/v2.0"))
    assert r.status_code in (401, 403)


def test_forged_signature(client):
    assert get(client, auth(ANANYA, key=OTHER_PRIVATE)).status_code == 401


def test_alg_none_and_hs256_rejected(client):
    import jwt
    none_tok = jwt.encode({"oid": "x", "tid": "y"}, None, algorithm="none")
    assert get(client, {"Authorization": f"Bearer {none_tok}"}).status_code == 401
    hs = jwt.encode({"oid": "x"}, "secret-secret-secret-secret-secret!", algorithm="HS256", headers={"kid": "test-kid-1"})
    assert get(client, {"Authorization": f"Bearer {hs}"}).status_code == 401


def test_app_only_token_rejected(client):
    assert get(client, auth(ANANYA, scp=None, extra={"idtyp": "app"})).status_code == 403


def test_missing_scope_rejected(client):
    assert get(client, auth(ANANYA, scp="User.Read")).status_code == 403


def test_unknown_user_not_provisioned(client):
    assert get(client, auth("stranger@northwind.example")).status_code == 403


def test_record_bound_to_first_oid(client):
    # Ananya's record is now bound to her oid; a different account claiming her email is refused
    get(client, auth(ANANYA))
    r = get(client, {"Authorization": f"Bearer {make_token(ANANYA, oid='00000000-dead-beef-0000-000000000000')}"})
    assert r.status_code == 403
