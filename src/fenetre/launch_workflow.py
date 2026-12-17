import json
import logging
import os
import re
import shlex
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import requests

from fenetre.image_profiles import apply_image_profile
from fenetre.ptz import goto_preset, set_tour_state

logger = logging.getLogger(__name__)


class LaunchWorkflowError(RuntimeError):
    pass


SENSITIVE_QUERY_KEYS = {
    "auth",
    "authorization",
    "pass",
    "passwd",
    "password",
    "pwd",
    "secret",
    "token",
}

LOCAL_RTSP_RECORDING_VENDORS = {"local_rtsp", "local-rtsp", "sunba", "sunba_local"}
_local_rtsp_recorders: Dict[str, Dict[str, Any]] = {}
# Recordings being rewritten from fragmented to regular MP4 after a launch.
_finalizing_paths: set = set()
_finalizing_lock = threading.Lock()
LOCAL_RTSP_MIN_RESTART_S = 20
# A recorder whose file hasn't grown for this long is restarted even though
# ffmpeg is still running: over a congested mesh link the RTSP session can
# stay open (keepalives answered) while no video arrives, and ffmpeg's socket
# timeout never fires.
LOCAL_RTSP_STALL_S = 45
# Parts smaller than this hold no usable video (headers only) and are removed
# when the recording stops so they don't show up as broken clips.
LOCAL_RTSP_MIN_PART_BYTES = 16 * 1024


def local_rtsp_recording_active(camera_name: str) -> bool:
    """True if a local_rtsp launch recording's ffmpeg process is currently
    running for this camera. Cameras with no recording API (e.g. Sunba)
    record via a direct ffmpeg RTSP session started by
    _execute_local_rtsp_record_action rather than through go2rtc, so this is
    used to avoid tearing down/reopening go2rtc's own RTSP connection to the
    same camera while that's in progress.
    """
    for recorder in list(_local_rtsp_recorders.values()):
        if not isinstance(recorder, dict) or recorder.get("camera") != camera_name:
            continue
        process = recorder.get("process")
        if process is not None and process.poll() is None:
            return True
    return False


def _sanitize_url_for_logs(url: str) -> str:
    try:
        parsed = urlsplit(str(url))
    except Exception:
        return str(url)

    netloc = parsed.netloc
    if "@" in netloc:
        credentials, host = netloc.rsplit("@", 1)
        if ":" in credentials:
            username, _password = credentials.split(":", 1)
            netloc = f"{username}:***@{host}"
        else:
            netloc = f"***@{host}"

    redacted_query = []
    for key, value in parse_qsl(parsed.query, keep_blank_values=True):
        if key.lower() in SENSITIVE_QUERY_KEYS:
            redacted_query.append((key, "***"))
        else:
            redacted_query.append((key, value))
    return urlunsplit(
        (
            parsed.scheme,
            netloc,
            parsed.path,
            urlencode(redacted_query, safe="*"),
            parsed.fragment,
        )
    )


def _redact(value: Any) -> Any:
    if isinstance(value, str):
        return _sanitize_url_for_logs(value)
    if isinstance(value, list):
        return [_redact(item) for item in value]
    if isinstance(value, dict):
        redacted = {}
        for key, item in value.items():
            if str(key).lower() in SENSITIVE_QUERY_KEYS:
                redacted[key] = "***"
            else:
                redacted[key] = _redact(item)
        return redacted
    return value


def _sanitize_command_for_logs(command: list[str]) -> str:
    return " ".join(
        shlex.quote(_sanitize_url_for_logs(part) if "://" in part else str(part))
        for part in command
    )


def launch_workflow_config(config: Dict[str, Any]) -> Dict[str, Any]:
    global_config = config.get("global") or {}
    workflow = global_config.get("launch_workflow") or global_config.get(
        "rocket_launches"
    )
    return workflow if isinstance(workflow, dict) else {}


def _bool_config(value: Any, default: bool = False) -> bool:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _slug(value: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9_-]+", "-", str(value or "").strip()).strip("-")
    return slug or "launch"


def _parse_datetime(value: Any) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        text = str(value).strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _parse_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _nested(raw: Dict[str, Any], *keys: str) -> Any:
    value: Any = raw
    for key in keys:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


def normalize_launch_event(
    raw: Dict[str, Any], index: int = 0
) -> Dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    launch_time = _parse_datetime(
        raw.get("launch_time_utc")
        or raw.get("launch_time")
        or raw.get("net")
        or raw.get("window_start")
        or raw.get("date_utc")
    )
    if not launch_time:
        return None
    provider = (
        raw.get("provider")
        or _nested(raw, "launch_service_provider", "name")
        or _nested(raw, "rocket", "configuration", "manufacturer", "name")
        or _nested(raw, "rocket", "configuration", "family")
        or ""
    )
    pad = (
        raw.get("pad")
        if isinstance(raw.get("pad"), str)
        else _nested(raw, "pad", "name")
    )
    location = (
        raw.get("location")
        or _nested(raw, "pad", "location", "name")
        or _nested(raw, "launchpad", "locality")
        or ""
    )
    status = raw.get("status")
    if isinstance(status, dict):
        status = status.get("name") or status.get("abbrev")
    name = raw.get("name") or _nested(raw, "mission", "name") or f"Launch {index + 1}"
    # event_id is templated into hook download_path/command values (see
    # _action_context) and used directly as a filesystem directory name
    # (list_past_launch_recordings, _default_launch_download_path). It comes
    # from an external, potentially spoofable schedule_url/schedule_file
    # source, so it's slugified unconditionally -- not just on the "name"
    # fallback -- to rule out path traversal via a crafted "id"/"slug" value
    # like "../../../etc/cron.d/x".
    event_id = _slug(str(raw.get("id") or raw.get("slug") or name).strip())
    # Launch Library 2 lists booster landings only with mode=detailed. Any
    # booster flying back (Falcon Heavy side boosters too) counts as RTLS.
    stages = _nested(raw, "rocket", "launcher_stage")
    landing_types = [
        _nested(stage, "landing", "type", "abbrev")
        for stage in (stages if isinstance(stages, list) else [])
        if isinstance(stage, dict)
    ]
    landing = (
        "RTLS" if "RTLS" in landing_types else next(filter(None, landing_types), "")
    )
    return {
        "id": event_id,
        "name": str(name),
        "provider": str(provider or ""),
        "location": str(location or ""),
        "pad": str(pad or ""),
        "status": str(status or ""),
        "landing": str(landing or ""),
        "launch_time_utc": launch_time.isoformat(),
        "launch_timestamp": launch_time.timestamp(),
        "raw": raw,
    }


# A return-to-launch-site booster lands about 7.5 minutes after liftoff,
# well after the cameras lose the climbing rocket. It is recorded as a
# second event "<id>-landing" at that time, so the same plans, cameras,
# presets and windows apply, and its files say "landing".
# shortcut: the landing type is read from every schedule refresh, not saved
# when recording starts, so a type change on Launch Library mid-recording can
# drop or shorten the landing recording; save it in launch_attempts if that
# ever happens in practice.
RTLS_LANDING_DELAY_S = 450


def _records_landing_separately(pre_seconds: int, post_seconds: int) -> bool:
    """False when the launch window already reaches the landing window, so the
    launch recording covers the landing and a second one would overlap it."""
    return pre_seconds + post_seconds < RTLS_LANDING_DELAY_S


def _event_post_seconds(
    event: Dict[str, Any], pre_seconds: int, post_seconds: int
) -> int:
    """A launch whose landing window would overlap its own window records
    through the landing in one window instead: one stream per camera, and no
    launch stop cutting the landing recording."""
    if event.get("landing") == "RTLS" and not _records_landing_separately(
        pre_seconds, post_seconds
    ):
        return post_seconds + RTLS_LANDING_DELAY_S
    return post_seconds


def _skip_landing(event: Dict[str, Any], pre_seconds: int, post_seconds: int) -> bool:
    """The landing event has nothing to do when its launch records through it."""
    return bool(event.get("landing_of")) and not _records_landing_separately(
        pre_seconds, post_seconds
    )


def _rtls_landing_event(event: Dict[str, Any]) -> Dict[str, Any]:
    landing_ts = event["launch_timestamp"] + RTLS_LANDING_DELAY_S
    return {
        **event,
        "id": f"{event['id']}-landing",
        "landing_of": event["id"],
        "name": f"{event['name']} (landing)",
        "landing": "",
        "launch_time_utc": datetime.fromtimestamp(landing_ts, timezone.utc).isoformat(),
        "launch_timestamp": landing_ts,
    }


# The public schedule API is rate limited (roughly 15 requests an hour
# unauthenticated) and sometimes slow, while due actions are checked every
# few seconds and the dashboard previews on every page view. So the
# downloaded schedule is cached for refresh_interval_s, kept on disk to
# survive restarts, and reused when a download fails.
_schedule_cache_lock = threading.Lock()
_schedule_cache: Dict[str, Any] = {}


def _schedule_cache_path(config: Dict[str, Any] | None) -> str | None:
    state_path = _state_path(config) if config else None
    if not state_path:
        return None
    return os.path.join(os.path.dirname(state_path), "launch_schedule_cache.json")


def _load_cached_schedule(url: str, path: str | None) -> Dict[str, Any] | None:
    cached = _schedule_cache.get(url)
    if cached is None and path and os.path.exists(path):
        try:
            with open(path, "r") as cache_file:
                on_disk = json.load(cache_file)
            if isinstance(on_disk, dict) and on_disk.get("url") == url:
                cached = on_disk
                _schedule_cache[url] = cached
        except (OSError, ValueError):
            cached = None
    return cached


def _store_cached_schedule(url: str, path: str | None, raw_data: Any) -> None:
    entry = {"url": url, "fetched_at": time.time(), "data": raw_data}
    _schedule_cache[url] = entry
    if not path:
        return
    tmp_path = f"{path}.tmp-{os.getpid()}"
    try:
        with open(tmp_path, "w") as cache_file:
            json.dump(entry, cache_file)
        os.replace(tmp_path, path)
    except OSError as exc:
        logger.warning("Could not save launch schedule cache %s: %s", path, exc)
        if os.path.exists(tmp_path):
            os.remove(tmp_path)


# Around a matching launch the schedule is checked more often, so a hold or
# scrub announced in the last minutes moves the recording window in time.
# The free schedule API allows about 15 requests an hour, so this stays at
# 5 minutes or more.
NEAR_LAUNCH_REFRESH_S = 300
NEAR_LAUNCH_LEAD_S = 30 * 60


def _near_matching_launch(
    workflow: Dict[str, Any], raw_data: Any, now_ts: float | None = None
) -> bool:
    now_ts = time.time() if now_ts is None else now_ts
    try:
        events = _events_from_raw(raw_data)
    except LaunchWorkflowError:
        return False
    default_post = int(workflow.get("default_post_seconds") or 600)
    for event in events:
        for _plan_id, plan in _plans(workflow):
            if not _bool_config(plan.get("enabled"), True):
                continue
            if not _event_matches(event, plan.get("match") or {}):
                continue
            launch_ts = float(event["launch_timestamp"])
            pre = int(
                plan.get("pre_seconds") or workflow.get("default_pre_seconds") or 60
            )
            post = _event_post_seconds(
                event, pre, int(plan.get("post_seconds") or default_post)
            )
            if launch_ts - NEAR_LAUNCH_LEAD_S <= now_ts <= launch_ts + post + 600:
                return True
    return False


def _fetch_schedule_url(workflow: Dict[str, Any], config: Dict[str, Any] | None) -> Any:
    url = str(workflow.get("schedule_url"))
    max_age = max(60, int(float(workflow.get("refresh_interval_s") or 300)))
    path = _schedule_cache_path(config)
    with _schedule_cache_lock:
        cached = _load_cached_schedule(url, path)
        if cached and _near_matching_launch(workflow, cached.get("data")):
            near_refresh = max(
                120,
                int(
                    float(
                        workflow.get("near_launch_refresh_s") or NEAR_LAUNCH_REFRESH_S
                    )
                ),
            )
            max_age = min(max_age, near_refresh)
        if cached and time.time() - float(cached.get("fetched_at") or 0) < max_age:
            return cached["data"]
        try:
            response = requests.get(
                url,
                timeout=float(workflow.get("schedule_timeout_s") or 10),
            )
            response.raise_for_status()
            raw_data = response.json()
        except Exception as exc:
            if cached is None:
                raise
            age_min = (time.time() - float(cached.get("fetched_at") or 0)) / 60
            logger.warning(
                "Launch schedule download failed (%s); using the copy from "
                "%.0f minutes ago.",
                exc,
                age_min,
            )
            # Don't retry on every 15 s tick; wait about a minute.
            cached["fetched_at"] = time.time() - max_age + 60
            return cached["data"]
        _store_cached_schedule(url, path, raw_data)
        return raw_data


