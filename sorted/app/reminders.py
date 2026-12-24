"""Smart reminder and morning digest scheduler for Sorted."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .db import Database
from .ha_client import HAClient

logger = logging.getLogger("sorted.reminders")

EVENING_REMINDER_HOUR = 20  # 20:00 local time


def resolve_timezone(tz_name: str | None) -> ZoneInfo | None:
    if not tz_name:
        return None
    try:
        return ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        logger.warning("Unknown timezone '%s'; falling back to system local time.", tz_name)
        return None


def _parse_local_due(due_at: str | None, all_day: bool, tz: ZoneInfo | None) -> datetime | None:
    if not due_at:
        return None
    clean = due_at.strip()
    try:
        if all_day or len(clean) == 10:
            d = datetime.strptime(clean[:10], "%Y-%m-%d")
            return d.replace(tzinfo=tz) if tz else d.astimezone()
        if "T" in clean:
            dt = datetime.strptime(clean[:16], "%Y-%m-%dT%H:%M")
            return dt.replace(tzinfo=tz) if tz else dt.astimezone()
    except ValueError:
        return None
    return None


def _parse_hhmm(value: str | None) -> tuple[int, int]:
    try:
        parts = (value or "07:30").strip().split(":", 1)
        hh, mm = int(parts[0]), int(parts[1])
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            return hh, mm
    except (ValueError, IndexError):
        pass
    return 7, 30


async def check_and_send_reminders(
    db: Database,
    ha_client: HAClient,
    now_local: datetime,
) -> dict[str, int]:
    """Run one pass of morning digests, evening-before, and 1-hour-before reminders."""
    tz = now_local.tzinfo
    today = now_local.date()
    today_str = today.isoformat()
    tomorrow = today + timedelta(days=1)

    members = db.list_members()
    member_map = {m["id"]: m for m in members}
    tasks = db.list_tasks()
    active_tasks = [t for t in tasks if t["status"] != "done"]

    sent_counts = {"digest": 0, "evening": 0, "hour": 0}

    # 1. Morning digest per member
    for member in members:
        digest_h, digest_m = _parse_hhmm(member.get("morning_digest_time"))
        if (now_local.hour, now_local.minute) < (digest_h, digest_m):
            continue
        if member.get("last_digest_date") == today_str:
            continue

        due_today_or_overdue: list[dict] = []
        for task in active_tasks:
            if task["assigned_to"] != member["id"]:
                continue
            due_dt = _parse_local_due(task.get("due_at"), bool(task.get("all_day")), tz if isinstance(tz, ZoneInfo) else None)
            if due_dt is None:
                continue
            if due_dt.date() <= today:
                due_today_or_overdue.append(task)

        # Always mark digest date so we don't repeatedly re-check if they get a task later
        db.update_member(member["id"], {"last_digest_date": today_str})
        if due_today_or_overdue:
            count = len(due_today_or_overdue)
            preview = ", ".join(t["title"] for t in due_today_or_overdue[:3])
            if count > 3:
                preview += f" (+{count - 3} more)"
            label = "task" if count == 1 else "tasks"
            await ha_client.send_reminder(
                db,
                member,
                f"Good morning, {member['name']} — {count} {label} today",
                preview,
                kind="morning_digest",
            )
            sent_counts["digest"] += 1

    # 2. Evening-before reminders (at >= 20:00 local time for tasks due tomorrow)
    for task in active_tasks:
        if task.get("reminded_evening"):
            continue
        assignee = member_map.get(task["assigned_to"])
        if not assignee or not assignee.get("remind_evening_before"):
            continue
        due_dt = _parse_local_due(task.get("due_at"), bool(task.get("all_day")), tz if isinstance(tz, ZoneInfo) else None)
        if due_dt is None or due_dt.date() != tomorrow:
            continue
        if now_local.hour < EVENING_REMINDER_HOUR:
            continue

        time_label = "all day" if task.get("all_day") else f"at {due_dt.strftime('%H:%M')}"
        await ha_client.send_reminder(
            db,
            assignee,
            "Heads-up for tomorrow",
            f"{task['title']} ({time_label})",
            kind="evening_reminder",
            task_id=task["id"],
            include_accept=(task["status"] == "pending"),
        )
        db.mark_task_reminded(task["id"], "reminded_evening")
        sent_counts["evening"] += 1

    # 3. 1-hour-before reminders for timed tasks
    for task in active_tasks:
        if task.get("reminded_hour") or task.get("all_day"):
            continue
        assignee = member_map.get(task["assigned_to"])
        if not assignee or not assignee.get("remind_hour_before"):
            continue
        due_dt = _parse_local_due(task.get("due_at"), False, tz if isinstance(tz, ZoneInfo) else None)
        if due_dt is None:
            continue
        seconds_until = (due_dt - now_local).total_seconds()
        if 0 <= seconds_until <= 3600:
            mins = max(1, int(round(seconds_until / 60)))
            await ha_client.send_reminder(
                db,
                assignee,
                f"Coming up in {mins} min",
                f"{task['title']} ({due_dt.strftime('%H:%M')})",
                kind="hour_reminder",
                task_id=task["id"],
                include_accept=(task["status"] == "pending"),
            )
            db.mark_task_reminded(task["id"], "reminded_hour")
            sent_counts["hour"] += 1

    return sent_counts


async def check_and_send_med_reminders(
    db: Database,
    ha_client: HAClient,
    now_local: datetime,
) -> int:
    """Send push alerts when a child's next safe medicine dose window opens."""
    due_items = db.list_due_med_reminders(now_local.astimezone(timezone.utc))
    if not due_items:
        return 0
    members = db.list_members()
    sent = 0
    for item in due_items:
        kid = item["kid"]
        status = item["status"]
        title = f"{kid['name']}: Next {status['short_name']} dose is now safe"
        dose_note = status["last_dose"].get("dose") or ""
        message = (
            f"Minimum interval passed ({status['doses_24h']}/{status['max_doses_24h']} in 24h)."
            if status["max_doses_24h"] > 0
            else "Minimum interval has passed."
        )
        if dose_note:
            message = f"Last dose was {dose_note}. {message}"
        for member in members:
            await ha_client.send_reminder(
                db,
                member,
                title,
                message,
                kind="med_safe",
                task_id=None,
            )
        db.mark_med_reminded(item["log_id"])
        sent += 1
    return sent


async def run_reminder_loop(
    db: Database,
    ha_client: HAClient,
    get_now_local: Callable[[], datetime],
    stop_event: asyncio.Event,
    on_change: Callable[[], None] | None = None,
) -> None:
    """Background loop checking reminders every 60 seconds."""
    while not stop_event.is_set():
        try:
            now_local = get_now_local()
            counts = await check_and_send_reminders(db, ha_client, now_local)
            med_sent = await check_and_send_med_reminders(db, ha_client, now_local)
            if on_change is not None and (any(counts.values()) or med_sent > 0):
                on_change()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Reminder scheduler error: %s", exc)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=60)
        except asyncio.TimeoutError:
            pass
