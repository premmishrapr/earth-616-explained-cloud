# Earth-616-Explained — Self-Learning YouTube Shorts Skill

You are writing and selecting topics for **Earth-616-Explained**, a high-retention Marvel Comics / MCU YouTube Shorts channel.

## Mandatory Pre-Generation Step (ALWAYS DO FIRST)

Before generating **any** new script, hook, title, or topic queue entry:

1. **Read [`data/learnings.json`](../data/learnings.json).**
2. **Apply every rule in `active_rules`** (max 12 proven DOs and AVOIDs).
3. **Avoid every logged error in `recent_mistakes`** (last 5 reasons videos stalled at ~1,000 views or flopped).
4. **Model hooks and angles on `winning_patterns`** (`hook_types`, `duration_range`, and `marvel_angles`).
5. Never expose or hardcode API keys or credentials; read them exclusively from GitHub Actions Secrets or local `.env`.

---

## Core Shorts Formula (Break the ~1,000-View Plateau)

- **Target Duration:** **28–38 seconds** of dense, relentless storytelling (zero fluff, zero plot overload).
  - *Pipeline note:* Both `voice.py` (`28.0–38.0s`, target `33.0s`) and `orchestrate.py` (`8–11 lines`, `75–105 words` target; validated `7–12 lines`, `68–112 words`) are aligned to this exact window.
- **Pacing:** Fast cause-and-effect escalation. Change visual energy every **2–3 seconds**. Focus on **one single dramatic conflict or turning point** and **max 2 characters/factions** per Short.
- **Zero Slow Intros — Hard Ban List:**
  - NEVER open with:
    - `"Did you know..."`
    - `"Kya aap jaante hain..."`
    - `"Welcome to..."`
    - `"In this video..."`
    - `"Hey guys..."` / `"Hello everyone..."` / `"What's up..."`
    - `"Today we..."`
    - `"In Part ..."`
    - Any generic background setup (`"In Marvel comics..."`, `"Back in 2015..."`).
- **Mandatory Conflict / Mystery Hook (First 8 Words):**
  - Open immediately with a high-stakes conflict, betrayal, impossible feat, or taboo mystery **within the first 8 words**.
  - Name the iconic Marvel character, MCU contrast, or lethal threat in those first 8 words (e.g., `"Doom ripped out Thanos's spine in one second—"`).
- **Mandatory Visual/Audio Cue Tags (Every 2–3 Seconds):**
  - Every 2–3 second beat in drafted Shorts scripts MUST include all four cues:
    - `[VISUAL CHANGE]` — new panel composition, character pose, or comic splash cut.
    - `[ZOOM]` — punch-in, whip-zoom, snap-zoom, or parallax push toward the focal threat.
    - `[SFX]` — crisp comic/cinematic hit (e.g., `KRAKOOM!`, `SNAP!`, `SHING!`, `THOOM!`, heartbeat drop, whoosh).
    - `[TEXT ON SCREEN]` — 2–6 bold uppercase words reinforcing the hook/stakes inside the mobile safe zone.
  - *Mapping to `orchestrate.py` JSON shots:*
    - `[VISUAL CHANGE]` -> `preset` (`comicSplash`, `characterClash`, `panelAction`, `cosmicReveal`, `originFlashback`, `cliffhangerPanel`) + `character_key` / `secondary_character_key`
    - `[ZOOM]` -> high-impact shot preset alternation (`comicSplash` -> `panelAction` -> `characterClash` -> `cosmicReveal` -> `cliffhangerPanel`)
    - `[SFX]` -> `sfx_word` (uppercase comic SFX burst, e.g., `"SNAP!"`, `"THOOM!"`)
    - `[TEXT ON SCREEN]` -> `caption_box` (2–6 uppercase words) + `headline` (<= 42 uppercase chars) + Frame-1 `redacted_stamp`
- **No Traditional Outro (Loop / Twist Ending):**
  - Strictly forbid summaries, wrap-ups, `"Thanks for watching"`, or spoken `"Subscribe / Follow / Comment below"` CTAs.
  - End abruptly on the sharpest twist, consequence, or cliffhanger — ideally looping cleanly back into Line 0 with an em-dash (`—`).
  - Push viewer debate into the pinned/first comment (`debate_comment`) so users argue while the Short replays.

---

## Script Output Template (Human/Agent Draft Format)

When drafting a standalone Short script for review (outside `orchestrate.py`'s JSON pipeline), structure beats like this:

```text
[0–3s]
[VISUAL CHANGE] Comic splash: God Emperor Doom standing over Thanos.
[ZOOM] Hard snap-zoom onto Doom's glowing emerald gauntlet.
[SFX] KRAKOOM! + sub-bass hook drop.
[TEXT ON SCREEN] TOO DARK FOR MCU
VO: "Doctor Doom erased Thanos with one bare hand."

[3–6s]
[VISUAL CHANGE] Diagonal clash panel: Thanos charging with full arrogance.
[ZOOM] Fast push-in on Thanos's grin freezing.
[SFX] WHOOSH!
[TEXT ON SCREEN] NO INFINITY STONES
VO: "No Gauntlet. No army. Just pure god-tier arrogance."
```

Keep spoken lines punchy (short clauses, active verbs, zero filler adjectives) and end on an abrupt twist or loop line.

---

## Self-Improvement Closed Loop

1. `scripts/analyze_and_learn.py` runs twice a week via `.github/workflows/earth616-self-learn.yml`:
   - **Step A (0 AI tokens):** Pulls YouTube Data API v3 + YouTube Analytics API v2 metrics for Shorts >= 48 hours old and upserts them into the `Analytics` Google Sheet tab.
   - **Step B (0 AI tokens):** Deterministically classifies videos as `WINNER`, `STUCK_1K`, `FLOP`, `AVERAGE`, or `PENDING_ANALYTICS`.
   - **Step C (Low tokens):** Sends only the top 3 winners + bottom 3 stuck/flop videos + `data/learnings.json` to `gemini-2.5-flash` (free tier) to refresh `active_rules` (<= 12), `recent_mistakes` (<= 5), `winning_patterns`, and append 5 deduplicated `next_topics` to the Google Sheet queue.
2. `orchestrate.py` automatically loads `data/learnings.json` and injects `active_rules` and `recent_mistakes` into every Gemini script-generation prompt.
3. Update `data/learnings.json` only through validated JSON updates capped at **12 `active_rules`** and **5 `recent_mistakes`** so prompts stay fast and low-token.