def _source_events(
    workflow: Dict[str, Any], config: Dict[str, Any] | None = None
) -> list[Dict[str, Any]]:
    if isinstance(workflow.get("schedule_events"), list):
        raw_data = workflow.get("schedule_events")
    elif workflow.get("schedule_file"):
        with open(str(workflow.get("schedule_file")), "r") as schedule_file:
            raw_data = json.load(schedule_file)
    elif workflow.get("schedule_url"):
        raw_data = _fetch_schedule_url(workflow, config)
    else:
        raw_data = []
    return _events_from_raw(raw_data)


def _events_from_raw(raw_data: Any) -> list[Dict[str, Any]]:
    if isinstance(raw_data, dict):
        if isinstance(raw_data.get("results"), list):
            raw_data = raw_data["results"]
        elif isinstance(raw_data.get("launches"), list):
            raw_data = raw_data["launches"]
        else:
            raw_data = [raw_data]
    if not isinstance(raw_data, list):
        raise LaunchWorkflowError("launch schedule source did not return a list.")

    events = []
    for index, raw in enumerate(raw_data):
        event = normalize_launch_event(raw, index)
        if event:
            events.append(event)
            if event["landing"] == "RTLS":
                events.append(_rtls_landing_event(event))
    return events


def _contains_any(value: str, needles: list[Any]) -> bool:
    if not needles:
        return True
    haystack = str(value or "").casefold()
    return any(str(needle).casefold() in haystack for needle in needles)


def _event_matches(event: Dict[str, Any], match: Dict[str, Any]) -> bool:
    if not isinstance(match, dict):
        return True
    checks = (
        ("providers", event.get("provider", "")),
        ("locations", event.get("location", "")),
        ("pads", event.get("pad", "")),
        ("names", event.get("name", "")),
        ("statuses", event.get("status", "")),
    )
    for key, value in checks:
        configured = match.get(key) or []
        if isinstance(configured, str):
            configured = [configured]
        if configured and not _contains_any(str(value), list(configured)):
            return False
    keywords = match.get("keywords") or []
    if isinstance(keywords, str):
        keywords = [keywords]
    combined = " ".join(
        str(event.get(key, "")) for key in ("name", "provider", "location", "pad")
    )
    return _contains_any(combined, list(keywords))


def _plans(workflow: Dict[str, Any]) -> list[tuple[str, Dict[str, Any]]]:
    plans = workflow.get("plans") or {}
    if isinstance(plans, list):
        return [
            (str(plan.get("id") or plan.get("name") or f"plan-{idx + 1}"), plan)
            for idx, plan in enumerate(plans)
            if isinstance(plan, dict)
        ]
    if isinstance(plans, dict):
        return [
            (str(plan_id), plan)
            for plan_id, plan in plans.items()
            if isinstance(plan, dict)
        ]
    return []


def _plan_by_id(workflow: Dict[str, Any], plan_id: str) -> Dict[str, Any]:
    for candidate_id, plan in _plans(workflow):
        if candidate_id == plan_id:
            return plan
    return {}


def _first_text(*values: Any) -> str:
    for value in values:
        if value is None:
            continue
        text = str(value).strip()
        if text:
            return text
    return ""


def _urls_from_text(value: Any) -> list[str]:
    if not value:
        return []
    text = str(value)
    matches = re.findall(r"(?:https?|rtsp)://[^\s'\"<>]+", text)
    return [match.rstrip("),]") for match in matches]


def _candidate_camera_urls(camera_config: Dict[str, Any]) -> list[str]:
    candidates = []
    for key in ("url", "rtsp_url", "ptz_rtsp_url"):
        candidates.extend(_urls_from_text(camera_config.get(key)))
    candidates.extend(_urls_from_text(camera_config.get("local_command")))
    return candidates


def _query_value(parsed, *keys: str) -> str:
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    for key in keys:
        if query.get(key):
            return query[key]
    return ""


def _camera_network_context(camera_config: Dict[str, Any]) -> Dict[str, Any]:
    ptz_config = camera_config.get("ptz") or {}
    if not isinstance(ptz_config, dict):
        ptz_config = {}
    image_profiles = camera_config.get("image_profiles") or {}
    if not isinstance(image_profiles, dict):
        image_profiles = {}
    http_auth = camera_config.get("http_auth") or {}
    if not isinstance(http_auth, dict):
        http_auth = {}

    parsed_urls = []
    for url in _candidate_camera_urls(camera_config):
        try:
            parsed_urls.append(urlsplit(url))
        except Exception:
            continue
    http_url = next(
        (url for url in parsed_urls if url.scheme in {"http", "https"}), None
    )
    any_url = http_url or (parsed_urls[0] if parsed_urls else None)

    host = _first_text(
        image_profiles.get("host"),
        ptz_config.get("http_host"),
        ptz_config.get("host"),
        ptz_config.get("ip"),
        http_url.hostname if http_url else "",
        any_url.hostname if any_url else "",
    )
    scheme = _first_text(
        image_profiles.get("scheme"),
        camera_config.get("http_scheme"),
        http_url.scheme if http_url else "",
        "http",
    )
    http_port = _parse_int(
        _first_text(
            image_profiles.get("http_port"),
            camera_config.get("http_port"),
            http_url.port if http_url else "",
        ),
        443 if scheme == "https" else 80,
    )
    channel = _parse_int(
        _first_text(
            image_profiles.get("channel"),
            camera_config.get("channel"),
            ptz_config.get("channel"),
            _query_value(http_url, "channel", "chn") if http_url else "",
        ),
        0,
    )
    username = _first_text(
        image_profiles.get("username"),
        ptz_config.get("username"),
        http_auth.get("username"),
        _query_value(http_url, "user", "username") if http_url else "",
        http_url.username if http_url else "",
        any_url.username if any_url else "",
    )
    password = _first_text(
        image_profiles.get("password"),
        ptz_config.get("password"),
        http_auth.get("password"),
        _query_value(http_url, "password", "passwd", "pwd") if http_url else "",
        http_url.password if http_url else "",
        any_url.password if any_url else "",
    )
    return {
        "host": host,
        "ip": host,
        "scheme": scheme,
        "http_port": http_port,
        "port": http_port,
        "channel": channel,
        "username": username,
        "password": password,
        # Same default as snapshot capture (compat.py): .local.mesh HTTPS
        # cameras are self-signed, so verification is opt-in.
        "verify_ssl": _bool_config(camera_config.get("verify_ssl"), False),
    }


def _phase_for_event(
    event: Dict[str, Any],
    now: datetime,
    pre_seconds: int,
    post_seconds: int,
) -> str:
    launch_ts = float(event["launch_timestamp"])
    now_ts = now.timestamp()
    if now_ts < launch_ts - pre_seconds:
        return "pending"
    if now_ts < launch_ts:
        return "prelaunch"
    if now_ts <= launch_ts + post_seconds:
        return "recording"
    return "complete"


def preview_launch_workflow(
    config: Dict[str, Any],
    now: datetime | None = None,
) -> Dict[str, Any]:
    workflow = launch_workflow_config(config)
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    enabled = _bool_config(workflow.get("enabled"), False)
    if not enabled:
        return {
            "ok": True,
            "enabled": False,
            "dry_run": _bool_config(workflow.get("dry_run"), True),
            "now": now.isoformat(),
            "events": [],
        }
    default_pre = int(workflow.get("default_pre_seconds") or 60)
    default_post = int(workflow.get("default_post_seconds") or 600)
    lookahead_seconds = int(float(workflow.get("lookahead_hours") or 168) * 3600)
    events = []
    for event in _source_events(workflow, config):
        if event["launch_timestamp"] < now.timestamp() - default_post:
            continue
        if event["launch_timestamp"] > now.timestamp() + lookahead_seconds:
            continue
        event_plans = []
        for plan_id, plan in _plans(workflow):
            if not _bool_config(plan.get("enabled"), True):
                continue
            if not _event_matches(event, plan.get("match") or {}):
                continue
            pre_seconds = int(plan.get("pre_seconds") or default_pre)
            post_seconds = int(plan.get("post_seconds") or default_post)
            if _skip_landing(event, pre_seconds, post_seconds):
                continue
            post_seconds = _event_post_seconds(event, pre_seconds, post_seconds)
            camera_plans = (
                plan.get("cameras") if isinstance(plan.get("cameras"), dict) else {}
            )
            camera_details = []
            for camera_name, camera_plan in sorted(camera_plans.items()):
                if not isinstance(camera_plan, dict):
                    continue
                record = camera_plan.get("record") or {}
                if not isinstance(record, dict):
                    record = {}
                camera_details.append(
                    {
                        "name": str(camera_name),
                        "preset": str(camera_plan.get("preset") or ""),
                        "image_profile": str(camera_plan.get("image_profile") or ""),
                        "pause_tour": _bool_config(
                            camera_plan.get("pause_tour"), False
                        ),
                        "record": bool(
                            _record_vendor(record)
                            or record.get("start_url")
                            or record.get("start_command")
                            or record.get("stop_url")
                            or record.get("stop_command")
                            or record.get("download_url")
                            or record.get("download_command")
                        ),
                        "skip_when_full_viewers": _bool_config(
                            record.get("skip_when_full_viewers"), False
                        ),
                    }
                )
            event_plans.append(
                {
                    "id": plan_id,
                    "phase": _phase_for_event(event, now, pre_seconds, post_seconds),
                    "pre_seconds": pre_seconds,
                    "post_seconds": post_seconds,
                    "cameras": [camera["name"] for camera in camera_details],
                    "camera_details": camera_details,
                }
            )
        if event.get("landing_of") and not event_plans:
            continue
        events.append(
            {key: value for key, value in event.items() if key != "raw"}
            | {"plans": event_plans}
        )
    return {
        "ok": True,
        "enabled": enabled,
        "dry_run": _bool_config(workflow.get("dry_run"), True),
        "now": now.isoformat(),
        "events": events,
    }


def _action_context(
    event: Dict[str, Any],
    plan_id: str,
    camera_name: str,
    camera_config: Dict[str, Any],
    active_full_viewers: int = 0,
) -> Dict[str, Any]:
    network = _camera_network_context(camera_config)
    context = {
        "camera": camera_name,
        "plan": plan_id,
        "launch_id": event.get("id", ""),
        "launch_name": event.get("name", ""),
        "launch_time_utc": event.get("launch_time_utc", ""),
        "provider": event.get("provider", ""),
        "location": event.get("location", ""),
        "pad": event.get("pad", ""),
        "active_full_viewers": active_full_viewers,
    }
    context.update(network)
    return context


def _timezone_for_config(config: Dict[str, Any]):
    timezone_name = str((config.get("global") or {}).get("timezone") or "UTC")
    try:
        return ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError:
        return timezone.utc


def _record_window(
    config: Dict[str, Any],
    workflow: Dict[str, Any],
    plan: Dict[str, Any],
    event: Dict[str, Any],
) -> Dict[str, datetime]:
    launch_time = _parse_datetime(event.get("launch_time_utc"))
    if not launch_time:
        raise LaunchWorkflowError("launch event has no usable launch_time_utc.")
    pre_seconds = int(
        plan.get("pre_seconds") or workflow.get("default_pre_seconds") or 60
    )
    post_seconds = _event_post_seconds(
        event,
        pre_seconds,
        int(plan.get("post_seconds") or workflow.get("default_post_seconds") or 600),
    )
    start_utc = launch_time - timedelta(seconds=pre_seconds)
    stop_utc = launch_time + timedelta(seconds=post_seconds)
    local_tz = _timezone_for_config(config)
    return {
        "start_utc": start_utc,
        "stop_utc": stop_utc,
        "start_local": start_utc.astimezone(local_tz),
        "stop_local": stop_utc.astimezone(local_tz),
    }


