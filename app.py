# Prime Property Platform - Pure Flask WSGI Web Application
import hashlib, json, math, os, random, re, sys, time, traceback, uuid, bcrypt
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Optional
from flask import Flask, g, jsonify, make_response, request, send_from_directory, session
from flask_cors import CORS
from jose import JWTError, jwt
from sqlalchemy import desc, func, inspect as sa_inspect, or_, text
from sqlalchemy.orm import Session, selectinload
from werkzeug.exceptions import HTTPException as WerkzeugHTTPException
for p in (os.path.dirname(os.path.abspath(__file__)), os.path.dirname(os.path.dirname(os.path.abspath(__file__)))): (sys.path.insert(0, p) if p not in sys.path else None)
from config import config
from database import Base, SessionLocal, engine
from models import AppBandwidthUsage, Client, ConsultantProfile, Consultation, ConsultationRequest, Lead, Property, PropertyImage, Service, ServiceRequest, User, UserSession, VisitorInfo
from monitoring import calculate_request_bytes, calculate_response_bytes, collect_all_metrics, record_http_bandwidth
from redis_cache import (
    RedisSessionInterface,
    cache_delete,
    cache_delete_prefix,
    cache_get_json,
    cache_get_or_set,
    cache_set_json,
    check_rate_limit,
    get_online_user_ids,
    get_online_users_count,
    get_redis_health,
    is_token_revoked,
    mark_user_online,
    remove_user_online,
    revoke_token,
)
from schemas import (BaseModel, ClientCreate, ClientUpdate, ConsultantProfileUpdate, ConsultationCreate, ConsultationRequestCreate,
                     LeadCreate, LeadUpdate, PropertyCreate, PropertyUpdate, ServiceCreate, ServiceRequestCreate, ServiceRequestUpdate, ServiceUpdate, TokenData, UserCreate, UserUpdate)
active_sessions: Dict[int, datetime] = {}
SECRET_KEY, ALGORITHM, ACCESS_TOKEN_EXPIRE_MINUTES = config.SECRET_KEY, config.ALGORITHM, config.ACCESS_TOKEN_EXPIRE_MINUTES
FRONTEND_DIR, CSS_DIR, JS_DIR, IMAGES_DIR, UPLOADS_DIR = map(os.path.abspath, (config.FRONTEND_DIR, config.CSS_DIR, config.JS_DIR, config.IMAGES_DIR, config.UPLOADS_DIR))
try: os.makedirs(UPLOADS_DIR, exist_ok=True)
except OSError: pass
app = Flask(__name__, template_folder=FRONTEND_DIR, static_folder=None); application = app
if config.BEHIND_PROXY:
    try: from werkzeug.middleware.proxy_fix import ProxyFix; app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_port=1, x_prefix=1)
    except Exception as e: print(f"ProxyFix note: {e}")
CORS(app, supports_credentials=True)
app.config.update(SECRET_KEY=config.SECRET_KEY, DEBUG=config.DEBUG, SESSION_COOKIE_NAME=config.SESSION_COOKIE_NAME, SESSION_COOKIE_SECURE=config.SESSION_COOKIE_SECURE,
                   SESSION_COOKIE_HTTPONLY=config.SESSION_COOKIE_HTTPONLY, SESSION_COOKIE_SAMESITE=config.SESSION_COOKIE_SAMESITE, PERMANENT_SESSION_LIFETIME=config.PERMANENT_SESSION_LIFETIME)
app.session_interface = RedisSessionInterface(app.session_interface)
def _ensure_property_office_columns(target_engine) -> None:
    try:
        insp = sa_inspect(target_engine)
        if "properties" not in insp.get_table_names():
            return
        existing = {c["name"] for c in insp.get_columns("properties")}
        is_sqlite = target_engine.dialect.name == "sqlite"
        int_t = "INTEGER" if is_sqlite else "INT"
        col_specs = {
            "locality": "VARCHAR(150)",
            "country": "VARCHAR(80)",
            "super_builtup_area": "FLOAT",
            "carpet_area": "FLOAT",
            "area_basis": "VARCHAR(30)",
            "price_per_sqft": "FLOAT",
            "developer_name": "VARCHAR(150)",
            "project_name": "VARCHAR(150)",
            "floor_number": "VARCHAR(40)",
            "total_floors": int_t,
            "possession_status": "VARCHAR(80)",
            "floor_info": "VARCHAR(80)",
            "facing": "VARCHAR(40)",
            "lifts_count": int_t,
            "transaction_type": "VARCHAR(60)",
            "car_parking_count": int_t,
            "car_parking_type": "VARCHAR(60)",
            "car_parking": "VARCHAR(100)",
            "furnishing_status": "VARCHAR(60)",
            "workstations": int_t,
            "cabins": int_t,
            "meeting_rooms": int_t,
            "office_amenities": "TEXT",
        }
        with target_engine.begin() as conn:
            for col_name, col_type in col_specs.items():
                if col_name not in existing:
                    conn.execute(text(f"ALTER TABLE properties ADD COLUMN {col_name} {col_type} NULL"))
    except Exception as e:
        print(f"DB property-column migration note: {e}")

try:
    Base.metadata.create_all(bind=engine)
    _ensure_property_office_columns(engine)
except Exception as e: print(f"DB init note: {e}")
@app.before_request
def setup_db_session():
    g._req_bytes_in = calculate_request_bytes(request)
    g.db = None if request.path.startswith(("/css/", "/js/", "/images/", "/uploads/", "/static/")) or request.path == "/favicon.ico" else SessionLocal()
@app.teardown_request
def teardown_db_session(exc=None):
    try: (g.db.rollback() if exc else None); (g.db.close() if getattr(g, "db", None) else None)
    except Exception: pass
@app.after_request
def add_no_cache_headers(resp):
    resp.headers.update({"Cache-Control": "no-cache, no-store, must-revalidate, max-age=0", "Pragma": "no-cache", "Expires": "0"})
    try:
        record_http_bandwidth(calculate_response_bytes(resp), getattr(g, "_req_bytes_in", 0))
    except Exception:
        pass
    return resp
def _rb():
    try: (g.db.rollback() if getattr(g, "db", None) else None)
    except Exception: pass
class HTTPException(Exception):
    def __init__(self, status_code=400, detail=None, headers=None): super().__init__(detail); self.status_code, self.detail, self.headers = status_code, detail or "An error occurred", headers or {}
class status: HTTP_400_BAD_REQUEST, HTTP_401_UNAUTHORIZED, HTTP_403_FORBIDDEN, HTTP_404_NOT_FOUND, HTTP_500_INTERNAL_SERVER_ERROR = 400, 401, 403, 404, 500
@app.errorhandler(WerkzeugHTTPException)
def handle_werkzeug(exc): return jsonify({"detail": exc.description, "error": exc.description}), exc.code
@app.errorhandler(HTTPException)
def handle_custom_http(exc):
    _rb(); d = getattr(exc, "detail", None) or getattr(exc, "description", str(exc)); r = jsonify({"detail": d, "error": d}); r.status_code = getattr(exc, "status_code", 400); r.headers.update(getattr(exc, "headers", None) or {}); return r
@app.errorhandler(Exception)
def handle_unexpected(exc): _rb(); traceback.print_exc(); d = getattr(exc, "description", None) or str(exc) or "Internal Server Error"; return jsonify({"detail": d, "error": d}), 500
def _enum_str(val: Any, default: str = "") -> str:
    if val is None:
        return default
    return getattr(val, "value", str(val))

def _parse_iso_dt(val: Any) -> Optional[datetime]:
    if isinstance(val, datetime):
        return val
    if not val or not isinstance(val, str):
        return None
    try:
        return datetime.fromisoformat(val.strip().replace("Z", "+00:00"))
    except ValueError:
        return None

def _normalize_property_image_url(raw_url: Any) -> str:
    if raw_url is None:
        return ""
    url = str(raw_url).strip().replace("\\", "/")
    if not url:
        return ""
    if url.lower().startswith(("http://", "https://", "data:", "blob:", "//")):
        return url
    url = re.sub(r"^/?static/(images|uploads)/", r"/\1/", url, flags=re.IGNORECASE)
    if re.match(r"^(images|uploads)/", url, flags=re.IGNORECASE):
        url = "/" + url
    if not url.startswith("/"):
        if os.path.exists(os.path.join(UPLOADS_DIR, url)):
            url = f"/uploads/{url}"
        elif os.path.exists(os.path.join(IMAGES_DIR, url)):
            url = f"/images/{url}"
        else:
            url = f"/uploads/{url}"
    return url


def _normalize_property_image_list(raw_urls: Any) -> List[str]:
    if not raw_urls or not isinstance(raw_urls, (list, tuple)):
        return []
    seen = set()
    cleaned: List[str] = []
    for item in raw_urls:
        norm = _normalize_property_image_url(item)
        if norm and norm not in seen:
            seen.add(norm)
            cleaned.append(norm)
    return cleaned


def _parse_office_amenities(raw_val: Any) -> List[str]:
    if not raw_val:
        return []
    if isinstance(raw_val, (list, tuple, set)):
        items = raw_val
    elif isinstance(raw_val, str):
        s = raw_val.strip()
        if not s:
            return []
        if s.startswith("["):
            try:
                parsed = json.loads(s)
                items = parsed if isinstance(parsed, list) else [s]
            except Exception:
                items = [part.strip() for part in s.split(",")]
        else:
            items = [part.strip() for part in re.split(r"[\r\n,]+", s)]
    else:
        return []
    seen = set()
    clean: List[str] = []
    for item in items:
        txt = str(item or "").strip()
        if txt and txt.lower() not in seen:
            seen.add(txt.lower())
            clean.append(txt[:80])
    return clean


def _format_floor_display(floor_number: Optional[str], total_floors: Optional[int], fallback_info: Optional[str] = None) -> Optional[str]:
    fn = str(floor_number).strip() if floor_number is not None else ""
    tf = total_floors if (total_floors is not None and total_floors > 0) else None
    if fn and tf:
        return f"{fn} (Out of {tf} Floors)"
    if fn:
        return fn
    if tf:
        return f"Out of {tf} Floors"
    fb = str(fallback_info).strip() if fallback_info is not None else ""
    return fb or None


def _format_car_parking(count: Optional[int], ptype: Optional[str], fallback_parking: Optional[str] = None) -> Optional[str]:
    pt = str(ptype).strip() if ptype is not None else ""
    if count is not None and count >= 0:
        if count == 0 and not pt:
            return None
        return f"{count} {pt}".strip() if pt else str(count)
    if pt:
        return pt
    fb = str(fallback_parking).strip() if fallback_parking is not None else ""
    return fb or None


def _compute_price_per_sqft(price_val: Any, super_area: Any, carpet_area: Any, basis_hint: Any) -> tuple[Optional[str], Optional[float]]:
    try:
        p = float(price_val) if price_val is not None else 0.0
    except (TypeError, ValueError):
        p = 0.0
    sb = None
    ca = None
    for src, target in ((super_area, "sb"), (carpet_area, "ca")):
        if src not in (None, ""):
            try:
                v = float(src)
                if v > 0:
                    if target == "sb":
                        sb = v
                    else:
                        ca = v
            except (TypeError, ValueError):
                pass
    raw_basis = str(basis_hint or "").strip().lower()
    if raw_basis in ("carpet", "carpet_area"):
        basis = "carpet" if ca else ("super_builtup" if sb else None)
    elif raw_basis in ("super_builtup", "super_built_up", "superbuiltup"):
        basis = "super_builtup" if sb else ("carpet" if ca else None)
    else:
        basis = "super_builtup" if sb else ("carpet" if ca else None)

    calc_area = sb if basis == "super_builtup" else (ca if basis == "carpet" else None)
    if calc_area is None or calc_area <= 0 or p <= 0:
        return basis, None
    return basis, round(p / calc_area, 2)


