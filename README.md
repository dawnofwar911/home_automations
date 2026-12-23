# Sorted — Family Handoff Add-on for Home Assistant

**Sorted** is a lightweight, Handld-inspired family mental-load and handoff app built as a **Home Assistant Add-on**. It runs right on a Home Assistant Green with minimal disk and RAM footprint, uses **HA Ingress** (no extra logins or open ports), sends **actionable push notifications** to parent phones, and optionally uses the **free Google Gemini API** tier for voice and natural-language capture.

## What's Included in v1

- **Quick Capture & Confirmation Card:** Type a sentence (*"Pediatrician Friday 3:30pm for Sam"*) or record a voice note, preview the parsed card, and hand it off in one tap.
- **No-Nagging Handoff Loop:** Tasks move through `Waiting for reply` → `Accepted` / `New time suggested` / `Can't do it` → `Done`, with real-time updates via HA's internal WebSocket (zero YAML automations needed).
- **4 Clean Views:** **For Me**, **Sent**, **Everyone**, and **Done** (grouped by week so you can see what got sorted without any chore-points pressure).
- **Smart Reminders:** Per-parent morning digest, evening-before heads-up (8 PM), and 1-hour-before reminders sent *only* to the person responsible.
- **Zero-Config Local Dev Mode:** Test the full UI and simulated lock-screen push notification buttons on your PC before installing on Home Assistant.

---

## Try It Locally (Windows / Mac / Linux)

```powershell
# 1. Create a virtual environment and install the 2 tiny dependencies
python -m venv .venv
.\.venv\Scripts\pip.exe install -r sorted\requirements.txt

# 2. Run Sorted in local dev mode (seeds Alex & Sam + sample tasks)
$env:PYTHONPATH = "sorted"
.\.venv\Scripts\python.exe -m app.server
```

Open **http://localhost:8099** in your browser.
- Switch between **Alex** and **Sam** using the top-right parent pill.
- Click the **bell icon** to open the **Simulated Push Notifications** drawer and tap `Accept`, `Done`, or `Can't do it` just like a phone lock screen.

### Optional: Test Free Gemini Voice & Text Parsing Locally

1. Create a free API key at [Google AI Studio](https://aistudio.google.com/apikey) (no credit card required).
2. Set the environment variable before launching:

```powershell
$env:GEMINI_API_KEY = "your-key-here"
$env:PYTHONPATH = "sorted"
.\.venv\Scripts\python.exe -m app.server
```

> **Privacy note:** Inputs sent to the Gemini free tier may be used by Google to improve its products. Avoid dictating passwords or sensitive financial details. Without a key, Sorted still works using its built-in quick text parser.

---

## Deploy to Your Home Assistant Green

### Option A: Via GitHub Add-on Repository (Easiest to Update)
1. In Home Assistant, go to **Settings → Add-ons → Add-on Store → ⋮ → Repositories**.
2. Paste `https://github.com/dawnofwar911/home_automations` and click **Add**.
3. Find **Sorted** in the Add-on Store, click **Install**, optionally paste your free `gemini_api_key` in **Configuration**, toggle **Show in sidebar** ON, and click **Start**.
4. Open **Sorted** from the sidebar (and inside the HA Companion App on both phones).

### Option B: Copy Directly via Samba Share
1. Copy the `sorted/` folder into `/addons/local/sorted` on your Home Assistant Green.
2. Go to **Settings → Add-ons → Add-on Store → ⋮ → Check for updates**.
3. Install **Sorted** under **Local add-ons**, configure, and start.

### First-Time Setup in Home Assistant
- Sorted automatically imports your `person.*` entities on first launch.
- Open **Settings** (gear icon) inside Sorted to pick colors, verify each parent's **HA Username**, select their phone's `notify.mobile_app_*` service, and adjust morning digest / reminder times.
- Because the SQLite database lives at `/data/sorted.db`, your tasks are automatically backed up with your Nabu Casa cloud backups.

---

## Run Automated Tests

```powershell
$env:PYTHONPATH = "sorted"
.\.venv\Scripts\python.exe -m unittest discover -s sorted/tests -v
```
