"""Sun and moon tracking for PTZ cameras.

Each enabled camera (``cameras.<name>.ptz.astro``) holds on the sunrise
direction from the start of morning blue hour to the end of morning golden
hour, pans slowly with the sun toward the sunset direction through the day,
holds on sunset from evening golden hour through blue hour, then pans on
overnight toward the next sunrise. If enabled, the night pan stops for a few
minutes on moonrise.

The schedule shape and the circular-pan calibration fit are ported from
astro-ptz by Dan Malone (MIT License, https://github.com/danmalone326/astro-ptz).
Positions come from ``astral`` instead of an external sun-moon API.

Compass bearings ("azimuths") are degrees clockwise from true north. Camera
positions are ONVIF absolute coordinates: pan wraps around its range
(usually -1..1 for a full turn), tilt and zoom don't.
"""

from __future__ import annotations

import logging
import itertools
import math
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable

from astral import Observer, SunDirection, moon
from astral import sun as astral_sun

logger = logging.getLogger(__name__)

TARGET_KINDS = ("sunrise", "sunset", "moonrise")
DEFAULT_MOVE_INTERVAL_S = 300
DEFAULT_MANUAL_HOLD_S = 1800
DEFAULT_MOONRISE_BEFORE_MIN = 5
DEFAULT_MOONRISE_AFTER_MIN = 20
# Pan changes smaller than this (in ONVIF units, about 0.2 degrees on a
# full-turn -1..1 camera) aren't worth a move.
MIN_PAN_CHANGE = 0.001
MIN_TILT_ZOOM_CHANGE = 0.002
ASTRO_OWNER = "sun-tracking"
MAX_CALIBRATION_POINTS = 8


class AstroConfigError(ValueError):
    pass


# ---------------------------------------------------------------- geometry


def normalize_azimuth(value: float) -> float:
    return float(value) % 360.0


def circular_wrap(value: float, minimum: float, maximum: float) -> float:
    width = maximum - minimum
    if width <= 0:
        raise AstroConfigError("Camera pan range is invalid")
    return ((value - minimum) % width) + minimum


def circular_difference(observed: float, predicted: float, period: float) -> float:
    return ((observed - predicted + period / 2) % period) - period / 2


