"""
backend/monitoring.py
Real-time application monitoring for Prime Properties (Flask + Passenger + cPanel/CloudLinux).

Clearly separates:
1. Project-level metrics (all Prime Properties Flask/Passenger workers + HTTP bandwidth)
2. Hosting-account metrics (cPanel UAPI / CloudLinux LVE limits when configured; otherwise Unavailable)
3. Total host-server hardware context (logical CPU cores & physical RAM; never mixed into project limits)
"""
import atexit
from datetime import datetime, timezone
import os
import re
import socket
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import text

try:
    import psutil
except ImportError:  # pragma: no cover
    psutil = None

try:
    import resource
except ImportError:  # pragma: no cover - Windows does not provide POSIX resource module
    resource = None

try:
    import pwd
except ImportError:  # pragma: no cover
    pwd = None

try:
    import requests
except ImportError:  # pragma: no cover
    requests = None

from config import config
from database import SessionLocal, engine
from models import AppBandwidthUsage
from redis_cache import cache_get_json, cache_set_json, get_online_users_count, get_redis_client


_HOSTNAME = socket.gethostname()
_MB = 1048576.0
_GB = 1073741824.0

_WORKER_TTL_SECONDS = 60
_CPU_SAMPLE_TTL_SECONDS = 600
_CPU_MIN_WINDOW_SECONDS = 1.5
_BW_DAILY_TTL_SECONDS = 60 * 86400
_BW_MONTHLY_TTL_SECONDS = 400 * 86400

_state_lock = threading.Lock()
_cpu_samples: Dict[int, Tuple[float, float, Optional[float]]] = {}
_mem_bw_pending: Dict[Tuple[str, str], List[int]] = {}
_last_db_flush_ts: float = 0.0
_apache_cache: Dict[str, Any] = {"ts": 0.0, "data": None}
_cpanel_cache: Dict[str, Any] = {"ts": 0.0, "data": None}

_APACHE_LOG_RE = re.compile(
    r'\[(\d{2}/[A-Za-z]{3}/\d{4}):[^\]]+\]\s+"[A-Z]+\s+([^\s"]+)[^"]*"\s+\d{3}\s+(\d+|-)'
)


def _norm_path(p: Optional[str]) -> str:
    return os.path.normcase(os.path.abspath(p)) if p else ""


_BACKEND_DIR_NORM = _norm_path(config.BACKEND_DIR)
_PROJECT_ROOT_NORM = _norm_path(config.PROJECT_ROOT)


def _current_uid() -> Optional[int]:
    return os.getuid() if hasattr(os, "getuid") else None


def _current_username() -> str:
    uid = _current_uid()
    if pwd is not None and uid is not None:
        try:
            return pwd.getpwuid(uid).pw_name
        except Exception:
            pass
    return os.getenv("USER") or os.getenv("USERNAME") or ""


def _read_self_cpu_total_s() -> Optional[float]:
    if psutil is not None:
        try:
            ct = psutil.Process(os.getpid()).cpu_times()
            return float(ct.user + ct.system)
        except Exception:
            pass
    if resource is not None:
        try:
            ru = resource.getrusage(resource.RUSAGE_SELF)
            return float(ru.ru_utime + ru.ru_stime)
        except Exception:
            pass
    return None


def _init_self_cpu_baseline() -> None:
    cpu_total = _read_self_cpu_total_s()
    if cpu_total is not None:
        with _state_lock:
            _cpu_samples[os.getpid()] = (cpu_total, time.monotonic(), None)


_init_self_cpu_baseline()


def _is_project_worker(pid: int, cmdline: List[str], cwd: Optional[str], proc_uid: Optional[int], curr_uid: Optional[int]) -> bool:
    if pid == os.getpid():
        return True
    if curr_uid is not None and proc_uid is not None and proc_uid != curr_uid:
        return False

    norm_cwd = _norm_path(cwd)
    joined_cmd = " ".join(_norm_path(arg) if (os.path.sep in arg or "/" in arg) else arg.lower() for arg in cmdline)
    if norm_cwd and (_BACKEND_DIR_NORM == norm_cwd or _PROJECT_ROOT_NORM == norm_cwd):
        return any(tok in joined_cmd for tok in ("python", "passenger", "app.py", "passenger_wsgi"))

    markers = [m for m in (_BACKEND_DIR_NORM, "passenger_wsgi", "pp_backend", "prime project\\backend\\app.py", "prime project/backend/app.py") if m]
    return any(marker in joined_cmd for marker in markers)


def _redis_key(suffix: str) -> str:
    prefix = config.REDIS_KEY_PREFIX or "pp:"
    return suffix if suffix.startswith(prefix) else f"{prefix}{suffix}"


def _pid_alive_on_host(pid: int) -> bool:
    if psutil is not None:
        try:
            return psutil.pid_exists(pid)
        except Exception:
            pass
    if hasattr(os, "kill"):
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    return pid == os.getpid()


