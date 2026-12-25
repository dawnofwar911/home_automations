"""SQLite persistence layer for Sorted."""

from __future__ import annotations

import calendar
import json
import math
import re
import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

VALID_STATUSES = frozenset(
    {"pending", "accepted", "reschedule_requested", "declined", "done"}
)
VALID_RECURRENCES = frozenset({"", "daily", "weekdays", "weekly", "monthly"})
_ACTION_TASK_ID_RE = re.compile(
    r"^SORTED_(?:ACCEPT|DONE|DECLINE|RESCHEDULE|APPROVE_RESCHEDULE)_(\d+)$"
)
_REMINDER_KINDS = frozenset({"reminder", "evening_reminder", "hour_reminder"})
_STATUS_BADGE_LABELS = {
    "accepted": "Accepted",
    "declined": "Can't do it",
    "reschedule_requested": "New time suggested",
    "done": "Done",
}
MEMBER_COLORS = [
    "#4F46E5",  # Indigo
    "#0D9488",  # Teal
    "#E11D48",  # Rose
    "#D97706",  # Amber
    "#2563EB",  # Blue
    "#7C3AED",  # Violet
    "#059669",  # Emerald
    "#DB2777",  # Pink
]

KID_COLORS = [
    "#0D9488",  # Teal
    "#D97706",  # Amber
    "#EC4899",  # Pink
    "#2563EB",  # Blue
    "#7C3AED",  # Violet
    "#059669",  # Emerald
]

MED_PRESETS: dict[str, dict[str, Any]] = {
    "calpol": {
        "key": "calpol",
        "name": "Calpol (Paracetamol)",
        "short_name": "Calpol",
        "min_interval_hours": 4.0,
        "max_doses_24h": 4,
        "default_dose": "5ml",
    },
    "nurofen": {
        "key": "nurofen",
        "name": "Nurofen (Ibuprofen)",
        "short_name": "Nurofen",
        "min_interval_hours": 6.0,
        "max_doses_24h": 3,
        "default_dose": "2.5ml",
    },
    "custom": {
        "key": "custom",
        "name": "Other medicine",
        "short_name": "Other",
        "min_interval_hours": 4.0,
        "max_doses_24h": 0,
        "default_dose": "",
    },
}


