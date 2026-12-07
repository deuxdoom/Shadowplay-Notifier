"""config.json 을 읽고 쓰며, 명령줄 인자와 합쳐 최종 설정을 만듭니다.

명령줄 인자가 config.json 보다 우선합니다.
"""

import argparse
import json
import math
import os

from . import cities, i18n
from .paths import CONFIG_PATH, log
from .scan import DEFAULT_PATTERNS

DEFAULT_CONFIG = {
    "dir": "E:\\shadowplay record",
    # 다른 녹화 프로그램이 저장하는 폴더입니다. 비워 두면 그 프로그램은 보지
    # 않습니다. 어느 폴더든 판정 방식은 ShadowPlay 와 같습니다.
    "avermedia_dir": "",
    "veyra_dir": "",
    "outdir": "",
    "interval": 0.5,
    "stall": 8.0,
    "min_size": 1048576,
    "min_growth": 262144,
    # 파일이 쓰기로 열려 있는지를 함께 보고 시작과 중단을 곧바로 잡습니다.
    # 끄면 크기 증가와 stall 만으로 판정하므로 중단 표시가 stall 초만큼 늦습니다.
    "fast_detect": True,
    # 게임 녹화에 알림음이 섞이면 안 되므로 기본은 꺼 둡니다.
    "beep": False,
    "topmost": False,
    "borderless": True,
    "monitor": -1,
    # 날씨를 볼 곳입니다. 기본값은 서울입니다. 환경설정에서 도시 이름으로
    # 고르며, 고른 곳의 좌표가 함께 적힙니다.
    "city": "Seoul",
    "latitude": 37.5665,
    "longitude": 126.9780,
    # 화면에 쓰는 말입니다. ko / en / ja 가운데 하나이며 기본은 한국어입니다.
    "language": "ko",
    # 시계를 24시간으로 볼지 정합니다. 월페이퍼의 시계를 누르면 바뀌고,
    # 12시간으로 두면 날짜 줄 아래에 AM/PM 이 함께 나옵니다.
    "clock_24h": True,
    "reduce_motion": False,
    "show_audio_bars": True,
    # 녹화 볼륨의 여유 공간이 이 값 미만이면 경고합니다. 0 은 끔입니다.
    "disk_warning_gib": 10,
}

# 월페이퍼 화면을 다시 그리는 빠르기입니다. 기본값으로 충분하므로 설정
# 화면에는 내놓지 않고, 직접 적어 두면 읽어 씁니다.
WALLPAPER_FPS_DEFAULT = 30

# 기본 파일에는 넣지 않지만, 직접 적어 두면 읽어 쓰는 값들입니다.
ADVANCED_KEYS = ("patterns", "recursive", "wallpaper_fps", "verbose_log")

# 숫자 설정이 가질 수 있는 범위입니다. config.json·명령줄·환경설정 창이 함께
# 씁니다. 파일과 명령줄의 값은 범위 끝으로 맞추고, 환경설정 창은 저장을
# 막습니다. 위쪽 끝이 없으면 interval 1e99 같은 값이 조립은 통과한 뒤 감시
# 스레드의 대기에서 OverflowError 를 냅니다. 크기는 바이트입니다.
LIMITS = {
    "interval": (0.2, 60.0),
    "stall": (1.0, 3600.0),
    "min_size": (0, 1 << 40),
    "min_growth": (1, 1 << 40),
    "monitor": (-1, 63),
    "wallpaper_fps": (12, 40),
    "disk_warning_gib": (0, 10240),
}
# 좌표는 끝으로 맞추면 엉뚱한 곳이 되므로 벗어나면 기본값(서울)을 씁니다.
COORDINATE_LIMITS = {"latitude": 90.0, "longitude": 180.0}
# 참·거짓 자리에 글자로 적어도 뜻대로 읽습니다. bool("false") 는 True 입니다.
TRUE_WORDS = ("true", "1", "yes", "on")
FALSE_WORDS = ("false", "0", "no", "off")

