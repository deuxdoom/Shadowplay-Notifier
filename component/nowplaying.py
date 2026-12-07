"""지금 재생 중인 곡을 알아내는 일입니다.

Spotify 창 제목에서 "아티스트 - 곡" 을 읽습니다. 로그인도 토큰도 필요 없고,
창이 트레이에 내려가 있어도 제목은 남아 있어서 그대로 읽힙니다.

앨범 커버는 세 곳을 차례로 찾습니다. 모두 인증이 필요 없습니다.

1. iTunes 공개 검색 (기본 창고, 안 나오면 일본 창고). 창 제목이
   「スピッツ - Chicchana Muteki」 처럼 일본어와 로마자를 섞어 어느 창고의
   표기와도 맞지 않으면, 검색에 나온 곡을 곡 ID 로 다른 창고에서 다시 받아
   일본어 표기와 로마자 표기를 함께 대조합니다.
2. Deezer 공개 검색
3. Spotify 가 재생하려고 이미 받아 둔 그림

갓 나온 곡은 iTunes 와 Deezer 의 검색에 며칠 늦게 오릅니다. 그동안에도 커버가
비지 않도록 마지막에 Spotify 가 받아 둔 그림을 찾아봅니다. 지금 듣고 있는 곡의
커버이므로 가장 정확하지만, 곡이 바뀐 무렵에 새로 받은 것만 알아볼 수 있습니다.

곡이 바뀔 때만 한 번 찾고, 받아 둔 그림은 한 장만 들고 있다가 다음 곡에서
갈아 끼웁니다. 저장하거나 쌓아 두지 않습니다.

네트워크가 없거나 어디에서도 찾지 못하면 곡 이름만 나옵니다.
"""

import ctypes
import difflib
import json
import os
import re
import ssl
import struct
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from ctypes import byref, wintypes
from dataclasses import dataclass, field

from . import imaging
from .paths import detail, log

PLAYER_EXE = "spotify.exe"
PLAYER_CLASS = "Chrome_WidgetWin_1"
# 재생 중이 아닐 때 창 제목에 그대로 남는 문구들입니다.
IDLE_TITLES = ("spotify", "spotify premium", "spotify free", "광고")

SEARCH_URL = "https://itunes.apple.com/search"
LOOKUP_URL = "https://itunes.apple.com/lookup"
DEEZER_URL = "https://api.deezer.com/search"
# Spotify 가 재생하려고 받아 둔 그림이 쌓이는 곳입니다.
SPOTIFY_CACHE = os.path.join(os.environ.get("LOCALAPPDATA", ""), "Spotify", "Data")
# 앨범 커버로 볼 가장 작은 크기입니다. 이보다 작으면 목록용 썸네일입니다.
MIN_COVER_PX = 240
# 로컬 캐시에는 곡 식별 정보가 없습니다. 검색으로 확인하지 못한 신곡에 한해,
# 곡 전환 직후 생긴 정사각형 그림이 하나뿐일 때만 마지막 수단으로 씁니다.
CACHE_BEFORE = 5.0
CACHE_WINDOW = 20.0
# 찾아볼 창고 차례입니다. None 은 기본(미국) 창고입니다. 한국 창고는
# 음원이 거의 없어서 넣지 않습니다.
STORES = (None, "JP")
COVER_SIZE = "600x600bb"
USER_AGENT = "ShadowPlayNotifier"
TIMEOUT = 6.0

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.QueryFullProcessImageNameW.argtypes = [
    wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)


@dataclass
class Track:
    """화면에 그대로 올릴 수 있는 곡 정보입니다."""

    artist: str = ""
    title: str = ""
    album: str = ""
    cover: bytes | None = field(default=None, repr=False)
    accent: tuple | None = None

    @property
    def key(self):
        return (self.artist, self.title)

    def is_playing(self):
        return bool(self.title)


_exe_cache = {}


def _exe_name(pid):
    """프로세스 실행 파일 이름을 소문자로 돌려줍니다."""
    if pid in _exe_cache:
        return _exe_cache[pid]
    name = ""
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if handle:
        try:
            size = wintypes.DWORD(260)
            buf = ctypes.create_unicode_buffer(size.value)
            if kernel32.QueryFullProcessImageNameW(handle, 0, buf, byref(size)):
                name = buf.value.rsplit("\\", 1)[-1].lower()
        finally:
            kernel32.CloseHandle(handle)
    if len(_exe_cache) > 256:
        _exe_cache.clear()
    _exe_cache[pid] = name
    return name