def _normalize_utc_iso(raw: str | None) -> str:
    if not raw or not str(raw).strip():
        return utc_now_iso()
    clean = str(raw).strip()
    if clean.endswith("Z"):
        clean = clean[:-1] + "+00:00"
    dt = datetime.fromisoformat(clean)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def _parse_utc_iso(raw: str) -> datetime:
    clean = raw.strip()
    if clean.endswith("Z"):
        clean = clean[:-1] + "+00:00"
    dt = datetime.fromisoformat(clean)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _advance_due_date(due_at: str | None, recurrence: str) -> str | None:
    """Compute the next occurrence's due_at string preserving time-of-day."""
    clean_rec = (recurrence or "").strip().lower()
    if clean_rec not in VALID_RECURRENCES or not clean_rec:
        return None

    time_part = ""
    base_date = date.today()
    if due_at:
        clean = due_at.strip()
        if len(clean) >= 10:
            try:
                base_date = date.fromisoformat(clean[:10])
            except ValueError:
                base_date = date.today()
        if "T" in clean:
            time_part = clean.split("T", 1)[1][:5]

    if clean_rec == "daily":
        next_date = base_date + timedelta(days=1)
    elif clean_rec == "weekdays":
        next_date = base_date + timedelta(days=1)
        while next_date.weekday() >= 5:
            next_date += timedelta(days=1)
    elif clean_rec == "weekly":
        next_date = base_date + timedelta(days=7)
    else:  # monthly
        year = base_date.year + (base_date.month // 12)
        month = (base_date.month % 12) + 1
        last_day = calendar.monthrange(year, month)[1]
        next_date = date(year, month, min(base_date.day, last_day))

    if time_part:
        return f"{next_date.isoformat()}T{time_part}"
    return next_date.isoformat()


class Database:
    """Simple thread-safe SQLite wrapper (single-process asyncio usage)."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA foreign_keys=ON;")
        self._init_schema()

    def close(self) -> None:
        self._conn.close()

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS members (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                ha_user_name TEXT NOT NULL DEFAULT '',
                notify_service TEXT NOT NULL DEFAULT '',
                color TEXT NOT NULL DEFAULT '#4F46E5',
                morning_digest_time TEXT NOT NULL DEFAULT '07:30',
                remind_evening_before INTEGER NOT NULL DEFAULT 1,
                remind_hour_before INTEGER NOT NULL DEFAULT 1,
                last_digest_date TEXT,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                notes TEXT NOT NULL DEFAULT '',
                location TEXT NOT NULL DEFAULT '',
                created_by INTEGER NOT NULL,
                assigned_to INTEGER NOT NULL,
                due_at TEXT,
                all_day INTEGER NOT NULL DEFAULT 0,
                recurrence TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending',
                proposed_due_at TEXT,
                proposed_by INTEGER,
                status_note TEXT NOT NULL DEFAULT '',
                reminded_evening INTEGER NOT NULL DEFAULT 0,
                reminded_hour INTEGER NOT NULL DEFAULT 0,
                completed_at TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY (created_by) REFERENCES members(id) ON DELETE CASCADE,
                FOREIGN KEY (assigned_to) REFERENCES members(id) ON DELETE CASCADE,
                FOREIGN KEY (proposed_by) REFERENCES members(id) ON DELETE SET NULL
            );

            CREATE TABLE IF NOT EXISTS notification_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                member_id INTEGER,
                task_id INTEGER,
                kind TEXT NOT NULL,
                title TEXT NOT NULL,
                message TEXT NOT NULL,
                actions_json TEXT NOT NULL DEFAULT '[]',
                handled INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                FOREIGN KEY (member_id) REFERENCES members(id) ON DELETE SET NULL
            );

            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS checklists (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                icon TEXT NOT NULL DEFAULT '🎒',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS checklist_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                checklist_id INTEGER NOT NULL,
                label TEXT NOT NULL,
                checked INTEGER NOT NULL DEFAULT 0,
                position INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                FOREIGN KEY (checklist_id) REFERENCES checklists(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS kids (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                notes TEXT NOT NULL DEFAULT '',
                color TEXT NOT NULL DEFAULT '#0D9488',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS med_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kid_id INTEGER NOT NULL,
                med_key TEXT NOT NULL,
                med_name TEXT NOT NULL,
                dose TEXT NOT NULL DEFAULT '',
                given_at TEXT NOT NULL,
                min_interval_hours REAL NOT NULL DEFAULT 4.0,
                max_doses_24h INTEGER NOT NULL DEFAULT 4,
                given_by INTEGER,
                notes TEXT NOT NULL DEFAULT '',
                notify_when_safe INTEGER NOT NULL DEFAULT 0,
                reminded_next_safe INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                FOREIGN KEY (kid_id) REFERENCES kids(id) ON DELETE CASCADE,
                FOREIGN KEY (given_by) REFERENCES members(id) ON DELETE SET NULL
            );

            CREATE TABLE IF NOT EXISTS temp_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kid_id INTEGER NOT NULL,
                temp_c REAL NOT NULL,
                measured_at TEXT NOT NULL,
                logged_by INTEGER,
                notes TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                FOREIGN KEY (kid_id) REFERENCES kids(id) ON DELETE CASCADE,
                FOREIGN KEY (logged_by) REFERENCES members(id) ON DELETE SET NULL
            );

            CREATE INDEX IF NOT EXISTS idx_tasks_assigned ON tasks(assigned_to, status);
            CREATE INDEX IF NOT EXISTS idx_tasks_due ON tasks(due_at);
            CREATE INDEX IF NOT EXISTS idx_notifications_created ON notification_log(created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_checklist_items_list ON checklist_items(checklist_id, position, id);
            CREATE INDEX IF NOT EXISTS idx_med_logs_kid_given ON med_logs(kid_id, given_at DESC);
            CREATE INDEX IF NOT EXISTS idx_temp_logs_kid_measured ON temp_logs(kid_id, measured_at DESC);
            """
        )
        # Migrate existing DBs missing proposed_by / recurrence columns
        task_cols = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(tasks)").fetchall()
        }
        if "proposed_by" not in task_cols:
            self._conn.execute(
                "ALTER TABLE tasks ADD COLUMN proposed_by INTEGER REFERENCES members(id) ON DELETE SET NULL"
            )
        if "recurrence" not in task_cols:
            self._conn.execute(
                "ALTER TABLE tasks ADD COLUMN recurrence TEXT NOT NULL DEFAULT ''"
            )
        # Migrate existing DBs missing notification_log.task_id column
        notif_cols = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(notification_log)").fetchall()
        }
        if "task_id" not in notif_cols:
            self._conn.execute(
                "ALTER TABLE notification_log ADD COLUMN task_id INTEGER"
            )
        self._conn.commit()

    # ------------------------------------------------------------------
    # Members
    # ------------------------------------------------------------------
    def _row_to_member(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "name": row["name"],
            "ha_user_name": row["ha_user_name"],
            "notify_service": row["notify_service"],
            "color": row["color"],
            "morning_digest_time": row["morning_digest_time"],
            "remind_evening_before": bool(row["remind_evening_before"]),
            "remind_hour_before": bool(row["remind_hour_before"]),
            "last_digest_date": row["last_digest_date"],
            "created_at": row["created_at"],
        }

    def list_members(self) -> list[dict[str, Any]]:
        rows = self._conn.execute("SELECT * FROM members ORDER BY id ASC").fetchall()
        return [self._row_to_member(r) for r in rows]

    def get_member(self, member_id: int) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM members WHERE id = ?", (member_id,)
        ).fetchone()
        return self._row_to_member(row) if row else None

    def find_member_by_ha_identity(self, *candidates: str | None) -> dict[str, Any] | None:
        cleaned = [c.strip().lower() for c in candidates if c and c.strip()]
        if not cleaned:
            return None
        members = self.list_members()
        for candidate in cleaned:
            for member in members:
                if member["ha_user_name"] and member["ha_user_name"].strip().lower() == candidate:
                    return member
        for candidate in cleaned:
            for member in members:
                if member["name"].strip().lower() == candidate:
                    return member
        return None

    def create_member(
        self,
        name: str,
        *,
        ha_user_name: str = "",
        notify_service: str = "",
        color: str | None = None,
        morning_digest_time: str = "07:30",
        remind_evening_before: bool = True,
        remind_hour_before: bool = True,
    ) -> dict[str, Any]:
        clean_name = name.strip()
        if not clean_name:
            raise ValueError("Member name cannot be empty.")
        if not color:
            existing = len(self.list_members())
            color = MEMBER_COLORS[existing % len(MEMBER_COLORS)]
        now = utc_now_iso()
        cur = self._conn.execute(
            """
            INSERT INTO members (
                name, ha_user_name, notify_service, color,
                morning_digest_time, remind_evening_before, remind_hour_before, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                clean_name,
                ha_user_name.strip(),
                notify_service.strip(),
                color.strip(),
                morning_digest_time.strip() or "07:30",
                1 if remind_evening_before else 0,
                1 if remind_hour_before else 0,
                now,
            ),
        )
        self._conn.commit()
        member = self.get_member(int(cur.lastrowid))
        assert member is not None
        return member

    def update_member(self, member_id: int, fields: dict[str, Any]) -> dict[str, Any] | None:
        existing = self.get_member(member_id)
        if not existing:
            return None

        allowed = {
            "name",
            "ha_user_name",
            "notify_service",
            "color",
            "morning_digest_time",
            "remind_evening_before",
            "remind_hour_before",
            "last_digest_date",
        }
        updates: list[str] = []
        params: list[Any] = []
        for key, value in fields.items():
            if key not in allowed:
                continue
            if key == "name":
                clean = str(value).strip()
                if not clean:
                    raise ValueError("Member name cannot be empty.")
                updates.append("name = ?")
                params.append(clean)
            elif key in {"remind_evening_before", "remind_hour_before"}:
                updates.append(f"{key} = ?")
                params.append(1 if value else 0)
            elif key == "last_digest_date":
                updates.append("last_digest_date = ?")
                params.append(str(value).strip() if value else None)
            else:
                updates.append(f"{key} = ?")
                params.append(str(value or "").strip())

        if not updates:
            return existing

        params.append(member_id)
        self._conn.execute(
            f"UPDATE members SET {', '.join(updates)} WHERE id = ?",
            params,
        )
        self._conn.commit()
        return self.get_member(member_id)

    def delete_member(self, member_id: int) -> bool:
        cur = self._conn.execute("DELETE FROM members WHERE id = ?", (member_id,))
        self._conn.commit()
        return cur.rowcount > 0

    # ------------------------------------------------------------------
    # Tasks
    # ------------------------------------------------------------------
    _TASK_SELECT = """
        SELECT
            t.*,
            c.name  AS created_by_name,
            c.color AS created_by_color,
            a.name  AS assigned_to_name,
            a.color AS assigned_to_color,
            p.name  AS proposed_by_name
        FROM tasks t
        JOIN members c ON c.id = t.created_by
        JOIN members a ON a.id = t.assigned_to
        LEFT JOIN members p ON p.id = t.proposed_by
    """

    def _row_to_task(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "title": row["title"],
            "notes": row["notes"],
            "location": row["location"],
            "created_by": int(row["created_by"]),
            "created_by_name": row["created_by_name"],
            "created_by_color": row["created_by_color"],
            "assigned_to": int(row["assigned_to"]),
            "assigned_to_name": row["assigned_to_name"],
            "assigned_to_color": row["assigned_to_color"],
            "due_at": row["due_at"],
            "all_day": bool(row["all_day"]),
            "recurrence": row["recurrence"] or "",
            "status": row["status"],
            "proposed_due_at": row["proposed_due_at"],
            "proposed_by": int(row["proposed_by"]) if row["proposed_by"] is not None else None,
            "proposed_by_name": row["proposed_by_name"] or "",
            "status_note": row["status_note"],
            "reminded_evening": bool(row["reminded_evening"]),
            "reminded_hour": bool(row["reminded_hour"]),
            "completed_at": row["completed_at"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def list_tasks(
        self,
        *,
        assigned_to: int | None = None,
        created_by: int | None = None,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if assigned_to is not None:
            clauses.append("t.assigned_to = ?")
            params.append(assigned_to)
        if created_by is not None:
            clauses.append("t.created_by = ?")
            params.append(created_by)
        if status is not None:
            clauses.append("t.status = ?")
            params.append(status)

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = (
            f"{self._TASK_SELECT} {where} "
            "ORDER BY CASE WHEN t.status = 'done' THEN 1 ELSE 0 END ASC, "
            "CASE WHEN t.due_at IS NULL OR t.due_at = '' THEN 1 ELSE 0 END ASC, "
            "t.due_at ASC, t.created_at DESC"
        )
        rows = self._conn.execute(sql, params).fetchall()
        return [self._row_to_task(r) for r in rows]

    def get_task(self, task_id: int) -> dict[str, Any] | None:
        row = self._conn.execute(
            f"{self._TASK_SELECT} WHERE t.id = ?", (task_id,)
        ).fetchone()
        return self._row_to_task(row) if row else None

    def create_task(
        self,
        *,
        title: str,
        created_by: int,
        assigned_to: int,
        notes: str = "",
        location: str = "",
        due_at: str | None = None,
        all_day: bool = False,
        recurrence: str = "",
        status: str | None = None,
        status_note: str = "",
        completed_at: str | None = None,
    ) -> dict[str, Any]:
        clean_title = title.strip()
        if not clean_title:
            raise ValueError("Task title cannot be empty.")
        clean_due = due_at.strip() if due_at and due_at.strip() else None
        if clean_due and len(clean_due) == 10:
            all_day = True
        clean_recurrence = (recurrence or "").strip().lower()
        if clean_recurrence not in VALID_RECURRENCES:
            raise ValueError(f"Invalid recurrence: {recurrence}")

        if status is None:
            status = "accepted" if created_by == assigned_to else "pending"
        if status not in VALID_STATUSES:
            raise ValueError(f"Invalid status: {status}")

        now = utc_now_iso()
        if status == "done" and not completed_at:
            completed_at = now

        cur = self._conn.execute(
            """
            INSERT INTO tasks (
                title, notes, location, created_by, assigned_to, due_at, all_day,
                recurrence, status, status_note, completed_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                clean_title,
                notes.strip(),
                location.strip(),
                int(created_by),
                int(assigned_to),
                clean_due,
                1 if all_day else 0,
                clean_recurrence,
                status,
                status_note.strip(),
                completed_at,
                now,
                now,
            ),
        )
        self._conn.commit()
        task = self.get_task(int(cur.lastrowid))
        assert task is not None
        return task

    def update_task(
        self,
        task_id: int,
        fields: dict[str, Any],
        *,
        actor_id: int | None = None,
    ) -> tuple[dict[str, Any] | None, dict[str, Any]]:
        """Update task fields. Returns (updated_task, changes_summary)."""
        existing = self.get_task(task_id)
        if not existing:
            return None, {
                "reassigned": False,
                "previous_assigned_to": None,
                "changed_fields": [],
                "title_needs_reconfirm": False,
            }

        updates: list[str] = []
        params: list[Any] = []
        was_reassigned = False
        previous_assigned_to = existing["assigned_to"]
        changed_fields: list[str] = []

        if "title" in fields:
            clean = str(fields["title"] or "").strip()
            if not clean:
                raise ValueError("Task title cannot be empty.")
            if clean != existing["title"]:
                changed_fields.append("title")
            updates.append("title = ?")
            params.append(clean)

        for key in ("notes", "location", "status_note"):
            if key in fields:
                clean_val = str(fields[key] or "").strip()
                if key in ("notes", "location") and clean_val != existing[key]:
                    changed_fields.append(key)
                updates.append(f"{key} = ?")
                params.append(clean_val)

        if "due_at" in fields:
            clean_due = str(fields["due_at"]).strip() if fields["due_at"] else None
            updates.append("due_at = ?")
            params.append(clean_due)
            if clean_due != existing["due_at"]:
                changed_fields.append("time")
                updates.append("reminded_evening = 0")
                updates.append("reminded_hour = 0")
            if clean_due and len(clean_due) == 10 and "all_day" not in fields:
                updates.append("all_day = 1")

        if "all_day" in fields:
            new_all_day = bool(fields["all_day"])
            if new_all_day != existing["all_day"] and "time" not in changed_fields:
                changed_fields.append("time")
            updates.append("all_day = ?")
            params.append(1 if new_all_day else 0)

        if "recurrence" in fields:
            new_rec = str(fields["recurrence"] or "").strip().lower()
            if new_rec not in VALID_RECURRENCES:
                raise ValueError(f"Invalid recurrence: {new_rec}")
            if new_rec != existing["recurrence"]:
                changed_fields.append("repeat")
            updates.append("recurrence = ?")
            params.append(new_rec)

        if "assigned_to" in fields and fields["assigned_to"] is not None:
            new_assignee = int(fields["assigned_to"])
            if new_assignee != existing["assigned_to"]:
                was_reassigned = True
                updates.append("assigned_to = ?")
                params.append(new_assignee)
                # Claiming it yourself accepts immediately; handing off to someone else sets pending
                if actor_id is not None:
                    new_status = "accepted" if new_assignee == actor_id else "pending"
                else:
                    new_status = "accepted" if new_assignee == existing["created_by"] else "pending"
                updates.append("status = ?")
                params.append(new_status)
                updates.append("proposed_due_at = NULL")
                updates.append("proposed_by = NULL")
                updates.append("status_note = ''")
                updates.append("reminded_evening = 0")
                updates.append("reminded_hour = 0")
                updates.append("completed_at = NULL")

        if (
            not was_reassigned
            and not existing["due_at"]
            and "due_at" in fields
            and fields.get("due_at")
            and existing["status"] == "pending"
            and actor_id is not None
            and actor_id == existing["assigned_to"]
        ):
            updates.append("status = 'accepted'")

        title_needs_reconfirm = False
        if (
            not was_reassigned
            and existing["created_by"] != existing["assigned_to"]
            and existing["status"] == "accepted"
            and "title" in changed_fields
            and actor_id is not None
            and actor_id == existing["created_by"]
        ):
            title_needs_reconfirm = True
            updates.append("status = 'pending'")
            updates.append("proposed_due_at = NULL")
            updates.append("proposed_by = NULL")

        changes = {
            "reassigned": was_reassigned,
            "previous_assigned_to": previous_assigned_to,
            "changed_fields": changed_fields,
            "title_needs_reconfirm": title_needs_reconfirm,
        }
        if not updates:
            return existing, changes

        updates.append("updated_at = ?")
        params.append(utc_now_iso())
        params.append(task_id)
        self._conn.execute(
            f"UPDATE tasks SET {', '.join(updates)} WHERE id = ?",
            params,
        )
        self._conn.commit()
        return self.get_task(task_id), changes

    def apply_task_action(
        self,
        task_id: int,
        action: str,
        *,
        note: str = "",
        proposed_due_at: str | None = None,
        actor_id: int | None = None,
    ) -> dict[str, Any] | None:
        existing = self.get_task(task_id)
        if not existing:
            return None

        now = utc_now_iso()
        clean_note = (note or "").strip()

        if action == "accept":
            self._conn.execute(
                """
                UPDATE tasks
                SET status = 'accepted', proposed_due_at = NULL, proposed_by = NULL,
                    status_note = CASE WHEN ? != '' THEN ? ELSE status_note END,
                    completed_at = NULL, updated_at = ?
                WHERE id = ?
                """,
                (clean_note, clean_note, now, task_id),
            )
        elif action == "done":
            was_already_done = existing["status"] == "done"
            self._conn.execute(
                """
                UPDATE tasks
                SET status = 'done', proposed_due_at = NULL, proposed_by = NULL,
                    status_note = CASE WHEN ? != '' THEN ? ELSE status_note END,
                    completed_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (clean_note, clean_note, now, now, task_id),
            )
            if not was_already_done and existing.get("recurrence"):
                next_due = _advance_due_date(existing.get("due_at"), existing["recurrence"])
                self._conn.execute(
                    """
                    INSERT INTO tasks (
                        title, notes, location, created_by, assigned_to, due_at, all_day,
                        recurrence, status, status_note, completed_at, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'accepted', '', NULL, ?, ?)
                    """,
                    (
                        existing["title"],
                        existing["notes"],
                        existing["location"],
                        existing["created_by"],
                        existing["assigned_to"],
                        next_due,
                        1 if existing["all_day"] else 0,
                        existing["recurrence"],
                        now,
                        now,
                    ),
                )
        elif action == "reopen":
            self._conn.execute(
                """
                UPDATE tasks
                SET status = 'accepted', completed_at = NULL,
                    reminded_evening = 0, reminded_hour = 0, updated_at = ?
                WHERE id = ?
                """,
                (now, task_id),
            )
        elif action == "decline":
            self._conn.execute(
                """
                UPDATE tasks
                SET status = 'declined', proposed_due_at = NULL, proposed_by = NULL,
                    status_note = ?, completed_at = NULL, updated_at = ?
                WHERE id = ?
                """,
                (clean_note, now, task_id),
            )
        elif action == "propose_reschedule":
            clean_proposed = (proposed_due_at or "").strip()
            if not clean_proposed:
                raise ValueError("A proposed date/time is required.")
            is_direct_set = (
                existing["created_by"] == existing["assigned_to"]
                or (
                    not existing["due_at"]
                    and actor_id is not None
                    and int(actor_id) == existing["assigned_to"]
                )
            )
            if is_direct_set:
                is_all_day = 1 if len(clean_proposed) == 10 else 0
                self._conn.execute(
                    """
                    UPDATE tasks
                    SET due_at = ?, all_day = ?, proposed_due_at = NULL, proposed_by = NULL,
                        status = 'accepted', status_note = ?,
                        reminded_evening = 0, reminded_hour = 0, updated_at = ?
                    WHERE id = ?
                    """,
                    (clean_proposed, is_all_day, clean_note, now, task_id),
                )
            else:
                self._conn.execute(
                    """
                    UPDATE tasks
                    SET status = 'reschedule_requested', proposed_due_at = ?, proposed_by = ?,
                        status_note = ?, completed_at = NULL, updated_at = ?
                    WHERE id = ?
                    """,
                    (clean_proposed, actor_id, clean_note, now, task_id),
                )
        elif action == "accept_reschedule":
            target_due = existing["proposed_due_at"] or existing["due_at"]
            is_all_day = 1 if (target_due and len(target_due) == 10) else existing["all_day"]
            self._conn.execute(
                """
                UPDATE tasks
                SET due_at = ?, all_day = ?, proposed_due_at = NULL, proposed_by = NULL,
                    status = 'accepted', status_note = '',
                    reminded_evening = 0, reminded_hour = 0,
                    completed_at = NULL, updated_at = ?
                WHERE id = ?
                """,
                (target_due, 1 if is_all_day else 0, now, task_id),
            )
        else:
            raise ValueError(f"Unsupported task action: {action}")

        self._conn.commit()
        return self.get_task(task_id)

    def mark_task_reminded(self, task_id: int, field: str) -> None:
        if field not in {"reminded_evening", "reminded_hour"}:
            raise ValueError(f"Invalid reminder field: {field}")
        self._conn.execute(
            f"UPDATE tasks SET {field} = 1, updated_at = ? WHERE id = ?",
            (utc_now_iso(), task_id),
        )
        self._conn.commit()

    def delete_task(self, task_id: int) -> bool:
        cur = self._conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
        self._conn.commit()
        return cur.rowcount > 0

    # ------------------------------------------------------------------
    # Notifications Log
    # ------------------------------------------------------------------
    def _row_to_notification(self, row: sqlite3.Row) -> dict[str, Any]:
        try:
            actions = json.loads(row["actions_json"])
        except (TypeError, json.JSONDecodeError):
            actions = []
        task_id = int(row["task_id"]) if row["task_id"] is not None else None
        if task_id is None:
            for item in actions:
                m = _ACTION_TASK_ID_RE.match(str(item.get("action") or ""))
                if m:
                    task_id = int(m.group(1))
                    break
        return {
            "id": int(row["id"]),
            "member_id": int(row["member_id"]) if row["member_id"] is not None else None,
            "task_id": task_id,
            "member_name": row["member_name"] or "",
            "member_color": row["member_color"] or "#64748B",
            "kind": row["kind"],
            "title": row["title"],
            "message": row["message"],
            "actions": actions,
            "handled": bool(row["handled"]),
            "resolved_label": "",
            "created_at": row["created_at"],
        }

    def log_notification(
        self,
        *,
        member_id: int | None,
        kind: str,
        title: str,
        message: str,
        actions: list[dict[str, str]] | None = None,
        task_id: int | None = None,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        cur = self._conn.execute(
            """
            INSERT INTO notification_log (
                member_id, task_id, kind, title, message, actions_json, handled, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, 0, ?)
            """,
            (
                member_id,
                task_id,
                kind,
                title,
                message,
                json.dumps(actions or []),
                now,
            ),
        )
        # Keep the table tidy for small HA Green storage
        self._conn.execute(
            """
            DELETE FROM notification_log
            WHERE id NOT IN (
                SELECT id FROM notification_log ORDER BY id DESC LIMIT 200
            )
            """
        )
        self._conn.commit()
        row = self._conn.execute(
            """
            SELECT n.*, m.name AS member_name, m.color AS member_color
            FROM notification_log n
            LEFT JOIN members m ON m.id = n.member_id
            WHERE n.id = ?
            """,
            (int(cur.lastrowid),),
        ).fetchone()
        assert row is not None
        return self._row_to_notification(row)

    def list_notifications(self, limit: int = 50) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            """
            SELECT n.*, m.name AS member_name, m.color AS member_color
            FROM notification_log n
            LEFT JOIN members m ON m.id = n.member_id
            ORDER BY n.id DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        items = [self._row_to_notification(r) for r in rows]

        referenced_ids = {
            item["task_id"]
            for item in items
            if item["task_id"] is not None and item["actions"]
        }
        task_states: dict[int, dict[str, Any]] = {}
        if referenced_ids:
            placeholders = ",".join("?" for _ in referenced_ids)
            task_rows = self._conn.execute(
                f"SELECT id, status, assigned_to FROM tasks WHERE id IN ({placeholders})",
                tuple(referenced_ids),
            ).fetchall()
            for tr in task_rows:
                task_states[int(tr["id"])] = {
                    "status": tr["status"],
                    "assigned_to": int(tr["assigned_to"]),
                }

        for item in items:
            if not item["actions"]:
                continue
            tid = item["task_id"]
            kind = item["kind"]
            has_approve_action = any(
                str(a.get("action") or "").startswith("SORTED_APPROVE_RESCHEDULE_")
                for a in item["actions"]
            )
            if kind != "handoff" and kind not in _REMINDER_KINDS and not has_approve_action:
                continue

            if tid is None:
                continue
            task_info = task_states.get(tid)
            if task_info is None:
                item["handled"] = True
                item["actions"] = []
                item["resolved_label"] = "Deleted"
                continue

            status = task_info["status"]
            if has_approve_action:
                if status != "reschedule_requested":
                    item["handled"] = True
                    item["actions"] = []
                    item["resolved_label"] = _STATUS_BADGE_LABELS.get(status, "Handled")
                continue

            if task_info["assigned_to"] != item["member_id"]:
                item["handled"] = True
                item["actions"] = []
                item["resolved_label"] = "Reassigned"
            elif status == "done":
                item["handled"] = True
                item["actions"] = []
                item["resolved_label"] = "Done"
            elif kind == "handoff" and status != "pending":
                item["handled"] = True
                item["actions"] = []
                item["resolved_label"] = _STATUS_BADGE_LABELS.get(status, "Handled")
            elif kind in _REMINDER_KINDS:
                if status == "declined":
                    item["handled"] = True
                    item["actions"] = []
                    item["resolved_label"] = "Can't do it"
                elif status == "reschedule_requested":
                    item["handled"] = True
                    item["actions"] = []
                    item["resolved_label"] = "New time suggested"
                elif status != "pending":
                    item["actions"] = [
                        a
                        for a in item["actions"]
                        if not str(a.get("action") or "").startswith("SORTED_ACCEPT_")
                    ]

            # Upgrade older unhandled notifications in place to include Reschedule
            if not item["handled"] and item["actions"]:
                resched_key = f"SORTED_RESCHEDULE_{tid}"
                has_resched = any(a.get("action") == resched_key for a in item["actions"])
                if not has_resched:
                    resched_action = {
                        "action": resched_key,
                        "title": "Reschedule",
                        "behavior": "textInput",
                        "textInputButtonTitle": "Suggest",
                        "textInputPlaceholder": "e.g. tomorrow 6pm or in 1 hour",
                    }
                    new_actions: list[dict[str, str]] = []
                    inserted = False
                    for a in item["actions"]:
                        if not inserted and str(a.get("action") or "").startswith("SORTED_DECLINE_"):
                            new_actions.append(resched_action)
                            inserted = True
                        new_actions.append(a)
                    if not inserted:
                        new_actions.append(resched_action)
                    item["actions"] = new_actions

        return items

    def mark_notification_handled(self, log_id: int) -> bool:
        cur = self._conn.execute(
            "UPDATE notification_log SET handled = 1 WHERE id = ?", (log_id,)
        )
        self._conn.commit()
        return cur.rowcount > 0

    def mark_task_notifications_handled(self, task_id: int) -> int:
        cur = self._conn.execute(
            """
            UPDATE notification_log
            SET handled = 1
            WHERE handled = 0 AND (
                task_id = ?
                OR (task_id IS NULL AND actions_json LIKE ?)
            )
            """,
            (task_id, f"%_{task_id}\"%"),
        )
        self._conn.commit()
        return cur.rowcount

    # ------------------------------------------------------------------
    # Checklists
    # ------------------------------------------------------------------
    def _row_to_checklist_item(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "checklist_id": int(row["checklist_id"]),
            "label": row["label"],
            "checked": bool(row["checked"]),
            "position": int(row["position"]),
            "created_at": row["created_at"],
        }

    def list_checklists(self) -> list[dict[str, Any]]:
        list_rows = self._conn.execute(
            "SELECT * FROM checklists ORDER BY id ASC"
        ).fetchall()
        item_rows = self._conn.execute(
            "SELECT * FROM checklist_items ORDER BY checklist_id ASC, position ASC, id ASC"
        ).fetchall()
        items_by_list: dict[int, list[dict[str, Any]]] = {}
        for r in item_rows:
            cid = int(r["checklist_id"])
            items_by_list.setdefault(cid, []).append(self._row_to_checklist_item(r))

        result: list[dict[str, Any]] = []
        for lr in list_rows:
            cid = int(lr["id"])
            items = items_by_list.get(cid, [])
            result.append(
                {
                    "id": cid,
                    "title": lr["title"],
                    "icon": lr["icon"],
                    "items": items,
                    "checked_count": sum(1 for i in items if i["checked"]),
                    "total_count": len(items),
                    "created_at": lr["created_at"],
                    "updated_at": lr["updated_at"],
                }
            )
        return result

    def get_checklist(self, checklist_id: int) -> dict[str, Any] | None:
        return next((c for c in self.list_checklists() if c["id"] == checklist_id), None)

    def create_checklist(
        self,
        title: str,
        *,
        icon: str = "🎒",
        items: list[str] | None = None,
    ) -> dict[str, Any]:
        clean_title = title.strip()
        if not clean_title:
            raise ValueError("Checklist title cannot be empty.")
        clean_icon = (icon or "🎒").strip()[:8] or "🎒"
        now = utc_now_iso()
        cur = self._conn.execute(
            "INSERT INTO checklists (title, icon, created_at, updated_at) VALUES (?, ?, ?, ?)",
            (clean_title, clean_icon, now, now),
        )
        cid = int(cur.lastrowid)
        for pos, raw_label in enumerate(items or []):
            label = str(raw_label).strip()
            if label:
                self._conn.execute(
                    """
                    INSERT INTO checklist_items (checklist_id, label, checked, position, created_at)
                    VALUES (?, ?, 0, ?, ?)
                    """,
                    (cid, label, pos, now),
                )
        self._conn.commit()
        created = self.get_checklist(cid)
        assert created is not None
        return created

    def update_checklist(
        self,
        checklist_id: int,
        *,
        title: str | None = None,
        icon: str | None = None,
    ) -> dict[str, Any] | None:
        existing = self.get_checklist(checklist_id)
        if not existing:
            return None
        updates: list[str] = []
        params: list[Any] = []
        if title is not None:
            clean_title = title.strip()
            if not clean_title:
                raise ValueError("Checklist title cannot be empty.")
            updates.append("title = ?")
            params.append(clean_title)
        if icon is not None:
            clean_icon = icon.strip()[:8] or "🎒"
            updates.append("icon = ?")
            params.append(clean_icon)
        if not updates:
            return existing
        updates.append("updated_at = ?")
        params.append(utc_now_iso())
        params.append(checklist_id)
        self._conn.execute(
            f"UPDATE checklists SET {', '.join(updates)} WHERE id = ?",
            params,
        )
        self._conn.commit()
        return self.get_checklist(checklist_id)

    def delete_checklist(self, checklist_id: int) -> bool:
        cur = self._conn.execute("DELETE FROM checklists WHERE id = ?", (checklist_id,))
        self._conn.commit()
        return cur.rowcount > 0

    def add_checklist_item(self, checklist_id: int, label: str) -> dict[str, Any] | None:
        if not self.get_checklist(checklist_id):
            return None
        clean_label = label.strip()
        if not clean_label:
            raise ValueError("Item cannot be empty.")
        pos_row = self._conn.execute(
            "SELECT COALESCE(MAX(position), -1) + 1 AS next_pos FROM checklist_items WHERE checklist_id = ?",
            (checklist_id,),
        ).fetchone()
        next_pos = int(pos_row["next_pos"]) if pos_row else 0
        now = utc_now_iso()
        cur = self._conn.execute(
            """
            INSERT INTO checklist_items (checklist_id, label, checked, position, created_at)
            VALUES (?, ?, 0, ?, ?)
            """,
            (checklist_id, clean_label, next_pos, now),
        )
        self._conn.execute(
            "UPDATE checklists SET updated_at = ? WHERE id = ?",
            (now, checklist_id),
        )
        self._conn.commit()
        row = self._conn.execute(
            "SELECT * FROM checklist_items WHERE id = ?", (int(cur.lastrowid),)
        ).fetchone()
        assert row is not None
        return self._row_to_checklist_item(row)

    def update_checklist_item(
        self,
        item_id: int,
        *,
        checked: bool | None = None,
        label: str | None = None,
    ) -> dict[str, Any] | None:
        existing = self._conn.execute(
            "SELECT * FROM checklist_items WHERE id = ?", (item_id,)
        ).fetchone()
        if not existing:
            return None
        updates: list[str] = []
        params: list[Any] = []
        if checked is not None:
            updates.append("checked = ?")
            params.append(1 if checked else 0)
        if label is not None:
            clean_label = label.strip()
            if not clean_label:
                raise ValueError("Item cannot be empty.")
            updates.append("label = ?")
            params.append(clean_label)
        if not updates:
            return self._row_to_checklist_item(existing)
        params.append(item_id)
        self._conn.execute(
            f"UPDATE checklist_items SET {', '.join(updates)} WHERE id = ?",
            params,
        )
        self._conn.execute(
            "UPDATE checklists SET updated_at = ? WHERE id = ?",
            (utc_now_iso(), int(existing["checklist_id"])),
        )
        self._conn.commit()
        row = self._conn.execute(
            "SELECT * FROM checklist_items WHERE id = ?", (item_id,)
        ).fetchone()
        assert row is not None
        return self._row_to_checklist_item(row)

    def delete_checklist_item(self, item_id: int) -> bool:
        cur = self._conn.execute("DELETE FROM checklist_items WHERE id = ?", (item_id,))
        self._conn.commit()
        return cur.rowcount > 0

    def reset_checklist(self, checklist_id: int) -> dict[str, Any] | None:
        if not self.get_checklist(checklist_id):
            return None
        self._conn.execute(
            "UPDATE checklist_items SET checked = 0 WHERE checklist_id = ?",
            (checklist_id,),
        )
        self._conn.execute(
            "UPDATE checklists SET updated_at = ? WHERE id = ?",
            (utc_now_iso(), checklist_id),
        )
        self._conn.commit()
        return self.get_checklist(checklist_id)

    def seed_default_checklists_if_needed(self) -> bool:
        row = self._conn.execute(
            "SELECT value FROM meta WHERE key = 'checklists_seeded'"
        ).fetchone()
        if row:
            return False
        self._conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('checklists_seeded', '1')"
        )
        if not self.list_checklists():
            self.create_checklist(
                "Nursery / Outing Bag",
                icon="🎒",
                items=[
                    "Nappies & wipes",
                    "Spare clothes",
                    "Water bottle / cup",
                    "Snacks",
                    "Comforter",
                ],
            )
            self.create_checklist(
                "Swimming Bag",
                icon="🏊",
                items=[
                    "Swimsuit & swim nappy",
                    "Towels",
                    "Goggles",
                    "Dry clothes & socks",
                    "Hairbrush",
                ],
            )
        else:
            self._conn.commit()
        return True

    # ------------------------------------------------------------------
    # Kids, Medicine & Fever Tracker
    # ------------------------------------------------------------------
    def _row_to_kid(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "name": row["name"],
            "notes": row["notes"],
            "color": row["color"],
            "created_at": row["created_at"],
        }

    def list_kids(self) -> list[dict[str, Any]]:
        rows = self._conn.execute("SELECT * FROM kids ORDER BY id ASC").fetchall()
        return [self._row_to_kid(r) for r in rows]

    def get_kid(self, kid_id: int) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM kids WHERE id = ?", (kid_id,)).fetchone()
        return self._row_to_kid(row) if row else None

    def find_kid_by_name(self, name: str | None) -> dict[str, Any] | None:
        if not name or not name.strip():
            return None
        target = name.strip().lower()
        kids = self.list_kids()
        for kid in kids:
            if kid["name"].strip().lower() == target:
                return kid
        for kid in kids:
            first = kid["name"].strip().split()[0].lower()
            if first == target or target in kid["name"].strip().lower():
                return kid
        return None

    def create_kid(
        self,
        name: str,
        *,
        notes: str = "",
        color: str | None = None,
    ) -> dict[str, Any]:
        clean_name = name.strip()
        if not clean_name:
            raise ValueError("Child name cannot be empty.")
        if not color:
            existing = len(self.list_kids())
            color = KID_COLORS[existing % len(KID_COLORS)]
        now = utc_now_iso()
        cur = self._conn.execute(
            "INSERT INTO kids (name, notes, color, created_at) VALUES (?, ?, ?, ?)",
            (clean_name, (notes or "").strip(), color.strip(), now),
        )
        self._conn.commit()
        kid = self.get_kid(int(cur.lastrowid))
        assert kid is not None
        return kid

    def update_kid(self, kid_id: int, fields: dict[str, Any]) -> dict[str, Any] | None:
        existing = self.get_kid(kid_id)
        if not existing:
            return None
        updates: list[str] = []
        params: list[Any] = []
        if "name" in fields:
            clean_name = str(fields["name"] or "").strip()
            if not clean_name:
                raise ValueError("Child name cannot be empty.")
            updates.append("name = ?")
            params.append(clean_name)
        if "notes" in fields:
            updates.append("notes = ?")
            params.append(str(fields["notes"] or "").strip())
        if "color" in fields and fields["color"]:
            updates.append("color = ?")
            params.append(str(fields["color"]).strip())
        if not updates:
            return existing
        params.append(kid_id)
        self._conn.execute(
            f"UPDATE kids SET {', '.join(updates)} WHERE id = ?",
            params,
        )
        self._conn.commit()
        return self.get_kid(kid_id)

    def delete_kid(self, kid_id: int) -> bool:
        cur = self._conn.execute("DELETE FROM kids WHERE id = ?", (kid_id,))
        self._conn.commit()
        return cur.rowcount > 0

    def _row_to_med_log(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "kid_id": int(row["kid_id"]),
            "kid_name": row["kid_name"],
            "med_key": row["med_key"],
            "med_name": row["med_name"],
            "dose": row["dose"],
            "given_at": row["given_at"],
            "min_interval_hours": float(row["min_interval_hours"]),
            "max_doses_24h": int(row["max_doses_24h"]),
            "given_by": int(row["given_by"]) if row["given_by"] is not None else None,
            "given_by_name": row["given_by_name"] or "",
            "notes": row["notes"],
            "notify_when_safe": bool(row["notify_when_safe"]),
            "reminded_next_safe": bool(row["reminded_next_safe"]),
            "created_at": row["created_at"],
        }

    def _row_to_temp_log(self, row: sqlite3.Row) -> dict[str, Any]:
        temp_c = round(float(row["temp_c"]), 1)
        return {
            "id": int(row["id"]),
            "kid_id": int(row["kid_id"]),
            "kid_name": row["kid_name"],
            "temp_c": temp_c,
            "is_fever": temp_c >= 38.0,
            "measured_at": row["measured_at"],
            "logged_by": int(row["logged_by"]) if row["logged_by"] is not None else None,
            "logged_by_name": row["logged_by_name"] or "",
            "notes": row["notes"],
            "created_at": row["created_at"],
        }

    def log_med_dose(
        self,
        *,
        kid_id: int,
        med_key: str,
        med_name: str = "",
        dose: str = "",
        given_at: str | None = None,
        min_interval_hours: float | None = None,
        max_doses_24h: int | None = None,
        given_by: int | None = None,
        notes: str = "",
        notify_when_safe: bool = False,
    ) -> dict[str, Any]:
        if not self.get_kid(int(kid_id)):
            raise ValueError("Child not found.")

        key = (med_key or "custom").strip().lower()
        if key not in MED_PRESETS:
            key = "custom"
        preset = MED_PRESETS[key]

        clean_name = (med_name or "").strip()
        if not clean_name:
            if key == "custom":
                raise ValueError("Enter a medicine name.")
            clean_name = preset["name"]

        if min_interval_hours is None or str(min_interval_hours).strip() == "":
            interval = float(preset["min_interval_hours"])
        else:
            interval = float(min_interval_hours)
        if interval < 0.5 or interval > 72:
            raise ValueError("Interval must be between 0.5 and 72 hours.")

        if max_doses_24h is None or str(max_doses_24h).strip() == "":
            max_24h = int(preset["max_doses_24h"])
        else:
            max_24h = int(max_doses_24h)
        if max_24h < 0 or max_24h > 24:
            raise ValueError("Max doses in 24h must be between 0 and 24.")

        try:
            given_utc = _normalize_utc_iso(given_at)
        except ValueError:
            raise ValueError("Invalid date/time for dose.")

        now = utc_now_iso()
        cur = self._conn.execute(
            """
            INSERT INTO med_logs (
                kid_id, med_key, med_name, dose, given_at, min_interval_hours,
                max_doses_24h, given_by, notes, notify_when_safe, reminded_next_safe, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
            """,
            (
                int(kid_id),
                key,
                clean_name,
                (dose or "").strip(),
                given_utc,
                interval,
                max_24h,
                int(given_by) if given_by is not None else None,
                (notes or "").strip(),
                1 if notify_when_safe else 0,
                now,
            ),
        )
        self._conn.commit()
        row = self._conn.execute(
            """
            SELECT ml.*, k.name AS kid_name, m.name AS given_by_name
            FROM med_logs ml
            JOIN kids k ON k.id = ml.kid_id
            LEFT JOIN members m ON m.id = ml.given_by
            WHERE ml.id = ?
            """,
            (int(cur.lastrowid),),
        ).fetchone()
        assert row is not None
        return self._row_to_med_log(row)

    def delete_med_log(self, log_id: int) -> bool:
        cur = self._conn.execute("DELETE FROM med_logs WHERE id = ?", (log_id,))
        self._conn.commit()
        return cur.rowcount > 0

    def mark_med_reminded(self, log_id: int) -> None:
        self._conn.execute(
            "UPDATE med_logs SET reminded_next_safe = 1 WHERE id = ?", (log_id,)
        )
        self._conn.commit()

    def log_temp(
        self,
        *,
        kid_id: int,
        temp_c: float,
        measured_at: str | None = None,
        logged_by: int | None = None,
        notes: str = "",
    ) -> dict[str, Any]:
        if not self.get_kid(int(kid_id)):
            raise ValueError("Child not found.")
        try:
            value = round(float(temp_c), 1)
        except (TypeError, ValueError):
            raise ValueError("Enter a valid temperature in °C.")
        if value < 34.0 or value > 43.0:
            raise ValueError("Temperature must be between 34.0°C and 43.0°C.")
        try:
            measured_utc = _normalize_utc_iso(measured_at)
        except ValueError:
            raise ValueError("Invalid date/time for temperature.")

        now = utc_now_iso()
        cur = self._conn.execute(
            """
            INSERT INTO temp_logs (kid_id, temp_c, measured_at, logged_by, notes, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                int(kid_id),
                value,
                measured_utc,
                int(logged_by) if logged_by is not None else None,
                (notes or "").strip(),
                now,
            ),
        )
        self._conn.commit()
        row = self._conn.execute(
            """
            SELECT tl.*, k.name AS kid_name, m.name AS logged_by_name
            FROM temp_logs tl
            JOIN kids k ON k.id = tl.kid_id
            LEFT JOIN members m ON m.id = tl.logged_by
            WHERE tl.id = ?
            """,
            (int(cur.lastrowid),),
        ).fetchone()
        assert row is not None
        return self._row_to_temp_log(row)

    def delete_temp_log(self, log_id: int) -> bool:
        cur = self._conn.execute("DELETE FROM temp_logs WHERE id = ?", (log_id,))
        self._conn.commit()
        return cur.rowcount > 0

    def get_meds_state(self, now_utc: datetime | None = None) -> dict[str, Any]:
        if now_utc is None:
            ref_utc = datetime.now(timezone.utc)
        elif now_utc.tzinfo is None:
            ref_utc = now_utc.replace(tzinfo=timezone.utc)
        else:
            ref_utc = now_utc.astimezone(timezone.utc)

        window_start = ref_utc - timedelta(hours=24)
        window_end = ref_utc + timedelta(minutes=5)

        kids = self.list_kids()
        med_rows = self._conn.execute(
            """
            SELECT ml.*, k.name AS kid_name, m.name AS given_by_name
            FROM med_logs ml
            JOIN kids k ON k.id = ml.kid_id
            LEFT JOIN members m ON m.id = ml.given_by
            ORDER BY ml.given_at DESC, ml.id DESC
            """
        ).fetchall()
        temp_rows = self._conn.execute(
            """
            SELECT tl.*, k.name AS kid_name, m.name AS logged_by_name
            FROM temp_logs tl
            JOIN kids k ON k.id = tl.kid_id
            LEFT JOIN members m ON m.id = tl.logged_by
            ORDER BY tl.measured_at DESC, tl.id DESC
            """
        ).fetchall()

        meds_by_kid: dict[int, list[dict[str, Any]]] = {}
        for r in med_rows:
            entry = self._row_to_med_log(r)
            meds_by_kid.setdefault(entry["kid_id"], []).append(entry)

        temps_by_kid: dict[int, list[dict[str, Any]]] = {}
        for r in temp_rows:
            entry = self._row_to_temp_log(r)
            temps_by_kid.setdefault(entry["kid_id"], []).append(entry)

        active_cooldown_count = 0
        kid_states: list[dict[str, Any]] = []

        for kid in kids:
            kid_meds = meds_by_kid.get(kid["id"], [])
            kid_temps = temps_by_kid.get(kid["id"], [])

            # Group rolling 24h doses by (med_key, med_name_lower for custom)
            groups: dict[str, list[tuple[datetime, dict[str, Any]]]] = {
                "calpol": [],
                "nurofen": [],
            }
            group_meta: dict[str, dict[str, Any]] = {
                "calpol": dict(MED_PRESETS["calpol"]),
                "nurofen": dict(MED_PRESETS["nurofen"]),
            }

            for log in kid_meds:
                try:
                    given_dt = _parse_utc_iso(log["given_at"])
                except ValueError:
                    continue
                if window_start < given_dt <= window_end:
                    if log["med_key"] in ("calpol", "nurofen"):
                        gkey = log["med_key"]
                    else:
                        gkey = f"custom:{log['med_name'].strip().lower()}"
                        if gkey not in groups:
                            groups[gkey] = []
                            group_meta[gkey] = {
                                "key": "custom",
                                "name": log["med_name"],
                                "short_name": log["med_name"],
                                "min_interval_hours": log["min_interval_hours"],
                                "max_doses_24h": log["max_doses_24h"],
                                "default_dose": log["dose"],
                            }
                    groups[gkey].append((given_dt, log))

            statuses: list[dict[str, Any]] = []
            for gkey, items in groups.items():
                meta = group_meta[gkey]
                items.sort(key=lambda pair: (pair[0], pair[1]["id"]), reverse=True)
                doses_24h = len(items)
                if doses_24h > 0:
                    last_dt, last_dose = items[0]
                    oldest_dt, _ = items[-1]
                    max_24h = int(last_dose["max_doses_24h"])
                    interval_hours = float(last_dose["min_interval_hours"])
                    interval_safe_at = last_dt + timedelta(hours=interval_hours)
                    cap_reached = max_24h > 0 and doses_24h >= max_24h
                    cap_safe_at = oldest_dt + timedelta(hours=24) if cap_reached else None
                    next_safe_dt = (
                        max(interval_safe_at, cap_safe_at) if cap_safe_at else interval_safe_at
                    )
                    is_safe_now = (next_safe_dt <= ref_utc) and not cap_reached
                    minutes_until_safe = (
                        0
                        if is_safe_now
                        else max(1, math.ceil((next_safe_dt - ref_utc).total_seconds() / 60))
                    )
                    next_safe_iso = next_safe_dt.replace(microsecond=0).isoformat()
                else:
                    last_dose = None
                    max_24h = int(meta["max_doses_24h"])
                    interval_hours = float(meta["min_interval_hours"])
                    cap_reached = False
                    is_safe_now = True
                    minutes_until_safe = 0
                    next_safe_iso = None

                if last_dose is not None and not is_safe_now:
                    active_cooldown_count += 1

                statuses.append(
                    {
                        "med_key": meta["key"],
                        "med_name": last_dose["med_name"] if last_dose else meta["name"],
                        "short_name": (
                            meta["short_name"]
                            if meta["key"] in ("calpol", "nurofen")
                            else (last_dose["med_name"] if last_dose else meta["name"])
                        ),
                        "min_interval_hours": interval_hours,
                        "max_doses_24h": max_24h,
                        "doses_24h": doses_24h,
                        "last_dose": last_dose,
                        "next_safe_at": next_safe_iso,
                        "is_safe_now": is_safe_now,
                        "cap_reached": cap_reached,
                        "minutes_until_safe": minutes_until_safe,
                    }
                )

            kid_states.append(
                {
                    **kid,
                    "statuses": statuses,
                    "latest_temp": kid_temps[0] if kid_temps else None,
                    "recent_meds": kid_meds[:12],
                    "recent_temps": kid_temps[:12],
                }
            )

        return {
            "presets": list(MED_PRESETS.values()),
            "kids": kid_states,
            "active_cooldown_count": active_cooldown_count,
        }

    def list_due_med_reminders(self, now_utc: datetime | None = None) -> list[dict[str, Any]]:
        if now_utc is None:
            ref_utc = datetime.now(timezone.utc)
        elif now_utc.tzinfo is None:
            ref_utc = now_utc.replace(tzinfo=timezone.utc)
        else:
            ref_utc = now_utc.astimezone(timezone.utc)

        state = self.get_meds_state(ref_utc)
        due: list[dict[str, Any]] = []
        for kid in state["kids"]:
            for status in kid["statuses"]:
                last_dose = status["last_dose"]
                if not last_dose:
                    continue
                if not last_dose["notify_when_safe"] or last_dose["reminded_next_safe"]:
                    continue
                if not status["is_safe_now"] or not status["next_safe_at"]:
                    continue
                next_safe_dt = _parse_utc_iso(status["next_safe_at"])
                if ref_utc - next_safe_dt <= timedelta(hours=12):
                    due.append(
                        {
                            "log_id": int(last_dose["id"]),
                            "kid": kid,
                            "status": status,
                            "last_dose": last_dose,
                        }
                    )
        return due

    # ------------------------------------------------------------------
    # Dev seed data
    # ------------------------------------------------------------------
    def seed_dev_data_if_empty(self, now_local: datetime | None = None) -> bool:
        if self.list_members():
            return False

        ref = now_local or datetime.now()
        today = ref.date()
        today_17 = f"{today.isoformat()}T17:30"
        tomorrow_09 = f"{(today + timedelta(days=1)).isoformat()}T09:00"
        yesterday_iso = (ref - timedelta(days=1)).astimezone(timezone.utc).replace(microsecond=0).isoformat()

        alex = self.create_member(
            "Alex",
            ha_user_name="alex",
            notify_service="mobile_app_alex_phone",
            color="#4F46E5",
        )
        sam = self.create_member(
            "Sam",
            ha_user_name="sam",
            notify_service="mobile_app_sam_phone",
            color="#0D9488",
        )

        pending_task = self.create_task(
            title="Book pediatrician check-up",
            notes="Ask about the morning slot next week if available.",
            location="Oak Street Clinic",
            created_by=sam["id"],
            assigned_to=alex["id"],
            due_at=tomorrow_09,
            all_day=False,
            status="pending",
        )
        self.create_task(
            title="Pick up birthday gift & wrapping paper",
            notes="Something LEGO-themed for Saturday's party.",
            created_by=alex["id"],
            assigned_to=sam["id"],
            due_at=today_17,
            all_day=False,
            status="accepted",
        )
        self.create_task(
            title="Sign nursery trip permission form",
            notes="Put it in the front pocket of the backpack.",
            created_by=sam["id"],
            assigned_to=alex["id"],
            due_at=(today - timedelta(days=1)).isoformat(),
            all_day=True,
            status="done",
            completed_at=yesterday_iso,
        )

        self.log_notification(
            member_id=alex["id"],
            task_id=pending_task["id"],
            kind="handoff",
            title="Sam handed off a task",
            message=f"{pending_task['title']} — due tomorrow at 09:00",
            actions=[
                {"action": f"SORTED_ACCEPT_{pending_task['id']}", "title": "Accept"},
                {"action": f"SORTED_DONE_{pending_task['id']}", "title": "Done"},
                {"action": f"SORTED_DECLINE_{pending_task['id']}", "title": "Can't do it"},
            ],
        )
        return True