def _publish_worker_heartbeat(worker: Dict[str, Any]) -> None:
    client = get_redis_client()
    if client is None:
        return
    try:
        import json

        key = _redis_key(f"metrics:worker:{worker['pid']}")
        payload = {
            "pid": worker["pid"],
            "host": _HOSTNAME,
            "cpu_total_s": worker["cpu_total_s"],
            "rss_bytes": worker["rss_bytes"],
            "threads": worker["threads"],
            "sockets": worker["sockets"],
            "updated_at": time.time(),
        }
        client.setex(key, _WORKER_TTL_SECONDS, json.dumps(payload))
    except Exception:
        pass


def _collect_live_workers() -> Tuple[Dict[int, Dict[str, Any]], bool]:
    """Return {pid: snapshot} for matching workers on this host, plus psutil availability."""
    workers: Dict[int, Dict[str, Any]] = {}
    curr_uid = _current_uid()

    if psutil is not None:
        try:
            for proc in psutil.process_iter(["pid", "uids", "cmdline", "cwd"]):
                try:
                    info = proc.info
                    pid = int(info["pid"])
                    uids = info.get("uids")
                    proc_uid = uids.real if uids is not None else None
                    cmdline = info.get("cmdline") or []
                    cwd = info.get("cwd")
                    if not _is_project_worker(pid, cmdline, cwd, proc_uid, curr_uid):
                        continue

                    cpu_total_s = None
                    try:
                        ct = proc.cpu_times()
                        cpu_total_s = float(ct.user + ct.system)
                    except (psutil.AccessDenied, psutil.NoSuchProcess, OSError):
                        if pid == os.getpid():
                            cpu_total_s = _read_self_cpu_total_s()

                    rss_bytes = None
                    try:
                        rss_bytes = int(proc.memory_info().rss)
                    except (psutil.AccessDenied, psutil.NoSuchProcess, OSError):
                        pass

                    threads = None
                    try:
                        threads = int(proc.num_threads())
                    except (psutil.AccessDenied, psutil.NoSuchProcess, OSError):
                        pass

                    sockets = None
                    try:
                        conns = proc.connections()
                        sockets = len(conns) if conns is not None else 0
                    except (psutil.AccessDenied, psutil.NoSuchProcess, OSError):
                        sockets = None

                    workers[pid] = {
                        "pid": pid,
                        "cpu_total_s": cpu_total_s,
                        "rss_bytes": rss_bytes,
                        "threads": threads,
                        "sockets": sockets,
                    }
                except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                    continue
        except Exception:
            pass

    if os.getpid() not in workers:
        cpu_self = _read_self_cpu_total_s()
        rss_self = None
        threads_self = None
        sockets_self = None
        if psutil is not None:
            try:
                p = psutil.Process(os.getpid())
                rss_self = int(p.memory_info().rss)
                threads_self = int(p.num_threads())
                try:
                    sockets_self = len(p.connections())
                except Exception:
                    sockets_self = None
            except Exception:
                pass
        workers[os.getpid()] = {
            "pid": os.getpid(),
            "cpu_total_s": cpu_self,
            "rss_bytes": rss_self,
            "threads": threads_self,
            "sockets": sockets_self,
        }

    if os.getpid() in workers:
        _publish_worker_heartbeat(workers[os.getpid()])

    # Merge any sibling workers reported via Redis if process_iter missed them
    client = get_redis_client()
    if client is not None:
        try:
            import json

            pattern = _redis_key("metrics:worker:*")
            for k in client.scan_iter(match=pattern, count=50):
                raw = client.get(k)
                if not raw:
                    continue
                item = json.loads(raw)
                pid = int(item.get("pid", 0))
                if not pid or pid in workers:
                    continue
                if item.get("host") == _HOSTNAME and not _pid_alive_on_host(pid):
                    client.delete(k)
                    continue
                workers[pid] = {
                    "pid": pid,
                    "cpu_total_s": item.get("cpu_total_s"),
                    "rss_bytes": item.get("rss_bytes"),
                    "threads": item.get("threads"),
                    "sockets": item.get("sockets"),
                }
        except Exception:
            pass

    return workers, (psutil is not None or resource is not None)


