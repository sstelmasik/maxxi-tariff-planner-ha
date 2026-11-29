"""Conservative nighttime classification, not a PV observation."""

import math
from datetime import timedelta

from .errors import ValidationError
from .load_model import _number, _utc

NIGHT_THRESHOLD_DEGREES = -2.0
ALTITUDE_MARGIN_DEGREES = 0.26
SUNRISE_SUNSET_ELEVATION_DEGREES = -0.833
SITE_SHADING_WINDOW_MINUTES = 60


def _solar_elevation(stamp, latitude, longitude):
    """NOAA Julian-century equations; geometric elevation without refraction."""
    century = (stamp.timestamp() / 86400 + 2440587.5 - 2451545) / 36525
    longitude_mean = (280.46646 + century * (36000.76983 + century * .0003032)) % 360
    anomaly = math.radians(357.52911 + century * (35999.05029 - .0001537 * century))
    eccentricity = .016708634 - century * (.000042037 + .0000001267 * century)
    center = (
        math.sin(anomaly) * (1.914602 - century * (.004817 + .000014 * century))
        + math.sin(2 * anomaly) * (.019993 - .000101 * century)
        + math.sin(3 * anomaly) * .000289
    )
    omega = math.radians(125.04 - 1934.136 * century)
    apparent = math.radians(longitude_mean + center - .00569 - .00478 * math.sin(omega))
    obliquity = math.radians(
        23 + (26 + (21.448 - century * (46.815 + century * (.00059 - .001813 * century))) / 60) / 60
        + .00256 * math.cos(omega)
    )
    declination = math.asin(math.sin(obliquity) * math.sin(apparent))
    y = math.tan(obliquity / 2) ** 2
    mean = math.radians(longitude_mean)
    equation_minutes = 4 * math.degrees(
        y * math.sin(2 * mean) - 2 * eccentricity * math.sin(anomaly)
        + 4 * eccentricity * y * math.sin(anomaly) * math.cos(2 * mean)
        - .5 * y * y * math.sin(4 * mean)
        - 1.25 * eccentricity * eccentricity * math.sin(2 * anomaly)
    )
    minutes = stamp.hour * 60 + stamp.minute + stamp.second / 60 + stamp.microsecond / 60000000
    hour_angle = math.radians(((minutes + equation_minutes + 4 * longitude) % 1440) / 4 - 180)
    latitude = math.radians(latitude)
    sine = (
        math.sin(latitude) * math.sin(declination)
        + math.cos(latitude) * math.cos(declination) * math.cos(hour_angle)
    )
    return math.degrees(math.asin(max(-1, min(1, sine))))


def modeled_night_hours(start, end, configuration):
    """Return only full UTC hours safely below the acknowledged night threshold."""
    return _modeled_night_periods(start, end, configuration, 60)


def modeled_night_quarters(start, end, configuration):
    """Return only full UTC quarters safely below the acknowledged night threshold."""
    return _modeled_night_periods(start, end, configuration, 15)


def _period_site(start, end, configuration, minutes):
    if (
        start.minute % minutes or start.second or start.microsecond
        or end.minute % minutes or end.second or end.microsecond
        or not timedelta(0) < end - start <= timedelta(hours=48)
        or not 2000 <= start.year <= end.year <= 2099
    ):
        return None, "unsupported_time_range"
    if type(configuration) is not dict:
        return None, "unavailable_site_coordinates"
    try:
        latitude = _number(configuration.get("latitude"), minimum=-60, maximum=60)
        longitude = _number(configuration.get("longitude"), minimum=-180, maximum=180)
    except ValidationError:
        return None, "unavailable_site_coordinates"
    return (latitude, longitude), "available"


def _modeled_night_periods(start, end, configuration, minutes):
    start, end = _utc(start), _utc(end)
    site, status = _period_site(start, end, configuration, minutes)
    if site is None:
        return set(), status
    result = set()
    cursor = start
    period = timedelta(minutes=minutes)
    while cursor < end:
        maximum = max(
            _solar_elevation(cursor + timedelta(minutes=minute), *site)
            for minute in range(minutes + 1)
        )
        if maximum + ALTITUDE_MARGIN_DEGREES <= NIGHT_THRESHOLD_DEGREES:
            result.add(cursor)
        cursor += period
    return result, "available"


def site_shading_quarters(start, end, configuration):
    """Return complete UTC quarters within the assumed sunrise/sunset windows."""
    start, end = _utc(start), _utc(end)
    site, status = _period_site(start, end, configuration, 15)
    if site is None:
        return set(), status
    quarter = timedelta(minutes=15)
    minute = timedelta(minutes=1)
    window = timedelta(minutes=SITE_SHADING_WINDOW_MINUTES)
    cursor, stop = start - window, end + window
    if not 2000 <= cursor.year <= stop.year <= 2099:
        return set(), "unsupported_time_range"
    windows = []
    above = _solar_elevation(cursor, *site) >= SUNRISE_SUNSET_ELEVATION_DEGREES
    while cursor < stop:
        following = cursor + minute
        next_above = _solar_elevation(following, *site) >= SUNRISE_SUNSET_ELEVATION_DEGREES
        if above != next_above:
            # Use only times inside the window for either end of the crossing bracket.
            windows.append((following - window, cursor + window))
        cursor, above = following, next_above
    starts = (start + index * quarter for index in range((end - start) // quarter))
    return {
        stamp for stamp in starts
        if any(first <= stamp and stamp + quarter <= last for first, last in windows)
    }, "available"
