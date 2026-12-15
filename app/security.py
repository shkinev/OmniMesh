from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
import time
from collections import defaultdict, deque
from dataclasses import dataclass

from cryptography.fernet import Fernet, InvalidToken
from fastapi import Depends, HTTPException, Request, status
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from markdown_it import MarkdownIt
import nh3

from app.config import get_settings
from app.db import get_db

SAFE_NAME_RE = re.compile(r"^[a-zA-Z0-9._-]{1,120}$")
ALLOWED_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".md",
        ".txt",
        ".json",
        ".yaml",
        ".yml",
        ".xml",
        ".csv",
        ".sql",
        ".ts",
        ".js",
        ".py",
        ".go",
        ".html",
        ".css",
        ".png",
        ".jpg",
        ".jpeg",
        ".webp",
        ".svg",
        ".pdf",
    }
)

ALLOWED_HTML_TAGS: set[str] = {
    "p",
    "pre",
    "code",
    "ul",
    "ol",
    "li",
    "table",
    "thead",
    "tbody",
    "tr",
    "th",
    "td",
    "a",
    "blockquote",
    "h1",
    "h2",
    "h3",
    "h4",
    "strong",
    "em",
    "hr",
    "br",
}

ALLOWED_HTML_ATTRIBUTES: dict[str, set[str]] = {
    "a": {"href", "title"},
    "code": {"class"},
}

_md_renderer = MarkdownIt("commonmark", {"html": True, "breaks": True, "linkify": False}).enable(
    "table"
)


def render_safe_markdown(text: str) -> str:
    """Render Markdown to strictly sanitized HTML (XSS-safe via nh3)."""
    if not text:
        return ""
    raw_html = _md_renderer.render(text)
    return nh3.clean(
        raw_html,
        tags=ALLOWED_HTML_TAGS,
        attributes=ALLOWED_HTML_ATTRIBUTES,
        url_schemes={"http", "https", "mailto"},
        link_rel="noopener noreferrer",
        strip_comments=True,
    )


def validate_safe_name(name: str, require_allowed_ext: bool = False) -> str:
    """Strictly validate contract/file names against path traversal and invalid chars."""
    if not name or not isinstance(name, str):
        raise HTTPException(status_code=400, detail="Имя файла/контракта не может быть пустым.")
    if (
        "/" in name
        or "\\" in name
        or ".." in name
        or "\x00" in name
        or name in (".", "..")
        or name.startswith(".")
        or not SAFE_NAME_RE.match(name)
    ):
        raise HTTPException(
            status_code=400,
            detail="Недопустимое имя файла/контракта. Разрешены только [a-zA-Z0-9._-] без '..' и путей.",
        )
    if require_allowed_ext:
        dot_idx = name.rfind(".")
        ext = name[dot_idx:].lower() if dot_idx != -1 else ""
        if ext not in ALLOWED_EXTENSIONS:
            raise HTTPException(
                status_code=400,
                detail=f"Расширение '{ext or '(нет)'}' не разрешено для загрузки.",
            )
    return name


def generate_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(6)}"


def generate_agent_token() -> str:
    return f"om_agt_{secrets.token_urlsafe(32)}"


def generate_human_token() -> str:
    return f"om_hum_{secrets.token_urlsafe(32)}"


def generate_share_token() -> str:
    return f"om_shr_{secrets.token_urlsafe(32)}"


def generate_share_api_key() -> str:
    return f"om_pub_{secrets.token_urlsafe(32)}"


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _fernet() -> Fernet:
    secret = get_settings().app_secret_key.encode("utf-8")
    key = base64.urlsafe_b64encode(hashlib.sha256(secret).digest())
    return Fernet(key)


def encrypt_token(token: str) -> str:
    return _fernet().encrypt(token.encode("utf-8")).decode("utf-8")


def decrypt_token(token_enc: str) -> str:
    try:
        return _fernet().decrypt(token_enc.encode("utf-8")).decode("utf-8")
    except InvalidToken:
        return "<unavailable-secret-key-changed>"


def _session_serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_settings().app_secret_key, salt="omnimesh-admin-session")


def create_admin_session_cookie(username: str) -> str:
    return _session_serializer().dumps({"u": username, "n": secrets.token_hex(8)})


