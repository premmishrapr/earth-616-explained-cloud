#!/usr/bin/env python3
"""
Earth-616-Explained — Zero/Low-Token YouTube Analytics & Self-Learning Loop.

Pipeline:
  Step A (0 AI tokens): Pull Shorts (>= 48h old) via YouTube Data API v3 +
                        YouTube Analytics API v2 and upsert rows into Google Sheet
                        ('Analytics' tab).
  Step B (0 AI tokens): Deterministically classify videos into WINNER, STUCK_1K,
                        FLOP, AVERAGE, or PENDING_ANALYTICS.
  Step C (Low tokens):  Send ONLY top 3 winners + bottom 3 stuck/flop videos +
                        current data/learnings.json to Gemini (gemini-2.5-flash)
                        to update active_rules (<= 12), recent_mistakes (<= 5),
                        and generate 5 deduplicated next_topics appended to the
                        Google Sheet topic queue.

Usage:
  python scripts/analyze_and_learn.py --dry-run
  python scripts/analyze_and_learn.py
"""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import statistics
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

ROOT_DIR = Path(__file__).resolve().parent.parent
ENV_PATH = ROOT_DIR / ".env"
LEARNINGS_PATH = ROOT_DIR / "data" / "learnings.json"
PUBLISHED_PATH = ROOT_DIR / "published.json"

DEFAULT_ANALYTICS_TAB = "Analytics"
DEFAULT_TOPIC_TAB = "Shorts Topics"
DEFAULT_GEMINI_MODEL = "gemini-2.5-flash"
FALLBACK_GEMINI_MODELS = ("gemini-2.5-flash", "gemini-2.5-flash-lite")

MAX_ACTIVE_RULES = 12
MAX_RECENT_MISTAKES = 5
MAX_WINNING_ITEMS = 4
TARGET_NEXT_TOPICS = 5
DEFAULT_MIN_AGE_HOURS = 48.0
DEFAULT_MAX_DURATION_SEC = 180
DEFAULT_MAX_VIDEOS = 50
REQUEST_TIMEOUT_SEC = 30
RETRY_DELAYS = (4, 10, 22)

ANALYTICS_HEADERS = [
    "Video_ID",
    "Title",
    "Published_At",
    "Age_Hours",
    "Duration_Sec",
    "Views",
    "Likes",
    "Comments",
    "Avg_View_Duration_Sec",
    "Avg_View_Percentage",
    "Subscribers_Gained",
    "Classification",
    "Like_Rate_Pct",
    "Engagement_Rate_Pct",
    "Last_Updated_UTC",
    "YouTube_URL",
]

TOPIC_QUEUE_HEADERS = [
    "Sr. No.",
    "Series Name",
    "Part",
    "Topic",
    "Category",
    "Year",
    "Status",
    "Notes",
    "Primary Characters",
    "YouTube_ID",
    "YouTube_URL",
    "Published_At",
]

STOPWORDS = {
    "a", "an", "and", "at", "by", "comic", "comics", "did", "earth", "for",
    "from", "how", "in", "into", "is", "it", "marvel", "mcu", "of", "on",
    "part", "short", "shorts", "that", "the", "this", "to", "was", "what",
    "when", "why", "with", "you",
}

DEFAULT_LEARNINGS: dict[str, Any] = {
    "active_rules": [],
    "winning_patterns": {
        "hook_types": [],
        "duration_range": "28-38s",
        "marvel_angles": [],
    },
    "last_updated": None,
    "analyzed_videos_count": 0,
    "recent_mistakes": [],
}


# ---------------------------------------------------------------------------
# Environment & Shared Utilities
# ---------------------------------------------------------------------------

def load_dotenv_file(env_path: Path = ENV_PATH) -> None:
    """Load key=value pairs from local .env without overriding existing env vars."""
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not key:
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        os.environ.setdefault(key, value)


def get_env_first(*names: str, default: str = "") -> str:
    """Return the first non-empty environment variable value from names."""
    for name in names:
        val = os.environ.get(name, "").strip()
        if val:
            return val
    return default


