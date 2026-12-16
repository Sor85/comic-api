import asyncio
import contextlib
import json
import threading

import pytest
from fastapi.testclient import TestClient

from src.auth import SESSION_COOKIE, AuthManager, AuthSettings, AuthUpdate
from src.errors import ComicApiError
from src.storage import Store
from tests.fakes import DemoPlugin
from tests.test_auth import basic_headers


@pytest.fixture
def app_factory(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "default-data"))
    from main import create_app

    def create():
        store = Store(tmp_path / "store")
        return create_app(store, {"demo": DemoPlugin(store)})

    return create


@pytest.fixture
def client(app_factory):
    with TestClient(app_factory()) as client:
        yield client


def save(client, *, headers=None, **values):
    current = client.get("/api/settings/auth", headers=headers).json()
    body = {"enabled": current["enabled"], "revision": current["revision"]}
    return client.put("/api/settings/auth", json={**body, **values}, headers=headers)


def test_default_status_is_readable_without_password_and_not_persisted(client):
    result = client.get("/api/settings/auth")
    assert result.status_code == 200 and result.headers["cache-control"] == "no-store"
    status = result.json()
    assert status["enabled"] is False
    assert status["password_configured"] is False and status["storage"] == "environment"
    assert set(status) == {"enabled", "password_configured", "revision", "storage"}
    assert client.app.state.store.settings("site_auth") == {}


def test_save_password_while_disabled_uses_salted_verifier_and_no_source_account(client):
    result = save(client, password="a-private-password")
    assert result.status_code == 200 and result.headers["cache-control"] == "no-store"
    assert set(result.json()) == {"success", "settings"} and "set-cookie" not in result.headers
    status = result.json()["settings"]
    assert status["password_configured"] and not status["enabled"] and status["storage"] == "database"
    assert "a-private-password" not in result.text
    assert "password_hash" not in result.text and "password_salt" not in result.text
    record = client.app.state.store.settings("site_auth")
    assert set(record) == {"enabled", "password_salt", "password_hash", "revision"}
    assert "a-private-password" not in json.dumps(record)
    assert len(record["password_hash"]) == 64 and len(record["password_salt"]) == 32
    assert client.app.state.store.account("demo") is None
    assert client.get("/api/library").status_code == 200
    assert save(client, password="a-private-password").status_code == 200
    other = client.app.state.store.settings("site_auth")
    assert record["password_salt"] != other["password_salt"]
    assert record["password_hash"] != other["password_hash"]


def test_enable_rotate_and_disable_are_effective_without_restarting(client, app_factory):
    result = save(client, enabled=True, password="old-secret")
    # The browser that enabled auth keeps a fresh session instead of being locked out.
    assert result.status_code == 200 and SESSION_COOKIE in result.headers["set-cookie"]
    for path in ("/", "/api/settings/auth", "/api/library", "/docs", "/static/app.js"):
        assert client.get(path).status_code == 200, path
    with contextlib.nullcontext(TestClient(client.app)) as other:
        for path in ("/api/settings/auth", "/api/library", "/docs", "/static/app.js"):
            assert other.get(path).status_code == 401
            assert other.get(path, headers=basic_headers("old-secret")).status_code == 200
        assert other.get("/health").status_code == 200
        assert other.post("/api/auth/login", json={"password": "old-secret"}).status_code == 200
        assert other.get("/api/library").status_code == 200
        result = save(client, password="new-secret")
        assert result.status_code == 200
        # A new password ends every other session; the saving browser gets a new one.
        assert other.get("/api/library").status_code == 401
        assert other.get("/api/library", headers=basic_headers("old-secret")).status_code == 401
        assert other.get("/api/library", headers=basic_headers("new-secret")).status_code == 200
    assert client.get("/api/library").status_code == 200
    result = save(client, enabled=False)
    assert result.status_code == 200 and "set-cookie" not in result.headers
    assert result.json()["settings"]["password_configured"] is True
    client.cookies.clear()
    assert client.get("/api/library").status_code == 200
    # Closing authentication preserves the password and permits re-enabling it.
    assert save(client, enabled=True).status_code == 200
    client.cookies.clear()
    assert client.get("/api/library").status_code == 401
    assert client.get("/api/library", headers=basic_headers("new-secret")).status_code == 200