def _add_record_window_context(
    context: Dict[str, Any],
    config: Dict[str, Any],
    workflow: Dict[str, Any],
    plan: Dict[str, Any],
    event: Dict[str, Any],
) -> Dict[str, Any]:
    window = _record_window(config, workflow, plan, event)
    context.update(
        {
            "record_start_utc": window["start_utc"].isoformat(),
            "record_stop_utc": window["stop_utc"].isoformat(),
            "record_start_local": window["start_local"].isoformat(),
            "record_stop_local": window["stop_local"].isoformat(),
        }
    )
    return context


def _render_template(value: Any, context: Dict[str, Any]) -> Any:
    if isinstance(value, str):
        rendered = value
        for key, replacement in context.items():
            rendered = rendered.replace("{" + key + "}", str(replacement))
        return rendered
    if isinstance(value, list):
        return [_render_template(item, context) for item in value]
    if isinstance(value, dict):
        return {key: _render_template(item, context) for key, item in value.items()}
    return value


SETUP_ACTION_KINDS = {"pause_tour", "image_profile", "goto_preset", "record_start"}
LATE_ACTION_GRACE_S = 3600
# Pulling SD-card recordings over the mesh is slow and runs one camera at a
# time, so later downloads can start well after their due time.
DOWNLOAD_ACTION_GRACE_S = 6 * 3600
MAX_ACTION_ATTEMPTS = 3


def _camera_plan_actions(
    event: Dict[str, Any],
    plan_id: str,
    camera_name: str,
    camera_plan: Dict[str, Any],
    pre_seconds: int,
    post_seconds: int,
) -> list[Dict[str, Any]]:
    separate_landing = _records_landing_separately(pre_seconds, post_seconds)
    launch_ts = float(event["launch_timestamp"])
    actions = []

    window_end_ts = launch_ts + post_seconds

    def add(kind: str, due_ts: float, config_key: str | None = None):
        # Setup steps (aim, pause tour, start recording) are pointless once
        # the launch window is over; wrap-up steps (stop, resume, download)
        # still matter a while later.
        if kind in SETUP_ACTION_KINDS:
            expires_ts = window_end_ts
        elif kind == "download_recording":
            expires_ts = due_ts + DOWNLOAD_ACTION_GRACE_S
        else:
            expires_ts = due_ts + LATE_ACTION_GRACE_S
        action = {
            "key": f"{event['id']}:{plan_id}:{camera_name}:{kind}",
            "kind": kind,
            "event": {key: value for key, value in event.items() if key != "raw"},
            "plan": plan_id,
            "camera": camera_name,
            "due_at": datetime.fromtimestamp(due_ts, timezone.utc).isoformat(),
            "expires_at": datetime.fromtimestamp(expires_ts, timezone.utc).isoformat(),
        }
        if config_key:
            action["config_key"] = config_key
        actions.append(action)

    if camera_plan.get("pause_tour"):
        add("pause_tour", launch_ts - pre_seconds)
    if camera_plan.get("image_profile"):
        add("image_profile", launch_ts - pre_seconds)
    if camera_plan.get("preset"):
        add("goto_preset", launch_ts - pre_seconds)
    record = camera_plan.get("record") or {}
    if isinstance(record, dict):
        vendor = _record_vendor(record)
        reolink_manual_record = vendor == "reolink" and _reolink_manual_record_enabled(
            record
        )
        if (
            reolink_manual_record
            or _is_local_rtsp_record_vendor(vendor)
            or record.get("start_url")
            or record.get("start_command")
        ):
            add("record_start", launch_ts - pre_seconds, "start")
        if (
            reolink_manual_record
            or _is_local_rtsp_record_vendor(vendor)
            or record.get("stop_url")
            or record.get("stop_command")
        ):
            add("record_stop", launch_ts + post_seconds, "stop")
        if (
            vendor == "reolink"
            or record.get("download_url")
            or record.get("download_command")
        ):
            # Downloads run one by one in the launch loop: on an RTLS launch
            # they wait until the landing is recorded, so they can't hold it up.
            landing_wait = (
                RTLS_LANDING_DELAY_S
                if event.get("landing") == "RTLS" and separate_landing
                else 0
            )
            add(
                "download_recording",
                launch_ts
                + post_seconds
                + landing_wait
                + int(record.get("download_delay_seconds") or 0),
                "download",
            )
    if camera_plan.get("resume_tour", camera_plan.get("pause_tour", False)):
        add("resume_tour", launch_ts + post_seconds)
    return actions


LAUNCH_CAMERA_MARGIN_S = 120


def cameras_in_launch_window(
    config: Dict[str, Any], now: datetime | None = None
) -> set:
    """Cameras that a matched launch is using right now (from a couple of
    minutes before its first step until a couple after its window ends).
    Other camera automation, like sun tracking, should leave them alone."""
    workflow = launch_workflow_config(config)
    if not _bool_config(workflow.get("enabled"), False):
        return set()
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    try:
        events = _source_events(workflow, config)
    except Exception as exc:
        logger.warning("Could not read the launch schedule: %s", exc)
        return set()
    busy = set()
    for event in events:
        for action in _event_actions(config, event):
            due = _parse_datetime(action["due_at"])
            if due is None or action["kind"] == "download_recording":
                continue
            if abs((due - now).total_seconds()) <= LAUNCH_CAMERA_MARGIN_S or (
                action["kind"] in SETUP_ACTION_KINDS
                and due <= now
                and now
                <= _parse_datetime(action["expires_at"])
                + timedelta(seconds=LAUNCH_CAMERA_MARGIN_S)
            ):
                busy.add(action["camera"])
    return busy


def due_launch_actions(
    config: Dict[str, Any],
    now: datetime | None = None,
    state: Dict[str, Any] | None = None,
    events: list[Dict[str, Any]] | None = None,
) -> list[Dict[str, Any]]:
    workflow = launch_workflow_config(config)
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    executed = ((state or {}).get("actions") or {}).keys()
    failures = (state or {}).get("failures") or {}
    if events is None:
        events = _source_events(workflow, config)
    actions = []
    for event in events:
        for action in _event_actions(config, event):
            due_at = _parse_datetime(action["due_at"])
            if not due_at or due_at > now or action["key"] in executed:
                continue
            expires_at = _parse_datetime(action.get("expires_at"))
            if expires_at and now > expires_at:
                continue
            attempts = failures.get(action["key"]) or {}
            if int(attempts.get("count") or 0) >= MAX_ACTION_ATTEMPTS:
                continue
            actions.append(action)
    return sorted(actions, key=lambda action: action["due_at"])


def _event_actions(
    config: Dict[str, Any], event: Dict[str, Any]
) -> list[Dict[str, Any]]:
    """Every action the enabled plans schedule for one launch, due or not."""
    workflow = launch_workflow_config(config)
    default_pre = int(workflow.get("default_pre_seconds") or 60)
    default_post = int(workflow.get("default_post_seconds") or 600)
    cameras = config.get("cameras") or {}
    actions = []
    for plan_id, plan in _plans(workflow):
        if not _bool_config(plan.get("enabled"), True):
            continue
        if not _event_matches(event, plan.get("match") or {}):
            continue
        camera_plans = plan.get("cameras") or {}
        if not isinstance(camera_plans, dict):
            continue
        pre_seconds = int(plan.get("pre_seconds") or default_pre)
        post_seconds = int(plan.get("post_seconds") or default_post)
        if _skip_landing(event, pre_seconds, post_seconds):
            continue
        post_seconds = _event_post_seconds(event, pre_seconds, post_seconds)
        for camera_name, camera_plan in camera_plans.items():
            if camera_name not in cameras or not isinstance(camera_plan, dict):
                continue
            actions.extend(
                _camera_plan_actions(
                    event, plan_id, camera_name, camera_plan, pre_seconds, post_seconds
                )
            )
    return actions


def _state_path(config: Dict[str, Any]) -> str | None:
    workflow = launch_workflow_config(config)
    if workflow.get("state_file"):
        return str(workflow.get("state_file"))
    work_dir = (config.get("global") or {}).get("work_dir")
    if not work_dir:
        return None
    return os.path.join(str(work_dir), "launch_workflow_state.json")


def load_launch_state(config: Dict[str, Any]) -> Dict[str, Any]:
    path = _state_path(config)
    if not path or not os.path.exists(path):
        return {"actions": {}}
    try:
        with open(path, "r") as state_file:
            state = json.load(state_file)
    except (OSError, ValueError) as exc:
        # An empty or half-written file (e.g. the process was killed while
        # saving) must not stop every future launch from being handled.
        # Keep the bad file for inspection and start from a clean state.
        aside = f"{path}.corrupt-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}"
        try:
            if os.path.getsize(path) > 0:
                os.replace(path, aside)
            else:
                os.remove(path)
                aside = None
        except OSError:
            aside = None
        logger.warning(
            "Launch state file %s was unreadable (%s); starting with empty " "state%s.",
            path,
            exc,
            f", old file kept as {aside}" if aside else "",
        )
        return {"actions": {}}
    if not isinstance(state, dict):
        return {"actions": {}}
    state.setdefault("actions", {})
    return state


def save_launch_state(config: Dict[str, Any], state: Dict[str, Any]) -> None:
    path = _state_path(config)
    if not path:
        return
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    # Write to a temp file and rename over the old one, so a crash mid-save
    # leaves the previous state instead of an empty file.
    tmp_path = f"{path}.tmp-{os.getpid()}"
    try:
        with open(tmp_path, "w") as state_file:
            json.dump(state, state_file, indent=2, sort_keys=True)
            state_file.flush()
            os.fsync(state_file.fileno())
        os.replace(tmp_path, path)
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)


def _execute_hook(
    action: Dict[str, Any],
    hook_config: Dict[str, Any],
    context: Dict[str, Any],
    dry_run: bool,
) -> Dict[str, Any]:
    rendered = _render_template(hook_config, context)
    if (
        rendered.get("skip_when_full_viewers")
        and context.get("active_full_viewers", 0) > 0
    ):
        return {
            "ok": True,
            "skipped": True,
            "reason": "active full-stream viewers are present",
            "active_full_viewers": context.get("active_full_viewers", 0),
        }
    if rendered.get("command"):
        command = str(rendered.get("command"))
        result = {
            "ok": True,
            "kind": action["kind"],
            "command": command,
            "dry_run": dry_run,
        }
        if dry_run:
            return result
        completed = subprocess.run(
            shlex.split(command),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=float(rendered.get("timeout_s") or 30),
        )
        result.update(
            {
                "returncode": completed.returncode,
                "stdout": completed.stdout[-2000:],
                "stderr": completed.stderr[-2000:],
            }
        )
        if completed.returncode != 0:
            raise LaunchWorkflowError(
                f"{action['kind']} command failed with exit code {completed.returncode}"
            )
        return result
    if rendered.get("url"):
        method = str(rendered.get("method") or "GET").upper()
        result = {
            "ok": True,
            "kind": action["kind"],
            "method": method,
            "url": _sanitize_url_for_logs(str(rendered["url"])),
            "dry_run": dry_run,
        }
        if dry_run:
            return result
        request_kwargs: Dict[str, Any] = {
            "timeout": float(rendered.get("timeout_s") or 10),
            "headers": rendered.get("headers") or {},
        }
        if "json" in rendered:
            request_kwargs["json"] = rendered.get("json")
        if "data" in rendered:
            request_kwargs["data"] = rendered.get("data")
        response = requests.request(method, str(rendered["url"]), **request_kwargs)
        response.raise_for_status()
        result["status_code"] = response.status_code
        if rendered.get("download_path"):
            download_path = str(rendered.get("download_path"))
            directory = os.path.dirname(download_path)
            if directory:
                os.makedirs(directory, exist_ok=True)
            with open(download_path, "wb") as output_file:
                output_file.write(response.content)
            result["download_path"] = download_path
            result["bytes"] = len(response.content)
        return result
    raise LaunchWorkflowError(f"{action['kind']} hook has no command or url.")


def _record_vendor(record: Dict[str, Any]) -> str:
    return (
        str(record.get("vendor") or record.get("recording_vendor") or "")
        .strip()
        .lower()
    )


def _reolink_manual_record_enabled(record: Dict[str, Any]) -> bool:
    return _bool_config(
        record.get("manual_record", record.get("trigger_manual_record")),
        True,
    )


