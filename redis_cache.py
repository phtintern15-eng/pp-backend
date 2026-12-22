"""
backend/redis_cache.py
Fail-open Redis helper for caching, cross-worker online presence,
JWT revocation, and rate limiting.
"""
import hashlib
import json
import os
import sys
import time
import uuid
from typing import Any, Callable, Dict, Optional, Set, Tuple, TypeVar

from flask.sessions import SecureCookieSession, SecureCookieSessionInterface, SessionInterface, SessionMixin
from itsdangerous import BadSignature, URLSafeTimedSerializer
from werkzeug.datastructures import CallbackDict

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from config import config

try:
    import redis
    from redis.exceptions import RedisError
except ImportError:  # pragma: no cover - graceful fallback if redis not installed
    redis = None
    RedisError = Exception


_client: Any = None
_retry_after: float = 0.0
_COOLDOWN_SECONDS = 30.0
_ONLINE_ZSET_KEY = "online_users"


def _k(suffix: str) -> str:
    prefix = config.REDIS_KEY_PREFIX or "pp:"
    if suffix.startswith(prefix):
        return suffix
    return f"{prefix}{suffix}"


def _trip_circuit(err: Exception) -> None:
    global _client, _retry_after
    _client = None
    _retry_after = time.monotonic() + _COOLDOWN_SECONDS
    print(f"  [!] Redis unavailable ({err}); falling back to local/DB mode for {int(_COOLDOWN_SECONDS)}s.")


def get_redis_client() -> Any:
    """Return an active Redis client, or None if disabled/unavailable."""
    global _client, _retry_after
    if not config.REDIS_ENABLED or not config.REDIS_URL or redis is None:
        return None
    if _client is not None:
        return _client
    if time.monotonic() < _retry_after:
        return None
    try:
        client = redis.Redis.from_url(
            config.REDIS_URL,
            decode_responses=True,
            socket_connect_timeout=1.0,
            socket_timeout=1.0,
            health_check_interval=30,
        )
        client.ping()
        _client = client
        print(f"  [*] Redis: Connected ({config.REDIS_URL.split('@')[-1]})")
        return _client
    except Exception as exc:
        _trip_circuit(exc)
        return None


def set_redis_client_for_tests(client: Any) -> None:
    """Allow test suites to inject a mock/fake Redis client or reset state."""
    global _client, _retry_after
    _client = client
    _retry_after = 0.0


def cache_get_json(key: str) -> Optional[Any]:
    client = get_redis_client()
    if client is None:
        return None
    try:
        raw = client.get(_k(key))
        return json.loads(raw) if raw is not None else None
    except RedisError as exc:
        _trip_circuit(exc)
        return None
    except (TypeError, ValueError):
        return None


def cache_set_json(key: str, value: Any, ttl_seconds: int) -> bool:
    client = get_redis_client()
    if client is None:
        return False
    try:
        payload = json.dumps(value, default=str)
        client.setex(_k(key), max(1, int(ttl_seconds)), payload)
        return True
    except (RedisError, TypeError, ValueError) as exc:
        if isinstance(exc, RedisError):
            _trip_circuit(exc)
        return False


def cache_delete(*keys: str) -> None:
    client = get_redis_client()
    if client is None or not keys:
        return
    try:
        prefixed = [_k(k) for k in keys if k]
        if prefixed:
            client.delete(*prefixed)
    except RedisError as exc:
        _trip_circuit(exc)


def cache_delete_prefix(prefix: str) -> None:
    """Delete keys matching prefix safely using SCAN instead of KEYS *."""
    client = get_redis_client()
    if client is None:
        return
    try:
        pattern = f"{_k(prefix)}*"
        batch = []
        for k in client.scan_iter(match=pattern, count=100):
            batch.append(k)
            if len(batch) >= 100:
                client.delete(*batch)
                batch.clear()
        if batch:
            client.delete(*batch)
    except RedisError as exc:
        _trip_circuit(exc)


def mark_user_online(user_id: int, ttl_seconds: int = 900) -> bool:
    client = get_redis_client()
    if client is None:
        return False
    try:
        now = time.time()
        zkey = _k(_ONLINE_ZSET_KEY)
        pipe = client.pipeline()
        pipe.zremrangebyscore(zkey, "-inf", now)
        pipe.zadd(zkey, {str(user_id): now + max(60, int(ttl_seconds))})
        pipe.execute()
        return True
    except RedisError as exc:
        _trip_circuit(exc)
        return False


def remove_user_online(user_id: int) -> None:
    client = get_redis_client()
    if client is None:
        return
    try:
        client.zrem(_k(_ONLINE_ZSET_KEY), str(user_id))
    except RedisError as exc:
        _trip_circuit(exc)


