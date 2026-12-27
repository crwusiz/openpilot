import json
import math
import threading
import time
from dataclasses import dataclass
from http.client import HTTPException
from urllib.parse import urlencode
from urllib.request import urlopen


@dataclass(frozen=True, slots=True)
class WeatherConfig:
  refresh_s: float = 600.0
  retry_s: float = 120.0
  max_age_s: float = 3600.0
  request_timeout_s: float = 5.0
  max_response_bytes: int = 64 * 1024
  coordinate_decimals: int = 2
  nearby_degrees: float = 0.05
  min_temperature_c: int = -100
  max_temperature_c: int = 100
  max_weather_code: int = 99
  forecast_url: str = 'https://api.open-meteo.com/v1/forecast'
  air_quality_url: str = 'https://air-quality-api.open-meteo.com/v1/air-quality'
  dust_thresholds: tuple[tuple[str, tuple[int, ...]], ...] = (('pm10', (30, 80, 150)), ('pm2_5', (15, 35, 75)))


WEATHER = WeatherConfig()


def _number(value):
  return value if type(value) is int or (type(value) is float and math.isfinite(value)) else None


def weather_position(gps):
  if not getattr(gps, 'hasFix', False):
    return None
  latitude = _number(gps.latitude)
  longitude = _number(gps.longitude)
  if latitude is None or longitude is None or not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
    return None
  # Weather needs an approximate location, so keep and send only two decimal places.
  return round(latitude, WEATHER.coordinate_decimals), round(longitude, WEATHER.coordinate_decimals)


def _section(response, key):
  section = response.get(key) if isinstance(response, dict) else None
  return section if isinstance(section, dict) else {}


def _temperature(value):
  value = _number(value)
  return value if value is not None and WEATHER.min_temperature_c <= value <= WEATHER.max_temperature_c else None


def _daily_temperature(data, key):
  values = data.get(key)
  return _temperature(values[0]) if isinstance(values, list) and values else None


def weather_from_response(forecast, air):
  current = _section(forecast, 'current')
  daily = _section(forecast, 'daily')
  code = current.get('weather_code')
  air_now = _section(air, 'current')
  grades = []
  for pollutant, thresholds in WEATHER.dust_thresholds:
    value = _number(air_now.get(pollutant))
    if value is not None and value >= 0:
      grades.append(sum(value > threshold for threshold in thresholds))

  result = {
    'code': code if type(code) is int and 0 <= code <= WEATHER.max_weather_code else None,
    'temperature_c': _temperature(current.get('temperature_2m')),
    'max_c': _daily_temperature(daily, 'temperature_2m_max'),
    'min_c': _daily_temperature(daily, 'temperature_2m_min'),
    'dust_grade': max(grades, default=None),
  }
  return result if any(value is not None for value in result.values()) else None


def _get_json(url):
  try:
    with urlopen(url, timeout=WEATHER.request_timeout_s) as response:
      data = response.read(WEATHER.max_response_bytes + 1)
      if len(data) > WEATHER.max_response_bytes:
        return None
      result = json.loads(data)
      return result if isinstance(result, dict) else None
  except (HTTPException, OSError, ValueError, RecursionError):
    return None


def _nearby(position, other):
  return other is not None and all(abs(a - b) < WEATHER.nearby_degrees for a, b in zip(position, other, strict=True))


class ParkWeather:
  def __init__(self, last_position):
    self._last_position = last_position
    self._lock = threading.Lock()
    self._in_flight = False
    self._next_fetch = 0.0
    self._attempt_position = None
    self._sample_at = 0.0
    self._sample = None
    self._sample_position = None

  def snapshot(self, position):
    now = time.monotonic()
    with self._lock:
      new_position = position is not None and not _nearby(position, self._attempt_position)
      if not self._in_flight and (now >= self._next_fetch or new_position):
        self._in_flight = True
        try:
          threading.Thread(target=self._fetch, args=(position,), daemon=True, name='cluster-park-weather').start()
        except RuntimeError:
          self._in_flight = False
          self._attempt_position = position
          self._next_fetch = now + WEATHER.retry_s
      nearby = position is None or _nearby(position, self._sample_position)
      return self._sample if nearby and now - self._sample_at <= WEATHER.max_age_s else None

  def _fetch(self, position):
    sample = None
    try:
      position = position or self._last_position()
      if position is None:
        return
      latitude, longitude = position
      coordinates = {'latitude': f'{latitude:.{WEATHER.coordinate_decimals}f}', 'longitude': f'{longitude:.{WEATHER.coordinate_decimals}f}'}
      forecast_query = urlencode({**coordinates, 'timezone': 'auto', 'forecast_days': 1,
                                  'current': 'temperature_2m,weather_code',
                                  'daily': 'temperature_2m_max,temperature_2m_min'})
      air_query = urlencode({**coordinates, 'current': 'pm10,pm2_5'})
      forecast = _get_json(f'{WEATHER.forecast_url}?{forecast_query}')
      air = _get_json(f'{WEATHER.air_quality_url}?{air_query}')
      sample = weather_from_response(forecast, air)
    finally:
      with self._lock:
        now = time.monotonic()
        if sample is not None:
          self._sample, self._sample_at, self._sample_position = sample, now, position
        complete = sample is not None and all(value is not None for value in sample.values())
        self._next_fetch = now + (WEATHER.refresh_s if complete else WEATHER.retry_s)
        self._attempt_position = position
        self._in_flight = False
