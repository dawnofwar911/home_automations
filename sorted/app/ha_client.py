"""Home Assistant Supervisor API client & actionable notification listener."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime, timezone
from typing import Any, Callable

import aiohttp

from .config import AppConfig
from .db import Database
from .llm import _fallback_parse, parse_capture

logger = logging.getLogger("sorted.ha")

SUPERVISOR_API_BASE = "http://supervisor/core/api"
SUPERVISOR_ADDON_INFO_URL = "http://supervisor/addons/self/info"
SUPERVISOR_WS_URL = "ws://supervisor/core/websocket"
ACTION_RE = re.compile(r"^SORTED_(ACCEPT|DONE|DECLINE|RESCHEDULE|APPROVE_RESCHEDULE)_(\d+)$")


def _format_due_brief(due_at: str | None, all_day: bool) -> str:
    if not due_at:
        return ""
    if all_day or len(due_at) == 10:
        return f"Due {due_at[:10]}"
    if "T" in due_at:
        date_part, time_part = due_at.split("T", 1)
        return f"Due {date_part} at {time_part[:5]}"
    return f"Due {due_at}"


class HAClient:
    """Talks to Home Assistant Core via Supervisor proxy (or simulates in dev mode)."""

    def __init__(self, config: AppConfig, session: aiohttp.ClientSession | None = None) -> None:
        self.config = config
        self._session = session
        self.panel_path: str = ""
        self._on_change: Callable[[], None] | None = None

    def set_session(self, session: aiohttp.ClientSession) -> None:
        self._session = session

    def set_on_change(self, callback: Callable[[], None] | None) -> None:
        self._on_change = callback

    def _notify_change(self) -> None:
        if self._on_change is not None:
            try:
                self._on_change()
            except Exception:
                logger.exception("on_change callback failed")

    async def resolve_panel_path(self) -> str:
        """Discover this add-on's Ingress sidebar path (e.g. /abc12345_sorted) from Supervisor."""
        if not self.is_ha_mode or not self._session:
            return self.panel_path
        try:
            async with self._session.get(
                SUPERVISOR_ADDON_INFO_URL,
                headers=self._headers(),
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    slug = str((data.get("data") or {}).get("slug") or "").strip()
                    if slug:
                        self.panel_path = f"/{slug}"
                        logger.info("Resolved Sorted panel path for notifications: %s", self.panel_path)
                else:
                    logger.warning("Failed to fetch add-on self info: HTTP %s", resp.status)
        except Exception as exc:
            logger.warning("Could not resolve add-on panel path: %s", exc)
        return self.panel_path

    @property
    def is_ha_mode(self) -> bool:
        return self.config.is_ha_mode

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.config.supervisor_token}",
            "Content-Type": "application/json",
        }

    async def get_ha_timezone(self) -> str | None:
        if not self.is_ha_mode or not self._session:
            return None
        try:
            async with self._session.get(
                f"{SUPERVISOR_API_BASE}/config",
                headers=self._headers(),
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    tz = str(data.get("time_zone") or "").strip()
                    return tz or None
                logger.warning("Failed to fetch HA config: HTTP %s", resp.status)
        except Exception as exc:
            logger.warning("Could not fetch HA timezone: %s", exc)
        return None

    async def discover_entities(self) -> dict[str, Any]:
        """Discover person.* entities and notify.mobile_app_* services from HA."""
        if not self.is_ha_mode or not self._session:
            return {
                "persons": [
                    {"entity_id": "person.alex", "name": "Alex", "user_id": ""},
                    {"entity_id": "person.sam", "name": "Sam", "user_id": ""},
                ],
                "notify_services": [
                    "mobile_app_alex_phone",
                    "mobile_app_sam_phone",
                ],
            }

        persons: list[dict[str, str]] = []
        notify_services: list[str] = []

        try:
            async with self._session.get(
                f"{SUPERVISOR_API_BASE}/states",
                headers=self._headers(),
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                if resp.status == 200:
                    states = await resp.json()
                    for state in states:
                        entity_id = str(state.get("entity_id") or "")
                        if entity_id.startswith("person."):
                            attrs = state.get("attributes") or {}
                            persons.append(
                                {
                                    "entity_id": entity_id,
                                    "name": str(attrs.get("friendly_name") or entity_id.split(".", 1)[1]),
                                    "user_id": str(attrs.get("user_id") or ""),
                                }
                            )
        except Exception as exc:
            logger.warning("Failed to discover HA person entities: %s", exc)

        try:
            async with self._session.get(
                f"{SUPERVISOR_API_BASE}/services",
                headers=self._headers(),
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                if resp.status == 200:
                    domains = await resp.json()
                    for item in domains:
                        if item.get("domain") == "notify":
                            services = item.get("services") or {}
                            for service_name in sorted(services.keys()):
                                if service_name.startswith("mobile_app_"):
                                    notify_services.append(service_name)
        except Exception as exc:
            logger.warning("Failed to discover HA notify services: %s", exc)

        return {"persons": persons, "notify_services": notify_services}

    async def auto_sync_members_if_empty(self, db: Database) -> int:
        """Seed members from HA person.* entities on first startup in HA mode."""
        if not self.is_ha_mode or db.list_members():
            return 0
        discovered = await self.discover_entities()
        persons = discovered.get("persons") or []
        notify_services = discovered.get("notify_services") or []
        created = 0
        for person in persons:
            name = str(person.get("name") or "").strip()
            if not name:
                continue
            first_token = name.split()[0].lower()
            matched_service = next(
                (svc for svc in notify_services if first_token in svc.lower()),
                "",
            )
            db.create_member(
                name=name,
                ha_user_name=first_token,
                notify_service=matched_service,
            )
            created += 1
        if created:
            logger.info("Auto-imported %s member(s) from Home Assistant.", created)
        return created

    def _build_task_actions(
        self,
        task_id: int,
        *,
        include_accept: bool = True,
    ) -> list[dict[str, str]]:
        reschedule_action = {
            "action": f"SORTED_RESCHEDULE_{task_id}",
            "title": "Reschedule",
            "behavior": "textInput",
            "textInputButtonTitle": "Suggest",
            "textInputPlaceholder": "e.g. tomorrow 6pm or in 1 hour",
        }
        if include_accept:
            return [
                {"action": f"SORTED_ACCEPT_{task_id}", "title": "Accept"},
                reschedule_action,
                {"action": f"SORTED_DECLINE_{task_id}", "title": "Can't do it"},
            ]
        return [
            {"action": f"SORTED_DONE_{task_id}", "title": "Done"},
            reschedule_action,
            {"action": f"SORTED_DECLINE_{task_id}", "title": "Can't do it"},
        ]

    async def _send_raw_notification(
        self,
        *,
        db: Database,
        member: dict[str, Any],
        kind: str,
        title: str,
        message: str,
        actions: list[dict[str, str]] | None = None,
        tag: str | None = None,
        task_id: int | None = None,
    ) -> dict[str, Any]:
        log_entry = db.log_notification(
            member_id=member["id"],
            task_id=task_id,
            kind=kind,
            title=title,
            message=message,
            actions=actions,
        )

        service_name = str(member.get("notify_service") or "").strip()
        if service_name.startswith("notify."):
            service_name = service_name.split(".", 1)[1]

        action_titles = [a.get("title", "") for a in (actions or [])]
        if not self.is_ha_mode or not self._session:
            return log_entry
        if not service_name:
            logger.info(
                "[Notify -> %s (no notify_service)] %s: '%s' — '%s'",
                member["name"],
                kind,
                title,
                message,
            )
            return log_entry

        logger.info(
            "[Notify -> %s via notify.%s] %s: '%s' — '%s'%s",
            member["name"],
            service_name,
            kind,
            title,
            message,
            f" (actions={action_titles})" if action_titles else "",
        )

        payload: dict[str, Any] = {
            "title": title,
            "message": message,
        }
        data_block: dict[str, Any] = {"group": "sorted"}
        if self.panel_path:
            data_block["clickAction"] = self.panel_path
            data_block["url"] = self.panel_path
        if actions:
            data_block["actions"] = actions
        if tag:
            data_block["tag"] = tag
        payload["data"] = data_block

        url = f"{SUPERVISOR_API_BASE}/services/notify/{service_name}"
        try:
            async with self._session.post(
                url,
                headers=self._headers(),
                json=payload,
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                if resp.status not in (200, 201):
                    body = await resp.text()
                    logger.warning(
                        "HA notify.%s returned HTTP %s: %s",
                        service_name,
                        resp.status,
                        body[:200],
                    )
        except Exception as exc:
            logger.warning("Failed sending HA notify.%s: %s", service_name, exc)

        return log_entry

    async def clear_task_notification(self, member: dict[str, Any] | None, task_id: int) -> None:
        """Dismiss the active lock-screen notification for a task on HA mobile app."""
        if not member or not self.is_ha_mode or not self._session:
            return
        service_name = str(member.get("notify_service") or "").strip()
        if service_name.startswith("notify."):
            service_name = service_name.split(".", 1)[1]
        if not service_name:
            return
        payload = {
            "message": "clear_notification",
            "data": {"tag": f"sorted-task-{task_id}"},
        }
        try:
            async with self._session.post(
                f"{SUPERVISOR_API_BASE}/services/notify/{service_name}",
                headers=self._headers(),
                json=payload,
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                if resp.status not in (200, 201):
                    logger.warning("clear_notification failed on notify.%s: HTTP %s", service_name, resp.status)
        except Exception as exc:
            logger.warning("Failed clearing notification on notify.%s: %s", service_name, exc)

    async def send_task_handoff(
        self,
        db: Database,
        task: dict[str, Any],
        assignee: dict[str, Any],
        creator: dict[str, Any],
    ) -> dict[str, Any]:
        due_text = _format_due_brief(task.get("due_at"), bool(task.get("all_day")))
        message = task["title"] if not due_text else f"{task['title']} — {due_text}"
        return await self._send_raw_notification(
            db=db,
            member=assignee,
            task_id=task["id"],
            kind="handoff",
            title=f"{creator['name']} handed off a task",
            message=message,
            actions=self._build_task_actions(task["id"]),
            tag=f"sorted-task-{task['id']}",
        )

    async def send_task_updated(
        self,
        db: Database,
        task: dict[str, Any],
        recipient: dict[str, Any],
        actor: dict[str, Any],
        changed_fields: list[str],
    ) -> dict[str, Any] | None:
        if recipient["id"] == actor["id"] or not changed_fields:
            return None
        changes_text = ", ".join(changed_fields)
        return await self._send_raw_notification(
            db=db,
            member=recipient,
            task_id=task["id"],
            kind="task_updated",
            title="Task updated",
            message=f"{actor['name']} updated '{task['title']}' ({changes_text})",
            actions=[],
            tag=f"sorted-task-{task['id']}-update",
        )

    async def send_status_update(
        self,
        db: Database,
        task: dict[str, Any],
        recipient: dict[str, Any],
        actor: dict[str, Any],
        verb: str,
        note: str = "",
        actions: list[dict[str, str]] | None = None,
    ) -> dict[str, Any] | None:
        if not self.config.notify_on_status_change and not actions:
            return None
        if recipient["id"] == actor["id"]:
            return None
        msg = f"{actor['name']} {verb}: {task['title']}"
        if note:
            msg = f"{msg} ({note})"
        return await self._send_raw_notification(
            db=db,
            member=recipient,
            task_id=task["id"],
            kind="status_update",
            title="Sorted update",
            message=msg,
            actions=actions or [],
            tag=f"sorted-task-{task['id']}-update" if not actions else f"sorted-task-{task['id']}",
        )

    async def send_med_logged(
        self,
        db: Database,
        kid: dict[str, Any],
        med_log: dict[str, Any],
        actor: dict[str, Any],
        recipients: list[dict[str, Any]],
        given_local_hhmm: str,
        next_safe_local_hhmm: str,
    ) -> list[dict[str, Any]]:
        sent: list[dict[str, Any]] = []
        dose_text = med_log.get("dose") or "a dose"
        for recipient in recipients:
            if recipient["id"] == actor["id"]:
                continue
            entry = await self._send_raw_notification(
                db=db,
                member=recipient,
                kind="med_logged",
                title=f"{kid['name']}: {med_log['med_name']} logged",
                message=(
                    f"{actor['name']} gave {dose_text} at {given_local_hhmm}. "
                    f"Next safe: {next_safe_local_hhmm}."
                ),
                actions=[],
                tag=f"sorted-med-{kid['id']}-{med_log['med_key']}",
            )
            sent.append(entry)
        return sent

    async def send_fever_alert(
        self,
        db: Database,
        kid: dict[str, Any],
        temp_log: dict[str, Any],
        actor: dict[str, Any],
        recipients: list[dict[str, Any]],
        measured_local_hhmm: str,
    ) -> list[dict[str, Any]]:
        if float(temp_log["temp_c"]) < 38.0:
            return []
        sent: list[dict[str, Any]] = []
        notes = str(temp_log.get("notes") or "").strip()
        msg = f"{actor['name']} logged {float(temp_log['temp_c']):.1f}°C at {measured_local_hhmm}"
        if notes:
            msg = f"{msg} ({notes})"
        for recipient in recipients:
            if recipient["id"] == actor["id"]:
                continue
            entry = await self._send_raw_notification(
                db=db,
                member=recipient,
                kind="temp_alert",
                title=f"{kid['name']}: Fever {float(temp_log['temp_c']):.1f}°C",
                message=msg,
                actions=[],
                tag=f"sorted-temp-{kid['id']}",
            )
            sent.append(entry)
        return sent

    async def send_reminder(
        self,
        db: Database,
        member: dict[str, Any],
        title: str,
        message: str,
        *,
        kind: str = "reminder",
        task_id: int | None = None,
        include_accept: bool = True,
    ) -> dict[str, Any]:
        actions = (
            self._build_task_actions(task_id, include_accept=include_accept)
            if task_id is not None
            else []
        )
        tag = f"sorted-task-{task_id}" if task_id is not None else f"sorted-{kind}-{member['id']}"
        return await self._send_raw_notification(
            db=db,
            member=member,
            task_id=task_id,
            kind=kind,
            title=title,
            message=message,
            actions=actions,
            tag=tag,
        )

    async def handle_notification_action(
        self,
        action_str: str,
        db: Database,
        *,
        reply_text: str = "",
        proposed_due_at: str = "",
        note: str = "",
        now_local: datetime | None = None,
    ) -> dict[str, Any] | None:
        """Handle SORTED_(ACCEPT|DONE|DECLINE|RESCHEDULE|APPROVE_RESCHEDULE)_<task_id>."""
        match = ACTION_RE.match((action_str or "").strip())
        if not match:
            return None

        verb_key, task_id_str = match.groups()
        task_id = int(task_id_str)
        existing = db.get_task(task_id)
        if not existing:
            logger.warning("Notification action %s referenced missing task %s", action_str, task_id)
            return None

        clean_note = (note or "").strip()
        notify_actions: list[dict[str, str]] | None = None
        actor_member: dict[str, Any] | None = None
        recipient_member: dict[str, Any] | None = None

        if verb_key == "APPROVE_RESCHEDULE":
            proposer_id = existing.get("proposed_by")
            if existing["status"] != "reschedule_requested":
                return existing
            if proposer_id is not None:
                actor_id = (
                    existing["assigned_to"]
                    if int(proposer_id) == existing["created_by"]
                    else existing["created_by"]
                )
                recipient_id = int(proposer_id)
            else:
                actor_id = existing["created_by"]
                recipient_id = existing["assigned_to"]
            updated = db.apply_task_action(
                task_id,
                "accept_reschedule",
                actor_id=actor_id,
            )
            human_verb = "approved the new time for"
            actor_member = db.get_member(actor_id)
            recipient_member = db.get_member(recipient_id)
        elif verb_key == "RESCHEDULE":
            target_due = (proposed_due_at or "").strip()
            clean_reply = (reply_text or "").strip()
            if not target_due:
                if not clean_reply:
                    raise ValueError(
                        "Enter a new date/time (e.g. 'tomorrow 6pm' or 'in 1 hour')."
                    )
                ref_now = now_local or datetime.now().astimezone()
                if self._session is not None and self.config.gemini_api_key:
                    parsed = await parse_capture(
                        text=clean_reply,
                        audio_base64=None,
                        audio_mime=None,
                        members=db.list_members(),
                        now_local=ref_now,
                        config=self.config,
                        session=self._session,
                        current_member_name=existing["assigned_to_name"],
                    )
                else:
                    parsed = _fallback_parse(clean_reply, db.list_members(), ref_now)
                target_due = str(parsed.get("due_at") or "").strip()
                if not target_due:
                    raise ValueError(
                        "Could not understand the new date/time — try e.g. 'tomorrow 6pm' or 'in 1 hour'."
                    )
                if not clean_note:
                    clean_note = clean_reply

            updated = db.apply_task_action(
                task_id,
                "propose_reschedule",
                proposed_due_at=target_due,
                note=clean_note,
                actor_id=existing["assigned_to"],
            )
            if updated and updated["status"] == "reschedule_requested":
                human_verb = "suggested a new time for"
                notify_actions = [
                    {"action": f"SORTED_APPROVE_RESCHEDULE_{task_id}", "title": "Approve new time"}
                ]
            else:
                human_verb = "set a time for"
                notify_actions = None
                if updated and updated.get("due_at"):
                    due_summary = _format_due_brief(updated["due_at"], bool(updated.get("all_day")))
                    clean_note = f"{due_summary} — {clean_note}" if clean_note else due_summary
        else:
            action_map = {
                "ACCEPT": ("accept", "accepted"),
                "DONE": ("done", "completed"),
                "DECLINE": ("decline", "can't do"),
            }
            db_action, human_verb = action_map[verb_key]
            updated = db.apply_task_action(
                task_id,
                db_action,
                note=clean_note,
                actor_id=existing["assigned_to"],
            )

        if not updated:
            return None

        db.mark_task_notifications_handled(task_id)
        logger.info(
            "[HA Action] %s%s -> task #%s '%s' now %s (due=%s, proposed=%s)",
            action_str,
            f" (reply='{reply_text}')" if reply_text else "",
            updated["id"],
            updated["title"],
            updated["status"],
            updated.get("due_at") or "anytime",
            updated.get("proposed_due_at") or "-",
        )
        if actor_member is None:
            actor_member = db.get_member(updated["assigned_to"])
        if recipient_member is None:
            recipient_member = db.get_member(updated["created_by"])
        if actor_member:
            await self.clear_task_notification(actor_member, task_id)
        if recipient_member and actor_member:
            await self.send_status_update(
                db,
                updated,
                recipient_member,
                actor_member,
                human_verb,
                note=clean_note if verb_key == "RESCHEDULE" else "",
                actions=notify_actions,
            )
        self._notify_change()
        return updated

    async def handle_assist_capture(
        self,
        event_data: dict[str, Any],
        db: Database,
        *,
        now_local: datetime | None = None,
    ) -> dict[str, Any] | None:
        """Create and optionally hand off a task triggered by HA Assist `sorted_capture` event."""
        text = str(event_data.get("text") or "").strip()
        if not text:
            return None

        members = db.list_members()
        if not members:
            return None

        creator: dict[str, Any] | None = None
        raw_created_by = str(event_data.get("created_by") or "").strip()
        if raw_created_by:
            creator = db.find_member_by_ha_identity(raw_created_by)

        if not creator:
            raw_user_id = str(event_data.get("user_id") or "").strip()
            if raw_user_id and self.is_ha_mode:
                discovered = await self.discover_entities()
                for person in discovered.get("persons") or []:
                    if person.get("user_id") == raw_user_id:
                        creator = db.find_member_by_ha_identity(person.get("name"))
                        if creator:
                            break

        if not creator:
            creator = members[0]

        ref_now = now_local or datetime.now().astimezone()
        if self._session is not None and self.config.gemini_api_key:
            parsed = await parse_capture(
                text=text,
                audio_base64=None,
                audio_mime=None,
                members=members,
                now_local=ref_now,
                config=self.config,
                session=self._session,
                current_member_name=creator["name"],
            )
        else:
            parsed = _fallback_parse(text, members, ref_now, current_member=creator)

        raw_items = parsed.get("items")
        items_list = raw_items if isinstance(raw_items, list) and raw_items else [parsed]
        task_items = [it for it in items_list if str(it.get("entry_type") or "task") == "task"]
        if not task_items:
            task_items = [items_list[0]]

        created_tasks: list[dict[str, Any]] = []
        for item in task_items:
            assigned_to_id = int(item.get("assigned_to_id") or creator["id"])
            assignee = db.get_member(assigned_to_id) or creator
            task = db.create_task(
                title=str(item.get("title") or text),
                notes=str(item.get("notes") or ""),
                location=str(item.get("location") or ""),
                created_by=creator["id"],
                assigned_to=assignee["id"],
                due_at=item.get("due_at"),
                all_day=bool(item.get("all_day", False)),
                recurrence=str(item.get("recurrence") or ""),
            )
            created_tasks.append(task)
            if assignee["id"] != creator["id"]:
                await self.send_task_handoff(db, task, assignee, creator)
            logger.info(
                "[HA Assist] %s said '%s' -> task #%s '%s' -> %s",
                creator["name"],
                text,
                task["id"],
                task["title"],
                assignee["name"],
            )

        first_task = created_tasks[0]
        if len(created_tasks) == 1:
            if first_task["assigned_to"] != creator["id"]:
                confirm_msg = f"Handed off '{first_task['title']}' to {first_task['assigned_to_name']}"
            else:
                confirm_msg = f"Added to For Me: {first_task['title']}"
        else:
            titles = ", ".join(t["title"] for t in created_tasks[:3])
            if len(created_tasks) > 3:
                titles += f" (+{len(created_tasks) - 3} more)"
            confirm_msg = f"Added {len(created_tasks)} tasks to Sorted: {titles}"

        await self._send_raw_notification(
            db=db,
            member=creator,
            task_id=first_task["id"],
            kind="status_update",
            title="Sorted via Assist",
            message=confirm_msg,
            actions=[],
            tag=f"sorted-assist-{first_task['id']}",
        )
        self._notify_change()
        return first_task

    async def sync_ha_sensors(self, db: Database, now_local: datetime) -> None:
        """Publish lightweight Sorted summary sensors to Home Assistant Core for dashboards."""
        if not self.is_ha_mode or not self._session:
            return

        today_str = now_local.date().isoformat()
        now_hhmm = f"{today_str}T{now_local.strftime('%H:%M')}"
        tasks = db.list_tasks()
        open_tasks = [t for t in tasks if t["status"] != "done"]

        def _is_due_today_or_overdue(t: dict[str, Any]) -> bool:
            due = t.get("due_at") or ""
            return bool(due) and due[:10] <= today_str

        def _is_overdue(t: dict[str, Any]) -> bool:
            due = t.get("due_at") or ""
            if not due:
                return False
            if due[:10] < today_str:
                return True
            return due[:10] == today_str and not t.get("all_day") and "T" in due and due[:16] < now_hhmm

        def _compact(t: dict[str, Any]) -> dict[str, Any]:
            return {
                "title": t["title"],
                "assigned_to": t["assigned_to_name"],
                "due_at": t.get("due_at"),
                "status": t["status"],
                "recurrence": t.get("recurrence") or "",
            }

        due_today = [t for t in open_tasks if _is_due_today_or_overdue(t)]
        overdue = [t for t in open_tasks if _is_overdue(t)]
        pending = [t for t in open_tasks if t["status"] == "pending"]

        payloads: list[tuple[str, dict[str, Any]]] = [
            (
                "sensor.sorted_tasks_today",
                {
                    "state": len(due_today),
                    "attributes": {
                        "friendly_name": "Sorted Tasks Today",
                        "icon": "mdi:check-decagram-outline",
                        "unit_of_measurement": "tasks",
                        "total_open": len(open_tasks),
                        "overdue_count": len(overdue),
                        "pending_count": len(pending),
                        "tasks": [_compact(t) for t in due_today[:15]],
                    },
                },
            )
        ]

        for member in db.list_members():
            slug = re.sub(r"[^a-z0-9]+", "_", member["name"].lower()).strip("_") or f"member_{member['id']}"
            mine = [t for t in open_tasks if t["assigned_to"] == member["id"]]
            payloads.append(
                (
                    f"sensor.sorted_{slug}_tasks",
                    {
                        "state": len(mine),
                        "attributes": {
                            "friendly_name": f"Sorted {member['name']}",
                            "icon": "mdi:account-check-outline",
                            "unit_of_measurement": "tasks",
                            "pending_count": sum(1 for t in mine if t["status"] == "pending"),
                            "due_today_count": sum(1 for t in mine if _is_due_today_or_overdue(t)),
                            "tasks": [_compact(t) for t in mine[:15]],
                        },
                    },
                )
            )

        # Kids' Medicine & Fever Tracker sensor
        meds_state = db.get_meds_state(now_local.astimezone(timezone.utc))
        local_tz = now_local.tzinfo
        active_cooldowns: list[dict[str, Any]] = []
        latest_temps: list[dict[str, Any]] = []
        any_recent_dose = False

        for kid in meds_state["kids"]:
            if kid.get("latest_temp"):
                lt = kid["latest_temp"]
                latest_temps.append(
                    {
                        "kid": kid["name"],
                        "temp_c": lt["temp_c"],
                        "measured_at": lt["measured_at"],
                        "is_fever": lt["is_fever"],
                    }
                )
            for st in kid["statuses"]:
                if st["last_dose"] is not None:
                    any_recent_dose = True
                    if not st["is_safe_now"] and st["next_safe_at"]:
                        ns_utc = datetime.fromisoformat(st["next_safe_at"])
                        ns_local = ns_utc.astimezone(local_tz) if local_tz else ns_utc.astimezone()
                        active_cooldowns.append(
                            {
                                "kid": kid["name"],
                                "medicine": st["short_name"],
                                "dose": st["last_dose"]["dose"],
                                "given_at": st["last_dose"]["given_at"],
                                "next_safe_at": st["next_safe_at"],
                                "next_safe_local": ns_local.strftime("%H:%M"),
                                "doses_24h": st["doses_24h"],
                                "max_doses_24h": st["max_doses_24h"],
                                "cap_reached": st["cap_reached"],
                            }
                        )

        active_cooldowns.sort(key=lambda c: c["next_safe_at"])
        if active_cooldowns:
            soonest = active_cooldowns[0]
            med_sensor_state = soonest["next_safe_local"]
            summary = f"{soonest['kid']} {soonest['medicine']} safe at {soonest['next_safe_local']}"
        elif any_recent_dose:
            med_sensor_state = "Safe now"
            summary = "All recent medicines are safe for next dose"
        else:
            med_sensor_state = "No recent doses"
            summary = "No doses logged in the last 24h"

        payloads.append(
            (
                "sensor.sorted_next_med_dose",
                {
                    "state": med_sensor_state,
                    "attributes": {
                        "friendly_name": "Sorted Kids Meds",
                        "icon": "mdi:pill",
                        "active_cooldown_count": len(active_cooldowns),
                        "active_cooldowns": active_cooldowns,
                        "latest_temps": latest_temps,
                        "summary": summary,
                    },
                },
            )
        )

        for entity_id, body in payloads:
            try:
                async with self._session.post(
                    f"{SUPERVISOR_API_BASE}/states/{entity_id}",
                    headers=self._headers(),
                    json=body,
                    timeout=aiohttp.ClientTimeout(total=10),
                ) as resp:
                    if resp.status not in (200, 201):
                        logger.warning("Failed updating %s: HTTP %s", entity_id, resp.status)
            except Exception as exc:
                logger.warning("Could not sync HA sensor %s: %s", entity_id, exc)

    async def run_websocket_listener(
        self,
        db: Database,
        stop_event: asyncio.Event,
        get_now_local: Callable[[], datetime] | None = None,
    ) -> None:
        """Listen for notification actions and HA Assist `sorted_capture` events."""
        if not self.is_ha_mode or not self._session:
            return

        backoff = 2
        headers = {"Authorization": f"Bearer {self.config.supervisor_token}"}

        while not stop_event.is_set():
            try:
                logger.info("Connecting to Home Assistant WebSocket...")
                async with self._session.ws_connect(
                    SUPERVISOR_WS_URL,
                    headers=headers,
                    heartbeat=30,
                ) as ws:
                    backoff = 2
                    async for msg in ws:
                        if stop_event.is_set():
                            break
                        if msg.type != aiohttp.WSMsgType.TEXT:
                            continue
                        try:
                            data = json.loads(msg.data)
                        except json.JSONDecodeError:
                            continue

                        msg_type = data.get("type")
                        if msg_type == "auth_required":
                            await ws.send_json(
                                {"type": "auth", "access_token": self.config.supervisor_token}
                            )
                        elif msg_type == "auth_ok":
                            logger.info("Authenticated to HA WebSocket; subscribing to notification and Assist events.")
                            await ws.send_json(
                                {
                                    "id": 1,
                                    "type": "subscribe_events",
                                    "event_type": "mobile_app_notification_action",
                                }
                            )
                            await ws.send_json(
                                {
                                    "id": 2,
                                    "type": "subscribe_events",
                                    "event_type": "sorted_capture",
                                }
                            )
                        elif msg_type == "auth_invalid":
                            logger.error("HA WebSocket authentication failed: %s", data.get("message"))
                            return
                        elif msg_type == "result":
                            if not data.get("success"):
                                logger.warning(
                                    "HA WebSocket subscription %s failed: %s",
                                    data.get("id"),
                                    data.get("error"),
                                )
                        elif msg_type == "event":
                            event_obj = data.get("event") or {}
                            event_type = event_obj.get("event_type")
                            event_data = dict(event_obj.get("data") or {})
                            now_val = get_now_local() if get_now_local else None

                            if event_type == "sorted_capture":
                                if not event_data.get("user_id"):
                                    ctx_user = (event_obj.get("context") or {}).get("user_id")
                                    if ctx_user:
                                        event_data["user_id"] = ctx_user
                                logger.info("Received HA Assist sorted_capture event.")
                                try:
                                    await self.handle_assist_capture(
                                        event_data,
                                        db,
                                        now_local=now_val,
                                    )
                                except Exception as exc:
                                    logger.warning("Could not handle sorted_capture event: %s", exc)
                                continue

                            action_str = str(event_data.get("action") or "")
                            reply_text = str(event_data.get("reply_text") or event_data.get("text") or "")
                            if action_str.startswith("SORTED_"):
                                logger.info("Received HA notification action: %s", action_str)
                                try:
                                    await self.handle_notification_action(
                                        action_str,
                                        db,
                                        reply_text=reply_text,
                                        now_local=now_val,
                                    )
                                except ValueError as exc:
                                    logger.warning("Could not handle action %s: %s", action_str, exc)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("HA WebSocket disconnected (%s); retrying in %ss.", exc, backoff)

            try:
                await asyncio.wait_for(stop_event.wait(), timeout=backoff)
            except asyncio.TimeoutError:
                pass
            backoff = min(backoff * 2, 60)