def get_online_user_ids() -> Optional[Set[int]]:
    """Return active user IDs from Redis, or None if Redis is unavailable."""
    client = get_redis_client()
    if client is None:
        return None
    try:
        now = time.time()
        zkey = _k(_ONLINE_ZSET_KEY)
        pipe = client.pipeline()
        pipe.zremrangebyscore(zkey, "-inf", now)
        pipe.zrangebyscore(zkey, now, "+inf")
        _, members = pipe.execute()
        return {int(m) for m in members if str(m).isdigit()}
    except RedisError as exc:
        _trip_circuit(exc)
        return None


def get_online_users_count() -> Optional[int]:
    """Return active online user count from Redis, or None if unavailable."""
    client = get_redis_client()
    if client is None:
        return None
    try:
        now = time.time()
        zkey = _k(_ONLINE_ZSET_KEY)
        pipe = client.pipeline()
        pipe.zremrangebyscore(zkey, "-inf", now)
        pipe.zcard(zkey)
        _, count = pipe.execute()
        return int(count)
    except RedisError as exc:
        _trip_circuit(exc)
        return None


def _token_digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def revoke_token(token: str, ttl_seconds: int) -> None:
    if not token:
        return
    client = get_redis_client()
    if client is None:
        return
    try:
        client.setex(_k(f"revoked_jwt:{_token_digest(token)}"), max(60, int(ttl_seconds)), "1")
    except RedisError as exc:
        _trip_circuit(exc)


def is_token_revoked(token: str) -> bool:
    if not token:
        return False
    client = get_redis_client()
    if client is None:
        return False
    try:
        return bool(client.exists(_k(f"revoked_jwt:{_token_digest(token)}")))
    except RedisError as exc:
        _trip_circuit(exc)
        return False


_T = TypeVar("_T")


def cache_get_or_set(key: str, ttl_seconds: int, loader: Callable[[], _T]) -> _T:
    """Return cached JSON value for key, or compute via loader() and cache it."""
    cached = cache_get_json(key)
    if cached is not None:
        return cached
    value = loader()
    cache_set_json(key, value, ttl_seconds)
    return value


def get_redis_health() -> Dict[str, Any]:
    """Return live Redis connectivity and server statistics without raising."""
    safe_target = config.REDIS_URL.split("@")[-1] if config.REDIS_URL else None
    base: Dict[str, Any] = {
        "enabled": bool(config.REDIS_ENABLED),
        "connected": False,
        "mode": "disabled" if not config.REDIS_ENABLED else "fallback",
        "target": safe_target,
        "key_prefix": config.REDIS_KEY_PREFIX or "pp:",
        "ping_ms": None,
        "server_version": None,
        "used_memory_human": None,
        "prefixed_keys": None,
    }
    client = get_redis_client()
    if client is None:
        return base
    try:
        t0 = time.perf_counter()
        client.ping()
        ping_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        info = client.info(section="server")
        mem = client.info(section="memory")
        prefixed_keys = sum(1 for _ in client.scan_iter(match=f"{_k('*')}", count=200))
        base.update({
            "connected": True,
            "mode": "redis",
            "ping_ms": ping_ms,
            "server_version": info.get("redis_version"),
            "used_memory_human": mem.get("used_memory_human"),
            "prefixed_keys": prefixed_keys,
        })
    except RedisError as exc:
        _trip_circuit(exc)
        base["error"] = str(exc)
    return base


class RedisSession(CallbackDict, SessionMixin):
    """Server-side session backed by Redis."""

    def __init__(self, initial: Optional[Dict[str, Any]] = None, sid: Optional[str] = None, permanent: bool = False):
        def _on_update(obj: "RedisSession") -> None:
            obj.modified = True

        super().__init__(initial, _on_update)
        self.sid = sid
        self.modified = False
        if permanent:
            self.permanent = True