def _is_local_rtsp_record_vendor(vendor: str) -> bool:
    return str(vendor or "").strip().lower() in LOCAL_RTSP_RECORDING_VENDORS


def _reolink_api_url(context: Dict[str, Any], record: Dict[str, Any]) -> str:
    host = str(record.get("host") or context.get("host") or "").strip()
    if not host:
        raise LaunchWorkflowError("Reolink recording requires a camera host.")
    port = _parse_int(record.get("http_port") or context.get("http_port"), 80)
    scheme = (
        str(
            record.get("scheme")
            or record.get("protocol")
            or record.get("http_scheme")
            or ""
        )
        .strip()
        .lower()
    )
    if not scheme:
        if port == 443:
            scheme = "https"
        elif port == 80:
            scheme = "http"
        else:
            scheme = str(context.get("scheme") or "http").strip().lower()
    if scheme not in {"http", "https"}:
        raise LaunchWorkflowError(
            "Reolink recording API scheme must be either http or https."
        )
    default_port = 443 if scheme == "https" else 80
    port_part = "" if port == default_port else f":{port}"
    return f"{scheme}://{host}{port_part}/cgi-bin/api.cgi"


def _reolink_request_params(
    context: Dict[str, Any], record: Dict[str, Any], command: str
) -> Dict[str, Any]:
    username = str(record.get("username") or context.get("username") or "").strip()
    password = str(record.get("password") or context.get("password") or "")
    params: Dict[str, Any] = {"cmd": command}
    if username:
        params["user"] = username
        params["password"] = password
    elif record.get("token"):
        params["token"] = record.get("token")
    return params


def _reolink_result_url(
    context: Dict[str, Any], record: Dict[str, Any], command: str
) -> str:
    url = _reolink_api_url(context, record)
    params = _reolink_request_params(context, record, command)
    return _sanitize_url_for_logs(f"{url}?{urlencode(params)}")


def _reolink_check_json(command: str, payload: Any) -> Any:
    if not isinstance(payload, list) or not payload:
        raise LaunchWorkflowError(f"Reolink {command} returned unexpected data.")
    for item in payload:
        if not isinstance(item, dict):
            continue
        if item.get("code", 0) != 0:
            error = item.get("error") if isinstance(item.get("error"), dict) else {}
            detail = str(error.get("detail") or "").strip()
            rsp_code = error.get("rspCode")
            if command == "SetManualRec" and (
                detail == "not support"
                or rsp_code in {-9, -17}
                or item.get("cmd") == "Unknown"
            ):
                raise LaunchWorkflowError(
                    "This Reolink camera does not support SetManualRec. In Launch "
                    "Automation, either disable 'Trigger manual recording' to only "
                    "search/download existing SD/NVR recordings, or switch the "
                    "camera to 'Local HD RTSP recording' for server-side launch "
                    f"capture. Original response: {item}"
                )
            raise LaunchWorkflowError(
                f"Reolink {command} returned API error code {item.get('code')}: {item}"
            )
        value = item.get("value")
        if isinstance(value, dict):
            rsp_code = value.get("rspCode")
            if rsp_code not in (None, 200):
                raise LaunchWorkflowError(
                    f"Reolink {command} returned response code {rsp_code}: {item}"
                )
    return payload


def _reolink_post_json(
    context: Dict[str, Any],
    record: Dict[str, Any],
    command: str,
    body: list[Dict[str, Any]],
    dry_run: bool,
) -> Dict[str, Any]:
    result = {
        "ok": True,
        "vendor": "reolink",
        "command": command,
        "method": "POST",
        "url": _reolink_result_url(context, record, command),
        "json": _redact(body),
        "dry_run": dry_run,
    }
    if dry_run:
        return result
    response = requests.request(
        "POST",
        _reolink_api_url(context, record),
        verify=bool(context.get("verify_ssl", False)),
        params=_reolink_request_params(context, record, command),
        json=body,
        timeout=float(record.get("timeout_s") or 10),
    )
    response.raise_for_status()
    result["response"] = _redact(_reolink_check_json(command, response.json()))
    result["status_code"] = response.status_code
    return result


def _reolink_time(value: datetime) -> Dict[str, int]:
    return {
        "year": value.year,
        "mon": value.month,
        "day": value.day,
        "hour": value.hour,
        "min": value.minute,
        "sec": value.second,
    }


def _split_at_midnight(start: datetime, stop: datetime) -> list[tuple]:
    """Reolink's Search returns nothing for a range that crosses midnight,
    so a window like 23:58-00:05 is searched one calendar day at a time."""
    segments = []
    while start.date() < stop.date():
        end_of_day = start.replace(hour=23, minute=59, second=59, microsecond=0)
        segments.append((start, end_of_day))
        start = end_of_day + timedelta(seconds=1)
    segments.append((start, stop))
    return segments


def _reolink_search_files(
    context: Dict[str, Any],
    record: Dict[str, Any],
    window: Dict[str, datetime],
    dry_run: bool,
) -> tuple[Dict[str, Any], list[Dict[str, Any]]]:
    channel = _parse_int(record.get("channel") or context.get("channel"), 0)
    stream_type = str(record.get("stream_type") or record.get("stream") or "main")
    body = [
        {
            "cmd": "Search",
            "action": 0,
            "param": {
                "Search": {
                    "channel": channel,
                    "onlyStatus": 0,
                    "streamType": stream_type,
                    "StartTime": _reolink_time(start),
                    "EndTime": _reolink_time(stop),
                }
            },
        }
        for start, stop in _split_at_midnight(
            window["start_local"], window["stop_local"]
        )
    ]
    result = {
        "ok": True,
        "vendor": "reolink",
        "command": "Search",
        "method": "POST",
        "url": _reolink_result_url(context, record, "Search"),
        "json": body,
        "dry_run": dry_run,
    }
    if dry_run:
        return result, []
    response = requests.request(
        "POST",
        _reolink_api_url(context, record),
        verify=bool(context.get("verify_ssl", False)),
        params=_reolink_request_params(context, record, "Search"),
        json=body,
        timeout=float(record.get("timeout_s") or 20),
    )
    response.raise_for_status()
    payload = _reolink_check_json("Search", response.json())
    result["status_code"] = response.status_code
    files = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        files.extend(
            ((item.get("value") or {}).get("SearchResult") or {}).get("File") or []
        )
    result["files"] = [
        {
            "name": str(file.get("name") or ""),
            "size": file.get("size"),
            "type": file.get("type"),
        }
        for file in files
        if isinstance(file, dict)
    ]
    return result, [
        file for file in files if isinstance(file, dict) and file.get("name")
    ]


def _default_launch_download_path(
    config: Dict[str, Any], event: Dict[str, Any], camera_name: str
) -> str:
    work_dir = str((config.get("global") or {}).get("work_dir") or "/tmp")
    launch_id = _slug(str(event.get("id") or event.get("name") or "launch"))
    camera_id = _slug(camera_name)
    return os.path.join(work_dir, "launches", launch_id, f"{launch_id}-{camera_id}.mp4")


LAUNCH_METADATA_FILENAME = "launch.json"
LAUNCH_METADATA_FIELDS = (
    "id",
    "name",
    "provider",
    "location",
    "pad",
    "launch_time_utc",
)


def _launch_directory(config: Dict[str, Any], event: Dict[str, Any]) -> str:
    work_dir = str((config.get("global") or {}).get("work_dir") or "/tmp")
    launch_id = _slug(str(event.get("id") or event.get("name") or "launch"))
    return os.path.join(work_dir, "launches", launch_id)


def write_launch_metadata(config: Dict[str, Any], event: Dict[str, Any]) -> str | None:
    """Save the launch's name and time next to its recordings, so Past
    Launches can show "Falcon 9 | USSF-380" rather than the schedule ID."""
    work_dir = str((config.get("global") or {}).get("work_dir") or "")
    if not work_dir or not isinstance(event, dict):
        return None
    launch_id = _slug(str(event.get("id") or event.get("name") or "launch"))
    directory = _launch_directory(config, event)
    path = os.path.join(directory, LAUNCH_METADATA_FILENAME)
    metadata = {key: event.get(key) for key in LAUNCH_METADATA_FIELDS if event.get(key)}
    metadata["id"] = launch_id
    try:
        with open(path) as existing_file:
            if json.load(existing_file) == metadata:
                return path
    except (OSError, ValueError):
        pass
    os.makedirs(directory, exist_ok=True)
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w") as metadata_file:
        json.dump(metadata, metadata_file, indent=2)
    os.replace(tmp_path, path)
    return path


def _read_launch_metadata(directory: str) -> Dict[str, Any]:
    try:
        with open(os.path.join(directory, LAUNCH_METADATA_FILENAME)) as metadata_file:
            data = json.load(metadata_file)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _recording_quality(launch_id: str, filename: str, camera_name: str) -> str:
    """'high' for SD-card copies (…-sd.mp4), 'low' for live sub-stream ones."""
    stem = os.path.splitext(filename)[0].casefold()
    prefix = f"{_slug(launch_id)}-{_slug(camera_name)}".casefold()
    suffix = stem[len(prefix) :] if stem.startswith(prefix) else stem
    return "high" if re.search(r"(^|-)sd(-|$)", suffix) else "low"


def _launch_file_url(work_dir: str, path: str) -> str:
    rel_path = os.path.relpath(path, work_dir)
    return "/" + "/".join(quote(part) for part in rel_path.split(os.sep))


def _camera_name_for_recording(
    launch_id: str, filename: str, camera_slug_map: Dict[str, str]
) -> str:
    stem, _extension = os.path.splitext(filename)
    launch_slug = _slug(launch_id)
    camera_slug = stem
    prefix = f"{launch_slug}-"
    if camera_slug.startswith(prefix):
        camera_slug = camera_slug[len(prefix) :]
    # Files carry suffixes after the camera name (-01 for multi-file SD
    # downloads, -sd, -part2 for restarted recorders), so match the longest
    # configured camera the remainder starts with.
    folded = camera_slug.casefold()
    for known in sorted(camera_slug_map, key=len, reverse=True):
        if folded == known or folded.startswith(f"{known}-"):
            return camera_slug_map[known]
    camera_slug = re.sub(r"-\d{2}$", "", camera_slug)
    return camera_slug_map.get(camera_slug.casefold(), camera_slug)


def camera_name_for_recording_path(
    config: Dict[str, Any], launch_id: str, filename: str
) -> str:
    """Map a launch recording's filename back to its configured camera name.

    Used by the public HTTP handler to enforce the same per-camera
    visibility rules on raw launch recording files as on the launch history
    API, since the on-disk filename is the only place that association is
    recorded once a recording exists.
    """
    camera_slug_map = {
        _slug(str(camera_name)).casefold(): str(camera_name)
        for camera_name in (config.get("cameras") or {}).keys()
    }
    return _camera_name_for_recording(launch_id, filename, camera_slug_map)