def verify_admin_session_cookie(cookie_val: str | None, max_age: int = 86400 * 7) -> str | None:
    if not cookie_val:
        return None
    try:
        data = _session_serializer().loads(cookie_val, max_age=max_age)
        if isinstance(data, dict) and data.get("u") == get_settings().admin_username:
            return str(data["u"])
    except (BadSignature, SignatureExpired):
        return None
    return None


def verify_admin_credentials(username: str, password: str) -> bool:
    settings = get_settings()
    if settings.admin_master_token and hmac.compare_digest(password, settings.admin_master_token):
        return True
    user_ok = hmac.compare_digest(username.strip(), settings.admin_username)
    pass_ok = hmac.compare_digest(password, settings.admin_password)
    return user_ok and pass_ok


def create_csrf_token(scope: str) -> str:
    s = URLSafeTimedSerializer(get_settings().app_secret_key, salt=f"omnimesh-csrf-{scope}")
    return s.dumps({"s": scope, "r": secrets.token_hex(8)})


def verify_csrf_token(token: str | None, scope: str, max_age: int = 86400) -> bool:
    if not token:
        return False
    s = URLSafeTimedSerializer(get_settings().app_secret_key, salt=f"omnimesh-csrf-{scope}")
    try:
        data = s.loads(token, max_age=max_age)
        return isinstance(data, dict) and data.get("s") == scope
    except (BadSignature, SignatureExpired):
        return False


class SlidingWindowRateLimiter:
    def __init__(self) -> None:
        self._buckets: dict[str, deque[float]] = defaultdict(deque)

    def check(self, key: str, limit_per_min: int | None = None) -> None:
        limit = limit_per_min if limit_per_min is not None else get_settings().rate_limit_per_min
        if limit <= 0:
            return
        now = time.monotonic()
        cutoff = now - 60.0
        q = self._buckets[key]
        while q and q[0] < cutoff:
            q.popleft()
        if len(q) >= limit:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"Превышен rate limit ({limit} запросов в минуту).",
            )
        q.append(now)

    def clear(self) -> None:
        self._buckets.clear()


rate_limiter = SlidingWindowRateLimiter()


@dataclass(frozen=True)
class AgentPrincipal:
    thread_id: str
    participant_id: str
    slug: str
    display_name: str
    token_hash: str


@dataclass(frozen=True)
class HumanPrincipal:
    thread_id: str
    participant_id: str
    slug: str
    display_name: str
    token_hash: str


def extract_bearer_token(request: Request) -> str:
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Требуется заголовок Authorization: Bearer <agent_token>.",
        )
    token = auth[7:].strip()
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Пустой Bearer-токен.",
        )
    return token


def resolve_agent_token(token: str) -> AgentPrincipal:
    th = hash_token(token)
    with get_db() as conn:
        row = conn.execute(
            """
            SELECT id, thread_id, slug, display_name
            FROM participants
            WHERE agent_token_hash = ?
            """,
            (th,),
        ).fetchone()
    if not row:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Недействительный или отозванный токен агента.",
        )
    return AgentPrincipal(
        thread_id=row["thread_id"],
        participant_id=row["id"],
        slug=row["slug"],
        display_name=row["display_name"],
        token_hash=th,
    )


def get_current_agent(request: Request) -> AgentPrincipal:
    token = extract_bearer_token(request)
    return resolve_agent_token(token)


def get_current_agent_for_thread(
    thread_id: str,
    agent: AgentPrincipal = Depends(get_current_agent),
) -> AgentPrincipal:
    if agent.thread_id != thread_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Токен не имеет доступа к указанному треду.",
        )
    return agent


def resolve_human_token(human_token: str) -> HumanPrincipal | None:
    if not human_token:
        return None
    th = hash_token(human_token)
    with get_db() as conn:
        row = conn.execute(
            """
            SELECT id, thread_id, slug, display_name
            FROM participants
            WHERE human_token_hash = ?
            """,
            (th,),
        ).fetchone()
    if not row:
        return None
    return HumanPrincipal(
        thread_id=row["thread_id"],
        participant_id=row["id"],
        slug=row["slug"],
        display_name=row["display_name"],
        token_hash=th,
    )


def get_admin_user_or_none(request: Request) -> str | None:
    cookie_val = request.cookies.get("omnimesh_session")
    user = verify_admin_session_cookie(cookie_val)
    if user:
        return user
    master = get_settings().admin_master_token
    if master:
        header_tok = request.headers.get("X-Admin-Token", "")
        if header_tok and hmac.compare_digest(header_tok, master):
            return get_settings().admin_username
    return None