def _compute_worker_cpu_percent(pid: int, cpu_total_s: Optional[float], now_mono: float) -> Optional[float]:
    if cpu_total_s is None:
        return None

    client = get_redis_client()
    prev: Optional[Tuple[float, float, Optional[float]]] = None
    redis_key = _redis_key(f"metrics:cpu:{_HOSTNAME}:{pid}")

    if client is not None:
        try:
            import json

            raw = client.get(redis_key)
            if raw:
                d = json.loads(raw)
                prev = (float(d["cpu"]), float(d["ts"]), float(d["pct"]) if d.get("pct") is not None else None)
        except Exception:
            prev = None

    if prev is None:
        with _state_lock:
            prev = _cpu_samples.get(pid)

    if prev is None:
        new_sample = (cpu_total_s, now_mono, None)
        with _state_lock:
            _cpu_samples[pid] = new_sample
        if client is not None:
            try:
                import json

                client.setex(redis_key, _CPU_SAMPLE_TTL_SECONDS, json.dumps({"cpu": cpu_total_s, "ts": now_mono, "pct": None}))
            except Exception:
                pass
        return None

    prev_cpu, prev_ts, last_pct = prev
    dt = now_mono - prev_ts
    dcpu = cpu_total_s - prev_cpu

    if dcpu < 0 or dt < 0:
        # PID reused or clock reset
        new_sample = (cpu_total_s, now_mono, None)
        with _state_lock:
            _cpu_samples[pid] = new_sample
        if client is not None:
            try:
                import json

                client.setex(redis_key, _CPU_SAMPLE_TTL_SECONDS, json.dumps({"cpu": cpu_total_s, "ts": now_mono, "pct": None}))
            except Exception:
                pass
        return None

    if dt >= _CPU_MIN_WINDOW_SECONDS:
        pct = max(0.0, (dcpu / dt) * 100.0)
        with _state_lock:
            _cpu_samples[pid] = (cpu_total_s, now_mono, pct)
        if client is not None:
            try:
                import json

                client.setex(redis_key, _CPU_SAMPLE_TTL_SECONDS, json.dumps({"cpu": cpu_total_s, "ts": now_mono, "pct": pct}))
            except Exception:
                pass
        return pct

    return last_pct


def calculate_request_bytes(req: Any) -> int:
    """Measure incoming HTTP request size (request line + headers + body bytes)."""
    try:
        full_path = (req.full_path or req.path or "/").rstrip("?")
        req_line = f"{req.method} {full_path} HTTP/1.1\r\n"
        total = len(req_line.encode("utf-8", "ignore"))
        for k, v in req.headers.items():
            total += len(str(k).encode("latin-1", "ignore")) + len(str(v).encode("latin-1", "ignore")) + 4
        total += 2  # trailing CRLF

        if req.content_length is not None:
            total += max(0, int(req.content_length))
        elif req.method in ("POST", "PUT", "PATCH") and "chunked" in (req.environ.get("HTTP_TRANSFER_ENCODING", "") or "").lower():
            total += len(req.get_data(cache=True) or b"")
        return total
    except Exception:
        return 0


def calculate_response_bytes(resp: Any) -> int:
    """Measure outgoing HTTP response size (status line + headers + body bytes)."""
    try:
        status_line = f"HTTP/1.1 {resp.status}\r\n"
        total = len(status_line.encode("utf-8", "ignore"))
        for k, v in resp.headers.items():
            total += len(str(k).encode("latin-1", "ignore")) + len(str(v).encode("latin-1", "ignore")) + 4
        total += 2  # trailing CRLF

        if not getattr(resp, "direct_passthrough", False):
            total += len(resp.get_data() or b"")
        else:
            cl = resp.calculate_content_length()
            if cl is None:
                raw_cl = resp.headers.get("Content-Length")
                cl = int(raw_cl) if raw_cl and str(raw_cl).isdigit() else 0
            total += max(0, int(cl))
        return total
    except Exception:
        return 0


def _db_upsert_bandwidth(deltas: Dict[Tuple[str, str], Tuple[int, int, int]]) -> bool:
    """Atomically increment daily and monthly rows in MySQL or SQLite."""
    if not deltas:
        return True
    db = SessionLocal()
    try:
        dialect = engine.dialect.name
        if dialect == "mysql":
            stmt = text(
                """
                INSERT INTO app_bandwidth_usage
                    (period_type, period_key, scope, bytes_sent, bytes_received, request_count)
                VALUES
                    (:ptype, :pkey, :scope, :bsent, :brecv, :reqs)
                ON DUPLICATE KEY UPDATE
                    bytes_sent = bytes_sent + VALUES(bytes_sent),
                    bytes_received = bytes_received + VALUES(bytes_received),
                    request_count = request_count + VALUES(request_count),
                    updated_at = CURRENT_TIMESTAMP
                """
            )
            for (ptype, pkey), (bsent, brecv, reqs) in deltas.items():
                if bsent or brecv or reqs:
                    db.execute(
                        stmt,
                        {"ptype": ptype, "pkey": pkey, "scope": "flask_http", "bsent": int(bsent), "brecv": int(brecv), "reqs": int(reqs)},
                    )
        else:
            stmt = text(
                """
                INSERT INTO app_bandwidth_usage
                    (period_type, period_key, scope, bytes_sent, bytes_received, request_count)
                VALUES
                    (:ptype, :pkey, :scope, :bsent, :brecv, :reqs)
                ON CONFLICT(period_type, period_key, scope) DO UPDATE SET
                    bytes_sent = bytes_sent + excluded.bytes_sent,
                    bytes_received = bytes_received + excluded.bytes_received,
                    request_count = request_count + excluded.request_count,
                    updated_at = CURRENT_TIMESTAMP
                """
            )
            for (ptype, pkey), (bsent, brecv, reqs) in deltas.items():
                if bsent or brecv or reqs:
                    db.execute(
                        stmt,
                        {"ptype": ptype, "pkey": pkey, "scope": "flask_http", "bsent": int(bsent), "brecv": int(brecv), "reqs": int(reqs)},
                    )
        db.commit()
        return True
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
        return False
    finally:
        db.close()