def parse_iso8601_duration(duration_str: str) -> int:
    """Convert ISO 8601 YouTube duration (e.g. 'PT1M12S', 'PT27S') to seconds."""
    text = str(duration_str or "").strip().upper()
    m = re.fullmatch(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?", text)
    if not m:
        return 0
    days, hours, mins, secs = (int(g) if g else 0 for g in m.groups())
    return days * 86400 + hours * 3600 + mins * 60 + secs


def parse_iso_datetime(ts_str: str) -> datetime | None:
    """Parse an ISO-8601 timestamp into timezone-aware UTC datetime."""
    text = str(ts_str or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _extract_http_status(exc: Exception) -> int | None:
    resp = getattr(exc, "resp", None)
    status = getattr(resp, "status", None)
    if isinstance(status, int):
        return status
    code = getattr(exc, "status_code", None)
    if isinstance(code, int):
        return code
    m = re.search(r"\b(400|401|403|404|408|429|500|502|503|504)\b", str(exc))
    return int(m.group(1)) if m else None


def _retry_after_seconds(exc: Exception) -> float | None:
    resp = getattr(exc, "resp", None)
    if resp is None:
        return None
    try:
        raw = resp.get("retry-after") or resp.get("Retry-After")
    except Exception:
        return None
    if raw is None:
        return None
    try:
        return min(60.0, max(1.0, float(raw)))
    except ValueError:
        return None


def _is_transient_error(exc: Exception) -> bool:
    if isinstance(exc, (TimeoutError, ConnectionError, OSError)):
        return True
    status = _extract_http_status(exc)
    if status in {408, 429, 500, 502, 503, 504}:
        return True
    msg = str(exc).upper()
    return any(
        tok in msg
        for tok in (
            "RATE_LIMIT",
            "RATE LIMIT",
            "RESOURCE_EXHAUSTED",
            "UNAVAILABLE",
            "TIMED OUT",
            "TIMEOUT",
            "CONNECTION RESET",
            "TEMPORARILY",
            "INTERNAL ERROR",
        )
    )


def execute_with_retry(
    fn: Callable[[], Any],
    label: str,
    retry_delays: tuple[int, ...] = RETRY_DELAYS,
) -> Any:
    """Execute fn with bounded exponential backoff on transient failures."""
    last_exc: Exception | None = None
    for attempt in range(len(retry_delays) + 1):
        try:
            return fn()
        except Exception as exc:
            last_exc = exc
            if attempt >= len(retry_delays) or not _is_transient_error(exc):
                raise
            wait = _retry_after_seconds(exc)
            if wait is None:
                wait = float(retry_delays[attempt]) + random.uniform(0.2, 1.4)
            status = _extract_http_status(exc)
            status_tag = f"HTTP {status}" if status else type(exc).__name__
            print(
                f"[learn] Transient error during {label} ({status_tag}, attempt {attempt + 1}). "
                f"Retrying in {wait:.1f}s..."
            )
            time.sleep(wait)
    raise last_exc  # pragma: no cover


def load_learnings(path: Path = LEARNINGS_PATH) -> dict[str, Any]:
    """Load data/learnings.json safely, falling back to DEFAULT_LEARNINGS."""
    if not path.exists():
        return json.loads(json.dumps(DEFAULT_LEARNINGS))
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        print(f"[learn] WARN could not parse {path}: {exc}. Using default schema.")
        return json.loads(json.dumps(DEFAULT_LEARNINGS))

    if not isinstance(raw, dict):
        return json.loads(json.dumps(DEFAULT_LEARNINGS))

    wp = raw.get("winning_patterns") if isinstance(raw.get("winning_patterns"), dict) else {}
    return {
        "active_rules": _clean_str_list(raw.get("active_rules"), MAX_ACTIVE_RULES, 140),
        "winning_patterns": {
            "hook_types": _clean_str_list(wp.get("hook_types"), MAX_WINNING_ITEMS, 120),
            "duration_range": str(wp.get("duration_range") or DEFAULT_LEARNINGS["winning_patterns"]["duration_range"]).strip()[:90],
            "marvel_angles": _clean_str_list(wp.get("marvel_angles"), MAX_WINNING_ITEMS, 120),
        },
        "last_updated": raw.get("last_updated"),
        "analyzed_videos_count": int(raw.get("analyzed_videos_count") or 0),
        "recent_mistakes": _clean_str_list(raw.get("recent_mistakes"), MAX_RECENT_MISTAKES, 140),
    }


def save_learnings_atomic(learnings: dict[str, Any], path: Path = LEARNINGS_PATH) -> None:
    """Atomically write learnings JSON so partial failures never corrupt memory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(learnings, indent=2, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".learnings_", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _clean_str_list(items: Any, limit: int, max_chars: int = 140) -> list[str]:
    if not isinstance(items, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        text = re.sub(r"^\s*[-*•\d.)]+\s*", "", str(item or "")).strip()
        text = re.sub(r"\s+", " ", text)
        if not text:
            continue
        text = text[:max_chars].rstrip()
        key = text.lower()
        if key not in seen:
            seen.add(key)
            out.append(text)
        if len(out) >= limit:
            break
    return out


def normalize_topic_text(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).strip()


def _topic_keywords(text: str) -> set[str]:
    tokens = normalize_topic_text(text).split()
    return {t for t in tokens if len(t) >= 3 and t not in STOPWORDS}


def is_duplicate_topic(candidate_topic: str, existing_topics: list[str]) -> tuple[bool, str]:
    """Return (True, matched_topic) if candidate matches or nearly duplicates an existing topic."""
    norm_cand = normalize_topic_text(candidate_topic)
    if not norm_cand:
        return True, "<empty>"
    cand_kw = _topic_keywords(candidate_topic)

    for existing in existing_topics:
        norm_exist = normalize_topic_text(existing)
        if not norm_exist:
            continue
        if norm_cand == norm_exist:
            return True, existing
        if len(norm_cand) >= 18 and (norm_cand in norm_exist or norm_exist in norm_cand):
            return True, existing
        exist_kw = _topic_keywords(existing)
        if cand_kw and exist_kw:
            union = cand_kw | exist_kw
            overlap = len(cand_kw & exist_kw) / len(union)
            if len(cand_kw & exist_kw) >= 3 and overlap >= 0.72:
                return True, existing
    return False, ""


def deduplicate_topics(candidates: list[dict[str, Any]], existing_topics: list[str]) -> tuple[list[dict[str, Any]], list[tuple[str, str]]]:
    """Filter candidate topics against existing topics and each other."""
    seen_topics = list(existing_topics)
    accepted: list[dict[str, Any]] = []
    skipped: list[tuple[str, str]] = []

    for item in candidates:
        topic_text = str(item.get("topic") or "").strip()
        is_dup, match = is_duplicate_topic(topic_text, seen_topics)
        if is_dup:
            skipped.append((topic_text, match))
            continue
        seen_topics.append(topic_text)
        accepted.append(item)
    return accepted, skipped


def estimate_tokens(text: str) -> int:
    """Rough offline token estimate (~4 chars/token) for prompt budgeting."""
    return max(1, (len(text) + 3) // 4)


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        return int(float(val))
    except (TypeError, ValueError):
        return default


def _safe_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _short_url(video_id: str) -> str:
    return "https://" + f"www.youtube.com/shorts/{video_id}"


# ---------------------------------------------------------------------------
# Google API Clients
# ---------------------------------------------------------------------------

def _load_service_account_info() -> dict[str, Any]:
    raw = get_env_first("GOOGLE_SERVICE_ACCOUNT_JSON")
    if not raw:
        raise RuntimeError("Missing GOOGLE_SERVICE_ACCOUNT_JSON environment variable.")
    if raw.startswith("{"):
        return json.loads(raw)
    p = Path(raw)
    if p.exists():
        return json.loads(p.read_text(encoding="utf-8"))
    raise RuntimeError("GOOGLE_SERVICE_ACCOUNT_JSON is neither valid JSON nor an existing file path.")


def build_sheets_service() -> Any:
    import google_auth_httplib2
    import httplib2
    from google.oauth2 import service_account
    from googleapiclient.discovery import build

    info = _load_service_account_info()
    creds = service_account.Credentials.from_service_account_info(
        info,
        scopes=["https://www.googleapis.com/auth/spreadsheets"],
    )
    authed_http = google_auth_httplib2.AuthorizedHttp(creds, http=httplib2.Http(timeout=REQUEST_TIMEOUT_SEC))
    return build("sheets", "v4", http=authed_http, cache_discovery=False)


def build_youtube_services() -> tuple[Any, Any]:
    """Build YouTube Data API v3 and YouTube Analytics API v2 clients."""
    import google_auth_httplib2
    import httplib2
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build

    client_id = get_env_first("YOUTUBE_CLIENT_ID", "GOOGLE_CLIENT_ID")
    client_secret = get_env_first("YOUTUBE_CLIENT_SECRET", "GOOGLE_CLIENT_SECRET")
    refresh_token = get_env_first("YOUTUBE_REFRESH_TOKEN", "GOOGLE_REFRESH_TOKEN")

    if not (client_id and client_secret and refresh_token):
        raise RuntimeError(
            "Missing YouTube OAuth secrets: set YOUTUBE_CLIENT_ID, YOUTUBE_CLIENT_SECRET, "
            "and YOUTUBE_REFRESH_TOKEN (or legacy GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET / GOOGLE_REFRESH_TOKEN)."
        )

    creds = Credentials(
        token=None,
        refresh_token=refresh_token,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=client_id,
        client_secret=client_secret,
    )
    execute_with_retry(lambda: creds.refresh(Request()), "YouTube OAuth token refresh")

    data_http = google_auth_httplib2.AuthorizedHttp(creds, http=httplib2.Http(timeout=REQUEST_TIMEOUT_SEC))
    analytics_http = google_auth_httplib2.AuthorizedHttp(creds, http=httplib2.Http(timeout=REQUEST_TIMEOUT_SEC))

    youtube_data = build("youtube", "v3", http=data_http, cache_discovery=False)
    youtube_analytics = build("youtubeAnalytics", "v2", http=analytics_http, cache_discovery=False)
    return youtube_data, youtube_analytics


# ---------------------------------------------------------------------------
# Step A: Pull YouTube Data API v3 + Analytics API v2 (0 AI Tokens)
# ---------------------------------------------------------------------------

def _load_published_video_ids(path: Path = PUBLISHED_PATH) -> list[str]:
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return []
    records = data if isinstance(data, list) else data.get("published", []) if isinstance(data, dict) else []
    ids: list[str] = []
    for rec in records:
        vid = str((rec or {}).get("youtube_id") or "").strip()
        if vid and vid not in ids:
            ids.append(vid)
    return ids


def fetch_recent_shorts_metrics(
    youtube_data: Any,
    youtube_analytics: Any,
    min_age_hours: float = DEFAULT_MIN_AGE_HOURS,
    max_duration_sec: int = DEFAULT_MAX_DURATION_SEC,
    max_videos: int = DEFAULT_MAX_VIDEOS,
    now_utc: datetime | None = None,
) -> list[dict[str, Any]]:
    """Fetch public Shorts metadata + Data API stats + Analytics API retention metrics."""
    now = now_utc or datetime.now(timezone.utc)

    ch_resp = execute_with_retry(
        lambda: youtube_data.channels().list(part="snippet,contentDetails", mine=True).execute(),
        "youtube.channels.list",
    )
    items = ch_resp.get("items") or []
    if not items:
        raise RuntimeError("No YouTube channel found on active OAuth credentials.")

    channel_id = items[0].get("id", "")
    channel_title = str(items[0].get("snippet", {}).get("title") or "").strip()
    expected_name = get_env_first("EXPECTED_CHANNEL_NAME")
    if expected_name and channel_title.lower() != expected_name.lower():
        raise RuntimeError(
            f"Authenticated channel {channel_title!r} ({channel_id}) does not match "
            f"EXPECTED_CHANNEL_NAME={expected_name!r}."
        )
    print(f"[learn] Channel: {channel_title} ({channel_id})")

    uploads_playlist = (
        items[0].get("contentDetails", {}).get("relatedPlaylists", {}).get("uploads", "")
    )
    video_ids: list[str] = []
    seen_ids: set[str] = set()

    if uploads_playlist:
        page_token: str | None = None
        while len(video_ids) < max_videos:
            batch_size = min(50, max_videos - len(video_ids))
            pl_resp = execute_with_retry(
                lambda pt=page_token, bs=batch_size: youtube_data.playlistItems()
                .list(
                    part="contentDetails",
                    playlistId=uploads_playlist,
                    maxResults=bs,
                    pageToken=pt,
                )
                .execute(),
                "youtube.playlistItems.list",
            )
            for pl_item in pl_resp.get("items") or []:
                vid = str(pl_item.get("contentDetails", {}).get("videoId") or "").strip()
                if vid and vid not in seen_ids:
                    seen_ids.add(vid)
                    video_ids.append(vid)
            page_token = pl_resp.get("nextPageToken")
            if not page_token:
                break

    for pub_id in reversed(_load_published_video_ids()):
        if len(video_ids) >= max_videos:
            break
        if pub_id not in seen_ids:
            seen_ids.add(pub_id)
            video_ids.append(pub_id)

    if not video_ids:
        print("[learn] No uploaded videos found.")
        return []

    eligible: list[dict[str, Any]] = []
    for i in range(0, len(video_ids), 50):
        chunk = video_ids[i : i + 50]
        v_resp = execute_with_retry(
            lambda ids=chunk: youtube_data.videos()
            .list(
                part="snippet,contentDetails,statistics,status",
                id=",".join(ids),
            )
            .execute(),
            "youtube.videos.list",
        )
        for v in v_resp.get("items") or []:
            privacy = str(v.get("status", {}).get("privacyStatus") or "").lower()
            if privacy and privacy != "public":
                continue

            snippet = v.get("snippet") or {}
            content = v.get("contentDetails") or {}
            stats = v.get("statistics") or {}

            published_at_str = str(snippet.get("publishedAt") or "")
            published_dt = parse_iso_datetime(published_at_str)
            if not published_dt:
                continue
            age_hours = (now - published_dt).total_seconds() / 3600.0
            if age_hours < min_age_hours:
                continue

            duration_sec = parse_iso8601_duration(str(content.get("duration") or ""))
            if duration_sec <= 0 or duration_sec > max_duration_sec:
                continue

            vid = str(v.get("id") or "").strip()
            views = _safe_int(stats.get("viewCount"))
            likes = _safe_int(stats.get("likeCount"))
            comments = _safe_int(stats.get("commentCount"))

            eligible.append({
                "video_id": vid,
                "title": str(snippet.get("title") or "").strip(),
                "published_at": published_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "published_dt": published_dt,
                "age_hours": round(age_hours, 1),
                "duration_sec": duration_sec,
                "views": views,
                "likes": likes,
                "comments": comments,
                "average_view_duration": None,
                "average_view_percentage": None,
                "subscribers_gained": None,
                "youtube_url": _short_url(vid),
            })

    if not eligible:
        print(f"[learn] No public Shorts found older than {min_age_hours:.0f}h.")
        return []

    eligible.sort(key=lambda r: r["published_dt"], reverse=True)
    earliest_dt = min(r["published_dt"] for r in eligible)
    start_floor = now - timedelta(days=365)
    start_date = max(earliest_dt, start_floor).strftime("%Y-%m-%d")
    end_date = now.strftime("%Y-%m-%d")

    # Fetch YouTube Analytics API retention metrics gracefully (lags 24-72h).
    analytics_map: dict[str, dict[str, Any]] = {}
    analytics_available = True
    for i in range(0, len(eligible), 50):
        batch_ids = [r["video_id"] for r in eligible[i : i + 50]]
        if not analytics_available:
            break
        try:
            a_resp = execute_with_retry(
                lambda ids=batch_ids: youtube_analytics.reports()
                .query(
                    ids="channel==MINE",
                    startDate=start_date,
                    endDate=end_date,
                    metrics="views,likes,comments,averageViewDuration,averageViewPercentage,subscribersGained",
                    dimensions="video",
                    filters="video==" + ",".join(ids),
                    maxResults=len(ids),
                )
                .execute(),
                "youtubeAnalytics.reports.query",
            )
            col_headers = [h.get("name", "") for h in (a_resp.get("columnHeaders") or [])]
            for raw_row in a_resp.get("rows") or []:
                row_map = dict(zip(col_headers, raw_row))
                r_vid = str(row_map.get("video") or "").strip()
                if r_vid:
                    analytics_map[r_vid] = row_map
        except Exception as exc:
            status = _extract_http_status(exc)
            if status in {401, 403}:
                print(
                    "[learn] WARN YouTube Analytics API returned permission error "
                    "(re-run scripts/get_youtube_token.py with yt-analytics.readonly scope). "
                    "Continuing with Data API v3 stats only."
                )
            else:
                print(
                    f"[learn] WARN YouTube Analytics API unavailable ({type(exc).__name__}: {exc}). "
                    "Continuing with Data API v3 stats only."
                )
            analytics_available = False

    for rec in eligible:
        a_row = analytics_map.get(rec["video_id"])
        if a_row:
            rec["views"] = max(rec["views"], _safe_int(a_row.get("views")))
            rec["likes"] = max(rec["likes"], _safe_int(a_row.get("likes")))
            rec["comments"] = max(rec["comments"], _safe_int(a_row.get("comments")))
            avd = _safe_float(a_row.get("averageViewDuration"))
            avp = _safe_float(a_row.get("averageViewPercentage"))
            subs = a_row.get("subscribersGained")
            rec["average_view_duration"] = round(avd, 2) if avd is not None else None
            rec["average_view_percentage"] = round(avp, 2) if avp is not None else None
            rec["subscribers_gained"] = _safe_int(subs) if subs is not None else None
        rec.pop("published_dt", None)

    missing_avp = sum(1 for r in eligible if r["average_view_percentage"] is None)
    if missing_avp:
        print(
            f"[learn] INFO {missing_avp}/{len(eligible)} Shorts have delayed/unavailable Analytics retention data."
        )
    print(f"[learn] Pulled {len(eligible)} eligible Shorts (>= {min_age_hours:.0f}h old, <= {max_duration_sec}s).")
    return eligible


# ---------------------------------------------------------------------------
# Step B: Deterministic Video Classification (0 AI Tokens)
# ---------------------------------------------------------------------------

def classify_videos(videos: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Classify Shorts deterministically without using any AI tokens."""
    if not videos:
        return [], {
            "count": 0,
            "median_views": 0.0,
            "mean_views": 0.0,
            "baseline_views": 0.0,
            "counts": {},
        }

    view_list = [max(0, _safe_int(v.get("views"))) for v in videos]
    median_views = float(statistics.median(view_list))
    mean_views = float(statistics.mean(view_list))
    baseline_views = median_views if median_views > 0 else mean_views

    classified: list[dict[str, Any]] = []
    class_counts: dict[str, int] = {}

    for v in videos:
        rec = dict(v)
        views = max(0, _safe_int(rec.get("views")))
        likes = max(0, _safe_int(rec.get("likes")))
        comments = max(0, _safe_int(rec.get("comments")))
        avp = _safe_float(rec.get("average_view_percentage"))

        if (baseline_views > 0 and views >= 2.0 * baseline_views) or (avp is not None and avp >= 75.0):
            label = "WINNER"
        elif views < 400:
            label = "FLOP"
        elif 400 <= views <= 1500 and avp is not None and avp < 65.0:
            label = "STUCK_1K"
        elif avp is None:
            label = "PENDING_ANALYTICS"
        else:
            label = "AVERAGE"

        like_rate = round((likes / views) * 100.0, 2) if views > 0 else 0.0
        engagement_rate = round(((likes + comments) / views) * 100.0, 2) if views > 0 else 0.0

        rec["classification"] = label
        rec["like_rate_pct"] = like_rate
        rec["engagement_rate_pct"] = engagement_rate
        class_counts[label] = class_counts.get(label, 0) + 1
        classified.append(rec)

    summary = {
        "count": len(classified),
        "median_views": round(median_views, 1),
        "mean_views": round(mean_views, 1),
        "baseline_views": round(baseline_views, 1),
        "counts": class_counts,
    }
    return classified, summary


def select_learning_sample(classified: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Select top 3 WINNER videos and bottom 3 STUCK_1K/FLOP videos for low-token analysis."""
    winners = [v for v in classified if v["classification"] == "WINNER"]
    winners.sort(key=lambda r: (_safe_int(r.get("views")), _safe_float(r.get("average_view_percentage")) or 0.0), reverse=True)
    top_winners = winners[:3]

    # If channel has zero WINNERs yet, send top 3 non-flop videos for relative contrast.
    if not top_winners:
        fallback_top = [v for v in classified if v["classification"] in {"AVERAGE", "PENDING_ANALYTICS"}]
        fallback_top.sort(
            key=lambda r: (_safe_float(r.get("average_view_percentage")) or -1.0, _safe_int(r.get("views"))),
            reverse=True,
        )
        top_winners = fallback_top[:3]

    strugglers = [v for v in classified if v["classification"] in {"STUCK_1K", "FLOP"}]
    strugglers.sort(
        key=lambda r: (
            _safe_float(r.get("average_view_percentage")) if r.get("average_view_percentage") is not None else 999.0,
            _safe_int(r.get("views")),
        )
    )
    bottom_strugglers = strugglers[:3]
    return top_winners, bottom_strugglers


# ---------------------------------------------------------------------------
# Google Sheets Integration ('Analytics' + Topic Queue)
# ---------------------------------------------------------------------------

def ensure_analytics_tab(sheets_service: Any, sheet_id: str, tab_name: str) -> None:
    meta = execute_with_retry(
        lambda: sheets_service.spreadsheets()
        .get(spreadsheetId=sheet_id, fields="sheets.properties.title")
        .execute(),
        "sheets.spreadsheets.get",
    )
    titles = {
        str(s.get("properties", {}).get("title") or "")
        for s in (meta.get("sheets") or [])
    }
    if tab_name not in titles:
        execute_with_retry(
            lambda: sheets_service.spreadsheets()
            .batchUpdate(
                spreadsheetId=sheet_id,
                body={"requests": [{"addSheet": {"properties": {"title": tab_name}}}]},
            )
            .execute(),
            f"sheets.addSheet({tab_name})",
        )
        print(f"[learn] Created Google Sheet tab '{tab_name}'.")

    execute_with_retry(
        lambda: sheets_service.spreadsheets()
        .values()
        .update(
            spreadsheetId=sheet_id,
            range=f"'{tab_name}'!A1:P1",
            valueInputOption="RAW",
            body={"values": [ANALYTICS_HEADERS]},
        )
        .execute(),
        f"sheets.updateHeader({tab_name})",
    )


def _to_analytics_row(rec: dict[str, Any], updated_utc: str) -> list[Any]:
    return [
        rec.get("video_id", ""),
        rec.get("title", ""),
        rec.get("published_at", ""),
        rec.get("age_hours", ""),
        rec.get("duration_sec", ""),
        rec.get("views", 0),
        rec.get("likes", 0),
        rec.get("comments", 0),
        "" if rec.get("average_view_duration") is None else rec["average_view_duration"],
        "" if rec.get("average_view_percentage") is None else rec["average_view_percentage"],
        "" if rec.get("subscribers_gained") is None else rec["subscribers_gained"],
        rec.get("classification", ""),
        rec.get("like_rate_pct", 0.0),
        rec.get("engagement_rate_pct", 0.0),
        updated_utc,
        rec.get("youtube_url", ""),
    ]


def upsert_analytics_rows(
    sheets_service: Any,
    sheet_id: str,
    tab_name: str,
    classified: list[dict[str, Any]],
    updated_utc: str,
) -> tuple[int, int]:
    """Upsert classified Shorts rows into the Analytics tab keyed by Video_ID."""
    if not classified:
        return 0, 0
    ensure_analytics_tab(sheets_service, sheet_id, tab_name)

    existing_resp = execute_with_retry(
        lambda: sheets_service.spreadsheets()
        .values()
        .get(spreadsheetId=sheet_id, range=f"'{tab_name}'!A2:A")
        .execute(),
        f"sheets.getIds({tab_name})",
    )
    row_index_by_id: dict[str, int] = {}
    for offset, row_vals in enumerate(existing_resp.get("values") or [], start=2):
        if row_vals:
            vid = str(row_vals[0]).strip()
            if vid:
                row_index_by_id[vid] = offset

    updates: list[dict[str, Any]] = []
    appends: list[list[Any]] = []
    for rec in classified:
        row_values = _to_analytics_row(rec, updated_utc)
        vid = rec["video_id"]
        if vid in row_index_by_id:
            r_num = row_index_by_id[vid]
            updates.append({"range": f"'{tab_name}'!A{r_num}:P{r_num}", "values": [row_values]})
        else:
            appends.append(row_values)

    if updates:
        execute_with_retry(
            lambda: sheets_service.spreadsheets()
            .values()
            .batchUpdate(
                spreadsheetId=sheet_id,
                body={"valueInputOption": "RAW", "data": updates},
            )
            .execute(),
            f"sheets.batchUpdate({tab_name})",
        )

    if appends:
        execute_with_retry(
            lambda: sheets_service.spreadsheets()
            .values()
            .append(
                spreadsheetId=sheet_id,
                range=f"'{tab_name}'!A1:P1",
                valueInputOption="RAW",
                insertDataOption="INSERT_ROWS",
                body={"values": appends},
            )
            .execute(),
            f"sheets.append({tab_name})",
        )

    print(f"[learn] Sheet '{tab_name}' synced: {len(updates)} updated, {len(appends)} inserted.")
    return len(updates), len(appends)


def fetch_existing_topic_queue_state(sheets_service: Any, sheet_id: str, tab_name: str) -> tuple[list[str], int]:
    """Read existing Topic strings and highest numeric Sr. No. from the topic queue tab."""
    resp = execute_with_retry(
        lambda: sheets_service.spreadsheets()
        .values()
        .get(spreadsheetId=sheet_id, range=f"'{tab_name}'!A1:L")
        .execute(),
        f"sheets.getQueue({tab_name})",
    )
    values = resp.get("values") or []
    if len(values) < 2:
        return [], 0

    headers = [str(h).strip().lower() for h in values[0]]
    sr_idx = headers.index("sr. no.") if "sr. no." in headers else 0
    topic_idx = headers.index("topic") if "topic" in headers else 3

    existing_topics: list[str] = []
    max_sr = 0
    for raw_row in values[1:]:
        if sr_idx < len(raw_row):
            try:
                max_sr = max(max_sr, int(float(str(raw_row[sr_idx]).strip())))
            except ValueError:
                pass
        if topic_idx < len(raw_row):
            topic = str(raw_row[topic_idx]).strip()
            if topic:
                existing_topics.append(topic)
    return existing_topics, max_sr


def append_unique_topics(
    sheets_service: Any,
    sheet_id: str,
    tab_name: str,
    topics: list[dict[str, Any]],
) -> tuple[int, int]:
    """Deduplicate and append generated next_topics to the Shorts Topics queue tab."""
    if not topics:
        return 0, 0
    existing_topics, max_sr = fetch_existing_topic_queue_state(sheets_service, sheet_id, tab_name)
    accepted, skipped = deduplicate_topics(topics, existing_topics)

    for dup_topic, matched in skipped:
        print(f"[learn] Skipped duplicate topic {dup_topic!r} (matched {matched!r}).")

    if not accepted:
        print("[learn] No unique new topics to append.")
        return 0, len(skipped)

    rows_to_append: list[list[Any]] = []
    for offset, item in enumerate(accepted, start=1):
        sr_no = max_sr + offset
        hook = str(item.get("hook") or "").strip()
        notes = str(item.get("notes") or "").strip()
        combined_notes = f"Hook: {hook}. {notes}".strip(" .") if hook else notes
        if combined_notes and not combined_notes.endswith("."):
            combined_notes += "."
        rows_to_append.append([
            str(sr_no),
            str(item.get("series_name") or "Earth-616 Viral Singles").strip(),
            str(item.get("part") or "Part 1 of 1").strip(),
            str(item.get("topic") or "").strip(),
            str(item.get("category") or "Lore / Conflict").strip(),
            str(item.get("year") or "Earth-616").strip(),
            "Pending",
            combined_notes,
            str(item.get("primary_characters") or "").strip(),
            "",
            "",
            "",
        ])

    execute_with_retry(
        lambda: sheets_service.spreadsheets()
        .values()
        .append(
            spreadsheetId=sheet_id,
            range=f"'{tab_name}'!A1:L1",
            valueInputOption="RAW",
            insertDataOption="INSERT_ROWS",
            body={"values": rows_to_append},
        )
        .execute(),
        f"sheets.appendTopics({tab_name})",
    )
    print(f"[learn] Appended {len(rows_to_append)} unique topics to '{tab_name}' (Sr. No. {max_sr + 1}..{max_sr + len(rows_to_append)}).")
    return len(rows_to_append), len(skipped)


# ---------------------------------------------------------------------------
# Step C: Low-Token Gemini Self-Learning Synthesis (~400-600 Input Tokens)
# ---------------------------------------------------------------------------

def _compact_video_line(rec: dict[str, Any]) -> str:
    title = re.sub(r"\s*#shorts\b", "", str(rec.get("title") or ""), flags=re.IGNORECASE)
    title = re.sub(r"\s*\(Part\s*\d+[^)]*\)", "", title, flags=re.IGNORECASE)
    title = re.sub(r"\s+", " ", title).strip()[:44]
    cls = rec.get("classification", "?")
    dur = _safe_int(rec.get("duration_sec"))
    views = _safe_int(rec.get("views"))
    avp = rec.get("average_view_percentage")
    avp_s = f"{avp:.0f}%" if isinstance(avp, (int, float)) else "na"
    avd = rec.get("average_view_duration")
    avd_s = f"{avd:.0f}s" if isinstance(avd, (int, float)) else "na"
    subs = rec.get("subscribers_gained")
    subs_s = f"+{subs}" if isinstance(subs, int) else "na"
    return f"{cls}|{title}|{dur}s|{views}v|{avp_s}|{avd_s}|{subs_s}"


def build_learning_prompt(
    top_winners: list[dict[str, Any]],
    bottom_strugglers: list[dict[str, Any]],
    stats_summary: dict[str, Any],
    current_learnings: dict[str, Any],
) -> str:
    """Build a compact (~400-600 token) prompt for Gemini self-learning."""
    win_block = "\n".join(_compact_video_line(v) for v in top_winners) or "NONE"
    low_block = "\n".join(_compact_video_line(v) for v in bottom_strugglers) or "NONE"

    compact_mem = {
        "r": [r[:85] for r in current_learnings.get("active_rules", [])[:MAX_ACTIVE_RULES]],
        "m": [m[:85] for m in current_learnings.get("recent_mistakes", [])[:MAX_RECENT_MISTAKES]],
    }

    return (
        "Optimize Earth-616-Explained Marvel Shorts to break 1k plateau.\n"
        f"Stats:n={stats_summary.get('count', 0)},med={stats_summary.get('median_views', 0)}v,avg={stats_summary.get('mean_views', 0)}v\n"
        "Cols:CLS|title|dur|views|avp|avd|subs\n"
        f"TOP3:\n{win_block}\n"
        f"BOT3:\n{low_block}\n"
        f"MEM:{json.dumps(compact_mem, ensure_ascii=False, separators=(',', ':'))}\n"
        "Constraints:28-38s target,no slow intros(ban Did you know/Kya aap jaante hain),8-word conflict hook,"
        "2-3s [VISUAL CHANGE]/[ZOOM]/[SFX]/[TEXT ON SCREEN],loop end.\n"
        "Return JSON only:"
        '{"active_rules":["<=12 DO/AVOID rules <=85c"],'
        '"recent_mistakes":["<=5 1k-stall causes <=85c"],'
        '"winning_patterns":{"hook_types":[],"duration_range":"","marvel_angles":[]},'
        '"next_topics":[{"series_name":"","part":"Part 1 of 1","topic":"","hook":"~8w conflict hook","category":"","year":"","primary_characters":"","notes":"1 beat"}]}\n'
        "Provide 5 unique next_topics modeled on TOP3."
    )


def sanitize_learning_update(
    raw_update: dict[str, Any],
    previous_learnings: dict[str, Any],
    analyzed_count: int,
    now_iso: str,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Validate, cap, and merge Gemini JSON output with prior learnings."""
    if not isinstance(raw_update, dict):
        raise ValueError("Gemini output was not a JSON object.")

    new_rules = _clean_str_list(raw_update.get("active_rules"), MAX_ACTIVE_RULES, 120)
    if not new_rules:
        new_rules = list(previous_learnings.get("active_rules") or [])[:MAX_ACTIVE_RULES]

    new_mistakes = _clean_str_list(raw_update.get("recent_mistakes"), MAX_RECENT_MISTAKES, 120)
    if not new_mistakes:
        new_mistakes = list(previous_learnings.get("recent_mistakes") or [])[:MAX_RECENT_MISTAKES]

    prev_wp = previous_learnings.get("winning_patterns") or {}
    raw_wp = raw_update.get("winning_patterns") if isinstance(raw_update.get("winning_patterns"), dict) else {}
    merged_wp = {
        "hook_types": _clean_str_list(raw_wp.get("hook_types"), MAX_WINNING_ITEMS, 110) or prev_wp.get("hook_types", []),
        "duration_range": str(raw_wp.get("duration_range") or prev_wp.get("duration_range") or DEFAULT_LEARNINGS["winning_patterns"]["duration_range"]).strip()[:90],
        "marvel_angles": _clean_str_list(raw_wp.get("marvel_angles"), MAX_WINNING_ITEMS, 110) or prev_wp.get("marvel_angles", []),
    }

    updated_learnings = {
        "active_rules": new_rules[:MAX_ACTIVE_RULES],
        "winning_patterns": merged_wp,
        "last_updated": now_iso,
        "analyzed_videos_count": int(analyzed_count),
        "recent_mistakes": new_mistakes[:MAX_RECENT_MISTAKES],
    }

    raw_topics = raw_update.get("next_topics") if isinstance(raw_update.get("next_topics"), list) else []
    cleaned_topics: list[dict[str, Any]] = []
    for item in raw_topics:
        if not isinstance(item, dict):
            continue
        topic = str(item.get("topic") or "").strip()[:110]
        if not topic:
            continue
        cleaned_topics.append({
            "series_name": str(item.get("series_name") or "Earth-616 Viral Singles").strip()[:80],
            "part": str(item.get("part") or "Part 1 of 1").strip()[:24],
            "topic": topic,
            "hook": str(item.get("hook") or "").strip()[:95],
            "category": str(item.get("category") or "Lore / Conflict").strip()[:45],
            "year": str(item.get("year") or "Earth-616").strip()[:20],
            "primary_characters": str(item.get("primary_characters") or "").strip()[:120],
            "notes": str(item.get("notes") or "").strip()[:180],
        })
        if len(cleaned_topics) >= TARGET_NEXT_TOPICS:
            break

    return updated_learnings, cleaned_topics


def _parse_json_response(raw_text: str) -> dict[str, Any]:
    text = (raw_text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.DOTALL).strip()
    parsed = json.loads(text)
    if not isinstance(parsed, dict):
        raise ValueError("Expected JSON object from Gemini.")
    return parsed


def call_gemini_for_learnings(prompt: str) -> dict[str, Any] | None:
    """Call Gemini free-tier API with bounded retries, timeout, and graceful fallback."""
    api_key = get_env_first("GEMINI_API_KEY")
    if not api_key:
        print("[learn] WARN GEMINI_API_KEY not set; skipping AI learning update.")
        return None

    from google import genai
    from google.genai import types

    preferred = get_env_first("GEMINI_LEARN_MODEL", default=DEFAULT_GEMINI_MODEL)
    models = [preferred] + [m for m in FALLBACK_GEMINI_MODELS if m != preferred]

    try:
        client = genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(timeout=REQUEST_TIMEOUT_SEC * 1000),
        )
    except Exception:
        client = genai.Client(api_key=api_key)

    use_thinking_zero = True
    for model_name in models:
        for attempt in range(len(RETRY_DELAYS) + 1):
            try:
                config_kwargs: dict[str, Any] = {
                    "response_mime_type": "application/json",
                    "temperature": 0.4,
                    "max_output_tokens": 1400,
                }
                if use_thinking_zero:
                    config_kwargs["thinking_config"] = types.ThinkingConfig(thinking_budget=0)

                response = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=types.GenerateContentConfig(**config_kwargs),
                )
                return _parse_json_response(response.text or "")
            except Exception as exc:
                msg = str(exc).upper()
                if use_thinking_zero and ("THINKING" in msg or "INVALID_ARGUMENT" in msg or "400" in msg):
                    use_thinking_zero = False
                    print(f"[learn] INFO retrying {model_name} without thinking_config.")
                    continue
                if "404" in msg or "NOT_FOUND" in msg:
                    print(f"[learn] WARN model {model_name} unavailable; trying fallback model.")
                    break
                if attempt < len(RETRY_DELAYS) and _is_transient_error(exc):
                    wait = float(RETRY_DELAYS[attempt]) + random.uniform(0.3, 1.5)
                    print(
                        f"[learn] WARN Gemini {model_name} transient error (attempt {attempt + 1}): "
                        f"{type(exc).__name__}. Retrying in {wait:.1f}s..."
                    )
                    time.sleep(wait)
                    continue
                print(f"[learn] WARN Gemini {model_name} failed ({type(exc).__name__}): {exc}")
                break

    print("[learn] WARN All Gemini attempts failed (rate limit/timeout); preserving existing learnings.json.")
    return None


# ---------------------------------------------------------------------------
# Offline Dry-Run Mock Data
# ---------------------------------------------------------------------------

def _get_mock_videos() -> list[dict[str, Any]]:
    return [
        {
            "video_id": "MOCK_WIN_1",
            "title": "When Doctor Doom Ripped Out Thanos's Spine (Part 7) #shorts",
            "published_at": "2026-12-17T22:29:17Z",
            "age_hours": 300.0,
            "duration_sec": 27,
            "views": 14800,
            "likes": 910,
            "comments": 84,
            "average_view_duration": 24.1,
            "average_view_percentage": 89.3,
            "subscribers_gained": 122,
            "youtube_url": _short_url("MOCK_WIN_1"),
        },
        {
            "video_id": "MOCK_WIN_2",
            "title": "How Doctor Doom Betrayed Doctor Strange Inside Hell (Part 3) #shorts",
            "published_at": "2026-12-19T22:24:46Z",
            "age_hours": 252.0,
            "duration_sec": 28,
            "views": 6400,
            "likes": 402,
            "comments": 41,
            "average_view_duration": 21.8,
            "average_view_percentage": 77.9,
            "subscribers_gained": 58,
            "youtube_url": _short_url("MOCK_WIN_2"),
        },
        {
            "video_id": "MOCK_AVG_1",
            "title": "How Doctor Doom Overthrew Latveria in One Night (Part 5) #shorts",
            "published_at": "2026-12-11T23:01:05Z",
            "age_hours": 440.0,
            "duration_sec": 34,
            "views": 1350,
            "likes": 71,
            "comments": 9,
            "average_view_duration": 23.8,
            "average_view_percentage": 70.0,
            "subscribers_gained": 12,
            "youtube_url": _short_url("MOCK_AVG_1"),
        },
        {
            "video_id": "MOCK_STUCK_1",
            "title": "Why Young Victor Built Forbidden Science and Magic (Part 2) #shorts",
            "published_at": "2026-12-10T03:15:53Z",
            "age_hours": 485.0,
            "duration_sec": 49,
            "views": 1020,
            "likes": 34,
            "comments": 2,
            "average_view_duration": 25.4,
            "average_view_percentage": 51.8,
            "subscribers_gained": 4,
            "youtube_url": _short_url("MOCK_STUCK_1"),
        },
        {
            "video_id": "MOCK_STUCK_2",
            "title": "Inside God Emperor Doom's Rule Over Battleworld (Part 5) #shorts",
            "published_at": "2026-12-16T22:28:33Z",
            "age_hours": 324.0,
            "duration_sec": 46,
            "views": 890,
            "likes": 29,
            "comments": 3,
            "average_view_duration": 26.2,
            "average_view_percentage": 57.0,
            "subscribers_gained": 3,
            "youtube_url": _short_url("MOCK_STUCK_2"),
        },
        {
            "video_id": "MOCK_FLOP_1",
            "title": "The Final Incursion Context Recap (Part 3) #shorts",
            "published_at": "2026-12-13T23:01:17Z",
            "age_hours": 395.0,
            "duration_sec": 52,
            "views": 240,
            "likes": 9,
            "comments": 0,
            "average_view_duration": 19.5,
            "average_view_percentage": 37.5,
            "subscribers_gained": 0,
            "youtube_url": _short_url("MOCK_FLOP_1"),
        },
        {
            "video_id": "MOCK_PEND_1",
            "title": "The Tragic Sacrifice That Freed Cynthia's Soul (Part 4) #shorts",
            "published_at": "2026-12-27T21:02:10Z",
            "age_hours": 58.0,
            "duration_sec": 29,
            "views": 780,
            "likes": 45,
            "comments": 5,
            "average_view_duration": None,
            "average_view_percentage": None,
            "subscribers_gained": None,
            "youtube_url": _short_url("MOCK_PEND_1"),
        },
    ]


def _get_mock_gemini_response() -> dict[str, Any]:
    return {
        "active_rules": [
            "DO: Open first 8 words with icon + physical clash, betrayal, or lethal feat.",
            "AVOID: Slow intros ('Did you know', 'Kya aap jaante hain', 'In Part', recaps).",
            "DO: Keep target 28-38s tight pacing with zero filler setup lines.",
            "DO: Trigger [VISUAL CHANGE], [ZOOM], [SFX], [TEXT ON SCREEN] every 2-3s.",
            "DO: Spotlight 1 instant duel or betrayal (max 2 Marvel characters).",
            "DO: Contrast brutal Earth-616 feats against softer MCU portrayals.",
            "DO: Use 'When/How [Icon] [Extreme Action]' title structure under 85 chars.",
            "DO: End abruptly on the twist or em-dash loop with zero spoken CTA.",
            "DO: Flash 2-4 bold uppercase shock words inside Frame-1 mobile safe zone.",
            "DO: Pin a spicy power-scaling debate comment to fuel loop replays.",
            "AVOID: Lore-dump worldbuilding titles like 'Rule Over' or 'Context Recap'.",
            "AVOID: Videos over 40s that repeat previously explained series facts.",
            "EXTRA_RULE_OVER_CAP_13: Should be trimmed by cap guard.",
        ],
        "recent_mistakes": [
            "46-52s lore recaps stalled at ~1k with 37-57% AVP due to slow openings.",
            "Worldbuilding titles without a direct clash hook suppressed swipe-stop rate.",
            "Multiple side characters and timeline setup diluted the core conflict.",
            "Static segments longer than 3s caused mid-video retention drop-off.",
            "Generic episode recap endings failed to loop viewers back to Line 0.",
            "EXTRA_MISTAKE_OVER_CAP_6: Should be trimmed by cap guard.",
        ],
        "winning_patterns": {
            "hook_types": [
                "One-second fatal feat vs iconic villain/hero",
                "Instant betrayal inside a desperate alliance",
                "MCU vs Earth-616 brutality contrast",
            ],
            "duration_range": "26-34s peak retention band",
            "marvel_angles": [
                "Doctor Doom vs Thanos / cosmic titans",
                "Sorcerer betrayals and Hell deals",
                "Zero-mercy villain executions cut from MCU",
            ],
        },
        "next_topics": [
            {
                "series_name": "Earth-616 Viral Clashes",
                "part": "Part 1 of 1",
                "topic": "When Doctor Doom Ripped Out Thanos's Spine",
                "hook": "Doom killed Thanos bare-handed in one brutal second.",
                "category": "Villain Clash",
                "year": "2015",
                "primary_characters": "Doctor Doom, Thanos",
                "notes": "Duplicate sample topic to verify deduplication skips it.",
            },
            {
                "series_name": "Earth-616 Viral Clashes",
                "part": "Part 1 of 1",
                "topic": "How Sentry Ripped Ares Completely In Half",
                "hook": "Sentry tore the God of War straight apart.",
                "category": "Brutal Clash",
                "year": "2010",
                "primary_characters": "Sentry, Ares",
                "notes": "Siege #2 shock execution that stunned the Avengers.",
            },
            {
                "series_name": "Earth-616 Viral Clashes",
                "part": "Part 1 of 1",
                "topic": "When Scarlet Witch Erased Almost Every Mutant Alive",
                "hook": "Three whispered words wiped out millions of mutants.",
                "category": "Reality Horror",
                "year": "2005",
                "primary_characters": "Scarlet Witch, Magneto",
                "notes": "House of M breakdown ending in 'No more mutants.'",
            },
            {
                "series_name": "Earth-616 Viral Clashes",
                "part": "Part 1 of 1",
                "topic": "How Knull Beheaded a Celestial With One Swing",
                "hook": "Before Earth existed, Knull slaughtered a living god.",
                "category": "Cosmic Horror",
                "year": "2018",
                "primary_characters": "Knull, Celestial",
                "notes": "Forging of All-Black the Necrosword inside Knowhere.",
            },
            {
                "series_name": "Earth-616 Viral Clashes",
                "part": "Part 1 of 1",
                "topic": "Why Magneto Ripped Wolverine's Adamantium Right Out",
                "hook": "Magneto peeled every ounce of metal from Wolverine.",
                "category": "Brutal Clash",
                "year": "1993",
                "primary_characters": "Magneto, Wolverine",
                "notes": "Fatal Attractions X-Men #25 turning point.",
            },
        ],
    }


def run_dry_run() -> int:
    print("=" * 72)
    print("  EARTH-616 SELF-LEARNING — DRY RUN (MOCK DATA, 0 API QUOTA, NO WRITES)")
    print("=" * 72)

    current_learnings = load_learnings()
    mock_videos = _get_mock_videos()
    classified, stats = classify_videos(mock_videos)

    print(
        f"\n[Step B] Baseline: n={stats['count']}, median={stats['median_views']} views, "
        f"mean={stats['mean_views']} views | counts={stats['counts']}"
    )
    for rec in classified:
        print("  " + _compact_video_line(rec))

    top_winners, bottom_strugglers = select_learning_sample(classified)
    prompt = build_learning_prompt(top_winners, bottom_strugglers, stats, current_learnings)
    est_tokens = estimate_tokens(prompt)
    print(f"\n[Step C] Gemini prompt preview (~{est_tokens} est. input tokens, {len(prompt)} chars):")
    print("-" * 72)
    print(prompt)
    print("-" * 72)

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    updated, topics = sanitize_learning_update(
        _get_mock_gemini_response(), current_learnings, stats["count"], now_iso
    )
    print(
        f"\n[Validation] active_rules={len(updated['active_rules'])} (cap {MAX_ACTIVE_RULES}), "
        f"recent_mistakes={len(updated['recent_mistakes'])} (cap {MAX_RECENT_MISTAKES}), "
        f"next_topics={len(topics)}"
    )

    existing_mock_queue = [
        "When Doctor Doom Effortlessly Ripped Out Thanos's Spine",
        "How Doctor Doom Betrayed Doctor Strange Inside Hell",
    ]
    accepted, skipped = deduplicate_topics(topics, existing_mock_queue)
    print(f"[Dedup Check] accepted={len(accepted)}, skipped_duplicates={len(skipped)}")
    for dup, matched in skipped:
        print(f"  SKIPPED: {dup!r} -> matched existing {matched!r}")
    for idx, t in enumerate(accepted, start=1):
        print(f"  QUEUE {idx}: {t['topic']} | Hook: {t['hook']}")

    print("\n[OK] Dry run complete. No files modified and no external APIs called.")
    return 0


# ---------------------------------------------------------------------------
# Main Entrypoint
# ---------------------------------------------------------------------------

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Earth-616-Explained YouTube Shorts Analytics & Self-Learning Loop"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run classification, prompt formatting, and deduplication on mock data without API calls or writes.",
    )
    parser.add_argument(
        "--min-age-hours",
        type=float,
        default=DEFAULT_MIN_AGE_HOURS,
        help="Minimum video age in hours before analyzing (default: 48).",
    )
    parser.add_argument(
        "--max-duration",
        type=int,
        default=DEFAULT_MAX_DURATION_SEC,
        help="Maximum video duration in seconds to treat as a Short (default: 180).",
    )
    parser.add_argument(
        "--max-videos",
        type=int,
        default=DEFAULT_MAX_VIDEOS,
        help="Maximum recent uploads to inspect (default: 50).",
    )
    return parser.parse_args()


