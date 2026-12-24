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

## Voice Capture via Home Assistant Assist (Works on Local HTTP & Home Screen)

Instead of opening the browser mic inside an Ingress iframe, you can capture tasks directly with Home Assistant's built-in **Assist** microphone (Android/iOS Companion App, Assist home-screen widget, or a Voice PE speaker).

Go to **Settings → Automations & scenes → Create automation → ⋮ → Edit in YAML** and paste:

```yaml
alias: "Sorted: Assist Voice Capture"
triggers:
  - trigger: conversation
    command:
      - "sort {text}"
      - "sorted {text}"
      - "hand off {text}"
actions:
  - event: sorted_capture
    event_data:
      text: "{{ trigger.slots.text }}"
      user_id: "{{ trigger.context.user_id | default('') }}"
  - set_conversation_response: "Sent to Sorted!"
mode: queued
```

Now say or type something like *"Sort ask Emma to pick up milk tomorrow at 5"* in HA Assist — Sorted parses it (using Gemini if configured), creates/hands off the task, and sends you a confirmation notification.

## Kids' Medicine & Fever Tracker

Open the **Meds** tab inside Sorted to add your children and log:
- **Calpol (Paracetamol):** 4-hour minimum interval, 4 doses per rolling 24h.
- **Nurofen (Ibuprofen):** 6-hour minimum interval, 3 doses per rolling 24h.
- **Other medicine:** custom name, minimum interval, and optional 24h cap.
- **Temperatures (°C):** readings of `38.0°C` or higher automatically notify the other parent.

Logging a dose sends a quiet push update to the other parent showing the time given and the next safe time. You can also tick **Push alert when next dose is safe** to receive a reminder once the cooldown clears.

> **Guidance only:** Sorted helps track timings and counts — always follow the medicine label and NHS guidance for your child's age and weight.

You can also dictate doses or temperatures straight into the quick capture box (e.g. *"Gave Leo 5ml Calpol at 9:15"* or *"Leo temp 38.4"*); Sorted opens the prefilled Meds form for you to confirm before saving. Buying reminders like *"Buy Calpol from Boots"* stay normal tasks.

## Home Assistant Dashboard Sensors

Sorted automatically publishes summary sensors for dashboards:
- `sensor.sorted_tasks_today` — open tasks due today or overdue
- `sensor.sorted_<name>_tasks` — open tasks per parent
- `sensor.sorted_next_med_dose` — soonest next-safe medicine time, active cooldowns, and latest temperatures

See `DASHBOARD_EXAMPLE.yaml` in this repository for a ready-to-paste Family Dashboard configuration.

## Data & Backups

All tasks, profiles, and notification logs live in a single SQLite file at `/data/sorted.db`, which is automatically included in your Home Assistant backups (including Nabu Casa cloud backups).
