# earth-616-explained-cloud

Automated cloud YouTube Shorts production pipeline for the US-targeted English Marvel Comics lore channel **Earth-616-Explained**.

Produces 9:16 vertical (`1080x1920`, `24 FPS`, `46–54s`) Marvel comic-book style Shorts sequentially part-by-part, enforcing strict canonical character accuracy, next-part cliffhanger continuity, US Eastern daily upload caps, and automatic YouTube series playlists.

---

## Architecture Overview

| Component | Purpose |
| --- | --- |
| `orchestrate.py` | Google Sheets tracker integration, Next-Part Memory, US Eastern (`America/New_York`) cap enforcement, Gemini script director (`google-genai`), YouTube upload + auto-playlist engine |
| `voice.py` | `edge-tts` (`en-US-AndrewNeural`) word-boundary synthesis, tight silence trimming, 46–54s auto-pacing, FFmpeg broadcast voice mastering + dark cinematic bed + synced micro-SFX |
| `assets/character_registry.json` | Canonical Earth-616 character registry with Marvel Database `fandom_page` titles, base variant fallbacks, and theme accents |
| `assets/character_engine.mjs` | Zero-API-key 3-layer real Marvel character art engine (Local Vault -> Marvel Database MediaWiki API -> Free Open Superhero API JSON) |
| `compositor.html` | 3-Layer 2.5D parallax HTML5 Canvas comic compositor (Ben-Day halftones, diagonal clash panels, Marvel corner-box HUD, narrator caption boxes, animated comic SFX, lower-third viral captions, and 9:16 cover thumbnail renderer) |
| `render.mjs` | Multi-worker headless Chromium pool (`WORKERS=2`) piping JPEG frames into FFmpeg (`libx264`, `yuv420p`, `24 FPS`) muxed with `audio/mix.m4a` |
| `scripts/get_youtube_token.py` | One-command local OAuth2 helper for generating a `GOOGLE_REFRESH_TOKEN` with `youtube.upload` + `youtube` scopes |
| `.github/workflows/daily-shorts.yml` | US peak-hour GitHub Actions cron schedule + manual dispatch controls |

---

## Google Sheet Schema (`Shorts Topics`)

Create a Google Sheet tab named `Shorts Topics` (or customize via `SHORTS_SHEET_TAB`) with these exact 12 columns (`A:L`):

| Col | Header | Example |
| --- | --- | --- |
| `A` | `Sr. No.` | `1` |
| `B` | `Series Name` | `Books of Doom` |
| `C` | `Part` | `Part 1 of 6` |
| `D` | `Topic` | `The Cursed Childhood of Victor Von Doom` |
| `E` | `Category` | `Origin / Villain Saga` |
| `F` | `Year` | `2005` |
| `G` | `Status` | `Pending` |
| `H` | `Notes` | `Victor witnesses Mephisto claim his mother's soul...` |
| `I` | `Primary Characters` | `Doctor Doom, Cynthia Von Doom, Mephisto` |
| `J` | `YouTube_ID` | *(filled automatically)* |
| `K` | `YouTube_URL` | *(filled automatically)* |
| `L` | `Published_At` | *(filled automatically in EST/EDT)* |

---

## Required GitHub Repository Secrets

Add these under **Settings -> Secrets and variables -> Actions -> Secrets**:

- `GEMINI_API_KEY` — Google Gemini API key
- `SHORTS_SHEET_ID` — Google Spreadsheet ID
- `GOOGLE_SERVICE_ACCOUNT_JSON` — Full JSON content of your Google Service Account (with Editor access to the Sheet)
- `GOOGLE_CLIENT_ID` — Google Cloud OAuth 2.0 Client ID (Desktop app)
- `GOOGLE_CLIENT_SECRET` — Google Cloud OAuth 2.0 Client Secret
- `GOOGLE_REFRESH_TOKEN` — Refresh token generated for the **Earth-616-Explained** YouTube channel

### Generate `GOOGLE_REFRESH_TOKEN`

```bash
pip install -r requirements.txt
python scripts/get_youtube_token.py --client-secrets client_secret.json
```

Authorize using the Google account that owns the **Earth-616-Explained** channel, then paste the printed secrets into GitHub.

---

## 3-Layer Zero-API-Key Character Art Resolution

Characters and issue covers are resolved automatically with zero external art API keys required:

1. **Layer 1 (Local Custom Art Vault):** `assets/characters/<character_key>.(png|jpg|jpeg|webp)` (plus `_2`, `_3` variants)
2. **Layer 2 (Marvel Database MediaWiki API):** `marvel.fandom.com/api.php` (`pageimages` original portrait + Earth-616 search + comic series cover), cached in `cache/characters/` and `cache/covers/`
3. **Layer 3 (Superhero API Fallback):** Free open `akabab.github.io/superhero-api/api/all.json` filtered strictly by Marvel publisher + canonical character name

Local files take priority over remote lookups. Never substitutes a wrong Marvel character.

---

## Schedule & Controls

- **Scheduled Slots (US Eastern Peak):**
  - `0 22 * * *` -> 5:00 PM EST (3:30 AM IST)
  - `30 1 * * *` -> 8:30 PM EST (7:00 AM IST)
- **Daily Cap:** Strictly enforces `MAX_SHORTS_PER_DAY=2` based on US Eastern (`America/New_York`) date in `published.json` (skipped when `DRY_RUN=true` or `SR_NO` is explicitly set).
- **Manual Workflow Dispatch Inputs:**
  - `sr_no`: Render/publish a specific `Sr. No.` row.
  - `privacy_status`: `public`, `unlisted`, or `private` (`private` uploads with thumbnail for live inspection without marking the Sheet row `Published`).
  - `dry_run`: Generate script, audio, video, and thumbnail artifacts without uploading or modifying Sheet/`published.json`.

---

## Local Verification & Offline Smoke Test

```bash
# Install dependencies
pip install -r requirements.txt
npm install

# Run full offline smoke test for Sr. No. 1 (Books of Doom — Part 1 of 6)
python orchestrate.py --offline-smoke
```

Outputs `output/short.mp4` (`1080x1920`, `24 FPS`, `46–54s`) and `output/thumbnail.jpg`.