def read_title():
    """Spotify 창 제목을 읽습니다. 없으면 빈 문자열입니다."""
    found = []

    def on_window(hwnd, _):
        cls = ctypes.create_unicode_buffer(64)
        user32.GetClassNameW(hwnd, cls, 64)
        if cls.value != PLAYER_CLASS:
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if not length:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value.strip()
        if not title:
            return True
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, byref(pid))
        if _exe_name(pid.value) == PLAYER_EXE:
            found.append(title)
            return False
        return True

    try:
        user32.EnumWindows(WNDENUMPROC(on_window), 0)
    except Exception as exc:
        log("[음악] 창 목록을 읽지 못했습니다: %s" % exc)
        return ""
    return found[0] if found else ""


def parse_title(title):
    """"아티스트 - 곡" 을 나눕니다. 재생 중이 아니면 빈 값입니다."""
    if not title or title.strip().lower() in IDLE_TITLES:
        return "", ""
    if " - " not in title:
        return "", ""
    artist, _, name = title.partition(" - ")
    return artist.strip(), name.strip()


def _get(url, context):
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=TIMEOUT, context=context) as resp:
        return resp.read()


def _search(artist, title, country, context):
    params = {"term": "%s %s" % (artist, title),
              "media": "music", "entity": "song", "limit": 10}
    if country:
        params["country"] = country
    url = SEARCH_URL + "?" + urllib.parse.urlencode(params)
    body = json.loads(_get(url, context).decode("utf-8"))
    return body.get("results") or []


def _lookup(track_ids, country, context):
    """곡 ID 로 한 창고에 적힌 이름을 받습니다. 여러 곡을 한 번에 묻습니다."""
    params = {"id": ",".join(str(value) for value in track_ids)}
    if country:
        params["country"] = country
    url = LOOKUP_URL + "?" + urllib.parse.urlencode(params)
    body = json.loads(_get(url, context).decode("utf-8"))
    return body.get("results") or []


def _normalized(text):
    """검색 서비스마다 다른 공백·기호·대소문자를 비교 가능한 꼴로 만듭니다."""
    value = unicodedata.normalize("NFKC", str(text or "")).casefold()
    value = re.sub(r"[\(\[（【](?:feat\.?|ft\.?|with)\b.*?[\)\]）】]", "", value)
    return "".join(char for char in value if char.isalnum())


def _similarity(expected, actual):
    left, right = _normalized(expected), _normalized(actual)
    if not left or not right:
        return 0.0
    if left == right:
        return 1.0
    if min(len(left), len(right)) >= 4 and (left in right or right in left):
        return 0.92 * min(len(left), len(right)) / max(len(left), len(right)) + 0.08
    return difflib.SequenceMatcher(None, left, right).ratio()


def _closest(expected, actual):
    """이름이 여러 말로 적혀 있으면 가장 가까운 표기의 점수를 씁니다."""
    names = actual if isinstance(actual, (list, tuple)) else (actual,)
    return max((_similarity(expected, name) for name in names), default=0.0)


def _best_result(items, artist, title, artist_value, title_value):
    """곡명과 아티스트가 모두 맞는 결과만 고릅니다.

    ``artist_value``·``title_value`` 는 이름 하나나, 같은 곡을 여러 말로 적은
    이름 목록을 돌려줍니다.
    """
    best = None
    for item in items:
        title_score = _closest(title, title_value(item))
        artist_score = _closest(artist, artist_value(item))
        score = title_score * 0.72 + artist_score * 0.28
        # 제목이 비슷하다는 이유만으로 다른 아티스트의 동명곡을 쓰지 않습니다.
        if title_score < 0.82 or artist_score < 0.55 or score < 0.80:
            continue
        if best is None or score > best[0]:
            best = (score, item)
    return best[1] if best else None


def _itunes_cover(item, context):
    """iTunes 결과의 커버를 큰 크기로 받습니다. 못 받으면 None 입니다."""
    art = item.get("artworkUrl100") or ""
    if not art:
        return None
    try:
        return _get(art.replace("100x100bb", COVER_SIZE), context)
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        detail("[음악] iTunes 커버를 받지 못했습니다: %s" % exc)
        return None


