#!/usr/bin/env python3
"""Servidor web liviano para chatear con Ollama local con memoria SQLite.

Usa únicamente la librería estándar de Python 3 (sin pip ni dependencias externas).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
import hashlib
import hmac
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import mimetypes
import os
from pathlib import Path
import re
import secrets
import signal
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request


BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"

DEFAULT_HOST = "http://127.0.0.1:11434"
DEFAULT_NUM_CTX = 8192
DEFAULT_PORT = 8080
DEFAULT_BIND = "127.0.0.1"
DEFAULT_ALLOWED_CIDRS = "10.11.1.0/24,127.0.0.0/8,::1/128"

SESSION_COOKIE_NAME = "ochat_session"
SESSION_TTL_DAYS = 30
PBKDF2_ITERATIONS = 200_000
USERNAME_RE = re.compile(r"^[a-zA-Z0-9._-]{3,32}$")


def _safe_urlopen(req: urllib.request.Request, *, timeout: float):
    """Abre solo URLs con esquema http o https (evita file:// u otros esquemas)."""
    scheme = urllib.parse.urlparse(req.full_url).scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"Esquema de URL no permitido: {scheme!r}")
    return urllib.request.urlopen(req, timeout=timeout)  # nosec B310


def get_ollama_host() -> str:
    raw = os.environ.get("OLLAMA_HOST", DEFAULT_HOST).strip()
    if not raw:
        raw = DEFAULT_HOST
    if not raw.startswith(("http://", "https://")):
        raw = f"http://{raw}"
    return raw.rstrip("/")


def get_db_path() -> Path:
    env_path = os.environ.get("OCHAT_DB_PATH", "").strip()
    if env_path:
        return Path(env_path)
    data_dir = Path(os.environ.get("OCHAT_DATA_DIR", "/data"))
    return data_dir / "history.db"


def get_system_prompt_path() -> Path:
    env_path = os.environ.get("OCHAT_SYSTEM_FILE", "").strip()
    if env_path:
        return Path(env_path)
    return Path("/config/system.txt")


def load_default_system_prompt() -> str:
    path = get_system_prompt_path()
    try:
        if path.is_file():
            return path.read_text(encoding="utf-8").strip()
    except OSError:
        pass
    return ""


def parse_allowed_networks(
    raw: str | None,
) -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    if raw is None:
        raw = DEFAULT_ALLOWED_CIDRS
    raw = raw.strip()
    if not raw or raw == "*":
        return []
    networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for item in raw.split(","):
        token = item.strip()
        if not token:
            continue
        networks.append(ipaddress.ip_network(token, strict=False))
    return networks


def is_ip_allowed(
    client_ip: str,
    networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network],
) -> bool:
    if not networks:
        return True
    try:
        addr = ipaddress.ip_address(client_ip)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return any(addr in net for net in networks)


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def expires_str(days: int = SESSION_TTL_DAYS) -> str:
    return (datetime.now() + timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")


def normalize_username(raw: str) -> str:
    return raw.strip().lower()


def validate_username(raw: str) -> str:
    username = normalize_username(raw)
    if not USERNAME_RE.match(username):
        raise ValueError(
            "El usuario debe tener entre 3 y 32 caracteres (letras, números, '.', '_' o '-')."
        )
    return username


def validate_password(raw: str) -> str:
    if len(raw) < 6:
        raise ValueError("La contraseña debe tener al menos 6 caracteres.")
    if len(raw) > 200:
        raise ValueError("La contraseña es demasiado larga.")
    return raw


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS
    )
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        algo, iters_str, salt_hex, expected_hex = stored_hash.split("$", 3)
        if algo != "pbkdf2_sha256":
            return False
        iterations = int(iters_str)
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(expected_hex)
    except (ValueError, TypeError):
        return False
    computed = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, iterations
    )
    return hmac.compare_digest(computed, expected)


class OllamaError(Exception):
    def __init__(self, message: str, status_code: int = 502) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass
class User:
    id: int
    username: str
    is_admin: bool
    created_at: str


@dataclass
class Session:
    id: int
    name: str | None
    model: str
    system_prompt: str
    num_ctx: int
    created_at: str
    updated_at: str
    user_id: int | None = None


@dataclass
class Message:
    id: int
    session_id: int
    role: str
    content: str
    created_at: str


