"""날씨를 받아 오는 일입니다. Open-Meteo 를 씁니다.

API 키가 필요 없고 표준 라이브러리의 ``urllib`` 만으로 부를 수 있습니다.
기본 위치는 서울입니다. 환경설정에서 도시 이름으로 고르며, 고른 곳의 좌표가
``config.json`` 의 ``latitude`` 와 ``longitude`` 에 함께 적힙니다.

받아 오지 못해도 앱은 그대로 돌아갑니다. 같은 좌표에서 받은 마지막 값이
있으면 그것을 보이고, 없으면 연결 중인지 실패했는지만 적습니다.
녹화 중에는 부르지 않습니다.
"""

import json
import math
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

from .paths import detail, log

API_URL = "https://api.open-meteo.com/v1/forecast"
# 도시 이름을 좌표로 바꾸는 곳입니다. 날씨와 마찬가지로 키가 필요 없습니다.
GEOCODE_URL = "https://geocoding-api.open-meteo.com/v1/search"
TIMEOUT = 8.0
USER_AGENT = "ShadowPlayNotifier"
# 한 시간마다 받으므로 한 시간 반이 지나도 새 값이 없으면 정시 갱신을 놓친
# 것입니다. 그때부터는 몇 시간 전 날씨인지 함께 적습니다.
STALE_AFTER = 5400.0
# 이보다 오래된 날씨는 지금과 너무 달라 보이지 않습니다.
EXPIRE_AFTER = 6 * 3600.0

# 기상청과 같은 WMO 코드입니다. 아이콘 이름과 한국어 표현을 함께 둡니다.
WMO = {
    0: ("sunny", "맑음"),
    1: ("sunny", "대체로 맑음"),
    2: ("partly_cloudy", "구름 조금"),
    3: ("cloudy", "흐림"),
    45: ("fog", "안개"),
    48: ("fog", "서리 안개"),
    51: ("drizzle", "약한 이슬비"),
    53: ("drizzle", "이슬비"),
    55: ("drizzle", "짙은 이슬비"),
    56: ("rain_snow", "어는 이슬비"),
    57: ("rain_snow", "짙게 어는 이슬비"),
    61: ("rain", "약한 비"),
    63: ("rain", "비"),
    65: ("rain", "강한 비"),
    66: ("rain_snow", "어는 비"),
    67: ("rain_snow", "강하게 어는 비"),
    71: ("snow", "약한 눈"),
    73: ("snow", "눈"),
    75: ("snow", "강한 눈"),
    77: ("snowflake", "싸락눈"),
    80: ("showers", "약한 소나기"),
    81: ("showers", "소나기"),
    82: ("showers", "강한 소나기"),
    85: ("snow_showers", "소낙눈"),
    86: ("snow_showers", "강한 소낙눈"),
    95: ("thunder", "뇌우"),
    96: ("thunder", "우박 동반 뇌우"),
    99: ("thunder", "강한 우박 뇌우"),
}

# 하늘 그림을 고를 때 쓰는 묶음입니다.
SKY_GROUP = {
    "sunny": "clear", "partly_cloudy": "cloudy", "cloudy": "cloudy",
    "fog": "fog", "drizzle": "rain", "rain": "rain", "showers": "rain",
    "rain_snow": "snow", "snow": "snow", "snowflake": "snow",
    "snow_showers": "snow", "thunder": "storm",
}


@dataclass
class Weather:
    """화면에 그대로 올릴 수 있는 날씨입니다."""

    ok: bool = False
    temp: float = None
    feels: float = None
    humidity: int = None
    code: int = None
    tmax: float = None
    tmin: float = None
    precip: int = None      # 지금 시각의 강수 확률
    precip_max: int = None  # 오늘 가장 높은 강수 확률
    is_day: bool = True
    # 받은 때의 ``time.monotonic()`` 입니다. Windows 시각을 바꿔도 날씨의 나이가
    # 거꾸로 가지 않습니다. 0 이면 언제 받았는지 모르는 값으로 보고 나이를 따지지
    # 않습니다.
    updated_at: float = 0.0

    def age(self, now=None):
        """받은 지 몇 초 지났는지 돌려줍니다."""
        if not self.updated_at:
            return 0.0
        now = time.monotonic() if now is None else now
        return max(0.0, now - self.updated_at)

    @property
    def icon(self):
        return WMO.get(self.code, ("cloudy", ""))[0]

    @property
    def text(self):
        return WMO.get(self.code, ("cloudy", "—"))[1]

    @property
    def sky(self):
        return SKY_GROUP.get(self.icon, "cloudy")


