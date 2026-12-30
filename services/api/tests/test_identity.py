import pytest
from fastapi import Request
from sqlalchemy import text

from app.config import settings
from app.db import SessionFactory, engine
from app.ratelimit import _client_ip
from app.retention import purge_expired_sessions
from app.routers import auth
from app.security import session_digest
from app.seed import seed_sample_markets


async def signup(client, email, name=""):
    return await client.post(
        "/api/auth/signup",
        json={
            "email": email,
            "displayName": name,
            "password": "secret1",
        },
    )


async def test_conflicts_are_generic_and_blank_names_private(client):
    user = (await signup(client, "private@test.io")).json()["user"]
    assert user["displayName"].startswith("Trader ")
    assert "private" not in user["displayName"]
    named = await signup(client, "other@test.io", "  Ｍaya\u200b   Chen  ")
    assert named.json()["user"]["displayName"] == "Maya Chen"
    duplicate = await signup(client, "PRIVATE@test.io", "Different")
    taken = await signup(client, "third@test.io", "maya chen")
    assert duplicate.status_code == taken.status_code == 409
    assert duplicate.json() == taken.json()


async def test_profile_ids_survive_name_changes_and_collisions(client):
    for name, email in [("Sam-Lee", "one@test.io"), ("Sam Lee", "two@test.io")]:
        user = (await signup(client, email, name)).json()["user"]
        url = f"/api/users/id/{user['id']}"
        assert (await client.get(url)).json()["user"]["displayName"] == name
    assert (await client.get("/api/users/Sam-Lee")).json()["user"]["displayName"] == "Sam-Lee"
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE users SET display_name='Renamed' WHERE id=:u"), {"u": user["id"]}
        )
    assert (await client.get(url)).json()["user"]["displayName"] == "Renamed"


async def test_login_releases_connection_and_rechecks_hash(client, alice, monkeypatch):
    async def change_password(fn, *args):
        assert fn is auth.verify_password
        assert engine.pool.checkedout() == 0
        async with engine.begin() as conn:
            await conn.execute(text("UPDATE users SET password_hash='changed'"))
        return True

    monkeypatch.setattr(auth.asyncio, "to_thread", change_password)
    response = await client.post(
        "/api/auth/login",
        json={
            "email": alice["email"],
            "password": "secret1",
        },
    )
    assert response.status_code == 401


async def test_hashed_sessions_logout_and_expiration(client, alice, bob):
    cookie = settings.session_cookie
    token = client.cookies[cookie]
    async with engine.begin() as conn:
        digest = await conn.scalar(
            text("SELECT token_hash FROM sessions WHERE user_id=:id"), {"id": bob["id"]}
        )
        assert digest == session_digest(token) != token
        await conn.execute(
            text("UPDATE sessions SET expires_at=now() WHERE user_id=:id"), {"id": alice["id"]}
        )
    await purge_expired_sessions()
    async with engine.connect() as conn:
        assert await conn.scalar(text("SELECT count(*) FROM sessions")) == 1
    assert (await client.get("/api/auth/me")).json()["user"]["id"] == bob["id"]
    assert (await client.post("/api/auth/logout")).status_code == 200
    assert cookie not in client.cookies
    assert (await client.get("/api/auth/me", headers={"Cookie": f"{cookie}={token}"})).json() == {
        "user": None,
    }


async def test_house_account_is_reserved_and_seed_fails_closed(client):
    assert (await signup(client, "HOUSE@meridian.demo")).status_code == 409
    async with SessionFactory.begin() as session:
        await session.execute(
            text(
                "INSERT INTO users(email,password_hash,display_name) "
                "VALUES('house@meridian.demo','x','Legacy')"
            )
        )
        with pytest.raises(RuntimeError, match="non-house"):
            await seed_sample_markets(session)
        assert await session.scalar(text("SELECT count(*) FROM markets")) == 0
        assert await session.scalar(text("SELECT display_name FROM users")) == "Legacy"


def test_proxy_trust_requires_local_peer_and_complete_chain(monkeypatch):
    def peer(host, chain):
        return _client_ip(
            Request(
                {"type": "http", "client": (host, 80), "headers": [(b"x-forwarded-for", chain)]}
            )
        )

    monkeypatch.setattr(settings, "trust_proxy_headers", True)
    monkeypatch.setattr(settings, "trusted_proxy_hops", 2)
    assert peer("192.0.2.1", b"192.0.2.2, 192.0.2.3") == "192.0.2.1"
    assert peer("127.0.0.1", b"192.0.2.2") == "127.0.0.1"
    assert peer("127.0.0.1", b"invalid, 192.0.2.3") == "127.0.0.1"
    assert peer("127.0.0.1", b"192.0.2.2, 192.0.2.3") == "192.0.2.2"