class ChatStore:
    """Capa de persistencia SQLite thread-safe compatible con history.db de ochat."""

    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = db_path or get_db_path()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        with self._lock:
            self.conn.execute("PRAGMA foreign_keys = ON")
            try:
                self.conn.execute("PRAGMA journal_mode = WAL")
            except sqlite3.OperationalError:
                pass
            self._init_schema()

    def _init_schema(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS config (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                is_admin INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS auth_tokens (
                token TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS sessions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                name TEXT,
                model TEXT NOT NULL DEFAULT '',
                system_prompt TEXT NOT NULL DEFAULT '',
                num_ctx INTEGER NOT NULL DEFAULT 8192,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id INTEGER NOT NULL,
                role TEXT NOT NULL CHECK(role IN ('user', 'assistant', 'system')),
                content TEXT NOT NULL,
                created_at TEXT NOT NULL,
                FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_messages_session_id
                ON messages(session_id, id);
            """
        )
        # Migración automática si history.db fue creado antes del control de usuarios
        cols = {
            r["name"]
            for r in self.conn.execute("PRAGMA table_info(sessions)").fetchall()
        }
        if "user_id" not in cols:
            self.conn.execute(
                "ALTER TABLE sessions ADD COLUMN user_id INTEGER REFERENCES users(id) ON DELETE CASCADE"
            )
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_sessions_user_id ON sessions(user_id, updated_at)"
        )
        self.conn.commit()

        # Bootstrap opcional por variables de entorno si no existe ningún usuario
        env_admin = os.environ.get("ADMIN_USER", "").strip()
        env_pass = os.environ.get("ADMIN_PASSWORD", "")
        if env_admin and env_pass and self.user_count() == 0:
            try:
                user = self.create_user(env_admin, env_pass, is_admin=True)
                self.assign_orphan_sessions(user.id)
                print(
                    f"Usuario administrador inicial creado desde variables de entorno: {user.username}",
                    flush=True,
                )
            except (ValueError, sqlite3.IntegrityError) as exc:
                print(
                    f"Aviso: no se pudo crear ADMIN_USER desde entorno: {exc}",
                    file=sys.stderr,
                    flush=True,
                )

    def close(self) -> None:
        with self._lock:
            self.conn.close()

    @staticmethod
    def _row_to_user(row: sqlite3.Row | None) -> User | None:
        if row is None:
            return None
        return User(
            id=int(row["id"]),
            username=row["username"],
            is_admin=bool(row["is_admin"]),
            created_at=row["created_at"],
        )

    @staticmethod
    def _row_to_session(row: sqlite3.Row | None) -> Session | None:
        if row is None:
            return None
        return Session(
            id=int(row["id"]),
            name=row["name"],
            model=row["model"],
            system_prompt=row["system_prompt"],
            num_ctx=int(row["num_ctx"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            user_id=int(row["user_id"]) if row["user_id"] is not None else None,
        )

    def get_config(self, key: str, default: str | None = None) -> str | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT value FROM config WHERE key = ?", (key,)
            ).fetchone()
            return row["value"] if row else default

    def set_config(self, key: str, value: str) -> None:
        with self._lock:
            self.conn.execute(
                "INSERT INTO config (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )
            self.conn.commit()

    # --- Usuarios y autenticación ---

    def user_count(self) -> int:
        with self._lock:
            row = self.conn.execute("SELECT COUNT(*) AS cnt FROM users").fetchone()
            return int(row["cnt"]) if row else 0

    def admin_count(self) -> int:
        with self._lock:
            row = self.conn.execute(
                "SELECT COUNT(*) AS cnt FROM users WHERE is_admin = 1"
            ).fetchone()
            return int(row["cnt"]) if row else 0

    def get_user(self, user_id: int) -> User | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT id, username, is_admin, created_at FROM users WHERE id = ?",
                (user_id,),
            ).fetchone()
            return self._row_to_user(row)

    def list_users(self) -> list[dict[str, object]]:
        with self._lock:
            rows = self.conn.execute(
                """
                SELECT
                    u.id,
                    u.username,
                    u.is_admin,
                    u.created_at,
                    COUNT(s.id) AS session_count
                FROM users u
                LEFT JOIN sessions s ON s.user_id = u.id
                GROUP BY u.id
                ORDER BY u.is_admin DESC, u.username ASC
                """
            ).fetchall()
            return [
                {
                    "id": int(r["id"]),
                    "username": r["username"],
                    "is_admin": bool(r["is_admin"]),
                    "created_at": r["created_at"],
                    "session_count": int(r["session_count"]),
                }
                for r in rows
            ]

    def create_user(
        self, username: str, password: str, *, is_admin: bool = False
    ) -> User:
        clean_user = validate_username(username)
        validate_password(password)
        pw_hash = hash_password(password)
        ts = now_str()
        with self._lock:
            cur = self.conn.execute(
                "INSERT INTO users (username, password_hash, is_admin, created_at) "
                "VALUES (?, ?, ?, ?)",
                (clean_user, pw_hash, 1 if is_admin else 0, ts),
            )
            uid = int(cur.lastrowid)
            self.conn.commit()
            user = self.get_user(uid)
            if user is None:
                raise RuntimeError("No se pudo recuperar el usuario recién creado.")
            return user

    def authenticate_user(self, username: str, password: str) -> User | None:
        clean_user = normalize_username(username)
        if not clean_user or not password:
            return None
        with self._lock:
            row = self.conn.execute(
                "SELECT id, username, password_hash, is_admin, created_at "
                "FROM users WHERE username = ?",
                (clean_user,),
            ).fetchone()
        if row is None:
            return None
        if not verify_password(password, row["password_hash"]):
            return None
        return self._row_to_user(row)

    def verify_user_password(self, user_id: int, password: str) -> bool:
        with self._lock:
            row = self.conn.execute(
                "SELECT password_hash FROM users WHERE id = ?", (user_id,)
            ).fetchone()
        if row is None:
            return False
        return verify_password(password, row["password_hash"])

    def update_user_password(self, user_id: int, new_password: str) -> bool:
        validate_password(new_password)
        pw_hash = hash_password(new_password)
        with self._lock:
            cur = self.conn.execute(
                "UPDATE users SET password_hash = ? WHERE id = ?",
                (pw_hash, user_id),
            )
            self.conn.commit()
            return cur.rowcount > 0

    def update_user_admin(self, user_id: int, is_admin: bool) -> User | None:
        with self._lock:
            cur = self.conn.execute(
                "UPDATE users SET is_admin = ? WHERE id = ?",
                (1 if is_admin else 0, user_id),
            )
            self.conn.commit()
            if cur.rowcount == 0:
                return None
            return self.get_user(user_id)

    def delete_user(self, user_id: int) -> bool:
        with self._lock:
            cur = self.conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
            self.conn.commit()
            return cur.rowcount > 0

    def create_auth_token(self, user_id: int) -> str:
        token = secrets.token_urlsafe(32)
        with self._lock:
            self.conn.execute(
                "DELETE FROM auth_tokens WHERE expires_at <= ?", (now_str(),)
            )
            self.conn.execute(
                "INSERT INTO auth_tokens (token, user_id, created_at, expires_at) "
                "VALUES (?, ?, ?, ?)",
                (token, user_id, now_str(), expires_str()),
            )
            self.conn.commit()
        return token

    def get_user_by_token(self, token: str) -> User | None:
        if not token:
            return None
        with self._lock:
            row = self.conn.execute(
                """
                SELECT u.id, u.username, u.is_admin, u.created_at, t.expires_at
                FROM auth_tokens t
                JOIN users u ON u.id = t.user_id
                WHERE t.token = ?
                """,
                (token,),
            ).fetchone()
            if row is None:
                return None
            if row["expires_at"] <= now_str():
                self.conn.execute("DELETE FROM auth_tokens WHERE token = ?", (token,))
                self.conn.commit()
                return None
            return User(
                id=int(row["id"]),
                username=row["username"],
                is_admin=bool(row["is_admin"]),
                created_at=row["created_at"],
            )

    def delete_auth_token(self, token: str) -> None:
        if not token:
            return
        with self._lock:
            self.conn.execute("DELETE FROM auth_tokens WHERE token = ?", (token,))
            self.conn.commit()

    def revoke_user_tokens(self, user_id: int, keep_token: str | None = None) -> None:
        with self._lock:
            if keep_token:
                self.conn.execute(
                    "DELETE FROM auth_tokens WHERE user_id = ? AND token != ?",
                    (user_id, keep_token),
                )
            else:
                self.conn.execute(
                    "DELETE FROM auth_tokens WHERE user_id = ?", (user_id,)
                )
            self.conn.commit()

    def assign_orphan_sessions(self, user_id: int) -> None:
        with self._lock:
            self.conn.execute(
                "UPDATE sessions SET user_id = ? WHERE user_id IS NULL", (user_id,)
            )
            self.conn.commit()

    # --- Sesiones y mensajes por usuario ---

    def _active_session_key(self, user_id: int | None) -> str:
        return f"active_session_id:{user_id}" if user_id is not None else "active_session_id"

    def get_active_session_id(self, user_id: int | None = None) -> str | None:
        return self.get_config(self._active_session_key(user_id))

    def list_sessions(self, user_id: int | None = None) -> list[dict[str, object]]:
        with self._lock:
            if user_id is not None:
                rows = self.conn.execute(
                    """
                    SELECT
                        s.id,
                        s.user_id,
                        s.name,
                        s.model,
                        s.system_prompt,
                        s.num_ctx,
                        s.created_at,
                        s.updated_at,
                        COUNT(m.id) AS message_count
                    FROM sessions s
                    LEFT JOIN messages m ON m.session_id = s.id
                    WHERE s.user_id = ?
                    GROUP BY s.id
                    ORDER BY s.updated_at DESC, s.id DESC
                    """,
                    (user_id,),
                ).fetchall()
            else:
                rows = self.conn.execute(
                    """
                    SELECT
                        s.id,
                        s.user_id,
                        s.name,
                        s.model,
                        s.system_prompt,
                        s.num_ctx,
                        s.created_at,
                        s.updated_at,
                        COUNT(m.id) AS message_count
                    FROM sessions s
                    LEFT JOIN messages m ON m.session_id = s.id
                    GROUP BY s.id
                    ORDER BY s.updated_at DESC, s.id DESC
                    """
                ).fetchall()
            return [dict(r) for r in rows]

    def get_session(
        self, session_id: int, *, user_id: int | None = None
    ) -> Session | None:
        with self._lock:
            if user_id is not None:
                row = self.conn.execute(
                    "SELECT * FROM sessions WHERE id = ? AND user_id = ?",
                    (session_id, user_id),
                ).fetchone()
            else:
                row = self.conn.execute(
                    "SELECT * FROM sessions WHERE id = ?", (session_id,)
                ).fetchone()
            return self._row_to_session(row)

    def create_session(
        self,
        *,
        user_id: int | None = None,
        name: str | None = None,
        model: str = "",
        system_prompt: str | None = None,
        num_ctx: int = DEFAULT_NUM_CTX,
    ) -> Session:
        clean_name = name.strip() if name and name.strip() else None
        sys_prompt = (
            load_default_system_prompt()
            if system_prompt is None
            else system_prompt
        )
        ts = now_str()
        key = self._active_session_key(user_id)
        with self._lock:
            cur = self.conn.execute(
                """
                INSERT INTO sessions (user_id, name, model, system_prompt, num_ctx, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (user_id, clean_name, model, sys_prompt, num_ctx, ts, ts),
            )
            session_id = int(cur.lastrowid)
            self.conn.execute(
                "INSERT INTO config (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, str(session_id)),
            )
            self.conn.commit()
            session = self.get_session(session_id)
            if session is None:
                raise RuntimeError("No se pudo recuperar la sesión recién creada.")
            return session

    def update_session(
        self,
        session_id: int,
        *,
        user_id: int | None = None,
        name: str | None = None,
        update_name: bool = False,
        model: str | None = None,
        system_prompt: str | None = None,
        num_ctx: int | None = None,
    ) -> Session | None:
        fields: list[str] = []
        values: list[object] = []

        if update_name:
            clean_name = name.strip() if name and name.strip() else None
            fields.append("name = ?")
            values.append(clean_name)
        if model is not None:
            fields.append("model = ?")
            values.append(model.strip())
        if system_prompt is not None:
            fields.append("system_prompt = ?")
            values.append(system_prompt)
        if num_ctx is not None:
            fields.append("num_ctx = ?")
            values.append(int(num_ctx))

        if not fields:
            return self.get_session(session_id, user_id=user_id)

        fields.append("updated_at = ?")
        values.append(now_str())
        values.append(session_id)

        where_sql = "id = ?"
        if user_id is not None:
            where_sql += " AND user_id = ?"
            values.append(user_id)

        with self._lock:
            # Solo nombres de columna fijos en fields/where_sql; los valores van parametrizados con '?'.
            cur = self.conn.execute(
                f"UPDATE sessions SET {', '.join(fields)} WHERE {where_sql}",  # nosec B608
                values,
            )
            self.conn.commit()
            if cur.rowcount == 0:
                return None
            return self.get_session(session_id, user_id=user_id)

    def delete_session(self, session_id: int, *, user_id: int | None = None) -> bool:
        with self._lock:
            if user_id is not None:
                cur = self.conn.execute(
                    "DELETE FROM sessions WHERE id = ? AND user_id = ?",
                    (session_id, user_id),
                )
            else:
                cur = self.conn.execute(
                    "DELETE FROM sessions WHERE id = ?", (session_id,)
                )
            self.conn.commit()
            return cur.rowcount > 0

    def get_messages(self, session_id: int) -> list[Message]:
        with self._lock:
            rows = self.conn.execute(
                """
                SELECT id, session_id, role, content, created_at
                FROM messages
                WHERE session_id = ?
                ORDER BY id ASC
                """,
                (session_id,),
            ).fetchall()
            return [
                Message(
                    id=int(r["id"]),
                    session_id=int(r["session_id"]),
                    role=r["role"],
                    content=r["content"],
                    created_at=r["created_at"],
                )
                for r in rows
            ]

    def add_exchange(
        self,
        session_id: int,
        user_content: str,
        assistant_content: str,
        *,
        user_id: int | None = None,
    ) -> None:
        ts_user = now_str()
        ts_asst = now_str()
        key = self._active_session_key(user_id)
        with self._lock:
            self.conn.execute(
                "INSERT INTO messages (session_id, role, content, created_at) VALUES (?, 'user', ?, ?)",
                (session_id, user_content, ts_user),
            )
            self.conn.execute(
                "INSERT INTO messages (session_id, role, content, created_at) VALUES (?, 'assistant', ?, ?)",
                (session_id, assistant_content, ts_asst),
            )
            self.conn.execute(
                "UPDATE sessions SET updated_at = ? WHERE id = ?",
                (ts_asst, session_id),
            )
            self.conn.execute(
                "INSERT INTO config (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, str(session_id)),
            )
            self.conn.commit()

    def clear_messages(self, session_id: int) -> int:
        with self._lock:
            cur = self.conn.execute(
                "DELETE FROM messages WHERE session_id = ?", (session_id,)
            )
            self.conn.execute(
                "UPDATE sessions SET updated_at = ? WHERE id = ?",
                (now_str(), session_id),
            )
            self.conn.commit()
            return cur.rowcount


class OllamaClient:
    """Cliente HTTP para Ollama usando urllib.request."""

    def __init__(self, host: str | None = None) -> None:
        self.host = (host or get_ollama_host()).rstrip("/")

    @staticmethod
    def _extract_error(raw: bytes) -> str:
        text = raw.decode("utf-8", errors="replace").strip()
        if not text:
            return ""
        try:
            data = json.loads(text)
            if isinstance(data, dict) and "error" in data:
                return str(data["error"])
        except json.JSONDecodeError:
            pass
        return text

    def list_models(self, timeout: float = 8.0) -> list[dict[str, object]]:
        url = f"{self.host}/api/tags"
        req = urllib.request.Request(url, method="GET")
        try:
            with _safe_urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
        except urllib.error.HTTPError as exc:
            detail = self._extract_error(exc.read())
            raise OllamaError(
                f"Ollama devolvió HTTP {exc.code}: {detail or exc.reason}",
                status_code=502,
            ) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise OllamaError(
                f"No se pudo conectar con Ollama en {self.host} ({reason}). "
                "Verifica que el servicio Ollama esté activo.",
                status_code=503,
            ) from exc
        except json.JSONDecodeError as exc:
            raise OllamaError(
                f"Respuesta inválida desde Ollama: {exc}", status_code=502
            ) from exc

        models = data.get("models", [])
        return models if isinstance(models, list) else []

    @staticmethod
    def _think_enabled() -> bool:
        raw = os.environ.get("OLLAMA_THINK", "0").strip().lower()
        return raw in ("1", "true", "yes", "on")

    def _open_chat_request(
        self,
        *,
        model: str,
        messages: list[dict[str, str]],
        num_ctx: int,
        include_think_flag: bool,
        think: bool,
    ):
        url = f"{self.host}/api/chat"
        payload: dict[str, object] = {
            "model": model,
            "messages": messages,
            "stream": True,
            "options": {"num_ctx": int(num_ctx)},
        }
        if include_think_flag:
            payload["think"] = think
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        return _safe_urlopen(req, timeout=300)

    def chat_stream(
        self,
        *,
        model: str,
        messages: list[dict[str, str]],
        num_ctx: int = DEFAULT_NUM_CTX,
        think: bool | None = None,
    ):
        use_think = self._think_enabled() if think is None else think
        try:
            resp = self._open_chat_request(
                model=model,
                messages=messages,
                num_ctx=num_ctx,
                include_think_flag=True,
                think=use_think,
            )
        except urllib.error.HTTPError as exc:
            detail = self._extract_error(exc.read())
            lower = detail.lower()
            # Algunos modelos/versiones de Ollama devuelven 400 si no soportan `think`
            if exc.code == 400 and "think" in lower:
                try:
                    resp = self._open_chat_request(
                        model=model,
                        messages=messages,
                        num_ctx=num_ctx,
                        include_think_flag=False,
                        think=use_think,
                    )
                except urllib.error.HTTPError as retry_exc:
                    retry_detail = self._extract_error(retry_exc.read())
                    raise OllamaError(
                        f"Error HTTP {retry_exc.code} desde Ollama: {retry_detail or retry_exc.reason}",
                        status_code=502,
                    ) from retry_exc
                except (urllib.error.URLError, TimeoutError, OSError) as retry_exc:
                    reason = getattr(retry_exc, "reason", retry_exc)
                    raise OllamaError(
                        f"No se pudo conectar con Ollama en {self.host} ({reason}). "
                        "Verifica que Ollama esté corriendo.",
                        status_code=503,
                    ) from retry_exc
            elif exc.code == 404 or "not found" in lower or "try pulling" in lower:
                raise OllamaError(
                    f"El modelo '{model}' no existe en Ollama"
                    f"{f' ({detail})' if detail else ''}. "
                    f"Descárgalo con: ollama pull {model}",
                    status_code=404,
                ) from exc
            else:
                raise OllamaError(
                    f"Error HTTP {exc.code} desde Ollama: {detail or exc.reason}",
                    status_code=502,
                ) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise OllamaError(
                f"No se pudo conectar con Ollama en {self.host} ({reason}). "
                "Verifica que Ollama esté corriendo.",
                status_code=503,
            ) from exc

        with resp:
            for raw_line in resp:
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    chunk = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if "error" in chunk:
                    err_text = str(chunk["error"])
                    code = 404 if "not found" in err_text.lower() else 502
                    raise OllamaError(err_text, status_code=code)
                msg = chunk.get("message")
                if isinstance(msg, dict):
                    thinking = msg.get("thinking")
                    if thinking:
                        yield ("thinking", str(thinking))
                    content = msg.get("content")
                    if content:
                        yield ("token", str(content))
                if chunk.get("done"):
                    break


GEMINI_DEFAULT_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
GEMINI_FALLBACK_MODELS = (
    "gemini-2.5-flash",
    "gemini-2.5-pro",
    "gemini-2.5-flash-lite",
)


class GeminiClient:
    """Cliente minimalista para la API oficial de Google Gemini usando urllib."""

    def __init__(
        self,
        api_key: str | None = None,
        *,
        base_url: str | None = None,
        models_override: str | None = None,
    ) -> None:
        self.api_key = (
            os.environ.get("GEMINI_API_KEY", "") if api_key is None else api_key
        ).strip()
        self.base_url = (
            base_url
            or os.environ.get("GEMINI_BASE_URL", GEMINI_DEFAULT_BASE_URL)
        ).rstrip("/")
        self._models_override = (
            os.environ.get("GEMINI_MODELS", "")
            if models_override is None
            else models_override
        ).strip()

    def is_configured(self) -> bool:
        return bool(self.api_key)

    @staticmethod
    def _extract_error(raw: bytes) -> str:
        text = raw.decode("utf-8", errors="replace").strip()
        if not text:
            return ""
        try:
            data = json.loads(text)
            if isinstance(data, dict):
                err = data.get("error")
                if isinstance(err, dict) and err.get("message"):
                    return str(err["message"])
                if err:
                    return str(err)
        except json.JSONDecodeError:
            pass
        return text

    def list_models(self, timeout: float = 8.0) -> list[dict[str, object]]:
        if not self.is_configured():
            return []

        if self._models_override:
            names = [
                item.strip().removeprefix("models/").removeprefix("gemini:")
                for item in self._models_override.split(",")
                if item.strip()
            ]
            return [
                {"name": f"gemini:{name}", "provider": "gemini"}
                for name in names
            ]

        url = f"{self.base_url}/models?pageSize=100"
        req = urllib.request.Request(
            url,
            headers={"x-goog-api-key": self.api_key},
            method="GET",
        )
        try:
            with _safe_urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
        except Exception:
            return [
                {"name": f"gemini:{name}", "provider": "gemini"}
                for name in GEMINI_FALLBACK_MODELS
            ]

        raw_models = data.get("models", [])
        skip_markers = ("embedding", "imagen", "veo", "tts", "audio", "aqa", "robotics")
        found: list[str] = []
        if isinstance(raw_models, list):
            for item in raw_models:
                if not isinstance(item, dict):
                    continue
                methods = item.get("supportedGenerationMethods") or []
                if "generateContent" not in methods:
                    continue
                full_name = str(item.get("name") or "")
                model_id = full_name.removeprefix("models/")
                lower = model_id.lower()
                if not lower.startswith("gemini-"):
                    continue
                if any(marker in lower for marker in skip_markers):
                    continue
                found.append(model_id)

        if not found:
            found = list(GEMINI_FALLBACK_MODELS)

        # Priorizar flash/pro principales al inicio
        priority = {name: idx for idx, name in enumerate(GEMINI_FALLBACK_MODELS)}
        found = sorted(set(found), key=lambda m: (priority.get(m, 999), m))
        return [{"name": f"gemini:{m}", "provider": "gemini"} for m in found]

    def _build_payload(
        self,
        *,
        messages: list[dict[str, str]],
        include_thinking_cfg: bool,
        think: bool,
    ) -> dict[str, object]:
        system_parts: list[str] = []
        contents: list[dict[str, object]] = []
        for msg in messages:
            role = msg.get("role", "")
            text = msg.get("content", "")
            if not text:
                continue
            if role == "system":
                system_parts.append(text)
            elif role == "assistant":
                contents.append({"role": "model", "parts": [{"text": text}]})
            else:
                contents.append({"role": "user", "parts": [{"text": text}]})

        payload: dict[str, object] = {"contents": contents}
        if system_parts:
            payload["systemInstruction"] = {
                "parts": [{"text": "\n\n".join(system_parts)}]
            }
        if include_thinking_cfg:
            if think:
                payload["generationConfig"] = {
                    "thinkingConfig": {"includeThoughts": True}
                }
            else:
                payload["generationConfig"] = {
                    "thinkingConfig": {"thinkingBudget": 0}
                }
        return payload

    def _open_stream(
        self,
        *,
        model_id: str,
        payload: dict[str, object],
    ):
        safe_model = urllib.parse.quote(model_id, safe=".-_")
        url = f"{self.base_url}/models/{safe_model}:streamGenerateContent?alt=sse"
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "x-goog-api-key": self.api_key,
            },
            method="POST",
        )
        return _safe_urlopen(req, timeout=180)

    def chat_stream(
        self,
        *,
        model: str,
        messages: list[dict[str, str]],
        think: bool = False,
    ):
        if not self.is_configured():
            raise OllamaError(
                "Gemini no está configurado en el servidor. "
                "Define la variable de entorno GEMINI_API_KEY en el contenedor.",
                status_code=503,
            )

        model_id = model.removeprefix("gemini:").removeprefix("models/").strip()
        include_cfg = True
        payload = self._build_payload(
            messages=messages,
            include_thinking_cfg=include_cfg,
            think=think,
        )

        try:
            resp = self._open_stream(model_id=model_id, payload=payload)
        except urllib.error.HTTPError as exc:
            detail = self._extract_error(exc.read())
            lower = detail.lower()
            if (
                exc.code == 400
                and include_cfg
                and (
                    "thinking" in lower
                    or "budget" in lower
                    or "thought" in lower
                )
            ):
                retry_payload = self._build_payload(
                    messages=messages,
                    include_thinking_cfg=False,
                    think=think,
                )
                try:
                    resp = self._open_stream(model_id=model_id, payload=retry_payload)
                except urllib.error.HTTPError as retry_exc:
                    r_detail = self._extract_error(retry_exc.read())
                    raise OllamaError(
                        f"Error de Gemini (HTTP {retry_exc.code}): {r_detail or retry_exc.reason}",
                        status_code=502,
                    ) from retry_exc
                except (urllib.error.URLError, TimeoutError, OSError) as retry_exc:
                    reason = getattr(retry_exc, "reason", retry_exc)
                    raise OllamaError(
                        f"No se pudo conectar con la API de Gemini ({reason}).",
                        status_code=503,
                    ) from retry_exc
            elif exc.code in (401, 403):
                raise OllamaError(
                    "La clave GEMINI_API_KEY no es válida o no tiene permisos.",
                    status_code=502,
                ) from exc
            elif exc.code == 404:
                raise OllamaError(
                    f"El modelo '{model_id}' no existe en Gemini ({detail or 'HTTP 404'}).",
                    status_code=404,
                ) from exc
            elif exc.code == 429:
                raise OllamaError(
                    f"Se alcanzó el límite de cuota/velocidad de Gemini ({detail or 'HTTP 429'}).",
                    status_code=429,
                ) from exc
            else:
                raise OllamaError(
                    f"Error de Gemini (HTTP {exc.code}): {detail or exc.reason}",
                    status_code=502,
                ) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise OllamaError(
                f"No se pudo conectar con la API de Gemini ({reason}).",
                status_code=503,
            ) from exc

        with resp:
            for raw_line in resp:
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line or not line.startswith("data:"):
                    continue
                data_str = line[5:].strip()
                if not data_str or data_str == "[DONE]":
                    continue
                try:
                    chunk = json.loads(data_str)
                except json.JSONDecodeError:
                    continue
                if "error" in chunk:
                    err_obj = chunk["error"]
                    msg = err_obj.get("message") if isinstance(err_obj, dict) else str(err_obj)
                    raise OllamaError(f"Error de Gemini: {msg}", status_code=502)
                candidates = chunk.get("candidates") or []
                if not candidates or not isinstance(candidates, list):
                    continue
                content = candidates[0].get("content") or {}
                parts = content.get("parts") or []
                for part in parts:
                    if not isinstance(part, dict):
                        continue
                    text = part.get("text")
                    if not text:
                        continue
                    if part.get("thought") is True:
                        yield ("thinking", str(text))
                    else:
                        yield ("token", str(text))


class LoginRateLimiter:
    """Limita intentos fallidos de login por IP para frenar fuerza bruta."""

    def __init__(self, max_attempts: int = 5, window_seconds: int = 60) -> None:
        self.max_attempts = max_attempts
        self.window_seconds = window_seconds
        self._lock = threading.Lock()
        self._failures: dict[str, list[float]] = {}

    def _prune(self, ip: str, now: float) -> list[float]:
        cutoff = now - self.window_seconds
        recent = [ts for ts in self._failures.get(ip, []) if ts > cutoff]
        if recent:
            self._failures[ip] = recent
        else:
            self._failures.pop(ip, None)
        return recent

    def retry_after(self, ip: str) -> int:
        now = time.monotonic()
        with self._lock:
            recent = self._prune(ip, now)
            if len(recent) >= self.max_attempts:
                return max(1, int(self.window_seconds - (now - recent[0])))
        return 0

    def record_failure(self, ip: str) -> None:
        now = time.monotonic()
        with self._lock:
            recent = self._prune(ip, now)
            recent.append(now)
            self._failures[ip] = recent

    def reset(self, ip: str) -> None:
        with self._lock:
            self._failures.pop(ip, None)


class AppContext:
    def __init__(
        self,
        store: ChatStore,
        ollama: OllamaClient,
        allowed_networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network],
        allowed_cidrs_raw: str,
        gemini: GeminiClient | None = None,
    ) -> None:
        self.store = store
        self.ollama = ollama
        self.gemini = gemini or GeminiClient()
        self.allowed_networks = allowed_networks
        self.allowed_cidrs_raw = allowed_cidrs_raw
        self.login_limiter = LoginRateLimiter()


