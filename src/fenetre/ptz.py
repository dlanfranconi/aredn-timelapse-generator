import time
from contextlib import contextmanager
from dataclasses import dataclass
from threading import RLock, Thread
from typing import Any, Callable, Dict, List, Optional

import requests

from fenetre.http_auth import camera_tls_verify

ONVIF_TIMEOUT_S = 10


class PTZError(RuntimeError):
    pass


class PTZBackendUnavailable(PTZError):
    pass


class PTZLocked(PTZError):
    pass


@dataclass
class PTZSession:
    owner: str
    expires_at: float


_sessions: Dict[str, PTZSession] = {}
_locks: Dict[str, Dict[str, Any]] = {}
_tour_states: Dict[str, Dict[str, Any]] = {}
_endpoint_locks: Dict[str, RLock] = {}
_endpoint_locks_guard = RLock()
_profile_token_cache: Dict[str, str] = {}
_endpoint_failure_backoffs: Dict[str, float] = {}


def _now() -> float:
    return time.time()


def _numeric_text(value: Any) -> bool:
    return str(value or "").strip().isdigit()


def _preset_display_name(preset: Dict[str, Any], preset_id: str, token: str) -> str:
    raw_name = preset.get("name")
    if raw_name is None:
        raw_name = preset.get("Name")
    if raw_name is None or str(raw_name).strip() == "":
        if _numeric_text(preset_id) and (not token or _numeric_text(token)):
            return ""
        return preset_id
    name = str(raw_name).strip()
    if (
        _numeric_text(name)
        and _numeric_text(preset_id)
        and _numeric_text(token)
        and name in {preset_id, token}
    ):
        return ""
    return name


def normalize_presets(
    ptz_config: Dict[str, Any], include_disabled: bool = False
) -> List[Dict[str, Any]]:
    presets = []
    raw_presets = ptz_config.get("presets") or []
    if isinstance(raw_presets, dict):
        raw_presets = [
            {"id": preset_id, **preset}
            for preset_id, preset in raw_presets.items()
            if isinstance(preset, dict)
        ]
    for index, preset in enumerate(raw_presets):
        if not isinstance(preset, dict):
            continue
        preset_id = str(preset.get("id") or preset.get("name") or index).strip()
        token = str(preset.get("token") or preset_id).strip()
        name = _preset_display_name(preset, preset_id, token)
        if not preset_id or not name or not token:
            continue
        enabled = _bool_config(preset.get("enabled"), True)
        if not enabled and not include_disabled:
            continue
        normalized_preset: Dict[str, Any] = {
            "id": preset_id,
            "name": name,
            "token": token,
        }
        if "enabled" in preset or include_disabled:
            normalized_preset["enabled"] = enabled
        presets.append(normalized_preset)
    return presets


def public_ptz_metadata(ptz_config: Dict[str, Any]) -> Dict[str, Any]:
    presets = [
        {"id": preset["id"], "name": preset["name"]}
        for preset in normalize_presets(ptz_config)
    ]
    tour = _tour_config(ptz_config)
    return {
        "enabled": bool(ptz_config.get("enabled", False)),
        "public": bool(ptz_config.get("public", False)),
        "allow_presets": bool(ptz_config.get("allow_presets", True)),
        "allow_manual_control": bool(ptz_config.get("allow_manual_control", False)),
        "access_level": ptz_config.get("access_level", "presets"),
        "capabilities": _ptz_capabilities(ptz_config),
        "move_mode": _effective_move_mode(ptz_config),
        "stop_disabled": _stop_disabled(ptz_config),
        "tour": {
            "enabled": _bool_config(tour.get("enabled"), False),
            "auto_resume_s": _tour_auto_resume_s(tour),
        },
        "presets": presets,
    }


def _tour_auto_resume_s(tour_config: Dict[str, Any]) -> int:
    value = tour_config.get("auto_resume_s")
    if value is None or value == "":
        value = 1800
    return max(0, int(value))


def ptz_configured(ptz_config: Dict[str, Any]) -> bool:
    return bool(
        ptz_config.get("enabled")
        and (ptz_config.get("host") or ptz_config.get("ip"))
        and ptz_config.get("username")
        and ptz_config.get("password")
    )


def current_session(camera_name: str) -> Dict[str, Any] | None:
    session = _sessions.get(camera_name)
    if not session:
        return None
    if session.expires_at <= _now():
        _sessions.pop(camera_name, None)
        return None
    return {
        "owner": session.owner,
        "expires_at": int(session.expires_at),
        "seconds_remaining": max(0, int(session.expires_at - _now())),
    }


def set_lock(camera_name: str, locked: bool, reason: str = "") -> Dict[str, Any]:
    if locked:
        _locks[camera_name] = {"locked": True, "reason": reason or ""}
    else:
        _locks.pop(camera_name, None)
    return lock_status(camera_name)


def lock_status(camera_name: str) -> Dict[str, Any]:
    return _locks.get(camera_name, {"locked": False, "reason": ""})


