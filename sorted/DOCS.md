# Sorted — Family Handoff & Mental-Load Organizer

Sorted is a lightweight, Handld-inspired family organizer that runs right inside Home Assistant using **Ingress**. It helps parents capture tasks by voice or text, hand them off with actionable lock-screen push notifications, and track what has been handled without nagging or chore-points pressure.

## Setup in Home Assistant

### 1. Start the Add-on
1. Install and start **Sorted**.
2. Open **Sorted** from the Home Assistant sidebar (or the Companion mobile app).
3. On first launch, Sorted automatically imports your `person.*` entities so each parent has a profile.

### 2. Map Parent Phones for Actionable Notifications
1. Click the **Settings** (gear) icon in Sorted.
2. For each parent:
   - Choose a color swatch.
   - Verify their **HA Username** matches the username they log into Home Assistant with (this lets Sorted auto-detect who opened the app).
   - Pick their phone notification service (`notify.mobile_app_...`) from the discovered dropdown.
   - Set their **Morning Digest** time and toggle **Evening-before** / **1-hour-before** reminders.

When a task is handed off, their phone receives a push notification with **Accept**, **Done**, and **Can't do it** buttons. Tapping a button updates Sorted automatically via Home Assistant's internal WebSocket—no YAML automations needed.

### 3. Optional: Enable Free Voice & Natural-Language Capture (Google Gemini)
Sorted works offline with a built-in quick parser, or you can connect a free **Google Gemini API** key for native voice-note transcription and smarter parsing:

1. Visit [Google AI Studio](https://aistudio.google.com/apikey) and sign in with a Google account.
2. Click **Create API key** (no credit card required for the free tier).
3. In Home Assistant, go to **Settings → Add-ons → Sorted → Configuration**.
4. Paste your key into `gemini_api_key` and save.
5. Restart the Sorted add-on.

> **Privacy note:** On the Gemini free tier, inputs (text/audio) may be used by Google to improve its products. Use it for everyday household errands and avoid dictating passwords or sensitive financial details.

## Configuration Options

| Option | Default | Description |
| :--- | :--- | :--- |
| `gemini_api_key` | *(empty)* | Optional Google AI Studio API key for free voice/text parsing. |
| `gemini_model` | `gemini-flash-lite-latest` | Gemini model to call for capture parsing. |
| `timezone` | *(empty)* | Optional IANA timezone (e.g. `Europe/London`). Auto-detected from Home Assistant when empty. |
| `notify_on_status_change` | `true` | Send a quiet update to the task creator when the assignee accepts, declines, or completes it. |
| `log_level` | `info` | Logging verbosity (`debug`, `info`, `warning`, `error`). |

## Data & Backups

All tasks, profiles, and notification logs live in a single SQLite file at `/data/sorted.db`, which is automatically included in your Home Assistant backups (including Nabu Casa cloud backups).