def _hydrate_redis_period_from_db(client: Any, ptype: str, pkey: str) -> None:
    """Seed Redis totals once from MySQL/SQLite if Redis was restarted or empty."""
    init_key = _redis_key(f"bw:init:{ptype}:{pkey}")
    totals_key = _redis_key(f"bw:totals:{ptype}:{pkey}")
    try:
        if not client.set(init_key, "1", nx=True, ex=_BW_DAILY_TTL_SECONDS if ptype == "daily" else _BW_MONTHLY_TTL_SECONDS):
            return
        if client.exists(totals_key):
            return
    except Exception:
        return

    db = SessionLocal()
    try:
        row = (
            db.query(AppBandwidthUsage)
            .filter(
                AppBandwidthUsage.period_type == ptype,
                AppBandwidthUsage.period_key == pkey,
                AppBandwidthUsage.scope == "flask_http",
            )
            .first()
        )
        if row:
            ttl = _BW_DAILY_TTL_SECONDS if ptype == "daily" else _BW_MONTHLY_TTL_SECONDS
            pipe = client.pipeline()
            pipe.hincrby(totals_key, "bytes_sent", int(row.bytes_sent or 0))
            pipe.hincrby(totals_key, "bytes_received", int(row.bytes_received or 0))
            pipe.hincrby(totals_key, "request_count", int(row.request_count or 0))
            pipe.expire(totals_key, ttl)
            pipe.execute()
    except Exception:
        pass
    finally:
        db.close()


def flush_bandwidth_to_db(force: bool = False) -> None:
    """Flush buffered memory or Redis dirty bandwidth deltas to persistent SQL storage."""
    global _last_db_flush_ts
    now = time.monotonic()
    with _state_lock:
        if not force and (now - _last_db_flush_ts) < max(1, config.APP_MONITORING_FLUSH_SECONDS):
            return
        mem_snapshot = {k: (v[0], v[1], v[2]) for k, v in _mem_bw_pending.items() if (v[0] or v[1] or v[2])}
        _mem_bw_pending.clear()
        _last_db_flush_ts = now

    if mem_snapshot and not _db_upsert_bandwidth(mem_snapshot):
        with _state_lock:
            for k, (bs, br, rc) in mem_snapshot.items():
                cur = _mem_bw_pending.setdefault(k, [0, 0, 0])
                cur[0] += bs
                cur[1] += br
                cur[2] += rc

    client = get_redis_client()
    if client is not None:
        redis_deltas: Dict[Tuple[str, str], Tuple[int, int, int]] = {}
        try:
            pattern = _redis_key("bw:dirty:*")
            for k in client.scan_iter(match=pattern, count=50):
                parts = str(k).split(":")
                if len(parts) < 4:
                    continue
                ptype, pkey = parts[-2], parts[-1]
                raw = client.hgetall(k)
                if not raw:
                    continue
                bs = int(raw.get("bytes_sent", 0) or 0)
                br = int(raw.get("bytes_received", 0) or 0)
                rc = int(raw.get("request_count", 0) or 0)
                if not (bs or br or rc):
                    continue
                pipe = client.pipeline()
                pipe.hincrby(k, "bytes_sent", -bs)
                pipe.hincrby(k, "bytes_received", -br)
                pipe.hincrby(k, "request_count", -rc)
                pipe.execute()
                redis_deltas[(ptype, pkey)] = (bs, br, rc)
        except Exception:
            redis_deltas = {}

        if redis_deltas and not _db_upsert_bandwidth(redis_deltas):
            try:
                for (ptype, pkey), (bs, br, rc) in redis_deltas.items():
                    dk = _redis_key(f"bw:dirty:{ptype}:{pkey}")
                    pipe = client.pipeline()
                    pipe.hincrby(dk, "bytes_sent", bs)
                    pipe.hincrby(dk, "bytes_received", br)
                    pipe.hincrby(dk, "request_count", rc)
                    pipe.execute()
            except Exception:
                pass


atexit.register(lambda: flush_bandwidth_to_db(force=True))