# 녹화 프로그램마다 (설정 안의 폴더 목록 키, config.json 키, 녹화 화면에 적는
# 짧은 이름, 환경설정에 적는 이름) 입니다. ShadowPlay 는 게임마다 하위 폴더를
# 만들므로 녹화 화면에 그 폴더 이름을 적고, 나머지는 한 폴더에 모아 저장하므로
# 프로그램 이름을 적습니다.
SHADOWPLAY = "ShadowPlay"
RECORDERS = (
    ("dirs", "dir", SHADOWPLAY, SHADOWPLAY),
    ("avermedia_dirs", "avermedia_dir", "AVerMedia", "AVerMedia Streaming Center"),
    ("veyra_dirs", "veyra_dir", "Veyra", "Veyra"),
)

# 감시자에 넘기는 설정입니다(watcher.make_watcher). 이 값이 바뀔 때만 감시를
# 다시 시작합니다. 항상 위·모니터·말·도시 같은 표시 설정은 감시와 상관없습니다.
WATCH_KEYS = ("dirs", "avermedia_dirs", "veyra_dirs", "outdirs", "patterns",
              "interval", "stall", "min_size", "min_growth", "recursive", "beep",
              "fast_detect")


def watch_dirs(settings):
    """감시할 폴더를 프로그램 순서대로 모두 모읍니다. 같은 폴더는 한 번만 넣습니다."""
    seen, found = set(), []
    for key, _config_key, _name, _title in RECORDERS:
        for path in settings.get(key) or ():
            folded = os.path.normcase(os.path.normpath(path))
            if folded not in seen:
                seen.add(folded)
                found.append(path)
    return found


def recorder_of(path, settings):
    """파일이 든 녹화 프로그램의 (이름, 감시 폴더) 입니다. 모르면 빈 문자열 둘입니다.

    한 폴더가 다른 폴더 안에 있으면 더 깊은 쪽을 고릅니다. 예를 들어
    ShadowPlay 폴더 안에 Veyra 폴더를 두어도 Veyra 녹화는 Veyra 로 적힙니다.
    """
    best = ("", "")
    for key, _config_key, name, _title in RECORDERS:
        for root in settings.get(key) or ():
            try:
                rel = os.path.relpath(path, root)
            except ValueError:
                continue
            if rel == os.pardir or rel.startswith(os.pardir + os.sep):
                continue
            if len(root) > len(best[1]):
                best = (name, root)
    return best