def _paired_result(found, artist, title, context):
    """창고마다 다른 말로 적힌 같은 곡을 곡 ID 로 짝지어 다시 대조합니다.

    iTunes 는 한 창고 안에서 한 말로만 적습니다. 일본 곡이면 JP 창고는
    「スピッツ - ちっちゃな無敵」, 기본 창고는 「Spitz - Chicchana Muteki」 입니다.
    Spotify 창 제목은 둘을 섞어 「スピッツ - Chicchana Muteki」 로 보여 주기도
    해서, 맞는 곡이 검색에 나와도 어느 창고에서나 아티스트나 곡명 한쪽이
    어긋납니다. 곡 ID 는 창고가 달라도 같으므로 검색에 나온 곡을 다른 창고에서
    다시 받아 로마자 제목을 일본어 제목과 잇고, 아티스트와 곡명을 두 말로 함께
    대조합니다. 문턱값은 그대로라 다른 아티스트의 같은 제목 곡은 여전히
    걸러집니다.

    ``found`` 는 창고별 검색 결과입니다. 새로 검색하지 않고 창고마다 조회를
    한 번까지만 더 합니다.
    """
    groups = {}
    for country, results in found.items():
        for item in results:
            track_id = item.get("trackId")
            if track_id:
                groups.setdefault(track_id, {})[country] = item
    for country in STORES:
        missing = [track_id for track_id, names in groups.items() if country not in names]
        if not missing:
            continue
        try:
            results = _lookup(missing, country, context)
        except (urllib.error.URLError, ValueError, OSError, TimeoutError) as exc:
            detail("[음악] iTunes 곡 조회 실패(%s): %s" % (country or "기본", exc))
            continue
        for item in results:
            names = groups.get(item.get("trackId"))
            if names is not None:
                names[country] = item
    pairs = [list(names.values()) for names in groups.values() if len(names) > 1]
    group = _best_result(pairs, artist, title,
                         lambda items: [item.get("artistName") for item in items],
                         lambda items: [item.get("trackName") for item in items])
    if not group:
        return None
    detail("[음악] 곡 ID 로 다른 표기와 짝지었습니다: %s" % " = ".join(
        "%s - %s" % (item.get("artistName"), item.get("trackName")) for item in group))
    # 앨범 이름은 화면에 나오는 곡 이름과 같은 말로 적힌 쪽에서 가져옵니다.
    return max(group, key=lambda item: _similarity(title, item.get("trackName")))


def lookup_cover(artist, title, context, since=None, wanted=None):
    """검증된 검색 결과를 우선하고 로컬 캐시는 마지막에만 봅니다.

    ``wanted`` 는 아직 이 곡의 커버가 필요한지 답하는 함수입니다. 조회 단계
    사이마다 묻고, 곡이 그새 바뀌었으면 남은 조회를 하지 않고 돌아갑니다.
    """
    wanted = wanted or (lambda: True)
    album = ""
    found = {}
    matched = False
    # 한 창고가 일시적으로 실패해도 다음 창고와 Deezer까지 계속 확인합니다.
    for country in STORES:
        if not wanted():
            return album, None
        try:
            results = _search(artist, title, country, context)
        except (urllib.error.URLError, ValueError, OSError, TimeoutError) as exc:
            detail("[음악] iTunes 검색 실패(%s): %s" % (country or "기본", exc))
            continue
        found[country] = results
        item = _best_result(results, artist, title,
                            lambda value: value.get("artistName"),
                            lambda value: value.get("trackName"))
        if not item:
            continue
        matched = True
        album = item.get("collectionName") or album
        raw = _itunes_cover(item, context)
        if raw:
            return album, raw

    if not wanted():
        return album, None
    # 어느 창고와도 맞지 않았으면 일본어·로마자를 섞은 제목인지 짝지어 봅니다.
    item = None if matched else _paired_result(found, artist, title, context)
    if item:
        album = item.get("collectionName") or album
        raw = _itunes_cover(item, context)
        if raw:
            return album, raw

    if not wanted():
        return album, None
    deezer_album, raw = lookup_deezer(artist, title, context)
    album = album or deezer_album or ""
    if raw:
        return album, raw

    if since is not None and wanted():
        raw = cached_cover(since)
        if raw:
            detail("[음악] 곡 전환 직후의 단일 Spotify 캐시를 썼습니다")
            return album, raw
    return album, None


