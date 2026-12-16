import asyncio
import base64
import binascii
import hashlib
import hmac
import os
import secrets
import time
from dataclasses import asdict, dataclass, field
from urllib.parse import quote, urlsplit

from pydantic import BaseModel, Field
from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import JSONResponse, RedirectResponse

from src.errors import ComicApiError

SESSION_COOKIE = "comic_session"
SESSION_MAX_AGE = 30 * 24 * 3600
# Failed logins wait before answering; logins are serialized, so this caps guessing speed.
LOGIN_FAILURE_DELAY = 1.0
PUBLIC_PATHS = {"/health", "/login", "/api/auth/login", "/api/auth/logout"}


def validate_password(password):
    if any(ord(char) < 32 or ord(char) == 127 for char in password):
        raise ValueError("站点密码不能包含控制字符")
    if len(password) > 1024:
        raise ValueError("站点密码最多 1024 字符")


@dataclass(frozen=True)
class AuthSettings:
    enabled: bool = False
    password: str = field(default="", repr=False)

    def __post_init__(self):
        if not self.enabled:
            return
        if not self.password.strip():
            raise ValueError("启用站点鉴权时必须配置非空的 AUTH_PASSWORD")
        validate_password(self.password)

    @classmethod
    def from_env(cls):
        enabled = os.getenv("AUTH_ENABLED", "false").strip().lower()
        if enabled not in {"", "0", "false", "no", "off", "1", "true", "yes", "on"}:
            raise ValueError("AUTH_ENABLED 必须为 true 或 false（也支持 1/0、yes/no、on/off）")
        return cls(enabled=enabled in {"1", "true", "yes", "on"}, password=os.getenv("AUTH_PASSWORD", ""))


class AuthUpdate(BaseModel):
    model_config = {"extra": "forbid"}

    enabled: bool = Field(strict=True)
    password: str | None = Field(default=None, strict=True, max_length=1024, repr=False)
    revision: str = Field(strict=True, min_length=1, max_length=64)


class LoginInput(BaseModel):
    model_config = {"extra": "forbid"}

    password: str = Field(strict=True, max_length=1024, repr=False)


def password_hash(password: bytes, salt: str) -> str:
    return hashlib.scrypt(password, salt=bytes.fromhex(salt), n=16384, r=8, p=1, dklen=32).hex()


def is_hex(value, length):
    return len(value) == length and all(char in "0123456789abcdef" for char in value)


@dataclass(frozen=True)
class AuthRecord:
    enabled: bool
    password_salt: str = field(repr=False)
    password_hash: str = field(repr=False)
    revision: str

    def __post_init__(self):
        if type(self.enabled) is not bool or any(not isinstance(value, str) for value in (
                self.password_salt, self.password_hash, self.revision)):
            raise ValueError("站点鉴权配置格式无效")
        for value, length in ((self.revision, 32), (self.password_salt, 32), (self.password_hash, 64)):
            if value and not is_hex(value, length):
                raise ValueError("站点鉴权配置格式无效")
        if not self.revision or bool(self.password_hash) != bool(self.password_salt):
            raise ValueError("站点鉴权配置不完整")
        if self.enabled and not self.password_hash:
            raise ValueError("启用站点鉴权时必须配置密码")