def load_config():
    """설정 파일을 읽습니다. 없으면 기본값으로 새로 만듭니다."""
    cfg = dict(DEFAULT_CONFIG)
    if os.path.isfile(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as fp:
                user = json.load(fp)
            if isinstance(user, dict):
                cfg.update(user)
            else:
                log("[설정] config.json 최상위가 객체가 아니어서 기본값을 사용합니다.")
        except (OSError, ValueError) as exc:
            log("[설정] config.json 을 읽지 못해 기본값을 사용합니다: %s" % exc)
    else:
        write_config(DEFAULT_CONFIG)
        log("[설정] 기본 config.json 을 만들었습니다: %s" % CONFIG_PATH)
    return cfg


def write_config(values):
    """설정 파일에 그대로 씁니다. 성공 여부를 돌려줍니다.

    같은 폴더의 임시 파일에 끝까지 쓴 뒤 바꿔 끼웁니다. 시계를 누를 때마다
    쓰는 파일이라, 쓰는 도중 전원이 나가면 반쯤 쓰인 파일이 남아 다음에
    켤 때 설정이 기본값으로 돌아가기 때문입니다.
    """
    tmp_path = "%s.%d.tmp" % (CONFIG_PATH, os.getpid())
    try:
        try:
            with open(tmp_path, "w", encoding="utf-8") as fp:
                json.dump(values, fp, ensure_ascii=False, indent=2)
                fp.write("\n")
                fp.flush()
                os.fsync(fp.fileno())
            os.replace(tmp_path, CONFIG_PATH)
        except BaseException:
            try:
                os.remove(tmp_path)
            except OSError:
                pass
            raise
        return True
    except OSError as exc:
        log("[설정] config.json 을 쓰지 못했습니다: %s" % exc)
        return False


def save_config(values):
    """기존 파일의 값을 살리면서 넘겨받은 값을 덮어씁니다.

    지금 쓰지 않는 키는 함께 지웁니다. 예전 판에서 쓰던 ntfy 관련 값이
    파일에 남아 헷갈리는 일을 막기 위해서입니다.
    """
    merged = dict(DEFAULT_CONFIG)
    if os.path.isfile(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as fp:
                current = json.load(fp)
            if isinstance(current, dict):
                keep = set(DEFAULT_CONFIG) | set(ADVANCED_KEYS)
                dropped = [k for k in current if k not in keep]
                if dropped:
                    log("[설정] 쓰지 않는 항목을 지웠습니다: %s" % ", ".join(dropped))
                merged.update({k: v for k, v in current.items() if k in keep})
        except (OSError, ValueError):
            pass
    merged.update(values)
    return write_config(merged)


def nearest_city_name(latitude, longitude):
    """좌표에 맞는 도시 이름을 목록에서 찾습니다. 멀면 빈 문자열입니다.

    도시 이름이 없던 때의 ``config.json`` 을 그대로 읽어도 화면에 이름이
    나오게 하려는 것입니다. 0.25도는 대략 25km 안쪽입니다.
    """
    best, gap = "", 0.25
    for name, _korean, _country, lat, lon in cities.CITIES:
        span = abs(lat - latitude) + abs(lon - longitude)
        if span < gap:
            best, gap = name, span
    return best


def as_list(value):
    if not value:
        return []
    if isinstance(value, str):
        return [value]
    return list(value)


def text_list(value, key):
    """경로·확장자 설정을 글자 목록으로 읽습니다.

    하나는 문자열, 여럿은 문자열 배열로 적어 온 형식을 그대로 받습니다. 그 밖의
    값이나 배열 안의 문자열이 아닌 원소는 건너뛰고 기록을 남깁니다. 잘못 적은
    값 하나 때문에 앱이 창도 띄우지 못하고 끝나지 않게 하려는 것입니다.
    """
    if value is None:
        return []
    if isinstance(value, str):
        items = [value]
    elif isinstance(value, (list, tuple)):
        items = list(value)
    else:
        log("[설정] %s 값이 문자열이나 문자열 배열이 아니어서 건너뜁니다" % key)
        return []
    kept = [item for item in items if isinstance(item, str)]
    if len(kept) != len(items):
        log("[설정] %s 에서 문자열이 아닌 값 %d개를 건너뜁니다" % (key, len(items) - len(kept)))
    return [item for item in kept if item.strip()]


def normalize(paths):
    """경로를 절대 경로로 바꿉니다. 바꿀 수 없는 경로(빈 문자 등)는 건너뜁니다."""
    found = []
    for path in paths:
        if not path:
            continue
        try:
            found.append(os.path.abspath(os.path.expandvars(os.path.expanduser(path))))
        except (TypeError, ValueError) as exc:
            log("[설정] 쓸 수 없는 경로를 건너뜁니다: %r (%s)" % (path, exc))
    return found


def parse_args(argv):
    ap = argparse.ArgumentParser(description="ShadowPlay 녹화 상태 모니터")
    ap.add_argument("--dir", action="append", default=None)
    ap.add_argument("--outdir", action="append", default=None)
    ap.add_argument("--pattern", action="append", default=None)
    ap.add_argument("--interval", type=float, default=None)
    ap.add_argument("--stall", type=float, default=None)
    ap.add_argument("--min-size", type=int, default=None)
    ap.add_argument("--min-growth", type=int, default=None)
    ap.add_argument("--monitor", type=int, default=None)
    ap.add_argument("--no-recursive", action="store_true")
    ap.add_argument("--beep", dest="beep", action="store_true", default=None)
    ap.add_argument("--no-beep", dest="beep", action="store_false")
    ap.add_argument("--fast-detect", dest="fast_detect", action="store_true",
                    default=None)
    ap.add_argument("--no-fast-detect", dest="fast_detect", action="store_false")
    ap.add_argument("--topmost", dest="topmost", action="store_true",
                    default=None)
    ap.add_argument("--no-topmost", dest="topmost", action="store_false")
    ap.add_argument("--borderless", dest="borderless", action="store_true",
                    default=None, help=argparse.SUPPRESS)
    # 예전 바로가기 인자를 계속 읽되 창은 항상 프레임리스로 표시합니다.
    ap.add_argument("--no-borderless", dest="borderless", action="store_false",
                    help=argparse.SUPPRESS)
    try:
        return ap.parse_args(argv)
    except SystemExit:
        # --noconsole 로 빌드하면 오류 문구가 보이지 않으므로 로그로 남깁니다.
        log("[인자] 명령줄 인자를 해석하지 못해 config.json 값만 사용합니다: %s"
            % " ".join(argv))
        return ap.parse_args([])


def _number(convert, value, key, fallback):
    """값을 숫자로 바꿉니다. 바꿀 수 없으면 기본값을 쓰고 기록을 남깁니다.

    config.json 의 숫자 자리에 글자가 들어 있으면 float()/int() 가 터져
    앱이 창도 띄우지 못하고 끝나기 때문입니다.
    """
    try:
        # JSON 의 true 는 int 로도 읽히지만 숫자 자리에 쓴 참·거짓은 잘못 적은 값입니다.
        if isinstance(value, bool):
            raise ValueError(value)
        number = convert(value)
        if isinstance(number, float) and not math.isfinite(number):
            raise ValueError(value)
        return number
    except (TypeError, ValueError, OverflowError):
        log("[설정] %s 값이 올바르지 않아 기본값을 씁니다" % key)
        return fallback


def within(key, value):
    """숫자 설정이 :data:`LIMITS` 의 범위 안인지 봅니다. 환경설정 창도 씁니다."""
    low, high = LIMITS[key]
    return low <= value <= high


def clamp(key, value):
    """파일·명령줄의 숫자를 :data:`LIMITS` 범위 끝으로 맞추고 기록을 남깁니다."""
    low, high = LIMITS[key]
    if within(key, value):
        return value
    log("[설정] %s 값이 범위(%s~%s)를 벗어나 맞췄습니다" % (key, low, high))
    return type(value)(max(low, min(high, value)))


def flag(value, key, fallback):
    """참·거짓 설정을 읽습니다. 알아볼 수 없으면 기본값을 쓰고 기록을 남깁니다.

    ``"false"`` 처럼 글자로 적은 값을 그대로 bool() 하면 True 가 되어, 꺼 둔
    알림음이 켜집니다. 참·거짓, 0·1, :data:`TRUE_WORDS`·:data:`FALSE_WORDS` 만 받습니다.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        word = value.strip().lower()
        if word in TRUE_WORDS:
            return True
        if word in FALSE_WORDS:
            return False
    log("[설정] %s 값이 올바르지 않아 기본값을 씁니다" % key)
    return fallback


def build_settings(cfg, args):
    """config.json 위에 명령줄 인자를 덮어써서 최종 설정을 만듭니다.

    값마다 형식과 범위를 확인하고, 잘못된 값은 기본값이나 범위 끝으로 바꾼 뒤
    기록을 남깁니다. 설정 파일 하나가 잘못되어도 앱은 시작해야 합니다.
    """

    def pick(arg_value, key, fallback):
        if arg_value is not None:
            return arg_value
        value = cfg.get(key, fallback)
        return fallback if value is None else value

    def number(convert, arg_value, key, fallback):
        return _number(convert, pick(arg_value, key, fallback), key, fallback)

    def bounded(convert, arg_value, key, fallback):
        return clamp(key, number(convert, arg_value, key, fallback))

    def switch(arg_value, key, fallback):
        return flag(pick(arg_value, key, fallback), key, fallback)

    def coordinate(key, fallback):
        # 0.0 도 올바른 좌표이므로 값이 없거나 잘못되었을 때만 서울 좌표를 씁니다.
        value = number(float, None, key, fallback)
        if abs(value) > COORDINATE_LIMITS[key]:
            log("[설정] %s 값이 범위를 벗어나 기본값을 씁니다" % key)
            return fallback
        return value

    def paths(arg_value, key):
        return normalize(arg_value or text_list(cfg.get(key), key))

    latitude = coordinate("latitude", 37.5665)
    longitude = coordinate("longitude", 126.9780)
    city = cfg.get("city")
    if city is not None and not isinstance(city, str):
        log("[설정] city 값이 문자열이 아니어서 좌표로 찾습니다")
        city = ""

    patterns = tuple(p.strip().lower() for p in (
        args.pattern or text_list(cfg.get("patterns"), "patterns")) if p.strip())
    # 0 은 「기본 빠르기」로 읽어 온 값이라 범위 끝(12)이 아니라 기본값을 씁니다.
    fps = number(int, None, "wallpaper_fps", WALLPAPER_FPS_DEFAULT) or WALLPAPER_FPS_DEFAULT
    return {
        "dirs": paths(args.dir, "dir"),
        "avermedia_dirs": paths(None, "avermedia_dir"),
        "veyra_dirs": paths(None, "veyra_dir"),
        "outdirs": paths(args.outdir, "outdir"),
        "patterns": patterns or DEFAULT_PATTERNS,
        "interval": bounded(float, args.interval, "interval", 0.5),
        "stall": bounded(float, args.stall, "stall", 8.0),
        "min_size": bounded(int, args.min_size, "min_size", 1024 * 1024),
        "min_growth": bounded(int, args.min_growth, "min_growth", 256 * 1024),
        "recursive": switch(None, "recursive", True) and not args.no_recursive,
        "beep": switch(args.beep, "beep", False),
        "fast_detect": switch(args.fast_detect, "fast_detect", True),
        "topmost": switch(args.topmost, "topmost", False),
        "borderless": True,
        "monitor": bounded(int, args.monitor, "monitor", -1),
        "latitude": latitude,
        "longitude": longitude,
        # 화면에 쓰는 말입니다. 여기에서 정해 두면 뒤에 만드는 창들이 모두
        # 같은 말로 나옵니다. 모르는 값은 set_language 가 한국어로 둡니다.
        "language": i18n.set_language(cfg.get("language", i18n.DEFAULT)),
        "clock_24h": switch(None, "clock_24h", True),
        "reduce_motion": switch(None, "reduce_motion", False),
        "show_audio_bars": switch(None, "show_audio_bars", True),
        "disk_warning_gib": bounded(int, None, "disk_warning_gib", 10),
        # 화면에 적는 이름입니다. 예전 설정 파일에는 없으므로, 비어 있으면
        # 좌표에 맞는 도시를 목록에서 찾아 채웁니다.
        "city": (city or "").strip() or nearest_city_name(latitude, longitude),
        # monitor.log 에 자세한 기록까지 남길지 정합니다. 문제를 찾을 때만 켭니다.
        "verbose_log": switch(None, "verbose_log", False),
        "wallpaper_fps": clamp("wallpaper_fps", fps),
    }


def settings_to_config(settings):
    """지금 적용 중인 설정을 config.json 에 적을 형태로 바꿉니다."""
    def paths_value(values):
        # 경로 하나는 기존 문자열 형식을 유지하고, 여러 경로는 모두 보존합니다.
        return list(values) if len(values) > 1 else (values[0] if values else "")

    return {
        "dir": paths_value(settings["dirs"]),
        "avermedia_dir": paths_value(settings.get("avermedia_dirs") or []),
        "veyra_dir": paths_value(settings.get("veyra_dirs") or []),
        "outdir": paths_value(settings["outdirs"]),
        "interval": settings["interval"],
        "stall": settings["stall"],
        "min_size": settings["min_size"],
        "min_growth": settings["min_growth"],
        "fast_detect": settings["fast_detect"],
        "beep": settings["beep"],
        "topmost": settings["topmost"],
        "borderless": settings["borderless"],
        "monitor": settings["monitor"],
        "city": settings.get("city", ""),
        "latitude": settings["latitude"],
        "longitude": settings["longitude"],
        "language": settings.get("language", i18n.DEFAULT),
        "clock_24h": bool(settings.get("clock_24h", True)),
        "reduce_motion": bool(settings.get("reduce_motion", False)),
        "show_audio_bars": bool(settings.get("show_audio_bars", True)),
    }