def lookup_deezer(artist, title, context):
    """Deezer 공개 검색입니다. iTunes 가 비었을 때 씁니다."""
    query = urllib.parse.urlencode({"q": "%s %s" % (artist, title), "limit": 10})
    try:
        body = json.loads(_get(DEEZER_URL + "?" + query, context).decode("utf-8"))
    except (urllib.error.URLError, ValueError, OSError, TimeoutError) as exc:
        detail("[음악] Deezer 를 물어보지 못했습니다: %s" % exc)
        return None, None
    items = body.get("data") or []
    item = _best_result(items, artist, title,
                        lambda value: (value.get("artist") or {}).get("name"),
                        lambda value: value.get("title"))
    if not item:
        return None, None
    album = item.get("album") or {}
    art = album.get("cover_xl") or album.get("cover_big") or album.get("cover_medium")
    if not art:
        return album.get("title") or "", None
    try:
        raw = _get(art, context)
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        detail("[음악] Deezer 커버를 받지 못했습니다: %s" % exc)
        return album.get("title") or "", None
    return album.get("title") or "", raw


def _jpeg_size(path):
    """JPEG 머리만 읽어 크기를 구합니다. 그림 전체를 풀지 않아 빠릅니다."""
    try:
        with open(path, "rb") as fp:
            if fp.read(2) != b"\xff\xd8":
                return None
            while True:
                marker = fp.read(2)
                if len(marker) < 2 or marker[0] != 0xFF:
                    return None
                code = marker[1]
                if code in (0xD8, 0xD9) or 0xD0 <= code <= 0xD7:
                    continue
                head = fp.read(2)
                if len(head) < 2:
                    return None
                length = struct.unpack(">H", head)[0]
                if 0xC0 <= code <= 0xCF and code not in (0xC4, 0xC8, 0xCC):
                    fp.read(1)
                    body = fp.read(4)
                    if len(body) < 4:
                        return None
                    height, width = struct.unpack(">HH", body)
                    return width, height
                fp.seek(length - 2, 1)
    except OSError:
        return None


def cached_cover(since):
    """Spotify 가 방금 받아 둔 앨범 커버를 찾습니다.

    갓 나온 곡은 iTunes 와 Deezer 의 검색에 아직 오르지 않습니다. 그런 곡도
    Spotify 는 재생하려고 커버를 이미 받아 두므로, 곡이 바뀐 무렵에 새로 생긴
    정사각형 그림을 이 곡의 커버로 봅니다.

    ``since`` 는 곡이 바뀐 시각입니다. 그 앞뒤 :data:`CACHE_WINDOW` 초 안에
    받은 것만 봅니다. 예전에 들어 이미 받아 둔 곡은 알아볼 수 없지만, 그런
    곡은 검색으로 찾히므로 여기까지 오지 않습니다.
    """
    if not SPOTIFY_CACHE or not os.path.isdir(SPOTIFY_CACHE):
        return None
    candidates = []
    low, high = since - CACHE_BEFORE, min(time.time(), since + CACHE_WINDOW)
    try:
        for root, _dirs, files in os.walk(SPOTIFY_CACHE):
            for name in files:
                path = os.path.join(root, name)
                try:
                    stat = os.stat(path)
                except OSError:
                    continue
                if stat.st_size < 8192 or stat.st_size > 4_000_000:
                    continue
                if not low <= stat.st_mtime <= high:
                    continue
                size = _jpeg_size(path)
                if not size or size[0] != size[1] or size[0] < MIN_COVER_PX:
                    continue
                candidates.append((abs(stat.st_mtime - since), path))
    except OSError as exc:
        detail("[음악] 받아 둔 그림을 훑지 못했습니다: %s" % exc)
        return None
    # 파일 안에는 곡 ID가 없습니다. 후보가 여러 개면 어느 곡인지 증명할 수
    # 없으므로 빈 커버가 잘못된 커버보다 낫다고 판단해 사용하지 않습니다.
    if len(candidates) != 1:
        if candidates:
            detail("[음악] Spotify 캐시 후보가 %d개라 사용하지 않았습니다"
                   % len(candidates))
        return None
    try:
        with open(candidates[0][1], "rb") as fp:
            return fp.read()
    except OSError:
        return None