class RedisSessionInterface(SessionInterface):
    """Flask SessionInterface storing sessions in Redis with fail-open signed-cookie fallback."""

    salt = "redis-session"
    session_class = RedisSession

    def __init__(self, fallback: Optional[SessionInterface] = None):
        self.fallback = fallback or SecureCookieSessionInterface()

    def _get_signer(self, app: Any) -> Optional[URLSafeTimedSerializer]:
        if not getattr(app, "secret_key", None):
            return None
        return URLSafeTimedSerializer(app.secret_key, salt=self.salt)

    @staticmethod
    def _ttl_seconds(app: Any, session_obj: SessionMixin) -> int:
        if getattr(session_obj, "permanent", False):
            return max(60, int(app.permanent_session_lifetime.total_seconds()))
        return 86400

    def _save_to_fallback(self, app: Any, session_obj: SessionMixin, response: Any) -> None:
        fb = SecureCookieSession(dict(session_obj))
        fb.permanent = bool(getattr(session_obj, "permanent", False))
        fb.modified = True
        self.fallback.save_session(app, fb, response)

    def open_session(self, app: Any, request: Any) -> Optional[SessionMixin]:
        signer = self._get_signer(app)
        if signer is None:
            return None
        client = get_redis_client()
        if client is None:
            return self.fallback.open_session(app, request)

        cookie_val = request.cookies.get(self.get_cookie_name(app))
        if not cookie_val:
            return self.session_class(sid=uuid.uuid4().hex)

        max_age = max(60, int(app.permanent_session_lifetime.total_seconds()))
        try:
            raw_token = signer.loads(cookie_val, max_age=max_age)
            if isinstance(raw_token, str) and raw_token.startswith("r:"):
                sid = raw_token[2:]
                try:
                    raw_json = client.get(_k(f"session:{sid}"))
                except RedisError as exc:
                    _trip_circuit(exc)
                    return self.fallback.open_session(app, request)
                if raw_json is not None:
                    data = json.loads(raw_json)
                    if isinstance(data, dict):
                        is_perm = bool(data.pop("_permanent", False))
                        return self.session_class(data, sid=sid, permanent=is_perm)
                return self.session_class(sid=sid)
        except (BadSignature, TypeError, ValueError):
            pass

        # Seamlessly migrate an existing fallback SecureCookieSession when Redis comes online
        fb = self.fallback.open_session(app, request)
        if fb and len(fb) > 0:
            migrated = self.session_class(dict(fb), sid=uuid.uuid4().hex, permanent=bool(getattr(fb, "permanent", False)))
            migrated.modified = True
            return migrated
        return self.session_class(sid=uuid.uuid4().hex)

    def save_session(self, app: Any, session_obj: SessionMixin, response: Any) -> None:
        if not isinstance(session_obj, RedisSession):
            self.fallback.save_session(app, session_obj, response)
            return

        name = self.get_cookie_name(app)
        domain = self.get_cookie_domain(app)
        path = self.get_cookie_path(app)
        secure = self.get_cookie_secure(app)
        samesite = self.get_cookie_samesite(app)
        httponly = self.get_cookie_httponly(app)

        if session_obj.accessed:
            response.vary.add("Cookie")

        client = get_redis_client()
        if not session_obj:
            if session_obj.modified:
                if client is not None and session_obj.sid:
                    try:
                        client.delete(_k(f"session:{session_obj.sid}"))
                    except RedisError as exc:
                        _trip_circuit(exc)
                response.delete_cookie(
                    name, domain=domain, path=path, secure=secure, samesite=samesite, httponly=httponly
                )
                response.vary.add("Cookie")
            return

        if not self.should_set_cookie(app, session_obj):
            return

        signer = self._get_signer(app)
        if client is None or signer is None:
            self._save_to_fallback(app, session_obj, response)
            return

        sid = session_obj.sid or uuid.uuid4().hex
        payload = dict(session_obj)
        if getattr(session_obj, "permanent", False):
            payload["_permanent"] = True
        ttl = self._ttl_seconds(app, session_obj)

        try:
            client.setex(_k(f"session:{sid}"), ttl, json.dumps(payload, default=str))
        except (RedisError, TypeError, ValueError) as exc:
            if isinstance(exc, RedisError):
                _trip_circuit(exc)
            self._save_to_fallback(app, session_obj, response)
            return

        signed_sid = signer.dumps(f"r:{sid}")
        expires = self.get_expiration_time(app, session_obj)
        response.set_cookie(
            name,
            signed_sid,
            expires=expires,
            httponly=httponly,
            domain=domain,
            path=path,
            secure=secure,
            samesite=samesite,
        )
        response.vary.add("Cookie")


def check_rate_limit(bucket: str, limit: int, window_seconds: int) -> Tuple[bool, int]:
    """Atomic fixed-window rate limiter. Fails open if Redis is unavailable."""
    client = get_redis_client()
    if client is None:
        return True, 0
    try:
        rkey = _k(f"rl:{bucket}")
        current = int(client.incr(rkey))
        if current == 1:
            client.expire(rkey, max(1, int(window_seconds)))
        if current > limit:
            ttl = client.ttl(rkey)
            retry_after = int(ttl) if isinstance(ttl, int) and ttl > 0 else window_seconds
            return False, retry_after
        return True, 0
    except RedisError as exc:
        _trip_circuit(exc)
        return True, 0
