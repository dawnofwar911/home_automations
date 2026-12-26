"""Automated test suite for Sorted."""

from __future__ import annotations

import json
import re
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from aiohttp.test_utils import TestClient, TestServer

from app.config import AppConfig
from app.db import Database
from app.ha_client import HAClient
from app.llm import parse_capture
from app.reminders import check_and_send_med_reminders, check_and_send_reminders
from app.server import STATIC_DIR, create_app


class _FakeResponse:
    def __init__(self, status: int, payload: dict) -> None:
        self.status = status
        self._payload = payload

    async def json(self) -> dict:
        return self._payload

    async def text(self) -> str:
        return json.dumps(self._payload)

    async def __aenter__(self) -> _FakeResponse:
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None


class _FakeSession:
    def __init__(self, responses: _FakeResponse | list[_FakeResponse]) -> None:
        self._responses = responses if isinstance(responses, list) else [responses]
        self.calls: list[dict] = []

    def post(self, url: str, headers: dict, json: dict, timeout: object = None) -> _FakeResponse:
        self.calls.append({"url": url, "headers": headers, "json": json})
        idx = min(len(self.calls) - 1, len(self._responses) - 1)
        return self._responses[idx]


class SortedTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "sorted.db"
        self.config = AppConfig(
            supervisor_token="",
            gemini_api_key="",
            gemini_model="gemini-3.5-flash-lite",
            timezone="Europe/London",
            notify_on_status_change=True,
            data_dir=Path(self._tmpdir.name),
        )
        self.app = create_app(
            self.config,
            db_path=self.db_path,
            start_background_tasks=False,
        )
        self.server = TestServer(self.app)
        self.client = TestClient(self.server)
        await self.client.start_server()

    async def asyncTearDown(self) -> None:
        await self.client.close()
        self._tmpdir.cleanup()

    def _seed_two_parents(self) -> tuple[dict, dict]:
        db = Database(self.db_path)
        try:
            alex = db.create_member("Alex", ha_user_name="alex", notify_service="mobile_app_alex_phone", color="#4F46E5")
            sam = db.create_member("Sam", ha_user_name="sam", notify_service="mobile_app_sam_phone", color="#0D9488")
            return alex, sam
        finally:
            db.close()

    async def test_dev_seed_and_bootstrap_with_ingress_header(self) -> None:
        db = Database(self.db_path)
        try:
            seeded = db.seed_dev_data_if_empty()
            self.assertTrue(seeded)
            # Second call is a no-op
            self.assertFalse(db.seed_dev_data_if_empty())
        finally:
            db.close()

        resp = await self.client.get(
            "/api/bootstrap",
            headers={"X-Remote-User-Display-Name": "Sam"},
        )
        self.assertEqual(resp.status, 200)
        data = await resp.json()
        self.assertEqual(data["app_mode"], "dev")
        self.assertEqual(data["current_member"]["name"], "Sam")
        self.assertEqual(len(data["members"]), 2)
        self.assertGreaterEqual(len(data["tasks"]), 3)

    async def test_full_handoff_lifecycle_and_notification_actions(self) -> None:
        alex, sam = self._seed_two_parents()

        # 1. Alex creates a task handed off to Sam
        create_resp = await self.client.post(
            "/api/tasks",
            headers={"X-Remote-User-Name": "alex"},
            json={
                "title": "Buy milk and nappies",
                "assigned_to": sam["id"],
                "due_at": "2026-12-24T17:00",
                "all_day": False,
            },
        )
        self.assertEqual(create_resp.status, 201)
        task = (await create_resp.json())["task"]
        task_id = task["id"]
        self.assertEqual(task["status"], "pending")
        self.assertEqual(task["created_by"], alex["id"])
        self.assertEqual(task["assigned_to"], sam["id"])

        # Handoff notification was logged for Sam
        notif_resp = await self.client.get("/api/notifications")
        notifs = (await notif_resp.json())["notifications"]
        self.assertEqual(len(notifs), 1)
        self.assertEqual(notifs[0]["member_id"], sam["id"])
        self.assertEqual(notifs[0]["kind"], "handoff")
        handoff_log_id = notifs[0]["id"]

        # 2a. Alex tries to accept Sam's notification -> blocked with 403
        blocked_resp = await self.client.post(
            "/api/dev/notification-action",
            headers={"X-Remote-User-Name": "alex"},
            json={"action": f"SORTED_ACCEPT_{task_id}", "log_id": handoff_log_id},
        )
        self.assertEqual(blocked_resp.status, 403)
        still_pending = (await (await self.client.get("/api/tasks")).json())["tasks"][0]
        self.assertEqual(still_pending["status"], "pending")

        # 2b. Sam taps ACCEPT button on the simulated phone notification
        act_resp = await self.client.post(
            "/api/dev/notification-action",
            headers={"X-Remote-User-Name": "sam"},
            json={"action": f"SORTED_ACCEPT_{task_id}", "log_id": handoff_log_id},
        )
        self.assertEqual(act_resp.status, 200)
        task = (await act_resp.json())["task"]
        self.assertEqual(task["status"], "accepted")

        # Status update notification went back to Alex, and handoff log is marked handled
        notifs = (await (await self.client.get("/api/notifications")).json())["notifications"]
        self.assertEqual(notifs[0]["member_id"], alex["id"])
        self.assertEqual(notifs[0]["kind"], "status_update")
        self.assertIn("accepted", notifs[0]["message"].lower())
        handled_entry = next(n for n in notifs if n["id"] == handoff_log_id)
        self.assertTrue(handled_entry["handled"])

        # 3. Sam proposes a reschedule
        resched_resp = await self.client.post(
            f"/api/tasks/{task_id}/action",
            headers={"X-Remote-User-Name": "sam"},
            json={
                "action": "propose_reschedule",
                "proposed_due_at": "2026-12-25T10:30",
                "note": "Stuck in traffic",
            },
        )
        self.assertEqual(resched_resp.status, 200)
        task = (await resched_resp.json())["task"]
        self.assertEqual(task["status"], "reschedule_requested")
        self.assertEqual(task["proposed_due_at"], "2026-12-25T10:30")

        # 4. Alex approves the new time
        approve_resp = await self.client.post(
            f"/api/tasks/{task_id}/action",
            headers={"X-Remote-User-Name": "alex"},
            json={"action": "accept_reschedule"},
        )
        self.assertEqual(approve_resp.status, 200)
        task = (await approve_resp.json())["task"]
        self.assertEqual(task["status"], "accepted")
        self.assertEqual(task["due_at"], "2026-12-25T10:30")
        self.assertIsNone(task["proposed_due_at"])

        # 5. Sam taps DONE notification action
        done_resp = await self.client.post(
            "/api/dev/notification-action",
            headers={"X-Remote-User-Name": "sam"},
            json={"action": f"SORTED_DONE_{task_id}"},
        )
        self.assertEqual(done_resp.status, 200)
        task = (await done_resp.json())["task"]
        self.assertEqual(task["status"], "done")
        self.assertIsNotNone(task["completed_at"])

    async def test_proposer_cannot_approve_own_reschedule(self) -> None:
        alex, sam = self._seed_two_parents()

        # Alex asks Sam to do a task
        create_resp = await self.client.post(
            "/api/tasks",
            headers={"X-Remote-User-Name": "alex"},
            json={
                "title": "Collect dry cleaning",
                "assigned_to": sam["id"],
                "due_at": "2026-12-24T12:00",
                "all_day": False,
            },
        )
        self.assertEqual(create_resp.status, 201)
        task_id = (await create_resp.json())["task"]["id"]

        # Alex suggests a new time
        prop1 = await self.client.post(
            f"/api/tasks/{task_id}/action",
            headers={"X-Remote-User-Name": "alex"},
            json={"action": "propose_reschedule", "proposed_due_at": "2026-12-24T15:00"},
        )
        self.assertEqual(prop1.status, 200)
        task = (await prop1.json())["task"]
        self.assertEqual(task["status"], "reschedule_requested")
        self.assertEqual(task["proposed_by"], alex["id"])

        # Alex cannot approve their own suggested time
        self_approve1 = await self.client.post(
            f"/api/tasks/{task_id}/action",
            headers={"X-Remote-User-Name": "alex"},
            json={"action": "accept_reschedule"},
        )
        self.assertEqual(self_approve1.status, 403)

        # Sam approves Alex's suggestion
        other_approve1 = await self.client.post(
            f"/api/tasks/{task_id}/action",
            headers={"X-Remote-User-Name": "sam"},
            json={"action": "accept_reschedule"},
        )
        self.assertEqual(other_approve1.status, 200)
        task = (await other_approve1.json())["task"]
        self.assertEqual(task["status"], "accepted")
        self.assertEqual(task["due_at"], "2026-12-24T15:00")
        self.assertIsNone(task["proposed_by"])

        # Now Sam suggests a new time -> Sam cannot approve it, Alex can
        prop2 = await self.client.post(
            f"/api/tasks/{task_id}/action",
            headers={"X-Remote-User-Name": "sam"},
            json={"action": "propose_reschedule", "proposed_due_at": "2026-12-25T10:00"},
        )
        self.assertEqual(prop2.status, 200)
        self.assertEqual((await prop2.json())["task"]["proposed_by"], sam["id"])

        self_approve2 = await self.client.post(
            f"/api/tasks/{task_id}/action",
            headers={"X-Remote-User-Name": "sam"},
            json={"action": "accept_reschedule"},
        )
        self.assertEqual(self_approve2.status, 403)

        other_approve2 = await self.client.post(
            f"/api/tasks/{task_id}/action",
            headers={"X-Remote-User-Name": "alex"},
            json={"action": "accept_reschedule"},
        )
        self.assertEqual(other_approve2.status, 200)
        task = (await other_approve2.json())["task"]
        self.assertEqual(task["status"], "accepted")
        self.assertEqual(task["due_at"], "2026-12-25T10:00")
        self.assertIsNone(task["proposed_by"])

    async def test_accept_clears_stale_notif_edit_notifies_and_claim_declined(self) -> None:
        alex, sam = self._seed_two_parents()

        # Alex hands off a task to Sam
        create_resp = await self.client.post(
            "/api/tasks",
            headers={"X-Remote-User-Name": "alex"},
            json={
                "title": "Pick up parcel",
                "assigned_to": sam["id"],
                "due_at": "2026-12-24T14:00",
                "all_day": False,
            },
        )
        task_id = (await create_resp.json())["task"]["id"]

        # Sam accepts from the main screen -> handoff notification is marked handled
        accept_resp = await self.client.post(
            f"/api/tasks/{task_id}/action",
            headers={"X-Remote-User-Name": "sam"},
            json={"action": "accept"},
        )
        self.assertEqual(accept_resp.status, 200)
        notifs = (await (await self.client.get("/api/notifications")).json())["notifications"]
        handoff = next(n for n in notifs if n["kind"] == "handoff" and n["task_id"] == task_id)
        self.assertTrue(handoff["handled"])

        # 1. Editing notes/location on accepted shared task keeps it accepted and notifies Sam
        edit_meta = await self.client.patch(
            f"/api/tasks/{task_id}",
            headers={"X-Remote-User-Name": "alex"},
            json={
                "location": "Post Office",
                "notes": "Bring passport",
            },
        )
        self.assertEqual(edit_meta.status, 200)
        self.assertEqual((await edit_meta.json())["task"]["status"], "accepted")
        notifs = (await (await self.client.get("/api/notifications")).json())["notifications"]
        update_notif = next(n for n in notifs if n["kind"] == "task_updated")
        self.assertEqual(update_notif["member_id"], sam["id"])
        self.assertIn("location", update_notif["message"])
        self.assertIn("notes", update_notif["message"])

        # 2. Direct date/time edits on shared tasks are rejected -> must use Reschedule
        blocked_time = await self.client.patch(
            f"/api/tasks/{task_id}",
            headers={"X-Remote-User-Name": "alex"},
            json={"due_at": "2026-12-24T15:30"},
        )
        self.assertEqual(blocked_time.status, 400)

        # 3. Creator editing title on an accepted shared task flips back to pending & re-notifies
        edit_title = await self.client.patch(
            f"/api/tasks/{task_id}",
            headers={"X-Remote-User-Name": "alex"},
            json={"title": "Pick up parcel & stamps"},
        )
        self.assertEqual(edit_title.status, 200)
        self.assertEqual((await edit_title.json())["task"]["status"], "pending")
        notifs = (await (await self.client.get("/api/notifications")).json())["notifications"]
        self.assertEqual(notifs[0]["kind"], "handoff")
        self.assertEqual(notifs[0]["member_id"], sam["id"])
        self.assertIn("Pick up parcel & stamps", notifs[0]["message"])

        # 4. Assignee (Sam) cannot delete an active shared task -> 403
        blocked_del = await self.client.delete(
            f"/api/tasks/{task_id}",
            headers={"X-Remote-User-Name": "sam"},
        )
        self.assertEqual(blocked_del.status, 403)

        # 5. Sam declines -> Alex clicks "I'll do it" (PATCH assigned_to=alex)
        await self.client.post(
            f"/api/tasks/{task_id}/action",
            headers={"X-Remote-User-Name": "sam"},
            json={"action": "decline", "note": "Late meeting"},
        )
        claim_resp = await self.client.patch(
            f"/api/tasks/{task_id}",
            headers={"X-Remote-User-Name": "alex"},
            json={"assigned_to": alex["id"]},
        )
        self.assertEqual(claim_resp.status, 200)
        claimed = (await claim_resp.json())["task"]
        self.assertEqual(claimed["assigned_to"], alex["id"])
        self.assertEqual(claimed["status"], "accepted")

        notifs = (await (await self.client.get("/api/notifications")).json())["notifications"]
        self.assertEqual(notifs[0]["member_id"], sam["id"])
        self.assertIn("took over", notifs[0]["message"].lower())

        # 6. Once Alex took over (created_by=alex, assigned_to=alex) and marked Done, Sam cannot delete Alex's task; Alex can
        await self.client.post(
            f"/api/tasks/{task_id}/action",
            headers={"X-Remote-User-Name": "alex"},
            json={"action": "done"},
        )
        del_blocked_other = await self.client.delete(
            f"/api/tasks/{task_id}",
            headers={"X-Remote-User-Name": "sam"},
        )
        self.assertEqual(del_blocked_other.status, 403)
        del_done_owner = await self.client.delete(
            f"/api/tasks/{task_id}",
            headers={"X-Remote-User-Name": "alex"},
        )
        self.assertEqual(del_done_owner.status, 200)

    async def test_parse_fallback_self_assignment(self) -> None:
        alex, sam = self._seed_two_parents()
        resp = await self.client.post(
            "/api/parse",
            headers={"X-Remote-User-Name": "alex"},
            json={"text": "Remind me to call the plumber tomorrow at 9am"},
        )
        self.assertEqual(resp.status, 200)
        data = await resp.json()
        self.assertEqual(data["assigned_to_id"], alex["id"])
        self.assertEqual(data["assigned_to_name"], "Alex")
        self.assertEqual(data["title"], "Call the plumber")
        self.assertTrue(data["due_at"].endswith("T09:00"))
        self.assertNotEqual(alex["id"], sam["id"])

    async def test_parse_fallback_extracts_member_date_time(self) -> None:
        alex, sam = self._seed_two_parents()
        resp = await self.client.post(
            "/api/parse",
            json={"text": "Pediatrician tomorrow at 3:30pm for Sam"},
        )
        self.assertEqual(resp.status, 200)
        data = await resp.json()
        self.assertEqual(data["parsed_by"], "fallback")
        self.assertEqual(data["assigned_to_id"], sam["id"])
        self.assertEqual(data["assigned_to_name"], "Sam")
        self.assertFalse(data["all_day"])
        self.assertTrue(data["due_at"].endswith("T15:30"))
        self.assertIn("Pediatrician", data["title"])
        self.assertIn("warning", data)
        # Ensure alex unused warning isn't raised
        self.assertNotEqual(alex["id"], sam["id"])

    async def test_parse_gemini_audio_and_text_mocked(self) -> None:
        alex, sam = self._seed_two_parents()
        gemini_cfg = AppConfig(
            gemini_api_key="fake-test-key",
            gemini_model="gemini-3.5-flash-lite",
        )
        fake_gemini_reply = _FakeResponse(
            200,
            {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "text": json.dumps(
                                        {
                                            "transcript": "Book dentist for Leo Friday at 2pm, it's for Sam",
                                            "title": "Book dentist for Leo",
                                            "assigned_to_name": "Sam",
                                            "due_date": "2026-12-25",
                                            "due_time": "14:00",
                                            "all_day": False,
                                            "notes": "Ask for afternoon slot",
                                            "location": "Bright Smile Dental",
                                        }
                                    )
                                }
                            ]
                        }
                    }
                ]
            },
        )
        sample_audio = "A" * 512
        fake_session = _FakeSession(fake_gemini_reply)
        parsed = await parse_capture(
            text=None,
            audio_base64=sample_audio,
            audio_mime="audio/webm;codecs=opus",
            members=[alex, sam],
            now_local=datetime(2026, 12, 23, 12, 0, tzinfo=ZoneInfo("Europe/London")),
            config=gemini_cfg,
            session=fake_session,  # type: ignore[arg-type]
            current_member_name="Alex",
        )
        self.assertEqual(parsed["parsed_by"], "gemini")
        self.assertEqual(parsed["model_used"], "gemini-3.5-flash-lite")
        self.assertEqual(parsed["assigned_to_id"], sam["id"])
        self.assertEqual(parsed["due_at"], "2026-12-25T14:00")
        self.assertEqual(parsed["location"], "Bright Smile Dental")
        # Confirm audio inline_data was included and mime stripped cleanly
        sent_parts = fake_session.calls[0]["json"]["contents"][0]["parts"]
        self.assertEqual(sent_parts[0]["inline_data"]["mime_type"], "audio/webm")
        self.assertEqual(sent_parts[0]["inline_data"]["data"], sample_audio)
        self.assertEqual(fake_session.calls[0]["headers"]["x-goog-api-key"], "fake-test-key")

    async def test_parse_gemini_fails_over_on_503(self) -> None:
        alex, sam = self._seed_two_parents()
        gemini_cfg = AppConfig(
            gemini_api_key="fake-test-key",
            gemini_model="gemini-3.5-flash-lite",
        )
        busy_503 = _FakeResponse(503, {"error": {"code": 503, "status": "UNAVAILABLE"}})
        ok_reply = _FakeResponse(
            200,
            {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "text": json.dumps(
                                        {
                                            "transcript": "Pick up milk for Sam",
                                            "title": "Pick up milk",
                                            "assigned_to_name": "Sam",
                                            "due_date": None,
                                            "due_time": None,
                                            "all_day": True,
                                            "notes": "",
                                            "location": "",
                                        }
                                    )
                                }
                            ]
                        }
                    }
                ]
            },
        )
        fake_session = _FakeSession([busy_503, ok_reply])
        parsed = await parse_capture(
            text="Pick up milk for Sam",
            audio_base64=None,
            audio_mime=None,
            members=[alex, sam],
            now_local=datetime(2026, 12, 23, 12, 0, tzinfo=ZoneInfo("Europe/London")),
            config=gemini_cfg,
            session=fake_session,  # type: ignore[arg-type]
        )
        self.assertEqual(parsed["parsed_by"], "gemini")
        self.assertEqual(parsed["model_used"], "gemini-flash-lite-latest")
        self.assertEqual(len(fake_session.calls), 2)
        self.assertIn("gemini-3.5-flash-lite", fake_session.calls[0]["url"])
        self.assertIn("gemini-flash-lite-latest", fake_session.calls[1]["url"])

    async def test_reminders_trigger_once_and_deduplicate(self) -> None:
        tz = ZoneInfo("Europe/London")
        db = Database(self.db_path)
        try:
            alex = db.create_member("Alex", morning_digest_time="07:30")
            sam = db.create_member("Sam", morning_digest_time="07:30")
            # Task due in 30 minutes (triggers morning digest + 1-hour reminder)
            db.create_task(
                title="School run",
                created_by=alex["id"],
                assigned_to=sam["id"],
                due_at="2026-12-23T08:30",
                all_day=False,
            )
            # Task due tomorrow (triggers evening reminder at 20:00)
            db.create_task(
                title="Put recycling out",
                created_by=alex["id"],
                assigned_to=sam["id"],
                due_at="2026-12-24",
                all_day=True,
            )
            ha = HAClient(self.config)

            # 08:00 check: digest + 1-hour reminder for Sam only
            counts_morning = await check_and_send_reminders(
                db, ha, datetime(2026, 12, 23, 8, 0, tzinfo=tz)
            )
            self.assertEqual(counts_morning, {"digest": 1, "evening": 0, "hour": 1})

            # Repeat check 1 minute later -> zero duplicates
            counts_repeat = await check_and_send_reminders(
                db, ha, datetime(2026, 12, 23, 8, 1, tzinfo=tz)
            )
            self.assertEqual(counts_repeat, {"digest": 0, "evening": 0, "hour": 0})

            # 20:05 check -> evening-before reminder for tomorrow's task
            counts_evening = await check_and_send_reminders(
                db, ha, datetime(2026, 12, 23, 20, 5, tzinfo=tz)
            )
            self.assertEqual(counts_evening, {"digest": 0, "evening": 1, "hour": 0})

            # Verify Alex (creator, not assignee) received ZERO reminders
            notifs = db.list_notifications()
            self.assertTrue(all(n["member_id"] == sam["id"] for n in notifs))
        finally:
            db.close()

    async def test_dev_gemini_settings_updates_env_without_exposing_key(self) -> None:
        fake_env = Path(self._tmpdir.name) / ".env"
        from app.config import save_local_dotenv_values as real_save

        def _write_temp(updates: dict[str, str], dotenv_path: Path | None = None) -> Path:
            return real_save(updates, dotenv_path=fake_env)

        secret = "test-secret-gemini-key-123"
        with patch("app.server.save_local_dotenv_values", side_effect=_write_temp):
            save_resp = await self.client.post(
                "/api/settings/gemini",
                json={"gemini_api_key": secret, "gemini_model": "gemini-3.5-flash-lite"},
            )
            self.assertEqual(save_resp.status, 200)
            save_text = await save_resp.text()
            save_data = json.loads(save_text)
            self.assertTrue(save_data["gemini_configured"])
            self.assertEqual(save_data["gemini_model"], "gemini-3.5-flash-lite")
            self.assertNotIn(secret, save_text)

            boot_resp = await self.client.get("/api/bootstrap")
            boot_text = await boot_resp.text()
            boot_data = json.loads(boot_text)
            self.assertTrue(boot_data["gemini_configured"])
            self.assertNotIn(secret, boot_text)

            self.assertTrue(fake_env.is_file())
            self.assertIn(f"GEMINI_API_KEY={secret}", fake_env.read_text(encoding="utf-8"))

            clear_resp = await self.client.post(
                "/api/settings/gemini",
                json={"clear_key": True},
            )
            self.assertEqual(clear_resp.status, 200)
            clear_data = await clear_resp.json()
            self.assertFalse(clear_data["gemini_configured"])
            self.assertNotIn("GEMINI_API_KEY=", fake_env.read_text(encoding="utf-8"))

    async def test_notifications_reconcile_with_live_task_state(self) -> None:
        tz = ZoneInfo("Europe/London")
        db = Database(self.db_path)
        try:
            alex = db.create_member("Alex", ha_user_name="alex")
            sam = db.create_member("Sam", ha_user_name="sam")
            task = db.create_task(
                title="Pick up birthday gift",
                created_by=alex["id"],
                assigned_to=sam["id"],
                due_at="2026-12-23T19:30",
                all_day=False,
                status="accepted",
            )
            # Legacy handoff notification with task_id=None for an already-accepted task
            db.log_notification(
                member_id=sam["id"],
                task_id=None,
                kind="handoff",
                title="Alex handed off a task",
                message="Pick up birthday gift",
                actions=[
                    {"action": f"SORTED_ACCEPT_{task['id']}", "title": "Accept"},
                    {"action": f"SORTED_DONE_{task['id']}", "title": "Done"},
                    {"action": f"SORTED_DECLINE_{task['id']}", "title": "Can't do it"},
                ],
            )
            # Reminder generated for an already-accepted task
            ha = HAClient(self.config)
            await check_and_send_reminders(db, ha, datetime(2026, 12, 23, 18, 31, tzinfo=tz))
        finally:
            db.close()

        notifs = (await (await self.client.get("/api/notifications")).json())["notifications"]
        handoff = next(n for n in notifs if n["kind"] == "handoff")
        self.assertTrue(handoff["handled"])
        self.assertEqual(handoff["actions"], [])
        self.assertEqual(handoff["resolved_label"], "Accepted")

        reminder = next(n for n in notifs if n["kind"] == "hour_reminder")
        self.assertFalse(reminder["handled"])
        action_titles = [a["title"] for a in reminder["actions"]]
        self.assertNotIn("Accept", action_titles)
        self.assertEqual(action_titles, ["Done", "Reschedule", "Can't do it"])

        # Mark task done -> reminder reconciles to handled/Done too
        done_resp = await self.client.post(
            f"/api/tasks/{task['id']}/action",
            headers={"X-Remote-User-Name": "sam"},
            json={"action": "done"},
        )
        self.assertEqual(done_resp.status, 200)

        notifs = (await (await self.client.get("/api/notifications")).json())["notifications"]
        reminder = next(n for n in notifs if n["kind"] == "hour_reminder")
        self.assertTrue(reminder["handled"])
        self.assertEqual(reminder["actions"], [])
        self.assertEqual(reminder["resolved_label"], "Done")

    async def test_reschedule_from_notification_reply_text_and_picker(self) -> None:
        alex, sam = self._seed_two_parents()
        create_resp = await self.client.post(
            "/api/tasks",
            headers={"X-Remote-User-Name": "alex"},
            json={
                "title": "Walk the dog",
                "assigned_to": sam["id"],
                "due_at": "2026-12-23T19:00",
                "all_day": False,
            },
        )
        task_id = (await create_resp.json())["task"]["id"]

        # 1. Reschedule using lock-screen reply text ("in 2 hours")
        reply_resp = await self.client.post(
            "/api/dev/notification-action",
            headers={"X-Remote-User-Name": "sam"},
            json={"action": f"SORTED_RESCHEDULE_{task_id}", "reply_text": "in 2 hours"},
        )
        self.assertEqual(reply_resp.status, 200)
        task = (await reply_resp.json())["task"]
        self.assertEqual(task["status"], "reschedule_requested")
        self.assertEqual(task["proposed_by"], sam["id"])
        self.assertIsNotNone(task["proposed_due_at"])

        notifs = (await (await self.client.get("/api/notifications")).json())["notifications"]
        update = next(n for n in notifs if n["kind"] == "status_update")
        self.assertEqual(update["member_id"], alex["id"])
        self.assertIn("suggested a new time", update["message"].lower())

        # 2. Reschedule using explicit date/time picker & note
        picker_resp = await self.client.post(
            "/api/dev/notification-action",
            headers={"X-Remote-User-Name": "sam"},
            json={
                "action": f"SORTED_RESCHEDULE_{task_id}",
                "proposed_due_at": "2026-12-26T11:00",
                "note": "After school run",
            },
        )
        self.assertEqual(picker_resp.status, 200)
        task = (await picker_resp.json())["task"]
        self.assertEqual(task["proposed_due_at"], "2026-12-26T11:00")
        self.assertEqual(task["status_note"], "After school run")

    async def test_ha_mode_ignores_member_override_header(self) -> None:
        ha_cfg = AppConfig(
            supervisor_token="fake-supervisor-token",
            timezone="Europe/London",
            data_dir=Path(self._tmpdir.name),
        )
        ha_db_path = Path(self._tmpdir.name) / "ha_sorted.db"
        ha_app = create_app(ha_cfg, db_path=ha_db_path, start_background_tasks=False)
        db = Database(ha_db_path)
        try:
            db.create_member("Alex", ha_user_name="alex")
            sam = db.create_member("Sam", ha_user_name="sam")
        finally:
            db.close()

        client = TestClient(TestServer(ha_app))
        await client.start_server()
        try:
            resp = await client.get(
                "/api/bootstrap",
                headers={
                    "X-Remote-User-Name": "alex",
                    "X-Sorted-Member-Id": str(sam["id"]),
                },
            )
            self.assertEqual(resp.status, 200)
            data = await resp.json()
            self.assertEqual(data["app_mode"], "ha")
            self.assertEqual(data["current_member"]["name"], "Alex")
            self.assertTrue(data["ingress_matched"])
            self.assertEqual(data["ingress_user"], "alex")
        finally:
            await client.close()

    async def test_ha_assist_capture_event_creates_and_hands_off_task(self) -> None:
        tz = ZoneInfo("Europe/London")
        db = Database(self.db_path)
        try:
            alex = db.create_member("Alex", ha_user_name="alex")
            sam = db.create_member("Sam", ha_user_name="sam")
            ha = HAClient(self.config)
            task = await ha.handle_assist_capture(
                {"text": "Book dentist tomorrow at 2pm for Sam", "created_by": "alex"},
                db,
                now_local=datetime(2026, 12, 23, 12, 0, tzinfo=tz),
            )
            self.assertIsNotNone(task)
            assert task is not None
            self.assertEqual(task["created_by"], alex["id"])
            self.assertEqual(task["assigned_to"], sam["id"])
            self.assertEqual(task["due_at"], "2026-12-24T14:00")
            self.assertEqual(task["status"], "pending")

            notifs = db.list_notifications()
            handoff = next(n for n in notifs if n["kind"] == "handoff")
            self.assertEqual(handoff["member_id"], sam["id"])
            confirm = next(n for n in notifs if n["title"] == "Sorted via Assist")
            self.assertEqual(confirm["member_id"], alex["id"])
            self.assertIn("Sam", confirm["message"])
        finally:
            db.close()

    async def test_notification_payload_includes_panel_click_action_and_url(self) -> None:
        class _MockGetResp:
            def __init__(self, status: int, payload: dict) -> None:
                self.status = status
                self._payload = payload

            async def json(self) -> dict:
                return self._payload

            async def text(self) -> str:
                return json.dumps(self._payload)

            async def __aenter__(self) -> _MockGetResp:
                return self

            async def __aexit__(self, *_args: object) -> None:
                return None

        class _MockHaSession:
            def __init__(self) -> None:
                self.posts: list[dict] = []

            def get(self, url: str, headers: dict, timeout: object = None) -> _MockGetResp:
                return _MockGetResp(200, {"data": {"slug": "abc12345_sorted"}})

            def post(self, url: str, headers: dict, json: dict, timeout: object = None) -> _MockGetResp:
                self.posts.append({"url": url, "json": json})
                return _MockGetResp(200, {})

        ha_cfg = AppConfig(supervisor_token="fake-token")
        mock_session = _MockHaSession()
        ha = HAClient(ha_cfg, session=mock_session)  # type: ignore[arg-type]
        path = await ha.resolve_panel_path()
        self.assertEqual(path, "/abc12345_sorted")

        db = Database(self.db_path)
        try:
            alex = db.create_member("Alex", notify_service="mobile_app_alex_phone")
            sam = db.create_member("Sam", notify_service="mobile_app_sam_phone")
            task = db.create_task(
                title="Check boiler",
                created_by=alex["id"],
                assigned_to=sam["id"],
            )
            await ha.send_task_handoff(db, task, sam, alex)
        finally:
            db.close()

        self.assertEqual(len(mock_session.posts), 1)
        data_block = mock_session.posts[0]["json"]["data"]
        self.assertEqual(data_block["clickAction"], "/abc12345_sorted")
        self.assertEqual(data_block["url"], "/abc12345_sorted")
        self.assertEqual(data_block["group"], "sorted")

    async def test_sse_broadcast_notifies_connected_clients_on_task_change(self) -> None:
        import asyncio
        from app.server import SUBSCRIBERS_KEY

        alex, sam = self._seed_two_parents()
        queue: asyncio.Queue[str | None] = asyncio.Queue(maxsize=4)
        self.app[SUBSCRIBERS_KEY].add(queue)
        try:
            resp = await self.client.post(
                "/api/tasks",
                headers={"X-Remote-User-Name": "alex"},
                json={"title": "Sync check", "assigned_to": sam["id"]},
            )
            self.assertEqual(resp.status, 201)
            msg = json.loads(queue.get_nowait())
            self.assertEqual(msg["type"], "refresh")
            self.assertEqual(msg["reason"], "task_created")
            self.assertNotEqual(alex["id"], sam["id"])
        finally:
            self.app[SUBSCRIBERS_KEY].discard(queue)

    async def test_approve_reschedule_from_notification_action(self) -> None:
        alex, sam = self._seed_two_parents()
        create_resp = await self.client.post(
            "/api/tasks",
            headers={"X-Remote-User-Name": "alex"},
            json={
                "title": "Take bins out",
                "assigned_to": sam["id"],
                "due_at": "2026-12-24T19:00",
                "all_day": False,
            },
        )
        task_id = (await create_resp.json())["task"]["id"]

        # Sam proposes a new time -> Alex gets an "Approve new time" notification button
        prop_resp = await self.client.post(
            f"/api/tasks/{task_id}/action",
            headers={"X-Remote-User-Name": "sam"},
            json={"action": "propose_reschedule", "proposed_due_at": "2026-12-24T21:00"},
        )
        self.assertEqual(prop_resp.status, 200)
        notifs = (await (await self.client.get("/api/notifications")).json())["notifications"]
        approve_notif = next(
            n
            for n in notifs
            if n["member_id"] == alex["id"]
            and any(a["action"] == f"SORTED_APPROVE_RESCHEDULE_{task_id}" for a in n["actions"])
        )
        self.assertFalse(approve_notif["handled"])

        # Sam cannot approve their own reschedule via notification action
        self_resp = await self.client.post(
            "/api/dev/notification-action",
            headers={"X-Remote-User-Name": "sam"},
            json={"action": f"SORTED_APPROVE_RESCHEDULE_{task_id}"},
        )
        self.assertEqual(self_resp.status, 403)

        # Alex approves directly from the notification
        ok_resp = await self.client.post(
            "/api/dev/notification-action",
            headers={"X-Remote-User-Name": "alex"},
            json={"action": f"SORTED_APPROVE_RESCHEDULE_{task_id}"},
        )
        self.assertEqual(ok_resp.status, 200)
        task = (await ok_resp.json())["task"]
        self.assertEqual(task["status"], "accepted")
        self.assertEqual(task["due_at"], "2026-12-24T21:00")

        # Approval notification is now reconciled as handled / Accepted
        notifs = (await (await self.client.get("/api/notifications")).json())["notifications"]
        updated_notif = next(n for n in notifs if n["id"] == approve_notif["id"])
        self.assertTrue(updated_notif["handled"])
        self.assertEqual(updated_notif["actions"], [])
        self.assertEqual(updated_notif["resolved_label"], "Accepted")

    async def test_activity_logs_record_actor_and_action(self) -> None:
        alex, sam = self._seed_two_parents()
        with self.assertLogs("sorted.activity", level="INFO") as captured:
            create_resp = await self.client.post(
                "/api/tasks",
                headers={"X-Remote-User-Name": "alex"},
                json={
                    "title": "Do the hampers",
                    "assigned_to": sam["id"],
                    "due_at": "2026-12-24T09:00",
                    "all_day": False,
                },
            )
            task_id = (await create_resp.json())["task"]["id"]

            await self.client.post(
                f"/api/tasks/{task_id}/action",
                headers={"X-Remote-User-Name": "sam"},
                json={"action": "propose_reschedule", "proposed_due_at": "2026-12-24T11:30"},
            )
            await self.client.post(
                f"/api/tasks/{task_id}/action",
                headers={"X-Remote-User-Name": "alex"},
                json={"action": "accept_reschedule"},
            )

        joined = "\n".join(captured.output)
        self.assertIn("created task", joined)
        self.assertIn("Do the hampers", joined)
        self.assertIn("action=propose_reschedule", joined)
        self.assertIn("2026-12-24T11:30", joined)
        self.assertIn("action=accept_reschedule", joined)
        self.assertIn(alex["name"], joined)
        self.assertIn(sam["name"], joined)

        # Approval notification includes the agreed date/time
        notifs = (await (await self.client.get("/api/notifications")).json())["notifications"]
        approved = next(
            n for n in notifs if "approved the new time" in n["message"].lower()
        )
        self.assertIn("2026-12-24 at 11:30", approved["message"])

    async def test_parse_rejects_empty_punctuation_and_empty_gemini_result(self) -> None:
        alex, sam = self._seed_two_parents()

        empty_resp = await self.client.post("/api/parse", json={"text": "   "})
        self.assertEqual(empty_resp.status, 400)

        punct_resp = await self.client.post("/api/parse", json={"text": "..."})
        self.assertEqual(punct_resp.status, 400)

        tiny_audio_resp = await self.client.post(
            "/api/parse",
            json={"audio_base64": "AAAA", "audio_mime": "audio/webm"},
        )
        self.assertEqual(tiny_audio_resp.status, 400)

        gemini_cfg = AppConfig(
            gemini_api_key="fake-test-key",
            gemini_model="gemini-flash-lite-latest",
        )
        empty_reply = _FakeResponse(
            200,
            {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "text": json.dumps(
                                        {
                                            "transcript": "",
                                            "title": "",
                                            "assigned_to_name": None,
                                            "due_date": None,
                                            "due_time": None,
                                            "all_day": True,
                                            "notes": "",
                                            "location": "",
                                        }
                                    )
                                }
                            ]
                        }
                    }
                ]
            },
        )
        fake_session = _FakeSession(empty_reply)
        with self.assertRaises(ValueError):
            await parse_capture(
                text=None,
                audio_base64="A" * 512,
                audio_mime="audio/webm",
                members=[alex, sam],
                now_local=datetime(2026, 12, 23, 12, 0, tzinfo=ZoneInfo("Europe/London")),
                config=gemini_cfg,
                session=fake_session,  # type: ignore[arg-type]
            )

    async def test_recurring_task_spawns_next_occurrence_and_parses_repeat(self) -> None:
        alex, sam = self._seed_two_parents()

        # Fallback parser detects weekly repeat
        parsed = await (
            await self.client.post(
                "/api/parse",
                headers={"X-Remote-User-Name": "alex"},
                json={"text": "Put recycling out every Wednesday at 8pm for Sam"},
            )
        ).json()
        self.assertEqual(parsed["recurrence"], "weekly")
        self.assertEqual(parsed["assigned_to_id"], sam["id"])
        self.assertTrue(parsed["due_at"].endswith("T20:00"))

        # Create a monthly task on Jan 31 -> completing it clamps next occurrence to Feb 28
        create_resp = await self.client.post(
            "/api/tasks",
            headers={"X-Remote-User-Name": "alex"},
            json={
                "title": "Pay nursery invoice",
                "assigned_to": sam["id"],
                "due_at": "2027-01-31T09:00",
                "all_day": False,
                "recurrence": "monthly",
            },
        )
        self.assertEqual(create_resp.status, 201)
        task_id = (await create_resp.json())["task"]["id"]

        done_resp = await self.client.post(
            f"/api/tasks/{task_id}/action",
            headers={"X-Remote-User-Name": "sam"},
            json={"action": "done"},
        )
        self.assertEqual(done_resp.status, 200)

        all_tasks = (await (await self.client.get("/api/tasks")).json())["tasks"]
        next_task = next(t for t in all_tasks if t["id"] != task_id)
        self.assertEqual(next_task["title"], "Pay nursery invoice")
        self.assertEqual(next_task["status"], "accepted")
        self.assertEqual(next_task["recurrence"], "monthly")
        self.assertEqual(next_task["due_at"], "2027-02-28T09:00")
        self.assertNotEqual(alex["id"], sam["id"])

    async def test_checklists_crud_toggle_reset_and_one_time_seed(self) -> None:
        db = Database(self.db_path)
        try:
            self.assertTrue(db.seed_default_checklists_if_needed())
            self.assertFalse(db.seed_default_checklists_if_needed())
            seeded = db.list_checklists()
            self.assertEqual(len(seeded), 2)
        finally:
            db.close()

        # Create checklist
        create_resp = await self.client.post(
            "/api/checklists",
            json={"title": "Weekend away", "icon": "🧳", "items": ["Passports", "Chargers"]},
        )
        self.assertEqual(create_resp.status, 201)
        cl = (await create_resp.json())["checklist"]
        cid = cl["id"]
        self.assertEqual(cl["total_count"], 2)
        self.assertEqual(cl["checked_count"], 0)

        # Add item & check one off
        add_resp = await self.client.post(f"/api/checklists/{cid}/items", json={"label": "Pyjamas"})
        self.assertEqual(add_resp.status, 201)
        item_id = (await add_resp.json())["item"]["id"]
        patch_resp = await self.client.patch(f"/api/checklist-items/{item_id}", json={"checked": True})
        self.assertEqual(patch_resp.status, 200)
        self.assertTrue((await patch_resp.json())["item"]["checked"])

        # Reset unchecks all items
        reset_resp = await self.client.post(f"/api/checklists/{cid}/reset")
        self.assertEqual(reset_resp.status, 200)
        self.assertEqual((await reset_resp.json())["checklist"]["checked_count"], 0)

        # Delete item & checklist
        self.assertEqual((await self.client.delete(f"/api/checklist-items/{item_id}")).status, 200)
        self.assertEqual((await self.client.delete(f"/api/checklists/{cid}")).status, 200)

    async def test_ha_sensor_sync_publishes_dashboard_entities(self) -> None:
        class _MockResp:
            status = 200

            async def __aenter__(self) -> _MockResp:
                return self

            async def __aexit__(self, *_args: object) -> None:
                return None

        class _MockSession:
            def __init__(self) -> None:
                self.posts: list[tuple[str, dict]] = []

            def post(self, url: str, headers: dict, json: dict, timeout: object = None) -> _MockResp:
                self.posts.append((url, json))
                return _MockResp()

        db = Database(self.db_path)
        try:
            alex = db.create_member("Alex Daniels")
            sam = db.create_member("Emma")
            db.create_task(
                title="Bins out",
                created_by=alex["id"],
                assigned_to=sam["id"],
                due_at="2026-12-24T20:00",
                all_day=False,
                recurrence="weekly",
            )
            db.create_task(
                title="Book MOT",
                created_by=sam["id"],
                assigned_to=alex["id"],
                due_at="2026-12-28",
                all_day=True,
            )
            mock_session = _MockSession()
            ha = HAClient(AppConfig(supervisor_token="fake-token"), session=mock_session)  # type: ignore[arg-type]
            await ha.sync_ha_sensors(db, datetime(2026, 12, 24, 9, 0, tzinfo=ZoneInfo("Europe/London")))
        finally:
            db.close()

        by_url = {url: body for url, body in mock_session.posts}
        today_sensor = next(v for k, v in by_url.items() if k.endswith("/states/sensor.sorted_tasks_today"))
        self.assertEqual(today_sensor["state"], 1)
        self.assertEqual(today_sensor["attributes"]["total_open"], 2)
        self.assertEqual(today_sensor["attributes"]["tasks"][0]["title"], "Bins out")
        emma_sensor = next(v for k, v in by_url.items() if k.endswith("/states/sensor.sorted_emma_tasks"))
        self.assertEqual(emma_sensor["state"], 1)
        alex_sensor = next(v for k, v in by_url.items() if k.endswith("/states/sensor.sorted_alex_daniels_tasks"))
        self.assertEqual(alex_sensor["state"], 1)
        meds_sensor = next(v for k, v in by_url.items() if k.endswith("/states/sensor.sorted_next_med_dose"))
        self.assertEqual(meds_sensor["state"], "No recent doses")
        self.assertEqual(meds_sensor["attributes"]["active_cooldown_count"], 0)

    async def test_kids_meds_cooldowns_cap_and_partner_notifications(self) -> None:
        alex, sam = self._seed_two_parents()

        # 1. Create a child via REST API
        kid_resp = await self.client.post(
            "/api/kids",
            headers={"X-Remote-User-Name": "alex"},
            json={"name": "Leo", "notes": "12kg"},
        )
        self.assertEqual(kid_resp.status, 201)
        kid = (await kid_resp.json())["kid"]

        # 2. Log a Calpol dose now -> Sam gets notified, Alex does not
        med_resp = await self.client.post(
            "/api/meds",
            headers={"X-Remote-User-Name": "alex"},
            json={
                "kid_id": kid["id"],
                "med_key": "calpol",
                "dose": "5ml",
                "notify_when_safe": True,
            },
        )
        self.assertEqual(med_resp.status, 201)
        meds_state = (await med_resp.json())["meds"]
        self.assertEqual(meds_state["active_cooldown_count"], 1)
        leo_state = meds_state["kids"][0]
        calpol_st = next(s for s in leo_state["statuses"] if s["med_key"] == "calpol")
        nurofen_st = next(s for s in leo_state["statuses"] if s["med_key"] == "nurofen")
        self.assertFalse(calpol_st["is_safe_now"])
        self.assertEqual(calpol_st["doses_24h"], 1)
        self.assertTrue(nurofen_st["is_safe_now"])

        notifs = (await (await self.client.get("/api/notifications")).json())["notifications"]
        med_notif = next(n for n in notifs if n["kind"] == "med_logged")
        self.assertEqual(med_notif["member_id"], sam["id"])
        self.assertIn("Calpol", med_notif["title"])
        self.assertIn("5ml", med_notif["message"])
        self.assertNotEqual(alex["id"], sam["id"])

        # 3. Verify 4/4 rolling 24h cap and 6h Nurofen interval directly on DB
        db = Database(self.db_path)
        try:
            base = datetime(2026, 12, 24, 18, 0, tzinfo=timezone.utc)
            kid2 = db.create_kid("Mia")
            for hrs_ago in (16, 12, 8, 5):
                db.log_med_dose(
                    kid_id=kid2["id"],
                    med_key="calpol",
                    dose="5ml",
                    given_at=(base - timedelta(hours=hrs_ago)).isoformat(),
                )
            # Nurofen given 3 hours ago -> still waiting (6h interval)
            db.log_med_dose(
                kid_id=kid2["id"],
                med_key="nurofen",
                dose="2.5ml",
                given_at=(base - timedelta(hours=3)).isoformat(),
            )
            state = db.get_meds_state(base)
            mia = next(k for k in state["kids"] if k["id"] == kid2["id"])
            mia_calpol = next(s for s in mia["statuses"] if s["med_key"] == "calpol")
            mia_nurofen = next(s for s in mia["statuses"] if s["med_key"] == "nurofen")
            # Last Calpol was 5h ago (>4h interval) BUT 4/4 doses in 24h -> cap reached until oldest (16h ago) + 24h = +8h
            self.assertTrue(mia_calpol["cap_reached"])
            self.assertFalse(mia_calpol["is_safe_now"])
            self.assertEqual(mia_calpol["doses_24h"], 4)
            self.assertEqual(mia_calpol["minutes_until_safe"], 8 * 60)
            self.assertFalse(mia_nurofen["is_safe_now"])
            self.assertEqual(mia_nurofen["minutes_until_safe"], 3 * 60)

            # 1 minute after oldest rolls off (8h + 1m later), Calpol becomes safe again
            later = base + timedelta(hours=8, minutes=1)
            mia_later = next(k for k in db.get_meds_state(later)["kids"] if k["id"] == kid2["id"])
            mia_calpol_later = next(s for s in mia_later["statuses"] if s["med_key"] == "calpol")
            self.assertFalse(mia_calpol_later["cap_reached"])
            self.assertTrue(mia_calpol_later["is_safe_now"])
            self.assertEqual(mia_calpol_later["doses_24h"], 3)
        finally:
            db.close()

        # 4. Verify delete endpoint works
        med_id = (await med_resp.json())["med_log"]["id"]
        self.assertEqual((await self.client.delete(f"/api/meds/{med_id}")).status, 200)

    async def test_temp_logging_fever_alert_and_med_reminder_dedupe(self) -> None:
        alex, sam = self._seed_two_parents()
        kid_resp = await self.client.post("/api/kids", json={"name": "Leo"})
        kid = (await kid_resp.json())["kid"]

        # Normal temp (37.2°C) does NOT alert partner
        t_normal = await self.client.post(
            "/api/temps",
            headers={"X-Remote-User-Name": "alex"},
            json={"kid_id": kid["id"], "temp_c": 37.2},
        )
        self.assertEqual(t_normal.status, 201)
        self.assertFalse((await t_normal.json())["temp_log"]["is_fever"])
        notifs = (await (await self.client.get("/api/notifications")).json())["notifications"]
        self.assertFalse(any(n["kind"] == "temp_alert" for n in notifs))

        # Fever (38.6°C) DOES alert the other parent (Sam)
        t_fever = await self.client.post(
            "/api/temps",
            headers={"X-Remote-User-Name": "alex"},
            json={"kid_id": kid["id"], "temp_c": 38.6, "notes": "Before bedtime"},
        )
        self.assertEqual(t_fever.status, 201)
        self.assertTrue((await t_fever.json())["temp_log"]["is_fever"])
        notifs = (await (await self.client.get("/api/notifications")).json())["notifications"]
        alerts = [n for n in notifs if n["kind"] == "temp_alert"]
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["member_id"], sam["id"])
        self.assertIn("38.6", alerts[0]["title"])
        self.assertNotEqual(alex["id"], sam["id"])

        # Reminder loop fires once when next dose is safe and ignores superseded doses
        db = Database(self.db_path)
        try:
            t0 = datetime(2026, 12, 24, 9, 0, tzinfo=ZoneInfo("Europe/London"))
            db.log_med_dose(
                kid_id=kid["id"],
                med_key="calpol",
                dose="5ml",
                given_at=t0.astimezone(timezone.utc).isoformat(),
                notify_when_safe=True,
            )
            ha = HAClient(self.config)
            # Superseded older dose -> latest dose still waiting at t0 + 2h
            sent_early = await check_and_send_med_reminders(db, ha, t0 + timedelta(hours=2))
            self.assertEqual(sent_early, 0)
            # At t0 + 4h 1m -> fires once for both parents
            sent_due = await check_and_send_med_reminders(db, ha, t0 + timedelta(hours=4, minutes=1))
            self.assertEqual(sent_due, 1)
            # Repeating immediately does NOT resend
            sent_dup = await check_and_send_med_reminders(db, ha, t0 + timedelta(hours=4, minutes=2))
            self.assertEqual(sent_dup, 0)
            safe_notifs = [n for n in db.list_notifications() if n["kind"] == "med_safe"]
            self.assertEqual(len(safe_notifs), 2)
        finally:
            db.close()

    async def test_parse_med_and_temp_vs_buy_calpol_task(self) -> None:
        self._seed_two_parents()
        kid_resp = await self.client.post("/api/kids", json={"name": "Leo"})
        kid = (await kid_resp.json())["kid"]

        # "Gave Leo 5ml Calpol at 9:15" -> med
        med_parsed = await (
            await self.client.post(
                "/api/parse",
                headers={"X-Remote-User-Name": "alex"},
                json={"text": "Gave Leo 5ml Calpol at 9:15"},
            )
        ).json()
        self.assertEqual(med_parsed["entry_type"], "med")
        self.assertEqual(med_parsed["kid_id"], kid["id"])
        self.assertEqual(med_parsed["med_key"], "calpol")
        self.assertEqual(med_parsed["dose"], "5ml")
        self.assertTrue(med_parsed["due_at"].endswith("T09:15"))

        # "Leo temp 38.4" -> temp
        temp_parsed = await (
            await self.client.post(
                "/api/parse",
                headers={"X-Remote-User-Name": "alex"},
                json={"text": "Leo temp 38.4"},
            )
        ).json()
        self.assertEqual(temp_parsed["entry_type"], "temp")
        self.assertEqual(temp_parsed["kid_id"], kid["id"])
        self.assertAlmostEqual(temp_parsed["temp_c"], 38.4)

        # "Buy Calpol from Boots tomorrow for Sam" -> stays a TASK!
        task_parsed = await (
            await self.client.post(
                "/api/parse",
                headers={"X-Remote-User-Name": "alex"},
                json={"text": "Buy Calpol from Boots tomorrow for Sam"},
            )
        ).json()
        self.assertEqual(task_parsed["entry_type"], "task")
        self.assertEqual(task_parsed["assigned_to_name"], "Sam")

        # Mocked Gemini med response
        gemini_cfg = AppConfig(gemini_api_key="fake-key", gemini_model="gemini-flash-lite-latest")
        med_reply = _FakeResponse(
            200,
            {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "text": json.dumps(
                                        {
                                            "entry_type": "med",
                                            "transcript": "Gave Leo 2.5ml Nurofen at 10:30",
                                            "title": "",
                                            "assigned_to_name": None,
                                            "kid_name": "Leo",
                                            "med_key": "nurofen",
                                            "med_name": "Nurofen (Ibuprofen)",
                                            "dose": "2.5ml",
                                            "temp_c": None,
                                            "due_date": "2026-12-24",
                                            "due_time": "10:30",
                                            "all_day": False,
                                            "recurrence": "",
                                            "notes": "",
                                            "location": "",
                                        }
                                    )
                                }
                            ]
                        }
                    }
                ]
            },
        )
        parsed_g = await parse_capture(
            text="Gave Leo 2.5ml Nurofen at 10:30",
            audio_base64=None,
            audio_mime=None,
            members=[],
            kids=[kid],
            now_local=datetime(2026, 12, 24, 11, 0, tzinfo=ZoneInfo("Europe/London")),
            config=gemini_cfg,
            session=_FakeSession(med_reply),  # type: ignore[arg-type]
        )
        self.assertEqual(parsed_g["entry_type"], "med")
        self.assertEqual(parsed_g["kid_id"], kid["id"])
        self.assertEqual(parsed_g["med_key"], "nurofen")
        self.assertEqual(parsed_g["dose"], "2.5ml")
        self.assertEqual(parsed_g["due_at"], "2026-12-24T10:30")

    async def test_ha_sensor_sync_reports_active_med_cooldown(self) -> None:
        class _MockResp:
            status = 200

            async def __aenter__(self) -> _MockResp:
                return self

            async def __aexit__(self, *_args: object) -> None:
                return None

        class _MockSession:
            def __init__(self) -> None:
                self.posts: list[tuple[str, dict]] = []

            def post(self, url: str, headers: dict, json: dict, timeout: object = None) -> _MockResp:
                self.posts.append((url, json))
                return _MockResp()

        db = Database(self.db_path)
        try:
            leo = db.create_kid("Leo")
            now_local = datetime(2026, 12, 24, 10, 0, tzinfo=ZoneInfo("Europe/London"))
            db.log_med_dose(
                kid_id=leo["id"],
                med_key="calpol",
                dose="5ml",
                given_at=(now_local - timedelta(hours=1)).astimezone(timezone.utc).isoformat(),
            )
            db.log_temp(
                kid_id=leo["id"],
                temp_c=38.3,
                measured_at=now_local.astimezone(timezone.utc).isoformat(),
            )
            mock_session = _MockSession()
            ha = HAClient(AppConfig(supervisor_token="fake-token"), session=mock_session)  # type: ignore[arg-type]
            await ha.sync_ha_sensors(db, now_local)
        finally:
            db.close()

        by_url = {url: body for url, body in mock_session.posts}
        med_sensor = next(v for k, v in by_url.items() if k.endswith("/states/sensor.sorted_next_med_dose"))
        self.assertEqual(med_sensor["state"], "13:00")
        self.assertEqual(med_sensor["attributes"]["active_cooldown_count"], 1)
        self.assertEqual(med_sensor["attributes"]["latest_temps"][0]["temp_c"], 38.3)
        self.assertTrue(med_sensor["attributes"]["latest_temps"][0]["is_fever"])

    def test_gemini_response_schema_has_no_empty_enum_values(self) -> None:
        from app.llm import RESPONSE_SCHEMA

        def _check(node: object, path: str = "root") -> None:
            if isinstance(node, dict):
                if "enum" in node:
                    for val in node["enum"]:
                        self.assertNotEqual(val, "", f"Empty enum value at {path}")
                for k, v in node.items():
                    _check(v, f"{path}.{k}")
            elif isinstance(node, list):
                for idx, item in enumerate(node):
                    _check(item, f"{path}[{idx}]")

        _check(RESPONSE_SCHEMA)

    async def test_gemini_none_enums_normalize_to_empty_strings(self) -> None:
        gemini_cfg = AppConfig(gemini_api_key="fake-key", gemini_model="gemini-flash-lite-latest")
        reply = _FakeResponse(
            200,
            {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "text": json.dumps(
                                        {
                                            "entry_type": "task",
                                            "transcript": "Load up car",
                                            "title": "Load up car",
                                            "assigned_to_name": None,
                                            "kid_name": None,
                                            "med_key": "none",
                                            "med_name": "",
                                            "dose": "",
                                            "temp_c": None,
                                            "due_date": None,
                                            "due_time": None,
                                            "all_day": True,
                                            "recurrence": "none",
                                            "notes": "",
                                            "location": "",
                                        }
                                    )
                                }
                            ]
                        }
                    }
                ]
            },
        )
        parsed = await parse_capture(
            text="Load up car",
            audio_base64=None,
            audio_mime=None,
            members=[],
            now_local=datetime(2026, 12, 24, 12, 0, tzinfo=ZoneInfo("Europe/London")),
            config=gemini_cfg,
            session=_FakeSession(reply),  # type: ignore[arg-type]
        )
        self.assertEqual(parsed["parsed_by"], "gemini")
        self.assertEqual(parsed["recurrence"], "")
        self.assertEqual(parsed["med_key"], "")

    async def test_parse_splits_multiple_tasks_fallback_and_keeps_combined_errand(self) -> None:
        alex, sam = self._seed_two_parents()

        # Combined errand must stay 1 task
        single_resp = await self.client.post(
            "/api/parse",
            headers={"X-Remote-User-Name": "alex"},
            json={"text": "Buy milk and nappies tomorrow for Sam"},
        )
        self.assertEqual(single_resp.status, 200)
        single = await single_resp.json()
        self.assertEqual(len(single["items"]), 1)
        self.assertIn("milk and nappies", single["items"][0]["title"].lower())
        self.assertEqual(single["items"][0]["assigned_to_id"], sam["id"])

        # Two separate assignments/times must split into 2 tasks
        split_resp = await self.client.post(
            "/api/parse",
            headers={"X-Remote-User-Name": "alex"},
            json={"text": "Put the bins out tonight at 8pm for Alex and book the dentist tomorrow at 2pm for Sam"},
        )
        self.assertEqual(split_resp.status, 200)
        split_data = await split_resp.json()
        self.assertEqual(len(split_data["items"]), 2)
        first, second = split_data["items"]
        self.assertEqual(first["assigned_to_id"], alex["id"])
        self.assertTrue(first["due_at"].endswith("T20:00"))
        self.assertEqual(second["assigned_to_id"], sam["id"])
        self.assertTrue(second["due_at"].endswith("T14:00"))

    async def test_parse_gemini_multi_item_split_mocked(self) -> None:
        alex, sam = self._seed_two_parents()
        gemini_cfg = AppConfig(gemini_api_key="fake-key", gemini_model="gemini-flash-lite-latest")
        reply = _FakeResponse(
            200,
            {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "text": json.dumps(
                                        {
                                            "transcript": "Alex put bins out at 8pm and Sam book dentist tomorrow at 2pm",
                                            "items": [
                                                {
                                                    "entry_type": "task",
                                                    "title": "Put bins out",
                                                    "assigned_to_name": "Alex",
                                                    "kid_name": None,
                                                    "med_key": "none",
                                                    "med_name": "",
                                                    "dose": "",
                                                    "temp_c": None,
                                                    "due_date": "2026-12-24",
                                                    "due_time": "20:00",
                                                    "all_day": False,
                                                    "recurrence": "none",
                                                    "notes": "",
                                                    "location": "",
                                                },
                                                {
                                                    "entry_type": "task",
                                                    "title": "Book dentist",
                                                    "assigned_to_name": "Sam",
                                                    "kid_name": None,
                                                    "med_key": "none",
                                                    "med_name": "",
                                                    "dose": "",
                                                    "temp_c": None,
                                                    "due_date": "2026-12-25",
                                                    "due_time": "14:00",
                                                    "all_day": False,
                                                    "recurrence": "none",
                                                    "notes": "",
                                                    "location": "",
                                                },
                                            ],
                                        }
                                    )
                                }
                            ]
                        }
                    }
                ]
            },
        )
        parsed = await parse_capture(
            text="Alex put bins out at 8pm and Sam book dentist tomorrow at 2pm",
            audio_base64=None,
            audio_mime=None,
            members=[alex, sam],
            now_local=datetime(2026, 12, 24, 12, 0, tzinfo=ZoneInfo("Europe/London")),
            config=gemini_cfg,
            session=_FakeSession(reply),  # type: ignore[arg-type]
        )
        self.assertEqual(parsed["parsed_by"], "gemini")
        self.assertEqual(len(parsed["items"]), 2)
        self.assertEqual(parsed["items"][0]["assigned_to_id"], alex["id"])
        self.assertEqual(parsed["items"][0]["due_at"], "2026-12-24T20:00")
        self.assertEqual(parsed["items"][1]["assigned_to_id"], sam["id"])
        self.assertEqual(parsed["items"][1]["due_at"], "2026-12-25T14:00")

    async def test_ha_assist_capture_creates_multiple_split_tasks(self) -> None:
        tz = ZoneInfo("Europe/London")
        db = Database(self.db_path)
        try:
            alex = db.create_member("Alex", ha_user_name="alex")
            sam = db.create_member("Sam", ha_user_name="sam")
            ha = HAClient(self.config)
            first = await ha.handle_assist_capture(
                {
                    "text": "Put bins out at 8pm for Alex and book dentist tomorrow at 2pm for Sam",
                    "created_by": "alex",
                },
                db,
                now_local=datetime(2026, 12, 24, 12, 0, tzinfo=tz),
            )
            self.assertIsNotNone(first)
            all_tasks = db.list_tasks()
            self.assertEqual(len(all_tasks), 2)
            assignees = {t["assigned_to"] for t in all_tasks}
            self.assertEqual(assignees, {alex["id"], sam["id"]})
            notifs = db.list_notifications()
            confirm = next(n for n in notifs if n["title"] == "Sorted via Assist")
            self.assertIn("Added 2 tasks", confirm["message"])
        finally:
            db.close()

    async def test_assignee_can_set_time_on_anytime_shared_task_directly_and_notifies_creator(self) -> None:
        alex, sam = self._seed_two_parents()

        # 1. Alex creates an Anytime task for Sam (pending, due_at=None)
        create_resp = await self.client.post(
            "/api/tasks",
            headers={"X-Remote-User-Name": "alex"},
            json={"title": "Sort out loft boxes", "assigned_to": sam["id"]},
        )
        self.assertEqual(create_resp.status, 201)
        task_id = (await create_resp.json())["task"]["id"]

        # 2. Sam sets a time directly via propose_reschedule -> accepted immediately, Alex notified without approval button
        set_resp = await self.client.post(
            f"/api/tasks/{task_id}/action",
            headers={"X-Remote-User-Name": "sam"},
            json={"action": "propose_reschedule", "proposed_due_at": "2026-12-26T10:00"},
        )
        self.assertEqual(set_resp.status, 200)
        task = (await set_resp.json())["task"]
        self.assertEqual(task["status"], "accepted")
        self.assertEqual(task["due_at"], "2026-12-26T10:00")
        self.assertIsNone(task["proposed_due_at"])

        notifs = (await (await self.client.get("/api/notifications")).json())["notifications"]
        set_notif = next(n for n in notifs if n["kind"] == "status_update" and n["task_id"] == task_id)
        self.assertEqual(set_notif["member_id"], alex["id"])
        self.assertIn("set a time for", set_notif["message"].lower())
        self.assertIn("2026-12-26 at 10:00", set_notif["message"])
        self.assertEqual(set_notif["actions"], [])

        # 3. Now that due_at IS set, another reschedule by Sam requires Alex's approval
        resched_resp = await self.client.post(
            f"/api/tasks/{task_id}/action",
            headers={"X-Remote-User-Name": "sam"},
            json={"action": "propose_reschedule", "proposed_due_at": "2026-12-26T15:00"},
        )
        self.assertEqual(resched_resp.status, 200)
        self.assertEqual((await resched_resp.json())["task"]["status"], "reschedule_requested")

        # 4. On a second Anytime task for Sam, Sam can set time via Edit (PATCH) while Alex (creator) cannot bypass Reschedule
        create_resp2 = await self.client.post(
            "/api/tasks",
            headers={"X-Remote-User-Name": "alex"},
            json={"title": "Book car service", "assigned_to": sam["id"]},
        )
        task_id2 = (await create_resp2.json())["task"]["id"]

        blocked_creator = await self.client.patch(
            f"/api/tasks/{task_id2}",
            headers={"X-Remote-User-Name": "alex"},
            json={"due_at": "2026-12-27T09:00"},
        )
        self.assertEqual(blocked_creator.status, 400)

        sam_edit = await self.client.patch(
            f"/api/tasks/{task_id2}",
            headers={"X-Remote-User-Name": "sam"},
            json={"due_at": "2026-12-27T09:00", "all_day": False},
        )
        self.assertEqual(sam_edit.status, 200)
        edited = (await sam_edit.json())["task"]
        self.assertEqual(edited["status"], "accepted")
        self.assertEqual(edited["due_at"], "2026-12-27T09:00")

        notifs2 = (await (await self.client.get("/api/notifications")).json())["notifications"]
        upd = next(n for n in notifs2 if n["kind"] == "task_updated" and n["task_id"] == task_id2)
        self.assertEqual(upd["member_id"], alex["id"])

    async def test_cannot_delete_edit_or_act_on_other_parents_personal_task(self) -> None:
        alex, sam = self._seed_two_parents()

        # 1. Sam creates a personal task (created_by=Sam, assigned_to=Sam)
        create_resp = await self.client.post(
            "/api/tasks",
            headers={"X-Remote-User-Name": "sam"},
            json={"title": "Sam personal errand", "assigned_to": sam["id"]},
        )
        self.assertEqual(create_resp.status, 201)
        task_id = (await create_resp.json())["task"]["id"]

        # 2. Alex cannot delete, edit, or reschedule Sam's personal task
        self.assertEqual(
            (await self.client.delete(f"/api/tasks/{task_id}", headers={"X-Remote-User-Name": "alex"})).status,
            403,
        )
        self.assertEqual(
            (
                await self.client.patch(
                    f"/api/tasks/{task_id}",
                    headers={"X-Remote-User-Name": "alex"},
                    json={"title": "Hijacked"},
                )
            ).status,
            403,
        )
        self.assertEqual(
            (
                await self.client.post(
                    f"/api/tasks/{task_id}/action",
                    headers={"X-Remote-User-Name": "alex"},
                    json={"action": "propose_reschedule", "proposed_due_at": "2026-12-27T10:00"},
                )
            ).status,
            403,
        )

        # 3. Any parent CAN mark Sam's personal task done -> Sam gets notified, Alex still cannot delete or reopen; Sam can delete
        self.assertEqual(
            (
                await self.client.post(
                    f"/api/tasks/{task_id}/action",
                    headers={"X-Remote-User-Name": "alex"},
                    json={"action": "done"},
                )
            ).status,
            200,
        )
        notifs = (await (await self.client.get("/api/notifications")).json())["notifications"]
        done_notif = next(n for n in notifs if n["kind"] == "status_update" and n["task_id"] == task_id)
        self.assertEqual(done_notif["member_id"], sam["id"])
        self.assertIn("completed", done_notif["message"].lower())
        self.assertEqual(
            (await self.client.delete(f"/api/tasks/{task_id}", headers={"X-Remote-User-Name": "alex"})).status,
            403,
        )
        self.assertEqual(
            (
                await self.client.post(
                    f"/api/tasks/{task_id}/action",
                    headers={"X-Remote-User-Name": "alex"},
                    json={"action": "reopen"},
                )
            ).status,
            403,
        )
        self.assertEqual(
            (await self.client.delete(f"/api/tasks/{task_id}", headers={"X-Remote-User-Name": "sam"})).status,
            200,
        )

        # 4. On a shared task (Alex -> Sam) marked done, either participant can delete it
        shared_resp = await self.client.post(
            "/api/tasks",
            headers={"X-Remote-User-Name": "alex"},
            json={"title": "Shared done task", "assigned_to": sam["id"]},
        )
        shared_id = (await shared_resp.json())["task"]["id"]
        self.assertEqual(
            (
                await self.client.post(
                    f"/api/tasks/{shared_id}/action",
                    headers={"X-Remote-User-Name": "sam"},
                    json={"action": "done"},
                )
            ).status,
            200,
        )
        self.assertEqual(
            (await self.client.delete(f"/api/tasks/{shared_id}", headers={"X-Remote-User-Name": "sam"})).status,
            200,
        )
        self.assertNotEqual(alex["id"], sam["id"])

    def test_frontend_uses_only_relative_paths_for_ha_ingress(self) -> None:
        index_html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
        app_js = (STATIC_DIR / "app.js").read_text(encoding="utf-8")

        self.assertIsNone(
            re.search(r'(?:href|src)\s*=\s*["\']/(?:static|api)/', index_html),
            "index.html must use relative URLs (no leading '/') for HA Ingress.",
        )
        self.assertIsNone(
            re.search(r'\bapi\(\s*["\']/', app_js),
            "app.js API calls must be relative (no leading '/') for HA Ingress.",
        )
        self.assertIn('href="static/style.css', index_html)
        self.assertIn('src="static/app.js', index_html)


if __name__ == "__main__":
    unittest.main()
