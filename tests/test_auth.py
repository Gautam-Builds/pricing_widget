from __future__ import annotations

from tests.conftest import ApiEnv


def test_health_is_public(api_env: ApiEnv) -> None:
    resp = api_env.client.get("/api/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["revision"] == 8  # Seeded: 2 categories + 6 items


def test_login_and_me_for_admin_and_viewer(api_env: ApiEnv) -> None:
    admin_tokens = api_env.login_tokens("admin", device_label="Admin Laptop")
    assert admin_tokens["user"]["role"] == "admin"
    assert admin_tokens["expires_in"] == 1200

    me = api_env.client.get(
        "/api/auth/me",
        headers={"Authorization": f"Bearer {admin_tokens['access_token']}"},
    )
    assert me.status_code == 200
    assert me.json()["username"] == "admin"

    viewer_tokens = api_env.login_tokens("viewer1", device_label="Sales PC 1")
    assert viewer_tokens["user"]["role"] == "viewer"


def test_login_rejects_wrong_password_and_unknown_user(api_env: ApiEnv) -> None:
    bad_pw = api_env.client.post(
        "/api/auth/login",
        json={"username": "admin", "password": "wrong-password"},
    )
    assert bad_pw.status_code == 401
    assert bad_pw.json()["detail"]["code"] == "invalid_credentials"

    bad_user = api_env.client.post(
        "/api/auth/login",
        json={"username": "nobody", "password": "wrong-password"},
    )
    assert bad_user.status_code == 401
    assert bad_user.json()["detail"]["code"] == "invalid_credentials"


def test_refresh_rotates_token_and_rejects_reused_old_token(api_env: ApiEnv) -> None:
    first = api_env.login_tokens("viewer2")
    old_refresh = first["refresh_token"]

    rotated_resp = api_env.client.post("/api/auth/refresh", json={"refresh_token": old_refresh})
    assert rotated_resp.status_code == 200
    rotated = rotated_resp.json()
    assert rotated["refresh_token"] != old_refresh

    reused = api_env.client.post("/api/auth/refresh", json={"refresh_token": old_refresh})
    assert reused.status_code == 401

    next_resp = api_env.client.post(
        "/api/auth/refresh",
        json={"refresh_token": rotated["refresh_token"]},
    )
    assert next_resp.status_code == 200


def test_logout_revokes_access_and_refresh_tokens(api_env: ApiEnv) -> None:
    tokens = api_env.login_tokens("viewer3")
    headers = {"Authorization": f"Bearer {tokens['access_token']}"}

    out = api_env.client.post("/api/auth/logout", headers=headers)
    assert out.status_code == 204

    assert api_env.client.get("/api/auth/me", headers=headers).status_code == 401
    assert (
        api_env.client.post(
            "/api/auth/refresh",
            json={"refresh_token": tokens["refresh_token"]},
        ).status_code
        == 401
    )


def test_admin_can_revoke_specific_viewer_session(api_env: ApiEnv) -> None:
    admin_hdr = api_env.auth_header("admin")
    v1_tokens = api_env.login_tokens("viewer1", device_label="Old Sales PC")
    v1_hdr = {"Authorization": f"Bearer {v1_tokens['access_token']}"}

    sessions = api_env.client.get("/api/admin/sessions", headers=admin_hdr).json()
    target = next(s for s in sessions if s["username"] == "viewer1")

    rev = api_env.client.post(f"/api/admin/sessions/{target['id']}/revoke", headers=admin_hdr)
    assert rev.status_code == 200
    assert rev.json()["revoked_at"] is not None

    assert api_env.client.get("/api/catalog", headers=v1_hdr).status_code == 401


def test_login_rate_limiter_blocks_after_five_failures_and_resets(api_env: ApiEnv) -> None:
    for _ in range(5):
        resp = api_env.client.post(
            "/api/auth/login",
            json={"username": "admin", "password": "bad"},
        )
        assert resp.status_code == 401

    blocked = api_env.client.post(
        "/api/auth/login",
        json={"username": "admin", "password": api_env.credentials["admin"]},
    )
    assert blocked.status_code == 429
    assert "retry-after" in {k.lower() for k in blocked.headers}

    api_env.clock.advance(301)
    recovered = api_env.client.post(
        "/api/auth/login",
        json={"username": "admin", "password": api_env.credentials["admin"]},
    )
    assert recovered.status_code == 200