def _apply_normalized_property_specs(data: Dict[str, Any], target_type: str, is_partial: bool = False, existing_prop: Any = None) -> None:
    is_office = _normalize_property_type(target_type) == "OFFICE"
    if is_office:
        data["bedrooms"] = None

    for int_col in ("bedrooms", "bathrooms", "workstations", "cabins", "meeting_rooms", "total_floors", "lifts_count", "car_parking_count"):
        if int_col not in data:
            continue
        val = data[int_col]
        if val is None or val == "":
            data[int_col] = None
        else:
            try:
                num = int(round(float(val)))
            except (TypeError, ValueError):
                raise HTTPException(400, f"Invalid numeric value for {int_col}")
            if num < 0:
                raise HTTPException(400, f"{int_col} cannot be negative")
            data[int_col] = num

    for flt_col in ("area_sqft", "super_builtup_area", "carpet_area"):
        if flt_col not in data:
            continue
        val = data[flt_col]
        if val is None or val == "":
            data[flt_col] = None
        else:
            try:
                fval = float(val)
            except (TypeError, ValueError):
                raise HTTPException(400, f"Invalid numeric value for {flt_col}")
            if fval < 0:
                raise HTTPException(400, f"{flt_col} cannot be negative")
            data[flt_col] = fval if fval > 0 else None

    # Keep area_sqft synced when super_builtup_area or carpet_area is provided without area_sqft,
    # and preserve existing OFFICE fallback when only area_sqft was submitted.
    sb_curr = data.get("super_builtup_area") if "super_builtup_area" in data else getattr(existing_prop, "super_builtup_area", None)
    ca_curr = data.get("carpet_area") if "carpet_area" in data else getattr(existing_prop, "carpet_area", None)
    if data.get("area_sqft") is None:
        if data.get("super_builtup_area") is not None:
            data["area_sqft"] = data["super_builtup_area"]
        elif data.get("carpet_area") is not None:
            data["area_sqft"] = data["carpet_area"]
    elif is_office and ca_curr is None and sb_curr is None and data.get("area_sqft") is not None:
        data["carpet_area"] = data["area_sqft"]
        ca_curr = data["carpet_area"]

    for str_col, max_len in (
        ("developer_name", 150),
        ("project_name", 150),
        ("floor_number", 40),
        ("possession_status", 80),
        ("floor_info", 80),
        ("facing", 40),
        ("transaction_type", 60),
        ("car_parking_type", 60),
        ("car_parking", 100),
        ("furnishing_status", 60),
        ("area_basis", 30),
    ):
        if str_col not in data:
            continue
        val = data[str_col]
        if val is None:
            data[str_col] = None
        else:
            cleaned = str(val).strip()[:max_len]
            data[str_col] = cleaned or None

    # Compute formatted floor_info when floor_number or total_floors was touched
    if any(k in data for k in ("floor_number", "total_floors")):
        eff_fn = data["floor_number"] if "floor_number" in data else getattr(existing_prop, "floor_number", None)
        eff_tf = data["total_floors"] if "total_floors" in data else getattr(existing_prop, "total_floors", None)
        explicit_fi = data.get("floor_info") if "floor_info" in data else None
        formatted_fi = _format_floor_display(eff_fn, eff_tf, explicit_fi)
        if formatted_fi is not None or not is_partial:
            data["floor_info"] = formatted_fi

    # Compute formatted car_parking when count or type was touched
    if any(k in data for k in ("car_parking_count", "car_parking_type")):
        eff_cnt = data["car_parking_count"] if "car_parking_count" in data else getattr(existing_prop, "car_parking_count", None)
        eff_pt = data["car_parking_type"] if "car_parking_type" in data else getattr(existing_prop, "car_parking_type", None)
        explicit_cp = data.get("car_parking") if "car_parking" in data else None
        formatted_cp = _format_car_parking(eff_cnt, eff_pt, explicit_cp)
        if formatted_cp is not None or not is_partial:
            data["car_parking"] = formatted_cp

    if "office_amenities" in data:
        parsed_am = _parse_office_amenities(data["office_amenities"])
        data["office_amenities"] = json.dumps(parsed_am) if parsed_am else None

    # Always recompute server-side price_per_sqft safely without zero division
    eff_price = data["price"] if "price" in data else getattr(existing_prop, "price", None)
    eff_basis = data["area_basis"] if "area_basis" in data else getattr(existing_prop, "area_basis", None)
    norm_basis, pps = _compute_price_per_sqft(eff_price, sb_curr, ca_curr, eff_basis)
    if norm_basis is not None or "area_basis" in data or "super_builtup_area" in data or "carpet_area" in data:
        data["area_basis"] = norm_basis
    data["price_per_sqft"] = pps


def serialize_model(obj: Any) -> Any:
    if obj is None or isinstance(obj, (int, float, str, bool)): return obj
    if isinstance(obj, datetime): return obj.isoformat()
    if hasattr(obj, "dict") and callable(obj.dict): return serialize_model(obj.dict())
    if hasattr(obj, "to_dict") and callable(obj.to_dict): return serialize_model(obj.to_dict())
    if hasattr(obj, "__table__"):
        res = {
            col.name: getattr(obj, col.name).isoformat()
            if isinstance(getattr(obj, col.name), datetime)
            else _enum_str(getattr(obj, col.name)) if hasattr(getattr(obj, col.name), "value") else getattr(obj, col.name)
            for col in obj.__table__.columns
            if col.name != "hashed_password"
        }
        if "office_amenities" in res:
            res["office_amenities"] = _parse_office_amenities(res.get("office_amenities"))
        if isinstance(res.get("image_url"), str):
            res["image_url"] = _normalize_property_image_url(res["image_url"])
        if hasattr(obj, "images"):
            raw_imgs = [serialize_model(img) for img in getattr(obj, "images", [])]
            raw_imgs.sort(key=lambda x: (not bool(x.get("is_primary")), x.get("id") or 0))
            seen_urls = set()
            clean_imgs = []
            for img in raw_imgs:
                norm_u = _normalize_property_image_url(img.get("image_url"))
                if norm_u and norm_u not in seen_urls:
                    seen_urls.add(norm_u)
                    img["image_url"] = norm_u
                    clean_imgs.append(img)
            res["images"] = clean_imgs
            res["image_urls"] = [img["image_url"] for img in clean_imgs]
        if hasattr(obj, "owner") and getattr(obj, "owner", None):
            ow = obj.owner; fn = f"{getattr(ow, 'first_name', '') or ''} {getattr(ow, 'last_name', '') or ''}".strip() or getattr(ow, "email", "Verified Owner")
            ow_phone = getattr(ow, "phone_number", None) or getattr(ow, "phone", None)
            res.update({"owner_name": fn, "owner_email": getattr(ow, "email", None), "owner_phone": ow_phone, "owner_type": _enum_str(getattr(ow, "user_type", None), "owner"), "owner": {"id": getattr(ow, "id", None), "name": fn, "email": getattr(ow, "email", None), "phone_number": ow_phone, "user_type": _enum_str(getattr(ow, "user_type", None), "owner")}})
        return res
    if isinstance(obj, dict): return {k: serialize_model(v) for k, v in obj.items()}
    return [serialize_model(x) for x in obj] if isinstance(obj, (list, tuple, set)) else str(obj)
def to_response(result: Any): return (jsonify(serialize_model(result[0])), result[1]) if isinstance(result, tuple) and len(result) == 2 else jsonify(serialize_model(result))
def verify_password(plain: str, hashed: str) -> bool:
    try: return bool(plain and hashed) and bcrypt.checkpw(plain.encode("utf-8")[:72], hashed.encode("utf-8")) or False
    except Exception: return False
def get_password_hash(plain: str) -> str: return bcrypt.hashpw(plain.encode("utf-8")[:72], bcrypt.gensalt()).decode("utf-8")
def create_access_token(data: dict, expires_delta: Optional[timedelta] = None) -> str:
    return jwt.encode(
        dict(data, jti=uuid.uuid4().hex, exp=datetime.utcnow() + (expires_delta or timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES))),
        SECRET_KEY,
        algorithm=ALGORITHM,
    )
def verify_token(token: str, cred_exc: HTTPException) -> TokenData:
    try:
        sub = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM]).get("sub")
        if sub: return TokenData(email=sub)
    except JWTError: pass
    raise cred_exc
def _extract_request_token() -> Optional[str]:
    ah = request.headers.get("Authorization", "")
    if ah.startswith("Bearer "):
        tok = ah[7:].strip()
        if tok:
            return tok
    return request.cookies.get("access_token") or None
def _record_user_online(user_id: int) -> None:
    active_sessions[user_id] = datetime.utcnow() + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    mark_user_online(user_id, ttl_seconds=900)
def _enforce_rate_limit(scope: str, limit: int, window_seconds: int, identifier: str = "") -> None:
    ip = (request.remote_addr or "unknown").strip()
    ident = f":{identifier}" if identifier else ""
    allowed, retry_after = check_rate_limit(f"{scope}:{ip}{ident}", limit, window_seconds)
    if not allowed:
        raise HTTPException(429, f"Too many requests. Please try again in {retry_after} seconds.", {"Retry-After": str(retry_after)})
def _invalidate_user_caches(user_id: Optional[int] = None) -> None:
    if user_id is not None:
        cache_delete(
            f"user:{user_id}:dashboard",
            f"user:{user_id}:my_props",
            f"owner:{user_id}:props",
            f"owner:{user_id}:stats",
        )
    else:
        cache_delete_prefix("user:")
        cache_delete_prefix("owner:")
def _invalidate_property_caches(prop_id: Optional[int] = None, owner_id: Optional[int] = None) -> None:
    cache_delete_prefix("props:list:")
    cache_delete_prefix("market_trends:")
    cache_delete_prefix("user:")
    cache_delete_prefix("admin:")
    if owner_id is not None:
        cache_delete(f"owner:{owner_id}:props", f"owner:{owner_id}:stats")
    else:
        cache_delete_prefix("owner:")
    if prop_id is not None:
        cache_delete(f"props:item:{prop_id}")
def _invalidate_consultant_caches(consultant_id: Optional[int] = None) -> None:
    cache_delete("consultants:list", "admin:stats", "admin:consultants", "admin:leads", "admin:lead_sources", "admin:lead_analytics")
    if consultant_id is not None:
        cache_delete(f"consultant:{consultant_id}:stats")
    else:
        cache_delete_prefix("consultant:")
def _invalidate_admin_caches() -> None:
    cache_delete_prefix("admin:")
def get_user_by_email(db: Session, email: str) -> Optional[User]:
    if not email: return None
    c = str(email).strip()
    return db.query(User).filter(User.email == c).first() or db.query(User).filter(func.lower(User.email) == c.lower()).first() or ((c.lower() in ("admin", "administrator")) and db.query(User).filter(User.email == "admin@primeproperties.com").first()) or None
def authenticate_user(db: Session, email: str, password: str) -> Optional[User]:
    u = get_user_by_email(db, email); return u if (u and verify_password(password, u.hashed_password)) else None
def get_current_user_from_request(db: Session) -> User:
    tok = _extract_request_token()
    cred_exc, u = HTTPException(401, "Could not validate credentials", {"WWW-Authenticate": "Bearer"}), None
    if tok:
        if is_token_revoked(tok):
            raise cred_exc
        try: u = get_user_by_email(db, email=verify_token(tok, cred_exc).email)
        except Exception: pass
    if not u:
        sid, sem = session.get("user_id"), session.get("user_email")
        if sid is not None:
            try: u = db.query(User).filter(User.id == int(sid)).first()
            except (TypeError, ValueError): u = None
        elif sem:
            u = get_user_by_email(db, email=sem)
    if not u: raise cred_exc
    _record_user_online(u.id); return u
def get_current_active_user_from_request(db: Session) -> User:
    u = get_current_user_from_request(db)
    if not u.is_active: raise HTTPException(400, "Inactive user")
    return u
def get_user_type_str(u: User) -> str: return getattr(u.user_type, "value", str(u.user_type)) if u.user_type else "user"
def is_admin_or_staff(u: User) -> bool: return bool(u and (u.is_admin or get_user_type_str(u) in ["admin", "consultant"]))
def require_admin(u: Optional[User] = None) -> User:
    curr = u or get_current_user_from_request(g.db)
    if not is_admin_or_staff(curr): raise HTTPException(403, "Access denied. Admin access only.")
    return curr