def fetch(latitude, longitude, context=None):
    """지금 날씨를 한 번 받아 옵니다. 실패하면 ``ok`` 가 False 입니다."""
    query = urllib.parse.urlencode({
        "latitude": "%.4f" % latitude,
        "longitude": "%.4f" % longitude,
        "current": "temperature_2m,relative_humidity_2m,apparent_temperature,"
                   "weather_code,is_day",
        # 강수 확률은 시간별 값에만 있어서 지금 한 시간치를 함께 받습니다.
        "hourly": "precipitation_probability",
        "daily": "temperature_2m_max,temperature_2m_min,"
                 "precipitation_probability_max",
        "timezone": "auto",
        "forecast_days": "1",
        "forecast_hours": "1",
    })
    request = urllib.request.Request(API_URL + "?" + query,
                                     headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT,
                                    context=context) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, ValueError, OSError, TimeoutError) as exc:
        detail("[날씨] 받아 오지 못했습니다: %s" % exc)
        return Weather()
    try:
        return _parse(body)
    except (KeyError, TypeError, IndexError, AttributeError, ValueError) as exc:
        log("[날씨] 응답을 읽지 못했습니다: %s" % exc)
        return Weather()


def _number(value, low, high):
    """범위 안의 유한한 수만 받고, 나머지는 None 으로 돌려줍니다."""
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value) or not low <= value <= high):
        return None
    return value


def _first(values):
    """시간별·일별 값 목록의 첫 칸입니다. 목록이 아니면 None 입니다."""
    if isinstance(values, (list, tuple)) and values:
        return values[0]
    return None


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _parse(body):
    """응답을 :class:`Weather` 로 옮깁니다.

    기온이 없거나 올바르지 않으면 ValueError 를 내 다시 받게 합니다. 기온 밖의
    값은 하나하나 확인해 올바른 것만 남기고 나머지는 None 으로 둡니다. 예전에는
    습도에 글자가 들어 있는 응답도 그대로 통과해 화면을 그리다 예외가 났습니다.
    """
    cur = body["current"]
    if not isinstance(cur, dict):
        raise ValueError("지금 날씨 항목이 올바르지 않습니다")
    temp = _number(cur.get("temperature_2m"), -100, 100)
    if temp is None:
        raise ValueError("기온 값이 없거나 올바르지 않습니다")
    daily = _mapping(body.get("daily"))
    hourly = _mapping(body.get("hourly"))
    code = _number(cur.get("weather_code"), 0, 99)
    day = _number(cur.get("is_day"), 0, 1)
    return Weather(
        ok=True,
        temp=temp,
        feels=_number(cur.get("apparent_temperature"), -100, 100),
        humidity=_number(cur.get("relative_humidity_2m"), 0, 100),
        code=int(code) if code is not None and code == int(code) else None,
        tmax=_number(_first(daily.get("temperature_2m_max")), -100, 100),
        tmin=_number(_first(daily.get("temperature_2m_min")), -100, 100),
        precip=_number(_first(hourly.get("precipitation_probability")), 0, 100),
        precip_max=_number(_first(daily.get("precipitation_probability_max")),
                           0, 100),
        is_day=True if day is None else bool(day),
        updated_at=time.monotonic(),
    )


def condition(current, failures=0, now=None):
    """화면에 올릴 날씨의 상태와 나이(초)를 정합니다.

    ``"ok"`` 는 새 값, ``"stale"`` 은 정시 갱신을 놓쳐 오래된 값, ``"failed"`` 는
    받은 값 없이 조회에 실패한 때, ``"connecting"`` 은 아직 첫 조회를 기다리는
    때입니다. :data:`EXPIRE_AFTER` 보다 오래된 값은 없는 것으로 봅니다.
    """
    if current is not None and current.ok and current.temp is not None:
        age = current.age(now)
        if age < STALE_AFTER:
            return "ok", age
        if age < EXPIRE_AFTER:
            return "stale", age
    return ("failed" if failures else "connecting"), 0.0


# 좌표마다 마지막으로 받은 정상 값입니다. 녹화를 마치거나 트레이에서 꺼낼 때
# 감시 스레드를 새로 세우는데, 그때 연결 중으로 돌아가지 않고 이 값을 곧바로
# 보입니다. 메모리에만 두며 다른 도시의 값은 쓰지 않습니다.
_last = {}
_last_lock = threading.Lock()


def _place_key(latitude, longitude):
    # 조회와 같은 소수 넷째 자리까지 봅니다.
    return "%.4f,%.4f" % (latitude, longitude)


def remember(latitude, longitude, current):
    if current.ok:
        with _last_lock:
            _last[_place_key(latitude, longitude)] = current


def recall(latitude, longitude):
    with _last_lock:
        return _last.get(_place_key(latitude, longitude))