def record_http_bandwidth(bytes_sent: int, bytes_received: int) -> None:
    """Record incoming/outgoing HTTP bytes for daily & monthly totals."""
    bs = max(0, int(bytes_sent))
    br = max(0, int(bytes_received))
    now_dt = datetime.now()
    periods = (("daily", now_dt.strftime("%Y-%m-%d")), ("monthly", now_dt.strftime("%Y-%m")))

    client = get_redis_client()
    if client is not None:
        try:
            for ptype, pkey in periods:
                _hydrate_redis_period_from_db(client, ptype, pkey)
                ttl = _BW_DAILY_TTL_SECONDS if ptype == "daily" else _BW_MONTHLY_TTL_SECONDS
                tkey = _redis_key(f"bw:totals:{ptype}:{pkey}")
                dkey = _redis_key(f"bw:dirty:{ptype}:{pkey}")
                pipe = client.pipeline()
                pipe.hincrby(tkey, "bytes_sent", bs)
                pipe.hincrby(tkey, "bytes_received", br)
                pipe.hincrby(tkey, "request_count", 1)
                pipe.expire(tkey, ttl)
                pipe.hincrby(dkey, "bytes_sent", bs)
                pipe.hincrby(dkey, "bytes_received", br)
                pipe.hincrby(dkey, "request_count", 1)
                pipe.expire(dkey, ttl)
                pipe.execute()
            flush_bandwidth_to_db(force=False)
            return
        except Exception:
            pass

    should_flush = False
    with _state_lock:
        for p in periods:
            cur = _mem_bw_pending.setdefault(p, [0, 0, 0])
            cur[0] += bs
            cur[1] += br
            cur[2] += 1
            if cur[2] >= 25:
                should_flush = True
        if (time.monotonic() - _last_db_flush_ts) >= max(1, config.APP_MONITORING_FLUSH_SECONDS):
            should_flush = True
    if should_flush:
        flush_bandwidth_to_db(force=True)


def _format_bw_period(bytes_sent: int, bytes_received: int, requests_cnt: int) -> Dict[str, Any]:
    return {
        "bytes_sent": bytes_sent,
        "bytes_received": bytes_received,
        "sent_mb": round(bytes_sent / _MB, 2),
        "recv_mb": round(bytes_received / _MB, 2),
        "total_mb": round((bytes_sent + bytes_received) / _MB, 2),
        "requests": requests_cnt,
    }


def _get_flask_http_bandwidth() -> Tuple[Dict[str, Any], str]:
    flush_bandwidth_to_db(force=True)
    now_dt = datetime.now()
    today_key = now_dt.strftime("%Y-%m-%d")
    month_key = now_dt.strftime("%Y-%m")

    client = get_redis_client()
    if client is not None:
        try:
            _hydrate_redis_period_from_db(client, "daily", today_key)
            _hydrate_redis_period_from_db(client, "monthly", month_key)
            d_raw = client.hgetall(_redis_key(f"bw:totals:daily:{today_key}")) or {}
            m_raw = client.hgetall(_redis_key(f"bw:totals:monthly:{month_key}")) or {}
            return {
                "today": _format_bw_period(int(d_raw.get("bytes_sent", 0) or 0), int(d_raw.get("bytes_received", 0) or 0), int(d_raw.get("request_count", 0) or 0)),
                "month": _format_bw_period(int(m_raw.get("bytes_sent", 0) or 0), int(m_raw.get("bytes_received", 0) or 0), int(m_raw.get("request_count", 0) or 0)),
                "status": "ok",
            }, "redis+sql"
        except Exception:
            pass

    db = SessionLocal()
    try:
        rows = (
            db.query(AppBandwidthUsage)
            .filter(
                AppBandwidthUsage.scope == "flask_http",
                ((AppBandwidthUsage.period_type == "daily") & (AppBandwidthUsage.period_key == today_key))
                | ((AppBandwidthUsage.period_type == "monthly") & (AppBandwidthUsage.period_key == month_key)),
            )
            .all()
        )
        by_key = {(r.period_type, r.period_key): r for r in rows}
        d_row = by_key.get(("daily", today_key))
        m_row = by_key.get(("monthly", month_key))

        with _state_lock:
            d_mem = _mem_bw_pending.get(("daily", today_key), [0, 0, 0])
            m_mem = _mem_bw_pending.get(("monthly", month_key), [0, 0, 0])

        d_sent = int(d_row.bytes_sent if d_row else 0) + d_mem[0]
        d_recv = int(d_row.bytes_received if d_row else 0) + d_mem[1]
        d_reqs = int(d_row.request_count if d_row else 0) + d_mem[2]

        m_sent = int(m_row.bytes_sent if m_row else 0) + m_mem[0]
        m_recv = int(m_row.bytes_received if m_row else 0) + m_mem[1]
        m_reqs = int(m_row.request_count if m_row else 0) + m_mem[2]

        return {
            "today": _format_bw_period(d_sent, d_recv, d_reqs),
            "month": _format_bw_period(m_sent, m_recv, m_reqs),
            "status": "ok",
        }, ("sql" if engine.dialect.name == "mysql" else "sqlite")
    except Exception as exc:
        return {
            "today": {"sent_mb": None, "recv_mb": None, "total_mb": None, "requests": None},
            "month": {"sent_mb": None, "recv_mb": None, "total_mb": None, "requests": None},
            "status": "unavailable",
            "reason": f"Database bandwidth read failed: {exc}",
        }, "memory"
    finally:
        db.close()