def set_user_flask_session(u: User): session.permanent = True; session.update({"user_id": u.id, "user_email": u.email, "user_type": get_user_type_str(u), "is_admin": bool(u.is_admin)})
def get_coordinates_for_city(city: Optional[str]): return {"bangalore": (12.9716, 77.5946), "mumbai": (19.0760, 72.8777), "delhi": (28.7041, 77.1025), "hyderabad": (17.3850, 78.4867), "pune": (18.5204, 73.8567), "chennai": (13.0827, 80.2707), "coimbatore": (11.0168, 76.9558), "kochi": (9.9312, 76.2673), "kolkata": (22.5726, 88.3639), "ahmedabad": (23.0225, 72.5714), "jaipur": (26.9124, 75.7873), "surat": (21.1702, 72.8311), "lucknow": (26.8467, 80.9462), "kanpur": (26.4499, 80.3319), "nagpur": (21.1458, 79.0882), "indore": (22.7196, 75.8577), "thane": (19.2183, 72.9781), "bhopal": (23.2599, 77.4126), "visakhapatnam": (17.6868, 83.2185), "noida": (28.5355, 77.3910)}.get(city.lower().strip() if city else "", (None, None))
@app.route("/<folder>/<path:filename>")
@app.route("/static/<folder>/<path:filename>")
def serve_asset(folder, filename):
    d = {"css": CSS_DIR, "styles": CSS_DIR, "js": JS_DIR, "images": IMAGES_DIR, "uploads": UPLOADS_DIR}.get(folder)
    if d and os.path.exists(os.path.join(d, filename)):
        return send_from_directory(d, filename)
    sub = "css" if folder == "styles" else folder
    if sub in {"css", "js", "images", "uploads"}:
        for base in getattr(config, "FRONTEND_CANDIDATES", ()):
            cand = os.path.join(base, sub) if base else ""
            if cand and os.path.exists(os.path.join(cand, filename)):
                return send_from_directory(cand, filename)
    return ("Not Found", 404)
@app.route("/favicon.ico")
def favicon(): return send_from_directory(IMAGES_DIR, "favicon.ico", mimetype="image/vnd.microsoft.icon")
PAGES = [("", "index.html"), ("about", "about.html"), ("foreign-investors", "foreign_investors.html"), ("foreign-buyers", "foreign_investors.html"), ("property", "properties.html"), ("properties", "properties.html"), ("pricing", "pricing.html"), ("service", "service.html"), ("service-requests", "service_requests.html"), ("service_requests", "service_requests.html"), ("investment-dashboard", "investment_dashboard.html"), ("owner-profile", "owner_profile.html"), ("consultant-profile", "consultant_profile.html"), ("admin-dashboard", "admin_dashboard.html"), ("user-dashboard", "user_dashboard.html"), ("analytics", "analytics.html"), ("notifications", "notifications.html"), ("users", "users.html"), ("owners", "owners.html"), ("admin-properties", "admin_properties.html"), ("admin_properties", "admin_properties.html"), ("admin/properties", "admin_properties.html"), ("revenue", "revenue.html"), ("invoices", "invoices.html"), ("reports", "reports.html"), ("maintenance", "maintenance.html"), ("settings", "settings.html"), ("security", "security.html"), ("backup", "settings.html"), ("owner-properties", "owner_profile.html"), ("owner-tenants", "owner_profile.html"), ("login", "login.html"), ("register", "register.html"), ("client-login", "login.html"), ("portal-login", "login.html")]
TEMPLATES_DIR = os.path.join(FRONTEND_DIR, "templates")
def serve_page(page_file: str):
    for d in (FRONTEND_DIR, TEMPLATES_DIR):
        if os.path.exists(os.path.join(d, page_file)): return send_from_directory(d, page_file)
    return "Page Not Found", 404
for r, pf in PAGES: app.add_url_rule(f"/{r}" if r else "/", f"page_{r or 'root'}", (lambda p=pf: serve_page(p)))
@app.route("/<path:p>.html")
def fallback_html(p): return serve_page(f"{p}.html")
@app.route("/api/auth/register", methods=["POST"], strict_slashes=False)
def register():
    _enforce_rate_limit("register", 10, 300)
    db, ud = g.db, UserCreate(**(request.get_json(silent=True) or {}))
    email = (ud.email or "").strip()
    if not email or not ud.password: raise HTTPException(400, "Email and password are required")
    if get_user_by_email(db, email): raise HTTPException(400, "Email already registered")
    lat, lng = get_coordinates_for_city(ud.location) if ud.location else (None, None)
    allowed_cols = {c.name for c in User.__table__.columns} - {"id", "hashed_password", "is_admin", "is_active", "latitude", "longitude", "created_at", "updated_at"}
    user_fields = {k: v for k, v in ud.dict().items() if k in allowed_cols and v is not None}
    user_fields["email"] = email
    user_fields["first_name"] = str(user_fields.get("first_name") or "").strip()
    user_fields["last_name"] = str(user_fields.get("last_name") or "").strip()
    if user_fields.get("phone"):
        user_fields["phone"] = str(user_fields["phone"]).strip()[:20]
    raw_type = _enum_str(user_fields.get("user_type"), "buyer").strip().lower()
    user_fields["user_type"] = raw_type if raw_type in {"buyer", "owner", "consultant"} else "buyer"
    u = User(**user_fields, latitude=lat, longitude=lng, hashed_password=get_password_hash(ud.password))
    db.add(u); db.commit(); db.refresh(u)
    _invalidate_admin_caches()
    if user_fields["user_type"] == "consultant":
        _invalidate_consultant_caches()
    return to_response(u)
@app.route("/api/auth/login", methods=["POST"], strict_slashes=False)
def login():
    db, d = g.db, request.get_json(silent=True) or {}
    login_email = (d.get("email") or "").strip()
    _enforce_rate_limit("login", 15, 60, login_email.lower())
    u = authenticate_user(db, login_email, d.get("password") or "")
    if not u: raise HTTPException(401, "Incorrect email or password", {"WWW-Authenticate": "Bearer"})
    exp_delta = timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES); tok, exp = create_access_token({"sub": u.email}, exp_delta), datetime.utcnow() + exp_delta; _record_user_online(u.id); set_user_flask_session(u)
    try: db.add(UserSession(user_id=u.id, session_token=tok, ip_address=request.remote_addr, user_agent=(request.headers.get("User-Agent") or "")[:255], expires_at=exp, is_active=True)); db.commit()
    except Exception as e: print(f"UserSession DB note: {e}")
    resp = make_response(jsonify({"access_token": tok, "token_type": "bearer", "user": {"id": u.id, "email": u.email, "first_name": u.first_name, "last_name": u.last_name, "user_type": get_user_type_str(u), "is_admin": bool(u.is_admin)}}))
    resp.set_cookie("access_token", tok, max_age=ACCESS_TOKEN_EXPIRE_MINUTES*60, httponly=False, samesite="Lax", path="/"); return resp
@app.route("/api/auth/login-form", methods=["POST"], strict_slashes=False)
def login_form():
    uname = (request.form.get("username") or "").strip()
    _enforce_rate_limit("login_form", 15, 60, uname.lower())
    u = authenticate_user(g.db, uname, request.form.get("password"))
    if not u: raise HTTPException(401, "Incorrect email or password", {"WWW-Authenticate": "Bearer"})
    tok = create_access_token({"sub": u.email}); _record_user_online(u.id); set_user_flask_session(u); return to_response({"access_token": tok, "token_type": "bearer"})
@app.route("/api/auth/session", methods=["GET"], strict_slashes=False)
def get_session_status():
    try:
        u = get_current_user_from_request(g.db)
        return to_response({"authenticated": True, "session_active": True, "user": {"id": u.id, "email": u.email, "first_name": u.first_name, "last_name": u.last_name, "user_type": get_user_type_str(u), "is_admin": bool(u.is_admin), "is_active": bool(u.is_active), "company": u.company, "location": u.location}})
    except HTTPException: return to_response({"authenticated": False, "session_active": False, "user": None})
@app.route("/api/auth/logout", methods=["POST", "GET"], strict_slashes=False)
def logout():
    tok = _extract_request_token()
    uid = None
    if getattr(g, "db", None):
        try:
            uid = get_current_user_from_request(g.db).id
        except HTTPException:
            uid = None
    if uid is None:
        uid = session.get("user_id")
    if tok:
        revoke_token(tok, ACCESS_TOKEN_EXPIRE_MINUTES * 60)
    if uid:
        active_sessions.pop(uid, None)
        remove_user_online(uid)
        try: g.db.query(UserSession).filter(UserSession.user_id == uid, UserSession.is_active == True).update({"is_active": False}); g.db.commit()
        except Exception: pass
    session.clear(); resp = make_response(jsonify({"message": "Successfully logged out", "status": "logged_out"}))
    resp.delete_cookie("access_token", path="/"); resp.delete_cookie(app.config.get("SESSION_COOKIE_NAME", "prime_session"), path="/"); return resp
@app.route("/api/visitor-info", methods=["POST"])
def create_visitor_info():
    _enforce_rate_limit("visitor", 20, 60)
    d = request.get_json(silent=True) or {}; v = VisitorInfo(full_name=d.get("full_name") or d.get("name") or d.get("fullName") or "Anonymous Inquirer", email=d.get("email") or "inquiry@primeproperties.com", phone=d.get("phone") or "", looking_for=d.get("looking_for") or "")
    g.db.add(v); g.db.commit(); g.db.refresh(v); return to_response(v)
@app.route("/api/user/dashboard-summary", methods=["GET"])
def get_user_dashboard_summary():
    db, u = g.db, get_current_user_from_request(g.db)
    def _build():
        u_cons, u_reqs = db.query(Consultation).filter(Consultation.user_id == u.id).all(), db.query(ServiceRequest).filter(ServiceRequest.user_id == u.id).all()
        curated = [{"id": p.id, "title": p.title, "price": p.price, "city": p.city, "state": p.state, "bedrooms": p.bedrooms, "bathrooms": p.bathrooms, "square_feet": p.area_sqft, "area_sqft": p.area_sqft, "property_type": _enum_str(p.property_type, "RESIDENTIAL"), "featured_image": p.images[0].image_url if p.images else "/images/luxury_villa.png"} for p in db.query(Property).filter(Property.is_available == True).order_by(Property.created_at.desc()).limit(6).all()]
        return {"user": {"id": u.id, "first_name": u.first_name, "last_name": u.last_name, "email": u.email, "phone": u.phone or "", "user_type": get_user_type_str(u), "location": u.location or "", "is_admin": u.is_admin}, "stats": {"active_inquiries": len(u_cons), "service_requests": len(u_reqs), "available_properties": db.query(Property).filter(Property.is_available == True).count(), "portfolio_status": "VIP Premium Client"}, "recent_consultations": [{"id": c.id, "company": c.company or "Private Investor", "budget": c.budget or "Flexible", "timeline": c.timeline or "Immediate", "status": c.status or "In Review", "created_at": c.created_at.isoformat() if getattr(c, "created_at", None) else None} for c in u_cons[:5]], "recent_service_requests": [{"id": r.id, "service_type": r.service_type, "status": r.status, "preferred_date": r.scheduled_date.isoformat() if getattr(r, "scheduled_date", None) else None, "notes": r.description or ""} for r in u_reqs[:5]], "curated_listings": curated}
    return jsonify(cache_get_or_set(f"user:{u.id}:dashboard", 30, _build))
@app.route("/api/users/me", methods=["GET", "PUT", "DELETE"])
def current_user_route():
    db, u = g.db, get_current_user_from_request(g.db)
    if request.method == "GET": return to_response(u)
    if request.method == "DELETE":
        u.is_active = False; db.commit()
        _invalidate_user_caches(u.id); _invalidate_admin_caches(); _invalidate_consultant_caches(u.id)
        return to_response({"message": "Account deactivated successfully"})
    d = UserUpdate(**(request.get_json(silent=True) or {})).dict(exclude_unset=True)
    for k, v in d.items(): setattr(u, k, v)
    db.commit(); db.refresh(u)
    _invalidate_user_caches(u.id); _invalidate_admin_caches(); _invalidate_consultant_caches(u.id)
    return to_response(u)
_PRICE_UNIT_EXPONENTS = {
    "lakh": 5,
    "lakhs": 5,
    "lac": 5,
    "lacs": 5,
    "cr": 7,
    "crore": 7,
    "crores": 7,
}