# When someone (a viewer, an admin, the launch workflow) last took control of
# each camera. Sun tracking waits a while after this before moving it again.
_last_manual_control: Dict[str, float] = {}


def seconds_since_manual_control(camera_name: str) -> Optional[float]:
    last = _last_manual_control.get(camera_name)
    return None if last is None else max(0.0, _now() - last)


def acquire_session(
    camera_name: str, owner: str, duration_s: int = 60
) -> Dict[str, Any]:
    status = lock_status(camera_name)
    if status.get("locked"):
        raise PTZLocked(status.get("reason") or "PTZ controls are locked.")
    session = current_session(camera_name)
    if session and session["owner"] != owner:
        raise PTZLocked(
            f"PTZ control is reserved for {session['seconds_remaining']} more seconds."
        )
    expires_at = _now() + max(1, int(duration_s or 60))
    _sessions[camera_name] = PTZSession(owner=owner, expires_at=expires_at)
    if not str(owner or "").startswith("sun-tracking"):
        _last_manual_control[camera_name] = _now()
    return current_session(camera_name)


def ptz_status(camera_name: str) -> Dict[str, Any]:
    return {
        "camera": camera_name,
        "lock": lock_status(camera_name),
        "session": current_session(camera_name),
        "tour": tour_status(camera_name),
    }


def tour_status(camera_name: str) -> Dict[str, Any]:
    status = _tour_states.get(camera_name)
    if not status:
        return {"state": "unknown", "auto_resume_at": None, "seconds_until_resume": 0}
    auto_resume_at = status.get("auto_resume_at")
    seconds_until_resume = 0
    if auto_resume_at:
        seconds_until_resume = max(0, int(float(auto_resume_at) - _now()))
    return {
        "state": status.get("state") or "unknown",
        "updated_at": int(status.get("updated_at") or 0),
        "updated_by": status.get("updated_by") or "",
        "auto_resume_at": int(auto_resume_at) if auto_resume_at else None,
        "seconds_until_resume": seconds_until_resume,
    }


def mark_tour_state(
    camera_name: str, state: str, owner: str = "", auto_resume_s: int = 0
) -> Dict[str, Any]:
    normalized_state = str(state or "").strip().lower()
    if normalized_state not in {"paused", "running", "stopped", "unknown"}:
        normalized_state = "unknown"
    now = _now()
    auto_resume_at = now + max(0, int(auto_resume_s or 0)) if auto_resume_s else None
    _tour_states[camera_name] = {
        "state": normalized_state,
        "updated_at": now,
        "updated_by": str(owner or ""),
        "auto_resume_at": auto_resume_at,
    }
    return tour_status(camera_name)


def _endpoint_lock_key(ptz_config: Dict[str, Any]) -> str:
    host = str(ptz_config.get("host") or ptz_config.get("ip") or "").strip().lower()
    port = int(ptz_config.get("port") or 80)
    return f"{host}:{port}"


def _profile_token_cache_key(ptz_config: Dict[str, Any]) -> str:
    username = str(ptz_config.get("username") or "").strip().lower()
    return f"{_endpoint_lock_key(ptz_config)}:{username}"


def _operation_cooldown_s(ptz_config: Dict[str, Any]) -> float:
    configured = ptz_config.get("failure_cooldown_s")
    if configured is None or configured == "":
        configured = 60
    return max(0, float(configured))


def _bool_config(value: Any, default: bool = False) -> bool:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _effective_move_mode(ptz_config: Dict[str, Any]) -> str:
    configured = str(ptz_config.get("move_mode") or "").strip().lower()
    if configured in {"relative", "continuous"}:
        return configured
    return "continuous"


def _relative_move_scale(ptz_config: Dict[str, Any]) -> float:
    configured = ptz_config.get("relative_move_scale")
    if configured is None or configured == "":
        configured = 0.1
    return max(0.001, min(0.25, float(configured)))


def _stop_disabled(ptz_config: Dict[str, Any]) -> bool:
    if "disable_stop" in ptz_config:
        return _bool_config(ptz_config.get("disable_stop"), False)
    if "skip_stop" in ptz_config:
        return _bool_config(ptz_config.get("skip_stop"), False)
    return False


def _ptz_capabilities(ptz_config: Dict[str, Any]) -> Dict[str, bool]:
    capabilities = ptz_config.get("capabilities") or {}
    if not isinstance(capabilities, dict):
        capabilities = {}
    zoom_only = _bool_config(ptz_config.get("zoom_only"), False)

    def capability(name: str, default: bool) -> bool:
        if name in capabilities:
            return _bool_config(capabilities.get(name), default)
        legacy_key = f"supports_{name}"
        if legacy_key in ptz_config:
            return _bool_config(ptz_config.get(legacy_key), default)
        return default

    return {
        "pan": capability("pan", not zoom_only),
        "tilt": capability("tilt", not zoom_only),
        "zoom": capability("zoom", True),
        "focus": capability("focus", False),
    }