class OllamaWebHandler(BaseHTTPRequestHandler):
    server_version = "ochat-web/1.0"
    protocol_version = "HTTP/1.1"

    @property
    def app(self) -> AppContext:
        return self.server.app_ctx  # type: ignore[attr-defined]

    def log_message(self, format: str, *args: object) -> None:
        sys.stderr.write(
            f"[{now_str()}] {self.client_address[0]} - {format % args}\n"
        )

    def _is_loopback_peer(self) -> bool:
        return self.client_address[0] in ("127.0.0.1", "::1", "::ffff:127.0.0.1")

    def _client_ip_for_limits(self) -> str:
        if self._is_loopback_peer():
            fwd = self.headers.get("X-Forwarded-For", "").split(",")[0].strip()
            if fwd:
                return fwd
        return self.client_address[0]

    def _is_https_request(self) -> bool:
        forced = os.environ.get("COOKIE_SECURE", "").strip().lower()
        if forced in ("1", "true", "yes"):
            return True
        if self._is_loopback_peer():
            proto = self.headers.get("X-Forwarded-Proto", "").strip().lower()
            if proto == "https":
                return True
        return False

    def _add_security_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
            "script-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'",
        )
        if self._is_https_request():
            self.send_header(
                "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
            )

    def _check_access(self) -> bool:
        client_ip = self.client_address[0]
        if is_ip_allowed(client_ip, self.app.allowed_networks):
            return True
        self._send_json(
            {
                "error": (
                    f"Acceso denegado para la IP {client_ip}. "
                    f"Solo se permite acceso desde: {self.app.allowed_cidrs_raw}"
                )
            },
            status=HTTPStatus.FORBIDDEN,
        )
        return False

    def _send_json(
        self,
        payload: object,
        status: int = HTTPStatus.OK,
        *,
        extra_headers: list[tuple[str, str]] | None = None,
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self._add_security_headers()
        if extra_headers:
            for k, v in extra_headers:
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _get_auth_tokens(self) -> list[str]:
        raw_cookie = self.headers.get("Cookie", "")
        if not raw_cookie:
            return []
        tokens: list[str] = []
        prefix = f"{SESSION_COOKIE_NAME}="
        for part in raw_cookie.split(";"):
            item = part.strip()
            if not item.startswith(prefix):
                continue
            val = item[len(prefix):].strip().strip('"')
            if val and val not in tokens:
                tokens.append(val)
        return tokens

    def _get_auth_token(self) -> str:
        for token in self._get_auth_tokens():
            if self.app.store.get_user_by_token(token) is not None:
                return token
        tokens = self._get_auth_tokens()
        return tokens[0] if tokens else ""

    def _cookie_path(self) -> str:
        env_path = os.environ.get("COOKIE_PATH", "").strip()
        if env_path:
            return env_path if env_path.startswith("/") else f"/{env_path}"
        if self._is_loopback_peer():
            prefix = self.headers.get("X-Forwarded-Prefix", "").strip()
            if prefix:
                if not prefix.startswith("/"):
                    prefix = f"/{prefix}"
                if not prefix.endswith("/"):
                    prefix = f"{prefix}/"
                return prefix
        return "/"

    def _cookie_header(
        self, token: str, *, clear: bool = False, path_override: str | None = None
    ) -> tuple[str, str]:
        secure_attr = "; Secure" if self._is_https_request() else ""
        path = path_override if path_override is not None else self._cookie_path()
        if clear:
            return (
                "Set-Cookie",
                f"{SESSION_COOKIE_NAME}=; Path={path}; HttpOnly; SameSite=Lax; Max-Age=0{secure_attr}",
            )
        max_age = SESSION_TTL_DAYS * 86400
        return (
            "Set-Cookie",
            f"{SESSION_COOKIE_NAME}={token}; Path={path}; HttpOnly; SameSite=Lax; Max-Age={max_age}{secure_attr}",
        )

    def _cookie_headers(self, token: str, *, clear: bool = False) -> list[tuple[str, str]]:
        path = self._cookie_path()
        headers = [self._cookie_header(token, clear=clear, path_override=path)]
        # Limpia cualquier cookie antigua heredada en Path=/ para evitar duplicados
        if path != "/":
            headers.append(self._cookie_header("", clear=True, path_override="/"))
        return headers

    def _get_current_user(self) -> User | None:
        for token in self._get_auth_tokens():
            user = self.app.store.get_user_by_token(token)
            if user is not None:
                return user
        return None

    def _require_user(self) -> User | None:
        user = self._get_current_user()
        if user is None:
            self._send_json(
                {"error": "Debes iniciar sesión para continuar."},
                status=HTTPStatus.UNAUTHORIZED,
            )
            return None
        return user

    def _require_admin(self) -> User | None:
        user = self._require_user()
        if user is None:
            return None
        if not user.is_admin:
            self._send_json(
                {"error": "Se requieren permisos de administrador."},
                status=HTTPStatus.FORBIDDEN,
            )
            return None
        return user

    def _read_json_body(self) -> dict[str, object]:
        length_str = self.headers.get("Content-Length", "0")
        try:
            length = int(length_str)
        except ValueError:
            raise ValueError("Content-Length inválido")
        if length < 0 or length > 10 * 1024 * 1024:
            raise ValueError("El cuerpo de la petición excede el tamaño máximo permitido (10 MB).")
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"JSON inválido: {exc}") from exc
        if not isinstance(data, dict):
            raise ValueError("Se esperaba un objeto JSON.")
        return data

    def _serve_static(self, rel_path: str) -> None:
        clean = rel_path.lstrip("/") or "index.html"
        target = (STATIC_DIR / clean).resolve()
        if not str(target).startswith(str(STATIC_DIR.resolve())) or not target.is_file():
            self._send_json({"error": "Archivo no encontrado"}, status=HTTPStatus.NOT_FOUND)
            return
        content = target.read_bytes()
        ctype, _ = mimetypes.guess_type(str(target))
        if ctype is None:
            ctype = "application/octet-stream"
        if ctype.startswith(("text/", "application/javascript")):
            ctype = f"{ctype}; charset=utf-8"
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-cache")
        self._add_security_headers()
        self.end_headers()
        self.wfile.write(content)

    def _parse_int_id(self, segment: str) -> int | None:
        if segment.isdigit():
            return int(segment)
        return None

    def do_GET(self) -> None:
        if not self._check_access():
            return

        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/api/health":
            self._send_json(
                {
                    "status": "ok",
                    "ollama_host": self.app.ollama.host,
                    "allowed_cidrs": self.app.allowed_cidrs_raw or "*",
                    "default_num_ctx": DEFAULT_NUM_CTX,
                    "auth_enabled": True,
                }
            )
            return

        if path == "/api/auth/status":
            setup_required = self.app.store.user_count() == 0
            user = None if setup_required else self._get_current_user()
            self._send_json(
                {
                    "setup_required": setup_required,
                    "authenticated": user is not None,
                    "user": asdict(user) if user else None,
                }
            )
            return

        if path == "/api/admin/users":
            admin = self._require_admin()
            if admin is None:
                return
            self._send_json({"users": self.app.store.list_users()})
            return

        if path == "/api/models":
            if self._require_user() is None:
                return
            ollama_models: list[dict[str, object]] = []
            ollama_online = False
            ollama_error = ""
            try:
                ollama_models = self.app.ollama.list_models()
                ollama_online = True
            except OllamaError as exc:
                ollama_error = str(exc)

            gemini_configured = self.app.gemini.is_configured()
            gemini_models = self.app.gemini.list_models() if gemini_configured else []
            combined = list(ollama_models) + list(gemini_models)
            any_online = ollama_online or bool(gemini_models)

            payload: dict[str, object] = {
                "online": any_online,
                "ollama_online": ollama_online,
                "gemini_configured": gemini_configured,
                "gemini_online": bool(gemini_models),
                "host": self.app.ollama.host,
                "models": combined,
            }
            if ollama_error and not gemini_models:
                payload["error"] = ollama_error
                self._send_json(payload, status=503)
                return
            if ollama_error:
                payload["ollama_error"] = ollama_error
            self._send_json(payload)
            return

        if path == "/api/sessions":
            user = self._require_user()
            if user is None:
                return
            self._send_json(
                {
                    "sessions": self.app.store.list_sessions(user.id),
                    "active_session_id": self.app.store.get_active_session_id(user.id),
                }
            )
            return

        parts = [p for p in path.split("/") if p]
        if len(parts) == 3 and parts[0] == "api" and parts[1] == "sessions":
            user = self._require_user()
            if user is None:
                return
            sid = self._parse_int_id(parts[2])
            if sid is None:
                self._send_json({"error": "ID de sesión inválido"}, status=HTTPStatus.BAD_REQUEST)
                return
            session = self.app.store.get_session(sid, user_id=user.id)
            if session is None:
                self._send_json({"error": "Sesión no encontrada"}, status=HTTPStatus.NOT_FOUND)
                return
            messages = [asdict(m) for m in self.app.store.get_messages(sid)]
            self._send_json({"session": asdict(session), "messages": messages})
            return

        if path == "/" or path == "/index.html":
            self._serve_static("index.html")
            return
        if path.startswith("/static/"):
            self._serve_static(path[len("/static/"):])
            return

        self._send_json({"error": "Ruta no encontrada"}, status=HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        if not self._check_access():
            return

        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        parts = [p for p in path.split("/") if p]

        # --- Rutas de autenticación ---
        if path == "/api/auth/setup":
            if self.app.store.user_count() > 0:
                self._send_json(
                    {"error": "La configuración inicial ya fue completada."},
                    status=HTTPStatus.FORBIDDEN,
                )
                return
            try:
                body = self._read_json_body()
                username = str(body.get("username") or "")
                password = str(body.get("password") or "")
                user = self.app.store.create_user(username, password, is_admin=True)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                return
            except sqlite3.IntegrityError:
                self._send_json({"error": "Ese nombre de usuario ya existe."}, status=HTTPStatus.CONFLICT)
                return

            self.app.store.assign_orphan_sessions(user.id)
            token = self.app.store.create_auth_token(user.id)
            self._send_json(
                {"user": asdict(user)},
                status=HTTPStatus.CREATED,
                extra_headers=self._cookie_headers(token),
            )
            return

        if path == "/api/auth/login":
            client_ip = self._client_ip_for_limits()
            wait_secs = self.app.login_limiter.retry_after(client_ip)
            if wait_secs > 0:
                self._send_json(
                    {
                        "error": (
                            f"Demasiados intentos fallidos. Espera {wait_secs} segundos "
                            "antes de volver a intentarlo."
                        )
                    },
                    status=HTTPStatus.TOO_MANY_REQUESTS,
                    extra_headers=[("Retry-After", str(wait_secs))],
                )
                return
            try:
                body = self._read_json_body()
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                return
            username = str(body.get("username") or "")
            password = str(body.get("password") or "")
            user = self.app.store.authenticate_user(username, password)
            if user is None:
                self.app.login_limiter.record_failure(client_ip)
                self._send_json(
                    {"error": "Usuario o contraseña incorrectos."},
                    status=HTTPStatus.UNAUTHORIZED,
                )
                return
            self.app.login_limiter.reset(client_ip)
            token = self.app.store.create_auth_token(user.id)
            self._send_json(
                {"user": asdict(user)},
                extra_headers=self._cookie_headers(token),
            )
            return

        if path == "/api/auth/logout":
            for token in self._get_auth_tokens():
                self.app.store.delete_auth_token(token)
            self._send_json(
                {"ok": True},
                extra_headers=self._cookie_headers("", clear=True),
            )
            return

        if path == "/api/auth/password":
            user = self._require_user()
            if user is None:
                return
            try:
                body = self._read_json_body()
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                return
            current_pw = str(body.get("current_password") or "")
            new_pw = str(body.get("new_password") or "")
            if not self.app.store.verify_user_password(user.id, current_pw):
                self._send_json(
                    {"error": "La contraseña actual es incorrecta."},
                    status=HTTPStatus.UNAUTHORIZED,
                )
                return
            try:
                self.app.store.update_user_password(user.id, new_pw)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                return
            self.app.store.revoke_user_tokens(user.id, keep_token=self._get_auth_token())
            self._send_json({"ok": True})
            return

        # --- Administración de usuarios (solo admin) ---
        if path == "/api/admin/users":
            admin = self._require_admin()
            if admin is None:
                return
            try:
                body = self._read_json_body()
                username = str(body.get("username") or "")
                password = str(body.get("password") or "")
                is_admin = bool(body.get("is_admin", False))
                new_user = self.app.store.create_user(
                    username, password, is_admin=is_admin
                )
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                return
            except sqlite3.IntegrityError:
                self._send_json(
                    {"error": "Ya existe un usuario con ese nombre."},
                    status=HTTPStatus.CONFLICT,
                )
                return
            self._send_json({"user": asdict(new_user)}, status=HTTPStatus.CREATED)
            return

        # --- Sesiones y chat ---
        if path == "/api/sessions":
            user = self._require_user()
            if user is None:
                return
            try:
                body = self._read_json_body()
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                return

            name = body.get("name")
            if name is not None and not isinstance(name, str):
                self._send_json({"error": "El nombre debe ser texto"}, status=HTTPStatus.BAD_REQUEST)
                return

            model = str(body.get("model") or "").strip()
            if not model:
                env_model = (
                    os.environ.get("OCHAT_MODEL")
                    or os.environ.get("OLLAMA_MODEL")
                    or ""
                ).strip()
                if env_model:
                    model = env_model
                else:
                    try:
                        models = self.app.ollama.list_models(timeout=3.0)
                        if models:
                            model = str(models[0].get("name") or "").strip()
                    except OllamaError:
                        model = ""

            sys_prompt = body.get("system_prompt")
            if sys_prompt is not None and not isinstance(sys_prompt, str):
                self._send_json({"error": "system_prompt debe ser texto"}, status=HTTPStatus.BAD_REQUEST)
                return

            num_ctx = body.get("num_ctx", DEFAULT_NUM_CTX)
            try:
                num_ctx_int = int(num_ctx)
                if num_ctx_int <= 0:
                    raise ValueError
            except (TypeError, ValueError):
                self._send_json({"error": "num_ctx debe ser un entero positivo"}, status=HTTPStatus.BAD_REQUEST)
                return

            try:
                session = self.app.store.create_session(
                    user_id=user.id,
                    name=name,
                    model=model,
                    system_prompt=sys_prompt,
                    num_ctx=num_ctx_int,
                )
            except sqlite3.IntegrityError:
                self._send_json(
                    {"error": f"Ya existe una sesión llamada '{name}'."},
                    status=HTTPStatus.CONFLICT,
                )
                return

            self._send_json({"session": asdict(session)}, status=HTTPStatus.CREATED)
            return

        if (
            len(parts) == 4
            and parts[0] == "api"
            and parts[1] == "sessions"
            and parts[3] == "clear"
        ):
            user = self._require_user()
            if user is None:
                return
            sid = self._parse_int_id(parts[2])
            if sid is None:
                self._send_json({"error": "ID de sesión inválido"}, status=HTTPStatus.BAD_REQUEST)
                return
            if self.app.store.get_session(sid, user_id=user.id) is None:
                self._send_json({"error": "Sesión no encontrada"}, status=HTTPStatus.NOT_FOUND)
                return
            removed = self.app.store.clear_messages(sid)
            self._send_json({"cleared": removed})
            return

        if (
            len(parts) == 4
            and parts[0] == "api"
            and parts[1] == "sessions"
            and parts[3] == "chat"
        ):
            user = self._require_user()
            if user is None:
                return
            sid = self._parse_int_id(parts[2])
            if sid is None:
                self._send_json({"error": "ID de sesión inválido"}, status=HTTPStatus.BAD_REQUEST)
                return
            self._handle_chat_stream(sid, user)
            return

        self._send_json({"error": "Ruta no encontrada"}, status=HTTPStatus.NOT_FOUND)

    def do_PATCH(self) -> None:
        if not self._check_access():
            return

        parsed = urllib.parse.urlparse(self.path)
        parts = [p for p in parsed.path.split("/") if p]

        # --- Administración de usuarios ---
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "admin" and parts[2] == "users":
            admin = self._require_admin()
            if admin is None:
                return
            uid = self._parse_int_id(parts[3])
            if uid is None:
                self._send_json({"error": "ID de usuario inválido"}, status=HTTPStatus.BAD_REQUEST)
                return
            target = self.app.store.get_user(uid)
            if target is None:
                self._send_json({"error": "Usuario no encontrado"}, status=HTTPStatus.NOT_FOUND)
                return
            try:
                body = self._read_json_body()
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                return

            if "password" in body and body["password"] is not None and str(body["password"]) != "":
                try:
                    self.app.store.update_user_password(uid, str(body["password"]))
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                    return
                keep = self._get_auth_token() if uid == admin.id else None
                self.app.store.revoke_user_tokens(uid, keep_token=keep)

            if "is_admin" in body:
                want_admin = bool(body["is_admin"])
                if not want_admin and target.is_admin and self.app.store.admin_count() <= 1:
                    self._send_json(
                        {"error": "Debe quedar al menos un administrador activo."},
                        status=HTTPStatus.BAD_REQUEST,
                    )
                    return
                self.app.store.update_user_admin(uid, want_admin)

            updated_user = self.app.store.get_user(uid)
            if updated_user is None:
                raise RuntimeError("No se pudo recuperar el usuario actualizado.")
            self._send_json({"user": asdict(updated_user)})
            return

        if len(parts) != 3 or parts[0] != "api" or parts[1] != "sessions":
            self._send_json({"error": "Ruta no encontrada"}, status=HTTPStatus.NOT_FOUND)
            return

        user = self._require_user()
        if user is None:
            return

        sid = self._parse_int_id(parts[2])
        if sid is None:
            self._send_json({"error": "ID de sesión inválido"}, status=HTTPStatus.BAD_REQUEST)
            return

        try:
            body = self._read_json_body()
        except ValueError as exc:
            self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            return

        update_name = "name" in body
        name_val = body.get("name")
        if update_name and name_val is not None and not isinstance(name_val, str):
            self._send_json({"error": "name debe ser texto o null"}, status=HTTPStatus.BAD_REQUEST)
            return

        model_val = body.get("model") if "model" in body else None
        if model_val is not None and not isinstance(model_val, str):
            self._send_json({"error": "model debe ser texto"}, status=HTTPStatus.BAD_REQUEST)
            return

        sys_val = body.get("system_prompt") if "system_prompt" in body else None
        if sys_val is not None and not isinstance(sys_val, str):
            self._send_json({"error": "system_prompt debe ser texto"}, status=HTTPStatus.BAD_REQUEST)
            return

        ctx_val = None
        if "num_ctx" in body:
            try:
                ctx_val = int(body["num_ctx"])
                if ctx_val <= 0:
                    raise ValueError
            except (TypeError, ValueError):
                self._send_json({"error": "num_ctx debe ser un entero positivo"}, status=HTTPStatus.BAD_REQUEST)
                return

        try:
            updated = self.app.store.update_session(
                sid,
                user_id=user.id,
                name=name_val if isinstance(name_val, str) else None,
                update_name=update_name,
                model=model_val,
                system_prompt=sys_val,
                num_ctx=ctx_val,
            )
        except sqlite3.IntegrityError:
            self._send_json(
                {"error": f"Ya existe otra sesión llamada '{name_val}'."},
                status=HTTPStatus.CONFLICT,
            )
            return

        if updated is None:
            self._send_json({"error": "Sesión no encontrada"}, status=HTTPStatus.NOT_FOUND)
            return

        self._send_json({"session": asdict(updated)})

    def do_DELETE(self) -> None:
        if not self._check_access():
            return

        parsed = urllib.parse.urlparse(self.path)
        parts = [p for p in parsed.path.split("/") if p]

        if len(parts) == 4 and parts[0] == "api" and parts[1] == "admin" and parts[2] == "users":
            admin = self._require_admin()
            if admin is None:
                return
            uid = self._parse_int_id(parts[3])
            if uid is None:
                self._send_json({"error": "ID de usuario inválido"}, status=HTTPStatus.BAD_REQUEST)
                return
            if uid == admin.id:
                self._send_json(
                    {"error": "No puedes eliminar tu propia cuenta de administrador."},
                    status=HTTPStatus.BAD_REQUEST,
                )
                return
            if not self.app.store.delete_user(uid):
                self._send_json({"error": "Usuario no encontrado"}, status=HTTPStatus.NOT_FOUND)
                return
            self._send_json({"deleted": uid})
            return

        if len(parts) != 3 or parts[0] != "api" or parts[1] != "sessions":
            self._send_json({"error": "Ruta no encontrada"}, status=HTTPStatus.NOT_FOUND)
            return

        user = self._require_user()
        if user is None:
            return

        sid = self._parse_int_id(parts[2])
        if sid is None:
            self._send_json({"error": "ID de sesión inválido"}, status=HTTPStatus.BAD_REQUEST)
            return

        if not self.app.store.delete_session(sid, user_id=user.id):
            self._send_json({"error": "Sesión no encontrada"}, status=HTTPStatus.NOT_FOUND)
            return

        self._send_json({"deleted": sid})

    def _write_sse(self, event: str, data: dict[str, object]) -> None:
        payload = f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
        self.wfile.write(payload.encode("utf-8"))
        self.wfile.flush()

    def _handle_chat_stream(self, session_id: int, user: User) -> None:
        session = self.app.store.get_session(session_id, user_id=user.id)
        if session is None:
            self._send_json({"error": "Sesión no encontrada"}, status=HTTPStatus.NOT_FOUND)
            return

        try:
            body = self._read_json_body()
        except ValueError as exc:
            self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            return

        content = str(body.get("content") or "").strip()
        if not content:
            self._send_json({"error": "El mensaje no puede estar vacío."}, status=HTTPStatus.BAD_REQUEST)
            return

        requested_model = str(body.get("model") or "").strip()
        model = requested_model or session.model
        if not model:
            try:
                models = self.app.ollama.list_models(timeout=5.0)
                if models:
                    model = str(models[0].get("name") or "").strip()
            except OllamaError as exc:
                self._send_json({"error": str(exc)}, status=exc.status_code)
                return

        if not model:
            self._send_json(
                {
                    "error": (
                        "No hay ningún modelo seleccionado ni disponible en Ollama. "
                        "Descarga uno con `ollama pull llama3.2`."
                    )
                },
                status=HTTPStatus.BAD_REQUEST,
            )
            return

        if model != session.model:
            updated = self.app.store.update_session(session.id, user_id=user.id, model=model)
            if updated is not None:
                session = updated

        history = self.app.store.get_messages(session.id)
        payload_messages: list[dict[str, str]] = []
        if session.system_prompt:
            payload_messages.append({"role": "system", "content": session.system_prompt})
        for msg in history:
            payload_messages.append({"role": msg.role, "content": msg.content})
        payload_messages.append({"role": "user", "content": content})

        think_override: bool | None = None
        if "think" in body and body["think"] is not None:
            think_override = bool(body["think"])

        # Abrimos stream antes de enviar encabezados SSE si falla la conexión inicial
        if session.model.startswith("gemini:"):
            use_gemini_think = (
                think_override
                if think_override is not None
                else OllamaClient._think_enabled()
            )
            stream_gen = self.app.gemini.chat_stream(
                model=session.model,
                messages=payload_messages,
                think=use_gemini_think,
            )
        else:
            stream_gen = self.app.ollama.chat_stream(
                model=session.model,
                messages=payload_messages,
                num_ctx=session.num_ctx,
                think=think_override,
            )

        first_event: tuple[str, str] | None = None
        try:
            first_event = next(stream_gen)
        except StopIteration:
            first_event = None
        except OllamaError as exc:
            self._send_json({"error": str(exc)}, status=exc.status_code)
            return

        # Iniciamos respuesta SSE (Connection: close evita problemas con chunked/EOF)
        self.close_connection = True
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.end_headers()

        chunks: list[str] = []
        client_disconnected = False
        try:
            if first_event is not None:
                kind, text = first_event
                if kind == "thinking":
                    self._write_sse("thinking", {"text": text})
                elif text:
                    chunks.append(text)
                    self._write_sse("token", {"text": text})
            for kind, text in stream_gen:
                if kind == "thinking":
                    self._write_sse("thinking", {"text": text})
                elif text:
                    chunks.append(text)
                    self._write_sse("token", {"text": text})
        except (BrokenPipeError, ConnectionResetError):
            client_disconnected = True
        except OllamaError as exc:
            try:
                self._write_sse("error", {"error": str(exc)})
            except OSError:
                pass
            return

        full_reply = "".join(chunks)
        if full_reply:
            self.app.store.add_exchange(session.id, content, full_reply, user_id=user.id)
            # Autonombrar sesiones sin nombre usando el inicio del primer mensaje
            if not session.name and len(history) == 0:
                auto_title = " ".join(content.splitlines()[0].split())[:42].strip()
                if auto_title:
                    try:
                        self.app.store.update_session(
                            session.id, user_id=user.id, name=auto_title, update_name=True
                        )
                    except sqlite3.IntegrityError:
                        pass

        if not client_disconnected:
            refreshed = self.app.store.get_session(session.id, user_id=user.id)
            try:
                self._write_sse(
                    "done",
                    {
                        "session": asdict(refreshed) if refreshed else asdict(session),
                        "length": len(full_reply),
                    },
                )
            except OSError:
                pass


def create_server(
    *,
    bind_host: str | None = None,
    port: int | None = None,
    db_path: Path | None = None,
    ollama_host: str | None = None,
    allowed_cidrs: str | None = None,
    gemini: GeminiClient | None = None,
) -> ThreadingHTTPServer:
    host = bind_host or os.environ.get("BIND_HOST", DEFAULT_BIND)
    listen_port = port if port is not None else int(os.environ.get("PORT", str(DEFAULT_PORT)))
    raw_cidrs = (
        allowed_cidrs
        if allowed_cidrs is not None
        else os.environ.get("ALLOWED_CIDRS", DEFAULT_ALLOWED_CIDRS)
    )
    networks = parse_allowed_networks(raw_cidrs)

    store = ChatStore(db_path=db_path)
    ollama = OllamaClient(host=ollama_host)
    gemini_client = gemini if gemini is not None else GeminiClient()
    ctx = AppContext(
        store=store,
        ollama=ollama,
        allowed_networks=networks,
        allowed_cidrs_raw=raw_cidrs,
        gemini=gemini_client,
    )

    server = ThreadingHTTPServer((host, listen_port), OllamaWebHandler)
    server.daemon_threads = True
    server.app_ctx = ctx  # type: ignore[attr-defined]
    return server


def main() -> int:
    server = create_server()
    host, port = server.server_address
    ctx: AppContext = server.app_ctx  # type: ignore[attr-defined]
    gemini_status = "configurado" if ctx.gemini.is_configured() else "desactivado (sin GEMINI_API_KEY)"
    print(
        f"ochat-web escuchando en http://{host}:{port}\n"
        f"  Ollama:        {ctx.ollama.host}\n"
        f"  Gemini API:    {gemini_status}\n"
        f"  SQLite DB:     {ctx.store.db_path}\n"
        f"  Redes (CIDR):  {ctx.allowed_cidrs_raw or 'todas (*)'}",
        flush=True,
    )

    def _handle_sigterm(_signum: int, _frame: object) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _handle_sigterm)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nDeteniendo ochat-web...", flush=True)
    finally:
        server.server_close()
        ctx.store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