def list_past_launch_recordings(
    config: Dict[str, Any], limit: int = 100
) -> Dict[str, Any]:
    workflow = launch_workflow_config(config)
    enabled = _bool_config(workflow.get("enabled"), False)
    work_dir = str((config.get("global") or {}).get("work_dir") or "")
    storage_config = (config.get("global") or {}).get("storage_management") or {}
    result = {
        "ok": True,
        "enabled": enabled,
        "launches": [],
        "retention": {
            "policy": "work_dir",
            "storage_management_enabled": _bool_config(
                storage_config.get("enabled"), False
            ),
            "work_dir_max_size_GB": storage_config.get("work_dir_max_size_GB"),
        },
    }
    if not enabled or not work_dir:
        return result

    launches_dir = os.path.join(work_dir, "launches")
    if not os.path.isdir(launches_dir):
        return result

    camera_slug_map = {
        _slug(str(camera_name)).casefold(): str(camera_name)
        for camera_name in (config.get("cameras") or {}).keys()
    }
    in_progress_paths = {
        os.path.abspath(str(recorder.get("path")))
        for recorder in _local_rtsp_recorders.values()
        if isinstance(recorder, dict) and recorder.get("path")
    }
    with _finalizing_lock:
        in_progress_paths |= set(_finalizing_paths)
    launch_items = []
    for entry in os.scandir(launches_dir):
        if not entry.is_dir():
            continue
        recordings = []
        for root, _dirs, files in os.walk(entry.path):
            for filename in sorted(files):
                extension = os.path.splitext(filename)[1].lower()
                if extension not in {".mp4", ".mov", ".mkv", ".webm", ".ts"}:
                    continue
                path = os.path.join(root, filename)
                if not os.path.isfile(path):
                    continue
                if os.path.abspath(path) in in_progress_paths:
                    # A local_rtsp recording still being written by ffmpeg for
                    # this launch's pre/post window -- don't surface a partial
                    # file as if it were a finished recording.
                    continue
                stat = os.stat(path)
                if stat.st_size <= 0:
                    continue
                camera = _camera_name_for_recording(
                    entry.name, filename, camera_slug_map
                )
                recordings.append(
                    {
                        "camera": camera,
                        "quality": _recording_quality(entry.name, filename, camera),
                        "filename": filename,
                        # Versioned by mtime: recordings are rewritten after
                        # the window (merged/re-encoded), and a CDN in front
                        # of the site must not keep serving the old copy.
                        "url": f"{_launch_file_url(work_dir, path)}"
                        f"?v={int(stat.st_mtime)}",
                        "bytes": stat.st_size,
                        "mtime": int(stat.st_mtime),
                        "modified_at": datetime.fromtimestamp(
                            stat.st_mtime, timezone.utc
                        ).isoformat(),
                    }
                )
        if recordings:
            recordings.sort(key=lambda item: item["mtime"], reverse=True)
            launch_mtime = max(item["mtime"] for item in recordings)
            metadata = _read_launch_metadata(entry.path)
            launch_items.append(
                {
                    "id": entry.name,
                    "name": str(metadata.get("name") or ""),
                    "provider": str(metadata.get("provider") or ""),
                    "location": str(metadata.get("location") or ""),
                    "launch_time_utc": str(metadata.get("launch_time_utc") or ""),
                    "recordings": recordings,
                    "mtime": launch_mtime,
                    "modified_at": datetime.fromtimestamp(
                        launch_mtime, timezone.utc
                    ).isoformat(),
                    "recording_count": len(recordings),
                    "bytes": sum(int(item["bytes"]) for item in recordings),
                }
            )

    def launch_sort_key(item):
        launch_time = _parse_datetime(item.get("launch_time_utc"))
        return launch_time.timestamp() if launch_time else float(item["mtime"])

    launch_items.sort(key=launch_sort_key, reverse=True)
    result["launches"] = launch_items[: max(1, int(limit or 100))]
    return result


MANUAL_RECORDING_TEST_DEFAULT_DURATION_S = 20
MANUAL_RECORDING_TEST_MAX_DURATION_S = 120


def _manual_recording_tests_dir(config: Dict[str, Any]) -> str:
    work_dir = str((config.get("global") or {}).get("work_dir") or "/tmp")
    # Deliberately outside launches/ -- that tree is served publicly (see
    # fenetre.py's /launches/ handler and _handle_launches_history_api), and
    # test clips triggered from the admin panel should never show up there.
    return os.path.join(work_dir, "launch_tests")


def run_manual_recording_test(
    config: Dict[str, Any],
    camera_name: str,
    duration_s: int = MANUAL_RECORDING_TEST_DEFAULT_DURATION_S,
    now: datetime | None = None,
) -> Dict[str, Any]:
    """Record a short clip straight from a camera's rtsp_url so an admin can
    verify local_rtsp launch recording works ahead of a real launch.

    Reolink models that reject SetManualRec and Sunba cameras (no known
    recording API at all) have no working "start a test recording" path of
    their own -- this is the substitute. Uses the exact same ffmpeg command
    as the real record_start/record_stop local_rtsp action, just run
    synchronously for a bounded duration instead of started/stopped async.
    """
    cameras = config.get("cameras") or {}
    camera_config = cameras.get(camera_name)
    if not isinstance(camera_config, dict):
        raise LaunchWorkflowError(f"Camera '{camera_name}' was not found.")

    duration_s = max(
        1,
        min(
            int(duration_s or MANUAL_RECORDING_TEST_DEFAULT_DURATION_S),
            MANUAL_RECORDING_TEST_MAX_DURATION_S,
        ),
    )
    source_url = _local_rtsp_recording_source(camera_config, {}, {})

    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    tests_dir = _manual_recording_tests_dir(config)
    os.makedirs(tests_dir, exist_ok=True)
    filename = f"{now.strftime('%Y%m%dT%H%M%SZ')}-{_slug(camera_name)}.mp4"
    output_path = os.path.join(tests_dir, filename)

    command = _local_rtsp_ffmpeg_command(source_url, output_path, {}, duration_s)
    started_at = time.time()
    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=duration_s + 30,
        )
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "camera": camera_name,
            "error": "ffmpeg did not finish within the expected time.",
        }
    elapsed_s = time.time() - started_at
    finalize_recording(output_path)

    if (
        completed.returncode != 0
        or not os.path.isfile(output_path)
        or os.path.getsize(output_path) <= 0
    ):
        return {
            "ok": False,
            "camera": camera_name,
            "error": (completed.stderr or "Recording failed.").strip()[-2000:],
        }

    stat = os.stat(output_path)
    return {
        "ok": True,
        "camera": camera_name,
        "filename": filename,
        "bytes": stat.st_size,
        "requested_duration_s": duration_s,
        "elapsed_s": round(elapsed_s, 1),
        "modified_at": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(),
        "url": f"/api/launches/local_rtsp_test/file/{quote(filename)}",
    }


def camera_name_for_manual_recording_filename(
    config: Dict[str, Any], filename: str
) -> str:
    """Recover the camera name encoded in a manual test-recording filename.

    Filenames are f"{timestamp}-{_slug(camera_name)}.ext" (see
    run_manual_recording_test); this reverses that to whichever configured
    camera's slug matches, falling back to the raw slug if none do, so
    callers (the admin endpoints' camera-scoping checks) can authorize
    access to a specific recording without trusting the client's own claim
    of which camera it belongs to.
    """
    stem = os.path.splitext(os.path.basename(str(filename or "")))[0]
    camera_slug = re.sub(r"^\d{8}T\d{6}Z-", "", stem)
    camera_slug_map = {
        _slug(str(camera_name)).casefold(): str(camera_name)
        for camera_name in (config.get("cameras") or {}).keys()
    }
    return camera_slug_map.get(camera_slug.casefold(), camera_slug)


def list_manual_recording_tests(
    config: Dict[str, Any], limit: int = 50
) -> Dict[str, Any]:
    tests_dir = _manual_recording_tests_dir(config)
    recordings = []
    if os.path.isdir(tests_dir):
        for filename in os.listdir(tests_dir):
            extension = os.path.splitext(filename)[1].lower()
            if extension not in {".mp4", ".mov", ".mkv", ".webm", ".ts"}:
                continue
            path = os.path.join(tests_dir, filename)
            if not os.path.isfile(path):
                continue
            stat = os.stat(path)
            if stat.st_size <= 0:
                continue
            recordings.append(
                {
                    "filename": filename,
                    "camera": camera_name_for_manual_recording_filename(
                        config, filename
                    ),
                    "bytes": stat.st_size,
                    "mtime": int(stat.st_mtime),
                    "modified_at": datetime.fromtimestamp(
                        stat.st_mtime, timezone.utc
                    ).isoformat(),
                    "url": f"/api/launches/local_rtsp_test/file/{quote(filename)}",
                }
            )
    recordings.sort(key=lambda item: item["mtime"], reverse=True)
    return {"ok": True, "recordings": recordings[: max(1, int(limit or 50))]}


def manual_recording_test_file_path(config: Dict[str, Any], filename: str) -> str:
    """Resolve a test-recording filename to its on-disk path.

    Path-traversal safe: only the basename is used, and the result must
    still resolve inside the tests directory.
    """
    tests_dir = os.path.abspath(_manual_recording_tests_dir(config))
    safe_name = os.path.basename(str(filename or ""))
    path = os.path.abspath(os.path.join(tests_dir, safe_name))
    if path != tests_dir and not path.startswith(tests_dir + os.sep):
        raise LaunchWorkflowError("Invalid filename.")
    if not os.path.isfile(path):
        raise LaunchWorkflowError("Recording not found.")
    return path


def delete_manual_recording_test(
    config: Dict[str, Any], filename: str
) -> Dict[str, Any]:
    path = manual_recording_test_file_path(config, filename)
    os.remove(path)
    return {"ok": True}


def _download_path_for_index(download_path: str, index: int, total: int) -> str:
    if total <= 1:
        return download_path
    root, ext = os.path.splitext(download_path)
    return f"{root}-{index:02d}{ext or '.mp4'}"


def _reolink_download_files(
    context: Dict[str, Any],
    record: Dict[str, Any],
    files: list[Dict[str, Any]],
    download_path: str,
) -> list[Dict[str, Any]]:
    command = str(record.get("download_method") or "Download").strip() or "Download"
    if command not in {"Download", "Playback"}:
        raise LaunchWorkflowError(
            "Reolink download_method must be either Download or Playback."
        )
    downloaded = []
    tmp_path = ""
    try:
        for index, file in enumerate(files, start=1):
            source = str(file.get("name") or "")
            if not source:
                continue
            output_path = _download_path_for_index(download_path, index, len(files))
            directory = os.path.dirname(output_path)
            if directory:
                os.makedirs(directory, exist_ok=True)
            params = _reolink_request_params(context, record, command)
            params.update({"source": source, "output": os.path.basename(output_path)})
            read_timeout = float(
                record.get("download_timeout_s") or record.get("timeout_s") or 120
            )
            tmp_path = f"{output_path}.download-tmp"
            size = 0
            # Stream to disk: continuous SD recordings can be hundreds of MB.
            with requests.request(
                "GET",
                _reolink_api_url(context, record),
                verify=bool(context.get("verify_ssl", False)),
                params=params,
                timeout=(20, read_timeout),
                stream=True,
            ) as response:
                response.raise_for_status()
                with open(tmp_path, "wb") as output_file:
                    for chunk in response.iter_content(chunk_size=256 * 1024):
                        if chunk:
                            output_file.write(chunk)
                            size += len(chunk)
            os.replace(tmp_path, output_path)
            if len(files) <= 1:
                finalize_recording(output_path)
            else:
                # Hidden from Past Launches until joined into one file below.
                with _finalizing_lock:
                    _finalizing_paths.add(os.path.abspath(output_path))
            downloaded.append(
                {
                    "source": source,
                    "download_path": output_path,
                    "bytes": size,
                    "url": _sanitize_url_for_logs(
                        f"{_reolink_api_url(context, record)}?{urlencode(params)}"
                    ),
                }
            )
    except Exception:
        # Pieces left in _finalizing_paths stayed hidden (and made a scrub
        # wait FINALIZE_WAIT_S) until a restart. Finished pieces stay on disk,
        # as they did after a restart; a retry downloads them again.
        # shortcut: kept pieces show in Past Launches without the faststart
        # remux, and a retry does not resume; add both if SD downloads fail often.
        with _finalizing_lock:
            _finalizing_paths.difference_update(
                os.path.abspath(item["download_path"]) for item in downloaded
            )
        if tmp_path and os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise
    if len(downloaded) > 1:
        pieces = [item["download_path"] for item in downloaded]
        try:
            with _finalize_serial_lock:
                combined = combine_recordings(pieces, download_path, reencode=False)
        finally:
            with _finalizing_lock:
                _finalizing_paths.difference_update(
                    os.path.abspath(path) for path in pieces
                )
        if combined:
            downloaded = [
                {
                    "source": ", ".join(item["source"] for item in downloaded),
                    "download_path": download_path,
                    "bytes": _file_size(download_path),
                    "pieces": len(pieces),
                }
            ]
    return downloaded


def _reolink_uses_schedule_toggle(record: Dict[str, Any]) -> bool:
    """Cameras without SetManualRec (e.g. RLC-811A) record the launch by
    switching on the continuous ("TIMING") row of their SD schedule, then
    off again, leaving motion/AI recording as it was."""
    method = str(record.get("record_method") or "").strip().lower()
    return method in {"schedule", "timing", "continuous_schedule"}