def _candidate_apache_logs() -> List[str]:
    if config.APACHE_LOG_PATHS:
        return [p.strip() for p in config.APACHE_LOG_PATHS.split(",") if p.strip()]

    domain = (config.PUBLIC_DOMAIN or "").split(":")[0].strip()
    if not domain:
        return []
    user = _current_username()
    home = os.path.expanduser("~")
    candidates = [
        os.path.join(home, "access-logs", f"{domain}-ssl_log"),
        os.path.join(home, "access-logs", domain),
    ]
    if user:
        candidates.extend([
            f"/usr/local/apache/domlogs/{user}/{domain}-ssl_log",
            f"/usr/local/apache/domlogs/{user}/{domain}",
        ])
    candidates.extend([
        f"/usr/local/apache/domlogs/{domain}-ssl_log",
        f"/usr/local/apache/domlogs/{domain}",
    ])
    return candidates


def _get_apache_static_bandwidth() -> Dict[str, Any]:
    now_mono = time.monotonic()
    with _state_lock:
        if _apache_cache["data"] is not None and (now_mono - _apache_cache["ts"]) < 60.0:
            return _apache_cache["data"]

    if (cached := cache_get_json("metrics:apache_static")) is not None:
        with _state_lock:
            _apache_cache["ts"] = now_mono
            _apache_cache["data"] = cached
        return cached

    seen_real: set = set()
    readable_files: List[str] = []
    for cand in _candidate_apache_logs():
        try:
            if os.path.isfile(cand) and os.access(cand, os.R_OK):
                real = os.path.realpath(cand)
                if real not in seen_real:
                    seen_real.add(real)
                    readable_files.append(real)
        except OSError:
            continue

    if not readable_files:
        result = {
            "status": "unavailable",
            "reason": "Apache domlogs are not accessible under current cPanel/CageFS permissions",
            "today": {"sent_mb": None, "recv_mb": None, "requests": None},
            "month": {"sent_mb": None, "recv_mb": None, "requests": None},
        }
        with _state_lock:
            _apache_cache["ts"] = now_mono
            _apache_cache["data"] = result
        return result

    now_dt = datetime.now()
    today_apache = now_dt.strftime("%d/%b/%Y")
    month_apache = now_dt.strftime("/%b/%Y")
    today_sent = 0
    today_reqs = 0
    month_sent = 0
    month_reqs = 0

    try:
        for path in readable_files:
            with open(path, "r", encoding="utf-8", errors="ignore") as fh:
                for line in fh:
                    m = _APACHE_LOG_RE.search(line)
                    if not m:
                        continue
                    date_str, req_path, size_str = m.groups()
                    if req_path.startswith("/api/"):
                        continue  # Already measured by Flask middleware
                    if not date_str.endswith(month_apache):
                        continue
                    b = int(size_str) if size_str != "-" else 0
                    month_sent += b
                    month_reqs += 1
                    if date_str == today_apache:
                        today_sent += b
                        today_reqs += 1

        result = {
            "status": "ok",
            "note": "Outgoing static bytes from readable Apache domlogs (incoming bytes unavailable without mod_logio)",
            "today": {"sent_mb": round(today_sent / _MB, 2), "recv_mb": None, "requests": today_reqs},
            "month": {"sent_mb": round(month_sent / _MB, 2), "recv_mb": None, "requests": month_reqs},
        }
    except Exception as exc:
        result = {
            "status": "unavailable",
            "reason": f"Could not parse Apache domlogs: {exc}",
            "today": {"sent_mb": None, "recv_mb": None, "requests": None},
            "month": {"sent_mb": None, "recv_mb": None, "requests": None},
        }

    cache_set_json("metrics:apache_static", result, 60)
    with _state_lock:
        _apache_cache["ts"] = now_mono
        _apache_cache["data"] = result
    return result


