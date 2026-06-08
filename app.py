from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse


DB_PATH = Path(__file__).with_name("event_registration.db")
ISO_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


class ApiError(Exception):
    def __init__(self, status: HTTPStatus, message: str):
        self.status = status
        self.message = message
        super().__init__(message)


class EventService:
    def __init__(self, db_path: Path = DB_PATH):
        self.db_path = db_path
        self._write_lock = threading.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, isolation_level=None, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        return conn

    @contextmanager
    def _connection(self):
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._connection() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    total_seats INTEGER NOT NULL CHECK (total_seats > 0),
                    event_date TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS registrations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id INTEGER NOT NULL,
                    user_name TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('active', 'cancelled')),
                    registered_at TEXT NOT NULL,
                    cancelled_at TEXT,
                    FOREIGN KEY (event_id) REFERENCES events(id) ON DELETE CASCADE
                );

                CREATE UNIQUE INDEX IF NOT EXISTS uq_active_registration
                    ON registrations(event_id, lower(user_name))
                    WHERE status = 'active';
                """
            )

    def create_event(self, payload: dict[str, Any]) -> dict[str, Any]:
        name = _required_text(payload, "name")
        total_seats = _required_int(payload, "total_seats")
        event_date = _required_future_datetime(payload, "event_date")
        now = _now()

        if total_seats <= 0:
            raise ApiError(HTTPStatus.BAD_REQUEST, "total_seats must be greater than 0")

        try:
            with self._connection() as conn:
                cursor = conn.execute(
                    """
                    INSERT INTO events (name, total_seats, event_date, created_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (name, total_seats, _format_dt(event_date), _format_dt(now)),
                )
                event_id = cursor.lastrowid
        except sqlite3.IntegrityError:
            raise ApiError(HTTPStatus.CONFLICT, "event name must be unique")

        return self.get_event(event_id)

    def get_event(self, event_id: int) -> dict[str, Any]:
        with self._connection() as conn:
            row = conn.execute(
                """
                SELECT
                    e.id,
                    e.name,
                    e.total_seats,
                    e.event_date,
                    COUNT(r.id) AS total_registrations
                FROM events e
                LEFT JOIN registrations r
                    ON r.event_id = e.id AND r.status = 'active'
                WHERE e.id = ?
                GROUP BY e.id
                """,
                (event_id,),
            ).fetchone()

        if row is None:
            raise ApiError(HTTPStatus.NOT_FOUND, "event not found")
        return _event_from_row(row)

    def list_events(self, sort: str = "date", upcoming_only: bool = False) -> list[dict[str, Any]]:
        order_by = "e.event_date ASC, e.id ASC" if sort == "date" else "e.id ASC"
        where = "WHERE e.event_date > ?" if upcoming_only else ""
        params: tuple[Any, ...] = (_format_dt(_now()),) if upcoming_only else ()

        with self._connection() as conn:
            rows = conn.execute(
                f"""
                SELECT
                    e.id,
                    e.name,
                    e.total_seats,
                    e.event_date,
                    COUNT(r.id) AS total_registrations
                FROM events e
                LEFT JOIN registrations r
                    ON r.event_id = e.id AND r.status = 'active'
                {where}
                GROUP BY e.id
                ORDER BY {order_by}
                """,
                params,
            ).fetchall()

        return [_event_from_row(row) for row in rows]

    def register_user(self, payload: dict[str, Any]) -> dict[str, Any]:
        user_name = _required_text(payload, "user_name")
        event_id = _required_int(payload, "event_id")
        now = _format_dt(_now())

        with self._write_lock:
            with self._connection() as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    event = conn.execute(
                        "SELECT id, total_seats FROM events WHERE id = ?",
                        (event_id,),
                    ).fetchone()
                    if event is None:
                        raise ApiError(HTTPStatus.NOT_FOUND, "event not found")

                    existing = conn.execute(
                        """
                        SELECT id, registered_at
                        FROM registrations
                        WHERE event_id = ? AND lower(user_name) = lower(?) AND status = 'active'
                        """,
                        (event_id, user_name),
                    ).fetchone()
                    if existing is not None:
                        conn.execute("COMMIT")
                        return {
                            "registration_id": existing["id"],
                            "event_id": event_id,
                            "user_name": user_name,
                            "status": "active",
                            "registered_at": existing["registered_at"],
                            "message": "user is already registered for this event",
                        }

                    active_count = conn.execute(
                        """
                        SELECT COUNT(*) AS count
                        FROM registrations
                        WHERE event_id = ? AND status = 'active'
                        """,
                        (event_id,),
                    ).fetchone()["count"]
                    if active_count >= event["total_seats"]:
                        raise ApiError(HTTPStatus.CONFLICT, "event is full")

                    cursor = conn.execute(
                        """
                        INSERT INTO registrations (event_id, user_name, status, registered_at)
                        VALUES (?, ?, 'active', ?)
                        """,
                        (event_id, user_name, now),
                    )
                    conn.execute("COMMIT")
                    return {
                        "registration_id": cursor.lastrowid,
                        "event_id": event_id,
                        "user_name": user_name,
                        "status": "active",
                        "registered_at": now,
                    }
                except Exception:
                    conn.execute("ROLLBACK")
                    raise

    def cancel_registration(self, payload: dict[str, Any]) -> dict[str, Any]:
        user_name = _required_text(payload, "user_name")
        event_id = _required_int(payload, "event_id")
        now = _format_dt(_now())

        with self._write_lock:
            with self._connection() as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    event = conn.execute("SELECT id FROM events WHERE id = ?", (event_id,)).fetchone()
                    if event is None:
                        raise ApiError(HTTPStatus.NOT_FOUND, "event not found")

                    registration = conn.execute(
                        """
                        SELECT id
                        FROM registrations
                        WHERE event_id = ? AND lower(user_name) = lower(?) AND status = 'active'
                        """,
                        (event_id, user_name),
                    ).fetchone()
                    if registration is None:
                        conn.execute("COMMIT")
                        return {
                            "event_id": event_id,
                            "user_name": user_name,
                            "status": "cancelled",
                            "message": "no active registration found",
                        }

                    conn.execute(
                        """
                        UPDATE registrations
                        SET status = 'cancelled', cancelled_at = ?
                        WHERE id = ?
                        """,
                        (now, registration["id"]),
                    )
                    conn.execute("COMMIT")
                    return {
                        "registration_id": registration["id"],
                        "event_id": event_id,
                        "user_name": user_name,
                        "status": "cancelled",
                        "cancelled_at": now,
                    }
                except Exception:
                    conn.execute("ROLLBACK")
                    raise

    def list_active_registrations(self, event_id: int) -> list[dict[str, Any]]:
        with self._connection() as conn:
            rows = conn.execute(
                """
                SELECT id, event_id, user_name, status, registered_at
                FROM registrations
                WHERE event_id = ? AND status = 'active'
                ORDER BY registered_at ASC, id ASC
                """,
                (event_id,),
            ).fetchall()
        return [dict(row) for row in rows]