def _tour_config(ptz_config: Dict[str, Any]) -> Dict[str, Any]:
    tour = ptz_config.get("tour") or {}
    if not isinstance(tour, dict):
        tour = {}
    if "enabled" not in tour and "tour_enabled" in ptz_config:
        tour = {**tour, "enabled": ptz_config.get("tour_enabled")}
    return tour


def _raise_if_endpoint_in_backoff(ptz_config: Dict[str, Any]):
    key = _endpoint_lock_key(ptz_config)
    expires_at = _endpoint_failure_backoffs.get(key)
    if not expires_at:
        return
    remaining = int(expires_at - _now())
    if remaining <= 0:
        _endpoint_failure_backoffs.pop(key, None)
        return
    raise PTZError(
        f"ONVIF PTZ for {key} is cooling down for {remaining}s after a failed "
        "PTZ operation. This prevents repeated attempts against a failing endpoint."
    )


def _mark_endpoint_failure(ptz_config: Dict[str, Any]):
    cooldown = _operation_cooldown_s(ptz_config)
    if cooldown <= 0:
        return
    _endpoint_failure_backoffs[_endpoint_lock_key(ptz_config)] = _now() + cooldown


def _clear_endpoint_failure(ptz_config: Dict[str, Any]):
    _endpoint_failure_backoffs.pop(_endpoint_lock_key(ptz_config), None)


@contextmanager
def _endpoint_lock(ptz_config: Dict[str, Any]):
    key = _endpoint_lock_key(ptz_config)
    with _endpoint_locks_guard:
        lock = _endpoint_locks.setdefault(key, RLock())
    with lock:
        yield


def _retryable_onvif_setup_error(exc: Exception) -> bool:
    text = str(exc).lower()
    return any(
        phrase in text
        for phrase in (
            "connection refused",
            "failed to establish a new connection",
            "timed out",
            "connection aborted",
            "connection reset",
            "remote end closed",
        )
    )


def _retry_onvif_setup(call):
    last_exc = None
    for attempt in range(3):
        try:
            return call()
        except Exception as exc:
            last_exc = exc
            if attempt >= 2 or not _retryable_onvif_setup_error(exc):
                raise
            time.sleep(0.25 * (attempt + 1))
    raise last_exc  # type: ignore[misc]


def _call_ptz_operation(ptz_config: Dict[str, Any], description: str, call):
    _raise_if_endpoint_in_backoff(ptz_config)
    try:
        result = call()
    except Exception as exc:
        _mark_endpoint_failure(ptz_config)
        raise PTZError(
            f"ONVIF PTZ {description} failed for {_endpoint_lock_key(ptz_config)}. "
            f"The command was not retried automatically. Original error: {exc}"
        ) from exc
    _clear_endpoint_failure(ptz_config)
    return result


def _ptz_status(ptz_config: Dict[str, Any], ptz_service, profile_token: str):
    request = ptz_service.create_type("GetStatus")
    request.ProfileToken = profile_token
    return _call_ptz_operation(
        ptz_config, "get status", lambda: ptz_service.GetStatus(request)
    )


def _move_status_idle(status: Any) -> Optional[bool]:
    """True/False if the camera reports MoveStatus, None if it doesn't.

    ONVIF's GetStatus.MoveStatus has separate PanTilt/Zoom fields, each one
    of IDLE/MOVING/UNKNOWN. Not every camera populates this (some just omit
    the field), so a missing MoveStatus -- rather than an IDLE/MOVING value
    -- is the signal that this camera can't be used for move-completion
    detection at all.
    """
    move_status = getattr(status, "MoveStatus", None)
    if move_status is None and isinstance(status, dict):
        move_status = status.get("MoveStatus")
    if move_status is None:
        return None

    def _field(name: str) -> Any:
        if isinstance(move_status, dict):
            return move_status.get(name)
        return getattr(move_status, name, None)

    pan_tilt = _field("PanTilt")
    zoom = _field("Zoom")
    if pan_tilt is None and zoom is None:
        return None
    return all(
        value is None or str(value).strip().upper() == "IDLE"
        for value in (pan_tilt, zoom)
    )


def wait_for_ptz_idle(
    ptz_config: Dict[str, Any],
    ptz_service,
    profile_token: str,
    timeout_s: float,
    poll_interval_s: float = 0.3,
    initial_delay_s: float = 0.3,
) -> Optional[bool]:
    """Poll ONVIF GetStatus until MoveStatus reports the camera idle.

    Returns True once confirmed idle, False if it's still reported moving
    once timeout_s elapses, or None if this camera/profile doesn't expose
    MoveStatus at all (or GetStatus itself fails) -- callers should fall
    back to a fixed delay in that case, same as before this existed.

    initial_delay_s gives the camera a moment to actually start moving
    before the first poll: GetStatus called immediately after issuing the
    move command can still report the pre-move IDLE state (the camera
    hasn't processed the command yet), which would make this return True
    right away as if the move had already finished.
    """
    deadline = _now() + max(0.0, timeout_s)
    if initial_delay_s > 0:
        time.sleep(initial_delay_s)
    while True:
        try:
            status = _ptz_status(ptz_config, ptz_service, profile_token)
            idle = _move_status_idle(status)
        except Exception:
            return None
        if idle is None or idle:
            return idle
        if _now() >= deadline:
            return False
        time.sleep(poll_interval_s)


