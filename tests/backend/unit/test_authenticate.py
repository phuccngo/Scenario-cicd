from datetime import timedelta
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from jose import jwt


@pytest.fixture
def auth(load_app_module):
    return load_app_module("authenticate")


@pytest.fixture
def account(auth, session, fake_db):
    user = fake_db.Account(username="an", password_hash=auth.hash_password("s3cret"),
                           role="manager", is_active=True)
    session.add(user)
    session.commit()
    return user


# --- passwords -------------------------------------------------------------
def test_hash_is_salted_and_verifiable(auth):
    first, second = auth.hash_password("s3cret"), auth.hash_password("s3cret")
    assert first != second
    assert "s3cret" not in first
    assert auth.verify_password("s3cret", first)
    assert not auth.verify_password("S3cret", first)


def test_authenticate_user(auth, session, account):
    assert auth.authenticate_user(session, "an", "s3cret") is account


@pytest.mark.parametrize(("username", "password"), [("an", "wrong"), ("an", ""), ("nobody", "s3cret")])
def test_authenticate_rejects_bad_credentials(auth, session, account, username, password):
    assert auth.authenticate_user(session, username, password) is None


def test_authenticate_rejects_inactive_account(auth, session, account):
    account.is_active = False
    session.commit()
    assert auth.authenticate_user(session, "an", "s3cret") is None


# --- tokens ----------------------------------------------------------------
CLAIMS = {"sub": "an", "role": "manager"}


def test_token_round_trip(auth, session, account):
    claims = dict(CLAIMS)
    token = auth.create_access_token(claims)
    assert claims == CLAIMS  # input is not mutated
    assert auth.get_current_user(token, session) is account


@pytest.mark.parametrize(("delta", "minutes"), [(None, 30), (timedelta(minutes=5), 5)])
def test_token_lifetime(auth, delta, minutes):
    import time
    payload = jwt.get_unverified_claims(auth.create_access_token(CLAIMS, delta))
    assert payload["exp"] - time.time() == pytest.approx(minutes * 60, abs=10)


def rejected(auth, token, session):
    with pytest.raises(HTTPException) as error:
        auth.get_current_user(token, session)
    assert error.value.status_code == 401


def test_expired_token(auth, session, account):
    rejected(auth, auth.create_access_token(CLAIMS, timedelta(seconds=-1)), session)


def test_token_signed_with_other_key(auth, session, account):
    rejected(auth, jwt.encode(CLAIMS, "other-key", algorithm="HS256"), session)


def test_token_with_other_algorithm(auth, session, account):
    rejected(auth, jwt.encode(CLAIMS, auth.SECRET_KEY, algorithm="HS512"), session)


@pytest.mark.parametrize("token", ["", "garbage", "a.b.c"])
def test_malformed_token(auth, session, account, token):
    rejected(auth, token, session)


@pytest.mark.parametrize("claims", [{"sub": "an"}, {"role": "manager"}, {}])
def test_token_with_missing_claims(auth, session, account, claims):
    rejected(auth, auth.create_access_token(claims), session)


def test_token_of_deleted_user(auth, session, account):
    token = auth.create_access_token(CLAIMS)
    session.delete(account)
    session.commit()
    rejected(auth, token, session)


@pytest.mark.xfail(strict=True, reason="APP BUG: a deactivated account can keep using its token; "
                                       "only login checks is_active")
def test_token_of_deactivated_user(auth, session, account):
    token = auth.create_access_token(CLAIMS)
    account.is_active = False
    session.commit()
    rejected(auth, token, session)


# --- roles -----------------------------------------------------------------
def test_require_roles(auth):
    check = auth.require_roles(["manager"])
    manager = SimpleNamespace(role="manager")
    assert check(manager) is manager
    with pytest.raises(HTTPException) as error:
        check(SimpleNamespace(role="branch_staff"))
    assert error.value.status_code == 403
