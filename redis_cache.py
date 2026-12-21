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
from typing import Any, Optional, Set, Tuple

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