class RequestHandler(BaseHTTPRequestHandler):
    service: EventService | None = None

    def do_GET(self) -> None:
        try:
            parsed = urlparse(self.path)
            if parsed.path == "/health":
                self._send_json({"status": "ok"})
                return
            if parsed.path == "/events":
                query = parse_qs(parsed.query)
                sort = query.get("sort", ["date"])[0]
                if sort not in {"date", "id"}:
                    raise ApiError(HTTPStatus.BAD_REQUEST, "sort must be 'date' or 'id'")
                upcoming_only = query.get("upcoming", ["false"])[0].lower() in {"1", "true", "yes"}
                self._send_json({"events": self._service().list_events(sort, upcoming_only)})
                return
            if parsed.path.startswith("/events/") and parsed.path.endswith("/registrations"):
                event_id = _path_id(parsed.path, 1)
                self._send_json({"registrations": self._service().list_active_registrations(event_id)})
                return
            raise ApiError(HTTPStatus.NOT_FOUND, "route not found")
        except ApiError as exc:
            self._send_error(exc)

    def do_POST(self) -> None:
        try:
            if self.path == "/events":
                self._send_json(self._service().create_event(self._read_json()), HTTPStatus.CREATED)
                return
            if self.path == "/registrations":
                self._send_json(self._service().register_user(self._read_json()), HTTPStatus.CREATED)
                return
            if self.path == "/registrations/cancel":
                self._send_json(self._service().cancel_registration(self._read_json()))
                return
            raise ApiError(HTTPStatus.NOT_FOUND, "route not found")
        except ApiError as exc:
            self._send_error(exc)
        except json.JSONDecodeError:
            self._send_error(ApiError(HTTPStatus.BAD_REQUEST, "request body must be valid JSON"))

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if length == 0:
            raise ApiError(HTTPStatus.BAD_REQUEST, "request body is required")
        body = self.rfile.read(length).decode("utf-8")
        payload = json.loads(body)
        if not isinstance(payload, dict):
            raise ApiError(HTTPStatus.BAD_REQUEST, "request body must be a JSON object")
        return payload

    def _service(self) -> EventService:
        if RequestHandler.service is None:
            RequestHandler.service = EventService()
        return RequestHandler.service

    def _send_json(self, payload: dict[str, Any], status: HTTPStatus = HTTPStatus.OK) -> None:
        body = json.dumps(payload, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_error(self, error: ApiError) -> None:
        self._send_json({"error": error.message}, error.status)


def _path_id(path: str, index: int) -> int:
    parts = [part for part in path.split("/") if part]
    try:
        return int(parts[index])
    except (IndexError, ValueError):
        raise ApiError(HTTPStatus.BAD_REQUEST, "event id must be an integer")


def _required_text(payload: dict[str, Any], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ApiError(HTTPStatus.BAD_REQUEST, f"{key} is required")
    return value.strip()


def _required_int(payload: dict[str, Any], key: str) -> int:
    value = payload.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ApiError(HTTPStatus.BAD_REQUEST, f"{key} must be an integer")
    return value


def _required_future_datetime(payload: dict[str, Any], key: str) -> datetime:
    value = payload.get(key)
    if not isinstance(value, str):
        raise ApiError(HTTPStatus.BAD_REQUEST, f"{key} is required")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise ApiError(HTTPStatus.BAD_REQUEST, f"{key} must be an ISO 8601 date")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    parsed = parsed.astimezone(timezone.utc)
    if parsed <= _now():
        raise ApiError(HTTPStatus.BAD_REQUEST, f"{key} must be in the future")
    return parsed


def _event_from_row(row: sqlite3.Row) -> dict[str, Any]:
    registrations = row["total_registrations"]
    total_seats = row["total_seats"]
    return {
        "id": row["id"],
        "name": row["name"],
        "event_date": row["event_date"],
        "total_seats": total_seats,
        "total_registrations": registrations,
        "available_seats": total_seats - registrations,
    }


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _format_dt(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime(ISO_FORMAT)


def run(host: str = "127.0.0.1", port: int = 8000) -> None:
    server = ThreadingHTTPServer((host, port), RequestHandler)
    print(f"Event Registration API running at http://{host}:{port}")
    server.serve_forever()


if __name__ == "__main__":
    run()