def _onvif_camera(ptz_config: Dict[str, Any]):
    try:
        from onvif import ONVIFCamera
        from zeep import Transport
    except ImportError as exc:
        raise PTZBackendUnavailable(
            "ONVIF PTZ backend is not installed. Install the ptz optional dependency."
        ) from exc

    host = ptz_config.get("host") or ptz_config.get("ip")
    port = int(ptz_config.get("port") or 80)
    try:
        return _retry_onvif_setup(
            lambda: ONVIFCamera(
                host,
                port,
                ptz_config.get("username"),
                ptz_config.get("password"),
                # Without these a stalled camera would hold its lock forever.
                transport=Transport(
                    timeout=ONVIF_TIMEOUT_S, operation_timeout=ONVIF_TIMEOUT_S
                ),
            )
        )
    except Exception as exc:
        raise PTZError(
            f"Could not connect to ONVIF service at {host}:{port}. "
            "Check that ONVIF is enabled on the camera, that the ONVIF host/port "
            "is reachable from the Fenetre container, and that the ONVIF username "
            f"and password are correct. Original error: {exc}"
        ) from exc


def _onvif_services_and_profile_token(ptz_config: Dict[str, Any]):
    host = ptz_config.get("host") or ptz_config.get("ip")
    port = int(ptz_config.get("port") or 80)
    camera = _onvif_camera(ptz_config)
    try:
        media_service = camera.create_media_service()
        ptz_service = camera.create_ptz_service()
    except Exception as exc:
        raise PTZError(
            f"Could not create ONVIF media/PTZ services at {host}:{port}. "
            "The configured port may not be the ONVIF service port, or this "
            f"camera/account may not expose ONVIF PTZ. Original error: {exc}"
        ) from exc

    profile_token = ptz_config.get("profile_token")
    cache_key = _profile_token_cache_key(ptz_config)
    if not profile_token:
        profile_token = _profile_token_cache.get(cache_key)
    if not profile_token:
        try:
            profiles = _retry_onvif_setup(media_service.GetProfiles)
        except Exception as exc:
            raise PTZError(
                f"Could not read ONVIF media profiles from {host}:{port}. "
                "Check the ONVIF port, credentials, and camera ONVIF settings. "
                "If this camera works in another NVR, configure the ONVIF "
                "profile token explicitly to skip media-profile discovery. "
                f"Original error: {exc}"
            ) from exc
        if not profiles:
            raise PTZError("No ONVIF media profiles were returned.")
        profile_token = profiles[0].token
        if profile_token:
            _profile_token_cache[cache_key] = str(profile_token)
    return ptz_service, profile_token


def _profile_video_source_token(profile: Any) -> Optional[str]:
    video_config = getattr(profile, "VideoSourceConfiguration", None)
    if isinstance(video_config, dict):
        return (
            video_config.get("SourceToken")
            or video_config.get("source_token")
            or video_config.get("token")
        )
    return (
        getattr(video_config, "SourceToken", None)
        or getattr(video_config, "source_token", None)
        or getattr(video_config, "token", None)
    )


def _onvif_imaging_service_and_source_token(ptz_config: Dict[str, Any]):
    host = ptz_config.get("host") or ptz_config.get("ip")
    port = int(ptz_config.get("port") or 80)
    camera = _onvif_camera(ptz_config)
    try:
        media_service = camera.create_media_service()
        imaging_service = camera.create_imaging_service()
    except Exception as exc:
        raise PTZError(
            f"Could not create ONVIF media/imaging services at {host}:{port}. "
            "This camera/account may not expose ONVIF focus controls. "
            f"Original error: {exc}"
        ) from exc

    source_token = (
        ptz_config.get("video_source_token")
        or ptz_config.get("source_token")
        or ptz_config.get("focus_source_token")
    )
    if source_token:
        return imaging_service, str(source_token)

    configured_profile_token = ptz_config.get("profile_token")
    try:
        profiles = _retry_onvif_setup(media_service.GetProfiles)
    except Exception as exc:
        raise PTZError(
            f"Could not read ONVIF media profiles from {host}:{port}. "
            "Configure video_source_token if this camera needs focus controls "
            "but profile discovery is unreliable. "
            f"Original error: {exc}"
        ) from exc
    if not profiles:
        raise PTZError("No ONVIF media profiles were returned.")

    selected_profile = None
    if configured_profile_token:
        selected_profile = next(
            (
                profile
                for profile in profiles
                if str(getattr(profile, "token", "")) == str(configured_profile_token)
            ),
            None,
        )
    if selected_profile is None:
        selected_profile = profiles[0]
    source_token = _profile_video_source_token(selected_profile)
    if not source_token:
        raise PTZError(
            "The selected ONVIF media profile does not include a video source token. "
            "Configure video_source_token for this camera to use focus controls."
        )
    return imaging_service, str(source_token)