def _read_cgroup_limits(host_total_bytes: Optional[int]) -> Tuple[Optional[float], Optional[float]]:
    """Read Linux cgroup CPU quota (%) and memory limit (MB) if strictly container-scoped."""
    if os.name != "posix":
        return None, None

    cpu_limit_pct: Optional[float] = None
    mem_limit_mb: Optional[float] = None

    # cgroup v2 cpu.max ("<quota> <period>") or v1 cpu.cfs_quota_us / cpu.cfs_period_us
    try:
        if os.path.isfile("/sys/fs/cgroup/cpu.max"):
            raw = open("/sys/fs/cgroup/cpu.max", "r", encoding="utf-8").read().strip().split()
            if len(raw) == 2 and raw[0] != "max":
                q, p = int(raw[0]), int(raw[1])
                if q > 0 and p > 0:
                    cpu_limit_pct = round((q / p) * 100.0, 2)
        elif os.path.isfile("/sys/fs/cgroup/cpu/cpu.cfs_quota_us") and os.path.isfile("/sys/fs/cgroup/cpu/cpu.cfs_period_us"):
            q = int(open("/sys/fs/cgroup/cpu/cpu.cfs_quota_us", "r", encoding="utf-8").read().strip())
            p = int(open("/sys/fs/cgroup/cpu/cpu.cfs_period_us", "r", encoding="utf-8").read().strip())
            if q > 0 and p > 0:
                cpu_limit_pct = round((q / p) * 100.0, 2)
    except Exception:
        cpu_limit_pct = None

    # cgroup memory limit only counts if strictly less than host physical RAM
    try:
        limit_bytes: Optional[int] = None
        if os.path.isfile("/sys/fs/cgroup/memory.max"):
            raw = open("/sys/fs/cgroup/memory.max", "r", encoding="utf-8").read().strip()
            if raw.isdigit():
                limit_bytes = int(raw)
        elif os.path.isfile("/sys/fs/cgroup/memory/memory.limit_in_bytes"):
            raw = open("/sys/fs/cgroup/memory/memory.limit_in_bytes", "r", encoding="utf-8").read().strip()
            if raw.isdigit():
                limit_bytes = int(raw)
        if limit_bytes and limit_bytes > 0:
            if host_total_bytes is None or limit_bytes < int(host_total_bytes * 0.95):
                mem_limit_mb = round(limit_bytes / _MB, 2)
    except Exception:
        mem_limit_mb = None

    return cpu_limit_pct, mem_limit_mb


def _parse_cpanel_number(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val)
    m = re.search(r"([0-9]+(?:\.[0-9]+)?)", str(val).replace(",", ""))
    return float(m.group(1)) if m else None


def _get_hosting_account_metrics(host_total_bytes: Optional[int]) -> Dict[str, Any]:
    now_mono = time.monotonic()
    with _state_lock:
        if _cpanel_cache["data"] is not None and (now_mono - _cpanel_cache["ts"]) < 60.0:
            return _cpanel_cache["data"]

    if (cached := cache_get_json("metrics:hosting_account")) is not None:
        with _state_lock:
            _cpanel_cache["ts"] = now_mono
            _cpanel_cache["data"] = cached
        return cached

    if config.CPANEL_HOST and config.CPANEL_USER and config.CPANEL_API_TOKEN and requests is not None:
        headers = {"Authorization": f"cpanel {config.CPANEL_USER}:{config.CPANEL_API_TOKEN}"}
        base = f"https://{config.CPANEL_HOST}:{config.CPANEL_PORT}/execute"
        cpu_used = cpu_lim = mem_used = mem_lim = bw_month = None
        try:
            r_lve = requests.get(f"{base}/ResourceUsage/get_usages", headers=headers, timeout=3.0, verify=config.CPANEL_VERIFY_SSL)
            if r_lve.ok:
                data = r_lve.json() or {}
                for entry in data.get("data") or []:
                    eid = str(entry.get("id", "")).lower()
                    u_val = _parse_cpanel_number(entry.get("usage"))
                    l_val = _parse_cpanel_number(entry.get("maximum"))
                    if "cpu" in eid:
                        cpu_used, cpu_lim = u_val, l_val
                    elif "pmem" in eid or "mem" in eid:
                        # UAPI ResourceUsage reports memory in bytes or MB depending on version
                        if u_val is not None and u_val > 1048576:
                            u_val = round(u_val / _MB, 2)
                        if l_val is not None and l_val > 1048576:
                            l_val = round(l_val / _MB, 2)
                        mem_used, mem_lim = u_val, l_val

            r_bw = requests.get(f"{base}/StatsBar/get_stats", params={"display": "bandwidthusage"}, headers=headers, timeout=3.0, verify=config.CPANEL_VERIFY_SSL)
            if r_bw.ok:
                bdata = (r_bw.json() or {}).get("data") or []
                for item in bdata:
                    if "bandwidth" in str(item.get("id", "")).lower():
                        raw_count = item.get("count") or item.get("value")
                        units = str(item.get("units", "")).upper()
                        num = _parse_cpanel_number(raw_count)
                        if num is not None:
                            if "GB" in units:
                                bw_month = round(num * 1024.0, 2)
                            elif "KB" in units:
                                bw_month = round(num / 1024.0, 2)
                            else:
                                bw_month = round(num, 2)

            result = {
                "source": "cpanel_uapi",
                "status": "ok" if any(x is not None for x in (cpu_used, cpu_lim, mem_used, mem_lim, bw_month)) else "unavailable",
                "cpu_usage_percent": cpu_used,
                "cpu_limit_percent": cpu_lim,
                "memory_used_mb": mem_used,
                "memory_limit_mb": mem_lim,
                "bandwidth_month_mb": bw_month,
                "reason": None if any(x is not None for x in (cpu_used, cpu_lim, mem_used, mem_lim, bw_month)) else "cPanel UAPI returned no resource usage fields",
            }
            cache_set_json("metrics:hosting_account", result, 60)
            with _state_lock:
                _cpanel_cache["ts"] = now_mono
                _cpanel_cache["data"] = result
            return result
        except Exception as exc:
            result = {
                "source": "cpanel_uapi",
                "status": "unavailable",
                "cpu_usage_percent": None,
                "cpu_limit_percent": None,
                "memory_used_mb": None,
                "memory_limit_mb": None,
                "bandwidth_month_mb": None,
                "reason": f"cPanel UAPI unreachable: {exc}",
            }
            with _state_lock:
                _cpanel_cache["ts"] = now_mono
                _cpanel_cache["data"] = result
            return result

    cg_cpu_lim, cg_mem_lim = _read_cgroup_limits(host_total_bytes)
    has_cg = cg_cpu_lim is not None or cg_mem_lim is not None
    result = {
        "source": "cgroup" if has_cg else "unavailable",
        "status": "partial" if has_cg else "unavailable",
        "cpu_usage_percent": None,
        "cpu_limit_percent": cg_cpu_lim,
        "memory_used_mb": None,
        "memory_limit_mb": cg_mem_lim,
        "bandwidth_month_mb": None,
        "reason": None if has_cg else "Requires cPanel API token (CPANEL_HOST, CPANEL_USER, CPANEL_API_TOKEN)",
    }
    with _state_lock:
        _cpanel_cache["ts"] = now_mono
        _cpanel_cache["data"] = result
    return result


