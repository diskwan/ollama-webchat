#!/usr/bin/env python3
"""Servidor web liviano para chatear con Ollama local con memoria SQLite.

Usa únicamente la librería estándar de Python 3 (sin pip ni dependencias externas).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import mimetypes
import os
from pathlib import Path
import signal
import sqlite3
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request


BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"

DEFAULT_HOST = "http://127.0.0.1:11434"
DEFAULT_NUM_CTX = 8192
DEFAULT_PORT = 8080
DEFAULT_BIND = "0.0.0.0"
DEFAULT_ALLOWED_CIDRS = "10.11.1.0/24,127.0.0.0/8,::1/128"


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


class OllamaError(Exception):
    def __init__(self, message: str, status_code: int = 502) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass
class Session:
    id: int
    name: str | None
    model: str
    system_prompt: str
    num_ctx: int
    created_at: str
    updated_at: str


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

            CREATE TABLE IF NOT EXISTS sessions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT UNIQUE,
                model TEXT NOT NULL DEFAULT '',
                system_prompt TEXT NOT NULL DEFAULT '',
                num_ctx INTEGER NOT NULL DEFAULT 8192,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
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
        self.conn.commit()

    def close(self) -> None:
        with self._lock:
            self.conn.close()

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

    def list_sessions(self) -> list[dict[str, object]]:
        with self._lock:
            rows = self.conn.execute(
                """
                SELECT
                    s.id,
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

    def get_session(self, session_id: int) -> Session | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM sessions WHERE id = ?", (session_id,)
            ).fetchone()
            return self._row_to_session(row)

    def create_session(
        self,
        *,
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
        with self._lock:
            cur = self.conn.execute(
                """
                INSERT INTO sessions (name, model, system_prompt, num_ctx, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (clean_name, model, sys_prompt, num_ctx, ts, ts),
            )
            session_id = int(cur.lastrowid)
            self.conn.execute(
                "INSERT INTO config (key, value) VALUES ('active_session_id', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(session_id),),
            )
            self.conn.commit()
            session = self.get_session(session_id)
            assert session is not None
            return session

    def update_session(
        self,
        session_id: int,
        *,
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
            return self.get_session(session_id)

        fields.append("updated_at = ?")
        values.append(now_str())
        values.append(session_id)

        with self._lock:
            cur = self.conn.execute(
                f"UPDATE sessions SET {', '.join(fields)} WHERE id = ?",
                values,
            )
            self.conn.commit()
            if cur.rowcount == 0:
                return None
            return self.get_session(session_id)

    def delete_session(self, session_id: int) -> bool:
        with self._lock:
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
        self, session_id: int, user_content: str, assistant_content: str
    ) -> None:
        ts_user = now_str()
        ts_asst = now_str()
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
                "INSERT INTO config (key, value) VALUES ('active_session_id', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(session_id),),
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
            with urllib.request.urlopen(req, timeout=timeout) as resp:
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

    def chat_stream(
        self,
        *,
        model: str,
        messages: list[dict[str, str]],
        num_ctx: int = DEFAULT_NUM_CTX,
    ):
        url = f"{self.host}/api/chat"
        payload = {
            "model": model,
            "messages": messages,
            "stream": True,
            "options": {"num_ctx": int(num_ctx)},
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            resp = urllib.request.urlopen(req, timeout=300)
        except urllib.error.HTTPError as exc:
            detail = self._extract_error(exc.read())
            lower = detail.lower()
            if exc.code == 404 or "not found" in lower or "try pulling" in lower:
                raise OllamaError(
                    f"El modelo '{model}' no existe en Ollama"
                    f"{f' ({detail})' if detail else ''}. "
                    f"Descárgalo con: ollama pull {model}",
                    status_code=404,
                ) from exc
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
                    content = msg.get("content")
                    if content:
                        yield str(content)
                if chunk.get("done"):
                    break


class AppContext:
    def __init__(
        self,
        store: ChatStore,
        ollama: OllamaClient,
        allowed_networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network],
        allowed_cidrs_raw: str,
    ) -> None:
        self.store = store
        self.ollama = ollama
        self.allowed_networks = allowed_networks
        self.allowed_cidrs_raw = allowed_cidrs_raw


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
        self, payload: object, status: int = HTTPStatus.OK
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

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
        self.end_headers()
        self.wfile.write(content)

    def _parse_session_id(self, segment: str) -> int | None:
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
                }
            )
            return

        if path == "/api/models":
            try:
                models = self.app.ollama.list_models()
                self._send_json(
                    {
                        "online": True,
                        "host": self.app.ollama.host,
                        "models": models,
                    }
                )
            except OllamaError as exc:
                self._send_json(
                    {
                        "online": False,
                        "host": self.app.ollama.host,
                        "models": [],
                        "error": str(exc),
                    },
                    status=exc.status_code,
                )
            return

        if path == "/api/sessions":
            self._send_json(
                {
                    "sessions": self.app.store.list_sessions(),
                    "active_session_id": self.app.store.get_config("active_session_id"),
                }
            )
            return

        parts = [p for p in path.split("/") if p]
        if len(parts) == 3 and parts[0] == "api" and parts[1] == "sessions":
            sid = self._parse_session_id(parts[2])
            if sid is None:
                self._send_json({"error": "ID de sesión inválido"}, status=HTTPStatus.BAD_REQUEST)
                return
            session = self.app.store.get_session(sid)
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

        if path == "/api/sessions":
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
            sid = self._parse_session_id(parts[2])
            if sid is None:
                self._send_json({"error": "ID de sesión inválido"}, status=HTTPStatus.BAD_REQUEST)
                return
            if self.app.store.get_session(sid) is None:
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
            sid = self._parse_session_id(parts[2])
            if sid is None:
                self._send_json({"error": "ID de sesión inválido"}, status=HTTPStatus.BAD_REQUEST)
                return
            self._handle_chat_stream(sid)
            return

        self._send_json({"error": "Ruta no encontrada"}, status=HTTPStatus.NOT_FOUND)

    def do_PATCH(self) -> None:
        if not self._check_access():
            return

        parsed = urllib.parse.urlparse(self.path)
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) != 3 or parts[0] != "api" or parts[1] != "sessions":
            self._send_json({"error": "Ruta no encontrada"}, status=HTTPStatus.NOT_FOUND)
            return

        sid = self._parse_session_id(parts[2])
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
        if len(parts) != 3 or parts[0] != "api" or parts[1] != "sessions":
            self._send_json({"error": "Ruta no encontrada"}, status=HTTPStatus.NOT_FOUND)
            return

        sid = self._parse_session_id(parts[2])
        if sid is None:
            self._send_json({"error": "ID de sesión inválido"}, status=HTTPStatus.BAD_REQUEST)
            return

        if not self.app.store.delete_session(sid):
            self._send_json({"error": "Sesión no encontrada"}, status=HTTPStatus.NOT_FOUND)
            return

        self._send_json({"deleted": sid})

    def _write_sse(self, event: str, data: dict[str, object]) -> None:
        payload = f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
        self.wfile.write(payload.encode("utf-8"))
        self.wfile.flush()

    def _handle_chat_stream(self, session_id: int) -> None:
        session = self.app.store.get_session(session_id)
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
            updated = self.app.store.update_session(session.id, model=model)
            if updated is not None:
                session = updated

        history = self.app.store.get_messages(session.id)
        payload_messages: list[dict[str, str]] = []
        if session.system_prompt:
            payload_messages.append({"role": "system", "content": session.system_prompt})
        for msg in history:
            payload_messages.append({"role": msg.role, "content": msg.content})
        payload_messages.append({"role": "user", "content": content})

        # Abrimos stream antes de enviar encabezados SSE si falla la conexión inicial
        stream_gen = self.app.ollama.chat_stream(
            model=session.model,
            messages=payload_messages,
            num_ctx=session.num_ctx,
        )

        first_token: str | None = None
        try:
            first_token = next(stream_gen)
        except StopIteration:
            first_token = ""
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
            if first_token:
                chunks.append(first_token)
                self._write_sse("token", {"text": first_token})
            for token in stream_gen:
                chunks.append(token)
                self._write_sse("token", {"text": token})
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
            self.app.store.add_exchange(session.id, content, full_reply)
            # Autonombrar sesiones sin nombre usando el inicio del primer mensaje
            if not session.name and len(history) == 0:
                auto_title = " ".join(content.splitlines()[0].split())[:42].strip()
                if auto_title:
                    try:
                        self.app.store.update_session(
                            session.id, name=auto_title, update_name=True
                        )
                    except sqlite3.IntegrityError:
                        pass

        if not client_disconnected:
            refreshed = self.app.store.get_session(session.id)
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
    ctx = AppContext(
        store=store,
        ollama=ollama,
        allowed_networks=networks,
        allowed_cidrs_raw=raw_cidrs,
    )

    server = ThreadingHTTPServer((host, listen_port), OllamaWebHandler)
    server.daemon_threads = True
    server.app_ctx = ctx  # type: ignore[attr-defined]
    return server


def main() -> int:
    server = create_server()
    host, port = server.server_address
    ctx: AppContext = server.app_ctx  # type: ignore[attr-defined]
    print(
        f"ochat-web escuchando en http://{host}:{port}\n"
        f"  Ollama:        {ctx.ollama.host}\n"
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