class AuthManager:
    """One live configuration; only salted scrypt verifiers are persisted.

    Browser sessions are stateless signed cookies bound to the current password
    verifier, so setting a new password ends every existing session.
    """

    def __init__(self, store, defaults: AuthSettings | None = None):
        self.store = store
        self._verify_lock = asyncio.Lock()
        self._login_lock = asyncio.Lock()
        self._verified_digest = None
        self._session_key = self._load_session_key()
        missing = object()
        saved = store.settings("site_auth", default=missing)
        self._persisted = saved is not missing
        if self._persisted:
            try:
                if isinstance(saved, dict):
                    # Records saved before single-password auth carried a username.
                    saved = {key: value for key, value in saved.items() if key != "username"}
                self._state = AuthRecord(**saved)
            except (TypeError, ValueError) as exc:
                raise ValueError("已保存的站点鉴权配置无效，服务已停止启动") from exc
        else:
            defaults = defaults or AuthSettings.from_env()
            password = defaults.password if defaults.password.strip() else ""
            validate_password(password)
            # A salt derived from the session key keeps environment-only sessions
            # valid across restarts while the configured password is unchanged.
            salt = hmac.new(self._session_key, b"environment-salt", hashlib.sha256).hexdigest()[:32] if password else ""
            verifier = password_hash(password.encode("utf-8"), salt) if salt else ""
            self._state = AuthRecord(defaults.enabled, salt, verifier, secrets.token_hex(16))
            if password:
                self._verified_digest = hashlib.sha256(password.encode("utf-8")).digest()

    def _load_session_key(self):
        saved = self.store.settings("site_session_key")
        key = saved.get("key") if isinstance(saved, dict) else None
        if isinstance(key, str) and is_hex(key, 64):
            return bytes.fromhex(key)
        key = secrets.token_hex(32)
        self.store.save_settings("site_session_key", {"key": key})
        return bytes.fromhex(key)

    @property
    def enabled(self):
        return self._state.enabled

    def status(self):
        state = self._state
        return {"enabled": state.enabled, "password_configured": bool(state.password_hash),
                "revision": state.revision, "storage": "database" if self._persisted else "environment"}

    async def verify(self, password: bytes):
        state = self._state
        if not state.password_hash or len(password) > 4096:
            return False
        digest = hashlib.sha256(password).digest()
        if self._verified_digest is not None:
            return secrets.compare_digest(digest, self._verified_digest)
        # Hashing is off the event loop and serialized. Cache only a successful
        # verification in memory so chapter images do not each run scrypt.
        async with self._verify_lock:
            if self._state is not state:
                return False
            if self._verified_digest is not None:
                return secrets.compare_digest(digest, self._verified_digest)
            candidate = await asyncio.to_thread(password_hash, password, state.password_salt)
            if self._state is not state:
                return False
            valid = secrets.compare_digest(candidate, state.password_hash)
            if valid:
                self._verified_digest = digest
            return valid

    async def login(self, password: str):
        async with self._login_lock:
            valid = await self.verify(password.encode("utf-8"))
            if not valid:
                await asyncio.sleep(LOGIN_FAILURE_DELAY)
            return valid

    def _signature(self, expires: int, verifier: str):
        return hmac.new(self._session_key, f"{expires}|{verifier}".encode(), hashlib.sha256).hexdigest()

    def issue_session(self):
        expires = int(time.time()) + SESSION_MAX_AGE
        return f"{expires}.{self._signature(expires, self._state.password_hash)}"

    def valid_session(self, token: str):
        state = self._state
        if not state.password_hash or len(token) > 128:
            return False
        expires, _, signature = token.partition(".")
        if not expires.isdigit() or int(expires) < time.time():
            return False
        return secrets.compare_digest(signature.encode(), self._signature(int(expires), state.password_hash).encode())

    async def authenticated(self, scope):
        headers = Headers(scope=scope)
        values = headers.getlist("authorization")
        if len(values) > 1:
            return False
        if values:
            scheme, _, token = values[0].partition(" ")
            scheme = scheme.lower()
            if len(token) > 8192:
                return False
            if scheme == "bearer":
                # The token is the password itself; whitespace is significant.
                return bool(token) and await self.verify(token.encode("utf-8"))
            if scheme != "basic":
                return False
            # API clients may keep using Basic; the username part is ignored.
            try:
                decoded = base64.b64decode(token.strip(), validate=True)
            except (ValueError, binascii.Error):
                return False
            _, separator, password = decoded.partition(b":")
            return bool(separator) and await self.verify(password)
        token = session_cookie(headers)
        return token is not None and self.valid_session(token)

    async def save(self, values: AuthUpdate):
        state = self._state
        if values.revision != state.revision:
            raise ComicApiError("鉴权设置已变更，重新读取后可保存", 409, "auth_settings_changed")
        new_password = values.password or ""
        try:
            validate_password(new_password)
            if new_password and not new_password.strip():
                raise ValueError("密码不能全为空白")
            if values.enabled and not (new_password or state.password_hash):
                raise ValueError("启用站点鉴权需要设置密码")
        except ValueError as exc:
            raise ComicApiError(str(exc), 422, "invalid_request") from exc
        salt, verifier, digest = state.password_salt, state.password_hash, self._verified_digest
        if new_password:
            salt = secrets.token_hex(16)
            verifier = await asyncio.to_thread(password_hash, new_password.encode("utf-8"), salt)
            digest = hashlib.sha256(new_password.encode("utf-8")).digest()
        if self._state is not state:
            raise ComicApiError("鉴权设置已变更，重新读取后可保存", 409, "auth_settings_changed")
        updated = AuthRecord(values.enabled, salt, verifier, secrets.token_hex(16))
        # Persist before publishing the new state; a failed write must not lock
        # users out or report an unsaved configuration as active.
        self.store.save_settings("site_auth", asdict(updated))
        self._state, self._verified_digest, self._persisted = updated, digest, True
        return {"success": True, "settings": self.status()}