def _send_continuous_move(
    ptz_config: Dict[str, Any], ptz_service, profile_token: str, pan=0, tilt=0, zoom=0
):
    request = ptz_service.create_type("ContinuousMove")
    request.ProfileToken = profile_token
    request.Velocity = {
        "PanTilt": {
            "x": max(-1, min(1, float(pan))),
            "y": max(-1, min(1, float(tilt))),
        },
        "Zoom": {"x": max(-1, min(1, float(zoom)))},
    }
    _call_ptz_operation(
        ptz_config, "continuous move", lambda: ptz_service.ContinuousMove(request)
    )


def _send_relative_move(
    ptz_config: Dict[str, Any],
    ptz_service,
    profile_token: str,
    pan=0,
    tilt=0,
    zoom=0,
):
    scale = _relative_move_scale(ptz_config)
    request = ptz_service.create_type("RelativeMove")
    request.ProfileToken = profile_token
    request.Translation = {
        "PanTilt": {
            "x": max(-1, min(1, float(pan))) * scale,
            "y": max(-1, min(1, float(tilt))) * scale,
        },
        "Zoom": {"x": max(-1, min(1, float(zoom))) * scale},
    }
    _call_ptz_operation(
        ptz_config, "relative move", lambda: ptz_service.RelativeMove(request)
    )


def _send_stop(ptz_config: Dict[str, Any], ptz_service, profile_token: str):
    request = ptz_service.create_type("Stop")
    request.ProfileToken = profile_token
    request.PanTilt = True
    request.Zoom = True
    _call_ptz_operation(ptz_config, "stop", lambda: ptz_service.Stop(request))


def _send_focus_move(
    ptz_config: Dict[str, Any], imaging_service, source_token: str, focus=0
):
    speed = max(-1, min(1, float(focus)))
    request = imaging_service.create_type("Move")
    request.VideoSourceToken = source_token
    request.Focus = {"Continuous": {"Speed": speed}}
    _call_ptz_operation(ptz_config, "focus move", lambda: imaging_service.Move(request))


def _send_focus_stop(ptz_config: Dict[str, Any], imaging_service, source_token: str):
    request = imaging_service.create_type("Stop")
    request.VideoSourceToken = source_token
    _call_ptz_operation(ptz_config, "focus stop", lambda: imaging_service.Stop(request))


def _tour_token(tour_config: Dict[str, Any]) -> str:
    return str(
        tour_config.get("preset_tour_token")
        or tour_config.get("tour_token")
        or tour_config.get("token")
        or tour_config.get("id")
        or "1"
    )


def _tour_operation(tour_config: Dict[str, Any], action: str) -> str:
    if action == "pause":
        return str(tour_config.get("pause_operation") or "Pause")
    if action == "stop":
        return str(tour_config.get("stop_operation") or "Stop")
    if action == "start":
        return str(
            tour_config.get("start_operation")
            or tour_config.get("resume_operation")
            or "Start"
        )
    return str(
        tour_config.get("resume_operation")
        or tour_config.get("start_operation")
        or "Start"
    )


def _send_onvif_tour_operation(
    ptz_config: Dict[str, Any],
    ptz_service,
    profile_token: str,
    tour_config: Dict[str, Any],
    action: str,
):
    request = ptz_service.create_type("OperatePresetTour")
    request.ProfileToken = profile_token
    request.PresetTourToken = _tour_token(tour_config)
    request.Operation = _tour_operation(tour_config, action)
    _call_ptz_operation(
        ptz_config,
        f"{action} preset tour",
        lambda: ptz_service.OperatePresetTour(request),
    )


def _render_tour_url_template(
    template: str, camera_name: str, ptz_config: Dict[str, Any]
) -> str:
    values = {
        "camera": camera_name,
        "host": ptz_config.get("host") or ptz_config.get("ip") or "",
        "ip": ptz_config.get("host") or ptz_config.get("ip") or "",
        "port": ptz_config.get("port") or 80,
        "username": ptz_config.get("username") or "",
        "password": ptz_config.get("password") or "",
    }
    rendered = template
    for key, value in values.items():
        rendered = rendered.replace("{" + key + "}", str(value))
    return rendered


