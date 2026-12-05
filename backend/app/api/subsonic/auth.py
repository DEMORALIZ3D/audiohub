import hashlib
import secrets
from typing import Dict, List, Optional
from fastapi import Request
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from ...models import User
from ..v1.auth import hash_password


class SubsonicAuthError(Exception):
    """Subsonic API error raised when authentication parameters are missing or invalid."""

    def __init__(self, code: int, message: str):
        self.code = code
        self.message = message
        super().__init__(message)


async def extract_subsonic_params(request: Request) -> Dict[str, List[str]]:
    """
    Collect all OpenSubsonic/Subsonic parameters from both URL query string
    and POST application/x-www-form-urlencoded or multipart/form-data bodies (formPost).
    """
    params: Dict[str, List[str]] = {}
    for k, v in request.query_params.multi_items():
        params.setdefault(k, []).append(v)

    if request.method == "POST":
        ct = (request.headers.get("content-type") or "").lower()
        if "application/x-www-form-urlencoded" in ct or "multipart/form-data" in ct:
            try:
                form = await request.form()
                for k, v in form.multi_items():
                    if isinstance(v, str):
                        params.setdefault(k, []).append(v)
            except Exception:
                pass
    return params


def param_first(params: Dict[str, List[str]], key: str, default: Optional[str] = None) -> Optional[str]:
    vals = params.get(key)
    if vals:
        return vals[0]
    return default


def param_list(params: Dict[str, List[str]], key: str) -> List[str]:
    return [v for v in params.get(key, []) if v is not None and v != ""]


def _decode_subsonic_password(raw_p: str) -> Optional[str]:
    if raw_p.startswith("enc:"):
        hex_part = raw_p[4:]
        try:
            return bytes.fromhex(hex_part).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            return None
    return raw_p


def authenticate_subsonic_user(
    params: Dict[str, List[str]],
    db: Session,
    allow_anonymous_probe: bool = False,
) -> Optional[User]:
    """
    Authenticate a Subsonic / OpenSubsonic client request supporting:
      1. apiKey (matches User.subsonic_api_key or User.id)
      2. u + p / enc:<hex> (matches AudioHub login password OR User.subsonic_api_key)
      3. u + t + s (MD5 token auth: md5(subsonic_api_key + s) == t)
    """
    api_key = param_first(params, "apiKey")
    u = param_first(params, "u")
    p = param_first(params, "p")
    t = param_first(params, "t")
    s = param_first(params, "s")

    has_any_cred = any(v is not None and v != "" for v in (api_key, u, p, t, s))

    # 1. OpenSubsonic apiKeyAuthentication
    if api_key:
        user = (
            db.query(User)
            .filter(
                User.is_active == True,
                or_(User.subsonic_api_key == api_key, User.id == api_key),
            )
            .first()
        )
        if user:
            return user
        raise SubsonicAuthError(40, "Wrong username or password")

    # 2 & 3. Username + password / hex / MD5 token+salt
    if u is not None and u.strip() != "":
        ident = u.strip().lower()
        user = (
            db.query(User)
            .filter(
                User.is_active == True,
                or_(func.lower(User.username) == ident, func.lower(User.email) == ident),
            )
            .first()
        )
        if not user:
            raise SubsonicAuthError(40, "Wrong username or password")

        if p is not None and p != "":
            plain_p = _decode_subsonic_password(p)
            if plain_p is None:
                raise SubsonicAuthError(40, "Wrong username or password")

            if user.password_hash == hash_password(plain_p):
                return user
            if user.subsonic_api_key and secrets.compare_digest(user.subsonic_api_key, plain_p):
                return user
            raise SubsonicAuthError(40, "Wrong username or password")

        if t is not None and t != "" and s is not None and s != "":
            if not user.subsonic_api_key:
                raise SubsonicAuthError(40, "Wrong username or password")
            expected = hashlib.md5(
                (user.subsonic_api_key + s).encode("utf-8")
            ).hexdigest().lower()
            if secrets.compare_digest(expected, t.strip().lower()):
                return user
            raise SubsonicAuthError(40, "Wrong username or password")

        raise SubsonicAuthError(40, "Wrong username or password")

    if has_any_cred:
        raise SubsonicAuthError(40, "Wrong username or password")

    if allow_anonymous_probe:
        return None

    raise SubsonicAuthError(10, "Required parameter is missing")