def _reolink_set_continuous(
    context: Dict[str, Any],
    record: Dict[str, Any],
    channel: int,
    enabled: bool,
    dry_run: bool,
) -> Dict[str, Any]:
    table_value = ("1" if enabled else "0") * 168
    if dry_run:
        return {
            "ok": True,
            "vendor": "reolink",
            "command": "SetRecV20",
            "timing": "continuous" if enabled else "off",
            "dry_run": True,
        }
    timeout = float(record.get("timeout_s") or 20)

    def call(command: str, param: Dict[str, Any]) -> Any:
        response = requests.request(
            "POST",
            _reolink_api_url(context, record),
            verify=bool(context.get("verify_ssl", False)),
            params=_reolink_request_params(context, record, command),
            json=[{"cmd": command, "action": 0, "param": param}],
            timeout=timeout,
        )
        response.raise_for_status()
        return _reolink_check_json(command, response.json())

    current = call("GetRecV20", {"channel": channel})
    rec = dict(((current[0] or {}).get("value") or {}).get("Rec") or {})
    schedule = dict(rec.get("schedule") or {})
    table = dict(schedule.get("table") or {})
    if not table:
        raise LaunchWorkflowError("Reolink GetRecV20 returned no schedule table.")
    table["TIMING"] = table_value
    schedule.update({"channel": channel, "table": table})
    rec.update({"schedule": schedule, "enable": 1})
    rec.setdefault("overwrite", 1)
    call("SetRecV20", {"Rec": rec})
    return {
        "ok": True,
        "vendor": "reolink",
        "command": "SetRecV20",
        "timing": "continuous" if enabled else "off",
        "dry_run": False,
    }


def _execute_reolink_record_action(
    config: Dict[str, Any],
    action: Dict[str, Any],
    record: Dict[str, Any],
    context: Dict[str, Any],
    window: Dict[str, datetime],
    dry_run: bool,
) -> Dict[str, Any]:
    channel = _parse_int(record.get("channel") or context.get("channel"), 0)
    kind = action["kind"]
    if kind in {"record_start", "record_stop"} and _reolink_uses_schedule_toggle(
        record
    ):
        if not _reolink_manual_record_enabled(record):
            return {
                "ok": True,
                "vendor": "reolink",
                "kind": kind,
                "skipped": True,
                "reason": "manual Reolink recording is disabled",
                "dry_run": dry_run,
            }
        return _reolink_set_continuous(
            context, record, channel, kind == "record_start", dry_run
        )
    if kind == "record_start":
        if not _reolink_manual_record_enabled(record):
            return {
                "ok": True,
                "vendor": "reolink",
                "kind": kind,
                "skipped": True,
                "reason": "manual Reolink recording is disabled",
                "dry_run": dry_run,
            }
        duration = _parse_int(
            record.get("manual_record_duration_s"),
            max(
                600,
                int((window["stop_utc"] - window["start_utc"]).total_seconds()) + 300,
            ),
        )
        return _reolink_post_json(
            context,
            record,
            "SetManualRec",
            [
                {
                    "cmd": "SetManualRec",
                    "action": 0,
                    "param": {
                        "Rec": {"channel": channel, "enable": 1, "duration": duration}
                    },
                }
            ],
            dry_run,
        )
    if kind == "record_stop":
        if not _reolink_manual_record_enabled(record):
            return {
                "ok": True,
                "vendor": "reolink",
                "kind": kind,
                "skipped": True,
                "reason": "manual Reolink recording is disabled",
                "dry_run": dry_run,
            }
        return _reolink_post_json(
            context,
            record,
            "SetManualRec",
            [
                {
                    "cmd": "SetManualRec",
                    "action": 0,
                    "param": {"Rec": {"channel": channel, "enable": 0}},
                }
            ],
            dry_run,
        )
    if kind == "download_recording":
        if (
            record.get("skip_when_full_viewers")
            and context.get("active_full_viewers", 0) > 0
        ):
            return {
                "ok": True,
                "skipped": True,
                "reason": "active full-stream viewers are present",
                "active_full_viewers": context.get("active_full_viewers", 0),
            }
        download_path = _render_template(
            record.get("download_path")
            or _default_launch_download_path(config, action["event"], action["camera"]),
            context,
        )
        search_result, files = _reolink_search_files(context, record, window, dry_run)
        result = {
            "ok": True,
            "vendor": "reolink",
            "dry_run": dry_run,
            "download_path": download_path,
            "search": search_result,
        }
        if dry_run:
            return result
        if not files:
            raise LaunchWorkflowError("Reolink Search returned no recordings.")
        result["downloads"] = _reolink_download_files(
            context, record, files, str(download_path)
        )
        return result
    raise LaunchWorkflowError(f"Unsupported Reolink launch action '{kind}'.")


def _local_rtsp_recording_key(action: Dict[str, Any]) -> str:
    event_id = str((action.get("event") or {}).get("id") or "launch")
    return f"{event_id}:{action.get('plan')}:{action.get('camera')}"


def _local_rtsp_recording_source(
    camera_config: Dict[str, Any], record: Dict[str, Any], context: Dict[str, Any]
) -> str:
    source = _render_template(
        record.get("rtsp_url")
        or record.get("source_url")
        or camera_config.get("rtsp_url")
        or "",
        context,
    )
    source = str(source or "").strip()
    if source:
        return source
    raise LaunchWorkflowError(
        "Local RTSP launch recording requires the camera's high-definition rtsp_url "
        "or record.rtsp_url. The low-resolution PTZ aiming stream is not used unless "
        "it is explicitly configured as record.rtsp_url."
    )


def _local_rtsp_recording_path(
    config: Dict[str, Any],
    action: Dict[str, Any],
    record: Dict[str, Any],
    context: Dict[str, Any],
) -> str:
    path = _render_template(
        record.get("download_path")
        or record.get("output_path")
        or _default_launch_download_path(config, action["event"], action["camera"]),
        context,
    )
    return str(path)


def _local_rtsp_ffmpeg_command(
    source_url: str,
    output_path: str,
    record: Dict[str, Any],
    duration_s: int,
) -> list[str]:
    transport = str(record.get("rtsp_transport") or record.get("transport") or "tcp")
    video_codec = str(record.get("video_codec") or record.get("codec") or "copy")
    command = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        str(record.get("loglevel") or "error"),
        "-rtsp_transport",
        transport,
        # Give up on a stalled stream instead of hanging; the launch loop
        # restarts a recorder that ends early (see
        # supervise_local_rtsp_recorders).
        "-timeout",
        str(int(float(record.get("rtsp_timeout_s") or 20) * 1_000_000)),
        "-i",
        source_url,
        "-map",
        "0:v:0",
    ]
    if _bool_config(record.get("audio"), True):
        # Keep the camera's audio when it sends any ("?" = optional, so
        # cameras without audio still record). Convert to AAC so G.711/PCM
        # camera audio fits in an MP4; it's cheap next to the copied video.
        command.extend(
            [
                "-map",
                "0:a:0?",
                "-c:a",
                str(record.get("audio_codec") or "aac"),
                "-b:a",
                str(record.get("audio_bitrate") or "96k"),
            ]
        )
    else:
        command.append("-an")
    command.extend(["-t", str(max(1, int(duration_s or 1)))])
    if video_codec == "copy":
        command.extend(["-c:v", "copy"])
    else:
        command.extend(["-c:v", video_codec])
    # Fragmented MP4 stays playable up to the last fragment written even if
    # ffmpeg is killed or the container restarts mid-launch; a plain MP4 is
    # unreadable until its index is written at the very end.
    # finalize_recording() turns it into a regular faststart MP4 afterwards.
    command.extend(
        [
            # Write each fragment to disk as soon as it's complete.
            "-flush_packets",
            "1",
            "-movflags",
            "+frag_keyframe+empty_moov+default_base_moof",
            "-f",
            "mp4",
            "-y",
            output_path,
        ]
    )
    return command


def finalize_recording(path: str) -> bool:
    """Rewrite a fragmented MP4 as a regular faststart MP4 (stream copy).

    Regular MP4s seek better in browsers. If the remux fails, the fragmented
    file is left in place; it still plays.
    """
    if not path or not os.path.isfile(path) or os.path.getsize(path) <= 0:
        return False
    tmp_path = f"{path}.finalize-tmp"
    try:
        completed = subprocess.run(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                path,
                "-map",
                "0",
                "-c",
                "copy",
                "-movflags",
                "+faststart",
                "-f",
                "mp4",
                "-y",
                tmp_path,
            ],
            capture_output=True,
            text=True,
            timeout=1800,
        )
        if (
            completed.returncode == 0
            and os.path.isfile(tmp_path)
            and os.path.getsize(tmp_path) > 0
        ):
            os.replace(tmp_path, path)
            return True
        logger.warning(
            "Could not finalize recording %s: %s",
            path,
            (completed.stderr or "").strip()[-300:],
        )
    except Exception as exc:
        logger.warning("Could not finalize recording %s: %s", path, exc)
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
    return False


# Low-res launch recordings are re-encoded when they finish: over a lossy
# mesh the camera's stream can carry truncated frames that ffmpeg conceals
# but Chrome's decoder rejects, which stops playback partway through. At
# sub-stream sizes this is cheap; full-resolution streams are only remuxed.
LOW_RES_REENCODE_MAX_HEIGHT = 720
_finalize_serial_lock = threading.Lock()


def _probe_video_height(path: str) -> int | None:
    try:
        completed = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=height",
                "-of",
                "csv=p=0",
                path,
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
        return int((completed.stdout or "").strip().splitlines()[0])
    except Exception:
        return None


def _should_reencode(record: Dict[str, Any], path: str) -> bool:
    mode = str((record or {}).get("reencode", "auto")).strip().lower()
    if mode in {"true", "1", "yes", "always"}:
        return True
    if mode in {"false", "0", "no", "never"}:
        return False
    height = _probe_video_height(path)
    return height is not None and height <= LOW_RES_REENCODE_MAX_HEIGHT


def combine_recordings(paths: list[str], output_path: str, reencode: bool) -> bool:
    """Join recording pieces (restart parts or SD-card chunks) into one
    faststart MP4 at output_path, re-encoding the video when asked.

    The pieces are removed on success; on failure they are left in place.
    """
    inputs = [
        path
        for path in paths
        if path
        and os.path.isfile(path)
        and _file_size(path) >= LOCAL_RTSP_MIN_PART_BYTES
    ]
    if not inputs:
        return False
    tmp_path = f"{output_path}.combine-tmp"
    list_path = f"{output_path}.combine-list.txt"
    command = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-fflags",
        "+genpts+discardcorrupt",
        "-err_detect",
        "ignore_err",
    ]
    if len(inputs) > 1:
        with open(list_path, "w") as list_file:
            for path in inputs:
                escaped = os.path.abspath(path).replace("'", "'\\''")
                list_file.write(f"file '{escaped}'\n")
        command += ["-f", "concat", "-safe", "0", "-i", list_path]
    else:
        command += ["-i", inputs[0]]
    command += ["-map", "0:v:0", "-map", "0:a:0?"]
    if reencode:
        command += [
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "23",
            "-pix_fmt",
            "yuv420p",
            "-threads",
            "2",
            "-c:a",
            "aac",
            "-b:a",
            "96k",
        ]
    else:
        command += ["-c", "copy"]
    command += ["-movflags", "+faststart", "-f", "mp4", "-y", tmp_path]
    try:
        completed = subprocess.run(
            command, capture_output=True, text=True, timeout=3 * 3600
        )
        if (
            completed.returncode == 0
            and os.path.isfile(tmp_path)
            and os.path.getsize(tmp_path) > 0
        ):
            os.replace(tmp_path, output_path)
            for path in inputs:
                if os.path.abspath(path) != os.path.abspath(output_path):
                    try:
                        os.remove(path)
                    except OSError:
                        pass
            return True
        logger.warning(
            "Could not combine recordings into %s: %s",
            output_path,
            (completed.stderr or "").strip()[-300:],
        )
    except Exception as exc:
        logger.warning("Could not combine recordings into %s: %s", output_path, exc)
    finally:
        for leftover in (tmp_path, list_path):
            if os.path.exists(leftover):
                os.remove(leftover)
    return False