def _send_http_tour_operation(
    camera_name: str,
    ptz_config: Dict[str, Any],
    tour_config: Dict[str, Any],
    action: str,
):
    aliases = {
        "pause": ("pause", "stop"),
        "resume": ("resume", "start"),
        "start": ("start", "resume"),
        "stop": ("stop",),
    }.get(action, (action,))
    url = next(
        (
            tour_config.get(f"{alias}_url")
            for alias in aliases
            if tour_config.get(f"{alias}_url")
        ),
        None,
    )
    if not url:
        raise PTZError(f"No HTTP tour URL is configured for {action}.")

    method_value = next(
        (
            tour_config.get(f"{alias}_method")
            for alias in aliases
            if tour_config.get(f"{alias}_method")
        ),
        None,
    )
    method = str(method_value or tour_config.get("method") or "GET")
    timeout = float(tour_config.get("timeout_s") or 5)
    auth = None
    if _bool_config(tour_config.get("use_ptz_auth"), True):
        auth = (ptz_config.get("username") or "", ptz_config.get("password") or "")
    response = requests.request(
        method.upper(),
        _render_tour_url_template(str(url), camera_name, ptz_config),
        auth=auth,
        timeout=timeout,
        verify=camera_tls_verify(tour_config) or camera_tls_verify(ptz_config),
    )
    response.raise_for_status()


def goto_preset(
    camera_name: str,
    camera_config: Dict[str, Any],
    preset_id: str,
    owner: str = "public",
    duration_s: int = 60,
    on_move_settled: Optional[Callable[[Optional[bool]], None]] = None,
    move_status_timeout_s: float = 10.0,
) -> Dict[str, Any]:
    ptz_config = camera_config.get("ptz") or {}
    if not ptz_configured(ptz_config):
        raise PTZError("PTZ is not fully configured for this camera.")
    preset = next(
        (item for item in normalize_presets(ptz_config) if item["id"] == preset_id),
        None,
    )
    if not preset:
        if normalize_presets(ptz_config):
            raise PTZError(f"Preset '{preset_id}' is not configured for this camera.")
        preset = {"id": preset_id, "name": preset_id, "token": preset_id}

    session = acquire_session(camera_name, owner, duration_s)
    with _endpoint_lock(ptz_config):
        ptz_service, profile_token = _onvif_services_and_profile_token(ptz_config)

        request = ptz_service.create_type("GotoPreset")
        request.ProfileToken = profile_token
        request.PresetToken = preset["token"]
        _call_ptz_operation(
            ptz_config, "preset", lambda: ptz_service.GotoPreset(request)
        )

    if on_move_settled is not None:
        # Runs off the request thread: cameras with a large pan/tilt/zoom
        # sweep to do can take several seconds to physically get there, and
        # blocking the HTTP response on that would make the preset button
        # feel unresponsive for no benefit (the frontend already polls for
        # the refreshed snapshot on its own). Reporting when motion is
        # actually confirmed done -- rather than the caller guessing off a
        # fixed timer that has to double as "time to move" and "time to
        # focus" -- is exactly what this is for.
        def _settle_worker():
            idle = wait_for_ptz_idle(
                ptz_config, ptz_service, profile_token, move_status_timeout_s
            )
            on_move_settled(idle)

        Thread(target=_settle_worker, daemon=True).start()

    result = {
        "ok": True,
        "camera": camera_name,
        "preset": preset["id"],
        "session": session,
    }
    tour_config = _tour_config(ptz_config)
    if _bool_config(tour_config.get("enabled"), False):
        result["tour_status"] = mark_tour_state(camera_name, "paused", owner)
    return result


def read_position(camera_name: str, camera_config: Dict[str, Any]) -> Dict[str, Any]:
    """Current absolute pan/tilt/zoom. Doesn't move the camera."""
    ptz_config = camera_config.get("ptz") or {}
    if not ptz_configured(ptz_config):
        raise PTZError("PTZ is not fully configured for this camera.")
    with _endpoint_lock(ptz_config):
        ptz_service, profile_token = _onvif_services_and_profile_token(ptz_config)
        status = _ptz_status(ptz_config, ptz_service, profile_token)
    position = getattr(status, "Position", None)
    pan_tilt = getattr(position, "PanTilt", None)
    zoom = getattr(position, "Zoom", None)

    def number(value):
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    return {
        "camera": camera_name,
        "pan": number(getattr(pan_tilt, "x", None)),
        "tilt": number(getattr(pan_tilt, "y", None)),
        "zoom": number(getattr(zoom, "x", None)),
    }


def absolute_move(
    camera_name: str,
    camera_config: Dict[str, Any],
    pan: float,
    tilt: float,
    zoom: Optional[float] = None,
    owner: str = "sun-tracking",
) -> Dict[str, Any]:
    """Move to an absolute ONVIF position (pan/tilt usually -1..1, zoom 0..1).

    Refuses while PTZ is locked or someone else holds a control session.
    Unlike viewer controls it doesn't take a session itself, so it never
    blocks a viewer who wants to steer.
    """
    ptz_config = camera_config.get("ptz") or {}
    if not ptz_configured(ptz_config):
        raise PTZError("PTZ is not fully configured for this camera.")
    status = lock_status(camera_name)
    if status.get("locked"):
        raise PTZLocked(status.get("reason") or "PTZ controls are locked.")
    session = current_session(camera_name)
    if session and session["owner"] != owner:
        raise PTZLocked("Someone is controlling this camera.")
    values = {"pan": pan, "tilt": tilt}
    if zoom is not None:
        values["zoom"] = zoom
    for name, value in values.items():
        low = 0.0 if name == "zoom" else -1.0
        if not low <= float(value) <= 1.0:
            raise PTZError(f"{name} {value} is outside {low:g}..1")
    with _endpoint_lock(ptz_config):
        ptz_service, profile_token = _onvif_services_and_profile_token(ptz_config)
        request = ptz_service.create_type("AbsoluteMove")
        request.ProfileToken = profile_token
        request.Position = {"PanTilt": {"x": float(pan), "y": float(tilt)}}
        if zoom is not None:
            request.Position["Zoom"] = {"x": float(zoom)}
        _call_ptz_operation(
            ptz_config, "absolute move", lambda: ptz_service.AbsoluteMove(request)
        )
    if not str(owner or "").startswith("sun-tracking"):
        _last_manual_control[camera_name] = _now()
    return {"ok": True, "camera": camera_name, **values}