@pytest.mark.parametrize("password", [None, ""])
def test_blank_password_keeps_current_verifier_and_sessions(client, password):
    assert save(client, enabled=True, password="same-secret").status_code == 200
    record = client.app.state.store.settings("site_auth")
    with contextlib.nullcontext(TestClient(client.app)) as other:
        assert other.post("/api/auth/login", json={"password": "same-secret"}).status_code == 200
        assert save(client, password=password).status_code == 200
        assert client.app.state.store.settings("site_auth")["password_hash"] == record["password_hash"]
        assert other.get("/api/library").status_code == 200


def test_saved_configuration_wins_over_environment_and_survives_restart(app_factory, monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setenv("AUTH_PASSWORD", "environment-secret")
    with TestClient(app_factory()) as client:
        headers = basic_headers("environment-secret")
        assert save(client, headers=headers, password="saved-secret").status_code == 200
    with TestClient(app_factory()) as client:
        assert client.get("/api/settings/auth").status_code == 401
        assert client.get("/api/library", headers=headers).status_code == 401
        headers = basic_headers("saved-secret")
        status = client.get("/api/settings/auth", headers=headers).json()
        assert status["enabled"] is True and status["storage"] == "database"
        assert save(client, headers=headers, enabled=False).status_code == 200
    with TestClient(app_factory()) as client:
        status = client.get("/api/settings/auth").json()
        assert status["enabled"] is False and status["password_configured"] is True
        assert client.get("/").status_code == 200


def test_saved_sessions_survive_restart(app_factory):
    with TestClient(app_factory()) as client:
        assert save(client, enabled=True, password="saved-secret").status_code == 200
        token = client.cookies[SESSION_COOKIE]
    with TestClient(app_factory()) as client:
        client.cookies.set(SESSION_COOKIE, token)
        assert client.get("/api/library").status_code == 200


def test_legacy_record_with_username_loads_as_password_only(tmp_path, app_factory):
    with TestClient(app_factory()) as client:
        assert save(client, enabled=True, password="saved-secret").status_code == 200
        store = client.app.state.store
        store.save_settings("site_auth", {**store.settings("site_auth"), "username": "legacy-reader"})
    with TestClient(app_factory()) as client:
        assert client.get("/api/library").status_code == 401
        assert client.get("/api/library", headers=basic_headers("saved-secret", username="")).status_code == 200
        assert "username" not in client.get("/api/settings/auth", headers=basic_headers("saved-secret")).json()


def test_persisted_settings_do_not_depend_on_stale_or_incomplete_environment(app_factory, monkeypatch):
    with TestClient(app_factory()) as client:
        assert save(client, enabled=True, password="saved-secret").status_code == 200
    monkeypatch.setenv("AUTH_ENABLED", "invalid-old-value")
    monkeypatch.setenv("AUTH_PASSWORD", "")
    with TestClient(app_factory()) as client:
        assert client.get("/api/library").status_code == 401
        assert client.get("/api/library", headers=basic_headers("saved-secret")).status_code == 200


def test_whitespace_environment_password_cannot_be_enabled_from_settings(app_factory, monkeypatch):
    monkeypatch.setenv("AUTH_PASSWORD", "   ")
    with TestClient(app_factory()) as client:
        assert client.get("/api/settings/auth").json()["password_configured"] is False
        assert save(client, enabled=True).status_code == 422


def test_persisted_password_verification_and_cache_invalidation(app_factory):
    with TestClient(app_factory()) as client:
        assert save(client, enabled=True, password="old-secret").status_code == 200
    with TestClient(app_factory()) as client:
        assert client.app.state.auth._verified_digest is None
        assert client.get("/api/library", headers=basic_headers("wrong-secret")).status_code == 401
        assert client.app.state.auth._verified_digest is None
        assert client.get("/api/library", headers=basic_headers("old-secret")).status_code == 200
        assert client.app.state.auth._verified_digest is not None
        assert save(client, headers=basic_headers("old-secret"), password="new-secret").status_code == 200
        client.cookies.clear()
        assert client.get("/api/library", headers=basic_headers("old-secret")).status_code == 401
        assert client.get("/api/library", headers=basic_headers("new-secret")).status_code == 200


@pytest.mark.parametrize("values", [
    {"enabled": True}, {"password": "   "}, {"password": "secret\x00value"},
    {"enabled": "true"}, {"enabled": 1}, {"username": "reader"},
    {"password": "x" * 1025}, {"password": 123},
    {"password_hash": "injected"}, {"revision": ""},
])
def test_invalid_updates_do_not_mutate_active_or_stored_settings(client, values):
    before = client.get("/api/settings/auth").json()
    result = client.put("/api/settings/auth", json={"enabled": False, "revision": before["revision"], **values})
    assert result.status_code == 422
    assert client.get("/api/settings/auth").json() == before
    assert client.app.state.store.settings("site_auth") == {}
    assert "secret" not in result.text and "injected" not in result.text


def test_stale_revision_cannot_overwrite_newer_password(client):
    old = client.get("/api/settings/auth").json()
    assert save(client, password="secret").status_code == 200
    record = client.app.state.store.settings("site_auth")
    result = client.put("/api/settings/auth", json={"enabled": True, "password": "other", "revision": old["revision"]})
    assert result.status_code == 409 and result.json()["error"]["code"] == "auth_settings_changed"
    assert client.app.state.store.settings("site_auth") == record
    assert client.get("/api/library").status_code == 200


def test_protected_settings_cannot_be_read_or_changed_without_current_password(client):
    assert save(client, enabled=True, password="secret").status_code == 200
    client.cookies.clear()
    assert client.get("/api/settings/auth").status_code == 401
    assert client.put("/api/settings/auth", json={"enabled": False}).status_code == 401
    assert client.put("/api/settings/auth", headers=basic_headers("wrong"), json={"enabled": False}).status_code == 401
    assert client.app.state.auth.enabled is True


def test_cross_site_setup_is_blocked_even_when_auth_is_disabled(client):
    before = client.get("/api/settings/auth").json()
    result = client.put("/api/settings/auth", headers={"Origin": "https://foreign.invalid"},
                        json={"enabled": True, "password": "secret", "revision": before["revision"]})
    assert result.status_code == 403
    assert client.get("/api/settings/auth").json() == before


def test_failed_storage_write_does_not_publish_new_password(client, monkeypatch):
    manager = client.app.state.auth
    before = manager.status()
    monkeypatch.setattr(manager.store, "save_settings", lambda *args: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError, match="disk full"):
        client.put("/api/settings/auth", json={"enabled": True, "password": "secret", "revision": before["revision"]})
    assert manager.status() == before and manager.enabled is False
    assert client.get("/api/library").status_code == 200


@pytest.mark.parametrize("saved", [{}, None, [], {"enabled": False},
                                   {"enabled": "false", "password_salt": "", "password_hash": "", "revision": "a" * 32},
                                   {"enabled": True, "password_salt": "", "password_hash": "", "revision": "a" * 32}])
def test_corrupt_saved_auth_fails_closed_instead_of_defaulting_to_open(tmp_path, saved):
    store = Store(tmp_path)
    store.save_settings("site_auth", saved)
    with pytest.raises(ValueError, match="已保存的站点鉴权配置无效"):
        AuthManager(store, AuthSettings())


def test_corrupt_session_key_is_replaced(tmp_path):
    store = Store(tmp_path)
    store.save_settings("site_session_key", {"key": "not-hex"})
    AuthManager(store, AuthSettings())
    key = store.settings("site_session_key")["key"]
    assert len(key) == 64 and key != "not-hex"
    AuthManager(store, AuthSettings())
    assert store.settings("site_session_key")["key"] == key


def test_concurrent_password_updates_cannot_overwrite_newer_state(tmp_path, monkeypatch):
    import src.auth as module

    async def scenario():
        manager = AuthManager(Store(tmp_path), AuthSettings())
        before = manager.status()
        started, release = threading.Event(), threading.Event()
        original = module.password_hash

        def delayed(password, salt):
            started.set()
            assert release.wait(5)
            return original(password, salt)

        monkeypatch.setattr(module, "password_hash", delayed)
        first = asyncio.create_task(manager.save(AuthUpdate(enabled=True, password="secret", revision=before["revision"])))
        try:
            assert await asyncio.to_thread(started.wait, 5)
            await manager.save(AuthUpdate(enabled=False, revision=before["revision"]))
        finally:
            release.set()
        with pytest.raises(ComicApiError) as error:
            await first
        assert error.value.code == "auth_settings_changed"
        assert not manager.enabled and manager.status()["password_configured"] is False

    asyncio.run(scenario())