def finalize_recording_set(
    paths: list[str], output_path: str, record: Dict[str, Any] | None = None
) -> bool:
    """Turn a finished launch recording (one or more parts) into a single
    browser-friendly MP4 at output_path."""
    inputs = [path for path in paths if _file_size(path) >= LOCAL_RTSP_MIN_PART_BYTES]
    if not inputs:
        return False
    with _finalize_serial_lock:
        reencode = _should_reencode(record or {}, inputs[0])
        if len(inputs) == 1 and not reencode:
            ok = finalize_recording(inputs[0])
            if ok and os.path.abspath(inputs[0]) != os.path.abspath(output_path):
                os.replace(inputs[0], output_path)
            return ok
        if combine_recordings(inputs, output_path, reencode):
            return True
        # Fall back to remuxing each piece so they at least play.
        for path in inputs:
            finalize_recording(path)
        return False


def _finalize_recording_set_in_background(
    paths: list[str], output_path: str, record: Dict[str, Any] | None
) -> None:
    tracked = {os.path.abspath(path) for path in paths} | {os.path.abspath(output_path)}

    def run():
        try:
            finalize_recording_set(paths, output_path, record)
        finally:
            with _finalizing_lock:
                _finalizing_paths.difference_update(tracked)

    with _finalizing_lock:
        _finalizing_paths.update(tracked)
    threading.Thread(target=run, name="finalize-recordings", daemon=True).start()


def _finalize_recordings_in_background(paths: list[str]) -> None:
    def run():
        for path in paths:
            finalize_recording(path)
            with _finalizing_lock:
                _finalizing_paths.discard(os.path.abspath(path))

    with _finalizing_lock:
        _finalizing_paths.update(os.path.abspath(path) for path in paths)
    threading.Thread(target=run, name="finalize-recordings", daemon=True).start()


def _part_path(base_path: str, part: int) -> str:
    if part <= 1:
        return base_path
    root, extension = os.path.splitext(base_path)
    return f"{root}-part{part}{extension or '.mp4'}"


def _start_local_rtsp_process(source_url: str, path: str, record, duration_s: int):
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    command = _local_rtsp_ffmpeg_command(source_url, path, record, duration_s)
    process = subprocess.Popen(
        command,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return process, command


def _stop_process(process, timeout_s: float = 5) -> None:
    process.terminate()
    try:
        process.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


def supervise_local_rtsp_recorders(now_ts: float | None = None) -> list[Dict]:
    """Restart recorders whose ffmpeg ended, or stalled, before their window did.

    On a flaky mesh link the RTSP session can drop mid-launch, or stay open
    while no video arrives; each restart writes the next -partN.mp4 so earlier
    footage is kept.
    """
    now_ts = time.time() if now_ts is None else now_ts
    restarted = []
    for key, recorder in list(_local_rtsp_recorders.items()):
        process = recorder.get("process")
        if process is None:
            continue
        remaining = int(float(recorder.get("ends_at") or 0) - now_ts)
        reason = None
        if process.poll() is None:
            size = _file_size(recorder.get("path") or "")
            if size > int(recorder.get("last_size", -1)):
                recorder["last_size"] = size
                recorder["last_growth_at"] = now_ts
                continue
            last_growth_at = float(
                recorder.get("last_growth_at") or recorder.get("started_at") or now_ts
            )
            if (
                now_ts - last_growth_at < LOCAL_RTSP_STALL_S
                or remaining < LOCAL_RTSP_MIN_RESTART_S
            ):
                continue
            reason = f"stalled for {int(now_ts - last_growth_at)}s"
            try:
                _stop_process(process)
            except Exception as exc:
                logger.warning("Could not stop stalled recorder %s: %s", key, exc)
                continue
        else:
            if remaining < LOCAL_RTSP_MIN_RESTART_S:
                continue
            reason = f"ended early (exit {process.returncode})"
        part = int(recorder.get("part") or 1) + 1
        path = _part_path(recorder["base_path"], part)
        try:
            new_process, command = _start_local_rtsp_process(
                recorder["source_url"], path, recorder.get("record") or {}, remaining
            )
        except Exception as exc:
            logger.warning("Could not restart launch recorder %s: %s", key, exc)
            continue
        logger.warning(
            "Launch recorder for %s %s; restarted as part %s for the remaining %ss.",
            recorder.get("camera"),
            reason,
            part,
            remaining,
        )
        recorder.update(
            {
                "process": new_process,
                "path": path,
                "part": part,
                "command": _sanitize_command_for_logs(command),
                "last_size": -1,
                "last_growth_at": now_ts,
            }
        )
        recorder.setdefault("paths", []).append(path)
        restarted.append({"key": key, "part": part, "path": path, "reason": reason})
    return restarted


def _file_size(path: str) -> int:
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def _execute_local_rtsp_record_action(
    config: Dict[str, Any],
    action: Dict[str, Any],
    camera_config: Dict[str, Any],
    record: Dict[str, Any],
    context: Dict[str, Any],
    window: Dict[str, datetime],
    dry_run: bool,
) -> Dict[str, Any]:
    kind = action["kind"]
    recording_key = _local_rtsp_recording_key(action)
    output_path = _local_rtsp_recording_path(config, action, record, context)
    duration_s = _parse_int(
        record.get("manual_record_duration_s") or record.get("duration_s"),
        max(1, int((window["stop_utc"] - window["start_utc"]).total_seconds()) + 300),
    )
    result = {
        "ok": True,
        "vendor": "local_rtsp",
        "kind": kind,
        "camera": action["camera"],
        "recording_key": recording_key,
        "download_path": output_path,
        "dry_run": dry_run,
    }

    if kind == "record_start":
        existing = _local_rtsp_recorders.get(recording_key)
        existing_process = (
            existing.get("process") if isinstance(existing, dict) else None
        )
        if existing_process and existing_process.poll() is None:
            result.update(
                {
                    "already_running": True,
                    "pid": existing_process.pid,
                    "command": existing.get("command"),
                }
            )
            return result

        source_url = _local_rtsp_recording_source(camera_config, record, context)
        command = _local_rtsp_ffmpeg_command(
            source_url, output_path, record, duration_s
        )
        result.update(
            {
                "source": _sanitize_url_for_logs(source_url),
                "command": _sanitize_command_for_logs(command),
                "duration_s": duration_s,
            }
        )
        if dry_run:
            return result

        process, _ = _start_local_rtsp_process(
            source_url, output_path, record, duration_s
        )
        started_at = time.time()
        _local_rtsp_recorders[recording_key] = {
            "process": process,
            "path": output_path,
            "paths": [output_path],
            "base_path": output_path,
            "part": 1,
            "source_url": source_url,
            "record": record,
            "ends_at": started_at + duration_s,
            "command": result["command"],
            "started_at": started_at,
            "last_growth_at": started_at,
            "camera": action["camera"],
        }
        result["pid"] = process.pid
        return result

    if kind == "record_stop":
        recorder = _local_rtsp_recorders.pop(recording_key, None)
        process = recorder.get("process") if isinstance(recorder, dict) else None
        if process and process.poll() is None:
            timeout_s = float(record.get("stop_timeout_s") or 10)
            process.terminate()
            try:
                process.wait(timeout=timeout_s)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
                result["killed"] = True
        result["returncode"] = process.poll() if process else None
        paths = (recorder or {}).get("paths") or [output_path]
        if len(paths) > 1:
            # Drop restart parts that never received video.
            kept = []
            for path in paths:
                if _file_size(path) < LOCAL_RTSP_MIN_PART_BYTES:
                    try:
                        os.remove(path)
                    except OSError:
                        pass
                else:
                    kept.append(path)
            result["empty_parts_removed"] = len(paths) - len(kept)
            paths = kept
        result["parts"] = len(paths)
        if process:
            _finalize_recording_set_in_background(
                [path for path in paths if _file_size(path) > 0],
                (recorder or {}).get("base_path") or output_path,
                record,
            )
        result["bytes"] = sum(_file_size(path) for path in paths)
        result["url"] = (
            _launch_file_url(
                str((config.get("global") or {}).get("work_dir")), output_path
            )
            if (config.get("global") or {}).get("work_dir")
            else ""
        )
        if not process:
            result["warning"] = (
                "No in-memory local RTSP recorder was running for this launch. "
                "The process may have already ended or Fenetre may have restarted."
            )
        return result

    if kind == "download_recording":
        result["bytes"] = _file_size(output_path)
        result["url"] = (
            _launch_file_url(
                str((config.get("global") or {}).get("work_dir")), output_path
            )
            if (config.get("global") or {}).get("work_dir")
            else ""
        )
        return result

    raise LaunchWorkflowError(f"Unsupported local RTSP launch action '{kind}'.")


def test_reolink_recording_action(
    config: Dict[str, Any],
    camera_name: str,
    record: Dict[str, Any],
    kind: str,
    dry_run: bool = True,
    now: datetime | None = None,
    window_seconds: int = 900,
) -> Dict[str, Any]:
    cameras = config.get("cameras") or {}
    camera_config = cameras.get(camera_name)
    if not isinstance(camera_config, dict):
        raise LaunchWorkflowError(f"Camera '{camera_name}' was not found.")
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    event_id = f"reolink-test-{int(now.timestamp())}"
    event = {
        "id": event_id,
        "name": "Reolink Recording Test",
        "launch_time_utc": now.isoformat(),
    }
    action = {
        "key": f"{event_id}:admin-test:{camera_name}:{kind}",
        "kind": kind,
        "event": event,
        "plan": "admin-test",
        "camera": camera_name,
        "config_key": {
            "record_start": "start",
            "record_stop": "stop",
            "download_recording": "download",
        }.get(kind, ""),
    }
    context = _action_context(event, "admin-test", camera_name, camera_config)
    context.update(
        {
            "record_start_utc": (now - timedelta(seconds=window_seconds)).isoformat(),
            "record_stop_utc": now.isoformat(),
            "record_start_local": (now - timedelta(seconds=window_seconds))
            .astimezone(_timezone_for_config(config))
            .isoformat(),
            "record_stop_local": now.astimezone(
                _timezone_for_config(config)
            ).isoformat(),
        }
    )
    window = {
        "start_utc": now - timedelta(seconds=window_seconds),
        "stop_utc": now,
        "start_local": (now - timedelta(seconds=window_seconds)).astimezone(
            _timezone_for_config(config)
        ),
        "stop_local": now.astimezone(_timezone_for_config(config)),
    }
    record = {**record, "vendor": "reolink"}
    return _execute_reolink_record_action(
        config, action, record, context, window, dry_run=bool(dry_run)
    )


def execute_launch_action(
    config: Dict[str, Any],
    action: Dict[str, Any],
    dry_run: bool = True,
    active_view_counter: Callable[[str, str], int] | None = None,
) -> Dict[str, Any]:
    cameras = config.get("cameras") or {}
    camera_name = action["camera"]
    camera_config = cameras.get(camera_name)
    if not isinstance(camera_config, dict):
        raise LaunchWorkflowError(f"Camera '{camera_name}' was not found.")

    workflow = launch_workflow_config(config)
    plan = _plan_by_id(workflow, str(action["plan"]))
    camera_plan = (plan.get("cameras") or {}).get(camera_name) or {}
    if not isinstance(camera_plan, dict):
        raise LaunchWorkflowError(f"No launch camera plan for '{camera_name}'.")
    active_full_viewers = (
        int(active_view_counter(camera_name, "full")) if active_view_counter else 0
    )
    context = _action_context(
        action["event"],
        action["plan"],
        camera_name,
        camera_config,
        active_full_viewers=active_full_viewers,
    )
    context = _add_record_window_context(
        context, config, workflow, plan, action["event"]
    )

    kind = action["kind"]
    if not dry_run and kind in {"record_start", "record_stop", "download_recording"}:
        try:
            write_launch_metadata(config, action["event"])
        except Exception as exc:
            logger.warning("Could not save launch metadata: %s", exc)
    if kind == "pause_tour":
        if dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "key": action["key"],
                "kind": kind,
                "camera": camera_name,
                "tour": "pause",
                "active_full_viewers": active_full_viewers,
            }
        return set_tour_state(
            camera_name, camera_config, "pause", owner="launch-workflow"
        )
    if kind == "resume_tour":
        if (
            isinstance(camera_config.get("ptz"), dict)
            and isinstance(camera_config["ptz"].get("astro"), dict)
            and camera_config["ptz"]["astro"].get("enabled")
        ):
            # Sun tracking replaces the tour on this camera.
            return {
                "ok": True,
                "key": action["key"],
                "kind": kind,
                "camera": camera_name,
                "skipped": "sun tracking is on for this camera",
            }
        if dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "key": action["key"],
                "kind": kind,
                "camera": camera_name,
                "tour": "resume",
                "active_full_viewers": active_full_viewers,
            }
        return set_tour_state(
            camera_name, camera_config, "resume", owner="launch-workflow"
        )
    if kind == "goto_preset":
        if dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "key": action["key"],
                "kind": kind,
                "camera": camera_name,
                "preset": str(camera_plan.get("preset")),
                "active_full_viewers": active_full_viewers,
            }
        return goto_preset(
            camera_name,
            camera_config,
            str(camera_plan.get("preset")),
            owner="launch-workflow",
        )
    if kind == "image_profile":
        if dry_run:
            return apply_image_profile(
                camera_name,
                camera_config,
                profile_name=str(camera_plan.get("image_profile")),
                dry_run=True,
            )
        return apply_image_profile(
            camera_name,
            camera_config,
            profile_name=str(camera_plan.get("image_profile")),
            dry_run=False,
        )
    if kind in {"record_start", "record_stop", "download_recording"}:
        record = camera_plan.get("record") or {}
        if not isinstance(record, dict):
            record = {}
        config_key = action.get("config_key") or ""
        vendor = _record_vendor(record)
        if vendor == "reolink" and not (
            record.get(f"{config_key}_command") or record.get(f"{config_key}_url")
        ):
            return _execute_reolink_record_action(
                config,
                action,
                record,
                context,
                _record_window(config, workflow, plan, action["event"]),
                dry_run=bool(dry_run),
            )
        if _is_local_rtsp_record_vendor(vendor) and not (
            record.get(f"{config_key}_command") or record.get(f"{config_key}_url")
        ):
            return _execute_local_rtsp_record_action(
                config,
                action,
                camera_config,
                record,
                context,
                _record_window(config, workflow, plan, action["event"]),
                dry_run=bool(dry_run),
            )
        hook_config = {}
        if record.get(f"{config_key}_command"):
            hook_config["command"] = record.get(f"{config_key}_command")
        if record.get(f"{config_key}_url"):
            hook_config["url"] = record.get(f"{config_key}_url")
        for key in (
            f"{config_key}_method",
            f"{config_key}_headers",
            f"{config_key}_json",
            f"{config_key}_data",
            f"{config_key}_timeout_s",
            f"{config_key}_download_path",
        ):
            if key in record:
                hook_config[key.replace(f"{config_key}_", "")] = record[key]
        if config_key == "download" and record.get("download_path"):
            hook_config["download_path"] = record.get("download_path")
        if record.get("skip_when_full_viewers"):
            hook_config["skip_when_full_viewers"] = True
        return _execute_hook(action, hook_config, context, dry_run=bool(dry_run))
    raise LaunchWorkflowError(f"Unsupported launch action kind '{kind}'.")


