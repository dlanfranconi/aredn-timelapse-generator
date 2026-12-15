import logging
import os
import difflib
import re
from typing import Any, Dict, Tuple, Optional

import yaml

from fenetre.config_file import load_config_yaml
from fenetre.http_auth import camera_tls_verify

from fenetre.log_sanitizer import sanitize_text_for_logs

logger = logging.getLogger(__name__)

DEFAULT_SUN_PATH_POSTPROCESSING = {
    "type": "sun_path",
    "enabled": True,
    "position": "top_center",
    "padding": 20,
    "overlay_width": 800,
    "major_bar_width": 2,
    "minor_bar_width": 1,
    "overlay_bar_width": 4,
    "overlay_rect_width": 4,
}
DEFAULT_FREQUENT_TIMELAPSE_FFMPEG_OPTIONS = (
    "-c:v libx264 -preset veryfast -crf 26 -pix_fmt yuv420p"
)
DEFAULT_DAILY_TIMELAPSE_FFMPEG_OPTIONS = (
    "-c:v libx264 -preset medium -crf 28 -pix_fmt yuv420p -movflags +faststart"
)
DEFAULT_DAILY_TIMELAPSE_TARGET_SIZE_MB = 20
DEFAULT_MAX_CONCURRENT_IMAGE_JOBS = 4


class ConfigError(Exception):
    pass


_REDACTED = "REDACTED"
_SENSITIVE_CONFIG_KEYS = {
    "api_key",
    "auth",
    "authorization",
    "client_secret",
    "credential",
    "credentials",
    "key",
    "pass",
    "password",
    "password_hash",
    "passwd",
    "private_key",
    "pwd",
    "secret",
    "session",
    "token",
}


def _is_sensitive_config_key(key: Any) -> bool:
    normalized = re.sub(r"[^a-z0-9]+", "_", str(key).strip().lower()).strip("_")
    return normalized in _SENSITIVE_CONFIG_KEYS or normalized.endswith(
        ("_password", "_password_hash", "_secret", "_token", "_api_key")
    )


def _redacted_scalar(value: Any) -> Any:
    if value is None or value == "":
        return value
    return _REDACTED