def main() -> int:
    load_dotenv_file()
    args = parse_args()

    if args.dry_run:
        return run_dry_run()

    sheet_id = get_env_first("GOOGLE_SHEET_ID", "SHORTS_SHEET_ID")
    analytics_tab = get_env_first("ANALYTICS_SHEET_TAB", default=DEFAULT_ANALYTICS_TAB)
    topic_tab = get_env_first("TOPIC_QUEUE_TAB", "SHORTS_SHEET_TAB", default=DEFAULT_TOPIC_TAB)

    if not sheet_id:
        raise RuntimeError("Missing GOOGLE_SHEET_ID (or legacy SHORTS_SHEET_ID) environment variable.")

    youtube_data, youtube_analytics = build_youtube_services()
    sheets_service = build_sheets_service()

    # Step A: Pull Shorts metadata + stats + retention (0 AI tokens)
    videos = fetch_recent_shorts_metrics(
        youtube_data=youtube_data,
        youtube_analytics=youtube_analytics,
        min_age_hours=args.min_age_hours,
        max_duration_sec=args.max_duration,
        max_videos=args.max_videos,
    )
    if not videos:
        print("[learn] No eligible Shorts to analyze yet. Exiting cleanly without modifying learnings.json.")
        return 0

    # Step B: Deterministic classification (0 AI tokens)
    classified, stats = classify_videos(videos)
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(
        f"[learn] Classification summary: n={stats['count']}, median={stats['median_views']}v, "
        f"mean={stats['mean_views']}v, counts={stats['counts']}"
    )

    try:
        upsert_analytics_rows(sheets_service, sheet_id, analytics_tab, classified, now_iso)
    except Exception as exc:
        print(f"[learn] WARN failed to update '{analytics_tab}' tab: {type(exc).__name__}: {exc}")

    # Step C: Low-token Gemini self-learning update
    current_learnings = load_learnings()
    top_winners, bottom_strugglers = select_learning_sample(classified)
    prompt = build_learning_prompt(top_winners, bottom_strugglers, stats, current_learnings)
    print(f"[learn] Sending compact summary to Gemini (~{estimate_tokens(prompt)} est. input tokens).")

    raw_update = call_gemini_for_learnings(prompt)
    if raw_update is None:
        return 0

    try:
        updated_learnings, next_topics = sanitize_learning_update(
            raw_update, current_learnings, stats["count"], now_iso
        )
    except Exception as exc:
        print(f"[learn] WARN invalid Gemini JSON payload ({exc}); keeping previous learnings.json.")
        return 0

    save_learnings_atomic(updated_learnings, LEARNINGS_PATH)
    print(
        f"[learn] Saved {LEARNINGS_PATH.name} "
        f"(active_rules={len(updated_learnings['active_rules'])}, "
        f"recent_mistakes={len(updated_learnings['recent_mistakes'])}, "
        f"analyzed_videos_count={updated_learnings['analyzed_videos_count']})."
    )

    if next_topics:
        try:
            append_unique_topics(sheets_service, sheet_id, topic_tab, next_topics)
        except Exception as exc:
            print(f"[learn] WARN failed to append topics to '{topic_tab}' tab: {type(exc).__name__}: {exc}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