def session_cookie(headers: Headers):
    values = [value for part in headers.getlist("cookie") for value in part.split(";")]
    found = [value.partition("=")[2].strip() for value in values if value.strip().startswith(SESSION_COOKIE + "=")]
    return found[0] if len(found) == 1 else None


def set_session_cookie(response, request, token):
    secure = request.url.scheme == "https" or request.headers.get("x-forwarded-proto", "").lower() == "https"
    response.set_cookie(SESSION_COOKIE, token, max_age=SESSION_MAX_AGE, path=request.scope.get("root_path") or "/",
                        httponly=True, samesite="lax", secure=secure)


def clear_session_cookie(response, request):
    response.delete_cookie(SESSION_COOKIE, path=request.scope.get("root_path") or "/", httponly=True, samesite="lax")


def safe_next(value, root_path=""):
    """Only same-site absolute paths may be used as a post-login destination."""
    fallback = (root_path or "") + "/"
    if not isinstance(value, str) or not value.startswith("/") or value.startswith("//") or "\\" in value:
        return fallback
    if any(ord(char) < 32 or ord(char) == 127 for char in value) or len(value) > 2048:
        return fallback
    return value


class SiteAuthMiddleware:
    """Protect the whole application, including mounted files and API docs."""

    def __init__(self, app, auth: AuthManager):
        self.app = app
        self.auth = auth

    @staticmethod
    def cross_site_request(scope):
        headers = Headers(scope=scope)
        if headers.get("sec-fetch-site") in {"cross-site", "same-site"}:
            return True
        # Session cookies are ambient browser credentials. Reject foreign
        # origins for writes, including browsers without Fetch Metadata support.
        origin = headers.get("origin") or headers.get("referer")
        if origin is None:
            return False
        try:
            parsed = urlsplit(origin)
        except ValueError:
            return True
        # Compare authority rather than scheme to support TLS-terminating proxies.
        return parsed.scheme not in {"http", "https"} or parsed.netloc.lower() != headers.get("host", "").lower()

    @staticmethod
    def page_navigation(scope):
        if scope["type"] != "http" or scope["method"] not in {"GET", "HEAD"}:
            return False
        headers = Headers(scope=scope)
        mode = headers.get("sec-fetch-mode")
        if mode is not None:
            return mode == "navigate"
        return "text/html" in headers.get("accept", "")

    async def __call__(self, scope, receive, send):
        if scope["type"] not in {"http", "websocket"}:
            await self.app(scope, receive, send)
            return
        root_path = scope.get("root_path", "")
        path = scope["path"].removeprefix(root_path)
        # Only exact public paths are exempt; never exempt a prefix.
        public = scope["type"] == "http" and path in PUBLIC_PATHS and (
            path != "/health" or scope["method"] in {"GET", "HEAD"})
        protected = self.auth.enabled
        if protected and not public and not await self.auth.authenticated(scope):
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
            elif self.page_navigation(scope):
                query = scope.get("query_string", b"").decode("latin-1")
                target = root_path + path + (f"?{query}" if query else "")
                response = RedirectResponse(f"{root_path}/login?next={quote(target, safe='')}", status_code=303,
                                            headers={"Cache-Control": "no-store"})
                await response(scope, receive, send)
            else:
                response = JSONResponse(
                    {"error": {"code": "auth_required", "message": "站点认证失败"}},
                    status_code=401,
                    # Not Basic: browsers must not open their native credential dialog.
                    headers={"WWW-Authenticate": 'Bearer realm="Comic API"', "Cache-Control": "no-store"},
                )
                await response(scope, receive, send)
            return

        writes_data = (scope["type"] == "websocket" or scope["method"] not in {"GET", "HEAD", "OPTIONS"}
                       or path.startswith("/api/download/"))
        if writes_data and self.cross_site_request(scope):
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
            else:
                response = JSONResponse(
                    {"error": {"code": "cross_site_request", "message": "跨站操作已拒绝"}},
                    status_code=403,
                    headers={"Cache-Control": "no-store"},
                )
                await response(scope, receive, send)
            return

        async def send_private(message):
            if message["type"] == "http.response.start" and (protected or self.auth.enabled):
                MutableHeaders(scope=message)["Cache-Control"] = "no-store"
            await send(message)

        await self.app(scope, receive, send_private)