def bearing_degrees(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Initial compass bearing from point 1 to point 2."""
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dlon = math.radians(lon2 - lon1)
    x = math.sin(dlon) * math.cos(phi2)
    y = math.cos(phi1) * math.sin(phi2) - math.sin(phi1) * math.cos(phi2) * math.cos(
        dlon
    )
    return normalize_azimuth(math.degrees(math.atan2(x, y)))


def clamp_azimuth(azimuth: float, minimum: Any, maximum: Any) -> tuple[float, bool]:
    """Keep a bearing inside an allowed arc (min to max, clockwise).

    min > max means the arc crosses north, e.g. 300 to 60. Outside the arc
    the nearer end wins. Returns (bearing, was_clamped).
    """
    azimuth = normalize_azimuth(azimuth)
    if minimum is None or maximum is None or minimum == "" or maximum == "":
        return azimuth, False
    low, high = normalize_azimuth(float(minimum)), normalize_azimuth(float(maximum))
    width = (high - low) % 360.0
    if (azimuth - low) % 360.0 <= width:
        return azimuth, False
    to_low = min((azimuth - low) % 360.0, (low - azimuth) % 360.0)
    to_high = min((azimuth - high) % 360.0, (high - azimuth) % 360.0)
    return (low if to_low <= to_high else high), True


# ------------------------------------------------------------- calibration


def fit_calibration(
    points: Iterable[Dict[str, Any]],
    pan_minimum: float = -1.0,
    pan_maximum: float = 1.0,
    warning_degrees: float = 3.0,
    max_rms_degrees: float = 5.0,
) -> Dict[str, Any]:
    """Fit pan = slope * bearing + intercept, allowing for pan wrap-around.

    Needs two or more points with different bearings. Ported from
    astro-ptz's ptz/fitting.py.
    """
    period = pan_maximum - pan_minimum
    if period <= 0:
        raise AstroConfigError("Camera pan range is invalid")
    usable = []
    for point in points or []:
        try:
            usable.append(
                {
                    **point,
                    "azimuth": normalize_azimuth(float(point["azimuth"])),
                    "pan": float(point["pan"]),
                }
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise AstroConfigError(
                "Calibration point needs a numeric bearing and pan"
            ) from exc
    if len(usable) < 2:
        raise AstroConfigError("At least two calibration points are needed")
    usable.sort(key=lambda point: point["azimuth"])
    if len(usable) > MAX_CALIBRATION_POINTS:
        raise AstroConfigError(
            f"Use at most {MAX_CALIBRATION_POINTS} calibration points"
        )
    xs = [point["azimuth"] for point in usable]
    mean_x = sum(xs) / len(xs)
    denominator = sum((x - mean_x) ** 2 for x in xs)
    if denominator < 1e-9:
        raise AstroConfigError("Calibration points need different bearings")

    # Pan wraps around, so each reading could really be pan +/- a full turn.
    # Points more than half a turn apart make "nearest" unwrapping guess
    # wrong, so try every combination and keep the closest fit. With only
    # two points every combination fits exactly; then prefer one full camera
    # turn per 360 degrees, which is what these cameras do.
    turn_slope = period / 360.0
    best = None
    for shifts in itertools.product((-1, 0, 1), repeat=len(usable) - 1):
        ys = [usable[0]["pan"]] + [
            point["pan"] + shift * period for point, shift in zip(usable[1:], shifts)
        ]
        mean_y = sum(ys) / len(ys)
        slope = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys)) / denominator
        if abs(slope) < 1e-9:
            continue
        rms = math.sqrt(
            sum(
                (y - (slope * x + mean_y - slope * mean_x)) ** 2 for x, y in zip(xs, ys)
            )
            / len(ys)
        ) / abs(slope)
        score = (round(rms, 1), abs(abs(slope) - turn_slope))
        if best is None or score < best[0]:
            best = (score, slope, mean_y)
    if best is None:
        raise AstroConfigError("Calibration points give a flat fit; check them")
    _, slope, mean_y = best
    intercept = mean_y - slope * mean_x
    diagnostics = []
    for point in usable:
        predicted = slope * point["azimuth"] + intercept
        residual_pan = circular_difference(point["pan"], predicted, period)
        residual_degrees = residual_pan / slope
        diagnostics.append(
            {
                "label": point.get("label") or "",
                "azimuth": point["azimuth"],
                "pan": point["pan"],
                "residual_degrees": residual_degrees,
                "warning": abs(residual_degrees) > warning_degrees,
            }
        )
    rms = math.sqrt(
        sum(item["residual_degrees"] ** 2 for item in diagnostics) / len(diagnostics)
    )
    return {
        "slope": slope,
        "intercept": intercept,
        "pan_minimum": pan_minimum,
        "pan_maximum": pan_maximum,
        "point_count": len(diagnostics),
        "rms_degrees": rms,
        "max_abs_degrees": max(abs(item["residual_degrees"]) for item in diagnostics),
        "valid": rms <= max_rms_degrees,
        "max_rms_degrees": max_rms_degrees,
        "points": diagnostics,
    }


def pan_for_azimuth(model: Dict[str, Any], azimuth: float) -> float:
    raw = float(model["slope"]) * normalize_azimuth(azimuth) + float(model["intercept"])
    return circular_wrap(raw, float(model["pan_minimum"]), float(model["pan_maximum"]))


# ---------------------------------------------------------------- schedule


@dataclass
class Boundary:
    time: datetime
    name: str
    kind: str  # sunrise / sunset
    azimuth: float


@dataclass
class Segment:
    start: datetime
    end: datetime
    start_kind: str
    end_kind: str
    start_azimuth: float
    end_azimuth: float
    capture: bool
    # Signed bearing change over the segment: clockwise (+) with the sun in
    # the northern hemisphere, counter-clockwise (-) in the southern.
    delta: float
    name: str

    def as_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "type": "capture" if self.capture else "transition",
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "start_kind": self.start_kind,
            "end_kind": self.end_kind,
            "start_azimuth": round(self.start_azimuth, 2),
            "end_azimuth": round(self.end_azimuth, 2),
        }


def _utc(moment: datetime) -> datetime:
    # astral's moon position functions ignore the timezone offset of an
    # aware datetime, so always hand them UTC.
    return moment.astimezone(timezone.utc)


def day_events(lat: float, lon: float, day: date, tz) -> Dict[str, Any]:
    """Sun and moon events for one local calendar day. Missing events
    (polar day/night, no moonrise that day) are None."""
    observer = Observer(latitude=lat, longitude=lon)
    events: Dict[str, Any] = {"date": day.isoformat()}

    def safe(call):
        try:
            return call()
        except (ValueError, ArithmeticError):
            return None

    blue_rising = safe(
        lambda: astral_sun.blue_hour(observer, day, SunDirection.RISING, tzinfo=tz)
    )
    golden_rising = safe(
        lambda: astral_sun.golden_hour(observer, day, SunDirection.RISING, tzinfo=tz)
    )
    golden_setting = safe(
        lambda: astral_sun.golden_hour(observer, day, SunDirection.SETTING, tzinfo=tz)
    )
    blue_setting = safe(
        lambda: astral_sun.blue_hour(observer, day, SunDirection.SETTING, tzinfo=tz)
    )
    sunrise = safe(lambda: astral_sun.sunrise(observer, day, tzinfo=tz))
    sunset = safe(lambda: astral_sun.sunset(observer, day, tzinfo=tz))
    events.update(
        {
            "morning_blue_begin": blue_rising[0] if blue_rising else None,
            "morning_golden_end": golden_rising[1] if golden_rising else None,
            "evening_golden_begin": golden_setting[0] if golden_setting else None,
            "evening_blue_end": blue_setting[1] if blue_setting else None,
            "sunrise": sunrise,
            "sunset": sunset,
            "sunrise_azimuth": (
                astral_sun.azimuth(observer, _utc(sunrise)) if sunrise else None
            ),
            "sunset_azimuth": (
                astral_sun.azimuth(observer, _utc(sunset)) if sunset else None
            ),
        }
    )
    moonrise = safe(lambda: moon.moonrise(observer, day, tzinfo=tz))
    events["moonrise"] = moonrise
    events["moonrise_azimuth"] = (
        moon.azimuth(observer, _utc(moonrise)) if moonrise else None
    )
    phase = safe(lambda: moon.phase(day))
    # astral's phase runs 0 (new) .. 14 (full) .. 28 (new).
    events["moon_illumination_pct"] = (
        round(50 * (1 - math.cos(2 * math.pi * phase / 29.53)))
        if phase is not None
        else None
    )
    return events


def _direction(lat: float) -> int:
    return 1 if lat >= 0 else -1


def _sun_delta(start: float, end: float, direction: int) -> float:
    return ((end - start) * direction % 360.0) * direction


def _shortest_delta(start: float, end: float) -> float:
    return (end - start + 180.0) % 360.0 - 180.0


def build_schedule(
    lat: float,
    lon: float,
    tz,
    around: datetime,
    moonrise_enabled: bool = True,
    moonrise_before_min: float = DEFAULT_MOONRISE_BEFORE_MIN,
    moonrise_after_min: float = DEFAULT_MOONRISE_AFTER_MIN,
) -> Dict[str, Any]:
    """Continuous segments covering yesterday through two days ahead."""
    local_day = around.astimezone(tz).date()
    days = [local_day + timedelta(days=offset) for offset in (-1, 0, 1, 2)]
    all_events = [day_events(lat, lon, day, tz) for day in days]
    boundaries: list[Boundary] = []
    for events in all_events:
        for name, kind in (
            ("morning_blue_begin", "sunrise"),
            ("morning_golden_end", "sunrise"),
            ("evening_golden_begin", "sunset"),
            ("evening_blue_end", "sunset"),
        ):
            moment, azimuth = events.get(name), events.get(f"{kind}_azimuth")
            if moment is not None and azimuth is not None:
                boundaries.append(Boundary(moment, name, kind, float(azimuth)))
    boundaries.sort(key=lambda boundary: boundary.time)
    direction = _direction(lat)
    segments = []
    for first, second in zip(boundaries, boundaries[1:]):
        capture = first.kind == second.kind
        segments.append(
            Segment(
                first.time,
                second.time,
                first.kind,
                second.kind,
                first.azimuth,
                second.azimuth if not capture else first.azimuth,
                capture,
                (
                    0.0
                    if capture
                    else _sun_delta(first.azimuth, second.azimuth, direction)
                ),
                f"{first.name}-to-{second.name}",
            )
        )

    moonrises = []
    if moonrise_enabled:
        for events in all_events:
            moment, azimuth = events.get("moonrise"), events.get("moonrise_azimuth")
            if moment is None or azimuth is None:
                continue
            window_start = moment - timedelta(minutes=moonrise_before_min)
            window_end = moment + timedelta(minutes=moonrise_after_min)
            entry = {
                "moonrise": moment.isoformat(),
                "azimuth": round(float(azimuth), 2),
                "illumination_pct": events.get("moon_illumination_pct"),
                "included": False,
                "reason": "",
            }
            # Only overnight (sunset -> sunrise) pans get a moonrise hold; a
            # daytime moonrise would interrupt following the sun.
            host = next(
                (
                    segment
                    for segment in segments
                    if not segment.capture
                    and segment.start_kind == "sunset"
                    and segment.start <= window_start
                    and window_end <= segment.end
                ),
                None,
            )
            if host is None:
                entry["reason"] = "not during the night pan"
            else:
                azimuth = float(azimuth)
                index = segments.index(host)
                segments[index : index + 1] = [
                    Segment(
                        host.start,
                        window_start,
                        host.start_kind,
                        "moonrise",
                        host.start_azimuth,
                        azimuth,
                        False,
                        _shortest_delta(host.start_azimuth, azimuth),
                        "evening_blue_end-to-moonrise",
                    ),
                    Segment(
                        window_start,
                        window_end,
                        "moonrise",
                        "moonrise",
                        azimuth,
                        azimuth,
                        True,
                        0.0,
                        "moonrise-hold",
                    ),
                    Segment(
                        window_end,
                        host.end,
                        "moonrise",
                        host.end_kind,
                        azimuth,
                        host.end_azimuth,
                        False,
                        _shortest_delta(azimuth, host.end_azimuth),
                        "moonrise-to-morning_blue_begin",
                    ),
                ]
                entry["included"] = True
            moonrises.append(entry)
    return {"segments": segments, "days": all_events, "moonrises": moonrises}


# ----------------------------------------------------------------- targets


def _astro_config(camera_config: Dict[str, Any]) -> Dict[str, Any]:
    ptz_config = camera_config.get("ptz") or {}
    astro = ptz_config.get("astro") if isinstance(ptz_config, dict) else None
    return astro if isinstance(astro, dict) else {}


def _bool(value: Any, default: bool = False) -> bool:
    if value is None or value == "":
        return default
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def framing_for(astro: Dict[str, Any], kind: str) -> Dict[str, float]:
    framing = (astro.get("framing") or {}).get(kind)
    if not isinstance(framing, dict) and kind == "moonrise":
        framing = (astro.get("framing") or {}).get("sunrise")
    if not isinstance(framing, dict):
        raise AstroConfigError(f"Set a tilt and zoom for {kind}")
    try:
        return {"tilt": float(framing["tilt"]), "zoom": float(framing["zoom"])}
    except (KeyError, TypeError, ValueError) as exc:
        raise AstroConfigError(f"{kind} tilt and zoom must be numbers") from exc


def camera_model(astro: Dict[str, Any]) -> Dict[str, Any]:
    calibration = astro.get("calibration") or {}
    return fit_calibration(
        calibration.get("points") or [],
        float(calibration.get("pan_minimum", -1.0)),
        float(calibration.get("pan_maximum", 1.0)),
    )


def desired_position(
    camera_config: Dict[str, Any],
    now: datetime,
    tz,
    schedule: Dict[str, Any] | None = None,
) -> Dict[str, Any]:
    """Where the camera should point now: bearing, pan, tilt, zoom."""
    astro = _astro_config(camera_config)
    try:
        lat, lon = float(camera_config["lat"]), float(camera_config["lon"])
    except (KeyError, TypeError, ValueError) as exc:
        raise AstroConfigError("Camera needs lat and lon") from exc
    model = camera_model(astro)
    if not model["valid"]:
        raise AstroConfigError(
            f"Calibration is off by {model['rms_degrees']:.1f} degrees on average; "
            "check the points"
        )
    if schedule is None:
        schedule = build_schedule(
            lat,
            lon,
            tz,
            now,
            moonrise_enabled=_bool(astro.get("moonrise"), True),
            moonrise_before_min=float(
                astro.get("moonrise_before_min", DEFAULT_MOONRISE_BEFORE_MIN)
            ),
            moonrise_after_min=float(
                astro.get("moonrise_after_min", DEFAULT_MOONRISE_AFTER_MIN)
            ),
        )
    segment = next(
        (s for s in schedule["segments"] if s.start <= now < s.end),
        None,
    )
    if segment is None:
        raise AstroConfigError("No sun schedule for this time (polar day or night?)")
    duration = (segment.end - segment.start).total_seconds()
    progress = (now - segment.start).total_seconds() / duration if duration else 0.0
    raw_azimuth = normalize_azimuth(segment.start_azimuth + progress * segment.delta)
    azimuth, clamped = clamp_azimuth(
        raw_azimuth, astro.get("azimuth_min"), astro.get("azimuth_max")
    )
    start_frame = framing_for(astro, segment.start_kind)
    end_frame = framing_for(astro, segment.end_kind)
    return {
        "segment": segment.as_dict(),
        "progress": progress,
        "azimuth": azimuth,
        "sun_azimuth": raw_azimuth,
        "clamped": clamped,
        "pan": pan_for_azimuth(model, azimuth),
        "tilt": start_frame["tilt"]
        + progress * (end_frame["tilt"] - start_frame["tilt"]),
        "zoom": start_frame["zoom"]
        + progress * (end_frame["zoom"] - start_frame["zoom"]),
        "calibration_rms_degrees": model["rms_degrees"],
    }


def astro_enabled(camera_config: Dict[str, Any]) -> bool:
    ptz_config = camera_config.get("ptz") or {}
    return bool(
        isinstance(ptz_config, dict)
        and _bool(ptz_config.get("enabled"), False)
        and _bool(_astro_config(camera_config).get("enabled"), False)
    )


# ----------------------------------------------------------------- tracker


class AstroTracker:
    """Moves enabled cameras along their sun schedule.

    ``tick`` is called every few seconds from fenetre's background loop and
    moves each camera at most every ``move_interval_s``. It steps aside
    while a launch is using the camera, while someone is steering it (and
    for ``manual_hold_s`` afterwards), while PTZ is locked, and while the
    camera is disabled or down for maintenance.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._state: Dict[str, Dict[str, Any]] = {}

    def status(self, camera_name: str | None = None) -> Dict[str, Any]:
        with self._lock:
            if camera_name is not None:
                return dict(self._state.get(camera_name) or {})
            return {name: dict(value) for name, value in self._state.items()}

    def _update(self, camera_name: str, **values) -> None:
        with self._lock:
            self._state.setdefault(camera_name, {}).update(values)

    def forget_move(self, camera_name: str) -> None:
        """Make the next tick move this camera (e.g. after settings change)."""
        with self._lock:
            state = self._state.setdefault(camera_name, {})
            state.pop("last_move_at", None)
            state.pop("last_target", None)

    def tick(
        self,
        cameras_config: Dict[str, Dict[str, Any]],
        tz,
        mover: Callable[..., Any],
        busy_cameras: set | None = None,
        seconds_since_manual: Callable[[str], float | None] = lambda name: None,
        is_locked: Callable[[str], bool] = lambda name: False,
        stop_tour: Callable[[str, Dict[str, Any]], Any] | None = None,
        now: datetime | None = None,
    ) -> Dict[str, Any]:
        now = now or datetime.now(timezone.utc)
        busy_cameras = busy_cameras or set()
        results = {}
        for camera_name, camera_config in (cameras_config or {}).items():
            if not isinstance(camera_config, dict) or not astro_enabled(camera_config):
                continue
            results[camera_name] = self._tick_camera(
                camera_name,
                camera_config,
                tz,
                mover,
                camera_name in busy_cameras,
                seconds_since_manual(camera_name),
                is_locked(camera_name),
                stop_tour,
                now,
            )
        with self._lock:
            for name in list(self._state):
                if name not in results:
                    self._state.pop(name, None)
        return results

    def _tick_camera(
        self,
        camera_name,
        camera_config,
        tz,
        mover,
        busy,
        since_manual,
        locked,
        stop_tour,
        now,
    ) -> Dict[str, Any]:
        astro = _astro_config(camera_config)
        state = self.status(camera_name)
        checked_at = now.isoformat()

        def skip(reason: str) -> Dict[str, Any]:
            self._update(camera_name, state=reason, checked_at=checked_at)
            return {"moved": False, "reason": reason}

        if camera_config.get("disabled") or camera_config.get("maintenance") is True:
            return skip("camera disabled or in maintenance")
        if busy:
            return skip("launch in progress")
        if locked:
            return skip("PTZ locked")
        hold = float(astro.get("manual_hold_s", DEFAULT_MANUAL_HOLD_S))
        if since_manual is not None and since_manual < hold:
            return skip(
                f"manual control; resuming in {int(hold - since_manual) // 60 + 1} min"
            )
        interval = float(astro.get("move_interval_s", DEFAULT_MOVE_INTERVAL_S))
        last_move_at = state.get("last_move_at")
        last_target = state.get("last_target")
        if last_move_at is not None and time.time() - last_move_at < interval - 1:
            self._update(camera_name, checked_at=checked_at)
            return {"moved": False, "reason": "not due"}
        try:
            target = desired_position(camera_config, now, tz)
        except AstroConfigError as exc:
            self._update(
                camera_name,
                state="not set up",
                error=str(exc),
                last_move_at=time.time(),
                checked_at=checked_at,
            )
            return {"moved": False, "reason": str(exc)}
        if last_target and (
            abs(target["pan"] - last_target["pan"]) < MIN_PAN_CHANGE
            and abs(target["tilt"] - last_target["tilt"]) < MIN_TILT_ZOOM_CHANGE
            and abs(target["zoom"] - last_target["zoom"]) < MIN_TILT_ZOOM_CHANGE
        ):
            self._update(
                camera_name,
                state="holding",
                target=target,
                last_move_at=time.time(),
                checked_at=checked_at,
            )
            return {"moved": False, "reason": "already in position"}

        if stop_tour is not None and not state.get("tour_stopped"):
            tour = ((camera_config.get("ptz") or {}).get("tour")) or {}
            if _bool(tour.get("enabled"), False):
                try:
                    stop_tour(camera_name, camera_config)
                except Exception as exc:  # keep tracking even if this fails
                    logger.warning(
                        "Sun tracking could not stop the tour on %s: %s",
                        camera_name,
                        exc,
                    )
            self._update(camera_name, tour_stopped=True)

        try:
            mover(
                camera_name,
                camera_config,
                target["pan"],
                target["tilt"],
                target["zoom"],
            )
        except Exception as exc:
            logger.warning("Sun tracking move failed on %s: %s", camera_name, exc)
            # Try again on the next interval, not every tick.
            self._update(
                camera_name,
                state="move failed",
                error=str(exc),
                last_move_at=time.time(),
                checked_at=checked_at,
            )
            return {"moved": False, "reason": f"move failed: {exc}"}
        self._update(
            camera_name,
            state="tracking",
            error="",
            target=target,
            last_target=target,
            last_move_at=time.time(),
            last_moved=checked_at,
            checked_at=checked_at,
        )
        return {"moved": True, "target": target}


tracker = AstroTracker()


# ---------------------------------------------------------- admin helpers


def clean_settings(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Validate sun-tracking settings from the admin page."""
    if not isinstance(payload, dict):
        raise AstroConfigError("Settings must be an object")

    def number(value, name, low=None, high=None, allow_empty=False):
        if allow_empty and (value is None or value == ""):
            return None
        try:
            result = float(value)
        except (TypeError, ValueError) as exc:
            raise AstroConfigError(f"{name} must be a number") from exc
        if not math.isfinite(result):
            raise AstroConfigError(f"{name} must be a number")
        if low is not None and result < low or high is not None and result > high:
            raise AstroConfigError(f"{name} must be between {low:g} and {high:g}")
        return result

    out: Dict[str, Any] = {
        "enabled": _bool(payload.get("enabled"), False),
        "moonrise": _bool(payload.get("moonrise"), True),
        "move_interval_s": int(
            number(payload.get("move_interval_s", 300), "Move interval", 60, 3600)
        ),
        "manual_hold_s": int(
            number(
                payload.get("manual_hold_s", DEFAULT_MANUAL_HOLD_S),
                "Wait after manual control",
                0,
                86400,
            )
        ),
        "moonrise_before_min": number(
            payload.get("moonrise_before_min", DEFAULT_MOONRISE_BEFORE_MIN),
            "Minutes before moonrise",
            0,
            120,
        ),
        "moonrise_after_min": number(
            payload.get("moonrise_after_min", DEFAULT_MOONRISE_AFTER_MIN),
            "Minutes after moonrise",
            1,
            240,
        ),
    }
    low = number(payload.get("azimuth_min"), "Bearing limit start", 0, 360, True)
    high = number(payload.get("azimuth_max"), "Bearing limit end", 0, 360, True)
    if (low is None) != (high is None):
        raise AstroConfigError("Set both bearing limits or neither")
    if low is not None:
        out["azimuth_min"], out["azimuth_max"] = low % 360, high % 360

    framing = {}
    for kind in TARGET_KINDS:
        item = (payload.get("framing") or {}).get(kind)
        if not isinstance(item, dict):
            continue
        tilt = number(item.get("tilt"), f"{kind} tilt", -1, 1, True)
        zoom = number(item.get("zoom"), f"{kind} zoom", 0, 1, True)
        if tilt is None and zoom is None:
            continue
        if tilt is None or zoom is None:
            raise AstroConfigError(f"Set both tilt and zoom for {kind}")
        framing[kind] = {"tilt": tilt, "zoom": zoom}
    out["framing"] = framing

    points = []
    for index, point in enumerate(
        ((payload.get("calibration") or {}).get("points")) or []
    ):
        if not isinstance(point, dict):
            raise AstroConfigError(f"Calibration point {index + 1} is invalid")
        points.append(
            {
                "label": str(point.get("label") or "")[:80],
                "azimuth": number(
                    point.get("azimuth"), f"Point {index + 1} bearing", 0, 360
                )
                % 360,
                "pan": number(point.get("pan"), f"Point {index + 1} pan", -1, 1),
            }
        )
    out["calibration"] = {"points": points}
    if out["enabled"]:
        camera_model(out)  # raises if fewer than two usable points
        for kind in ("sunrise", "sunset"):
            if not isinstance(framing.get(kind), dict):
                raise AstroConfigError(
                    f"Set a tilt and zoom for {kind} before turning tracking on"
                    " (or untick it to save the calibration on its own)"
                )
    return out


def describe_camera(
    camera_config: Dict[str, Any], tz, now: datetime | None = None
) -> Dict[str, Any]:
    """Everything the admin page shows for one camera."""
    now = now or datetime.now(timezone.utc)
    astro = _astro_config(camera_config)
    info: Dict[str, Any] = {"settings": astro}
    try:
        lat, lon = float(camera_config["lat"]), float(camera_config["lon"])
        info["lat"], info["lon"] = lat, lon
    except (KeyError, TypeError, ValueError):
        info["error"] = "Set the camera's latitude and longitude first."
        return info
    try:
        info["fit"] = camera_model(astro)
    except AstroConfigError as exc:
        info["fit_error"] = str(exc)
    schedule = build_schedule(
        lat,
        lon,
        tz,
        now,
        moonrise_enabled=_bool(astro.get("moonrise"), True),
        moonrise_before_min=float(
            astro.get("moonrise_before_min", DEFAULT_MOONRISE_BEFORE_MIN)
        ),
        moonrise_after_min=float(
            astro.get("moonrise_after_min", DEFAULT_MOONRISE_AFTER_MIN)
        ),
    )
    today = now.astimezone(tz).date().isoformat()

    def iso(value):
        return value.isoformat() if isinstance(value, datetime) else value

    info["today"] = {
        key: (round(value, 1) if isinstance(value, float) else iso(value))
        for key, value in next(
            (day for day in schedule["days"] if day["date"] == today), {}
        ).items()
    }
    info["moonrises"] = [
        entry for entry in schedule["moonrises"] if entry["moonrise"] >= now.isoformat()
    ][:2]
    info["upcoming"] = [
        segment.as_dict() for segment in schedule["segments"] if segment.end > now
    ][:6]
    try:
        info["target"] = desired_position(camera_config, now, tz, schedule)
    except AstroConfigError as exc:
        info["target_error"] = str(exc)
    return info