def _redact_config_for_logs(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: (
                _redacted_scalar(item)
                if _is_sensitive_config_key(key)
                else _redact_config_for_logs(item)
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact_config_for_logs(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_redact_config_for_logs(item) for item in value)
    if isinstance(value, str):
        return sanitize_text_for_logs(value)
    return value


def _log_config_diff(section_name: str, before: Dict, after: Dict):
    """Logs the difference between two configuration dictionaries using YAML."""
    safe_before = _redact_config_for_logs(before)
    safe_after = _redact_config_for_logs(after)
    before_str = yaml.dump(
        safe_before, sort_keys=True, default_flow_style=False, indent=2
    )
    after_str = yaml.dump(
        safe_after, sort_keys=True, default_flow_style=False, indent=2
    )

    if before_str != after_str:
        diff = difflib.unified_diff(
            before_str.splitlines(keepends=True),
            after_str.splitlines(keepends=True),
            fromfile=f"{section_name}_original",
            tofile=f"{section_name}_validated",
        )
        diff_str = "".join(diff)
        logger.warning(
            f"Configuration for '{section_name}' has been sanitized. "
            "Some values may have been ignored, coerced, or set to defaults.\n"
            f"Configuration diff for '{section_name}':\n{diff_str}"
        )


# Spellings http_auth.camera_tls_verify reads as true or false.
_BOOL_WORDS = {"", "1", "0", "true", "false", "yes", "no", "y", "n", "on", "off"}


def _bool(value, path, errors, default=None):
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    errors.append(f"{path}: expected bool, got {type(value).__name__}")
    return default


def _int(value, path, errors, default=None, min_value=None, max_value=None):
    if value is None:
        return default
    if isinstance(value, int):
        if (min_value is not None and value < min_value) or (
            max_value is not None and value > max_value
        ):
            errors.append(
                f"{path}: expected int in range [{min_value},{max_value}], got {value}"
            )
            return default
        return value
    errors.append(f"{path}: expected int, got {type(value).__name__}")
    return default


def _float(value, path, errors, default=None, min_value=None, max_value=None):
    if value is None:
        return default
    if isinstance(value, (int, float)):
        v = float(value)
        if (min_value is not None and v < min_value) or (
            max_value is not None and v > max_value
        ):
            errors.append(
                f"{path}: expected number in range [{min_value},{max_value}], got {value}"
            )
            return default
        return v
    errors.append(f"{path}: expected number, got {type(value).__name__}")
    return default


def _str(value, path, errors, default=None, choices=None):
    if value is None:
        return default
    if isinstance(value, str):
        if choices and value not in choices:
            errors.append(
                f"{path}: expected one of {sorted(list(choices))}, got '{value}'"
            )
            return default
        return value
    errors.append(f"{path}: expected str, got {type(value).__name__}")
    return default


def _dict(value, path, errors, default=None):
    if value is None:
        return default or {}
    if isinstance(value, dict):
        return value
    errors.append(f"{path}: expected mapping, got {type(value).__name__}")
    return default or {}


def _warn_unknown_keys(section_name: str, got: Dict, allowed_keys: set):
    for k in got.keys():
        if k not in allowed_keys:
            logger.warning(f"{section_name}: unknown key '{k}' will be ignored")


def _validate_global(cfg: Dict, errors) -> Dict:
    allowed = {
        "work_dir",
        "media_dir",
        "log_dir",
        "logging_level",
        "logging_levels",
        "timezone",
        "storage_management",
        "user_agent",
        "log_max_bytes",
        "log_backup_count",
        "ui",
        "go2rtc",
        "deployment_name",
        "mqtt",
        "profiler",
        "serialize_background_jobs",
        "max_concurrent_image_jobs",
        "launch_workflow",
        "rocket_launches",
    }
    _warn_unknown_keys("global", cfg, allowed)

    out: Dict = {}
    work_dir = _str(cfg.get("work_dir"), "global.work_dir", errors)
    if not work_dir:
        errors.append("global.work_dir: required string is missing")
    else:
        out["work_dir"] = os.path.abspath(work_dir)

    media_dir = cfg.get("media_dir")
    if media_dir is not None:
        media_dir = _str(media_dir, "global.media_dir", errors)
        if media_dir:
            out["media_dir"] = os.path.abspath(media_dir)

    log_dir = cfg.get("log_dir")
    if log_dir is not None:
        out["log_dir"] = os.path.abspath(_str(log_dir, "global.log_dir", errors))

    level = cfg.get("logging_level", "INFO")
    level = _str(level, "global.logging_level", errors)
    if isinstance(level, str):
        level = level.upper()
        if level not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
            errors.append(
                f"global.logging_level: unsupported value '{level}' (DEBUG, INFO, WARNING, ERROR, CRITICAL)"
            )
    out["logging_level"] = level or "INFO"

    logging_levels = cfg.get("logging_levels")
    if logging_levels is not None and not isinstance(logging_levels, dict):
        errors.append("global.logging_levels: expected mapping of module->level")
        out["logging_levels"] = {}
    else:
        out["logging_levels"] = logging_levels or {}

    tz = _str(cfg.get("timezone"), "global.timezone", errors)
    if not tz:
        errors.append("global.timezone: required string is missing")
    out["timezone"] = tz or "UTC"

    sm = _dict(cfg.get("storage_management"), "global.storage_management", errors)
    if sm:
        sm_out = {}
        sm_out["enabled"] = _bool(
            sm.get("enabled"),
            "global.storage_management.enabled",
            errors,
            default=False,
        )
        sm_out["dry_run"] = _bool(
            sm.get("dry_run"), "global.storage_management.dry_run", errors, default=True
        )
        sm_out["check_interval_s"] = _int(
            sm.get("check_interval_s"),
            "global.storage_management.check_interval_s",
            errors,
            default=300,
            min_value=1,
        )
        sm_out["work_dir_max_size_GB"] = _int(
            sm.get("work_dir_max_size_GB"),
            "global.storage_management.work_dir_max_size_GB",
            errors,
            default=10,
            min_value=1,
        )
        # No default cap here (unlike work_dir_max_size_GB): a silent
        # default would newly start pruning any existing camera's photos on
        # upgrade for deployments that already had storage_management
        # enabled but never configured a per-camera limit. Leave unset
        # (None -- no per-camera limit) unless the operator opts in.
        sm_out["camera_max_size_GB"] = _int(
            sm.get("camera_max_size_GB"),
            "global.storage_management.camera_max_size_GB",
            errors,
            min_value=1,
        )
        sm_out["prune_snapshots_first"] = _bool(
            sm.get("prune_snapshots_first"),
            "global.storage_management.prune_snapshots_first",
            errors,
            default=True,
        )
        out["storage_management"] = sm_out

    out["user_agent"] = _str(cfg.get("user_agent"), "global.user_agent", errors)
    out["log_max_bytes"] = _int(
        cfg.get("log_max_bytes"),
        "global.log_max_bytes",
        errors,
        default=10_000_000,
        min_value=1024,
    )
    out["log_backup_count"] = _int(
        cfg.get("log_backup_count"),
        "global.log_backup_count",
        errors,
        default=5,
        min_value=0,
    )
    # How many camera threads may decode/post-process/save full-resolution
    # frames at once. A 4K frame peaks around 130 MB through that pipeline, so
    # letting ~30 cameras do it simultaneously spikes past a few GB.
    out["max_concurrent_image_jobs"] = _int(
        cfg.get("max_concurrent_image_jobs"),
        "global.max_concurrent_image_jobs",
        errors,
        default=DEFAULT_MAX_CONCURRENT_IMAGE_JOBS,
        min_value=1,
    )
    serialize_background_jobs = cfg.get("serialize_background_jobs")
    if isinstance(serialize_background_jobs, bool):
        out["serialize_background_jobs"] = serialize_background_jobs
    elif serialize_background_jobs is None:
        out["serialize_background_jobs"] = "auto"
    elif isinstance(serialize_background_jobs, str):
        if serialize_background_jobs not in {"auto", "true", "false"}:
            errors.append(
                "global.serialize_background_jobs: expected bool or one of ['auto', 'true', 'false']"
            )
            out["serialize_background_jobs"] = "auto"
        elif serialize_background_jobs == "true":
            out["serialize_background_jobs"] = True
        elif serialize_background_jobs == "false":
            out["serialize_background_jobs"] = False
        else:
            out["serialize_background_jobs"] = "auto"
    else:
        errors.append(
            "global.serialize_background_jobs: expected bool or one of ['auto', 'true', 'false']"
        )
        out["serialize_background_jobs"] = "auto"

    out["deployment_name"] = _str(
        cfg.get("deployment_name"),
        "global.deployment_name",
        errors,
        default="fenetre.cam",
    )

    deployment_name = out.get("deployment_name") or "fenetre.cam"
    sanitized_deployment_name = re.sub(r"[^A-Za-z0-9_-]", "_", deployment_name)
    if not sanitized_deployment_name:
        sanitized_deployment_name = "fenetre"

    ui_cfg = _dict(cfg.get("ui"), "global.ui", errors)
    ui_out = {}
    _warn_unknown_keys(
        "global.ui",
        ui_cfg,
        {
            "landing_page",
            "fullscreen_camera",
            "main_website_url",
            "show_main_website_icon",
            "show_github_icon",
            "show_map_by_default",
            "public_site",
            "camera_order",
            "linked_deployments",
            "map_privacy_radius_m",
            "map_privacy_jitter_m",
            "carto_api_key",
        },
    )  # Add allowed keys for ui here
    ui_out["fullscreen_camera"] = _str(
        ui_cfg.get("fullscreen_camera"),
        "global.ui.fullscreen_camera",
        errors,
        default=None,
    )
    ui_out["landing_page"] = _str(
        ui_cfg.get("landing_page"),
        "global.ui.landing_page",
        errors,
        default="list",
    )
    ui_out["main_website_url"] = _str(
        ui_cfg.get("main_website_url"),
        "global.ui.main_website_url",
        errors,
        default="https://fenetre.cam",
    )
    ui_out["show_main_website_icon"] = _bool(
        ui_cfg.get("show_main_website_icon"),
        "global.ui.show_main_website_icon",
        errors,
        default=True,
    )
    ui_out["show_github_icon"] = _bool(
        ui_cfg.get("show_github_icon"),
        "global.ui.show_github_icon",
        errors,
        default=True,
    )
    ui_out["show_map_by_default"] = _bool(
        ui_cfg.get("show_map_by_default"),
        "global.ui.show_map_by_default",
        errors,
        default=False,
    )
    ui_out["public_site"] = _bool(
        ui_cfg.get("public_site"),
        "global.ui.public_site",
        errors,
        default=True,
    )
    camera_order_cfg = ui_cfg.get("camera_order")
    if camera_order_cfg is None:
        camera_order_out = []
    elif isinstance(camera_order_cfg, list):
        camera_order_out = []
        for idx, camera_name in enumerate(camera_order_cfg):
            value = _str(
                camera_name,
                f"global.ui.camera_order[{idx}]",
                errors,
                default="",
            )
            if value:
                camera_order_out.append(value)
    else:
        errors.append(
            f"global.ui.camera_order: expected list, got {type(camera_order_cfg).__name__}"
        )
        camera_order_out = []
    ui_out["camera_order"] = camera_order_out
    ui_out["map_privacy_radius_m"] = _float(
        ui_cfg.get("map_privacy_radius_m"),
        "global.ui.map_privacy_radius_m",
        errors,
        default=1200.0,
        min_value=0.0,
    )
    # CARTO's dark map tiles need a key; without one the dark theme falls
    # back to the light OpenStreetMap tiles. It ends up in tile URLs in
    # viewers' browsers, so it's a public client key, not a secret.
    ui_out["carto_api_key"] = (
        _str(
            ui_cfg.get("carto_api_key"),
            "global.ui.carto_api_key",
            errors,
            default="",
        )
        or ""
    ).strip()
    ui_out["map_privacy_jitter_m"] = _float(
        ui_cfg.get("map_privacy_jitter_m"),
        "global.ui.map_privacy_jitter_m",
        errors,
        default=500.0,
        min_value=0.0,
    )
    linked_cfg = ui_cfg.get("linked_deployments", [])
    linked_out = []
    if linked_cfg is None:
        linked_cfg = []
    if isinstance(linked_cfg, list):
        for idx, entry in enumerate(linked_cfg):
            entry_path = f"global.ui.linked_deployments[{idx}]"
            if not isinstance(entry, dict):
                errors.append(
                    f"{entry_path}: expected mapping, got {type(entry).__name__}"
                )
                continue
            base_url = _str(entry.get("base_url"), f"{entry_path}.base_url", errors)
            if not base_url:
                continue
            normalized = {"base_url": base_url}
            if entry.get("name") is not None:
                name = _str(entry.get("name"), f"{entry_path}.name", errors)
                if name:
                    normalized["name"] = name
            if entry.get("cameras_json_url") is not None:
                cameras_json_url = _str(
                    entry.get("cameras_json_url"),
                    f"{entry_path}.cameras_json_url",
                    errors,
                )
                if cameras_json_url:
                    normalized["cameras_json_url"] = cameras_json_url
            linked_out.append(normalized)
    else:
        errors.append(
            f"global.ui.linked_deployments: expected list, got {type(linked_cfg).__name__}"
        )
        linked_out = []
    ui_out["linked_deployments"] = linked_out
    out["ui"] = ui_out

    go2rtc_cfg = _dict(cfg.get("go2rtc"), "global.go2rtc", errors)
    go2rtc_out = {}
    _warn_unknown_keys(
        "global.go2rtc",
        go2rtc_cfg,
        {
            "enabled",
            "base_url",
            "base_urls",
            "player_url_template",
            "preview_url_template",
            "player_mode",
            "preview_mode",
            "stream_name_prefix",
            "source_mode",
            "rtsp_timeout_s",
            "rtsp_transport",
            "video_mode",
            "preload_ptz_streams",
            "preload_query",
            "api_listen",
            "rtsp_listen",
            "webrtc_listen",
            "webrtc_candidates",
            "live_view_idle_timeout_s",
        },
    )
    go2rtc_out["enabled"] = _bool(
        go2rtc_cfg.get("enabled"),
        "global.go2rtc.enabled",
        errors,
        default=False,
    )
    go2rtc_out["base_url"] = _str(
        go2rtc_cfg.get("base_url"),
        "global.go2rtc.base_url",
        errors,
        default="",
    ).rstrip("/")
    base_urls_cfg = go2rtc_cfg.get("base_urls")
    base_urls_out = {}
    if base_urls_cfg is None:
        base_urls_cfg = {}
    if isinstance(base_urls_cfg, dict):
        for host, base_url in base_urls_cfg.items():
            entry_path = f"global.go2rtc.base_urls.{host}"
            if not isinstance(host, str):
                errors.append(
                    f"global.go2rtc.base_urls: expected string host keys, got {type(host).__name__}"
                )
                continue
            host_key = host.strip().lower()
            if not host_key:
                continue
            base_url_value = _str(base_url, entry_path, errors, default="")
            if base_url_value:
                base_urls_out[host_key] = base_url_value.rstrip("/")
    else:
        errors.append(
            f"global.go2rtc.base_urls: expected mapping, got {type(base_urls_cfg).__name__}"
        )
    go2rtc_out["base_urls"] = base_urls_out
    player_url_template = _str(
        go2rtc_cfg.get("player_url_template"),
        "global.go2rtc.player_url_template",
        errors,
        default="{base_url}/stream.html?src={stream}&media=video&muted=1",
    )
    if player_url_template in {
        "{base_url}/webrtc.html?src={stream}",
        "{base_url}/stream.html?src={stream}",
        "{base_url}/stream.html?src={stream}&mode={mode}&media=video&muted=1",
    }:
        player_url_template = "{base_url}/stream.html?src={stream}&media=video&muted=1"
    go2rtc_out["player_url_template"] = player_url_template
    preview_url_template = _str(
        go2rtc_cfg.get("preview_url_template"),
        "global.go2rtc.preview_url_template",
        errors,
        default="{base_url}/stream.html?src={stream}&media=video&muted=1",
    )
    if preview_url_template in {
        "{base_url}/webrtc.html?src={stream}",
        "{base_url}/stream.html?src={stream}",
        "{base_url}/stream.html?src={stream}&media=video&muted=1",
        "{base_url}/stream.html?src={stream}&mode={mode}&media=video&muted=1",
        "{base_url}/api/stream.mjpeg?src={stream}",
    }:
        preview_url_template = "{base_url}/stream.html?src={stream}&media=video&muted=1"
    go2rtc_out["preview_url_template"] = preview_url_template
    player_mode = _str(
        go2rtc_cfg.get("player_mode"),
        "global.go2rtc.player_mode",
        errors,
        default="",
    ).strip()
    go2rtc_out["player_mode"] = player_mode
    preview_mode = _str(
        go2rtc_cfg.get("preview_mode"),
        "global.go2rtc.preview_mode",
        errors,
        default=player_mode,
    ).strip()
    if not preview_mode:
        preview_mode = player_mode
    go2rtc_out["preview_mode"] = preview_mode
    go2rtc_out["stream_name_prefix"] = _str(
        go2rtc_cfg.get("stream_name_prefix"),
        "global.go2rtc.stream_name_prefix",
        errors,
        default="fenetre_",
    )
    go2rtc_out["source_mode"] = _str(
        go2rtc_cfg.get("source_mode"),
        "global.go2rtc.source_mode",
        errors,
        default="ffmpeg",
        choices={"ffmpeg", "rtsp"},
    )
    go2rtc_out["video_mode"] = _str(
        go2rtc_cfg.get("video_mode"),
        "global.go2rtc.video_mode",
        errors,
        default="copy",
        choices={"copy", "h264", "h265", "mjpeg"},
    )
    go2rtc_out["rtsp_timeout_s"] = _int(
        go2rtc_cfg.get("rtsp_timeout_s"),
        "global.go2rtc.rtsp_timeout_s",
        errors,
        default=30,
        min_value=1,
    )
    go2rtc_out["rtsp_transport"] = _str(
        go2rtc_cfg.get("rtsp_transport"),
        "global.go2rtc.rtsp_transport",
        errors,
        default="tcp",
        choices={"tcp", "udp"},
    )
    go2rtc_out["preload_ptz_streams"] = _bool(
        go2rtc_cfg.get("preload_ptz_streams"),
        "global.go2rtc.preload_ptz_streams",
        errors,
        default=True,
    )
    preload_query = _str(
        go2rtc_cfg.get("preload_query"),
        "global.go2rtc.preload_query",
        errors,
        default="video",
    ).strip()
    go2rtc_out["preload_query"] = preload_query or "video"
    go2rtc_out["api_listen"] = _str(
        go2rtc_cfg.get("api_listen"),
        "global.go2rtc.api_listen",
        errors,
        default=":1984",
    )
    go2rtc_out["rtsp_listen"] = _str(
        go2rtc_cfg.get("rtsp_listen"),
        "global.go2rtc.rtsp_listen",
        errors,
        default=":8554",
    )
    go2rtc_out["webrtc_listen"] = _str(
        go2rtc_cfg.get("webrtc_listen"),
        "global.go2rtc.webrtc_listen",
        errors,
        default=":8555",
    )
    candidates_cfg = go2rtc_cfg.get("webrtc_candidates")
    if candidates_cfg is None:
        candidates_out = []
    elif isinstance(candidates_cfg, list):
        candidates_out = []
        for idx, candidate in enumerate(candidates_cfg):
            value = _str(
                candidate,
                f"global.go2rtc.webrtc_candidates[{idx}]",
                errors,
                default="",
            )
            if value:
                candidates_out.append(value)
    else:
        errors.append(
            "global.go2rtc.webrtc_candidates: expected list, "
            f"got {type(candidates_cfg).__name__}"
        )
        candidates_out = []
    go2rtc_out["webrtc_candidates"] = candidates_out
    go2rtc_out["live_view_idle_timeout_s"] = _int(
        go2rtc_cfg.get("live_view_idle_timeout_s"),
        "global.go2rtc.live_view_idle_timeout_s",
        errors,
        default=60,
        min_value=0,
    )
    out["go2rtc"] = go2rtc_out

    mqtt_cfg = _dict(cfg.get("mqtt"), "global.mqtt", errors)
    mqtt_out = {}
    _warn_unknown_keys(
        "global.mqtt",
        mqtt_cfg,
        {
            "enabled",
            "host",
            "port",
            "username",
            "password",
            "base_topic",
            "discovery_prefix",
            "tls",
            "tls_insecure",
            "ca_certs",
        },
    )
    mqtt_out["enabled"] = _bool(
        mqtt_cfg.get("enabled"), "global.mqtt.enabled", errors, default=False
    )
    mqtt_out["host"] = _str(
        mqtt_cfg.get("host"), "global.mqtt.host", errors, default="localhost"
    )
    mqtt_out["port"] = _int(
        mqtt_cfg.get("port"),
        "global.mqtt.port",
        errors,
        default=1883,
        min_value=1,
        max_value=65535,
    )
    mqtt_out["username"] = _str(
        mqtt_cfg.get("username"),
        "global.mqtt.username",
        errors,
        default=f"fenetre_{sanitized_deployment_name}",
    )
    mqtt_out["password"] = _str(
        mqtt_cfg.get("password"), "global.mqtt.password", errors
    )
    mqtt_out["base_topic"] = _str(
        mqtt_cfg.get("base_topic"),
        "global.mqtt.base_topic",
        errors,
        default=f"fenetre/{sanitized_deployment_name}",
    )
    mqtt_out["discovery_prefix"] = _str(
        mqtt_cfg.get("discovery_prefix"),
        "global.mqtt.discovery_prefix",
        errors,
        default="homeassistant",
    )
    mqtt_out["tls"] = _bool(
        mqtt_cfg.get("tls"), "global.mqtt.tls", errors, default=False
    )
    mqtt_out["tls_insecure"] = _bool(
        mqtt_cfg.get("tls_insecure"),
        "global.mqtt.tls_insecure",
        errors,
        default=False,
    )
    if mqtt_cfg.get("ca_certs") is not None:
        mqtt_out["ca_certs"] = _str(
            mqtt_cfg.get("ca_certs"), "global.mqtt.ca_certs", errors
        )
    out["mqtt"] = mqtt_out

    profiler_cfg = _dict(cfg.get("profiler"), "global.profiler", errors)
    profiler_out = {}
    _warn_unknown_keys(
        "global.profiler",
        profiler_cfg,
        {
            "enabled",
            "sample_interval_s",
            "report_interval_s",
            "max_stack_depth",
            "max_entries",
        },
    )
    profiler_out["enabled"] = _bool(
        profiler_cfg.get("enabled"), "global.profiler.enabled", errors, default=False
    )
    profiler_out["sample_interval_s"] = _float(
        profiler_cfg.get("sample_interval_s"),
        "global.profiler.sample_interval_s",
        errors,
        default=0.25,
        min_value=0.01,
    )
    profiler_out["report_interval_s"] = _float(
        profiler_cfg.get("report_interval_s"),
        "global.profiler.report_interval_s",
        errors,
        default=60.0,
        min_value=1.0,
    )
    profiler_out["max_stack_depth"] = _int(
        profiler_cfg.get("max_stack_depth"),
        "global.profiler.max_stack_depth",
        errors,
        default=8,
        min_value=1,
    )
    profiler_out["max_entries"] = _int(
        profiler_cfg.get("max_entries"),
        "global.profiler.max_entries",
        errors,
        default=10,
        min_value=1,
    )
    out["profiler"] = profiler_out

    launch_cfg = _dict(
        cfg.get("launch_workflow") or cfg.get("rocket_launches"),
        "global.launch_workflow",
        errors,
    )
    if launch_cfg:
        launch_out = {}
        _warn_unknown_keys(
            "global.launch_workflow",
            launch_cfg,
            {
                "enabled",
                "dry_run",
                "schedule_url",
                "schedule_file",
                "schedule_events",
                "schedule_timeout_s",
                "refresh_interval_s",
                "lookahead_hours",
                "default_pre_seconds",
                "default_post_seconds",
                "state_file",
                "plans",
            },
        )
        launch_out["enabled"] = _bool(
            launch_cfg.get("enabled"),
            "global.launch_workflow.enabled",
            errors,
            default=False,
        )
        launch_out["dry_run"] = _bool(
            launch_cfg.get("dry_run"),
            "global.launch_workflow.dry_run",
            errors,
            default=True,
        )
        launch_out["schedule_url"] = _str(
            launch_cfg.get("schedule_url"),
            "global.launch_workflow.schedule_url",
            errors,
            default="",
        )
        launch_out["schedule_file"] = _str(
            launch_cfg.get("schedule_file"),
            "global.launch_workflow.schedule_file",
            errors,
            default="",
        )
        launch_out["schedule_timeout_s"] = _float(
            launch_cfg.get("schedule_timeout_s"),
            "global.launch_workflow.schedule_timeout_s",
            errors,
            default=10.0,
            min_value=0.1,
        )
        launch_out["refresh_interval_s"] = _int(
            launch_cfg.get("refresh_interval_s"),
            "global.launch_workflow.refresh_interval_s",
            errors,
            default=300,
            min_value=10,
        )
        launch_out["lookahead_hours"] = _float(
            launch_cfg.get("lookahead_hours"),
            "global.launch_workflow.lookahead_hours",
            errors,
            default=168.0,
            min_value=0.1,
        )
        launch_out["default_pre_seconds"] = _int(
            launch_cfg.get("default_pre_seconds"),
            "global.launch_workflow.default_pre_seconds",
            errors,
            default=60,
            min_value=0,
        )
        launch_out["default_post_seconds"] = _int(
            launch_cfg.get("default_post_seconds"),
            "global.launch_workflow.default_post_seconds",
            errors,
            default=600,
            min_value=0,
        )
        launch_out["state_file"] = _str(
            launch_cfg.get("state_file"),
            "global.launch_workflow.state_file",
            errors,
            default="",
        )
        if launch_cfg.get("schedule_events") is not None:
            if isinstance(launch_cfg.get("schedule_events"), list):
                launch_out["schedule_events"] = launch_cfg.get("schedule_events")
            else:
                errors.append("global.launch_workflow.schedule_events: expected list")
        if launch_cfg.get("plans") is not None:
            if isinstance(launch_cfg.get("plans"), (dict, list)):
                launch_out["plans"] = launch_cfg.get("plans")
            else:
                errors.append("global.launch_workflow.plans: expected mapping or list")
        out["launch_workflow"] = launch_out
    return out


def _validate_http(cfg: Dict, errors) -> Dict:
    allowed = {
        "enabled",
        "listen",
        "allow_cors",
        "cors_allow_origin",
        "cors_allow_origins",
        "trusted_proxies",
    }
    _warn_unknown_keys("http_server", cfg, allowed)
    out = {}
    out["enabled"] = _bool(
        cfg.get("enabled"), "http_server.enabled", errors, default=True
    )
    out["listen"] = _str(
        cfg.get("listen"), "http_server.listen", errors, default="0.0.0.0:8888"
    )
    out["allow_cors"] = _bool(
        cfg.get("allow_cors"), "http_server.allow_cors", errors, default=True
    )
    out["cors_allow_origin"] = _str(
        cfg.get("cors_allow_origin"),
        "http_server.cors_allow_origin",
        errors,
        default="https://dev.fenetre.cam",
    )
    origins = cfg.get("cors_allow_origins")
    if origins is None:
        out["cors_allow_origins"] = [out["cors_allow_origin"]]
    elif isinstance(origins, list):
        parsed_origins = []
        for idx, origin in enumerate(origins):
            parsed_origin = _str(
                origin, f"http_server.cors_allow_origins[{idx}]", errors
            )
            if parsed_origin:
                parsed_origins.append(parsed_origin)
        out["cors_allow_origins"] = parsed_origins
    else:
        errors.append(
            f"http_server.cors_allow_origins: expected list, got {type(origins).__name__}"
        )
        out["cors_allow_origins"] = []
    proxies = cfg.get("trusted_proxies")
    if proxies is None:
        out["trusted_proxies"] = []
    elif isinstance(proxies, list):
        out["trusted_proxies"] = [
            str(proxy).strip() for proxy in proxies if str(proxy or "").strip()
        ]
    else:
        errors.append(
            f"http_server.trusted_proxies: expected list, got {type(proxies).__name__}"
        )
        out["trusted_proxies"] = []
    return out


def _validate_admin(cfg: Dict, errors) -> Dict:
    allowed = {"enabled", "listen"}
    _warn_unknown_keys("admin_server", cfg, allowed)
    out = {}
    out["enabled"] = _bool(
        cfg.get("enabled"), "admin_server.enabled", errors, default=True
    )
    out["listen"] = _str(
        cfg.get("listen"),
        "admin_server.listen",
        errors,
        default="0.0.0.0:8889 [::]:8889",
    )
    return out


def _validate_timelapse(cfg: Dict, errors) -> Dict:
    allowed = {"frequent_timelapse", "daily_timelapse"}
    _warn_unknown_keys("timelapse", cfg, allowed)
    out: Dict = {}

    if "frequent_timelapse" in cfg:
        ft = _dict(
            cfg.get("frequent_timelapse"), "timelapse.frequent_timelapse", errors
        )
        ft_out = {}
        ft_out["enabled"] = _bool(
            ft.get("enabled"),
            "timelapse.frequent_timelapse.enabled",
            errors,
            default=True,
        )
        ft_out["ffmpeg_2pass"] = _bool(
            ft.get("ffmpeg_2pass"),
            "timelapse.frequent_timelapse.ffmpeg_2pass",
            errors,
            default=False,
        )
        ft_out["ffmpeg_options"] = _str(
            ft.get("ffmpeg_options"),
            "timelapse.frequent_timelapse.ffmpeg_options",
            errors,
            default=DEFAULT_FREQUENT_TIMELAPSE_FFMPEG_OPTIONS,
        )
        ft_out["output_format"] = _str(
            ft.get("output_format"),
            "timelapse.frequent_timelapse.output_format",
            errors,
            default="file",
            choices={"file", "hls"},
        )
        ft_out["file_extension"] = _str(
            ft.get("file_extension"),
            "timelapse.frequent_timelapse.file_extension",
            errors,
            default="mp4",
        )
        ft_out["hls_segment_type"] = _str(
            ft.get("hls_segment_type"),
            "timelapse.frequent_timelapse.hls_segment_type",
            errors,
            default="mpegts",
            choices={"mpegts", "fmp4"},
        )
        ft_out["hls_segment_extension"] = _str(
            ft.get("hls_segment_extension"),
            "timelapse.frequent_timelapse.hls_segment_extension",
            errors,
        )
        ft_out["framerate"] = _int(
            ft.get("framerate"),
            "timelapse.frequent_timelapse.framerate",
            errors,
            default=30,
            min_value=1,
        )
        ft_out["interval_s"] = _int(
            ft.get("interval_s"),
            "timelapse.frequent_timelapse.interval_s",
            errors,
            default=1200,
            min_value=1,
        )
        ft_out["max_width"] = _int(
            ft.get("max_width"),
            "timelapse.frequent_timelapse.max_width",
            errors,
            default=1280,
            min_value=160,
        )
        ft_out["max_height"] = _int(
            ft.get("max_height"),
            "timelapse.frequent_timelapse.max_height",
            errors,
            default=720,
            min_value=90,
        )
        out["frequent_timelapse"] = ft_out

    if "daily_timelapse" in cfg:
        dt = _dict(cfg.get("daily_timelapse"), "timelapse.daily_timelapse", errors)
        dt_out = {}
        dt_out["enabled"] = _bool(
            dt.get("enabled"), "timelapse.daily_timelapse.enabled", errors, default=True
        )
        dt_out["framerate"] = _int(
            dt.get("framerate"),
            "timelapse.daily_timelapse.framerate",
            errors,
            default=60,
            min_value=1,
        )
        dt_out["ffmpeg_options"] = _str(
            dt.get("ffmpeg_options"),
            "timelapse.daily_timelapse.ffmpeg_options",
            errors,
            default=DEFAULT_DAILY_TIMELAPSE_FFMPEG_OPTIONS,
        )
        dt_out["ffmpeg_2pass"] = _bool(
            dt.get("ffmpeg_2pass"),
            "timelapse.daily_timelapse.ffmpeg_2pass",
            errors,
            default=False,
        )
        dt_out["file_extension"] = _str(
            dt.get("file_extension"),
            "timelapse.daily_timelapse.file_extension",
            errors,
            default="mp4",
        )
        dt_out["max_width"] = _int(
            dt.get("max_width"),
            "timelapse.daily_timelapse.max_width",
            errors,
            default=1920,
            min_value=160,
        )
        dt_out["max_height"] = _int(
            dt.get("max_height"),
            "timelapse.daily_timelapse.max_height",
            errors,
            default=1080,
            min_value=90,
        )
        # Cap each daily video at roughly this many MB (0 disables) so archive
        # timelapses stay watchable over slow AREDN mesh links.
        dt_out["target_size_MB"] = _float(
            dt.get("target_size_MB"),
            "timelapse.daily_timelapse.target_size_MB",
            errors,
            default=DEFAULT_DAILY_TIMELAPSE_TARGET_SIZE_MB,
            min_value=0,
        )
        out["daily_timelapse"] = dt_out

    return out


def _validate_day_night_settings(cam_config: Dict, cam_name: str, errors: list) -> Dict:
    """Validate day_settings and night_settings for a camera."""
    out = {}

    def validate_settings_block(settings_key: str) -> Optional[Dict]:
        settings_block = _dict(
            cam_config.get(settings_key), f"cameras.{cam_name}.{settings_key}", errors
        )
        if not settings_block:
            return None

        block_out = {}
        path_prefix = f"cameras.{cam_name}.{settings_key}"

        if "trigger_exposure_composite_value" in settings_block:
            block_out["trigger_exposure_composite_value"] = _float(
                settings_block.get("trigger_exposure_composite_value"),
                f"{path_prefix}.trigger_exposure_composite_value",
                errors,
                min_value=0.0,
            )

        if "max_brightness" in settings_block:
            block_out["max_brightness"] = _int(
                settings_block.get("max_brightness"),
                f"{path_prefix}.max_brightness",
                errors,
                min_value=0,
                max_value=255,
            )

        if "urlpaths_commands" in settings_block:
            if isinstance(settings_block["urlpaths_commands"], list):
                block_out["urlpaths_commands"] = settings_block["urlpaths_commands"]
            else:
                errors.append(
                    f"{path_prefix}.urlpaths_commands: expected a list of strings"
                )

        if "controls" in settings_block:
            if isinstance(settings_block["controls"], dict):
                block_out["controls"] = settings_block["controls"]
            else:
                errors.append(f"{path_prefix}.controls: expected mapping")

        if "exposure_time" in settings_block:
            block_out["exposure_time"] = _int(
                settings_block.get("exposure_time"),
                f"{path_prefix}.exposure_time",
                errors,
                min_value=1,
            )

        if "analogue_gain" in settings_block:
            block_out["analogue_gain"] = _float(
                settings_block.get("analogue_gain"),
                f"{path_prefix}.analogue_gain",
                errors,
                min_value=0.0,
            )

        if "exposure_value" in settings_block:
            block_out["exposure_value"] = _float(
                settings_block.get("exposure_value"),
                f"{path_prefix}.exposure_value",
                errors,
            )

        if "denoise_mode" in settings_block:
            block_out["denoise_mode"] = _str(
                settings_block.get("denoise_mode"),
                f"{path_prefix}.denoise_mode",
                errors,
            )

        if "ae_enable" in settings_block:
            block_out["ae_enable"] = _bool(
                settings_block.get("ae_enable"),
                f"{path_prefix}.ae_enable",
                errors,
            )

        return block_out

    if day_settings := validate_settings_block("day_settings"):
        out["day_settings"] = day_settings
    if night_settings := validate_settings_block("night_settings"):
        out["night_settings"] = night_settings
    if astro_settings := validate_settings_block("astro_settings"):
        out["astro_settings"] = astro_settings

    return out


def _validate_image_profiles(cam_config: Dict, cam_name: str, errors: list) -> Dict:
    image_profiles = cam_config.get("image_profiles") or cam_config.get(
        "image_settings_profiles"
    )
    if image_profiles is None:
        return {}
    image_profiles = _dict(image_profiles, f"cameras.{cam_name}.image_profiles", errors)
    if not image_profiles:
        return {"image_profiles": {}}

    _warn_unknown_keys(
        f"cameras.{cam_name}.image_profiles",
        image_profiles,
        {
            "enabled",
            "vendor",
            "host",
            "port",
            "http_port",
            "channel",
            "username",
            "password",
            "timeout_s",
            "mode_profiles",
            "mode_map",
            "profiles",
        },
    )
    out = {
        "enabled": _bool(
            image_profiles.get("enabled"),
            f"cameras.{cam_name}.image_profiles.enabled",
            errors,
            default=False,
        ),
        "vendor": _str(
            image_profiles.get("vendor"),
            f"cameras.{cam_name}.image_profiles.vendor",
            errors,
            default="generic",
        ),
    }
    for key in ("host", "username", "password"):
        if image_profiles.get(key) is not None:
            out[key] = _str(
                image_profiles.get(key),
                f"cameras.{cam_name}.image_profiles.{key}",
                errors,
            )
    for key in ("port", "http_port", "channel"):
        if image_profiles.get(key) is not None:
            out[key] = _int(
                image_profiles.get(key),
                f"cameras.{cam_name}.image_profiles.{key}",
                errors,
                min_value=0 if key == "channel" else 1,
            )
    if image_profiles.get("timeout_s") is not None:
        out["timeout_s"] = _float(
            image_profiles.get("timeout_s"),
            f"cameras.{cam_name}.image_profiles.timeout_s",
            errors,
            min_value=0.1,
        )
    mode_map = image_profiles.get("mode_profiles") or image_profiles.get("mode_map")
    if mode_map is not None:
        if isinstance(mode_map, dict):
            out["mode_profiles"] = mode_map
        else:
            errors.append(
                f"cameras.{cam_name}.image_profiles.mode_profiles: expected mapping"
            )
    profiles = image_profiles.get("profiles")
    if profiles is not None:
        if isinstance(profiles, dict):
            out["profiles"] = profiles
        else:
            errors.append(
                f"cameras.{cam_name}.image_profiles.profiles: expected mapping"
            )
    else:
        out["profiles"] = {}
    return {"image_profiles": out}


def _validate_cameras(cfg: Dict, errors) -> Dict:
    if cfg is None:
        return {}
    if not isinstance(cfg, dict):
        errors.append("cameras: expected mapping of camera_name -> camera_config")
        return {}

    out: Dict = {}
    for name, cam in cfg.items():
        if not isinstance(cam, dict):
            errors.append(f"cameras.{name}: expected mapping, got {type(cam).__name__}")
            continue

        cam_out = {}
        # Capture method: require at least one of url, local_command, gopro_model or capture_method==picamera2
        url = cam.get("url")
        local_cmd = cam.get("local_command")
        gopro_ip = cam.get("gopro_ip")
        gopro_model = cam.get("gopro_model")
        capture_method = cam.get("capture_method")
        has_picamera2 = (
            isinstance(capture_method, str) and capture_method == "picamera2"
        )
        is_gopro = gopro_model is not None
        if not (url or local_cmd or is_gopro or has_picamera2):
            errors.append(
                f"cameras.{name}: one of 'url', 'local_command', 'gopro_model' or capture_method='picamera2' is required"
            )

        if url is not None:
            cam_out["url"] = _str(url, f"cameras.{name}.url", errors)
        if local_cmd is not None:
            cam_out["local_command"] = _str(
                local_cmd, f"cameras.{name}.local_command", errors
            )
        if gopro_ip is not None:
            cam_out["gopro_ip"] = _str(gopro_ip, f"cameras.{name}.gopro_ip", errors)
        if gopro_model is not None:
            validated_model = _str(
                gopro_model,
                f"cameras.{name}.gopro_model",
                errors,
                choices={"hero6", "hero9", "hero11", "open_gopro"},
            )
            if validated_model == "open_gopro":
                # normalize legacy value
                validated_model = "hero11"
            cam_out["gopro_model"] = validated_model
            if gopro_ip is None:
                errors.append(
                    f"cameras.{name}: gopro_model is set but 'gopro_ip' is missing."
                )
        elif gopro_ip is not None:
            errors.append(
                f"cameras.{name}: gopro_ip is set but gopro_model is missing. Specify one of hero6, hero9, or hero11."
            )
        if capture_method is not None:
            cam_out["capture_method"] = _str(
                capture_method, f"cameras.{name}.capture_method", errors
            )
        if cam.get("verify_ssl") is not None:
            # As a bool, so snapshot and Reolink launch requests read it alike.
            cam_out["verify_ssl"] = camera_tls_verify(cam)
            value = cam["verify_ssl"]
            if (
                not isinstance(value, bool)
                and str(value).strip().lower() not in _BOOL_WORDS
            ):
                # A typo must not leave certificate checks off without a word.
                logger.warning(
                    "cameras.%s.verify_ssl: %r is not true or false; "
                    "certificate checks stay off",
                    name,
                    value,
                )
        if cam.get("http_auth") is not None:
            http_auth = _dict(cam.get("http_auth"), f"cameras.{name}.http_auth", errors)
            http_auth_out = {}
            if http_auth:
                http_auth_out["type"] = _str(
                    http_auth.get("type"),
                    f"cameras.{name}.http_auth.type",
                    errors,
                    default="basic",
                    choices={"basic", "digest"},
                )
                http_auth_out["username"] = _str(
                    http_auth.get("username"),
                    f"cameras.{name}.http_auth.username",
                    errors,
                )
                if http_auth_out["username"] is None:
                    errors.append(f"cameras.{name}.http_auth.username: required")
                http_auth_out["password"] = _str(
                    http_auth.get("password"),
                    f"cameras.{name}.http_auth.password",
                    errors,
                )
                if http_auth_out["password"] is None:
                    errors.append(f"cameras.{name}.http_auth.password: required")
                cam_out["http_auth"] = http_auth_out

        if cam.get("description") is not None:
            cam_out["description"] = _str(
                cam.get("description"), f"cameras.{name}.description", errors
            )
        if cam.get("display_name") is not None:
            cam_out["display_name"] = _str(
                cam.get("display_name"), f"cameras.{name}.display_name", errors
            )
        for template_key in (
            "template_vendor",
            "snapshot_template",
            "rtsp_template",
        ):
            if cam.get(template_key) is not None:
                cam_out[template_key] = _str(
                    cam.get(template_key), f"cameras.{name}.{template_key}", errors
                )
        if cam.get("disabled") is not None:
            cam_out["disabled"] = _bool(
                cam.get("disabled"), f"cameras.{name}.disabled", errors
            )
        if cam.get("maintenance") is not None:
            cam_out["maintenance"] = _bool(
                cam.get("maintenance"), f"cameras.{name}.maintenance", errors
            )
        if cam.get("maintenance_note") is not None:
            cam_out["maintenance_note"] = _str(
                cam.get("maintenance_note"), f"cameras.{name}.maintenance_note", errors
            )

        cam_out["timeout_s"] = _int(
            cam.get("timeout_s"),
            f"cameras.{name}.timeout_s",
            errors,
            default=60,
            min_value=1,
        )
        cam_out["capture_failure_interval_s"] = _int(
            cam.get("capture_failure_interval_s"),
            f"cameras.{name}.capture_failure_interval_s",
            errors,
            default=60,
            min_value=1,
        )
        cam_out["cache_bust"] = _bool(
            cam.get("cache_bust"), f"cameras.{name}.cache_bust", errors, default=False
        )
        cam_out["mozjpeg_optimize"] = _bool(
            cam.get("mozjpeg_optimize"),
            f"cameras.{name}.mozjpeg_optimize",
            errors,
            default=False,
        )
        cam_out["gather_metrics"] = _bool(
            cam.get("gather_metrics"),
            f"cameras.{name}.gather_metrics",
            errors,
            default=True,
        )
        cam_out["go2rtc_enabled"] = _bool(
            cam.get("go2rtc_enabled"),
            f"cameras.{name}.go2rtc_enabled",
            errors,
            default=True,
        )
        if cam.get("go2rtc_source_mode") is not None:
            cam_out["go2rtc_source_mode"] = _str(
                cam.get("go2rtc_source_mode"),
                f"cameras.{name}.go2rtc_source_mode",
                errors,
                choices={"ffmpeg", "rtsp"},
            )
        if cam.get("go2rtc_rtsp_timeout_s") is not None:
            cam_out["go2rtc_rtsp_timeout_s"] = _int(
                cam.get("go2rtc_rtsp_timeout_s"),
                f"cameras.{name}.go2rtc_rtsp_timeout_s",
                errors,
                min_value=1,
            )
        if cam.get("go2rtc_rtsp_transport") is not None:
            cam_out["go2rtc_rtsp_transport"] = _str(
                cam.get("go2rtc_rtsp_transport"),
                f"cameras.{name}.go2rtc_rtsp_transport",
                errors,
                choices={"tcp", "udp"},
            )
        if cam.get("go2rtc_video_mode") is not None:
            cam_out["go2rtc_video_mode"] = _str(
                cam.get("go2rtc_video_mode"),
                f"cameras.{name}.go2rtc_video_mode",
                errors,
                choices={"copy", "h264", "h265", "mjpeg"},
            )
        if cam.get("go2rtc_preload") is not None:
            cam_out["go2rtc_preload"] = _bool(
                cam.get("go2rtc_preload"),
                f"cameras.{name}.go2rtc_preload",
                errors,
                default=False,
            )
        if cam.get("unavailable_command") is not None:
            cam_out["unavailable_command"] = _str(
                cam.get("unavailable_command"),
                f"cameras.{name}.unavailable_command",
                errors,
            )
            cam_out["unavailable_command_timeout_s"] = _int(
                cam.get("unavailable_command_timeout_s"),
                f"cameras.{name}.unavailable_command_timeout_s",
                errors,
                default=30,
                min_value=1,
            )
        elif cam.get("unavailable_command_timeout_s") is not None:
            errors.append(
                f"cameras.{name}.unavailable_command_timeout_s: unavailable_command is required"
            )

        # SSIM controls
        cam_out["ssim_setpoint"] = _float(
            cam.get("ssim_setpoint"),
            f"cameras.{name}.ssim_setpoint",
            errors,
            default=0.85,
            min_value=0.0,
            max_value=1.0,
        )
        if cam.get("ssim_area") is not None:
            s = _str(cam.get("ssim_area"), f"cameras.{name}.ssim_area", errors)
            cam_out["ssim_area"] = s
        if cam.get("sky_area") is not None:
            s = _str(cam.get("sky_area"), f"cameras.{name}.sky_area", errors)
            cam_out["sky_area"] = s

        if cam.get("timelapse_enabled") is not None:
            cam_out["timelapse_enabled"] = _bool(
                cam.get("timelapse_enabled"),
                f"cameras.{name}.timelapse_enabled",
                errors,
            )
        if cam.get("generate_timelapse") is not None:
            legacy_timelapse_enabled = _bool(
                cam.get("generate_timelapse"),
                f"cameras.{name}.generate_timelapse",
                errors,
            )
            if cam_out.get("timelapse_enabled") is None:
                cam_out["timelapse_enabled"] = legacy_timelapse_enabled
            cam_out["generate_timelapse"] = legacy_timelapse_enabled
        if cam.get("timelapse") is not None:
            timelapse_cfg = _dict(
                cam.get("timelapse"), f"cameras.{name}.timelapse", errors
            )
            timelapse_out = {}
            if "enabled" in timelapse_cfg:
                timelapse_out["enabled"] = _bool(
                    timelapse_cfg.get("enabled"),
                    f"cameras.{name}.timelapse.enabled",
                    errors,
                )
            cam_out["timelapse"] = timelapse_out

        # Geo / sunrise-sunset (lat/lon only; hard break)
        if cam.get("latitude") is not None:
            errors.append(
                f"cameras.{name}.latitude: unsupported key; use 'lat' instead"
            )
        if cam.get("longitude") is not None:
            errors.append(
                f"cameras.{name}.longitude: unsupported key; use 'lon' instead"
            )
        if cam.get("lat") is not None:
            cam_out["lat"] = _float(
                cam.get("lat"),
                f"cameras.{name}.lat",
                errors,
                min_value=-90,
                max_value=90,
            )
        if cam.get("lon") is not None:
            cam_out["lon"] = _float(
                cam.get("lon"),
                f"cameras.{name}.lon",
                errors,
                min_value=-180,
                max_value=180,
            )
        if cam.get("map_privacy_radius_m") is not None:
            cam_out["map_privacy_radius_m"] = _float(
                cam.get("map_privacy_radius_m"),
                f"cameras.{name}.map_privacy_radius_m",
                errors,
                min_value=0.0,
            )
        if cam.get("map_privacy_jitter_m") is not None:
            cam_out["map_privacy_jitter_m"] = _float(
                cam.get("map_privacy_jitter_m"),
                f"cameras.{name}.map_privacy_jitter_m",
                errors,
                min_value=0.0,
            )
        ss_cfg = _dict(
            cam.get("sunrise_sunset"), f"cameras.{name}.sunrise_sunset", errors
        )
        if ss_cfg:
            ss_out = {}
            ss_out["enabled"] = _bool(
                ss_cfg.get("enabled"),
                f"cameras.{name}.sunrise_sunset.enabled",
                errors,
                default=False,
            )
            ss_out["interval_s"] = _int(
                ss_cfg.get("interval_s"),
                f"cameras.{name}.sunrise_sunset.interval_s",
                errors,
                default=10,
                min_value=1,
            )
            ss_out["sunrise_offset_start_minutes"] = _int(
                ss_cfg.get("sunrise_offset_start_minutes"),
                f"cameras.{name}.sunrise_sunset.sunrise_offset_start_minutes",
                errors,
                default=60,
            )
            ss_out["sunrise_offset_end_minutes"] = _int(
                ss_cfg.get("sunrise_offset_end_minutes"),
                f"cameras.{name}.sunrise_sunset.sunrise_offset_end_minutes",
                errors,
                default=30,
            )
            ss_out["sunset_offset_start_minutes"] = _int(
                ss_cfg.get("sunset_offset_start_minutes"),
                f"cameras.{name}.sunrise_sunset.sunset_offset_start_minutes",
                errors,
                default=30,
            )
            ss_out["sunset_offset_end_minutes"] = _int(
                ss_cfg.get("sunset_offset_end_minutes"),
                f"cameras.{name}.sunrise_sunset.sunset_offset_end_minutes",
                errors,
                default=60,
            )
            cam_out["sunrise_sunset"] = ss_out

        # Day/Night settings
        cam_out.update(_validate_day_night_settings(cam, name, errors))
        cam_out.update(_validate_image_profiles(cam, name, errors))

        # Optional postprocessing list (pass-through, validated elsewhere)
        if cam.get("postprocessing") is not None:
            if isinstance(cam.get("postprocessing"), list):
                cam_out["postprocessing"] = cam.get("postprocessing")
            else:
                errors.append(f"cameras.{name}.postprocessing: expected list")
        else:
            cam_out["postprocessing"] = []
        if not any(
            isinstance(step, dict) and step.get("type") == "sun_path"
            for step in cam_out.get("postprocessing", [])
        ):
            cam_out.setdefault("postprocessing", []).append(
                dict(DEFAULT_SUN_PATH_POSTPROCESSING)
            )

        # Copy any known keys used elsewhere without deep validation to preserve behavior
        for k in (
            "public",
            "visibility",
            "hidden",
            "ptz",
            "work_dir_max_size_GB",
            "rtsp_url",
            "ptz_rtsp_url",
            "snap_interval_s",
            "activity_interval_s",
            "tuning_file",
            "exposure_time",
            "analogue_gain",
            "exposure_value",
            "denoise_mode",
            "ae_enable",
            "controls",
            "exposure_control",
            "main_size",
            "buffer_count",
            "startup_warmup_s",
            "control_warmup_s",
            "gopro_ble_identifier",
            "bluetooth_adapter",
            "gopro_utility_poll_interval_s",
            "bluetooth_retry_delay_s",
            "gopro_usb",
            "name",
            "iface",
            "recording",
        ):
            if k in cam:
                cam_out[k] = cam[k]

        out[name] = cam_out

    return out


def _extract_sections(config: Dict) -> Tuple[Dict, Dict, Dict, Dict, Dict]:
    http_cfg = config.get("http_server", {}) or {}
    cameras_cfg = config.get("cameras", {}) or {}
    global_cfg = config.get("global", {}) or {}
    admin_cfg = config.get("admin_server", {}) or {}
    timelapse_cfg = config.get("timelapse", {}) or {}
    return http_cfg, cameras_cfg, global_cfg, admin_cfg, timelapse_cfg


def config_load(config_file_path: str) -> Tuple[Dict, Dict, Dict, Dict, Dict]:
    try:
        raw = load_config_yaml(config_file_path)
    except FileNotFoundError:
        logger.error(f"Configuration file {config_file_path} not found.")
        # Return 5 empty sections to maintain unpacking compatibility
        raise
    except yaml.YAMLError as e:
        logger.error(f"Error parsing YAML configuration file {config_file_path}: {e}")
        raise

    http_cfg, cameras_cfg, global_cfg, admin_cfg, timelapse_cfg = _extract_sections(raw)

    errors = []

    http_out = _validate_http(http_cfg, errors)
    cameras_out = _validate_cameras(cameras_cfg, errors)
    global_out = _validate_global(global_cfg, errors)
    admin_out = _validate_admin(admin_cfg, errors)
    timelapse_out = _validate_timelapse(timelapse_cfg, errors)

    _log_config_diff("global", global_cfg, global_out)
    _log_config_diff("http_server", http_cfg, http_out)
    _log_config_diff("admin_server", admin_cfg, admin_out)
    _log_config_diff("cameras", cameras_cfg, cameras_out)
    _log_config_diff("timelapse", timelapse_cfg, timelapse_out)

    if errors:
        # Be strict: better fail fast with actionable messages
        msg = "Invalid configuration:\n" + "\n".join(f" - {e}" for e in errors)
        logger.error(msg)
        raise ConfigError(msg)

    return http_out, cameras_out, global_out, admin_out, timelapse_out
