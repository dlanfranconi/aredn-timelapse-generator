"""Keep PTZ cameras in color around sunrise and sunset and during launches.

Cameras opt in with ``ptz.color_hours``. Outside those hours the camera's own
light sensor decides (ONVIF ``AUTO``).
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any, Callable, Dict

from astral import Observer
from astral.sun import sunrise, sunset

logger = logging.getLogger(__name__)

# Sent again now and then because a rebooted camera forgets the setting.
RESEND_AFTER = timedelta(hours=1)
# The K7AZ cameras switch ON to OFF by themselves at dusk, so color is sent
# again every minute.
RESEND_ON_AFTER = timedelta(minutes=1)
RETRY_AFTER = timedelta(minutes=5)


def color_hours_enabled(camera_config: Dict[str, Any]) -> bool:
    ptz = camera_config.get("ptz")
    return bool(
        isinstance(ptz, dict)
        and ptz.get("enabled")
        and isinstance(ptz.get("color_hours"), dict)
        and not camera_config.get("disabled")
        and camera_config.get("maintenance") is not True
    )


def in_color_hours(camera_config: Dict[str, Any], now: datetime) -> bool:
    hours = camera_config["ptz"]["color_hours"]
    before = timedelta(minutes=float(hours.get("before_sunrise_min", 60)))
    after = timedelta(minutes=float(hours.get("after_sunset_min", 60)))
    observer = Observer(float(camera_config["lat"]), float(camera_config["lon"]))
    for offset in (-1, 0, 1):
        day = now.date() + timedelta(days=offset)
        rise = sunrise(observer, day, tzinfo=now.tzinfo)
        down = sunset(observer, day, tzinfo=now.tzinfo)
        if down < rise:  # now's timezone is far from the camera's own
            down = sunset(observer, day + timedelta(days=1), tzinfo=now.tzinfo)
        if rise - before <= now <= down + after:
            return True
    return False


class ColorKeeper:
    def __init__(self):
        # camera name -> (mode last sent, when to send it again)
        self._sent: Dict[str, tuple[str, datetime]] = {}

    def tick(
        self,
        cameras: Dict[str, Any],
        launch_cameras: set,
        set_filter: Callable[[Dict[str, Any], str], Any],
        now: datetime,
    ) -> None:
        names = [
            name
            for name, config in cameras.items()
            if isinstance(config, dict) and color_hours_enabled(config)
        ]
        # Launch cameras first: an offline camera can take a while to time out.
        for name in sorted(names, key=lambda name: name not in launch_cameras):
            sent_mode, next_at = self._sent.get(name, (None, now))
            if sent_mode == "" and now < next_at:
                continue  # bad settings: don't repeat the warning every tick
            mode = ""
            try:
                color = name in launch_cameras or in_color_hours(cameras[name], now)
                mode = "ON" if color else "AUTO"
                if mode == sent_mode and now < next_at:
                    continue
                set_filter(cameras[name], mode)
                if mode != sent_mode:
                    logger.info("%s: IR cut filter set to %s", name, mode)
                resend = RESEND_ON_AFTER if mode == "ON" else RESEND_AFTER
                self._sent[name] = (mode, now + resend)
            except Exception as exc:
                logger.warning("%s: could not set the color mode: %s", name, exc)
                # No faster retries during a launch: each one holds the camera's
                # ONVIF lock, which the preset move needs.
                self._sent[name] = (mode, now + RETRY_AFTER)


keeper = ColorKeeper()