def parse_property_price(raw_price: Any) -> float:
    """Parse numeric or Indian shorthand price (Lakh/Lac/Cr/Crore) into numeric float."""
    if isinstance(raw_price, bool) or raw_price is None:
        raise HTTPException(400, "Valid price is required (e.g. 50 Lakh, 1.5 Cr, or 4850000).")
    if isinstance(raw_price, (int, float)):
        val = float(raw_price)
        if not math.isfinite(val) or val <= 0:
            raise HTTPException(400, "Price must be greater than 0.")
        if val > 1e15:
            raise HTTPException(400, "Entered price exceeds the maximum allowed limit.")
        return round(val, 2)

    text = str(raw_price).strip()
    if text.startswith("₹"):
        text = text[1:].strip()
    if not text:
        raise HTTPException(400, "Valid price is required (e.g. 50 Lakh, 1.5 Cr, or 4850000).")
    if "-" in text:
        raise HTTPException(400, "Price cannot be negative.")
    if re.search(r"[^0-9a-zA-Z.\s,]", text):
        raise HTTPException(400, "Invalid characters in price. Use numbers, decimal points, spaces, and units like Lakh or Cr.")

    m = re.fullmatch(r"([0-9.,]+)(?:\s*([a-zA-Z]+))?", text)
    if not m:
        raise HTTPException(400, "Invalid price format. Enter an amount like 50 Lakh, 1.5 Cr, or 4850000.")

    num_raw, unit_raw = m.group(1), m.group(2)
    if "," in num_raw:
        indian_ok = re.fullmatch(r"\d{1,2}(?:,\d{2})*,\d{3}(?:\.\d+)?", num_raw)
        intl_ok = re.fullmatch(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?", num_raw)
        if not (indian_ok or intl_ok):
            raise HTTPException(400, "Invalid number format in price. Use a decimal point for fractions (e.g. 1.5 Cr).")
        num_clean = num_raw.replace(",", "")
    else:
        num_clean = num_raw

    if num_clean.count(".") > 1 or not re.fullmatch(r"(?:\d+(?:\.\d+)?|\.\d+)", num_clean):
        raise HTTPException(400, "Invalid numeric value in price (e.g. 50 Lakh, 1.5 Cr, or 4850000).")

    exp = 0
    if unit_raw:
        unit_key = unit_raw.lower()
        if unit_key not in _PRICE_UNIT_EXPONENTS:
            raise HTTPException(
                400,
                f"Unsupported price unit '{unit_raw}'. Use Lakh, Lakhs, Lac, Lacs, Cr, Crore, or Crores.",
            )
        exp = _PRICE_UNIT_EXPONENTS[unit_key]

    try:
        dec_val = Decimal(num_clean) * (Decimal(10) ** exp)
    except InvalidOperation:
        raise HTTPException(400, "Invalid numeric value in price.")

    if dec_val <= 0:
        raise HTTPException(400, "Price must be greater than 0.")
    if dec_val > Decimal("1000000000000000"):
        raise HTTPException(400, "Entered price exceeds the maximum allowed limit.")

    rounded = float(round(dec_val, 2))
    if rounded <= 0:
        raise HTTPException(400, "Price must be greater than 0.")
    return rounded


_COUNTRY_ALIAS_MAP = {
    "in": "in", "india": "in", "ind": "in",
    "ae": "ae", "uae": "ae", "united arab emirates": "ae",
    "us": "us", "usa": "us", "united states": "us", "united states of america": "us",
    "uk": "uk", "gb": "uk", "united kingdom": "uk", "great britain": "uk", "england": "uk",
    "ca": "ca", "canada": "ca",
    "au": "au", "australia": "au",
    "sg": "sg", "singapore": "sg",
    "fr": "fr", "france": "fr",
    "de": "de", "germany": "de",
    "ch": "ch", "switzerland": "ch",
    "jp": "jp", "japan": "jp",
}


def _normalize_country_code(raw_country: Any) -> Optional[str]:
    if raw_country is None:
        return None
    txt = str(raw_country).strip()
    if not txt:
        return None
    key = txt.lower()
    return _COUNTRY_ALIAS_MAP.get(key, key[:80])


def _validate_country_postal_code(country_code: Optional[str], zip_code: Optional[str]) -> str:
    zc = str(zip_code or "").strip()
    if country_code == "in":
        if not re.fullmatch(r"\d{6}", zc):
            raise HTTPException(400, "Indian PIN code must be exactly 6 digits (e.g. 560001).")
    return zc or "00000"


def _normalize_property_type(raw_val: Any) -> str:
    val = _enum_str(raw_val, "RESIDENTIAL").strip().upper()
    if val in {"RESIDENTIAL", "VILLA", "APARTMENT", "PENTHOUSE", "ESTATE", "CONDO", "TOWNHOUSE", "MANSION", "HOME", "HOUSE"}:
        return "RESIDENTIAL"
    if val in {"COMMERCIAL", "RETAIL", "SHOP", "MALL", "WAREHOUSE", "INDUSTRIAL"}:
        return "COMMERCIAL"
    if val in {"OFFICE", "WORKSPACE", "ATELIER", "COWORKING"}:
        return "OFFICE"
    raise HTTPException(400, "Invalid property_type. Allowed values: RESIDENTIAL, COMMERCIAL, OFFICE.")


@app.route("/api/users", methods=["GET"], strict_slashes=False)
def get_all_users():
    db, now, res = g.db, datetime.utcnow(), []; curr = get_current_user_from_request(db)
    include_admins = str(request.args.get("include_admins", "")).lower() in ("1", "true", "yes") and is_admin_or_staff(curr)
    redis_online = get_online_user_ids()
    q = db.query(User) if include_admins else db.query(User).filter(User.user_type != "admin", User.is_admin == False)
    for u in q.offset(request.args.get("skip", 0, type=int)).limit(request.args.get("limit", 100, type=int)).all():
        if redis_online is not None:
            is_on = u.id in redis_online
        else:
            is_on = (u.id in active_sessions and active_sessions[u.id] >= now) or bool(db.query(UserSession).filter(UserSession.user_id == u.id, UserSession.is_active == True, UserSession.expires_at >= now).first())
        res.append(dict({c.name: getattr(u, c.name).isoformat() if isinstance(getattr(u, c.name), datetime) else getattr(u, c.name) for c in u.__table__.columns if c.name != "hashed_password"}, is_online=is_on, session_status="online" if is_on else "offline"))
    return to_response(res)
@app.route("/api/admin/users", methods=["POST"])
def create_user_by_admin():
    db, u, d = g.db, require_admin(), UserCreate(**(request.get_json(silent=True) or {}))
    if get_user_type_str(u) != "admin": raise HTTPException(403, "Access denied. Admin access only.")
    email = (d.email or "").strip()
    if not email or not d.password: raise HTTPException(400, "Email and password are required")
    if get_user_by_email(db, email): raise HTTPException(400, "Email already registered")
    if d.user_type == "admin": raise HTTPException(403, "Cannot create admin users through this endpoint")
    lat, lng = get_coordinates_for_city(d.location) if d.location else (None, None)
    allowed_cols = {c.name for c in User.__table__.columns} - {"id", "hashed_password", "is_admin", "is_active", "latitude", "longitude", "created_at", "updated_at"}
    fields = {k: v for k, v in d.dict().items() if k in allowed_cols and v is not None}
    fields["email"] = email
    fields["first_name"] = str(fields.get("first_name") or "").strip()
    fields["last_name"] = str(fields.get("last_name") or "").strip()
    if fields.get("phone"):
        fields["phone"] = str(fields["phone"]).strip()[:20]
    new_u = User(**fields, latitude=lat, longitude=lng, hashed_password=get_password_hash(d.password), is_active=True)
    db.add(new_u); db.commit(); db.refresh(new_u)
    _invalidate_admin_caches()
    if _enum_str(new_u.user_type).lower() == "consultant":
        _invalidate_consultant_caches()
    return to_response(new_u)
@app.route("/api/admin/users/<int:user_id>", methods=["PUT", "DELETE"])
def modify_user_by_admin(user_id):
    db, u, target = g.db, require_admin(), g.db.query(User).get(user_id)
    if get_user_type_str(u) != "admin": raise HTTPException(403, "Access denied. Admin access only.")
    if not target: raise HTTPException(404, "User not found")
    if get_user_type_str(target) == "admin" or target.is_admin: raise HTTPException(403, "Cannot edit or delete admin users")
    if request.method == "DELETE":
        for p in db.query(Property).filter(Property.owner_id == user_id):
            db.query(PropertyImage).filter(PropertyImage.property_id == p.id).delete()
            db.query(ServiceRequest).filter(ServiceRequest.property_id == p.id).update({"property_id": None})
            db.delete(p)
        for M in (Consultation, ServiceRequest, ConsultantProfile, UserSession):
            db.query(M).filter(M.user_id == user_id).delete()
        for M in (Client, Lead, Service):
            db.query(M).filter(M.consultant_id == user_id).delete()
        db.query(ConsultationRequest).filter(or_(ConsultationRequest.owner_id == user_id, ConsultationRequest.consultant_id == user_id)).delete()
        active_sessions.pop(user_id, None); remove_user_online(user_id)
        db.delete(target); db.commit()
        _invalidate_user_caches(user_id); _invalidate_property_caches(owner_id=user_id); _invalidate_consultant_caches(user_id); _invalidate_admin_caches()
        return to_response({"message": "User deleted successfully"})
    d = UserUpdate(**(request.get_json(silent=True) or {})).dict(exclude_unset=True)
    if "email" in d and d["email"] != target.email and db.query(User).filter(User.email == d["email"], User.id != user_id).first(): raise HTTPException(400, "Email already registered")
    for k, v in d.items(): setattr(target, k, v)
    db.commit(); db.refresh(target)
    _invalidate_user_caches(user_id); _invalidate_consultant_caches(user_id); _invalidate_admin_caches()
    return to_response(target)
@app.route("/api/admin/users/stats", methods=["GET"])
def get_admin_users_stats():
    db, u = g.db, require_admin()
    if get_user_type_str(u) != "admin": raise HTTPException(403, "Access denied. Admin access only.")
    def _build():
        base = db.query(User).filter(User.user_type != "admin", User.is_admin == False)
        tot, act, inact = base.count(), base.filter(User.is_active == True).count(), base.filter(User.is_active == False).count()
        now = datetime.now(); ms = datetime(now.year, now.month, 1); lms = datetime(now.year, now.month - 1, 1) if now.month > 1 else datetime(now.year - 1, 12, 1)
        tm, lm = base.filter(User.created_at >= ms).count(), base.filter(User.created_at >= lms, User.created_at < ms).count()
        act_tm, act_lm = base.filter(User.is_active == True, User.created_at >= ms).count(), base.filter(User.is_active == True, User.created_at >= lms, User.created_at < ms).count()
        return {"total_users": tot, "active_users": act, "inactive_users": inact, "monthly_change": tm - lm, "active_monthly_change": act_tm - act_lm, "inactive_monthly_change": base.filter(User.is_active == False, User.created_at >= ms).count() - base.filter(User.is_active == False, User.created_at >= lms, User.created_at < ms).count()}
    return jsonify(cache_get_or_set("admin:user_stats", 30, _build))
@app.route("/api/owner/profile", methods=["GET", "PUT"])
def owner_profile():
    db, u = g.db, check_role("owner")
    if request.method == "GET": return to_response(u)
    d = request.get_json(silent=True) or {}; [setattr(u, k, d[k]) for k in ("first_name", "last_name", "email", "phone", "company", "location", "profile_image") if k in d]
    db.commit(); db.refresh(u)
    _invalidate_user_caches(u.id); _invalidate_property_caches(owner_id=u.id)
    return to_response({"message": "Profile updated successfully", "user": {col.name: getattr(u, col.name) for col in u.__table__.columns if col.name != "hashed_password"}})
@app.route("/api/owner/properties", methods=["GET"])
def get_owner_properties():
    owner = check_role("owner")
    return jsonify(
        cache_get_or_set(
            f"owner:{owner.id}:props",
            120,
            lambda: serialize_model(
                g.db.query(Property)
                .options(selectinload(Property.images))
                .filter(Property.owner_id == owner.id)
                .all()
            ),
        )
    )
@app.route("/api/owner/stats", methods=["GET"])
def get_owner_stats():
    u = check_role("owner")
    def _build():
        props = g.db.query(Property).filter(Property.owner_id == u.id).all(); tot, tot_val = len(props), sum((p.price for p in props if p.price))
        pt_vals = [_enum_str(p.property_type).lower() for p in props]
        return {"total_properties": tot, "total_value": tot_val, "available_properties": len([p for p in props if p.is_available]), "avg_property_value": tot_val / tot if tot else 0, "properties_by_type": {"residential": pt_vals.count("residential"), "commercial": pt_vals.count("commercial"), "office": pt_vals.count("office")}}
    return jsonify(cache_get_or_set(f"owner:{u.id}:stats", 60, _build))
@app.route("/api/owner/contact-info", methods=["GET"])
def get_owner_contact_info():
    u = check_role("owner")
    rp = u.phone or ""; pc = rp.replace("+1-", "").replace("-", "").strip()
    return to_response({"primary_email": u.email, "primary_phone": rp, "mobile_phone": rp, "fax_number": f"+1-{pc}-{pc[-4:]}" if len(pc) >= 4 else "+1-800-555-0199", "website": f"www.{u.company.lower().replace(' ', '').replace('llc', '').replace('inc', '')}.com" if u.company else None, "business_name": u.company or "Private Estate Portfolio", "address": u.location or "Bengaluru, India", "years_in_business": 5})
@app.route("/api/properties", methods=["GET", "POST"], strict_slashes=False)
def properties_root():
    db = g.db
    if request.method == "POST":
        u = get_current_user_from_request(db)
        body = request.get_json(silent=True) or {}
        raw_pd = PropertyCreate(**body).dict()
        imgs = _normalize_property_image_list(raw_pd.pop("image_urls", []) or [])
        req_owner = raw_pd.pop("owner_id", None)
        owner_id = u.id
        if req_owner not in (None, "") and is_admin_or_staff(u):
            try:
                cand_id = int(req_owner)
            except (TypeError, ValueError):
                raise HTTPException(400, "Invalid owner_id")
            if not db.query(User).filter(User.id == cand_id).first():
                raise HTTPException(404, "Selected owner user not found")
            owner_id = cand_id

        allowed_cols = {c.name for c in Property.__table__.columns} - {"id", "owner_id", "created_at", "updated_at"}
        pd = {k: v for k, v in raw_pd.items() if k in allowed_cols and v is not None}

        title = str(pd.get("title") or "").strip()
        city = str(pd.get("city") or "").strip()
        state = str(pd.get("state") or "").strip()
        if not title or not city or not state:
            raise HTTPException(400, "Title, city, and state are required")
        pd["title"], pd["city"], pd["state"] = title, city, state
        if "locality" in pd:
            loc_clean = str(pd.get("locality") or "").strip()
            pd["locality"] = loc_clean[:150] if loc_clean else None
        if "country" in pd:
            pd["country"] = _normalize_country_code(pd.get("country"))

        address = str(pd.get("address") or "").strip() or (f"{pd['locality']}, {city}, {state}" if pd.get("locality") else f"{city}, {state}")
        pd["address"] = address
        raw_zip = str(pd.get("zip_code") or "").strip()
        pd["zip_code"] = _validate_country_postal_code(pd.get("country"), raw_zip)

        pd["property_type"] = _normalize_property_type(pd.get("property_type"))
        pd["price"] = parse_property_price(raw_pd.get("price"))
        _apply_normalized_property_specs(pd, pd["property_type"], is_partial=False)
        if "listing_type" in pd:
            lt = str(pd["listing_type"] or "sale").strip().lower()
            pd["listing_type"] = lt if lt in ("sale", "rent") else "sale"

        prop = Property(**pd, owner_id=owner_id); db.add(prop); db.commit(); db.refresh(prop)
        for idx, iu in enumerate(imgs):
            db.add(PropertyImage(property_id=prop.id, image_url=iu, is_primary=(idx == 0)))
        if imgs: db.commit(); db.refresh(prop)
        _invalidate_property_caches(prop.id, owner_id=owner_id)
        return to_response(prop), 201
    q_key = hashlib.md5(json.dumps(sorted(request.args.items())).encode("utf-8")).hexdigest()
    cache_key = f"props:list:{q_key}"
    if (cached := cache_get_json(cache_key)) is not None:
        return jsonify(cached)
    q = db.query(Property).options(selectinload(Property.images), selectinload(Property.owner))
    if (pt := request.args.get("property_type")):
        pt_up = pt.strip().upper()
        if pt_up in {"RESIDENTIAL", "COMMERCIAL", "OFFICE"}:
            q = q.filter(Property.property_type == pt_up)
    if (co := request.args.get("country")):
        norm_co = _normalize_country_code(co)
        if norm_co and norm_co != "all":
            q = q.filter(func.lower(Property.country) == norm_co)
    if (st := request.args.get("state")):
        st_clean = st.strip()
        if st_clean and st_clean.lower() != "all":
            q = q.filter(Property.state.ilike(f"%{st_clean}%"))
    if (ct := request.args.get("city")):
        ct_clean = ct.strip()
        if ct_clean and ct_clean.lower() != "all":
            q = q.filter(Property.city.ilike(f"%{ct_clean}%"))
    if (loc := request.args.get("locality")):
        q = q.filter(Property.locality.ilike(f"%{loc.strip()}%"))
    if (zp := (request.args.get("zip_code") or request.args.get("pin_code"))):
        q = q.filter(Property.zip_code.ilike(f"%{zp.strip()}%"))
    for param, op in [("min_price", lambda v: Property.price >= v), ("max_price", lambda v: Property.price <= v)]:
        if (raw_v := request.args.get(param)):
            try:
                q = q.filter(op(float(raw_v)))
            except ValueError:
                try:
                    q = q.filter(op(parse_property_price(raw_v)))
                except HTTPException:
                    pass
    sort_param = (request.args.get("sort") or "").strip().lower()
    order_col = Property.price.asc() if sort_param == "price_asc" else (
        Property.price.desc() if sort_param == "price_desc" else Property.id.desc()
    )
    payload = serialize_model(q.order_by(order_col).offset(request.args.get("skip", 0, type=int)).limit(request.args.get("limit", 100, type=int)).all())
    cache_set_json(cache_key, payload, 180)
    return jsonify(payload)
@app.route("/api/properties/my-properties", methods=["GET"])
def get_my_properties():
    u = get_current_user_from_request(g.db)
    return jsonify(
        cache_get_or_set(
            f"user:{u.id}:my_props",
            120,
            lambda: serialize_model(
                g.db.query(Property)
                .options(selectinload(Property.images), selectinload(Property.owner))
                .filter(Property.owner_id == u.id)
                .all()
            ),
        )
    )
@app.route("/api/properties/<int:property_id>", methods=["GET", "PUT", "DELETE"])
def property_detail(property_id):
    if request.method == "GET":
        cache_key = f"props:item:{property_id}"
        if (cached := cache_get_json(cache_key)) is not None:
            return jsonify(cached)
    db = g.db
    prop = (
        db.query(Property)
        .options(selectinload(Property.images), selectinload(Property.owner))
        .filter(Property.id == property_id)
        .first()
    )
    if not prop: raise HTTPException(404, "Property not found")
    if request.method == "GET":
        payload = serialize_model(prop)
        cache_set_json(f"props:item:{property_id}", payload, 300)
        return jsonify(payload)
    u = get_current_user_from_request(db)
    if prop.owner_id != u.id and not is_admin_or_staff(u): raise HTTPException(403, "Not enough permissions")
    prop_owner_id = prop.owner_id
    if request.method == "DELETE":
        db.query(PropertyImage).filter(PropertyImage.property_id == prop.id).delete()
        db.query(ServiceRequest).filter(ServiceRequest.property_id == prop.id).update({"property_id": None})
        db.delete(prop); db.commit()
        _invalidate_property_caches(property_id, owner_id=prop_owner_id)
        return to_response({"message": "Property deleted successfully"})
    d = PropertyUpdate(**(request.get_json(silent=True) or {})).dict(exclude_unset=True); imgs = d.pop("image_urls", None)
    allowed_cols = {c.name for c in Property.__table__.columns} - {"id", "owner_id", "created_at", "updated_at"}
    d = {k: v for k, v in d.items() if k in allowed_cols}
    if "property_type" in d and d["property_type"] is not None:
        d["property_type"] = _normalize_property_type(d["property_type"])
    effective_type = d.get("property_type") or _enum_str(prop.property_type, "RESIDENTIAL")
    if "price" in d:
        d["price"] = parse_property_price(d["price"])
    if "listing_type" in d and d["listing_type"] is not None:
        lt = str(d["listing_type"]).strip().lower()
        d["listing_type"] = lt if lt in ("sale", "rent") else "sale"
    if "locality" in d:
        loc_clean = str(d.get("locality") or "").strip()
        d["locality"] = loc_clean[:150] if loc_clean else None
    if "country" in d:
        d["country"] = _normalize_country_code(d.get("country"))
    effective_country = d["country"] if "country" in d else prop.country
    if "zip_code" in d or ("country" in d and effective_country == "in"):
        target_zip = d["zip_code"] if "zip_code" in d else prop.zip_code
        d["zip_code"] = _validate_country_postal_code(effective_country, target_zip)
    _apply_normalized_property_specs(d, effective_type, is_partial=True, existing_prop=prop)
    for k, v in d.items(): setattr(prop, k, v)
    if imgs is not None:
        norm_imgs = _normalize_property_image_list(imgs)
        db.query(PropertyImage).filter(PropertyImage.property_id == prop.id).delete()
        for idx, iu in enumerate(norm_imgs):
            db.add(PropertyImage(property_id=prop.id, image_url=iu, is_primary=(idx == 0)))
    db.commit(); db.refresh(prop)
    _invalidate_property_caches(property_id, owner_id=prop_owner_id)
    return to_response(prop)
@app.route("/api/properties/upload-media", methods=["POST"])
def upload_property_media():
    u = get_current_user_from_request(g.db)
    _enforce_rate_limit("upload_media", 30, 60, str(u.id))
    f = request.files.get("file")
    if not f or not f.filename: raise HTTPException(400, "No file uploaded")
    ext = os.path.splitext(f.filename)[1].lower()
    if ext not in {".jpg", ".jpeg", ".png", ".webp", ".gif", ".jfif", ".avif", ".bmp", ".mp4", ".webm", ".mov", ".m4v"}: raise HTTPException(400, "Unsupported file format")
    data = f.read()
    if not data: raise HTTPException(400, "Uploaded file is empty")
    os.makedirs(UPLOADS_DIR, exist_ok=True)
    safe_base = re.sub(r"[^A-Za-z0-9._-]", "_", os.path.basename(f.filename or "media")).strip("._") or "media"
    if not safe_base.lower().endswith(ext):
        safe_base = f"{safe_base}{ext}"
    name = f"{int(time.time())}_{u.id}_{uuid.uuid4().hex[:8]}_{safe_base}"
    with open(os.path.join(UPLOADS_DIR, name), "wb") as dst: dst.write(data)
    return to_response({"url": f"/uploads/{name}", "filename": f.filename, "is_video": ext in {".mp4", ".webm", ".mov", ".m4v"}})
@app.route("/api/consultations", methods=["GET", "POST"], strict_slashes=False)
def consultations_root():
    db, u = g.db, get_current_user_from_request(g.db)
    if request.method == "GET": return to_response(db.query(Consultation).filter(Consultation.user_id == u.id).all())
    _enforce_rate_limit("consultations", 15, 300, str(u.id))
    cd = ConsultationCreate(**(request.get_json(silent=True) or {})).dict()
    cd.update(property_types=str(cd.get("property_types")), challenges=str(cd.get("challenges")), features=str(cd.get("features")), user_id=u.id)
    c = Consultation(**cd); db.add(c); db.commit(); db.refresh(c)
    _invalidate_admin_caches(); _invalidate_user_caches(u.id)
    return to_response(c)
@app.route("/api/consultations/<int:cid>", methods=["GET"])
def get_consultation(cid):
    u, c = get_current_user_from_request(g.db), g.db.query(Consultation).filter(Consultation.id == cid).first()
    if not c or (c.user_id != u.id and not is_admin_or_staff(u)): raise HTTPException(404, "Consultation not found")
    return to_response(c)
@app.route("/api/consultations/admin/all", methods=["GET"])
def get_all_consultations():
    require_admin(); q = g.db.query(Consultation)
    if request.args.get("status_filter"): q = q.filter(Consultation.status == request.args.get("status_filter"))
    return to_response(q.offset(request.args.get("skip", 0, type=int)).limit(request.args.get("limit", 100, type=int)).all())
@app.route("/api/consultations/<int:cid>/status", methods=["PUT"])
def update_consultation_status(cid):
    require_admin(); d = request.get_json(silent=True) or {}; st, c = d.get("status") or d.get("new_status") or request.args.get("status") or request.args.get("new_status"), g.db.query(Consultation).get(cid)
    if not c: raise HTTPException(404, "Consultation not found")
    c.status = st; g.db.commit()
    _invalidate_admin_caches(); _invalidate_user_caches(c.user_id)
    return to_response({"message": f"Consultation status updated to {st}"})
@app.route("/api/services", methods=["GET", "POST"], strict_slashes=False)
def services_root():
    db, u = g.db, get_current_user_from_request(g.db)
    if request.method == "GET": return to_response(db.query(ServiceRequest).filter(ServiceRequest.user_id == u.id).all())
    _enforce_rate_limit("services", 20, 300, str(u.id))
    sd = ServiceRequestCreate(**(request.get_json(silent=True) or {})).dict()
    sr = ServiceRequest(**sd, user_id=u.id); db.add(sr); db.commit(); db.refresh(sr)
    _invalidate_admin_caches(); _invalidate_user_caches(u.id)
    return to_response(sr)
@app.route("/api/services/<int:sid>", methods=["GET", "PUT", "DELETE"])
def service_detail(sid):
    db, u = g.db, get_current_user_from_request(g.db); sr = db.query(ServiceRequest).get(sid)
    if not sr or (sr.user_id != u.id and not is_admin_or_staff(u)): raise HTTPException(404, "Service request not found")
    if request.method == "GET": return to_response(sr)
    sr_uid = sr.user_id
    if request.method == "DELETE":
        db.delete(sr); db.commit(); _invalidate_admin_caches(); _invalidate_user_caches(sr_uid)
        return to_response({"message": "Service request deleted successfully"})
    d = ServiceRequestUpdate(**(request.get_json(silent=True) or {})).dict(exclude_unset=True)
    for k, v in d.items(): setattr(sr, k, v)
    db.commit(); db.refresh(sr); _invalidate_admin_caches(); _invalidate_user_caches(sr_uid); return to_response(sr)
@app.route("/api/services/admin/all", methods=["GET"])
def get_all_services():
    require_admin(); q = g.db.query(ServiceRequest)
    if request.args.get("status_filter"): q = q.filter(ServiceRequest.status == request.args.get("status_filter"))
    if request.args.get("service_type"): q = q.filter(ServiceRequest.service_type == request.args.get("service_type"))
    return to_response(q.offset(request.args.get("skip", 0, type=int)).limit(request.args.get("limit", 100, type=int)).all())

def check_role(role: str) -> User:
    u = get_current_user_from_request(g.db)
    if get_user_type_str(u) != role: raise HTTPException(403, f"Access denied. {role.capitalize()} only.")
    return u
def check_consultant() -> User: return check_role("consultant")
@app.route("/api/consultant/profile", methods=["GET", "PUT"])
def consultant_profile():
    db, u = g.db, check_consultant(); prof = db.query(ConsultantProfile).filter(ConsultantProfile.user_id == u.id).first()
    if not prof: prof = ConsultantProfile(user_id=u.id, primary_email=u.email, primary_phone=u.phone, mobile_phone=u.phone, license_number="Not provided", years_experience=0, specialization="Not specified", total_sales_volume=0.0, properties_sold=0, average_sale_price=0.0, client_satisfaction=0.0); db.add(prof); db.commit(); db.refresh(prof)
    if request.method == "GET": return to_response(prof)
    d = ConsultantProfileUpdate(**(request.get_json(silent=True) or {})).dict(exclude_unset=True)
    for k, v in d.items(): setattr(prof, k, v)
    db.commit(); db.refresh(prof)
    _invalidate_consultant_caches(u.id)
    return to_response(prof)
@app.route("/api/consultant/stats", methods=["GET"])
def get_consultant_stats():
    db, u = g.db, check_consultant()
    def _build():
        p = db.query(ConsultantProfile).filter(ConsultantProfile.user_id == u.id).first()
        return {"active_clients": db.query(Client).filter(Client.consultant_id == u.id, Client.status == "active").count(), "total_clients": db.query(Client).filter(Client.consultant_id == u.id).count(), "active_leads": db.query(Lead).filter(Lead.consultant_id == u.id, Lead.status.in_(["new", "contacted", "qualified", "proposal", "negotiation"])).count(), "total_leads": db.query(Lead).filter(Lead.consultant_id == u.id).count(), "properties_sold": p.properties_sold if p else 0, "total_sales_volume": p.total_sales_volume if p else 0, "years_experience": p.years_experience if p else 0, "client_satisfaction": p.client_satisfaction if p else 0}
    return jsonify(cache_get_or_set(f"consultant:{u.id}:stats", 60, _build))
def crud_consultant(model, item_id=None, create_schema=None, update_schema=None):
    db, u = g.db, check_consultant()
    if request.method == "GET": return to_response(db.query(model).filter(model.consultant_id == u.id).all())
    if request.method == "POST":
        d = (create_schema(**(request.get_json(silent=True) or {})).dict() if create_schema else (request.get_json(silent=True) or {}))
        obj = model(**d, consultant_id=u.id); db.add(obj); db.commit(); db.refresh(obj)
        _invalidate_consultant_caches(u.id); _invalidate_admin_caches()
        return to_response(obj)
    obj = db.query(model).get(item_id)
    if not obj or obj.consultant_id != u.id: raise HTTPException(404, f"{model.__name__} not found")
    if request.method == "DELETE":
        db.delete(obj); db.commit()
        _invalidate_consultant_caches(u.id); _invalidate_admin_caches()
        return to_response({"message": f"{model.__name__} deleted successfully"})
    d = (update_schema(**(request.get_json(silent=True) or {})).dict(exclude_unset=True) if update_schema else (request.get_json(silent=True) or {}))
    for k, v in d.items(): setattr(obj, k, v)
    db.commit(); db.refresh(obj)
    _invalidate_consultant_caches(u.id); _invalidate_admin_caches()
    return to_response(obj)
@app.route("/api/consultant/clients", methods=["GET", "POST"])
@app.route("/api/consultant/clients/<int:cid>", methods=["PUT", "DELETE"])
def consultant_clients(cid=None): return crud_consultant(Client, item_id=cid, create_schema=ClientCreate, update_schema=ClientUpdate)
@app.route("/api/consultant/leads", methods=["GET", "POST"])
@app.route("/api/consultant/leads/<int:lid>", methods=["PUT", "DELETE"])
def consultant_leads(lid=None): return crud_consultant(Lead, item_id=lid, create_schema=LeadCreate, update_schema=LeadUpdate)
@app.route("/api/consultant/services", methods=["GET", "POST"])
@app.route("/api/consultant/services/<int:sid>", methods=["PUT", "DELETE"])
def consultant_services(sid=None): return crud_consultant(Service, item_id=sid, create_schema=ServiceCreate, update_schema=ServiceUpdate)
@app.route("/api/consultants", methods=["GET"])
def get_consultants():
    cache_key = "consultants:list"
    if (cached := cache_get_json(cache_key)) is not None:
        return jsonify(cached)
    db = g.db
    consultants = db.query(User).filter(User.user_type == "consultant").all()
    profiles = {p.user_id: p.specialization for p in db.query(ConsultantProfile).all()}
    out = []
    for c in consultants:
        item = serialize_model(c)
        item["specialization"] = profiles.get(c.id) or "Luxury Estates"
        out.append(item)
    cache_set_json(cache_key, out, 300)
    return jsonify(out)
@app.route("/api/consultant/consultation-requests", methods=["GET", "POST"])
def consultant_requests():
    db, u = g.db, get_current_user_from_request(g.db)
    if request.method == "GET":
        if get_user_type_str(u) == "consultant":
            return to_response(db.query(ConsultationRequest).filter(ConsultationRequest.consultant_id == u.id).order_by(desc(ConsultationRequest.created_at)).all())
        return to_response(db.query(ConsultationRequest).filter(ConsultationRequest.owner_id == u.id).order_by(desc(ConsultationRequest.created_at)).all())
    d = ConsultationRequestCreate(**(request.get_json(silent=True) or {})).dict()
    cons = db.query(User).get(d.get("consultant_id"))
    if not cons or get_user_type_str(cons) != "consultant": raise HTTPException(404, "Consultant not found")
    d["preferred_date"] = _parse_iso_dt(d.get("preferred_date"))
    allowed_cols = {c.name for c in ConsultationRequest.__table__.columns} - {"id", "owner_id", "owner_name", "owner_email", "owner_phone", "status", "created_at", "updated_at"}
    fields = {k: v for k, v in d.items() if k in allowed_cols}
    cr = ConsultationRequest(**fields, owner_id=u.id, owner_name=f"{u.first_name} {u.last_name}".strip(), owner_email=u.email, owner_phone=u.phone)
    db.add(cr); db.commit(); db.refresh(cr)
    _invalidate_consultant_caches(cr.consultant_id); _invalidate_admin_caches()
    return to_response(cr)
@app.route("/api/consultant/consultation-requests/<int:rid>", methods=["GET"])
def get_consultation_request_item(rid):
    u, cr = check_consultant(), g.db.query(ConsultationRequest).get(rid)
    if not cr or cr.consultant_id != u.id: raise HTTPException(404, "Consultation request not found")
    return to_response(cr)
@app.route("/api/consultant/consultation-requests/<int:rid>/<act>", methods=["PUT"])
def update_cr_action(rid, act):
    db, u, cr = g.db, check_consultant(), g.db.query(ConsultationRequest).get(rid)
    if not cr or cr.consultant_id != u.id: raise HTTPException(404, "Consultation request not found")
    if act in ("accept", "reject") and cr.status != "pending": raise HTTPException(400, "Only pending requests can be updated")
    if act == "schedule":
        if cr.status != "accepted": raise HTTPException(400, "Only accepted requests can be scheduled")
        d = request.get_json(silent=True) or {}; (setattr(cr, "scheduled_date", _parse_iso_dt(d["scheduled_date"])) if d.get("scheduled_date") else None); (setattr(cr, "scheduled_time", d["scheduled_time"]) if d.get("scheduled_time") else None)
    elif act == "complete" and cr.status != "scheduled": raise HTTPException(400, "Only scheduled consultations can be completed")
    cr.status, cr.updated_at = {"accept": "accepted", "reject": "rejected", "schedule": "scheduled", "complete": "completed"}.get(act, cr.status), func.now()
    db.commit(); _invalidate_consultant_caches(u.id); _invalidate_admin_caches()
    return to_response({"message": f"Consultation request {cr.status}"})

@app.route("/api/admin/dashboard/test", methods=["GET"])
def test_admin_dashboard(): require_admin(); return to_response({"status": "success", "message": "Admin dashboard API is working", "total_users": g.db.query(User).count(), "user_type": get_user_type_str(get_current_user_from_request(g.db))})
@app.route("/api/admin/dashboard/stats", methods=["GET"])
def get_admin_dashboard_stats():
    db, u = g.db, require_admin()
    live_online = get_online_users_count()
    online_cnt = live_online if live_online is not None else len(active_sessions)
    if (cached := cache_get_json("admin:stats")) is not None:
        cached["online_users"] = online_cnt
        return jsonify(cached)
    tot_u, tot_p = db.query(User).count(), db.query(Property).count(); rev = tot_p * 25000
    payload = {"total_users": tot_u, "total_owners": db.query(User).filter(User.user_type == "owner").count(), "total_consultants": db.query(User).filter(User.user_type == "consultant").count(), "total_properties": tot_p, "active_properties": db.query(Property).filter(Property.is_available == True).count(), "total_consultations": db.query(Consultation).count(), "pending_consultations": db.query(Consultation).filter(Consultation.status == "pending").count(), "total_service_requests": db.query(ServiceRequest).count(), "pending_service_requests": db.query(ServiceRequest).filter(ServiceRequest.status == "pending").count(), "total_revenue": rev, "monthly_revenue": rev // 12, "growth_rate": 15.4, "active_users": db.query(User).filter(User.is_active == True).count(), "online_users": online_cnt, "occupancy_rate": 92.5, "collection_rate": 96.8}
    cache_set_json("admin:stats", payload, 30)
    return jsonify(payload)
@app.route("/api/redis/health", methods=["GET"])
def redis_health_check():
    health = get_redis_health()
    try:
        curr = get_current_user_from_request(g.db)
        if is_admin_or_staff(curr):
            return jsonify(health)
    except HTTPException:
        pass
    return jsonify({
        "enabled": health.get("enabled"),
        "connected": health.get("connected"),
        "mode": health.get("mode"),
        "ping_ms": health.get("ping_ms"),
    })
@app.route("/api/admin/dashboard/system-metrics", methods=["GET"])
def get_system_metrics():
    require_admin()
    payload = collect_all_metrics(online_users_fallback=len(active_sessions))
    payload["redis"] = get_redis_health()
    return jsonify(payload)
@app.route("/api/admin/dashboard/users", methods=["GET"])
def get_admin_dashboard_users():
    require_admin()
    return jsonify(cache_get_or_set("admin:recent_users", 30, lambda: serialize_model(g.db.query(User).order_by(desc(User.created_at)).limit(5).all())))
@app.route("/api/admin/dashboard/consultants", methods=["GET"])
def get_admin_dashboard_consultants():
    db = g.db; require_admin()
    return jsonify(cache_get_or_set("admin:consultants", 60, lambda: [{"id": c.id, "name": f"{c.first_name} {c.last_name}", "email": c.email, "phone": c.phone, "specialization": p.specialization if (p := db.query(ConsultantProfile).filter(ConsultantProfile.user_id == c.id).first()) else "Luxury Estates", "clients_count": db.query(Client).filter(Client.consultant_id == c.id).count(), "leads_count": db.query(Lead).filter(Lead.consultant_id == c.id).count(), "rating": p.client_satisfaction if p else 4.9} for c in db.query(User).filter(User.user_type == "consultant").all()]))
@app.route("/api/admin/dashboard/activity", methods=["GET"])
def get_admin_dashboard_activity():
    db = g.db; require_admin()
    def _build():
        s8 = datetime.now() - timedelta(days=8)
        acts = [{"type": "user_registration", "title": "New User Registration", "description": f"{x.first_name} {x.last_name} registered as {x.user_type}", "timestamp": x.created_at, "icon": "fas fa-user-plus"} for x in db.query(User).filter(User.created_at >= s8).order_by(desc(User.created_at)).limit(10)] + [{"type": "property_added", "title": "Property Added", "description": f"New property '{x.title}' added", "timestamp": x.created_at, "icon": "fas fa-building"} for x in db.query(Property).filter(Property.created_at >= s8).order_by(desc(Property.created_at)).limit(10)] + [{"type": "consultation_request", "title": "Consultation Request", "description": f"Consultation request from {x.first_name} {x.last_name}", "timestamp": x.created_at, "icon": "fas fa-comments"} for x in db.query(Consultation).filter(Consultation.created_at >= s8).order_by(desc(Consultation.created_at)).limit(10)] + [{"type": "service_request", "title": "Service Request", "description": f"Service request: {x.service_type}", "timestamp": x.created_at, "icon": "fas fa-tools"} for x in db.query(ServiceRequest).filter(ServiceRequest.created_at >= s8).order_by(desc(ServiceRequest.created_at)).limit(10)]
        return serialize_model(sorted(acts, key=lambda x: x["timestamp"] or datetime.min, reverse=True))
    return jsonify(cache_get_or_set("admin:activity", 30, _build))
@app.route("/api/admin/dashboard/revenue", methods=["GET"])
def get_admin_dashboard_revenue():
    db = g.db; require_admin()
    if (cached := cache_get_json("admin:revenue")) is not None:
        return jsonify(cached)
    rdata = [{"month": (st := datetime.now().replace(day=1) - timedelta(days=30 * i)).strftime("%b"), "month_full": st.strftime("%B %Y"), "revenue": db.query(Property).filter(Property.created_at >= st, Property.created_at < st + timedelta(days=30)).count() * 1000} for i in range(12)]
    tot, cm = sum((x["revenue"] for x in rdata)), (rdata[-1]["revenue"] if rdata else 0)
    gr = ((cm - rdata[-2]["revenue"]) / rdata[-2]["revenue"] * 100) if len(rdata) >= 2 and rdata[-2]["revenue"] > 0 else 0
    payload = {"monthly_revenue": list(reversed(rdata)), "total_revenue": tot, "average_monthly": tot / 12 if rdata else 0, "weekly_revenue": cm / 4, "quarterly_revenue": sum((x["revenue"] for x in rdata[-3:])), "yearly_revenue": tot, "growth_rate": round(gr, 2), "breakdown": {"property_sales": {"revenue": round(tot * 0.6, 2), "percentage": 60}, "consultations": {"revenue": round(tot * 0.25, 2), "percentage": 25}, "services": {"revenue": round(tot * 0.1, 2), "percentage": 10}, "other": {"revenue": round(tot * 0.05, 2), "percentage": 5}}, "comparisons": {"weekly": {"current": cm / 4, "previous": rdata[-2]["revenue"] / 4 if len(rdata) >= 2 else 0}, "monthly": {"current": cm, "previous": rdata[-2]["revenue"] if len(rdata) >= 2 else 0}, "quarterly": {"current": sum((x["revenue"] for x in rdata[-3:])), "previous": sum((x["revenue"] for x in rdata[-6:-3])) if len(rdata) >= 6 else 0}, "yearly": {"current": tot, "previous": 0}}}
    cache_set_json("admin:revenue", payload, 60)
    return jsonify(payload)
@app.route("/api/admin/dashboard/property-distribution", methods=["GET"])
def get_admin_dashboard_property_distribution():
    require_admin()
    if (cached := cache_get_json("admin:prop_dist")) is not None:
        return jsonify(cached)
    dd = {"RESIDENTIAL": 0, "COMMERCIAL": 0, "OFFICE": 0}
    for pt, cnt in g.db.query(Property.property_type, func.count(Property.id)).group_by(Property.property_type): dd[(pt.value if hasattr(pt, "value") else str(pt)).upper()] = cnt
    payload = [{"type": {"RESIDENTIAL": "Residential", "COMMERCIAL": "Commercial", "OFFICE": "Office"}.get(k, k), "count": cnt} for k, cnt in dd.items() if k in {"RESIDENTIAL", "COMMERCIAL", "OFFICE"}]
    cache_set_json("admin:prop_dist", payload, 60)
    return jsonify(payload)
@app.route("/api/admin/dashboard/maintenance-analytics", methods=["GET"])
def get_admin_dashboard_maintenance_analytics():
    require_admin()
    if (cached := cache_get_json("admin:maint")) is not None:
        return jsonify(cached)
    m, lbls = {"electrician": 0, "plumber": 0, "maid": 0, "hvac": 0, "carpenter": 0, "painter": 0, "other": 0}, {"electrician": "Electrical", "plumber": "Plumbing", "maid": "Cleaning", "hvac": "HVAC", "carpenter": "Carpentry", "painter": "Painting", "other": "Other"}
    for st, cnt in g.db.query(ServiceRequest.service_type, func.count(ServiceRequest.id)).group_by(ServiceRequest.service_type):
        s = (st or "").lower(); k = "electrician" if "electr" in s else ("plumber" if any(x in s for x in ("plumb", "water", "pipe")) else ("maid" if any(x in s for x in ("maid", "clean", "housekeep")) else ("hvac" if any(x in s for x in ("hvac", "air", "cool", "heat")) else ("carpenter" if "carpent" in s or "wood" in s else ("painter" if "paint" in s else "other")))))
        m[k] += cnt
    payload = sorted([{"type": k, "label": lbls[k], "count": v} for k, v in m.items()], key=lambda x: x["count"], reverse=True)
    cache_set_json("admin:maint", payload, 60)
    return jsonify(payload)
@app.route("/api/admin/dashboard/payment-analytics", methods=["GET"])
def get_admin_dashboard_payment_analytics():
    db = g.db; require_admin()
    def _build():
        comp, act_u = db.query(ServiceRequest).filter(ServiceRequest.status == "completed").count(), db.query(User).filter(User.is_active == True).count()
        on_t, late = comp + act_u * 2, db.query(ServiceRequest).filter(ServiceRequest.status.in_(["assigned", "in_progress"])).count()
        over, part = db.query(ServiceRequest).filter(ServiceRequest.status == "pending", ServiceRequest.created_at < datetime.now() - timedelta(days=7)).count(), max(3, 10); tot = max(1, on_t + late + over + part)
        return [{"status": st, "label": st, "count": cnt, "percentage": round(cnt / tot * 100, 1)} for st, cnt in [("On Time", on_t), ("Late", late), ("Overdue", over), ("Partial", part)]]
    return jsonify(cache_get_or_set("admin:payment_analytics", 60, _build))
@app.route("/api/admin/notifications", methods=["GET"])
def get_admin_notifications():
    db, u, ft, lim = g.db, require_admin(), request.args.get("filter_type"), request.args.get("limit", 50, type=int)
    def _build():
        s7 = datetime.now() - timedelta(days=7)
        try:
            notifs = [{"id": f"user_{x.id}", "title": "New User Registration", "message": f"{x.first_name} {x.last_name} registered as {x.user_type}.", "category": "system", "type": "info", "is_read": False, "is_critical": False, "timestamp": x.created_at, "icon": "fas fa-user-plus"} for x in db.query(User).filter(User.created_at >= s7).order_by(desc(User.created_at)).limit(10)] + [{"id": f"property_{x.id}", "title": "Property Added", "message": f'Property "{x.title}" was added.', "category": "system", "type": "info", "is_read": False, "is_critical": False, "timestamp": x.created_at, "icon": "fas fa-building"} for x in db.query(Property).filter(Property.created_at >= s7).order_by(desc(Property.created_at)).limit(10)] + [{"id": f"service_request_{x.id}", "title": "Service Request", "message": f"Service request for {x.service_type} ({x.status}).", "category": "maintenance", "type": "warning" if x.urgency in ["high", "emergency"] else "info", "is_read": False, "is_critical": x.urgency in ["high", "emergency"], "timestamp": x.created_at, "icon": "fas fa-tools"} for x in db.query(ServiceRequest).filter(ServiceRequest.created_at >= s7).order_by(desc(ServiceRequest.created_at)).limit(10)] + [{"id": f"consultation_{x.id}", "title": "Consultation Request", "message": f"Consultation request from {x.first_name} {x.last_name}.", "category": "system", "type": "info", "is_read": False, "is_critical": False, "timestamp": x.created_at, "icon": "fas fa-comments"} for x in db.query(Consultation).filter(Consultation.created_at >= s7).order_by(desc(Consultation.created_at)).limit(10)]
            if (oc := db.query(ServiceRequest).filter(ServiceRequest.status == "pending", ServiceRequest.created_at < s7, ServiceRequest.urgency.in_(["high", "emergency"])).count()) > 0: notifs.append({"id": "system_alert_pending_services", "title": "System Alert", "message": f"{oc} high-priority requests pending >7 days.", "category": "system", "type": "critical", "is_read": False, "is_critical": True, "timestamp": datetime.now(), "icon": "fas fa-exclamation-triangle"})
        except Exception as e: notifs = []; print(f"Notif err: {e}")
        notifs.sort(key=lambda x: x["timestamp"] or datetime.min, reverse=True)
        filt = {"unread": lambda n: not n.get("is_read"), "critical": lambda n: n.get("is_critical"), "system": lambda n: n.get("category") == "system", "payment": lambda n: n.get("category") == "payment", "maintenance": lambda n: n.get("category") == "maintenance"}.get(ft)
        return serialize_model(([n for n in notifs if filt(n)] if filt else notifs)[:lim])
    return jsonify(cache_get_or_set(f"admin:notifications:{ft or 'all'}:{lim}", 30, _build))
@app.route("/api/admin/leads", methods=["GET"])
def get_all_leads():
    db, u = g.db, require_admin()
    return jsonify(cache_get_or_set("admin:leads", 30, lambda: serialize_model([{"id": l.id, "first_name": l.first_name, "last_name": l.last_name, "email": l.email, "phone": l.phone, "source": l.source, "status": l.status, "notes": l.notes, "consultant_name": f"{c.first_name} {c.last_name}" if (c := db.query(User).get(l.consultant_id)) else "Unassigned", "created_at": l.created_at, "updated_at": l.updated_at} for l in db.query(Lead).order_by(desc(Lead.created_at)).all()])))
@app.route("/api/admin/leads/sources", methods=["GET"])
def get_lead_sources_analytics():
    require_admin()
    def _build():
        raw = g.db.query(Lead.source, func.count(Lead.id)).group_by(Lead.source).all(); tot = sum((c for _, c in raw)) or 1
        return {"sources": [{"source": s or "Unknown", "count": c, "percentage": round(c / tot * 100, 1)} for s, c in raw], "total_leads": tot}
    return jsonify(cache_get_or_set("admin:lead_sources", 60, _build))
@app.route("/api/admin/leads/analytics", methods=["GET"])
def get_lead_analytics():
    db = g.db; require_admin()
    def _build():
        tot = db.query(Lead).count()
        mleads = [{"month": (st := datetime.now().replace(day=1) - timedelta(days=30 * i)).strftime("%b"), "count": db.query(Lead).filter(Lead.created_at >= st, Lead.created_at < st + timedelta(days=30)).count()} for i in range(6)]
        return {"total_leads": tot, "active_leads": db.query(Lead).filter(Lead.status.in_(["new", "contacted", "qualified"])).count(), "converted_leads": db.query(Lead).filter(Lead.status == "closed_won").count(), "conversion_rate": round(db.query(Lead).filter(Lead.status == "closed_won").count() / tot * 100, 1) if tot else 0, "monthly_leads": list(reversed(mleads))}
    return jsonify(cache_get_or_set("admin:lead_analytics", 60, _build))

@app.route("/api/market-trends", methods=["GET"], strict_slashes=False)
def get_market_trends():
    db: Session = g.db
    now = datetime.now()
    is_manual_refresh = request.args.get("refresh") in ("1", "true", "yes")
    cache_key = f"market_trends:{now.strftime('%Y-%m-%d-%H')}"
    if not is_manual_refresh and (cached := cache_get_json(cache_key)) is not None:
        return jsonify(cached)
    all_props = db.query(Property).all() if db else []

    hub_defs = [
        ("🇦🇪", "Dubai, UAE", "Palm Jumeirah, Downtown, Emirates Hills", "AED ", {"ae", "uae", "dubai"}, {"dubai", "palm", "emirates", "saadiyat", "barari", "marina"}, 18.4, 8.6, 1821, "Aggressive Capital Inflow", False),
        ("🇮🇳", "India Prime Corridors", "Mumbai, Bengaluru, Goa, Delhi NCR", "₹", {"in", "india", "karnataka", "maharashtra", "delhi", "goa"}, {"mumbai", "worli", "bandra", "bengaluru", "bangalore", "whitefield", "goa", "gurgaon", "delhi"}, 14.2, 7.8, 26829, "High Expansion", True),
        ("🇬🇧", "London, UK", "Mayfair, Kensington, Cotswolds", "£", {"uk", "gb"}, {"london", "mayfair", "kensington", "chelsea", "cotswolds"}, 6.8, 5.4, 2450, "Stable Safe-Haven", False),
        ("🇺🇸", "USA Prime Corridors", "Beverly Hills, Manhattan, Miami, Aspen", "$", {"us", "usa", "ca", "fl", "ny", "new york", "colorado", "texas"}, {"miami", "beverly", "manhattan", "tribeca", "aspen", "los angeles", "california", "new york"}, 12.1, 6.9, 1790, "Wealth Migration", False),
        ("🇸🇬", "Singapore", "District 9, Nassim, Sentosa Cove", "S$", {"sg", "singapore"}, {"singapore", "nassim", "sentosa", "orchard", "marina bay"}, 7.5, 4.8, 2376, "Capital Preservation", False),
        ("🇫🇷", "Paris & Riviera, France", "Paris, Saint-Tropez, French Riviera", "€", {"fr", "france"}, {"paris", "riviera", "saint-tropez", "french"}, 8.3, 5.1, 2421, "Resilient Luxury", False),
    ]

    gh = []
    db_matched_total = 0
    for flag, hub_name, default_corr, curr, state_keys, city_keys, ref_yoy, ref_yield, ref_ppsf, default_sent, is_inr in hub_defs:
        matched = []
        for p in all_props:
            st = (p.state or "").strip().lower()
            ct = (p.city or "").strip().lower()
            if st in state_keys or any(k in ct for k in city_keys):
                matched.append(p)

        sale_valid = [
            p for p in matched
            if (p.listing_type or "").strip().lower() != "rent"
            and p.price and p.price > 0 and p.area_sqft and p.area_sqft > 0
        ]
        avail_cnt = sum(1 for p in matched if p.is_available)
        tot_cnt = len(matched)

        if sale_valid:
            db_matched_total += tot_cnt
            avg_ppsf = sum(float(p.price) / float(p.area_sqft) for p in sale_valid) / len(sale_valid)
            cities = []
            for p in matched:
                c = (p.city or "").strip()
                if c and c not in cities:
                    cities.append(c)
                if len(cities) >= 3:
                    break
            corridors = ", ".join(cities) if cities else default_corr
            if is_inr:
                usd_eq = int(round(avg_ppsf * 0.012))
                avg_str = f"${usd_eq:,} (₹{int(round(avg_ppsf)):,}/sqft)"
            else:
                avg_str = f"{curr}{int(round(avg_ppsf)):,}/sqft"
            avail_pct = int(round((avail_cnt / tot_cnt) * 100)) if tot_cnt else 0
            velocity = f"{avail_cnt}/{tot_cnt} Listed ({avail_pct}% avail.)"
            sentiment = "Very Bullish" if avail_pct >= 80 and tot_cnt >= 5 else default_sent
        else:
            corridors = default_corr
            avg_str = f"${int(round(ref_ppsf * 0.012)):,} (₹{ref_ppsf:,}/sqft)" if is_inr else f"{curr}{ref_ppsf:,}/sqft"
            velocity = f"{avail_cnt} DB / Ref Benchmark" if tot_cnt else "Reference Benchmark"
            sentiment = default_sent

        gh.append({
            "flag": flag,
            "city": f"{flag} {hub_name}",
            "corridors": corridors,
            "avg_price_sqft": avg_str,
            "yoy_appreciation": f"+{ref_yoy:.1f}%",
            "yoy_positive": ref_yoy >= 0,
            "rental_yield": f"{ref_yield:.1f}%",
            "liquidity_velocity": velocity,
            "sentiment": sentiment,
            "db_listings": tot_cnt,
        })

    nxt = now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    has_db_data = db_matched_total > 0
    payload = {
        "as_of": f"{'Portfolio DB' if has_db_data else 'Reference Benchmark'} • {now.strftime('%b %Y')}",
        "is_sample_data": not has_db_data,
        "data_source": f"Live Portfolio Database ({len(all_props)} listings)" if has_db_data else "Reference Benchmark (0 DB listings)",
        "total_db_properties": len(all_props),
        "hourly_update_interval": 3600,
        "last_updated": now.strftime("%I:%M:%S %p") if is_manual_refresh else now.strftime("%I:%M %p"),
        "last_updated_date": now.strftime("%d %b %Y"),
        "next_update_in_seconds": max(1, int((nxt - now).total_seconds())),
        "next_update_time": nxt.strftime("%I:%M %p"),
        "hour_cycle": now.strftime("%Y-%m-%d %H:00"),
        "global_hubs": gh,
        "quarterly_reports": [{"title": "2026 Global Ultra-Prime Wealth & Real Estate Report", "tag": "Macro Wealth Index", "read_time": "12 min read", "date": "October 2026", "summary": "Analyzing capital flight patterns and residential tech corridors.", "download_url": "#"}, {"title": "Cross-Border NRI & Foreign Acquisition Dossier", "tag": "FEMA & Tax Compliance", "read_time": "15 min read", "date": "September 2026", "summary": "Remote Embassy POA registration and Form 15CA/CB fast-track.", "download_url": "#"}, {"title": "Golden Visa & Sovereign Residency Benchmark", "tag": "Global Mobility", "read_time": "9 min read", "date": "August 2026", "summary": "Comparative breakdown of real estate acquisition thresholds.", "download_url": "#"}]
    }
    cache_set_json(cache_key, payload, max(60, int((nxt - now).total_seconds())))
    return jsonify(payload)

class ChatbotRequest(BaseModel): message: str = ""
@app.route("/api/ai-concierge-chat", methods=["POST"])
def ai_concierge_chat():
    _enforce_rate_limit("chat", 30, 60)
    db: Session = g.db
    msg = ((request.get_json(silent=True) or {}).get("message") or "").strip().lower()
    def ans(txt, acts): return to_response({"status": "success", "reply": txt, "quick_actions": acts, "timestamp": datetime.utcnow().isoformat()})
    city_map = {"bengaluru": "Bengaluru", "bangalore": "Bengaluru", "whitefield": "Whitefield", "indiranagar": "Indiranagar", "sadashivanagar": "Sadashivanagar", "mumbai": "Mumbai", "worli": "Worli", "bandra": "Bandra", "delhi": "Delhi", "goa": "Goa", "dubai": "Dubai", "london": "London", "beverly hills": "Beverly Hills", "miami": "Miami Beach", "paris": "Paris"}
    for k, cname in city_map.items():
        if k in msg:
            props = db.query(Property).filter(or_(Property.city.ilike(f"%{cname}%"), Property.address.ilike(f"%{cname}%"))).limit(4).all()
            txt = f"📍 **{cname} Portfolio Spotlight**:\n\n" + ("\n".join([f"• **{p.title}** - {p.price} | {p.bedrooms or 4} BHK | {p.city}" for p in props]) if props else f"No active public listings in {cname}. Contact advisory concierge for private pocket estates.")
            return ans(txt, [{"label": f"🏰 View {cname} Estates", "action": "navigate", "url": f"/property?city={cname}"}, {"label": "💬 WhatsApp Broker", "action": "whatsapp", "text": f"Inquiring about {cname} estates"}])
    rules = [
        ((("maintenance", "service request", "repair", "plumb", "electric"), "🛠️ **Estate Maintenance & Client Services**\nSubmit work orders directly via our Client Services Portal.", [{"label": "🛠️ Submit Service Request", "action": "navigate", "url": "/service"}, {"label": "📋 Service Dashboard", "action": "navigate", "url": "/service-requests"}])), ((("viewing", "tour", "visit", "book appointment"), "📅 **Private Estate Viewings & Helipad Transfers**\nPrivate guided viewings arranged with senior curators.", [{"label": "📅 Book Private Tour", "action": "navigate", "url": "/service#private-viewing"}, {"label": "💬 WhatsApp Concierge", "action": "whatsapp", "text": "Book private viewing"}])),
        ((("guidance value", "circle rate", "kaveri", "stamp duty"), "🏛️ **Karnataka Kaveri 2.0 Guidance Rate Tool**\nCalculate statutory stamp duty and registration cess across 31 Karnataka districts.", [{"label": "🏛️ Guidance Rate Calculator", "action": "navigate", "url": "/investment-dashboard#sr-valuation-tool"}, {"label": "📊 Market Dashboard", "action": "navigate", "url": "/investment-dashboard"}])), ((("pricing", "subscription", "plan", "cost", "fee"), "🏷️ **Advisory Membership & Portfolio Subscriptions**\n• **Sovereign Advisory**: ₹1,250/mo\n• **Presidential Portfolio**: ₹3,150/mo\n• **Royal Dynasty Trust**: Bespoke.", [{"label": "🏷️ Compare Plans", "action": "navigate", "url": "/pricing"}, {"label": "⚡ Instant Subscription", "action": "navigate", "url": "/pricing#payment-section"}])),
        ((("foreign", "nri", "fema", "rbi", "repatriation"), "🌍 **Foreign Investor & NRI Advisory Desk**\n• FEMA Master Direction Compliance\n• NRE/NRO Capital Repatriation (Form 15CA/CB)\n• Remote Embassy POA Registration.", [{"label": "🌍 Foreign Buyer Guide", "action": "navigate", "url": "/foreign-investors"}, {"label": "📋 NRI Verification", "action": "navigate", "url": "/foreign-investors#fema-dossier"}])), ((("contact", "phone", "office", "email", "support", "headquarters"), "📞 **Global Headquarters & Concierge Desks**\n• **Bengaluru Flagship**: +91 (80) 4120-7799\n• **Dubai Desk**: +971 (4) 388-9900\n• **Email**: concierge@primeproperties.com", [{"label": "📞 Call Concierge", "action": "call", "phone": "+918041207799"}, {"label": "💬 WhatsApp Advisory", "action": "whatsapp", "text": "Prime Advisory assistance"}])),
        ((("villa", "penthouse", "mansion", "waterfront", "estate", "property", "buy", "apartment"), "🏰 **Curated Ultra-Prime Inventory**\nBrowse our global collection of trophy penthouses, heritage bungalows, and beachfront estates.", [{"label": "🏰 Explore Properties", "action": "navigate", "url": "/property"}, {"label": "🔍 Search Filters", "action": "navigate", "url": "/properties"}])), ((("hello", "hi", "hey", "greetings", "namaste"), "✨ **Greetings and welcome to Prime Properties Concierge**.\nHow may I assist your portfolio today? Inquire about luxury estates, guidance values, NRI FEMA compliance, or advisory pricing.", [{"label": "🏰 Browse Estates", "action": "navigate", "url": "/property"}, {"label": "🏷️ Advisory Plans", "action": "navigate", "url": "/pricing"}]))
    ]
    for kw_tuple, rep, acts in rules:
        if any(k in msg for k in kw_tuple): return ans(rep, acts)
    return ans("Thank you for contacting Prime Properties Advisory Concierge.\nI can assist with properties, Kaveri 2.0 SR guidance rates, foreign/NRI compliance, pricing plans, and maintenance tickets.", [{"label": "🏰 Explore Properties", "action": "navigate", "url": "/property"}, {"label": "🏛️ SR Calculator", "action": "navigate", "url": "/investment-dashboard#sr-valuation-tool"}, {"label": "🏷️ Pricing Plans", "action": "navigate", "url": "/pricing"}, {"label": "💬 WhatsApp Desk", "action": "whatsapp", "text": f"Hello Prime Concierge: {msg}"}])

if __name__ == "__main__":
    from werkzeug.serving import run_simple
    print("\n" + "=" * 60 + "\n  [+] Pure Flask Platform Running at: http://127.0.0.1:8000\n" + "=" * 60 + "\n")
    run_simple("127.0.0.1", 8000, app, use_reloader=True, use_debugger=True, threaded=True)