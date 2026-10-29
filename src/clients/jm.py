import base64
import hashlib
import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import List, Dict, Any

from Crypto.Cipher import AES
from Crypto.Util.Padding import unpad

from src.clients.base import BaseClient
from src.config import Config
from src.errors import ComicApiError
from src.metadata import comic_authors, comic_labels, comic_page_count

log = logging.getLogger("comic.jm")


class JmClient(BaseClient):
    def __init__(self, store=None):
        super().__init__()
        self.api_bases = [Config.JM_FALLBACK_API_BASE]
        self.image_base = Config.JM_FALLBACK_IMAGE_BASE
        self.jwt_token = ""
        self.host_resolved = False
        self._resolve_after = 0.0
        self._auth_lock = threading.RLock()
        self._favorite_pages = {}
        from src.storage import Store
        self.store = store or Store()
        account = self.store.account("jm") or {}
        self._account = account.get("account", "")
        self._password = account.get("password", "")
        self.jwt_token = account.get("token", "")
        self.avs = account.get("avs", "")
        self.auth_cookies = account.get("cookies", {})
        self.cookie_api = account.get("cookie_api", False)
        self._login_cookies = {}

    def has_session(self) -> bool:
        return bool(self.jwt_token or self.avs)

    def clear_session(self) -> None:
        self._favorite_pages.clear()
        self.jwt_token = self.avs = ""
        self.auth_cookies = {}
        self.session.cookies.clear()
        self._persist(token="", avs="", cookies={})

    def _credentials_available(self) -> bool:
        return bool(self._account and self._password)

    def _persist(self, **updates) -> None:
        data = dict(self.store.account("jm") or {})
        data.update(updates)
        self.store.save_account("jm", data)

    def _persist_token(self, token: str) -> None:
        self._persist(token=token)

    def login(self, account: str, password: str) -> dict:
        """Accept both the JWT API session and jmcomic's s → AVS cookie session."""
        account = account.strip()
        if not account or not password:
            raise ComicApiError("禁漫账号和密码不能为空", 422, "invalid_request", "jm")
        with self._auth_lock:
            previous = self.cookie_api, self.jwt_token, self.avs, self.auth_cookies
            try:
                # Keep the project's existing API signature first; older jmcomic
                # cookie endpoints use JM_SECRET instead of the app version.
                for attempt, cookie_api in enumerate((self.cookie_api, not self.cookie_api)):
                    self.cookie_api = cookie_api
                    self._login_cookies = {}
                    try:
                        res = self.jm_request("/login", method="POST",
                                              data={"username": account, "password": password},
                                              _force_no_auth=True)
                        if not isinstance(res, dict) or not (res.get("jwttoken") or res.get("s")):
                            raise ComicApiError("登录响应缺少有效会话", 401, "login_failed", "jm")
                    except ComicApiError as exc:
                        if attempt == 0 and exc.code in ("login_failed", "invalid_response", "upstream_error"):
                            continue
                        raise
                    self._account, self._password = account, password
                    self.jwt_token, self.avs = res.get("jwttoken", ""), res.get("s", "")
                    self.auth_cookies = dict(self._login_cookies)
                    if self.avs:
                        self.auth_cookies["AVS"] = self.avs
                    self._persist(account=account, password=password, token=self.jwt_token,
                                  avs=self.avs, cookies=self.auth_cookies, cookie_api=self.cookie_api, user=res)
                    self._favorite_pages.clear()
                    return res
            except Exception:
                self.cookie_api, self.jwt_token, self.avs, self.auth_cookies = previous
                raise

    def ensure_session(self) -> None:
        """配置了账号但还没有会话时自动恢复；未配置账号则匿名使用。"""
        if self.has_session():
            return
        with self._auth_lock:
            if self.has_session():
                return
            persisted = self.store.account("jm") or {}
            if persisted.get("token") or persisted.get("avs"):
                self.jwt_token = persisted.get("token", "")
                self.avs = persisted.get("avs", "")
                self.auth_cookies = persisted.get("cookies", {})
                self.cookie_api = persisted.get("cookie_api", False)
                return
            if self._credentials_available():
                self.login(self._account, self._password)

    def ensure_authenticated(self) -> None:
        """要求已登录的入口；未配置账号时报 login_required。"""
        self.ensure_session()
        if not self.has_session():
            raise ComicApiError("禁漫收藏需要绑定账号", 401, "login_required", "jm")

    def md5_hex(self, text: str) -> str:
        return hashlib.md5(text.encode("utf-8")).hexdigest()

    def decrypt_aes_ecb(self, payload_b64: str, key_hex: str) -> str:
        """AES-256-ECB decryption (key is 32-char hex string as utf-8 bytes)"""
        key = key_hex.encode("utf-8")
        raw_data = base64.b64decode(payload_b64)
        cipher = AES.new(key, AES.MODE_ECB)
        decrypted = cipher.decrypt(raw_data)
        return unpad(decrypted, 16).decode("utf-8")

    def decrypt_response(self, response_data: Any, ts: int) -> Any:
        if isinstance(response_data, bytes):
            try:
                response_data = response_data.decode("utf-8")
            except Exception:
                return response_data

        if isinstance(response_data, str):
            try:
                response_data = json.loads(response_data)
            except Exception:
                return response_data

        if isinstance(response_data, dict):
            data_field = response_data.get("data")
            if data_field and isinstance(data_field, str):
                normalized = data_field.strip().replace("\n", "").replace("\r", "")
                ts_str = str(ts)
                for seed in Config.JM_SETTING_AES_SEEDS:
                    try:
                        key = self.md5_hex(f"{ts_str}{seed}")
                        decrypted = self.decrypt_aes_ecb(normalized, key)
                        return json.loads(decrypted)
                    except Exception:
                        continue
        return response_data

    def resolve_dynamic_hosts(self) -> bool:
        try:
            raw_pool_text = ""
            for url in Config.JM_HOST_CONFIG_URLS:
                try:
                    res = self.request("GET", url, timeout=8)
                    if res.status_code == 200:
                        raw_pool_text = res.text
                        break
                except Exception:
                    continue

            if not raw_pool_text:
                return False

            normalized = "".join(c for c in raw_pool_text if c.isalnum() or c in "+/=")
            key = self.md5_hex(Config.JM_HOSTCFG_AES_SEED)
            plain = self.decrypt_aes_ecb(normalized, key)
            parsed = json.loads(plain)

            server_list = parsed.get("Server", [])
            if not isinstance(server_list, list) or not server_list:
                return False

            ts_sec = str(int(time.time()))

            def probe(domain):
                domain_url = domain if domain.startswith("http") else f"https://{domain}"
                domain_url = domain_url.rstrip("/")
                try:
                    setting_url = f"{domain_url}/setting?app_img_shunt=1&t={ts_sec}"
                    token = self.md5_hex(f"{ts_sec}{Config.JM_SECRET}")
                    headers = {
                        "Tokenparam": f"{ts_sec},{Config.JM_VERSION}",
                        "Token": token,
                    }
                    res = self.request("GET", setting_url, headers=headers, timeout=8)
                    if res.status_code != 200:
                        return domain_url, ""
                    decoded_settings = self.decrypt_response(res.content, int(ts_sec))
                    if not isinstance(decoded_settings, dict):
                        return domain_url, ""
                    return domain_url, decoded_settings.get("img_host", "") or ""
                except Exception:
                    return domain_url, ""

            # Probe every pooled domain in parallel; keeping all responsive bases
            # gives jm_request real failover instead of a single resolved host.
            resolved_api_bases = []
            image_host = ""
            with ThreadPoolExecutor(max_workers=min(6, len(server_list))) as pool:
                for domain_url, img in pool.map(probe, server_list):
                    if img:
                        resolved_api_bases.append(domain_url)
                        image_host = image_host or img

            if resolved_api_bases:
                if image_host:
                    self.image_base = image_host if image_host.startswith("http") else f"https://{image_host}"
                    self.image_base = self.image_base.rstrip("/")
                # 官方兜底域名作为最后的候选，避免候选池只剩一个节点。
                if Config.JM_FALLBACK_API_BASE not in resolved_api_bases:
                    resolved_api_bases.append(Config.JM_FALLBACK_API_BASE)
                self.api_bases = resolved_api_bases
                self.host_resolved = True
                return True
        except Exception:
            log.warning("Failed to resolve dynamic hosts", exc_info=True)
        return False

    def _rotate_base(self, base_url: str) -> None:
        """把失败节点移到队尾，下次请求优先尝试其它节点。"""
        with self._auth_lock:
            if base_url in self.api_bases:
                self.api_bases.remove(base_url)
                self.api_bases.append(base_url)

    def _promote_base(self, base_url: str) -> None:
        with self._auth_lock:
            if base_url in self.api_bases:
                self.api_bases.remove(base_url)
                self.api_bases.insert(0, base_url)

    def get_api_headers(self, ts: int, jwt_token: str = "") -> dict:
        secret = Config.JM_SECRET if self.cookie_api else Config.JM_VERSION
        token = self.md5_hex(f"{ts}{secret}")
        headers = {
            "token": token,
            "tokenparam": f"{ts},{Config.JM_VERSION}",
            "accept-encoding": "gzip",
        }
        if jwt_token:
            headers["Authorization"] = f"Bearer {jwt_token}"
        return headers

    def jm_request(
        self,
        path: str,
        method: str = "GET",
        params: dict = None,
        data: dict = None,
        _auth_retry: bool = False,
        _force_no_auth: bool = False,
        _require_auth: bool = False,
        _retry_safe: bool = True,
    ) -> Any:
        if _require_auth:
            self.ensure_authenticated()
        # Host probing hits two remote config URLs with timeouts; throttle repeats after failures.
        if not self.host_resolved:
            with self._auth_lock:
                if not self.host_resolved and time.monotonic() >= self._resolve_after:
                    if not self.resolve_dynamic_hosts():
                        self._resolve_after = time.monotonic() + 60

        # 配置了账号但没有会话时先恢复登录态（排行榜等接口带 JWT 更稳定）。
        if not _force_no_auth and not self.has_session() and self._credentials_available():
            self.ensure_session()

        # 逐个候选节点重试：单节点超时/5xx/返回非加密结构时轮换下一个。
        # 全部失败才重新走域名解析（下一次请求时），避免在锁里长时间探测。
        with self._auth_lock:
            bases = list(self.api_bases) or [Config.JM_FALLBACK_API_BASE]
        last_error = None
        # A toggle may already have taken effect even when its response is lost.
        for base_url in bases if _retry_safe else bases[:1]:
            ts = int(time.time())
            with self._auth_lock:
                used_jwt = "" if _force_no_auth else self.jwt_token
                used_avs = "" if _force_no_auth else self.avs
                cookies = dict(self.auth_cookies) if not _force_no_auth else {}
                if used_avs:
                    cookies["AVS"] = used_avs
                headers = self.get_api_headers(ts, used_jwt)
            url = f"{base_url}{path}"

            kwargs = {"headers": headers, "timeout": 10}
            if not _retry_safe:
                kwargs["allow_redirects"] = False
            if cookies:
                kwargs["cookies"] = cookies
            if params:
                kwargs["params"] = params
            if data and method.upper() == "POST":
                kwargs["data"] = data
                headers["Content-Type"] = "application/x-www-form-urlencoded"

            try:
                res = self.request(method, url, **kwargs)
            except Exception as exc:
                # 本地并发限流不值得换节点重试；网络层失败换下一个节点。
                if isinstance(exc, ComicApiError) and exc.code == "busy":
                    raise
                self._rotate_base(base_url)
                last_error = exc
                continue

            try:
                envelope = json.loads(res.content)
            except (ValueError, TypeError):
                envelope = {}
            api_code = str(envelope.get("code", "200")) if isinstance(envelope, dict) else "200"
            if _require_auth and (res.status_code in (401, 403) or api_code in ("401", "403")):
                with self._auth_lock:
                    if (self.jwt_token, self.avs) == (used_jwt, used_avs):
                        self.clear_session()
                    if _auth_retry or not _retry_safe or not self._credentials_available():
                        raise ComicApiError("禁漫会话已失效，需要重新登录", 401, "login_required", "jm")
                    self.ensure_authenticated()
                return self.jm_request(path, method, params, data, _auth_retry=True, _require_auth=True)

            if res.status_code in (401, 403) and used_jwt and not _auth_retry and _retry_safe:
                retry_without_auth = False
                with self._auth_lock:
                    if self.jwt_token == used_jwt:
                        self.jwt_token = ""
                        retry_without_auth = True
                        try:
                            self.session.cookies.clear()
                        except Exception:
                            pass
                return self.jm_request(
                    path,
                    method,
                    params,
                    data,
                    _auth_retry=True,
                    _force_no_auth=retry_without_auth,
                )
            if res.status_code < 200 or res.status_code >= 300:
                if res.status_code in (429, 500, 502, 503, 504):
                    # 网关/限流类错误换节点重试
                    self._rotate_base(base_url)
                    last_error = ComicApiError(f"图源返回 HTTP {res.status_code}", 502,
                                               "upstream_error", "jm")
                    continue
                if path.rstrip("/").endswith("/login") and res.status_code in (400, 401, 403):
                    raise ComicApiError("禁漫登录失败：账号或密码错误", 401, "login_failed", "jm")
                raise ComicApiError(f"图源返回 HTTP {res.status_code}",
                                    res.status_code if res.status_code in (401, 403, 404) else 502,
                                    "upstream_error", "jm")

            if api_code != "200":
                is_login = path.rstrip("/") == "/login"
                raise ComicApiError("禁漫登录失败" if is_login else "禁漫接口返回错误，未取得有效数据",
                                    401 if is_login else 502, "login_failed" if is_login else "upstream_error", "jm")
            if path.rstrip("/") == "/login":
                self._login_cookies = dict(getattr(res, "cookies", {}))
            decrypted = self.decrypt_response(res.content, ts)
            if not isinstance(decrypted, (dict, list)) or (isinstance(decrypted, dict) and isinstance(decrypted.get("data"), str) and "code" in decrypted):
                # 返回了非 JSON 结构（如 CDN 错误页）：视为坏节点，换下一个。
                self._rotate_base(base_url)
                last_error = ComicApiError("图源返回了无效数据", 502, "invalid_response", "jm")
                continue

            if isinstance(decrypted, dict) and "jwttoken" in decrypted:
                with self._auth_lock:
                    self.jwt_token = decrypted["jwttoken"]

            self._promote_base(base_url)
            return decrypted

        # 所有候选节点都失败了
        self.host_resolved = False
        if last_error is not None:
            raise last_error
        raise ComicApiError("禁漫节点不可用", 502, "upstream_error", "jm")

    def favorites(self, page=1, folder_id="0", order="mr") -> dict:
        with self._auth_lock:
            try:
                data = self._favorites(page, folder_id, order)
            except Exception:
                self._favorite_pages.pop(order, None)
                raise
            self._record_favorite_page(data, str(folder_id), order)
            return data

    def _favorites(self, page=1, folder_id="0", order="mr") -> dict:
        """jmcomic API: /favorite returns list/folder_list/total, fixed at 20 items per page."""
        if page < 1 or order not in ("mr", "mp") or not str(folder_id).isascii() or not str(folder_id).isdigit():
            raise ComicApiError("收藏查询参数无效", 422, "invalid_request", "jm")
        response = self.jm_request("/favorite", params={"page": str(page), "folder_id": str(folder_id), "o": order},
                                   _require_auth=True)
        data = response.get("data", response) if isinstance(response, dict) else response
        if not isinstance(data, dict) or not isinstance(data.get("list"), list) or not isinstance(data.get("folder_list"), list):
            raise ComicApiError("禁漫未返回有效收藏列表，需检查登录状态", 502, "invalid_response", "jm")
        try:
            total = int(data["total"])
            if total < 0:
                raise ValueError()
            folders = {"0": {"id": "0", "name": "全部收藏"}}
            for folder in data["folder_list"]:
                fid = str(folder["FID"])
                if not fid.isascii() or not fid.isdigit():
                    raise ValueError()
                if fid != "0":
                    folders[fid] = {"id": fid, "name": str(folder["name"])}
            if any(not isinstance(item, dict) for item in data["list"]):
                raise ValueError()
            items = self._parse_jm_comics(data["list"])
            if len(items) != len(data["list"]):
                raise ValueError()
        except (KeyError, TypeError, ValueError) as exc:
            raise ComicApiError("禁漫收藏数据不完整，未作为空收藏处理", 502, "invalid_response", "jm") from exc
        if str(folder_id) not in folders:
            raise ComicApiError("收藏夹已不存在，需重新选择同步范围", 404, "folder_not_found", "jm")
        if not items and (page - 1) * 20 < total:
            raise ComicApiError("禁漫收藏分页为空但总数非零", 502, "invalid_response", "jm")
        return {"items": items, "folders": list(folders.values()), "total": total,
                "page": page, "page_size": 20, "has_next": page * 20 < total}

    def _favorite_owner(self):
        return self.store.account_owner(self._account)

    def _record_favorite_page(self, data, folder_id, order):
        owner = self._favorite_owner()
        if not owner:
            return
        try:
            ids = [self._favorite_id(str(item["id"])) for item in data["items"]]
        except ComicApiError as exc:
            self._favorite_pages.pop(order, None)
            raise ComicApiError("禁漫收藏编号无效，未登记到本地表", 502, "invalid_response", "jm") from exc
        self.store.record_jm_favorites(owner, ids, items=dict(zip(ids, data["items"])))
        if folder_id != "0":
            return
        page, total = data["page"], data["total"]
        if page == 1:
            self._favorite_pages[order] = {"next": 1, "total": total, "ids": set(), "order": []}
        scan = self._favorite_pages.get(order)
        if (not scan or page != scan["next"] or total != scan["total"]
                or len(set(ids)) != len(ids) or scan["ids"].intersection(ids)):
            self._favorite_pages.pop(order, None)
            return
        scan["ids"].update(ids)
        scan["order"].extend(ids)
        scan["next"] += 1
        if not data["has_next"]:
            if len(scan["ids"]) == total:
                self.store.record_jm_favorites(owner, scan["order"], complete=True, sort=order)
            self._favorite_pages.pop(order, None)

    def _favorite_ids(self) -> set[str]:
        seen, total = set(), None
        for page in range(1, 1001):
            data = self.favorites(page=page)
            if total is None:
                total = data["total"]
            elif data["total"] != total:
                raise ComicApiError("收藏在检查期间发生变化，未执行添加", 409, "favorites_changed", "jm")
            ids = []
            for item in data["items"]:
                value = str(item["id"])
                if not value.isascii() or not value.isdigit() or len(value) > 20 or int(value) < 1:
                    raise ComicApiError("禁漫收藏编号无效，未执行添加", 502, "invalid_response", "jm")
                ids.append(str(int(value)))
            if len(set(ids)) != len(ids) or seen.intersection(ids):
                raise ComicApiError("收藏分页重复，未执行添加", 502, "invalid_response", "jm")
            seen.update(ids)
            if len(seen) > total or (not data["has_next"] and len(seen) != total):
                raise ComicApiError("收藏分页数量不一致，未执行添加", 502, "invalid_response", "jm")
            if not data["has_next"]:
                self.store.record_jm_favorites(self._favorite_owner(), seen, complete=True)
                return seen
        raise ComicApiError("收藏超过 1000 页检查上限，未执行添加", 422, "favorites_too_large", "jm")

    @staticmethod
    def _favorite_id(comic_id: str) -> str:
        if not comic_id.isascii() or not comic_id.isdigit() or len(comic_id) > 20 or int(comic_id) < 1:
            raise ComicApiError("漫画编号无效", 422, "invalid_request", "jm")
        return str(int(comic_id))

    def favorite_status(self, comic_id: str) -> dict:
        comic_id = self._favorite_id(comic_id)
        owner = self._favorite_owner()
        if not owner or not (self.has_session() or self._credentials_available()):
            raise ComicApiError("禁漫收藏需要绑定账号", 401, "login_required", "jm")
        return {"comic_id": comic_id, "favorited": self.store.jm_favorite_status(owner, comic_id)}

    def add_favorite(self, comic_id: str) -> dict:
        return self._set_favorite(comic_id, True)

    def remove_favorite(self, comic_id: str) -> dict:
        return self._set_favorite(comic_id, False)

    def _set_favorite(self, comic_id: str, wanted: bool) -> dict:
        comic_id = self._favorite_id(comic_id)
        verb, expected = ("加入", "add") if wanted else ("取消", "remove")
        # Serialize preflight + toggle with login/logout and other favorite changes.
        with self._auth_lock:
            self.ensure_authenticated()
            # The upstream endpoint toggles, so local state must never drive it without a live preflight.
            self._favorite_pages.clear()
            ids = self._favorite_ids()
            owner = self._favorite_owner()
            current = comic_id in ids
            if current != wanted:
                self.store.set_jm_favorite(owner, comic_id, None)
                try:
                    response = self.jm_request("/favorite", method="POST", data={"aid": comic_id},
                                               _require_auth=True, _retry_safe=False)
                except Exception as exc:
                    if isinstance(exc, ComicApiError) and exc.code in ("login_required", "busy"):
                        raise
                    raise ComicApiError(f"禁漫{verb}收藏结果未确认，再次操作前将重新检查收藏状态", 502,
                                        "favorite_unknown", "jm") from exc
                data = response.get("data", response) if isinstance(response, dict) else response
                if not isinstance(data, dict) or data.get("status") != "ok" or data.get("type") not in ("add", "remove"):
                    raise ComicApiError(f"禁漫未确认{verb}收藏，再次操作前将重新检查收藏状态", 502,
                                        "favorite_unknown", "jm")
                if data["type"] != expected:
                    self.store.set_jm_favorite(owner, comic_id, not wanted)
                    opposite = "取消" if wanted else "加入"
                    raise ComicApiError(f"上游返回{opposite}收藏结果，收藏状态存在并发冲突，需在 JM 核对", 409,
                                        "favorite_conflict", "jm")
            self.store.set_jm_favorite(owner, comic_id, wanted)
            return {"success": True, "comic_id": comic_id, "favorited": wanted,
                    "already_favorited": current}

    @staticmethod
    def _search_params(query, page, sort="", scope=""):
        params = {"search_query": query, "page": str(page)}
        if scope:
            params["main_tag"] = scope
        if sort:
            # Category lists call the newest order "new"; /search calls it "mr".
            params["o"] = "mr" if sort == "new" else sort
        return params

    def search(self, keyword: str, page: int = 1, sort: str = "") -> List[Dict[str, Any]]:
        """搜索漫画：GET /search；第 1 页输入纯数字或 jm 前缀 ID 时直接取详情"""
        keyword_clean = keyword.strip()
        keyword_lower = keyword_clean.lower()

        # 第 1 页输入的是纯数字（>=100）或 jm 开头的 ID 时，直接拉取详情作为搜索结果
        if page == 1 and (keyword_clean.isdigit() and int(keyword_clean) >= 100 or keyword_lower.startswith("jm")):
            comic_id = keyword_clean[2:].strip() if keyword_lower.startswith("jm") else keyword_clean
            if comic_id:
                try:
                    detail = self.get_comic_detail(comic_id)
                    if detail and detail.get("title"):
                        return [{
                            "id": detail["id"],
                            "title": detail["title"],
                            "cover": detail["cover"],
                            "source": "jm",
                            "author": detail["author"],
                            "authors": detail.get("authors", []),
                            "page_count": detail.get("page_count"),
                            "category": "",
                            "description": detail["description"],
                            "tags": detail.get("tags", [])
                        }]
                except Exception:
                    pass  # 失败了则继续正常的网络检索

        res = self.jm_request("/search", method="GET", params=self._search_params(keyword, page, sort))

        data = res.get("data", res) if isinstance(res, dict) else res
        if not isinstance(data, dict):
            return []
        return self._list_page(data, page)

    def _list_page(self, data, page):
        # /search and /categories/filter pages hold 80 items and any page past the end repeats the last one,
        # so use total to stop.
        try:
            total = int(data.get("total"))
        except (TypeError, ValueError):
            total = None
        if total is not None and (page - 1) * 80 >= total:
            return []
        return self._parse_jm_comics(data.get("items", []) or data.get("content", []))

    def search_tag(self, tag: str, page: int = 1, sort: str = "") -> List[Dict[str, Any]]:
        # JM's tag-only search uses main_tag=3, not the keyword/album-ID shortcut.
        res = self.jm_request("/search", method="GET", params=self._search_params(tag, page, sort, "3"))
        data = res.get("data", res) if isinstance(res, dict) else res
        if not isinstance(data, dict):
            raise ComicApiError("禁漫标签搜索响应格式无效", 502, "invalid_response", "jm")
        return self._list_page(data, page)

    def search_author(self, author: str, page: int = 1, sort: str = "") -> List[Dict[str, Any]]:
        res = self.jm_request("/search", method="GET", params=self._search_params(author, page, sort, "2"))
        data = res.get("data", res) if isinstance(res, dict) else res
        if not isinstance(data, dict):
            raise ComicApiError("禁漫作者搜索响应格式无效", 502, "invalid_response", "jm")
        return self._list_page(data, page)

    def get_comic_detail(self, comic_id: str) -> Dict[str, Any]:
        """获取漫画详情"""
        res = self.jm_request("/album", method="GET", params={"id": comic_id})
        data = res.get("data", res) if isinstance(res, dict) else res
        if not isinstance(data, dict):
            raise ComicApiError("禁漫详情格式无效", 502, "invalid_response", "jm")

        title = data.get("name", "")
        description = data.get("description", "")
        cover_url = f"{self.image_base}/media/albums/{comic_id}_3x4.jpg"

        series = data.get("series", [])
        chapters = []
        if not series:
            chapters.append({
                "id": comic_id,
                "name": "第1话 开始阅读",
                "order": 1
            })
        else:
            for idx, ep in enumerate(series):
                ch_id = str(ep.get("id", ""))
                if not ch_id:
                    continue
                ch_title = ep.get("name") or ep.get("title") or f"第{ep.get('sort', idx + 1)}话"
                chapters.append({
                    "id": ch_id,
                    "name": ch_title,
                    "order": idx + 1
                })

        authors = comic_authors(data.get("author"))
        return {
            "id": comic_id,
            "title": title,
            "cover": cover_url,
            "description": description,
            "author": "/".join(authors),
            "authors": authors,
            "page_count": comic_page_count(data.get("total_photo")),
            "chapters": chapters,
            "tags": comic_labels(data.get("tags")),
            "source": "jm"
        }

    def get_chapter_images(self, comic_id: str, chapter_id: str) -> List[str]:
        """获取章节的所有图片链接"""
        return self.get_chapter_detail(comic_id, chapter_id)["images"]

    def get_chapter_detail(self, comic_id: str, chapter_id: str) -> Dict[str, Any]:
        """一次请求同时保留 Pindextitle 所需的原始章节名称和序号。"""
        res = self.jm_request("/chapter", method="GET", params={"id": chapter_id, "skip": ""})
        data = res.get("data", res) if isinstance(res, dict) else res
        if not isinstance(data, dict):
            return {"images": []}

        images = data.get("images", [])
        image_urls = []

        for img in images:
            if isinstance(img, str):
                img_name = img
            elif isinstance(img, dict):
                img_name = img.get("path", "") or img.get("url", "")
            else:
                continue

            if not img_name:
                continue

            if img_name.startswith("http"):
                image_urls.append(img_name)
            else:
                image_urls.append(f"{self.image_base}/media/photos/{chapter_id}/{img_name}")
        series = data.get("series")
        sort = 1 if isinstance(series, list) else None
        photo_id = str(data.get("id", ""))
        for episode in series if isinstance(series, list) else []:
            if not isinstance(episode, dict):
                sort = None
                break
            try:
                matches = int(episode.get("id")) == int(photo_id)
            except (TypeError, ValueError):
                sort = None
                break
            if matches:
                sort = episode.get("sort")
                break
        return {"id": photo_id, "name": data.get("name"), "sort": sort,
                "series_id": data.get("series_id"), "images": image_urls}

    def _parse_jm_comics(self, content_list: list) -> List[Dict[str, Any]]:
        """辅助解析禁漫返回的漫画列表"""
        results = []
        if not isinstance(content_list, list):
            return results
        for item in content_list:
            cid = str(item.get("id", ""))
            title = item.get("name", "") or item.get("title", "")
            if not cid or not title:
                continue
            image_name = item.get("image", "")
            if image_name.startswith("http"):
                cover_url = image_name
            else:
                cover_url = f"{self.image_base}/media/albums/{cid}_3x4.jpg"

            authors = comic_authors(item.get("author"))
            results.append({
                "id": cid,
                "title": title,
                "cover": cover_url,
                "source": "jm",
                "tags": comic_labels(item.get("tags")),
                "author": "/".join(authors),
                "authors": authors,
                "page_count": comic_page_count(item.get("total_photo")),
                "category": item.get("category", {}).get("title", "") if isinstance(item.get("category"), dict) else "",
                "description": item.get("description", "")
            })
        return results

    def get_recommend(self) -> List[Dict[str, Any]]:
        """获取推荐/热门推荐"""
        res = self.jm_request("/promote", method="GET", params={"page": "0"})
        # promote 接口返回通常是一个 section 数组，提取第一个 section 里的 content 作为本子
        if isinstance(res, list) and res and isinstance(res[0], dict):
            return self._parse_jm_comics(res[0].get("content", []))
        if isinstance(res, dict):
            return self._parse_jm_comics(res.get("content", []))
        return []

    def get_latest(self, page: int = 1) -> List[Dict[str, Any]]:
        """获取最新更新本子"""
        res = self.jm_request("/latest", method="GET", params={"page": str(page - 1)})
        if isinstance(res, dict):
            res = res.get("content", [])
        return self._parse_jm_comics(res)

    def get_leaderboard(self, mode: str = "week", page: int = 1) -> List[Dict[str, Any]]:
        """获取排行榜 (week/month/total)；上游 mv_t 日榜已长期返回空，默认周榜。"""
        # order 映射：mv_w(周), mv_m(月), mv(总)；保留 mv_t 映射以便兼容历史调用
        order = {"day": "mv_t", "week": "mv_w", "month": "mv_m", "total": "mv"}.get(mode, "mv_w")
        # /categories/filter pages are 1-based; page 0 is answered with page 1.
        res = self.jm_request("/categories/filter", method="GET", params={"page": str(page), "c": "", "o": order})
        if not isinstance(res, dict):
            return []
        return self._list_page(res, page)

    def get_category_comics(self, category_name: str, page: int = 1, sort: str = "new") -> List[Dict[str, Any]]:
        """
        分类过滤 (同人/单本/短篇/韩漫 等)
        sort: new=最新, mv=最多观看, mv_m/mv_w=本月/本周最多观看, tf=最多收藏(喜欢), mp=最多指名
        """
        order_map = {
            "new": "new",   # 最新上架
            "dd": "new",    # bika 别名兼容
            "mv": "mv",     # 最多观看
            "mv_m": "mv_m", # 本月最多观看
            "mv_w": "mv_w", # 本周最多观看
            "vd": "mv",     # bika 别名兼容
            "tf": "tf",     # 最多收藏/喜欢
            "ld": "tf",     # bika 别名兼容
            "mp": "mp",     # 最多指名
        }
        order = order_map.get(sort, "new")
        res = self.jm_request("/categories/filter", method="GET", params={"page": str(page), "c": category_name, "o": order})
        if not isinstance(res, dict):
            return []
        return self._list_page(res, page)
