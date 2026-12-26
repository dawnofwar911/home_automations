"""aiohttp web server & REST API for Sorted (HA Ingress compatible)."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import aiohttp
from aiohttp import web

from .config import AppConfig, load_config, save_local_dotenv_values
from .db import Database
from .ha_client import ACTION_RE, HAClient, _format_due_brief
from .llm import parse_capture
from .reminders import resolve_timezone, run_reminder_loop

logger = logging.getLogger("sorted.server")
activity_logger = logging.getLogger("sorted.activity")
STATIC_DIR = Path(__file__).parent / "static"

DB_KEY = web.AppKey("db", Database)
CONFIG_KEY = web.AppKey("config", AppConfig)
HA_KEY = web.AppKey("ha_client", HAClient)
SESSION_KEY = web.AppKey("http_session", aiohttp.ClientSession)
TZ_KEY = web.AppKey("tz_name", str)
STOP_KEY = web.AppKey("stop_event", asyncio.Event)
TASKS_KEY = web.AppKey("bg_tasks", list)
SUBSCRIBERS_KEY = web.AppKey("sse_subscribers", set)


def broadcast_change(app: web.Application, reason: str = "update") -> None:
    """Push a lightweight refresh event to all connected SSE clients and sync HA sensors."""
    subscribers: set[asyncio.Queue[str | None]] = app.get(SUBSCRIBERS_KEY, set())
    if subscribers:
        payload = json.dumps({"type": "refresh", "reason": reason})
        for queue in list(subscribers):
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                queue.put_nowait(payload)
            except asyncio.QueueFull:
                pass

    cfg = app.get(CONFIG_KEY)
    ha = app.get(HA_KEY)
    db = app.get(DB_KEY)
    if (
        cfg is not None
        and cfg.is_ha_mode
        and ha is not None
        and db is not None
        and not reason.startswith("checklist_")
    ):
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(ha.sync_ha_sensors(db, _get_now_local(app)))
        except RuntimeError:
            pass


def _get_now_local(app: web.Application) -> datetime:
    tz_name = app.get(TZ_KEY, "")
    tz = resolve_timezone(tz_name)
    if tz is not None:
        return datetime.now(tz)
    return datetime.now().astimezone()


def _parse_local_or_iso_to_utc(raw: str | None, app: web.Application) -> str | None:
    if not raw or not str(raw).strip():
        return None
    clean = str(raw).strip().replace(" ", "T")
    if clean.endswith("Z"):
        clean = clean[:-1] + "+00:00"
    dt = datetime.fromisoformat(clean)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_get_now_local(app).tzinfo)
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def _format_utc_as_local_hhmm(utc_iso: str | None, app: web.Application) -> str:
    if not utc_iso:
        return "now"
    clean = utc_iso.strip()
    if clean.endswith("Z"):
        clean = clean[:-1] + "+00:00"
    dt = datetime.fromisoformat(clean)
    local_tz = _get_now_local(app).tzinfo
    return (dt.astimezone(local_tz) if local_tz else dt.astimezone()).strftime("%H:%M")


def _resolve_current_member(
    request: web.Request,
    db: Database,
    members: list[dict[str, Any]],
    *,
    allow_override: bool | None = None,
) -> dict[str, Any] | None:
    if not members:
        return None

    if allow_override is None:
        allow_override = not request.app[CONFIG_KEY].is_ha_mode

    # Explicit switcher header only in local dev mode (never in HA Ingress mode)
    if allow_override:
        override_id = request.headers.get("X-Sorted-Member-Id") or request.query.get("member_id")
        if override_id:
            try:
                found = db.get_member(int(override_id))
                if found:
                    return found
            except ValueError:
                pass

    # Home Assistant Ingress identity headers
    ha_user = request.headers.get("X-Remote-User-Name")
    ha_display = request.headers.get("X-Remote-User-Display-Name")
    ha_id = request.headers.get("X-Remote-User-Id")
    matched = db.find_member_by_ha_identity(ha_user, ha_display, ha_id)
    if matched:
        return matched

    return members[0]


def _actor_label(actor: dict[str, Any] | None, request: web.Request) -> str:
    if not actor:
        return "unknown"
    ha_user = request.headers.get("X-Remote-User-Name") or ""
    if ha_user and ha_user.lower() != actor["name"].lower():
        return f"{actor['name']} (ha:{ha_user})"
    return actor["name"]


async def _json_body(request: web.Request) -> dict[str, Any]:
    try:
        data = await request.json()
    except Exception:
        raise web.HTTPBadRequest(text="Invalid JSON body.")
    if not isinstance(data, dict):
        raise web.HTTPBadRequest(text="JSON body must be an object.")
    return data


# ------------------------------------------------------------------
# Static Routes
# ------------------------------------------------------------------
async def handle_index(_request: web.Request) -> web.FileResponse:
    return web.FileResponse(
        STATIC_DIR / "index.html",
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


# ------------------------------------------------------------------
# API Routes
# ------------------------------------------------------------------
async def handle_bootstrap(request: web.Request) -> web.Response:
    app = request.app
    db = app[DB_KEY]
    config = app[CONFIG_KEY]
    members = db.list_members()
    current = _resolve_current_member(request, db, members)
    tasks = db.list_tasks()
    notifications = db.list_notifications(limit=30)
    ha_user = request.headers.get("X-Remote-User-Name")
    ha_display = request.headers.get("X-Remote-User-Display-Name")
    ha_id = request.headers.get("X-Remote-User-Id")
    ingress_matched = bool(db.find_member_by_ha_identity(ha_user, ha_display, ha_id))
    return web.json_response(
        {
            "app_mode": "ha" if config.is_ha_mode else "dev",
            "current_member": current,
            "ingress_user": ha_user or ha_display or "",
            "ingress_matched": ingress_matched,
            "members": members,
            "tasks": tasks,
            "checklists": db.list_checklists(),
            "meds": db.get_meds_state(_get_now_local(app).astimezone(timezone.utc)),
            "notifications": notifications,
            "timezone": app.get(TZ_KEY, ""),
            "gemini_configured": bool(config.gemini_api_key),
            "gemini_model": config.gemini_model,
            "ha_discovery_available": config.is_ha_mode,
        }
    )


async def handle_list_tasks(request: web.Request) -> web.Response:
    db = request.app[DB_KEY]
    assigned_raw = request.query.get("assigned_to")
    created_raw = request.query.get("created_by")
    status = request.query.get("status") or None

    assigned_to = int(assigned_raw) if assigned_raw and assigned_raw.isdigit() else None
    created_by = int(created_raw) if created_raw and created_raw.isdigit() else None
    return web.json_response(
        {"tasks": db.list_tasks(assigned_to=assigned_to, created_by=created_by, status=status)}
    )


async def handle_create_task(request: web.Request) -> web.Response:
    db = request.app[DB_KEY]
    ha = request.app[HA_KEY]
    body = await _json_body(request)
    members = db.list_members()
    current = _resolve_current_member(request, db, members)
    if not current:
        return web.json_response({"error": "Add a household member first."}, status=400)

    created_by = int(body.get("created_by") or current["id"])
    assigned_to = int(body.get("assigned_to") or created_by)
    creator = db.get_member(created_by)
    assignee = db.get_member(assigned_to)
    if not creator or not assignee:
        return web.json_response({"error": "Invalid household member."}, status=400)

    try:
        task = db.create_task(
            title=str(body.get("title") or ""),
            notes=str(body.get("notes") or ""),
            location=str(body.get("location") or ""),
            created_by=created_by,
            assigned_to=assigned_to,
            due_at=body.get("due_at"),
            all_day=bool(body.get("all_day", False)),
            recurrence=str(body.get("recurrence") or ""),
        )
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)

    if assigned_to != created_by:
        await ha.send_task_handoff(db, task, assignee, creator)

    activity_logger.info(
        "[%s] created task #%s '%s' -> %s (due=%s)",
        _actor_label(creator, request),
        task["id"],
        task["title"],
        assignee["name"],
        task.get("due_at") or "anytime",
    )
    broadcast_change(request.app, "task_created")
    return web.json_response({"task": task}, status=201)


async def handle_update_task(request: web.Request) -> web.Response:
    db = request.app[DB_KEY]
    ha = request.app[HA_KEY]
    task_id = int(request.match_info["id"])
    body = await _json_body(request)
    members = db.list_members()
    current = _resolve_current_member(request, db, members)

    existing = db.get_task(task_id)
    if not existing:
        return web.json_response({"error": "Task not found."}, status=404)

    is_shared = existing["created_by"] != existing["assigned_to"]
    if current:
        is_participant = current["id"] in (existing["created_by"], existing["assigned_to"])
        claiming_declined = (
            existing["status"] == "declined"
            and body.get("assigned_to") is not None
            and int(body["assigned_to"]) == current["id"]
        )
        if not is_participant and not claiming_declined:
            return web.json_response(
                {"error": "Only a parent on this task can edit it."},
                status=403,
            )

    can_set_anytime_direct = bool(
        not existing["due_at"] and current and current["id"] == existing["assigned_to"]
    )
    if is_shared and existing["status"] != "done" and current:
        if "due_at" in body and not can_set_anytime_direct:
            req_due = str(body["due_at"]).strip() if body["due_at"] else None
            if req_due != existing["due_at"]:
                return web.json_response(
                    {"error": "Use Reschedule to suggest a new date or time on a shared task."},
                    status=400,
                )
        if "all_day" in body and not can_set_anytime_direct and bool(body["all_day"]) != existing["all_day"]:
            return web.json_response(
                {"error": "Use Reschedule to suggest a new date or time on a shared task."},
                status=400,
            )
        if "assigned_to" in body and body["assigned_to"] is not None:
            new_assignee = int(body["assigned_to"])
            if new_assignee != existing["assigned_to"]:
                is_creator = current["id"] == existing["created_by"]
                claiming_declined = (
                    existing["status"] == "declined" and new_assignee == current["id"]
                )
                if not (is_creator or claiming_declined):
                    return web.json_response(
                        {"error": "Only the task creator can reassign this task — use 'Can't do it' instead."},
                        status=403,
                    )

    try:
        task, changes = db.update_task(
            task_id,
            body,
            actor_id=current["id"] if current else None,
        )
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)

    if not task:
        return web.json_response({"error": "Task not found."}, status=404)

    reassigned = bool(changes.get("reassigned"))
    prev_assigned_to = changes.get("previous_assigned_to")
    changed_fields = changes.get("changed_fields") or []
    title_needs_reconfirm = bool(changes.get("title_needs_reconfirm"))

    if reassigned or changed_fields:
        db.mark_task_notifications_handled(task_id)

    if reassigned:
        if prev_assigned_to is not None:
            prev_assignee = db.get_member(int(prev_assigned_to))
            await ha.clear_task_notification(prev_assignee, task_id)
        else:
            prev_assignee = None

        assignee = db.get_member(task["assigned_to"])
        actor = current or db.get_member(task["created_by"])
        if actor and task["assigned_to"] != actor["id"] and assignee:
            await ha.send_task_handoff(db, task, assignee, actor)
        elif actor and task["assigned_to"] == actor["id"] and prev_assignee and prev_assignee["id"] != actor["id"]:
            await ha.send_status_update(db, task, prev_assignee, actor, "took over")
        activity_logger.info(
            "[%s] reassigned task #%s '%s' (%s -> %s, status=%s)",
            _actor_label(current, request),
            task["id"],
            task["title"],
            prev_assignee["name"] if prev_assignee else prev_assigned_to,
            assignee["name"] if assignee else task["assigned_to"],
            task["status"],
        )
    elif title_needs_reconfirm and current:
        assignee = db.get_member(task["assigned_to"])
        if assignee:
            await ha.clear_task_notification(assignee, task_id)
            await ha.send_task_handoff(db, task, assignee, current)
        activity_logger.info(
            "[%s] updated title on task #%s '%s' (flipped to pending for re-confirm)",
            _actor_label(current, request),
            task["id"],
            task["title"],
        )
    elif changed_fields and task["created_by"] != task["assigned_to"] and current:
        other_id = task["assigned_to"] if current["id"] == task["created_by"] else task["created_by"]
        other_parent = db.get_member(other_id)
        if other_parent:
            await ha.send_task_updated(db, task, other_parent, current, changed_fields)
        activity_logger.info(
            "[%s] updated task #%s '%s' (changed=%s, status=%s)",
            _actor_label(current, request),
            task["id"],
            task["title"],
            ",".join(changed_fields),
            task["status"],
        )
    elif changed_fields:
        activity_logger.info(
            "[%s] updated task #%s '%s' (changed=%s, status=%s)",
            _actor_label(current, request),
            task["id"],
            task["title"],
            ",".join(changed_fields),
            task["status"],
        )

    broadcast_change(request.app, "task_updated")
    return web.json_response({"task": task})


async def handle_task_action(request: web.Request) -> web.Response:
    db = request.app[DB_KEY]
    ha = request.app[HA_KEY]
    task_id = int(request.match_info["id"])
    body = await _json_body(request)
    action = str(body.get("action") or "").strip()
    note = str(body.get("note") or "").strip()
    proposed_due_at = body.get("proposed_due_at")

    members = db.list_members()
    actor = _resolve_current_member(request, db, members)

    existing = db.get_task(task_id)
    if not existing:
        return web.json_response({"error": "Task not found."}, status=404)

    is_shared = existing["created_by"] != existing["assigned_to"]
    if (
        action != "done"
        and actor
        and actor["id"] not in (existing["created_by"], existing["assigned_to"])
    ):
        return web.json_response(
            {"error": "Only a parent on this task can update it."},
            status=403,
        )
    if is_shared and actor:
        if action in {"accept", "decline"} and actor["id"] != existing["assigned_to"]:
            return web.json_response(
                {"error": "Only the assigned parent can respond to this handoff."},
                status=403,
            )
        if action == "accept_reschedule":
            if existing.get("proposed_by") is not None and actor["id"] == existing["proposed_by"]:
                return web.json_response(
                    {"error": "The other parent needs to approve your suggested time."},
                    status=403,
                )
            if actor["id"] not in (existing["created_by"], existing["assigned_to"]):
                return web.json_response(
                    {"error": "Only a parent on this task can approve the new time."},
                    status=403,
                )

    try:
        task = db.apply_task_action(
            task_id,
            action,
            note=note,
            proposed_due_at=proposed_due_at,
            actor_id=actor["id"] if actor else None,
        )
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)

    if not task:
        return web.json_response({"error": "Task not found."}, status=404)

    # Clear active notifications for this task so buttons don't stay stale
    db.mark_task_notifications_handled(task_id)
    assignee = db.get_member(task["assigned_to"])
    if assignee:
        await ha.clear_task_notification(assignee, task_id)

    activity_logger.info(
        "[%s] action=%s on task #%s '%s' (status=%s, due=%s, proposed=%s%s)",
        _actor_label(actor, request),
        action,
        task["id"],
        task["title"],
        task["status"],
        task.get("due_at") or "anytime",
        task.get("proposed_due_at") or "-",
        f", note='{note}'" if note else "",
    )

    # Notify the other parent about handoff status changes
    verb_map = {
        "accept": "accepted",
        "done": "completed",
        "decline": "can't do",
        "propose_reschedule": "suggested a new time for",
        "accept_reschedule": "approved the new time for",
        "reopen": "reopened",
    }
    if actor and action in verb_map:
        recipient_id = task["assigned_to"] if actor["id"] == task["created_by"] else task["created_by"]
        recipient = db.get_member(recipient_id)
        if recipient:
            is_direct_anytime_set = (
                action == "propose_reschedule" and task["status"] != "reschedule_requested"
            )
            verb_text = "set a time for" if is_direct_anytime_set else verb_map[action]
            notif_actions = (
                [{"action": f"SORTED_APPROVE_RESCHEDULE_{task['id']}", "title": "Approve new time"}]
                if action == "propose_reschedule" and not is_direct_anytime_set
                else None
            )
            notif_note = note
            if is_direct_anytime_set and task.get("due_at"):
                due_summary = _format_due_brief(task["due_at"], bool(task.get("all_day")))
                notif_note = f"{due_summary} — {note}" if note else due_summary
            elif action == "propose_reschedule" and task.get("proposed_due_at"):
                due_summary = _format_due_brief(
                    task["proposed_due_at"], len(task["proposed_due_at"]) == 10
                )
                notif_note = f"{due_summary} — {note}" if note else due_summary
            elif action == "accept_reschedule" and task.get("due_at"):
                due_summary = _format_due_brief(task["due_at"], bool(task.get("all_day")))
                notif_note = due_summary
            await ha.send_status_update(
                db,
                task,
                recipient,
                actor,
                verb_text,
                note=notif_note,
                actions=notif_actions,
            )

    broadcast_change(request.app, f"task_{action}")
    return web.json_response({"task": task})


async def handle_delete_task(request: web.Request) -> web.Response:
    db = request.app[DB_KEY]
    ha = request.app[HA_KEY]
    task_id = int(request.match_info["id"])
    existing = db.get_task(task_id)
    if not existing:
        return web.json_response({"error": "Task not found."}, status=404)

    current = _resolve_current_member(request, db, db.list_members())
    is_shared = existing["created_by"] != existing["assigned_to"]
    if current:
        if existing["status"] != "done" and current["id"] != existing["created_by"]:
            msg = (
                "Only the parent who created this task can delete it while active — use 'Can't do it' instead."
                if is_shared and current["id"] == existing["assigned_to"]
                else "Only the parent who created this task can delete it."
            )
            return web.json_response({"error": msg}, status=403)
        if existing["status"] == "done" and current["id"] not in (
            existing["created_by"],
            existing["assigned_to"],
        ):
            return web.json_response(
                {"error": "Only a parent on this task can delete it."},
                status=403,
            )

    db.mark_task_notifications_handled(task_id)
    assignee = db.get_member(existing["assigned_to"])
    if assignee:
        await ha.clear_task_notification(assignee, task_id)
    db.delete_task(task_id)
    activity_logger.info(
        "[%s] deleted task #%s '%s' (was %s)",
        _actor_label(current, request),
        existing["id"],
        existing["title"],
        existing["status"],
    )
    if existing["status"] != "done" and is_shared and current and assignee:
        await ha.send_status_update(db, existing, assignee, current, "deleted")
    broadcast_change(request.app, "task_deleted")
    return web.json_response({"deleted": True})


async def handle_parse(request: web.Request) -> web.Response:
    app = request.app
    db = app[DB_KEY]
    config = app[CONFIG_KEY]
    session = app[SESSION_KEY]
    body = await _json_body(request)
    members = db.list_members()
    current = _resolve_current_member(request, db, members)

    try:
        parsed = await parse_capture(
            text=body.get("text"),
            audio_base64=body.get("audio_base64"),
            audio_mime=body.get("audio_mime"),
            members=members,
            now_local=_get_now_local(app),
            config=config,
            session=session,
            current_member_name=current["name"] if current else None,
            kids=db.list_kids(),
        )
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    except RuntimeError as exc:
        return web.json_response({"error": str(exc)}, status=502)

    parsed_items = parsed.get("items") or [parsed]
    if len(parsed_items) > 1:
        summary = "; ".join(
            f"'{it.get('title', '')}' -> {it.get('assigned_to_name') or it.get('kid_name') or 'unassigned'}"
            for it in parsed_items
        )
        activity_logger.info(
            "[%s] parsed %s items (%s/%s): %s",
            _actor_label(current, request),
            len(parsed_items),
            parsed.get("parsed_by", "unknown"),
            parsed.get("model_used") or "local",
            summary,
        )
    else:
        activity_logger.info(
            "[%s] parsed (%s/%s): '%s' -> %s (due=%s)",
            _actor_label(current, request),
            parsed.get("parsed_by", "unknown"),
            parsed.get("model_used") or "local",
            parsed.get("title", ""),
            parsed.get("assigned_to_name") or "unassigned",
            parsed.get("due_at") or "none",
        )
    return web.json_response(parsed)


async def handle_list_members(request: web.Request) -> web.Response:
    return web.json_response({"members": request.app[DB_KEY].list_members()})


async def handle_create_member(request: web.Request) -> web.Response:
    db = request.app[DB_KEY]
    body = await _json_body(request)
    try:
        member = db.create_member(
            name=str(body.get("name") or ""),
            ha_user_name=str(body.get("ha_user_name") or ""),
            notify_service=str(body.get("notify_service") or ""),
            color=body.get("color"),
            morning_digest_time=str(body.get("morning_digest_time") or "07:30"),
            remind_evening_before=bool(body.get("remind_evening_before", True)),
            remind_hour_before=bool(body.get("remind_hour_before", True)),
        )
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    activity_logger.info("[Settings] added member #%s '%s'", member["id"], member["name"])
    broadcast_change(request.app, "member_created")
    return web.json_response({"member": member}, status=201)


async def handle_update_member(request: web.Request) -> web.Response:
    db = request.app[DB_KEY]
    member_id = int(request.match_info["id"])
    body = await _json_body(request)
    try:
        member = db.update_member(member_id, body)
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    if not member:
        return web.json_response({"error": "Member not found."}, status=404)
    activity_logger.info(
        "[Settings] updated member #%s '%s' (ha_user='%s', notify='%s')",
        member["id"],
        member["name"],
        member["ha_user_name"],
        member["notify_service"] or "none",
    )
    broadcast_change(request.app, "member_updated")
    return web.json_response({"member": member})


async def handle_delete_member(request: web.Request) -> web.Response:
    db = request.app[DB_KEY]
    member_id = int(request.match_info["id"])
    if not db.delete_member(member_id):
        return web.json_response({"error": "Member not found."}, status=404)
    activity_logger.info("[Settings] deleted member #%s", member_id)
    broadcast_change(request.app, "member_deleted")
    return web.json_response({"deleted": True})


async def handle_ha_discovery(request: web.Request) -> web.Response:
    ha = request.app[HA_KEY]
    return web.json_response(await ha.discover_entities())


async def handle_list_notifications(request: web.Request) -> web.Response:
    db = request.app[DB_KEY]
    limit_raw = request.query.get("limit")
    limit = int(limit_raw) if limit_raw and limit_raw.isdigit() else 50
    return web.json_response({"notifications": db.list_notifications(limit=min(limit, 100))})


async def handle_update_gemini_settings(request: web.Request) -> web.Response:
    config = request.app[CONFIG_KEY]
    if config.is_ha_mode:
        return web.json_response(
            {
                "error": "In Home Assistant mode, configure gemini_api_key in the Add-on Configuration tab."
            },
            status=400,
        )

    body = await _json_body(request)
    env_updates: dict[str, str] = {}

    if body.get("clear_key"):
        config.gemini_api_key = ""
        env_updates["GEMINI_API_KEY"] = ""
    elif "gemini_api_key" in body:
        new_key = str(body.get("gemini_api_key") or "").strip()
        if new_key:
            config.gemini_api_key = new_key
            env_updates["GEMINI_API_KEY"] = new_key

    if "gemini_model" in body:
        new_model = str(body.get("gemini_model") or "").strip()
        if new_model:
            config.gemini_model = new_model
            env_updates["GEMINI_MODEL"] = new_model

    if env_updates:
        save_local_dotenv_values(env_updates)

    return web.json_response(
        {
            "gemini_configured": bool(config.gemini_api_key),
            "gemini_model": config.gemini_model,
        }
    )


async def handle_events(request: web.Request) -> web.StreamResponse:
    """Server-Sent Events stream pushing instant refresh hints to connected phones."""
    subscribers: set[asyncio.Queue[str | None]] = request.app[SUBSCRIBERS_KEY]
    queue: asyncio.Queue[str | None] = asyncio.Queue(maxsize=16)
    subscribers.add(queue)

    resp = web.StreamResponse(
        status=200,
        headers={
            "Content-Type": "text/event-stream",
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
    await resp.prepare(request)
    try:
        await resp.write(b": connected\n\n")
        while True:
            try:
                payload = await asyncio.wait_for(queue.get(), timeout=25)
            except asyncio.TimeoutError:
                await resp.write(b": ping\n\n")
                continue
            if payload is None:
                break
            await resp.write(f"data: {payload}\n\n".encode("utf-8"))
    except (ConnectionResetError, asyncio.CancelledError, RuntimeError):
        pass
    finally:
        subscribers.discard(queue)
    return resp


async def handle_dev_notification_action(request: web.Request) -> web.Response:
    db = request.app[DB_KEY]
    ha = request.app[HA_KEY]
    body = await _json_body(request)
    action_str = str(body.get("action") or "").strip()
    log_id = body.get("log_id")

    match = ACTION_RE.match(action_str)
    if not match:
        return web.json_response({"error": "Invalid notification action."}, status=400)

    verb_key = match.group(1)
    task = db.get_task(int(match.group(2)))
    if not task:
        return web.json_response({"error": "Task not found."}, status=404)

    current = _resolve_current_member(request, db, db.list_members())
    if current:
        if verb_key == "APPROVE_RESCHEDULE":
            if task.get("proposed_by") is not None and current["id"] == task["proposed_by"]:
                return web.json_response(
                    {"error": "The other parent needs to approve your suggested time."},
                    status=403,
                )
            if current["id"] not in (task["created_by"], task["assigned_to"]):
                return web.json_response(
                    {"error": "Only a parent on this task can approve the new time."},
                    status=403,
                )
        elif task["assigned_to"] != current["id"]:
            return web.json_response(
                {"error": "Only the assigned parent can act on this notification."},
                status=403,
            )

    try:
        updated = await ha.handle_notification_action(
            action_str,
            db,
            reply_text=str(body.get("reply_text") or ""),
            proposed_due_at=str(body.get("proposed_due_at") or ""),
            note=str(body.get("note") or ""),
            now_local=_get_now_local(request.app),
        )
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    if not updated:
        return web.json_response({"error": "Invalid or expired notification action."}, status=400)
    if log_id is not None:
        try:
            db.mark_notification_handled(int(log_id))
        except (ValueError, TypeError):
            pass
    broadcast_change(request.app, "notification_action")
    return web.json_response({"task": updated})


# ------------------------------------------------------------------
# Checklists Routes
# ------------------------------------------------------------------
async def handle_list_checklists(request: web.Request) -> web.Response:
    return web.json_response({"checklists": request.app[DB_KEY].list_checklists()})


async def handle_create_checklist(request: web.Request) -> web.Response:
    db = request.app[DB_KEY]
    body = await _json_body(request)
    items = body.get("items")
    if isinstance(items, str):
        items = [line.strip() for line in items.splitlines() if line.strip()]
    elif not isinstance(items, list):
        items = []
    try:
        checklist = db.create_checklist(
            str(body.get("title") or ""),
            icon=str(body.get("icon") or "🎒"),
            items=items,
        )
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    actor = _resolve_current_member(request, db, db.list_members())
    activity_logger.info(
        "[%s] created checklist #%s '%s'",
        _actor_label(actor, request),
        checklist["id"],
        checklist["title"],
    )
    broadcast_change(request.app, "checklist_created")
    return web.json_response({"checklist": checklist}, status=201)


async def handle_update_checklist(request: web.Request) -> web.Response:
    db = request.app[DB_KEY]
    checklist_id = int(request.match_info["id"])
    body = await _json_body(request)
    try:
        checklist = db.update_checklist(
            checklist_id,
            title=body["title"] if "title" in body else None,
            icon=body["icon"] if "icon" in body else None,
        )
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    if not checklist:
        return web.json_response({"error": "Checklist not found."}, status=404)
    broadcast_change(request.app, "checklist_updated")
    return web.json_response({"checklist": checklist})


async def handle_delete_checklist(request: web.Request) -> web.Response:
    db = request.app[DB_KEY]
    checklist_id = int(request.match_info["id"])
    if not db.delete_checklist(checklist_id):
        return web.json_response({"error": "Checklist not found."}, status=404)
    actor = _resolve_current_member(request, db, db.list_members())
    activity_logger.info(
        "[%s] deleted checklist #%s",
        _actor_label(actor, request),
        checklist_id,
    )
    broadcast_change(request.app, "checklist_deleted")
    return web.json_response({"deleted": True})


async def handle_reset_checklist(request: web.Request) -> web.Response:
    db = request.app[DB_KEY]
    checklist_id = int(request.match_info["id"])
    checklist = db.reset_checklist(checklist_id)
    if not checklist:
        return web.json_response({"error": "Checklist not found."}, status=404)
    actor = _resolve_current_member(request, db, db.list_members())
    activity_logger.info(
        "[%s] reset checklist #%s '%s'",
        _actor_label(actor, request),
        checklist["id"],
        checklist["title"],
    )
    broadcast_change(request.app, "checklist_reset")
    return web.json_response({"checklist": checklist})


async def handle_add_checklist_item(request: web.Request) -> web.Response:
    db = request.app[DB_KEY]
    checklist_id = int(request.match_info["id"])
    body = await _json_body(request)
    try:
        item = db.add_checklist_item(checklist_id, str(body.get("label") or ""))
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    if not item:
        return web.json_response({"error": "Checklist not found."}, status=404)
    broadcast_change(request.app, "checklist_item_added")
    return web.json_response({"item": item}, status=201)


async def handle_update_checklist_item(request: web.Request) -> web.Response:
    db = request.app[DB_KEY]
    item_id = int(request.match_info["id"])
    body = await _json_body(request)
    try:
        item = db.update_checklist_item(
            item_id,
            checked=bool(body["checked"]) if "checked" in body else None,
            label=str(body["label"]) if "label" in body else None,
        )
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    if not item:
        return web.json_response({"error": "Item not found."}, status=404)
    broadcast_change(request.app, "checklist_item_updated")
    return web.json_response({"item": item})


async def handle_delete_checklist_item(request: web.Request) -> web.Response:
    db = request.app[DB_KEY]
    item_id = int(request.match_info["id"])
    if not db.delete_checklist_item(item_id):
        return web.json_response({"error": "Item not found."}, status=404)
    broadcast_change(request.app, "checklist_item_deleted")
    return web.json_response({"deleted": True})


# ------------------------------------------------------------------
# Kids, Medicine & Fever Tracker Routes
# ------------------------------------------------------------------
async def handle_get_meds(request: web.Request) -> web.Response:
    db = request.app[DB_KEY]
    now_utc = _get_now_local(request.app).astimezone(timezone.utc)
    return web.json_response({"meds": db.get_meds_state(now_utc)})


async def handle_create_kid(request: web.Request) -> web.Response:
    db = request.app[DB_KEY]
    body = await _json_body(request)
    try:
        kid = db.create_kid(
            str(body.get("name") or ""),
            notes=str(body.get("notes") or ""),
            color=body.get("color"),
        )
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    actor = _resolve_current_member(request, db, db.list_members())
    activity_logger.info(
        "[%s] added child #%s '%s'",
        _actor_label(actor, request),
        kid["id"],
        kid["name"],
    )
    broadcast_change(request.app, "kid_created")
    return web.json_response({"kid": kid}, status=201)


async def handle_update_kid(request: web.Request) -> web.Response:
    db = request.app[DB_KEY]
    kid_id = int(request.match_info["id"])
    body = await _json_body(request)
    try:
        kid = db.update_kid(kid_id, body)
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    if not kid:
        return web.json_response({"error": "Child not found."}, status=404)
    broadcast_change(request.app, "kid_updated")
    return web.json_response({"kid": kid})


async def handle_delete_kid(request: web.Request) -> web.Response:
    db = request.app[DB_KEY]
    kid_id = int(request.match_info["id"])
    if not db.delete_kid(kid_id):
        return web.json_response({"error": "Child not found."}, status=404)
    actor = _resolve_current_member(request, db, db.list_members())
    activity_logger.info(
        "[%s] deleted child #%s",
        _actor_label(actor, request),
        kid_id,
    )
    broadcast_change(request.app, "kid_deleted")
    return web.json_response({"deleted": True})


async def handle_log_med(request: web.Request) -> web.Response:
    app = request.app
    db = app[DB_KEY]
    ha = app[HA_KEY]
    body = await _json_body(request)
    members = db.list_members()
    actor = _resolve_current_member(request, db, members)

    try:
        kid_id = int(body.get("kid_id") or 0)
        given_utc = _parse_local_or_iso_to_utc(body.get("given_at"), app)
        med_log = db.log_med_dose(
            kid_id=kid_id,
            med_key=str(body.get("med_key") or "custom"),
            med_name=str(body.get("med_name") or ""),
            dose=str(body.get("dose") or ""),
            given_at=given_utc,
            min_interval_hours=body.get("min_interval_hours"),
            max_doses_24h=body.get("max_doses_24h"),
            given_by=actor["id"] if actor else None,
            notes=str(body.get("notes") or ""),
            notify_when_safe=bool(body.get("notify_when_safe", False)),
        )
    except (TypeError, ValueError) as exc:
        return web.json_response({"error": str(exc)}, status=400)

    now_utc = _get_now_local(app).astimezone(timezone.utc)
    meds_state = db.get_meds_state(now_utc)
    kid_state = next((k for k in meds_state["kids"] if k["id"] == med_log["kid_id"]), None)
    next_safe_hhmm = "now"
    if kid_state:
        status = next(
            (
                s
                for s in kid_state["statuses"]
                if s["last_dose"] and s["last_dose"]["id"] == med_log["id"]
            ),
            None,
        )
        if status and status.get("next_safe_at"):
            next_safe_hhmm = _format_utc_as_local_hhmm(status["next_safe_at"], app)
    given_hhmm = _format_utc_as_local_hhmm(med_log["given_at"], app)

    activity_logger.info(
        "[%s] logged med #%s for %s: %s %s at %s (next safe=%s)",
        _actor_label(actor, request),
        med_log["id"],
        med_log["kid_name"],
        med_log["med_name"],
        med_log["dose"] or "-",
        given_hhmm,
        next_safe_hhmm,
    )

    kid = db.get_kid(med_log["kid_id"])
    if actor and kid:
        await ha.send_med_logged(
            db, kid, med_log, actor, members, given_hhmm, next_safe_hhmm
        )

    broadcast_change(app, "med_logged")
    return web.json_response({"med_log": med_log, "meds": meds_state}, status=201)


async def handle_delete_med(request: web.Request) -> web.Response:
    db = request.app[DB_KEY]
    log_id = int(request.match_info["id"])
    if not db.delete_med_log(log_id):
        return web.json_response({"error": "Medicine entry not found."}, status=404)
    broadcast_change(request.app, "med_deleted")
    return web.json_response({"deleted": True})


async def handle_log_temp(request: web.Request) -> web.Response:
    app = request.app
    db = app[DB_KEY]
    ha = app[HA_KEY]
    body = await _json_body(request)
    members = db.list_members()
    actor = _resolve_current_member(request, db, members)

    try:
        kid_id = int(body.get("kid_id") or 0)
        measured_utc = _parse_local_or_iso_to_utc(body.get("measured_at"), app)
        temp_log = db.log_temp(
            kid_id=kid_id,
            temp_c=body.get("temp_c"),  # type: ignore[arg-type]
            measured_at=measured_utc,
            logged_by=actor["id"] if actor else None,
            notes=str(body.get("notes") or ""),
        )
    except (TypeError, ValueError) as exc:
        return web.json_response({"error": str(exc)}, status=400)

    measured_hhmm = _format_utc_as_local_hhmm(temp_log["measured_at"], app)
    activity_logger.info(
        "[%s] logged temp #%s for %s: %.1f°C at %s",
        _actor_label(actor, request),
        temp_log["id"],
        temp_log["kid_name"],
        temp_log["temp_c"],
        measured_hhmm,
    )

    kid = db.get_kid(temp_log["kid_id"])
    if actor and kid and temp_log["is_fever"]:
        await ha.send_fever_alert(db, kid, temp_log, actor, members, measured_hhmm)

    now_utc = _get_now_local(app).astimezone(timezone.utc)
    meds_state = db.get_meds_state(now_utc)
    broadcast_change(app, "temp_logged")
    return web.json_response({"temp_log": temp_log, "meds": meds_state}, status=201)


async def handle_delete_temp(request: web.Request) -> web.Response:
    db = request.app[DB_KEY]
    log_id = int(request.match_info["id"])
    if not db.delete_temp_log(log_id):
        return web.json_response({"error": "Temperature entry not found."}, status=404)
    broadcast_change(request.app, "temp_deleted")
    return web.json_response({"deleted": True})


# ------------------------------------------------------------------
# App Factory & Lifecycle
# ------------------------------------------------------------------
async def _on_startup(app: web.Application) -> None:
    config = app[CONFIG_KEY]
    db = app[DB_KEY]
    ha = app[HA_KEY]

    session = aiohttp.ClientSession()
    app[SESSION_KEY] = session
    ha.set_session(session)
    ha.set_on_change(lambda: broadcast_change(app, "ha_event"))

    if config.is_ha_mode:
        await ha.resolve_panel_path()
        await ha.auto_sync_members_if_empty(db)
        if not app.get(TZ_KEY):
            ha_tz = await ha.get_ha_timezone()
            if ha_tz:
                app[TZ_KEY] = ha_tz
                logger.info("Using Home Assistant timezone: %s", ha_tz)
        db.seed_default_checklists_if_needed()
        await ha.sync_ha_sensors(db, _get_now_local(app))
    else:
        db.seed_dev_data_if_empty(_get_now_local(app))
        db.seed_default_checklists_if_needed()

    stop_event = asyncio.Event()
    app[STOP_KEY] = stop_event
    bg_tasks: list[asyncio.Task[Any]] = []

    if config.is_ha_mode:
        bg_tasks.append(
            asyncio.create_task(
                ha.run_websocket_listener(
                    db,
                    stop_event,
                    get_now_local=lambda: _get_now_local(app),
                )
            )
        )
    bg_tasks.append(
        asyncio.create_task(
            run_reminder_loop(
                db,
                ha,
                lambda: _get_now_local(app),
                stop_event,
                on_change=lambda: broadcast_change(app, "reminder"),
            )
        )
    )
    app[TASKS_KEY] = bg_tasks


async def _on_cleanup(app: web.Application) -> None:
    stop_event = app.get(STOP_KEY)
    if stop_event is not None:
        stop_event.set()

    for queue in list(app.get(SUBSCRIBERS_KEY, set())):
        try:
            queue.put_nowait(None)
        except asyncio.QueueFull:
            pass

    for task in app.get(TASKS_KEY, []):
        task.cancel()
    for task in app.get(TASKS_KEY, []):
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass

    session = app.get(SESSION_KEY)
    if session is not None and not session.closed:
        await session.close()

    app[DB_KEY].close()


def create_app(
    config: AppConfig | None = None,
    *,
    db_path: Path | str | None = None,
    start_background_tasks: bool = True,
) -> web.Application:
    cfg = config or load_config()
    app = web.Application(client_max_size=12 * 1024 * 1024)  # allow short voice clips
    app[CONFIG_KEY] = cfg
    app[DB_KEY] = Database(db_path or cfg.db_path)
    app[HA_KEY] = HAClient(cfg)
    app[TZ_KEY] = cfg.timezone
    app[SUBSCRIBERS_KEY] = set()

    app.router.add_get("/", handle_index)
    app.router.add_static("/static", STATIC_DIR)

    app.router.add_get("/api/bootstrap", handle_bootstrap)
    app.router.add_get("/api/events", handle_events)
    app.router.add_get("/api/tasks", handle_list_tasks)
    app.router.add_post("/api/tasks", handle_create_task)
    app.router.add_patch("/api/tasks/{id:\\d+}", handle_update_task)
    app.router.add_post("/api/tasks/{id:\\d+}/action", handle_task_action)
    app.router.add_delete("/api/tasks/{id:\\d+}", handle_delete_task)
    app.router.add_post("/api/parse", handle_parse)

    app.router.add_get("/api/members", handle_list_members)
    app.router.add_post("/api/members", handle_create_member)
    app.router.add_patch("/api/members/{id:\\d+}", handle_update_member)
    app.router.add_delete("/api/members/{id:\\d+}", handle_delete_member)

    app.router.add_get("/api/ha/discovery", handle_ha_discovery)
    app.router.add_get("/api/notifications", handle_list_notifications)
    app.router.add_post("/api/settings/gemini", handle_update_gemini_settings)
    app.router.add_post("/api/dev/notification-action", handle_dev_notification_action)

    app.router.add_get("/api/checklists", handle_list_checklists)
    app.router.add_post("/api/checklists", handle_create_checklist)
    app.router.add_patch("/api/checklists/{id:\\d+}", handle_update_checklist)
    app.router.add_delete("/api/checklists/{id:\\d+}", handle_delete_checklist)
    app.router.add_post("/api/checklists/{id:\\d+}/reset", handle_reset_checklist)
    app.router.add_post("/api/checklists/{id:\\d+}/items", handle_add_checklist_item)
    app.router.add_patch("/api/checklist-items/{id:\\d+}", handle_update_checklist_item)
    app.router.add_delete("/api/checklist-items/{id:\\d+}", handle_delete_checklist_item)

    app.router.add_get("/api/meds", handle_get_meds)
    app.router.add_post("/api/kids", handle_create_kid)
    app.router.add_patch("/api/kids/{id:\\d+}", handle_update_kid)
    app.router.add_delete("/api/kids/{id:\\d+}", handle_delete_kid)
    app.router.add_post("/api/meds", handle_log_med)
    app.router.add_delete("/api/meds/{id:\\d+}", handle_delete_med)
    app.router.add_post("/api/temps", handle_log_temp)
    app.router.add_delete("/api/temps/{id:\\d+}", handle_delete_temp)

    if start_background_tasks:
        app.on_startup.append(_on_startup)
        app.on_cleanup.append(_on_cleanup)
    else:
        # Lightweight lifecycle for unit tests without spawning background loops
        async def _init_session(a: web.Application) -> None:
            session = aiohttp.ClientSession()
            a[SESSION_KEY] = session
            a[HA_KEY].set_session(session)

        async def _close_session(a: web.Application) -> None:
            session = a.get(SESSION_KEY)
            if session is not None and not session.closed:
                await session.close()
            a[DB_KEY].close()

        app.on_startup.append(_init_session)
        app.on_cleanup.append(_close_session)

    return app


def main() -> None:
    cfg = load_config()
    logging.basicConfig(
        level=getattr(logging, cfg.log_level.upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    mode = "Home Assistant Add-on" if cfg.is_ha_mode else "Local Dev"
    logger.info("Starting Sorted (%s) on http://0.0.0.0:%s (db: %s)", mode, cfg.port, cfg.db_path)
    access_log = logging.getLogger("aiohttp.access") if cfg.log_level == "debug" else None
    web.run_app(create_app(cfg), host="0.0.0.0", port=cfg.port, print=None, access_log=access_log)


if __name__ == "__main__":
    main()
