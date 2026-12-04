import hashlib

import pytest
from fastapi import HTTPException


@pytest.fixture
def api(load_app_module, monkeypatch):
    # The fake request body is not a pydantic model, so skip route registration.
    def passthrough(self, *args, **kwargs):
        return lambda function: function
    monkeypatch.setattr("fastapi.APIRouter.post", passthrough)
    return load_app_module("api_key_management")


@pytest.fixture
def add_key(fake_db, session):
    def add(raw="raw-key", scopes=("admin",), **fields):
        key = fake_db.ApiKey(name="k", key_hash=hashlib.sha256(raw.encode()).hexdigest(),
                             scopes=list(scopes), **fields)
        session.add(key)
        session.commit()
        return key
    return add


def test_generate_api_key(api):
    raw, hashed = api.generate_api_key()
    assert hashed == hashlib.sha256(raw.encode()).hexdigest()
    assert len(raw) >= 32
    assert raw != api.generate_api_key()[0]


def test_verify_returns_key(api, session, add_key):
    key = add_key(scopes=["read", "admin"])
    assert api.verify_api_key("admin")("raw-key", session) is key


@pytest.mark.parametrize(("raw", "fields", "status"), [
    (None, {}, 401),
    ("", {}, 401),
    ("wrong", {}, 401),
    ("raw-key", {"is_active": False}, 401),
    ("raw-key", {"scopes": ["read"]}, 403),
    ("raw-key", {"scopes": []}, 403),
    ("raw-key", {"scopes": ["administrator"]}, 403),
])
def test_verify_rejects(api, session, add_key, raw, fields, status):
    add_key(**fields)
    with pytest.raises(HTTPException) as error:
        api.verify_api_key("admin")(raw, session)
    assert error.value.status_code == status


def test_stored_hash_is_not_accepted_as_key(api, session, add_key):
    key = add_key()
    with pytest.raises(HTTPException):
        api.verify_api_key("admin")(key.key_hash, session)


def test_create_stores_only_the_hash(api, session, fake_db):
    request = fake_db.ApiKeyCreateRequest(name="n8n", scopes=["read"])
    response = api.create_api_key(request, session)
    [key] = session.query(fake_db.ApiKey).all()
    assert response == {"api_key": response["api_key"], "scopes": ["read"]}
    assert (key.name, key.scopes) == ("n8n", ["read"])
    assert key.key_hash == hashlib.sha256(response["api_key"].encode()).hexdigest()


def test_list_never_exposes_hash(api, session, add_key):
    key = add_key()
    [item] = api.list_api_keys(session)
    assert set(item) == {"id", "name", "scopes", "is_active", "created_at", "revoked_at"}
    assert item["id"] == key.id


def test_revoked_key_stops_working(api, session, add_key):
    key = add_key()
    assert api.revoke_key(key.id, session) == {"success": True}
    assert key.is_active is False
    assert key.revoked_at is not None
    with pytest.raises(HTTPException):
        api.verify_api_key("admin")("raw-key", session)


def test_revoke_leaves_other_keys_alone(api, session, add_key):
    first, other = add_key("one"), add_key("two")
    api.revoke_key(first.id, session)
    assert other.is_active is True


@pytest.mark.xfail(strict=True, raises=AttributeError,
                   reason="APP BUG: revoking an unknown id crashes (HTTP 500) instead of 404")
def test_revoke_unknown_key(api, session):
    with pytest.raises(HTTPException) as error:
        api.revoke_key(999, session)
    assert error.value.status_code == 404
