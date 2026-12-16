import asyncio
import base64
import re
import time

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocket, WebSocketDisconnect

from src.auth import SESSION_COOKIE, AuthSettings, safe_next
from src.storage import Store
from tests.fakes import DemoPlugin


PASSWORD = "reader-pass:for-tests"
OTHER = "replacement-pass"


def basic_headers(password=PASSWORD, username="any-user"):
    token = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
    return {"Authorization": f"Basic {token}"}


def bearer_headers(password=PASSWORD):
    return {"Authorization": f"Bearer {password}"}


@pytest.fixture
def app_factory(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "default-data"))
    from main import create_app

    def create():
        store = Store(tmp_path / "store")
        return create_app(store, {"demo": DemoPlugin(store)})

    return create


@pytest.fixture
def auth_client(app_factory, monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setenv("AUTH_PASSWORD", PASSWORD)
    with TestClient(app_factory()) as client:
        yield client


def test_disabled_by_default_and_password_alone_does_not_enable_auth(app_factory, monkeypatch):
    monkeypatch.delenv("AUTH_ENABLED")
    assert AuthSettings.from_env().enabled is False
    monkeypatch.setenv("AUTH_PASSWORD", PASSWORD)
    with TestClient(app_factory()) as client:
        for path in ("/", "/docs", "/openapi.json", "/api/library", "/static/app.js?v=test"):
            result = client.get(path, headers={"Authorization": "invalid"})
            assert result.status_code == 200, path
            assert "www-authenticate" not in result.headers
        assert "immutable" in client.get("/static/app.js?v=test").headers["cache-control"]
        result = client.get("/login?next=/%3Ftab%3Dlibrary", follow_redirects=False)
        assert result.status_code == 303 and result.headers["location"] == "/?tab=library"
        result = client.post("/api/auth/login", json={"password": "anything"})
        assert result.status_code == 200 and "set-cookie" not in result.headers


@pytest.mark.parametrize("value", ["true", "TRUE", " 1 ", "yes", "on"])
def test_enabled_values(value, monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", value)
    monkeypatch.setenv("AUTH_PASSWORD", PASSWORD)
    assert AuthSettings.from_env().enabled is True


@pytest.mark.parametrize("value", ["", "false", " FALSE ", "0", "no", "off"])
def test_disabled_values_need_no_password(value, monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", value)
    assert AuthSettings.from_env().enabled is False


@pytest.mark.parametrize("password", ["", "  ", "pass\x00word", "x" * 1025])
def test_invalid_enabled_config_fails_without_echoing_secrets(password):
    with pytest.raises(ValueError) as error:
        AuthSettings(enabled=True, password=password)
    assert PASSWORD not in str(error.value)


def test_bad_switch_and_missing_password_stop_app_creation(app_factory, monkeypatch):
    import main

    monkeypatch.setattr(main, "AggregatorService", lambda *args: pytest.fail("invalid auth must fail before service creation"))
    monkeypatch.setenv("AUTH_ENABLED", "tru")
    with pytest.raises(ValueError, match="AUTH_ENABLED"):
        main.create_app()
    monkeypatch.setenv("AUTH_ENABLED", "true")
    with pytest.raises(ValueError, match="AUTH_PASSWORD"):
        main.create_app()


def test_settings_repr_contains_no_password():
    assert PASSWORD not in repr(AuthSettings(enabled=True, password=PASSWORD))


PUBLIC = {"/health", "/login", "/api/auth/login", "/api/auth/logout"}


def test_all_registered_routes_and_mounts_require_auth(auth_client):
    for route in auth_client.app.routes:
        if route.path in PUBLIC:
            continue
        path = re.sub(r"\{[^}]+\}", "demo", route.path)
        for method in getattr(route, "methods", {"GET"}):
            result = auth_client.request(method, path, follow_redirects=False)
            assert result.status_code == 401, (method, path, result.text)
            # Never Basic: that would make browsers open their native credential dialog.
            assert result.headers["www-authenticate"] == 'Bearer realm="Comic API"'
            assert result.headers["cache-control"] == "no-store"
            if method != "HEAD":
                assert result.json()["error"]["code"] == "auth_required"
    assert auth_client.app.state.store.tasks() == []
    assert auth_client.app.state.store.books() == []
    assert auth_client.app.state.store.account("demo") is None


def test_only_exact_public_paths_are_exempt(auth_client):
    result = auth_client.get("/health", headers={"Authorization": "invalid"})
    assert result.status_code == 200 and result.json() == {"status": "ok"}
    assert "www-authenticate" not in result.headers
    for path in ("/health/", "/health/anything", "/healthz", "/missing", "/static/app.js?v=test",
                 "/login/", "/loginx", "/api/auth/login/x", "/api/auth/other"):
        assert auth_client.get(path, follow_redirects=False).status_code == 401, path
    assert auth_client.post("/health").status_code == 401
    page = auth_client.get("/login")
    assert page.status_code == 200 and 'type="password"' in page.text and "username" not in page.text
    assert page.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("headers", [{"Sec-Fetch-Mode": "navigate"}, {"Accept": "text/html,application/xhtml+xml"}])
def test_browser_navigation_redirects_to_password_page(auth_client, headers):
    result = auth_client.get("/?tab=library&q=a%20b", headers=headers, follow_redirects=False)
    assert result.status_code == 303
    assert result.headers["location"] == "/login?next=%2F%3Ftab%3Dlibrary%26q%3Da%2520b"
    assert result.headers["cache-control"] == "no-store"
    assert "www-authenticate" not in result.headers
    # Subresources, fetches and writes get JSON, not a redirect to an HTML page.
    assert auth_client.get("/api/library", headers={"Sec-Fetch-Mode": "cors"}, follow_redirects=False).status_code == 401
    assert auth_client.post("/api/library", headers=headers, follow_redirects=False).status_code == 401


def test_password_login_sets_session_cookie_and_logout_clears_it(auth_client):
    result = auth_client.post("/api/auth/login", json={"password": PASSWORD})
    assert result.status_code == 200 and result.headers["cache-control"] == "no-store"
    cookie = result.headers["set-cookie"]
    assert cookie.startswith(f"{SESSION_COOKIE}=") and "HttpOnly" in cookie and "SameSite=lax" in cookie
    assert "Max-Age=2592000" in cookie and "Path=/" in cookie and "Secure" not in cookie
    assert PASSWORD not in cookie
    for path in ("/", "/api/library", "/static/app.js?v=test", "/api/settings/auth"):
        assert auth_client.get(path).status_code == 200, path
    login = auth_client.get("/login?next=/%3Ftab%3Ddownloads", follow_redirects=False)
    assert login.status_code == 303 and login.headers["location"] == "/?tab=downloads"
    result = auth_client.post("/api/auth/logout")
    assert result.status_code == 200 and SESSION_COOKIE in result.headers["set-cookie"]
    assert auth_client.get("/api/library").status_code == 401


def test_https_proxy_marks_session_cookie_secure(auth_client):
    result = auth_client.post("/api/auth/login", json={"password": PASSWORD}, headers={"X-Forwarded-Proto": "https"})
    assert "Secure" in result.headers["set-cookie"]


@pytest.mark.parametrize("body", [{"password": "wrong"}, {"password": ""}, {"password": PASSWORD + " "},
                                  {"password": None}, {"password": 1}, {}, {"password": PASSWORD, "username": "x"}])
def test_wrong_or_malformed_login_sets_no_cookie(auth_client, body):
    result = auth_client.post("/api/auth/login", json=body)
    assert result.status_code in {401, 422}
    assert "set-cookie" not in result.headers and PASSWORD not in result.text
    if result.status_code == 401:
        assert result.json()["error"]["code"] == "invalid_password"
    assert auth_client.get("/api/library").status_code == 401


def test_failed_logins_are_delayed_and_serialized(auth_client, monkeypatch):
    import src.auth as module

    monkeypatch.setattr(module, "LOGIN_FAILURE_DELAY", 0.2)
    started = time.monotonic()
    assert auth_client.post("/api/auth/login", json={"password": "wrong"}).status_code == 401
    assert time.monotonic() - started >= 0.2

    async def two_failures():
        manager = auth_client.app.state.auth
        manager._login_lock = asyncio.Lock()
        begin = time.monotonic()
        assert await asyncio.gather(manager.login("a"), manager.login("b")) == [False, False]
        return time.monotonic() - begin

    assert asyncio.run(two_failures()) >= 0.4


@pytest.mark.parametrize("token", ["", "abc", "1.abc", "99999999999.deadbeef", "x" * 200, "4102444800."])
def test_forged_session_cookies_are_rejected(auth_client, token):
    auth_client.cookies.set(SESSION_COOKIE, token)
    assert auth_client.get("/api/library").status_code == 401


def test_expired_session_is_rejected(auth_client):
    manager = auth_client.app.state.auth
    auth_client.cookies.set(SESSION_COOKIE, f"1000.{manager._signature(1000, manager._state.password_hash)}")
    assert auth_client.get("/api/library").status_code == 401


def test_duplicate_session_cookies_are_rejected(auth_client):
    token = auth_client.app.state.auth.issue_session()
    header = {"Cookie": f"{SESSION_COOKIE}={token}; {SESSION_COOKIE}={token}"}
    assert auth_client.get("/api/library", headers=header).status_code == 401
    assert auth_client.get("/api/library", headers={"Cookie": f"other=1; {SESSION_COOKIE}={token}"}).status_code == 200


def test_explicit_wrong_authorization_is_not_rescued_by_cookie(auth_client):
    auth_client.post("/api/auth/login", json={"password": PASSWORD})
    assert auth_client.get("/api/library", headers=bearer_headers("wrong")).status_code == 401


@pytest.mark.parametrize("value,expected", [
    ("/?tab=library", "/?tab=library"), ("", "/"), ("https://evil.example/", "/"), ("//evil.example", "/"),
    ("/\\evil.example", "/"), ("javascript:alert(1)", "/"), ("/a\nb", "/"), ("relative", "/"),
])
def test_post_login_destination_stays_on_site(value, expected):
    assert safe_next(value) == expected
    assert safe_next("", "/comic") == "/comic/"


@pytest.mark.parametrize("authorization", ["", "Basic", "Basic !!!", "Basic YQ==", "Basic Og==",
                                         "Basic /w==", "Basic YTpi!", "Bearer", "Bearer token", "Digest token"])
def test_malformed_auth_is_rejected_without_server_errors(auth_client, authorization):
    result = auth_client.get("/api/library", headers={"Authorization": authorization})
    assert result.status_code == 401
    assert result.json() == {"error": {"code": "auth_required", "message": "站点认证失败"}}


@pytest.mark.parametrize("password", ["wrong", "", PASSWORD.upper(), PASSWORD + " "])
def test_incorrect_passwords_are_rejected(auth_client, password):
    # HTTP trims trailing header whitespace, so Bearer cannot carry it; Basic can.
    for headers in (basic_headers(password), *([bearer_headers(password)] if password == password.strip() else [])):
        result = auth_client.get("/api/library", headers=headers)
        assert result.status_code == 401
        assert PASSWORD not in result.text


def test_duplicate_authorization_headers_are_rejected(auth_client):
    header = basic_headers()["Authorization"]
    result = auth_client.get("/api/library", headers=[("Authorization", header), ("Authorization", header)])
    assert result.status_code == 401


def test_password_in_query_or_unrelated_cookies_does_not_authenticate(auth_client):
    auth_client.cookies.set("Authorization", basic_headers()["Authorization"])
    auth_client.cookies.set("password", PASSWORD)
    assert auth_client.get("/api/library", params={"password": PASSWORD}).status_code == 401


@pytest.mark.parametrize("headers", [basic_headers(), basic_headers(username=""), basic_headers(username="任意"),
                                     bearer_headers(), {"Authorization": f"bEaReR {PASSWORD}"}])
def test_api_clients_authenticate_with_password_only(auth_client, headers):
    for path in ("/", "/docs", "/redoc", "/openapi.json", "/static/app.js?v=test", "/api/library", "/api/sources"):
        result = auth_client.get(path, headers=headers)
        assert result.status_code == 200, path
        assert result.headers["cache-control"] == "no-store"
        assert "www-authenticate" not in result.headers and "set-cookie" not in result.headers
        assert PASSWORD not in result.text
    assert auth_client.put("/api/library/demo/book", json={"category": "测试"}, headers=headers).status_code == 200
    # Header auth is request-scoped, not an implicit server session.
    assert auth_client.get("/api/library").status_code == 401


def test_source_login_errors_are_not_site_auth_challenges(auth_client):
    result = auth_client.get("/api/search?keyword=fail&source=demo", headers=basic_headers())
    assert result.status_code == 401 and result.json()["error"]["code"] == "login_required"
    assert "www-authenticate" not in result.headers


def test_utf8_passwords_with_colons_and_spaces_are_supported(app_factory, monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setenv("AUTH_PASSWORD", " 密码:测试 ")
    with TestClient(app_factory()) as client:
        assert client.get("/api/library", headers=basic_headers(" 密码:测试 ")).status_code == 200
        assert client.get("/api/library", headers=basic_headers("密码:测试")).status_code == 401
        assert client.post("/api/auth/login", json={"password": " 密码:测试 "}).status_code == 200


def test_images_and_pdf_downloads_require_credentials(auth_client):
    headers = basic_headers()
    path = "/api/image/proxy?source=demo&url=https://demo.invalid/1.png"
    assert auth_client.get(path).status_code == 401
    image = auth_client.get(path, headers=headers)
    assert image.status_code == 200 and image.headers["content-type"] == "image/png"
    assert image.headers["cache-control"] == "no-store"
    result = auth_client.post("/api/downloads", headers=headers,
                              json={"source": "demo", "comic_id": "book", "chapter_id": "1"})
    assert result.status_code == 202
    task = result.json()
    for _ in range(100):
        current = auth_client.app.state.store.task(task["id"])
        if current["status"] in {"completed", "failed"}:
            break
        time.sleep(.05)
    assert current["status"] == "completed", current
    path = f'/api/downloads/{task["id"]}/file'
    assert auth_client.get(path).status_code == 401
    pdf = auth_client.get(path, headers=headers)
    assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF")
    assert pdf.headers["cache-control"] == "no-store"
    assert auth_client.get("/api/download/demo/book/1").status_code == 401


@pytest.mark.parametrize("foreign_headers", [
    {"Origin": "https://foreign.invalid"},
    {"Origin": "null"},
    {"Origin": "http://[invalid"},
    {"Origin": "http://testserver:1234"},
    {"Referer": "https://foreign.invalid/page"},
    {"Sec-Fetch-Site": "cross-site"},
    {"Sec-Fetch-Site": "same-site", "Origin": "http://testserver"},
])
def test_browser_cross_site_writes_and_legacy_get_download_are_blocked(auth_client, foreign_headers):
    headers = {**basic_headers(), **foreign_headers}
    for method, path in (("PUT", "/api/library/demo/book"), ("POST", "/api/jm/sync/cancel"),
                         ("GET", "/api/download/demo/book/1"), ("POST", "/api/auth/login")):
        result = auth_client.request(method, path, json={"password": PASSWORD}, headers=headers)
        assert result.status_code == 403
        assert result.json()["error"]["code"] == "cross_site_request"
        assert "www-authenticate" not in result.headers and "set-cookie" not in result.headers
        assert result.headers["cache-control"] == "no-store"
    assert auth_client.app.state.store.tasks() == []
    assert auth_client.app.state.store.books() == []
    assert auth_client.get("/", headers=headers).status_code == 200


@pytest.mark.parametrize("origin_headers", [
    {}, {"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"},
    {"Origin": "https://testserver"}, {"Referer": "http://testserver/?tab=library"},
])
def test_same_origin_browser_and_non_browser_clients_can_write(auth_client, origin_headers):
    result = auth_client.put("/api/library/demo/book", json={}, headers={**basic_headers(), **origin_headers})
    assert result.status_code == 200


def test_proxy_root_path_keeps_only_public_paths_open(app_factory, monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setenv("AUTH_PASSWORD", PASSWORD)
    with TestClient(app_factory(), root_path="/comic") as client:
        assert client.get("/comic/health").status_code == 200
        assert client.get("/comic/health/other").status_code == 401
        assert client.get("/comic/api/library").status_code == 401
        assert client.get("/comic/api/library", headers=basic_headers()).status_code == 200
        result = client.get("/comic/?tab=library", headers={"Sec-Fetch-Mode": "navigate"}, follow_redirects=False)
        assert result.headers["location"] == "/comic/login?next=%2Fcomic%2F%3Ftab%3Dlibrary"
        login = client.post("/comic/api/auth/login", json={"password": PASSWORD})
        assert "Path=/comic" in login.headers["set-cookie"]
        result = client.get("/comic/api/download/demo/book/1",
                            headers={**basic_headers(), "Sec-Fetch-Site": "cross-site"})
        assert result.status_code == 403


def test_password_changes_take_effect_on_new_app(app_factory, monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setenv("AUTH_PASSWORD", PASSWORD)
    with TestClient(app_factory()) as client:
        monkeypatch.setenv("AUTH_PASSWORD", OTHER)
        assert client.get("/api/library", headers=basic_headers()).status_code == 200
    with TestClient(app_factory()) as client:
        assert client.get("/api/library", headers=basic_headers()).status_code == 401
        assert client.get("/api/library", headers=basic_headers(OTHER)).status_code == 200


def test_env_sessions_survive_restart_until_password_changes(app_factory, monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setenv("AUTH_PASSWORD", PASSWORD)
    with TestClient(app_factory()) as client:
        token = client.post("/api/auth/login", json={"password": PASSWORD}).cookies[SESSION_COOKIE]
    with TestClient(app_factory()) as client:
        client.cookies.set(SESSION_COOKIE, token)
        assert client.get("/api/library").status_code == 200
    monkeypatch.setenv("AUTH_PASSWORD", OTHER)
    with TestClient(app_factory()) as client:
        client.cookies.set(SESSION_COOKIE, token)
        assert client.get("/api/library").status_code == 401


def test_websockets_cannot_bypass_auth(auth_client):
    @auth_client.app.websocket("/events")
    async def events(websocket: WebSocket):
        await websocket.accept()
        await websocket.send_text("ready")
        await websocket.close()

    with pytest.raises(WebSocketDisconnect) as error:
        with auth_client.websocket_connect("/events"):
            pass
    assert error.value.code == 1008
    with pytest.raises(WebSocketDisconnect) as error:
        with auth_client.websocket_connect("/events", headers={**basic_headers(), "Origin": "https://foreign.invalid"}):
            pass
    assert error.value.code == 1008
    with auth_client.websocket_connect("/events", headers=basic_headers()) as websocket:
        assert websocket.receive_text() == "ready"
    token = auth_client.app.state.auth.issue_session()
    with auth_client.websocket_connect("/events", headers={"Cookie": f"{SESSION_COOKIE}={token}"}) as websocket:
        assert websocket.receive_text() == "ready"