def collect_all_metrics(online_users_fallback: Optional[int] = None) -> Dict[str, Any]:
    """Assemble project-level, hosting-account, and host-server hardware context."""
    now_mono = time.monotonic()
    workers, cpu_supported = _collect_live_workers()

    cpu_vals: List[float] = []
    rss_sum = 0
    rss_known = False
    threads_sum = 0
    threads_known = False
    sockets_sum = 0
    sockets_known = False

    for pid, w in workers.items():
        pct = _compute_worker_cpu_percent(pid, w.get("cpu_total_s"), now_mono)
        if pct is not None:
            cpu_vals.append(pct)
        if w.get("rss_bytes") is not None:
            rss_sum += int(w["rss_bytes"])
            rss_known = True
        if w.get("threads") is not None:
            threads_sum += int(w["threads"])
            threads_known = True
        if w.get("sockets") is not None:
            sockets_sum += int(w["sockets"])
            sockets_known = True

    if cpu_vals:
        cpu_payload = {"usage_percent": round(sum(cpu_vals), 2), "unit": "vcpu_percent", "status": "ok"}
    elif cpu_supported:
        cpu_payload = {"usage_percent": None, "unit": "vcpu_percent", "status": "calibrating"}
    else:
        cpu_payload = {"usage_percent": None, "unit": "vcpu_percent", "status": "unavailable"}

    flask_bw, storage_backend = _get_flask_http_bandwidth()
    apache_bw = _get_apache_static_bandwidth()

    online_users = get_online_users_count()
    if online_users is None:
        online_users = online_users_fallback

    host_cores: Optional[int] = None
    host_total_bytes: Optional[int] = None
    host_total_gb: Optional[float] = None
    if psutil is not None:
        try:
            host_cores = psutil.cpu_count()
        except Exception:
            host_cores = None
        try:
            host_total_bytes = int(psutil.virtual_memory().total)
            host_total_gb = round(host_total_bytes / _GB, 2)
        except Exception:
            host_total_bytes = None
            host_total_gb = None

    hosting_account = _get_hosting_account_metrics(host_total_bytes)

    return {
        "collected_at": datetime.now(timezone.utc).isoformat(),
        "domain": config.PUBLIC_DOMAIN,
        "storage_backend": storage_backend,
        "project": {
            "workers": {
                "count": len(workers),
                "pids": sorted(workers.keys()),
                "threads": threads_sum if threads_known else None,
            },
            "cpu": cpu_payload,
            "memory": {
                "rss_mb": round(rss_sum / _MB, 2) if rss_known else None,
                "status": "ok" if rss_known else "unavailable",
            },
            "connections": {
                "worker_sockets": sockets_sum if sockets_known else None,
                "online_users": online_users,
                "status": "ok" if (sockets_known or online_users is not None) else "unavailable",
            },
            "bandwidth": {
                "flask_http": flask_bw,
                "apache_static": apache_bw,
            },
        },
        "hosting_account": hosting_account,
        "host_server": {
            "hardware_cores": host_cores,
            "total_memory_gb": host_total_gb,
            "note": "Shared host hardware only; not your project allocation",
        },
    }