# A launch that moves this much after its recording started is treated as a
# scrub (or a hold long enough to recycle): the recording is stopped, its
# footage deleted, and the launch recorded again at the new time. Shorter
# slips while recording just move the stop time later.
LAUNCH_SCRUB_SLIP_S = 15 * 60
# Wrap-up steps to run when a launch is reset, keyed by the setup step that
# made them necessary.
RESET_WRAP_UP_KINDS = {"record_stop": "record_start", "resume_tour": "pause_tour"}
FINALIZE_WAIT_S = 600


def _event_action_keys(state: Dict[str, Any], event_id: str) -> list[str]:
    prefix = f"{event_id}:"
    return [key for key in (state.get("actions") or {}) if key.startswith(prefix)]


def _run_wrap_up_actions(
    config: Dict[str, Any],
    state: Dict[str, Any],
    actions: list[Dict[str, Any]],
    active_view_counter: Callable[[str, str], int] | None,
) -> list[Dict[str, Any]]:
    executed = state.get("actions") or {}
    results = []
    for action in actions:
        setup_kind = RESET_WRAP_UP_KINDS.get(action["kind"])
        if not setup_kind or action["key"] in executed:
            continue
        setup_key = action["key"].rsplit(":", 1)[0] + f":{setup_kind}"
        if setup_key not in executed:
            continue
        try:
            result = execute_launch_action(
                config, action, dry_run=False, active_view_counter=active_view_counter
            )
            results.append({"action": action["key"], "result": result})
            executed[action["key"]] = {
                "completed_at": datetime.now(timezone.utc).isoformat(),
                "result": result,
            }
        except Exception as exc:
            logger.warning("Wrap-up %s failed: %s", action["key"], exc)
            results.append({"action": action["key"], "error": str(exc)})
    return results


def _wait_for_finalizing(directory: str, timeout_s: float) -> None:
    prefix = os.path.abspath(directory) + os.sep
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        with _finalizing_lock:
            busy = any(path.startswith(prefix) for path in _finalizing_paths)
        if not busy:
            return
        time.sleep(2)


def _delete_launch_footage(config: Dict[str, Any], event: Dict[str, Any]) -> list[str]:
    directory = _launch_directory(config, event)
    if not os.path.isdir(directory):
        return []
    _wait_for_finalizing(directory, FINALIZE_WAIT_S)
    removed = []
    for name in sorted(os.listdir(directory)):
        path = os.path.join(directory, name)
        if os.path.isfile(path) or os.path.islink(path):
            try:
                os.remove(path)
                removed.append(name)
            except OSError as exc:
                logger.warning("Could not delete %s: %s", path, exc)
    try:
        os.rmdir(directory)
    except OSError:
        pass
    return removed


def handle_rescheduled_launches(
    config: Dict[str, Any],
    state: Dict[str, Any],
    events: list[Dict[str, Any]],
    now: datetime,
    active_view_counter: Callable[[str, str], int] | None = None,
) -> list[Dict[str, Any]]:
    """Handle launches whose time moved after their recording started.

    A short hold while recording needs nothing: the stop time follows the
    launch time. A scrub, a long hold, or a new time announced after the
    recording already ended stops the recording, deletes its footage (it
    can't contain the launch) and clears the launch's actions so it records
    again at the new time. A launch that drops off the schedule mid-recording
    is stopped but its footage kept, since we can't tell why it went away.
    Returns what was done, for logging.
    """
    attempts = state.get("launch_attempts") or {}
    if not attempts:
        return []
    now_ts = now.timestamp()
    by_id = {event["id"]: event for event in events}
    executed = state.setdefault("actions", {})
    changes = []
    for event_id, attempt in list(attempts.items()):
        recorded_ts = float(attempt.get("launch_timestamp") or 0)
        stopped = any(
            key.endswith(":record_stop") for key in _event_action_keys(state, event_id)
        )
        current = by_id.get(event_id)
        if current is None:
            if now_ts > recorded_ts + 2 * 86400:
                attempts.pop(event_id, None)
            elif not stopped and now_ts > recorded_ts + LAUNCH_SCRUB_SLIP_S:
                stored = attempt.get("event") or {}
                if stored:
                    wrap_up = _run_wrap_up_actions(
                        config,
                        state,
                        _event_actions(config, stored),
                        active_view_counter,
                    )
                    logger.warning(
                        "Launch %s dropped off the schedule while recording; "
                        "stopped recording and kept the footage.",
                        attempt.get("name") or event_id,
                    )
                    changes.append(
                        {"launch": event_id, "change": "missing", "wrap_up": wrap_up}
                    )
            continue

        new_ts = float(current["launch_timestamp"])
        slip = new_ts - recorded_ts
        if slip < 60:
            continue
        actions = _event_actions(config, current)
        setup_due = [
            _parse_datetime(action["due_at"]).timestamp()
            for action in actions
            if action["kind"] in SETUP_ACTION_KINDS
        ]
        new_start_ts = min(setup_due) if setup_due else new_ts
        if new_start_ts <= now_ts or (not stopped and slip < LAUNCH_SCRUB_SLIP_S):
            # Still recording through a short hold (the stop moves with the
            # launch), or the new time came in too late to record again.
            if not stopped:
                attempt["launch_timestamp"] = new_ts
                # ffmpeg was started with a fixed -t; moving the end lets the
                # supervisor record on in a new part when it exits early.
                for key, recorder in _local_rtsp_recorders.items():
                    if key.startswith(f"{event_id}:"):
                        recorder["ends_at"] = float(recorder.get("ends_at") or 0) + slip
            continue

        wrap_up = _run_wrap_up_actions(config, state, actions, active_view_counter)
        removed = _delete_launch_footage(config, current)
        for key in _event_action_keys(state, event_id):
            executed.pop(key, None)
        failures = state.get("failures") or {}
        for key in [key for key in failures if key.startswith(f"{event_id}:")]:
            failures.pop(key, None)
        attempts.pop(event_id, None)
        change = {
            "launch": event_id,
            "name": current.get("name"),
            "change": "rescheduled",
            "old_launch_time_utc": datetime.fromtimestamp(
                recorded_ts, timezone.utc
            ).isoformat(),
            "new_launch_time_utc": current.get("launch_time_utc"),
            "wrap_up": wrap_up,
            "deleted_files": removed,
            "at": now.isoformat(),
        }
        history = state.setdefault("launch_resets", [])
        history.append({k: v for k, v in change.items() if k != "wrap_up"})
        del history[:-20]
        logger.warning(
            "Launch %s moved from %s to %s after recording started; stopped "
            "recording, deleted %d file(s), will record again at the new time.",
            current.get("name") or event_id,
            change["old_launch_time_utc"],
            change["new_launch_time_utc"],
            len(removed),
        )
        changes.append(change)
    return changes


def _remember_launch_attempt(
    state: Dict[str, Any], action: Dict[str, Any], now: datetime
) -> None:
    event = action.get("event") or {}
    event_id = event.get("id")
    if not event_id:
        return
    state.setdefault("launch_attempts", {}).setdefault(
        event_id,
        {
            "launch_timestamp": event.get("launch_timestamp"),
            "name": event.get("name"),
            "started_at": now.isoformat(),
            "event": event,
        },
    )


def run_due_launch_actions(
    config: Dict[str, Any],
    now: datetime | None = None,
    dry_run: bool | None = None,
    active_view_counter: Callable[[str, str], int] | None = None,
) -> Dict[str, Any]:
    workflow = launch_workflow_config(config)
    if not _bool_config(workflow.get("enabled"), False):
        return {"ok": True, "enabled": False, "actions": []}
    if dry_run is None:
        dry_run = _bool_config(workflow.get("dry_run"), True)

    if not dry_run:
        supervise_local_rtsp_recorders()
    state = load_launch_state(config)
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    events = _source_events(workflow, config)
    changes = []
    attempts_before = json.dumps(
        state.get("launch_attempts"), sort_keys=True, default=str
    )
    if not dry_run:
        changes = handle_rescheduled_launches(
            config, state, events, now, active_view_counter=active_view_counter
        )
    actions = due_launch_actions(config, now=now, state=state, events=events)
    results = []
    for action in actions:
        try:
            result = execute_launch_action(
                config,
                action,
                dry_run=bool(dry_run),
                active_view_counter=active_view_counter,
            )
            results.append({"action": action, "result": result})
            if not dry_run:
                state.setdefault("actions", {})[action["key"]] = {
                    "completed_at": datetime.now(timezone.utc).isoformat(),
                    "result": result,
                }
                if action["kind"] == "record_start":
                    _remember_launch_attempt(state, action, now)
        except Exception as exc:
            results.append({"action": action, "error": str(exc)})
            if not dry_run:
                failure = state.setdefault("failures", {}).setdefault(
                    action["key"], {"count": 0}
                )
                failure["count"] = int(failure.get("count") or 0) + 1
                failure["last_error"] = str(exc)
                failure["last_attempt_at"] = datetime.now(timezone.utc).isoformat()
                logger.warning(
                    "Launch action %s failed (attempt %s of %s): %s",
                    action["key"],
                    failure["count"],
                    MAX_ACTION_ATTEMPTS,
                    exc,
                )
    # Only write when something changed; this is checked every few seconds.
    attempts_changed = attempts_before != json.dumps(
        state.get("launch_attempts"), sort_keys=True, default=str
    )
    if not dry_run and (actions or changes or attempts_changed):
        save_launch_state(config, state)
    return {
        "ok": True,
        "enabled": True,
        "dry_run": bool(dry_run),
        "actions": results,
        "launch_changes": changes,
    }