class NowPlaying(threading.Thread):
    """곡이 바뀌는지 지켜보고 바뀌면 커버까지 챙겨 놓는 스레드입니다.

    화면 쪽에서는 :attr:`track` 과 :attr:`version` 만 읽으면 됩니다.
    ``version`` 이 달라졌을 때만 화면을 고쳐 그리면 됩니다.

    창 제목은 이 스레드가 1초마다 읽고, 커버는 따로 둔 작업자 하나가 한 곡씩
    찾습니다. 2.7.4 까지는 둘이 한 스레드라, 커버를 찾는 몇 초 동안 다음 곡으로
    넘어가도 제목이 그대로 남았습니다. 작업자는 마지막 곡만 받아 두므로 곡을
    빠르게 넘겨도 조회가 쌓이지 않고, 끝난 조회는 그 곡이 아직 지금 곡일 때만
    화면에 올립니다.
    """

    # 검색으로 커버를 못 찾았을 때 Spotify 캐시를 다시 보는 간격(초)입니다.
    # Spotify 가 커버를 늦게 기록하는 일이 있어 두 번까지만 더 봅니다.
    CACHE_RETRIES = (2.0, 3.0)

    def __init__(self, interval=1.0, want_cover=True):
        super().__init__(name="now-playing", daemon=True)
        self.interval = max(0.5, float(interval))
        self.want_cover = want_cover
        self.track = Track()
        self.version = 0
        self.stop_event = threading.Event()
        self._ssl = ssl.create_default_context()
        # 곡이 바뀔 때마다 하나씩 늘어나는 번호와, 작업자가 맡을 마지막 곡입니다.
        self._lock = threading.Lock()
        self._serial = 0
        self._job = None
        self._wake = threading.Event()
        self._worker = None

    def run(self):
        if self.want_cover:
            self._worker = threading.Thread(target=self._covers,
                                            name="now-playing-cover", daemon=True)
            self._worker.start()
        last_key = None
        try:
            while not self.stop_event.is_set():
                try:
                    artist, title = parse_title(read_title())
                    if (artist, title) != last_key:
                        last_key = (artist, title)
                        self._update(artist, title, time.time())
                except Exception as exc:
                    log("[음악] 곡 정보를 읽다가 멈췄습니다: %s" % exc)
                self.stop_event.wait(self.interval)
        finally:
            self._wake.set()

    def _update(self, artist, title, changed_at=None):
        """곡 이름을 곧바로 올리고, 커버는 작업자에게 맡깁니다."""
        changed_at = time.time() if changed_at is None else changed_at
        with self._lock:
            self._serial += 1
            self.track = Track(artist=artist, title=title) if title else Track()
            self.version += 1
            # 앞서 맡긴 곡이 아직 시작되지 않았으면 이 곡으로 바꿔 둡니다.
            self._job = ((self._serial, artist, title, changed_at)
                         if title and self.want_cover else None)
        # 곡이 바뀐 것을 작업자에게 알립니다. 캐시를 다시 보려고 기다리던
        # 작업자는 그 곡을 그만두고 새 곡으로 넘어갑니다.
        self._wake.set()

    def _current(self, serial):
        return not self.stop_event.is_set() and self._serial == serial

    def _covers(self):
        """커버를 한 곡씩 찾는 작업자입니다."""
        while not self.stop_event.is_set():
            self._wake.wait()
            self._wake.clear()
            with self._lock:
                job, self._job = self._job, None
            if job is None:
                continue
            try:
                self._find_cover(*job)
            except Exception as exc:
                log("[음악] 커버를 찾다가 멈췄습니다: %s" % exc)

    def _find_cover(self, serial, artist, title, changed_at):
        album, raw = lookup_cover(artist, title, self._ssl, changed_at,
                                  wanted=lambda: self._current(serial))
        if not self._apply(serial, album, raw):
            return
        detail("[음악] %s - %s%s" % (artist, title, " (커버 있음)" if raw else ""))
        for delay in (() if raw else self.CACHE_RETRIES):
            # 기다리는 동안 곡이 바뀌거나 멈추면 그만둡니다.
            if self._wake.wait(delay) or not self._current(serial):
                return
            raw = cached_cover(changed_at)
            if raw and self._apply(serial, None, raw):
                detail("[음악] 늦게 받은 Spotify 캐시 커버를 적용했습니다")
                return

    def _apply(self, serial, album, raw):
        """찾은 커버를 올립니다. 그새 곡이 바뀌었으면 버리고 False 입니다.

        ``album`` 이 None 이면 앞서 적은 앨범 이름을 그대로 둡니다.
        """
        if not self._current(serial):
            return False
        accent = imaging.dominant_color(raw) if raw else None
        with self._lock:
            if self._serial != serial:
                return False
            current = self.track
            self.track = Track(artist=current.artist, title=current.title,
                               album=current.album if album is None else (album or ""),
                               cover=raw, accent=accent)
            self.version += 1
        return True

    def stop(self):
        self.stop_event.set()
        self._wake.set()