def geocode(name, limit=8, context=None):
    """도시 이름의 앞글자로 후보를 찾습니다.

    ``[(이름, 나라, 위도, 경도, 지역), ...]`` 를 돌려주며, 받아 오지 못하면 빈
    목록입니다. 지역은 주·도 같은 행정 구역 이름으로, 미국의 여러 ``Portland``
    처럼 이름이 같은 도시를 가릴 때 씁니다. 환경설정에서 글자를 칠 때마다
    부르므로 실패해도 조용히 넘어가고, 대신 :mod:`component.cities` 의 목록이
    후보를 채웁니다.
    """
    text = (name or "").strip()
    if len(text) < 2:
        return []
    query = urllib.parse.urlencode({
        "name": text, "count": max(1, min(20, limit)),
        "language": "en", "format": "json",
    })
    request = urllib.request.Request(GEOCODE_URL + "?" + query,
                                     headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT,
                                    context=context) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, ValueError, OSError, TimeoutError) as exc:
        detail("[날씨] 도시를 찾지 못했습니다: %s" % exc)
        return []
    found = []
    rows = _mapping(body).get("results")
    for row in (rows if isinstance(rows, list) else []):
        try:
            latitude = _number(float(row["latitude"]), -90, 90)
            longitude = _number(float(row["longitude"]), -180, 180)
            if latitude is None or longitude is None:
                continue
            found.append((str(row["name"]), str(row.get("country") or ""),
                          latitude, longitude, str(row.get("admin1") or "")))
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
    return found


class WeatherWatch(threading.Thread):
    """날씨를 주기적으로 받아 두는 스레드입니다.

    한 시간에 한 번이면 충분합니다. 기온과 하늘 상태가 그보다 자주 바뀌지
    않고, 상시 표시 화면이라 조회를 자주 할 이유도 없습니다.

    화면 쪽에서는 :attr:`current` 와 :attr:`version`, :attr:`failures` 만 읽고
    :func:`condition` 으로 상태를 정합니다. :attr:`version` 은 새 값을 받을
    때마다, :attr:`failures` 는 연달아 실패할 때마다 하나씩 늘어납니다.

    같은 좌표에서 받아 둔 값이 있으면 그 값으로 시작하고, 그 값이 한 시간이
    채 안 됐으면 남은 시간만큼 기다렸다가 받습니다. 녹화를 자주 해도 조회가
    늘지 않습니다.
    """

    def __init__(self, latitude, longitude, interval=3600.0):
        super().__init__(name="weather", daemon=True)
        self.latitude = latitude
        self.longitude = longitude
        self.interval = max(120.0, float(interval))
        kept = recall(latitude, longitude)
        self.current = kept or Weather()
        self.version = 1 if kept else 0
        self.failures = 0
        self.stop_event = threading.Event()
        self._ssl = ssl.create_default_context()

    def run(self):
        fresh_for = (self.interval - self.current.age()
                     if self.current.ok and self.current.updated_at else 0.0)
        if fresh_for > 0 and self.stop_event.wait(fresh_for):
            return
        fails = 0
        while not self.stop_event.is_set():
            got = fetch(self.latitude, self.longitude, self._ssl)
            if got.ok:
                fails = 0
                remember(self.latitude, self.longitude, got)
                # 값을 먼저 바꾸고 실패 수를 지웁니다. 화면이 그 사이를 읽어도
                # 새 값이 있으면 실패 수를 보지 않습니다.
                self.current = got
                self.failures = 0
                self.version += 1
                detail("[날씨] %s %.1f℃ 습도 %s%% 강수 %s%%"
                    % (got.text, got.temp, got.humidity, got.precip))
                wait = self.interval
            else:
                self.failures += 1
                # 실패가 이어지면 간격을 늘려 가며 기다립니다.
                fails = min(fails + 1, 5)
                wait = min(self.interval, 30.0 * (2 ** (fails - 1)))
            self.stop_event.wait(wait)

    def stop(self):
        self.stop_event.set()


# 달이 한 번 차고 기우는 데 걸리는 시간(삭망월)입니다.
SYNODIC_MONTH = 29.530588853 * 86400.0
# 2000년 1월 6일 18시 14분(UTC)이 삭이었습니다. 여기서부터 셉니다.
KNOWN_NEW_MOON = 947182440.0


def moon_phase(when=None):
    """달의 위상을 0~1 로 돌려줍니다.

    0 은 삭, 0.25 는 상현, 0.5 는 보름, 0.75 는 하현입니다. 날짜만으로 셈하는
    간단한 계산이라 하루 안쪽의 오차가 있지만, 모양을 알아보는 데는 넉넉합니다.
    """
    now = time.time() if when is None else when
    return ((now - KNOWN_NEW_MOON) % SYNODIC_MONTH) / SYNODIC_MONTH