def discover_presets(
    camera_name: str,
    camera_config: Dict[str, Any],
    owner: str = "public",
    duration_s: int = 60,
) -> Dict[str, Any]:
    ptz_config = camera_config.get("ptz") or {}
    if not ptz_configured(ptz_config):
        raise PTZError("PTZ is not fully configured for this camera.")

    session = acquire_session(camera_name, owner, duration_s)
    with _endpoint_lock(ptz_config):
        ptz_service, profile_token = _onvif_services_and_profile_token(ptz_config)
        try:
            raw_presets = ptz_service.GetPresets({"ProfileToken": profile_token})
        except Exception as exc:
            raise PTZError(
                f"Could not read ONVIF presets. Original error: {exc}"
            ) from exc

    presets = []
    for index, preset in enumerate(raw_presets or []):
        token = str(getattr(preset, "token", "") or index).strip()
        name = _preset_display_name(
            {"Name": getattr(preset, "Name", "")}, token or str(index), token
        )
        if not token or not name:
            continue
        presets.append({"id": token, "name": name, "token": token})
    return {"ok": True, "camera": camera_name, "presets": presets, "session": session}


def continuous_move(
    camera_name: str,
    camera_config: Dict[str, Any],
    pan: float = 0,
    tilt: float = 0,
    zoom: float = 0,
    owner: str = "public",
    duration_s: int = 60,
) -> Dict[str, Any]:
    ptz_config = camera_config.get("ptz") or {}
    if not ptz_configured(ptz_config):
        raise PTZError("PTZ is not fully configured for this camera.")
    session = acquire_session(camera_name, owner, duration_s)

    with _endpoint_lock(ptz_config):
        if _stop_disabled(ptz_config):
            raise PTZError(
                "Continuous PTZ movement is disabled because ONVIF Stop is disabled "
                "for this camera. Use move_mode: relative for safe nudges."
            )
        ptz_service, profile_token = _onvif_services_and_profile_token(ptz_config)
        _send_continuous_move(
            ptz_config, ptz_service, profile_token, pan=pan, tilt=tilt, zoom=zoom
        )
    return {"ok": True, "camera": camera_name, "session": session}


def nudge_move(
    camera_name: str,
    camera_config: Dict[str, Any],
    pan: float = 0,
    tilt: float = 0,
    zoom: float = 0,
    move_duration_s: float = 0.25,
    owner: str = "public",
    duration_s: int = 60,
) -> Dict[str, Any]:
    move_duration_s = max(0.05, min(2.0, float(move_duration_s or 0.25)))
    ptz_config = camera_config.get("ptz") or {}
    if not ptz_configured(ptz_config):
        raise PTZError("PTZ is not fully configured for this camera.")
    session = acquire_session(camera_name, owner, duration_s)
    with _endpoint_lock(ptz_config):
        ptz_service, profile_token = _onvif_services_and_profile_token(ptz_config)
        if _effective_move_mode(ptz_config) == "relative":
            _send_relative_move(
                ptz_config, ptz_service, profile_token, pan=pan, tilt=tilt, zoom=zoom
            )
        else:
            if _stop_disabled(ptz_config):
                raise PTZError(
                    "Continuous PTZ nudges require ONVIF Stop. Use move_mode: "
                    "relative or enable Stop for this camera."
                )
            _send_continuous_move(
                ptz_config, ptz_service, profile_token, pan=pan, tilt=tilt, zoom=zoom
            )
            try:
                time.sleep(move_duration_s)
            finally:
                _send_stop(ptz_config, ptz_service, profile_token)
    result = {"ok": True, "camera": camera_name, "session": session}
    result["move_duration_s"] = move_duration_s
    return result


