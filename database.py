"""SQLite for local development and Neon PostgreSQL for hosted deployment."""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from schedule import Lesson


class Database:
    def __init__(self, path: str, database_url: str | None = None) -> None:
        self.path = path
        self.database_url = (database_url or os.getenv("DATABASE_URL", "")).strip()
        self.is_postgres = bool(self.database_url)
        if not self.is_postgres:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.initialize()

    @contextmanager
    def connection(self) -> Iterator:
        if self.is_postgres:
            import psycopg
            from psycopg.rows import dict_row

            with psycopg.connect(
                self.database_url,
                row_factory=dict_row,
                connect_timeout=10,
                application_name="urokon-bot",
            ) as conn:
                yield conn
            return

        conn = sqlite3.connect(self.path, timeout=15)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _execute(self, conn, query: str, params: tuple = ()):
        if self.is_postgres:
            query = query.replace("?", "%s")
        return conn.execute(query, params)

    def initialize(self) -> None:
        with self.connection() as conn:
            if not self.is_postgres:
                conn.execute("PRAGMA journal_mode = WAL")
            self._execute(conn, """
                CREATE TABLE IF NOT EXISTS lessons (
                    weekday INTEGER NOT NULL CHECK(weekday BETWEEN 0 AND 6),
                    number INTEGER NOT NULL CHECK(number BETWEEN 1 AND 15),
                    subject TEXT NOT NULL,
                    room TEXT NOT NULL DEFAULT '',
                    teacher TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (weekday, number)
                )
            """)
            self._execute(conn, """
                CREATE TABLE IF NOT EXISTS subscribers (
                    user_id BIGINT PRIMARY KEY,
                    is_active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
            """)
            self._execute(conn, """
                CREATE TABLE IF NOT EXISTS admin_state (
                    user_id BIGINT PRIMARY KEY,
                    state TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
            """)
            self._execute(conn, """
                CREATE TABLE IF NOT EXISTS schedule_drafts (
                    user_id BIGINT PRIMARY KEY,
                    rows_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
            """)

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat()

    def subscribe(self, user_id: int) -> None:
        now = self._now()
        with self.connection() as conn:
            self._execute(conn, """
                INSERT INTO subscribers(user_id, is_active, created_at, updated_at)
                VALUES(?, 1, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET is_active=1, updated_at=excluded.updated_at
            """, (user_id, now, now))

    def unsubscribe(self, user_id: int) -> None:
        with self.connection() as conn:
            self._execute(
                conn,
                "UPDATE subscribers SET is_active=0, updated_at=? WHERE user_id=?",
                (self._now(), user_id),
            )

    def subscriber_ids(self) -> list[int]:
        with self.connection() as conn:
            rows = self._execute(
                conn, "SELECT user_id FROM subscribers WHERE is_active=1"
            ).fetchall()
        return [int(row["user_id"]) for row in rows]

    @staticmethod
    def _lesson_from_row(row) -> Lesson:
        return Lesson(
            int(row["weekday"]), int(row["number"]), row["subject"], row["room"], row["teacher"]
        )

    def get_day(self, weekday: int) -> list[Lesson]:
        with self.connection() as conn:
            rows = self._execute(
                conn,
                "SELECT weekday, number, subject, room, teacher FROM lessons WHERE weekday=? ORDER BY number",
                (weekday,),
            ).fetchall()
        return [self._lesson_from_row(row) for row in rows]

    def get_all(self) -> list[Lesson]:
        with self.connection() as conn:
            rows = self._execute(
                conn,
                "SELECT weekday, number, subject, room, teacher FROM lessons ORDER BY weekday, number"
            ).fetchall()
        return [self._lesson_from_row(row) for row in rows]

    def replace_schedule(self, lessons: list[Lesson]) -> None:
        now = self._now()
        with self.connection() as conn:
            self._execute(conn, "DELETE FROM lessons")
            for lesson in lessons:
                self._execute(
                    conn,
                    "INSERT INTO lessons(weekday, number, subject, room, teacher, updated_at) VALUES(?,?,?,?,?,?)",
                    (lesson.weekday, lesson.number, lesson.subject, lesson.room, lesson.teacher, now),
                )

    def upsert_lesson(self, lesson: Lesson) -> None:
        now = self._now()
        with self.connection() as conn:
            self._execute(conn, """
                INSERT INTO lessons(weekday, number, subject, room, teacher, updated_at)
                VALUES(?,?,?,?,?,?)
                ON CONFLICT(weekday, number) DO UPDATE SET
                    subject=excluded.subject, room=excluded.room,
                    teacher=excluded.teacher, updated_at=excluded.updated_at
            """, (lesson.weekday, lesson.number, lesson.subject, lesson.room, lesson.teacher, now))

    def delete_lesson(self, weekday: int, number: int) -> bool:
        with self.connection() as conn:
            cursor = self._execute(
                conn, "DELETE FROM lessons WHERE weekday=? AND number=?", (weekday, number)
            )
            return cursor.rowcount > 0

    def set_state(self, user_id: int, state: str | None) -> None:
        with self.connection() as conn:
            if state is None:
                self._execute(conn, "DELETE FROM admin_state WHERE user_id=?", (user_id,))
            else:
                self._execute(conn, """
                    INSERT INTO admin_state(user_id, state, updated_at) VALUES(?,?,?)
                    ON CONFLICT(user_id) DO UPDATE SET
                        state=excluded.state, updated_at=excluded.updated_at
                """, (user_id, state, self._now()))

    def get_state(self, user_id: int) -> str | None:
        with self.connection() as conn:
            row = self._execute(
                conn, "SELECT state FROM admin_state WHERE user_id=?", (user_id,)
            ).fetchone()
        return str(row["state"]) if row else None

    def save_draft(self, user_id: int, lessons: list[Lesson]) -> None:
        payload = [
            {"weekday": x.weekday, "number": x.number, "subject": x.subject, "room": x.room, "teacher": x.teacher}
            for x in lessons
        ]
        with self.connection() as conn:
            self._execute(conn, """
                INSERT INTO schedule_drafts(user_id, rows_json, created_at) VALUES(?,?,?)
                ON CONFLICT(user_id) DO UPDATE SET
                    rows_json=excluded.rows_json, created_at=excluded.created_at
            """, (user_id, json.dumps(payload, ensure_ascii=False), self._now()))

    def get_draft(self, user_id: int) -> list[Lesson] | None:
        with self.connection() as conn:
            row = self._execute(
                conn, "SELECT rows_json FROM schedule_drafts WHERE user_id=?", (user_id,)
            ).fetchone()
        if not row:
            return None
        return [Lesson(**item) for item in json.loads(row["rows_json"])]

    def delete_draft(self, user_id: int) -> None:
        with self.connection() as conn:
            self._execute(conn, "DELETE FROM schedule_drafts WHERE user_id=?", (user_id,))
