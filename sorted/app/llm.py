"""Free Google Gemini API voice/text parser with graceful local fallback."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime, timedelta
from typing import Any

import aiohttp

from .config import AppConfig

logger = logging.getLogger("sorted.llm")

GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"
FALLBACK_GEMINI_MODELS = (
    "gemini-flash-lite-latest",
    "gemini-2.5-flash-lite",
    "gemini-flash-latest",
    "gemini-3.5-flash-lite",
)

WEEKDAY_MAP = {
    "monday": 0,
    "mon": 0,
    "tuesday": 1,
    "tue": 1,
    "tues": 1,
    "wednesday": 2,
    "wed": 2,
    "thursday": 3,
    "thu": 3,
    "thurs": 3,
    "friday": 4,
    "fri": 4,
    "saturday": 5,
    "sat": 5,
    "sunday": 6,
    "sun": 6,
}

TIME_RE = re.compile(
    r"\b(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\b",
    re.IGNORECASE,
)

ITEM_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "entry_type": {"type": "STRING", "enum": ["task", "med", "temp"]},
        "title": {"type": "STRING"},
        "assigned_to_name": {"type": "STRING", "nullable": True},
        "kid_name": {"type": "STRING", "nullable": True},
        "med_key": {"type": "STRING", "enum": ["none", "calpol", "nurofen", "custom"]},
        "med_name": {"type": "STRING"},
        "dose": {"type": "STRING"},
        "temp_c": {"type": "NUMBER", "nullable": True},
        "due_date": {"type": "STRING", "nullable": True},
        "due_time": {"type": "STRING", "nullable": True},
        "all_day": {"type": "BOOLEAN"},
        "recurrence": {"type": "STRING", "enum": ["none", "daily", "weekdays", "weekly", "monthly"]},
        "notes": {"type": "STRING"},
        "location": {"type": "STRING"},
    },
    "required": ["entry_type", "title", "all_day", "recurrence", "notes", "location"],
}

RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "transcript": {"type": "STRING"},
        "items": {
            "type": "ARRAY",
            "items": ITEM_SCHEMA,
        },
    },
    "required": ["transcript", "items"],
}


def _match_member(
    name_candidate: str | None,
    members: list[dict[str, Any]],
) -> dict[str, Any] | None:
    if not name_candidate:
        return None
    target = name_candidate.strip().lower()
    if not target:
        return None
    for member in members:
        if member["name"].strip().lower() == target:
            return member
    for member in members:
        first = member["name"].strip().split()[0].lower()
        if first == target or target in member["name"].strip().lower():
            return member
    return None


def _combine_due(due_date: str | None, due_time: str | None, all_day: bool) -> tuple[str | None, bool]:
    clean_date = (due_date or "").strip()
    clean_time = (due_time or "").strip()
    if not clean_date:
        return None, all_day
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", clean_date):
        return None, all_day
    if all_day or not clean_time:
        return clean_date, True
    m = re.match(r"^(\d{1,2}):(\d{2})", clean_time)
    if not m:
        return clean_date, True
    hh, mm = int(m.group(1)), int(m.group(2))
    if 0 <= hh <= 23 and 0 <= mm <= 59:
        return f"{clean_date}T{hh:02d}:{mm:02d}", False
    return clean_date, True


def _extract_time(working: str) -> tuple[str | None, str]:
    for match in TIME_RE.finditer(working):
        full = match.group(0)
        hour_s, min_s, ampm = match.groups()
        has_colon = min_s is not None
        has_ampm = ampm is not None
        has_at = full.lower().strip().startswith("at ")
        if not (has_colon or has_ampm or has_at):
            continue
        hour = int(hour_s)
        minute = int(min_s or 0)
        if ampm:
            ap = ampm.lower()
            if ap == "pm" and hour < 12:
                hour += 12
            elif ap == "am" and hour == 12:
                hour = 0
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return f"{hour:02d}:{minute:02d}", (working[: match.start()] + " " + working[match.end() :])
    return None, working


def _match_kid(name_candidate: str | None, kids: list[dict[str, Any]] | None) -> dict[str, Any] | None:
    if not kids:
        return None
    if not name_candidate:
        return None
    return _match_member(name_candidate, kids)


def _find_kid_in_text(text: str, kids: list[dict[str, Any]] | None) -> dict[str, Any] | None:
    if not kids:
        return None
    for kid in kids:
        first = re.escape(kid["name"].split()[0])
        if re.search(rf"\b{first}\b", text, re.IGNORECASE):
            return kid
    return None


def _has_member_cue(text: str, members: list[dict[str, Any]]) -> bool:
    for member in members:
        first = re.escape(member["name"].split()[0])
        if re.search(
            rf"\b(?:for|to|ask|assign(?:ed)?\s+to)\s+{first}\b|^{first}\b",
            text.strip(),
            re.IGNORECASE,
        ):
            return True
    return bool(re.search(r"\b(?:remind\s+me|for\s+me|i\s+need\s+to|i\s+should|i\s+must)\b", text, re.IGNORECASE))


def _has_datetime_cue(text: str) -> bool:
    if re.search(
        r"\b(?:today|tonight|tomorrow|\d{4}-\d{2}-\d{2}|in\s+\d+\s*(?:min|hr|hour))",
        text,
        re.IGNORECASE,
    ):
        return True
    if any(re.search(rf"\b{w}\b", text, re.IGNORECASE) for w in WEEKDAY_MAP):
        return True
    t, _ = _extract_time(text)
    return t is not None


def _is_med_or_temp_clause(text: str) -> bool:
    if re.search(r"\b(?:temp(?:erature)?|fever)\b", text, re.IGNORECASE) and re.search(
        r"\b(3[4-9](?:\.\d)?|4[0-2](?:\.\d)?)\b", text
    ):
        return True
    return bool(
        re.search(r"\b(?:gave|given|had|took|dosed)\b", text, re.IGNORECASE)
        and re.search(r"\b(calpol|paracetamol|nurofen|ibuprofen)\b", text, re.IGNORECASE)
    )


def _split_fallback_clauses(raw: str, members: list[dict[str, Any]]) -> list[str]:
    """Split a multi-task utterance only when clauses look like independent items."""
    hard_parts = [p.strip() for p in re.split(r"[;\n]+", raw) if p.strip()]
    clauses: list[str] = []
    for part in hard_parts:
        pieces = [p.strip(" ,") for p in re.split(r",?\s+\band\b\s+", part, flags=re.IGNORECASE) if p.strip(" ,")]
        if len(pieces) <= 1:
            clauses.append(part)
            continue
        merged: list[str] = [pieces[0]]
        for nxt in pieces[1:]:
            prev = merged[-1]
            separate = (
                (_has_member_cue(nxt, members) and (_has_member_cue(prev, members) or _has_datetime_cue(prev)))
                or (_has_datetime_cue(prev) and _has_datetime_cue(nxt))
                or _is_med_or_temp_clause(prev)
                or _is_med_or_temp_clause(nxt)
            )
            if separate:
                merged.append(nxt)
            else:
                merged[-1] = f"{prev} and {nxt}"
        clauses.extend(merged)
    return [c for c in clauses if c]


def _fallback_parse_single(
    text: str,
    members: list[dict[str, Any]],
    now_local: datetime,
    *,
    current_member: dict[str, Any] | None = None,
    kids: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    raw = (text or "").strip()
    working = raw

    # 0a. Detect temperature log ("Leo temp 38.4", "temperature is 38.2°C at 9:15")
    temp_keyword = re.search(r"\b(?:temp(?:erature)?|fever)\b", raw, re.IGNORECASE)
    temp_val_match = re.search(r"\b(3[4-9](?:\.\d)?|4[0-2](?:\.\d)?)\s*(?:°\s*c|deg(?:rees?)?\s*c?)?\b", raw, re.IGNORECASE)
    if temp_keyword and temp_val_match:
        temp_c = round(float(temp_val_match.group(1)), 1)
        matched_kid = _find_kid_in_text(raw, kids)
        due_time, _ = _extract_time(raw)
        due_at, all_day = _combine_due(
            now_local.date().isoformat() if due_time else None,
            due_time,
            all_day=(due_time is None),
        )
        return {
            "entry_type": "temp",
            "transcript": raw,
            "title": f"{matched_kid['name'] + ' ' if matched_kid else ''}temp {temp_c:.1f}°C",
            "assigned_to_id": None,
            "assigned_to_name": None,
            "kid_id": matched_kid["id"] if matched_kid else None,
            "kid_name": matched_kid["name"] if matched_kid else None,
            "med_key": "",
            "med_name": "",
            "dose": "",
            "temp_c": temp_c,
            "due_at": due_at,
            "all_day": all_day,
            "recurrence": "",
            "notes": "",
            "location": "",
            "parsed_by": "fallback",
        }

    # 0b. Detect given medicine ("Gave Leo 5ml Calpol at 9:15" — NOT "Buy Calpol")
    gave_match = re.search(r"\b(?:gave|given|had|took|dosed)\b", raw, re.IGNORECASE)
    med_match = re.search(r"\b(calpol|paracetamol|nurofen|ibuprofen)\b", raw, re.IGNORECASE)
    if gave_match and med_match:
        word = med_match.group(1).lower()
        if word in ("calpol", "paracetamol"):
            med_key = "calpol"
            med_name = "Calpol (Paracetamol)"
        else:
            med_key = "nurofen"
            med_name = "Nurofen (Ibuprofen)"
        dose_match = re.search(r"\b(\d+(?:\.\d+)?\s*(?:ml|mg|drops?|sachets?|tablets?))\b", raw, re.IGNORECASE)
        dose_str = re.sub(r"\s+", "", dose_match.group(1)).lower() if dose_match else ""
        matched_kid = _find_kid_in_text(raw, kids)
        due_time, _ = _extract_time(raw)
        due_at, all_day = _combine_due(
            now_local.date().isoformat() if due_time else None,
            due_time,
            all_day=(due_time is None),
        )
        return {
            "entry_type": "med",
            "transcript": raw,
            "title": f"{matched_kid['name'] + ': ' if matched_kid else ''}{med_name}{(' ' + dose_str) if dose_str else ''}",
            "assigned_to_id": None,
            "assigned_to_name": None,
            "kid_id": matched_kid["id"] if matched_kid else None,
            "kid_name": matched_kid["name"] if matched_kid else None,
            "med_key": med_key,
            "med_name": med_name,
            "dose": dose_str,
            "temp_c": None,
            "due_at": due_at,
            "all_day": all_day,
            "recurrence": "",
            "notes": "",
            "location": "",
            "parsed_by": "fallback",
        }

    assigned_member: dict[str, Any] | None = None

    # 1. Detect assignee ("for Sam", "Sam:", "ask Sam to ...")
    for member in members:
        name = re.escape(member["name"].split()[0])
        patterns = [
            rf"\b(?:for|to|assign(?:ed)?\s+to)\s+{name}\b",
            rf"^{name}\s*[:,\-]\s*",
            rf"\bask\s+{name}\s+to\b",
        ]
        for pat in patterns:
            if re.search(pat, working, re.IGNORECASE):
                assigned_member = member
                working = re.sub(pat, " ", working, count=1, flags=re.IGNORECASE)
                break
        if assigned_member:
            break

    # Detect self-assignment ("remind me to ...", "for me", "I need to ...")
    if not assigned_member and current_member:
        self_patterns = [
            r"\bremind\s+me\s+(?:to\s+)?",
            r"\bfor\s+me\b",
            r"\b(?:i\s+need\s+to|i\s+should|i\s+must)\b",
        ]
        for pat in self_patterns:
            if re.search(pat, working, re.IGNORECASE):
                assigned_member = current_member
                working = re.sub(pat, " ", working, count=1, flags=re.IGNORECASE)
                break

    # Detect recurrence ("every day", "weekdays", "every week", "every wednesday", "monthly")
    recurrence = ""
    if re.search(r"\bevery\s+weekday(?:s)?\b|\bweekdays\b", working, re.IGNORECASE):
        recurrence = "weekdays"
        working = re.sub(r"\bevery\s+weekday(?:s)?\b|\bweekdays\b", " ", working, flags=re.IGNORECASE)
    elif re.search(r"\bevery\s+day\b|\bdaily\b", working, re.IGNORECASE):
        recurrence = "daily"
        working = re.sub(r"\bevery\s+day\b|\bdaily\b", " ", working, flags=re.IGNORECASE)
    elif re.search(r"\bevery\s+month\b|\bmonthly\b", working, re.IGNORECASE):
        recurrence = "monthly"
        working = re.sub(r"\bevery\s+month\b|\bmonthly\b", " ", working, flags=re.IGNORECASE)
    elif re.search(r"\bevery\s+week\b|\bweekly\b", working, re.IGNORECASE):
        recurrence = "weekly"
        working = re.sub(r"\bevery\s+week\b|\bweekly\b", " ", working, flags=re.IGNORECASE)
    else:
        for word in WEEKDAY_MAP:
            pat = rf"\bevery\s+{word}\b"
            if re.search(pat, working, re.IGNORECASE):
                recurrence = "weekly"
                working = re.sub(pat, f" {word} ", working, count=1, flags=re.IGNORECASE)
                break

    # 2. Detect relative duration ("in 30 mins", "in 2 hours") or relative date
    due_date: str | None = None
    due_time: str | None = None
    today = now_local.date()

    rel_match = re.search(
        r"\bin\s+(\d+)\s*(min(?:ute)?s?|hr?s?|hours?)\b",
        working,
        re.IGNORECASE,
    )
    if rel_match:
        amount = int(rel_match.group(1))
        unit = rel_match.group(2).lower()
        target_dt = now_local + (
            timedelta(minutes=amount) if unit.startswith("min") else timedelta(hours=amount)
        )
        due_date = target_dt.date().isoformat()
        due_time = f"{target_dt.hour:02d}:{target_dt.minute:02d}"
        working = working[: rel_match.start()] + " " + working[rel_match.end() :]
    elif re.search(r"\btomorrow\b", working, re.IGNORECASE):
        due_date = (today + timedelta(days=1)).isoformat()
        working = re.sub(r"\btomorrow\b", " ", working, flags=re.IGNORECASE)
    elif re.search(r"\btoday\b|\btonight\b", working, re.IGNORECASE):
        due_date = today.isoformat()
        working = re.sub(r"\b(?:today|tonight)\b", " ", working, flags=re.IGNORECASE)
    else:
        iso_match = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", working)
        if iso_match:
            due_date = iso_match.group(1)
            working = working.replace(due_date, " ", 1)
        else:
            for word, target_wd in WEEKDAY_MAP.items():
                pat = rf"\b(?:on\s+|this\s+|next\s+)?{word}\b"
                if re.search(pat, working, re.IGNORECASE):
                    delta = (target_wd - today.weekday()) % 7
                    if delta == 0:
                        delta = 7
                    due_date = (today + timedelta(days=delta)).isoformat()
                    working = re.sub(pat, " ", working, count=1, flags=re.IGNORECASE)
                    break

    # 3. Detect time (require ":" or "am/pm" or explicit "at <hour>")
    if due_time is None:
        due_time, working = _extract_time(working)

    # 4. Clean up leftover punctuation and whitespace for title
    title = re.sub(r"\s+", " ", working).strip(" ,.-:;")
    if title:
        title = title[0].upper() + title[1:]
    elif raw:
        title = raw[0].upper() + raw[1:]

    due_at, all_day = _combine_due(due_date, due_time, all_day=(due_time is None))
    return {
        "entry_type": "task",
        "transcript": raw,
        "title": title,
        "assigned_to_id": assigned_member["id"] if assigned_member else None,
        "assigned_to_name": assigned_member["name"] if assigned_member else None,
        "kid_id": None,
        "kid_name": None,
        "med_key": "",
        "med_name": "",
        "dose": "",
        "temp_c": None,
        "due_at": due_at,
        "all_day": all_day,
        "recurrence": recurrence,
        "notes": "",
        "location": "",
        "parsed_by": "fallback",
    }


def _fallback_parse(
    text: str,
    members: list[dict[str, Any]],
    now_local: datetime,
    *,
    current_member: dict[str, Any] | None = None,
    kids: list[dict[str, Any]] | None = None,
    warning: str = "",
) -> dict[str, Any]:
    raw = (text or "").strip()
    clauses = _split_fallback_clauses(raw, members) or [raw]
    items = [
        _fallback_parse_single(
            clause,
            members,
            now_local,
            current_member=current_member,
            kids=kids,
        )
        for clause in clauses[:10]
    ]
    result: dict[str, Any] = {
        **items[0],
        "transcript": raw,
        "items": items,
        "parsed_by": "fallback",
    }
    if warning:
        result["warning"] = warning
    return result


async def parse_capture(
    *,
    text: str | None,
    audio_base64: str | None,
    audio_mime: str | None,
    members: list[dict[str, Any]],
    now_local: datetime,
    config: AppConfig,
    session: aiohttp.ClientSession,
    current_member_name: str | None = None,
    kids: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Parse a natural-language text or voice clip into a structured task card."""
    clean_text = (text or "").strip()
    clean_audio = (audio_base64 or "").strip()
    if not clean_text and not clean_audio:
        raise ValueError("Provide text or an audio recording to parse.")
    if clean_text and not clean_audio and not re.search(r"[A-Za-z0-9]", clean_text):
        raise ValueError("Type a task first (e.g. 'Buy milk tomorrow').")
    if clean_audio and not clean_text and len(clean_audio) < 400:
        raise ValueError("Didn't catch any audio — try speaking a bit longer.")

    current_member = _match_member(current_member_name, members)

    if not config.gemini_api_key:
        if clean_audio and not clean_text:
            raise ValueError(
                "Voice recording needs a free Gemini API key. Add gemini_api_key in the add-on config (or type your task instead)."
            )
        return _fallback_parse(
            clean_text,
            members,
            now_local,
            current_member=current_member,
            kids=kids,
            warning="No Gemini API key configured — used quick local parser.",
        )

    member_names = [m["name"] for m in members]
    kid_names = [k["name"] for k in (kids or [])]
    speaker_hint = f"The person speaking/typing is {current_member_name}. " if current_member_name else ""
    self_rule = (
        f"- If the speaker says 'for me', 'remind me', or 'I need to', set assigned_to_name to '{current_member_name}'.\n"
        if current_member_name
        else ""
    )
    children_line = f"Children: {', '.join(kid_names)}.\n" if kid_names else ""
    prompt = (
        "You extract one or more household entries (task, medicine dose given to a child, or child temperature reading) from a parent's voice note or text message into the `items` array.\n"
        f"Current local date/time: {now_local.strftime('%A, %Y-%m-%d %H:%M')}.\n"
        f"Household members: {', '.join(member_names) if member_names else 'none'}.\n"
        f"{children_line}"
        f"{speaker_hint}"
        "Rules:\n"
        "- transcript: verbatim text of what was said/typed.\n"
        "- items: split MULTIPLE distinct tasks/reminders (e.g. different people, different times, or separate actions like 'Alex put bins out at 8pm and Emma book dentist tomorrow at 2pm') into separate objects in `items`. Do NOT split a single combined errand like 'Buy milk and nappies'.\n"
        "- entry_type: 'med' ONLY when a parent says a child WAS GIVEN / took / had a medicine (e.g. 'Gave Leo 5ml Calpol at 9:15'). NEVER use 'med' for buying/picking up medicine (e.g. 'Buy Calpol from Boots' -> 'task'). Use 'temp' when logging a body temperature reading (e.g. 'Leo temp 38.4'). Otherwise 'task'.\n"
        "- title: short, clear action title (no assignee name or date fluff unless part of the task).\n"
        "- assigned_to_name: exact name from Household members if mentioned (e.g. 'for Sam', 'it's for Alex'), else null.\n"
        "- kid_name: exact name from Children (or child's first name mentioned) for 'med'/'temp', else null.\n"
        "- med_key: 'calpol' for Calpol/Paracetamol, 'nurofen' for Nurofen/Ibuprofen, 'custom' for other medicine given, else 'none'.\n"
        "- med_name: medicine display name when entry_type='med', else ''.\n"
        "- dose: dosage string like '5ml' or '2.5ml' when entry_type='med', else ''.\n"
        "- temp_c: numeric Celsius temperature (e.g. 38.4) when entry_type='temp', else null.\n"
        f"{self_rule}"
        "- due_date: YYYY-MM-DD resolved relative to Current local date/time, or null if no date.\n"
        "- due_time: 24-hour HH:MM if a specific time is given, else null.\n"
        "- all_day: true if no specific time was given.\n"
        "- recurrence: 'none' (one-off), 'daily', 'weekdays', 'weekly', or 'monthly' if repeated.\n"
        "- notes: any extra context (keep concise, empty string if none).\n"
        "- location: place/clinic/shop if mentioned, else empty string.\n"
        "- NEVER invent or guess an entry. If the audio is silent/unintelligible or the message contains no actionable task, medicine dose, or temperature, return transcript='' and items=[].\n"
    )
    if clean_text:
        prompt += f"\nMessage: {clean_text}"

    parts: list[dict[str, Any]] = []
    if clean_audio:
        mime = (audio_mime or "audio/webm").split(";", 1)[0].strip()
        parts.append({"inline_data": {"mime_type": mime, "data": clean_audio}})
    parts.append({"text": prompt})

    payload = {
        "contents": [{"parts": parts}],
        "generationConfig": {
            "responseMimeType": "application/json",
            "responseSchema": RESPONSE_SCHEMA,
            "temperature": 0.1,
        },
    }

    candidates = [config.gemini_model] + [
        m for m in FALLBACK_GEMINI_MODELS if m != config.gemini_model
    ]

    data: dict[str, Any] | None = None
    model_used = config.gemini_model
    last_status: int | None = None
    last_error_reason = ""

    for model in candidates:
        url = f"{GEMINI_API_BASE}/{model}:generateContent"
        try:
            async with session.post(
                url,
                headers={
                    "x-goog-api-key": config.gemini_api_key,
                    "Content-Type": "application/json",
                },
                json=payload,
                timeout=aiohttp.ClientTimeout(total=20),
            ) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    model_used = model
                    break

                body = await resp.text()
                last_status = resp.status
                logger.warning("Gemini API (%s) HTTP %s: %s", model, resp.status, body[:300])

                if resp.status in (503, 429, 404):
                    if resp.status == 503:
                        last_error_reason = "high demand (503)"
                    elif resp.status == 429:
                        last_error_reason = "rate limit (429)"
                    else:
                        last_error_reason = f"model unavailable ({resp.status})"
                    continue

                if resp.status in (400, 401, 403):
                    last_error_reason = f"HTTP {resp.status} — check your API key"
                    break

                last_error_reason = f"HTTP {resp.status}"
                break
        except asyncio.TimeoutError:
            last_error_reason = "timeout"
            logger.warning("Gemini API (%s) timed out.", model)
            continue
        except aiohttp.ClientError as exc:
            last_error_reason = "network error"
            logger.warning("Gemini API (%s) request failed: %s", model, exc)
            break

    if data is None:
        detail = last_error_reason or (f"HTTP {last_status}" if last_status else "unavailable")
        if clean_text:
            return _fallback_parse(
                clean_text,
                members,
                now_local,
                current_member=current_member,
                kids=kids,
                warning=f"Gemini unavailable ({detail}) — used quick local parser.",
            )
        raise RuntimeError(f"Gemini unavailable ({detail}).")

    try:
        text_out = data["candidates"][0]["content"]["parts"][0]["text"]
        parsed = json.loads(text_out)
    except (KeyError, IndexError, TypeError, json.JSONDecodeError) as exc:
        logger.warning("Unexpected Gemini payload: %s", exc)
        if clean_text:
            return _fallback_parse(
                clean_text,
                members,
                now_local,
                current_member=current_member,
                kids=kids,
                warning="Could not read Gemini response — used quick local parser.",
            )
        raise RuntimeError("Could not parse Gemini response.")

    if isinstance(parsed, dict) and "items" in parsed:
        raw_items = parsed.get("items") if isinstance(parsed.get("items"), list) else []
        transcript = str(parsed.get("transcript") or clean_text).strip()
    elif isinstance(parsed, dict):
        raw_items = [parsed]
        transcript = str(parsed.get("transcript") or clean_text).strip()
    else:
        raw_items = []
        transcript = clean_text

    normalized_items: list[dict[str, Any]] = []
    for raw_item in raw_items[:10]:
        if not isinstance(raw_item, dict):
            continue
        entry_type = str(raw_item.get("entry_type") or "task").strip().lower()
        if entry_type not in {"task", "med", "temp"}:
            entry_type = "task"
        matched = _match_member(raw_item.get("assigned_to_name"), members)
        matched_kid = _match_kid(raw_item.get("kid_name"), kids)
        due_at, all_day = _combine_due(
            raw_item.get("due_date"),
            raw_item.get("due_time"),
            bool(raw_item.get("all_day", False)),
        )
        med_key = str(raw_item.get("med_key") or "").strip().lower()
        if med_key == "none":
            med_key = ""
        if med_key not in {"", "calpol", "nurofen", "custom"}:
            med_key = "custom" if entry_type == "med" else ""
        med_name = str(raw_item.get("med_name") or "").strip()
        if entry_type == "med" and not med_name:
            if med_key == "calpol":
                med_name = "Calpol (Paracetamol)"
            elif med_key == "nurofen":
                med_name = "Nurofen (Ibuprofen)"
        dose = str(raw_item.get("dose") or "").strip()
        raw_temp = raw_item.get("temp_c")
        temp_c: float | None = None
        if raw_temp is not None:
            try:
                temp_c = round(float(raw_temp), 1)
            except (TypeError, ValueError):
                temp_c = None

        title = str(raw_item.get("title") or "").strip()
        if not title:
            if entry_type == "med" and (med_name or med_key):
                title = f"{med_name or med_key}{(' ' + dose) if dose else ''}"
            elif entry_type == "temp" and temp_c is not None:
                title = f"Temp {temp_c:.1f}°C"
            else:
                continue
        rec = str(raw_item.get("recurrence") or "").strip().lower()
        if rec == "none" or rec not in {"", "daily", "weekdays", "weekly", "monthly"}:
            rec = ""
        normalized_items.append(
            {
                "entry_type": entry_type,
                "transcript": transcript,
                "title": title,
                "assigned_to_id": matched["id"] if matched else None,
                "assigned_to_name": matched["name"] if matched else None,
                "kid_id": matched_kid["id"] if matched_kid else None,
                "kid_name": matched_kid["name"] if matched_kid else (str(raw_item.get("kid_name") or "").strip() or None),
                "med_key": med_key,
                "med_name": med_name,
                "dose": dose,
                "temp_c": temp_c,
                "due_at": due_at,
                "all_day": all_day,
                "recurrence": rec,
                "notes": str(raw_item.get("notes") or "").strip(),
                "location": str(raw_item.get("location") or "").strip(),
                "parsed_by": "gemini",
                "model_used": model_used,
            }
        )

    if not normalized_items:
        raise ValueError("Didn't catch a task — try saying or typing it again.")

    return {
        **normalized_items[0],
        "transcript": transcript,
        "items": normalized_items,
        "parsed_by": "gemini",
        "model_used": model_used,
    }