def focus_move(
    camera_name: str,
    camera_config: Dict[str, Any],
    focus: float = 0,
    move_duration_s: float = 0.25,
    owner: str = "public",
    duration_s: int = 60,
) -> Dict[str, Any]:
    move_duration_s = max(0.05, min(2.0, float(move_duration_s or 0.25)))
    ptz_config = camera_config.get("ptz") or {}
    if not ptz_configured(ptz_config):
        raise PTZError("PTZ is not fully configured for this camera.")
    if not _ptz_capabilities(ptz_config).get("focus", False):
        raise PTZError("Focus control is not enabled for this camera.")
    session = acquire_session(camera_name, owner, duration_s)
    with _endpoint_lock(ptz_config):
        imaging_service, source_token = _onvif_imaging_service_and_source_token(
            ptz_config
        )
        _send_focus_move(ptz_config, imaging_service, source_token, focus=focus)
        try:
            time.sleep(move_duration_s)
        finally:
            _send_focus_stop(ptz_config, imaging_service, source_token)
    return {
        "ok": True,
        "camera": camera_name,
        "session": session,
        "move_duration_s": move_duration_s,
    }


def set_ir_cut_filter(camera_config: Dict[str, Any], mode: str) -> None:
    """``ON`` is color, ``OFF`` is infrared, ``AUTO`` is the camera's choice."""
    ptz_config = camera_config.get("ptz") or {}
    with _endpoint_lock(ptz_config):
        imaging_service, source_token = _onvif_imaging_service_and_source_token(
            ptz_config
        )
        # Not _call_ptz_operation: its backoff after a failure would also
        # block the preset move of a launch.
        try:
            imaging_service.SetImagingSettings(
                {
                    "VideoSourceToken": source_token,
                    "ImagingSettings": {"IrCutFilter": mode},
                    "ForcePersistence": False,
                }
            )
        except Exception as exc:
            raise PTZError(f"Could not set the IR cut filter: {exc}") from exc


def stop_move(camera_name: str, camera_config: Dict[str, Any]) -> Dict[str, Any]:
    ptz_config = camera_config.get("ptz") or {}
    if not ptz_configured(ptz_config):
        raise PTZError("PTZ is not fully configured for this camera.")

    if _stop_disabled(ptz_config):
        return {
            "ok": True,
            "camera": camera_name,
            "skipped": True,
            "reason": "ONVIF Stop is disabled for this camera.",
        }

    with _endpoint_lock(ptz_config):
        ptz_service, profile_token = _onvif_services_and_profile_token(ptz_config)
        _send_stop(ptz_config, ptz_service, profile_token)
    result = {"ok": True, "camera": camera_name}
    tour_config = _tour_config(ptz_config)
    if _bool_config(tour_config.get("enabled"), False):
        result["tour_status"] = mark_tour_state(camera_name, "paused")
    return result


def set_tour_state(
    camera_name: str,
    camera_config: Dict[str, Any],
    action: str,
    owner: str = "public",
    duration_s: int = 60,
) -> Dict[str, Any]:
    ptz_config = camera_config.get("ptz") or {}
    if not ptz_configured(ptz_config):
        raise PTZError("PTZ is not fully configured for this camera.")

    tour_config = _tour_config(ptz_config)
    if not _bool_config(tour_config.get("enabled"), False):
        raise PTZError("PTZ tour control is not enabled for this camera.")

    normalized_action = str(action or "").strip().lower()
    if normalized_action == "pause":
        normalized_action = "pause"
        tour_state = "paused"
    elif normalized_action in {"stop", "disable", "disabled"}:
        normalized_action = "stop"
        tour_state = "stopped"
    elif normalized_action == "resume":
        normalized_action = "resume"
        tour_state = "running"
    elif normalized_action in {"start", "enable", "enabled"}:
        normalized_action = "start"
        tour_state = "running"
    else:
        raise PTZError("tour action must be start, stop, pause, or resume.")

    session = acquire_session(camera_name, owner, duration_s)
    backend = str(tour_config.get("backend") or "onvif").strip().lower()
    with _endpoint_lock(ptz_config):
        if backend == "http":
            _call_ptz_operation(
                ptz_config,
                f"{normalized_action} HTTP preset tour",
                lambda: _send_http_tour_operation(
                    camera_name, ptz_config, tour_config, normalized_action
                ),
            )
        elif backend == "none":
            auto_resume_s = _tour_auto_resume_s(tour_config)
            tour = mark_tour_state(
                camera_name,
                tour_state,
                owner,
                auto_resume_s if normalized_action == "pause" else 0,
            )
            return {
                "ok": True,
                "camera": camera_name,
                "tour": normalized_action,
                "auto_resume_s": auto_resume_s,
                "skipped": True,
                "session": session,
                "tour_status": tour,
            }
        else:
            ptz_service, profile_token = _onvif_services_and_profile_token(ptz_config)
            _send_onvif_tour_operation(
                ptz_config,
                ptz_service,
                profile_token,
                tour_config,
                normalized_action,
            )

    auto_resume_s = _tour_auto_resume_s(tour_config)
    tour = mark_tour_state(
        camera_name,
        tour_state,
        owner,
        auto_resume_s if normalized_action == "pause" else 0,
    )
    return {
        "ok": True,
        "camera": camera_name,
        "tour": normalized_action,
        "auto_resume_s": auto_resume_s,
        "session": session,
        "tour_status": tour,
    }
