"""본 창의 화면 구성과 갱신입니다.

감시 스레드가 큐에 넣은 사건을 100ms 마다 꺼내어 화면에 반영합니다.
화면은 :class:`component.wallpaper.WallpaperView` 캔버스 하나가 모두 맡으며,
녹화를 기다리는 월페이퍼와 녹화 중 화면이 배경을 함께 쓰고 내용만 갈아 끼웁니다.
이 모듈은 창 상태와 설정, 자료를 대는 스레드를 그 캔버스에 이어 붙입니다.
"""

import os
import queue
import threading
import time
import tkinter as tk
import traceback
from collections import deque

from . import i18n, system_time, version
from .audio import AudioLevels
from .config import SHADOWPLAY, WATCH_KEYS, recorder_of, save_config, watch_dirs
from .disk import GIB
from .display import (CHOSEN, center_in, choose_monitor, monitor_for_point,
                      monitor_rects, window_position)
from .i18n import tr
from .nowplaying import NowPlaying
from .recording_history import HISTORY_LIMIT, HistoryWindow, Recording
from .recording_view import LOG_ROWS
from .wallpaper import WallpaperView
from .weather import WeatherWatch
from .paths import detail, log
from .scan import human, hms
from .settings_dialog import SettingsDialog
from .text import folder_label, relative_path
from .theme import WIN_H, WIN_W

# 모니터 구성이 바뀌었는지 보는 간격(ms)입니다. 보조 화면을 끄고 켜거나, 게임이
# 해상도를 바꾸거나, 절전에서 깨어나면 모니터 좌표가 달라집니다.
SCREEN_CHECK_MS = 2000


def _short_path(path):
    """경로가 길면 앞을 줄입니다. 뒤쪽 폴더 이름이 더 쓸모 있습니다."""
    parts = path.replace("/", "\\").rstrip("\\").split("\\")
    if len(parts) <= 3:
        return path
    return "…\\" + "\\".join(parts[-2:])


class MonitorApp:
    def __init__(self, root, settings, disk_watch=None):
        self.root = root
        self.settings = dict(settings)
        # 지금 감시자가 쓰는 설정입니다. 녹화 중에 저장한 설정은 녹화가 끝나야
        # 감시에 들어가므로, 녹화 파일의 이름을 정할 때는 이쪽을 봅니다.
        self._watching = dict(settings)
        self.dirs = watch_dirs(settings)
        self.interval = settings["interval"]
        self.borderless = settings["borderless"]
        self.disk_watch = disk_watch
        self._low_disks = ()
        self._configure_disk_watch()
        # 녹화 중인 파일이 든 감시 폴더입니다. 맨 아래 줄에 적습니다.
        self._active_root = ""
        # 마지막으로 받은 녹화 값(state 사건)입니다. 녹화 화면으로 바뀌는 순간 채웁니다.
        self._last_state = None

        self.close_callback = None
        self.hidden_to_tray = False
        self.settings_callback = None
        # 큐에서 꺼낸 사건이 지금 감시자의 것인지 묻습니다. 진입점이
        # WatchSupervisor.is_current 를 이어 줍니다.
        self.event_filter = lambda event: True
        # 녹화 중에 저장한 설정입니다. 녹화가 끝나면 이것으로 감시를 다시 시작합니다.
        self._pending_watch = None
        self._settings_dialog = None
        self.fullscreen = False
        self.saved_rect = (0, 0, WIN_W, WIN_H)
        # 채울 보조 화면이 사라져 앱이 전체화면을 풀었는지입니다. 그 화면이
        # 돌아오면 다시 채웁니다. 사용자가 F11 로 바꾸면 지웁니다.
        self._refill = False
        # 마지막으로 맞춘 모니터 구성과, 바뀐 뒤 한 번 읽힌 구성입니다.
        self._screens = monitor_rects()
        self._screens_seen = None
        self.queue = queue.Queue()
        self.stop_event = threading.Event()

        self.recording = False
        self.session_count = 0
        self.log_rows = deque(maxlen=LOG_ROWS)
        self.history = deque(maxlen=HISTORY_LIMIT)
        self._history_window = None
        self.last_update = "--:--:--"
        # (없거나 끊긴 폴더, 읽을 권한이 없는 폴더) 입니다. 경고 문구는 적을 때마다
        # 지금 쓰는 말로 만들므로(:meth:`warning_text`) 폴더 목록으로 들고 있습니다.
        self._folder_problems = ((), ())
        self._layout_size = None

        self.wallpaper = None
        self._wall_audio = self._wall_track = self._wall_weather = None
        self._retired_sources = []

        self._enable_drag()
        self.root.bind("<Configure>", self._resize_layout, add="+")

        # 캔버스를 켭니다. 녹화가 잡히면 같은 캔버스에서 내용만 바뀝니다.
        # _sync_view 가 화면을 켜고 소리·음악·날씨 스레드까지 함께 시작합니다.
        self._ensure_wallpaper()
        self._sync_view()
        self._refresh_status()

        # 감시 스레드가 넣은 사건을 꺼내는 타이머입니다. 창을 닫을 때
        # stop_wallpaper() 가 멈춰야 지운 창에 타이머가 남지 않습니다.
        self._drain_after = self.root.after(100, self._drain)
        self._screens_after = self.root.after(SCREEN_CHECK_MS, self._check_screens)

    # ------------------------------------------------------------ 창 상태

    def _enable_drag(self):
        """타이틀바가 없으므로 창의 아무 곳이나 잡아 옮길 수 있게 합니다."""

        def press(event):
            # 초점을 주지 않으면 Esc 나 F11 이 창에 닿지 않습니다.
            try:
                self.root.focus_force()
            except tk.TclError:
                pass
            self._drag_x = event.x_root - self.root.winfo_x()
            self._drag_y = event.y_root - self.root.winfo_y()

        def move(event):
            if self.fullscreen or not self.borderless:
                return
            self.root.geometry("+%d+%d" % (event.x_root - self._drag_x,
                                           event.y_root - self._drag_y))

        self._drag_x = self._drag_y = 0
        self.root.bind("<Button-1>", press)
        self.root.bind("<B1-Motion>", move)

    def attach_close(self, callback):
        """배너의 ✕ 말고 키보드로도 닫을 수 있게 연결합니다."""
        self.close_callback = callback
        self.root.bind("<Escape>", self._on_escape)
        self.root.bind("<F11>", self.toggle_fullscreen)
        self.root.bind("<Double-Button-3>", callback)

    def _on_escape(self, _event=None):
        # 전체화면일 때는 먼저 창 크기로 돌아옵니다.
        if self.fullscreen:
            return self.toggle_fullscreen()
        if self.close_callback:
            self.close_callback()
        return "break"

    def _resize_layout(self, event):
        """창 크기가 바뀌면 캔버스를 같은 크기로 맞춥니다.

        영역과 글자·아이콘을 실제 창 크기에 맞춰 다시 잡는 일은
        :meth:`component.wallpaper.WallpaperView.resize` 가 맡습니다.
        """
        size = (event.width, event.height)
        if event.widget is not self.root or min(size) <= 1 or size == self._layout_size:
            return
        self._layout_size = size
        if self.wallpaper is not None:
            self.wallpaper.resize(event.width, event.height)

    def _set_window_rect(self, left, top, width, height):
        # resizable(False) 는 창 크기를 못으로 박아 두므로 잠시 풀고 옮깁니다.
        self.root.resizable(True, True)
        self.root.geometry("%dx%d+%d+%d" % (width, height, left, top))
        self.root.update_idletasks()
        self.root.resizable(False, False)

    def toggle_fullscreen(self, _event=None):
        """창이 놓인 모니터를 가득 채웁니다. 타이틀바에 잘리는 부분이 없어집니다.

        tkinter 의 -fullscreen 속성은 주 모니터를 채워 버리기 때문에 쓰지 않고,
        창이 올라가 있는 모니터의 좌표를 직접 구해서 맞춥니다.
        """
        target = not self.fullscreen
        self._refill = False
        try:
            if target:
                center_x = self.root.winfo_x() + self.root.winfo_width() // 2
                center_y = self.root.winfo_y() + self.root.winfo_height() // 2
                rect = monitor_for_point(center_x, center_y)
                if rect is None:
                    log("[표시] 창이 놓인 모니터를 찾지 못했습니다.")
                    return "break"
                self.saved_rect = (self.root.winfo_x(), self.root.winfo_y(),
                                   WIN_W, WIN_H)
                self.root.overrideredirect(True)
                self._set_window_rect(*rect)
            else:
                self.root.overrideredirect(self.borderless)
                # 전체화면 동안 원래 자리의 모니터가 빠졌으면 설정한 모니터로 돌아갑니다.
                left, top = self.saved_rect[:2]
                if monitor_for_point(left + WIN_W // 2, top + WIN_H // 2) is None:
                    spot = window_position(self.settings["monitor"])
                    if spot is not None:
                        self.saved_rect = (spot[0], spot[1], WIN_W, WIN_H)
                self._set_window_rect(*self.saved_rect)
        except tk.TclError as exc:
            log("[표시] 전체화면 전환에 실패했습니다: %s" % exc)
            return "break"
        self.fullscreen = target
        return "break"

    def _check_screens(self):
        """모니터 구성이 바뀌면 :meth:`_follow_monitor` 로 창을 다시 놓습니다.

        바뀌는 동안에는 좌표가 몇 번 더 흔들리므로, 같은 구성이 두 번 연달아
        읽힐 때 한 번만 옮깁니다.
        """
        self._screens_after = None
        try:
            rects = monitor_rects()
            if not rects or rects == self._screens:
                self._screens_seen = None
            elif rects != self._screens_seen:
                self._screens_seen = rects
            else:
                detail("[표시] 모니터 구성이 바뀌었습니다: %s -> %s" % (self._screens, rects))
                self._screens, self._screens_seen = rects, None
                self._follow_monitor(rects)
        except tk.TclError as exc:
            log("[표시] 바뀐 모니터에 창을 다시 놓지 못했습니다: %s" % exc)
        except Exception:
            log("[UI 오류] " + traceback.format_exc().rstrip())
        finally:
            self._screens_after = self.root.after(SCREEN_CHECK_MS, self._check_screens)

    def _follow_monitor(self, rects=None, moved=False):
        """창을 설정한 모니터로 다시 놓습니다.

        moved 는 환경설정에서 모니터를 바꿨다는 뜻이며, 그때는 언제나 옮깁니다.
        모니터 구성이 바뀌었을 때는 다음 경우에만 옮깁니다.

        - 창이 어느 모니터에도 없을 때(보조 화면 분리, 좌표 이동)
        - 고른 모니터나 창 크기와 같은 패널이 (다시) 보이는데 창이 다른 화면에 있을 때

        자동 선택이 주 모니터로 물러선 경우에는 사용자가 옮겨 둔 자리를 지킵니다.
        전체화면은 그런 패널에서만 이어 갑니다. 채울 패널이 없으면 주 모니터를
        덮지 않도록 전체화면을 풀고, 패널이 돌아오면 다시 채웁니다.
        """
        rects = monitor_rects() if rects is None else rects
        if not rects:
            return
        number, reason = choose_monitor(self.settings["monitor"], rects)
        target = rects[number]
        panel = reason == CHOSEN or (target[2], target[3]) == (WIN_W, WIN_H)
        spot = center_in(target)
        if self.fullscreen:
            current = (self.root.winfo_x(), self.root.winfo_y(),
                       self.root.winfo_width(), self.root.winfo_height())
            if not moved and current in rects and (current == target or not panel):
                return
            self.saved_rect = (spot[0], spot[1], WIN_W, WIN_H)
            if panel:
                self._set_window_rect(*target)
                return
            self.root.overrideredirect(self.borderless)
            self.fullscreen = False
            self._refill = True
            self._set_window_rect(*self.saved_rect)
            detail("[표시] 채울 보조 화면이 없어 전체화면을 풀었습니다.")
            return
        x = self.root.winfo_x() + WIN_W // 2
        y = self.root.winfo_y() + WIN_H // 2
        on = next((rect for rect in rects if rect[0] <= x < rect[0] + rect[2]
                   and rect[1] <= y < rect[1] + rect[3]), None)
        if not moved and on is not None and (on == target or not panel) and not (
                self._refill and panel):
            return
        self.saved_rect = (spot[0], spot[1], WIN_W, WIN_H)
        self._set_window_rect(*self.saved_rect)
        if panel and self._refill:
            self._refill = False
            self.root.overrideredirect(True)
            self._set_window_rect(*target)
            self.fullscreen = True
            detail("[표시] 보조 화면이 돌아와 다시 전체화면으로 채웠습니다.")

    # ------------------------------------------------------------ 환경설정

    def open_settings(self):
        # 트레이 메뉴에서 오는 길은 grab_set 이 막지 못해 창이 하나 더 뜹니다.
        # 열린 창이 있으면 새로 만들지 않고 앞으로 불러옵니다.
        dialog = self._settings_dialog
        if dialog is not None:
            try:
                if dialog.top.winfo_exists():
                    dialog.top.lift()
                    dialog.top.focus_force()
                    return
            except tk.TclError:
                pass
        dialog = SettingsDialog(self.root, self.settings, self._settings_saved)
        self._settings_dialog = dialog

        def forget(event):
            if event.widget is dialog.top and self._settings_dialog is dialog:
                self._settings_dialog = None

        dialog.top.bind("<Destroy>", forget, add="+")

    def _settings_saved(self, settings):
        previous = self.settings
        self.settings = dict(settings)
        try:
            self.root.attributes("-topmost", settings["topmost"])
            if settings["borderless"] != self.borderless and not self.fullscreen:
                self.root.overrideredirect(settings["borderless"])
            self.borderless = settings["borderless"]
            if settings["monitor"] != previous["monitor"]:
                # 전체화면이면 고른 모니터를 채우고, 풀 때 돌아갈 자리도 그리로 바꿉니다.
                self._follow_monitor(moved=True)
        except tk.TclError as exc:
            log("[표시] 창 설정을 적용하지 못했습니다: %s" % exc)
        # 화면에 쓰는 말이 바뀌면 이미 적어 둔 글자까지 새 말로 갈아 끼웁니다.
        # 트레이 메뉴는 열 때마다 새로 만들므로 따로 손대지 않아도 됩니다.
        if settings.get("language") != previous.get("language"):
            i18n.set_language(settings.get("language"))
            if self.wallpaper is not None:
                self.wallpaper.refresh_language()
                # 이벤트 로그는 원문으로 들고 있으므로 다시 적으면 새 말로 바뀝니다.
                self.wallpaper.set_log(list(self.log_rows))
        # 도시 이름처럼 화면이 들고 있는 값을 새것으로 갈아 끼웁니다. 캔버스를
        # 새로 만들지는 않으므로, 여기에서 알려 주지 않으면 옛 값이 그대로 남습니다.
        if self.wallpaper is not None:
            self.wallpaper.apply_settings(self.settings)
        # 날씨는 좌표를, 소리 막대는 빠르기를 스레드를 세울 때 정합니다.
        # 그 값이 바뀌면 스레드를 다시 세워야 새 값으로 돕니다.
        if any(settings.get(key) != previous.get(key)
               for key in ("latitude", "longitude", "wallpaper_fps")):
            self._restart_sources()
        elif settings.get("show_audio_bars", True) != previous.get("show_audio_bars", True):
            self._sync_sources(not self.hidden_to_tray and not self.recording)
        # 감시에 쓰는 값이 지금 감시자와 같으면 다시 시작하지 않습니다. 항상 위나
        # 말만 바꿨는데 감시를 다시 세우면 판정 기준선을 새로 잡게 됩니다.
        # 비교는 지금 감시 중인 설정과 합니다. 녹화 중에 여러 번 저장하면
        # 직전 저장이 아직 감시에 들어가지 않았기 때문입니다.
        if not any(settings.get(key) != self._watching.get(key) for key in WATCH_KEYS):
            # 녹화 중에 바꿨던 값을 다시 되돌렸다면 미뤄 둔 재시작도 거둡니다.
            self._pending_watch = None
            self.add_log("[설정] 환경설정을 저장했습니다.")
        elif self.recording:
            # 새 감시자는 녹화 중인 파일을 모릅니다. 지금 다시 시작하면 화면이
            # 월페이퍼로 한 번 깜빡이고 경과 시간을 0부터 다시 세며, 중단 기록은
            # 빠지고 시작 기록은 겹칩니다. 그래서 마지막 설정 하나만 들고 있다가
            # 녹화가 끝날 때 한 번 다시 시작합니다.
            self._pending_watch = settings
            self.add_log("[설정] 녹화가 끝나면 새 설정으로 감시를 다시 시작합니다.")
        else:
            self._pending_watch = None
            self.add_log("[설정] 환경설정을 저장하고 감시를 다시 시작했습니다.")
            self._restart_watch(settings)
        self._refresh_status()

    def _restart_watch(self, settings):
        """감시 폴더와 주기를 새 값으로 바꾸고 감시를 다시 시작합니다."""
        self._watching = dict(settings)
        self.dirs = watch_dirs(settings)
        self.interval = settings["interval"]
        self._configure_disk_watch()
        if self.settings_callback:
            self.settings_callback(settings)

    def _configure_disk_watch(self):
        if self.disk_watch is not None:
            self.disk_watch.configure(self.dirs, self.settings.get("disk_warning_gib", 10))
            self._low_disks = self.disk_watch.low

    def open_history(self):
        if self._history_window is None or not self._history_window.window.winfo_exists():
            self._history_window = HistoryWindow(self.root, self.history)
        else:
            self._history_window.window.lift()
            self._history_window.listbox.focus_force()

    # ------------------------------------------------------------ 화면

    def _ensure_wallpaper(self):
        if self.wallpaper is None:
            self.wallpaper = WallpaperView(
                self.root, self.settings,
                self.root.winfo_width() if self.root.winfo_width() > 1 else WIN_W,
                self.root.winfo_height() if self.root.winfo_height() > 1 else WIN_H,
                actions={"settings": self.open_settings,
                         "full": self.toggle_fullscreen,
                         "clock": self._clock_changed,
                         "close": lambda: self.close_callback() if self.close_callback else None})

    def _clock_changed(self, use_24h):
        """시계를 눌러 바꾼 24시간·12시간 표시를 설정 파일에 남깁니다.

        그 키 하나만 씁니다. 설정 전체를 쓰면 명령줄 인자로 덮어쓴 값까지
        파일에 영구히 남고, 감시 폴더가 여럿이면 첫 번째만 남기 때문입니다.
        """
        self.settings["clock_24h"] = bool(use_24h)
        save_config({"clock_24h": bool(use_24h)})

    def _sync_view(self):
        """지금 보여야 할 화면을 정합니다.

        캔버스 하나가 두 화면을 모두 맡습니다. 배경을 그대로 둔 채 내용만
        갈아 끼우므로 전환이 이어져 보입니다.
        """
        if self.hidden_to_tray:
            return
        self._ensure_wallpaper()
        mode = "rec" if self.recording else "wall"
        self._start_wallpaper()
        self._sync_sources(mode == "wall")
        self.wallpaper.set_mode(mode)
        if mode == "rec":
            # 숨어 있는 동안 받은 마지막 값으로 곧바로 채웁니다. 다음 폴링을
            # 기다리면 그사이 이전 녹화의 값이나 빈 칸이 보입니다.
            self._render_state()
            self._refresh_status()

    def _start_wallpaper(self):
        if self.hidden_to_tray or self.wallpaper is None or self.wallpaper.running:
            return
        self.wallpaper.start()

    def _pause_wallpaper(self):
        """창을 감출 때 그리기와 자료 수집을 함께 멈춥니다."""
        if self.wallpaper is not None and self.wallpaper.running:
            self.wallpaper.stop()
        self._sync_sources(False)

    def stop_wallpaper(self):
        """창을 닫을 때 부릅니다. 사건을 꺼내고 모니터를 보는 타이머도 함께 멈춥니다."""
        for name in ("_drain_after", "_screens_after"):
            token = getattr(self, name)
            if token is not None:
                try:
                    self.root.after_cancel(token)
                except tk.TclError:
                    pass
                setattr(self, name, None)
        if self.wallpaper is None:
            self._stop_sources(.5)
            return
        self._pause_wallpaper()
        self._stop_sources(.5)
        self.wallpaper.destroy()
        self.wallpaper = None

    def hide_window(self):
        self.hidden_to_tray = True
        self.root.withdraw()
        self._pause_wallpaper()

    def show_window(self):
        self.hidden_to_tray = False
        self.root.deiconify()
        self._sync_view()
        self.root.lift()
        self.root.focus_force()

    # ------------------------------------------------------------ 자료 공급

    def _sync_sources(self, want):
        """소리와 음악, 날씨 스레드는 월페이퍼 화면에서만 돌립니다."""
        self._reap_sources()
        if not want:
            if self._wall_track is not None:
                self._stop_sources()
            return
        want_audio = self.settings.get("show_audio_bars", True)
        audio_changed = want_audio != (self._wall_audio is not None)
        if audio_changed:
            if want_audio:
                self._wall_audio = AudioLevels(fps=self.settings.get("wallpaper_fps", 30))
                self._wall_audio.start()
            else:
                self._wall_audio.stop()
                self._retired_sources.append(self._wall_audio)
                self._wall_audio = None
        start = self._wall_track is None
        if start:
            self._wall_track = NowPlaying(interval=1.0)
            self._wall_track.start()
            self._wall_weather = WeatherWatch(
                self.settings.get("latitude", 37.5665),
                self.settings.get("longitude", 126.9780))
            self._wall_weather.start()
        if start or audio_changed:
            self.wallpaper.set_sources(self._wall_audio, self._wall_track,
                                       self._wall_weather)

    def _restart_sources(self):
        """좌표나 빠르기가 바뀌면 공급 스레드를 새 값으로 다시 세웁니다."""
        if self._wall_track is None:
            return
        self._stop_sources()
        self._sync_sources(self.wallpaper is not None
                           and self.wallpaper.mode == "wall")

    def _reap_sources(self):
        """종료 신호 뒤 정리 중인 공급자만 잠시 참조합니다."""
        self._retired_sources = [thread for thread in self._retired_sources
                                 if getattr(thread, "is_alive", lambda: False)()]

    def _stop_sources(self, wait=0.0):
        threads = tuple(thread for thread in
                        (self._wall_audio, self._wall_track, self._wall_weather)
                        if thread is not None)
        for thread in threads:
            thread.stop()
        if wait:
            deadline = time.monotonic() + wait
            for thread in threads:
                join = getattr(thread, "join", None)
                if join and getattr(thread, "is_alive", lambda: False)():
                    join(max(0.0, deadline - time.monotonic()))
        self._retired_sources.extend(
            thread for thread in threads
            if getattr(thread, "is_alive", lambda: False)())
        self._wall_audio = self._wall_track = self._wall_weather = None
        if self.wallpaper is not None:
            self.wallpaper.set_sources(None, None, None)
        self._reap_sources()

    # ------------------------------------------------------------ 갱신

    def _refresh_status(self):
        """녹화 화면 맨 아래 한 줄입니다."""
        if self.wallpaper is None:
            return
        if self.recording and self._active_root:
            shown = _short_path(self._active_root)
        elif self.dirs:
            shown = _short_path(self.dirs[0])
            if len(self.dirs) > 1:
                shown = tr("%s 외 %d곳") % (shown, len(self.dirs) - 1)
        else:
            shown = tr("(감시 폴더 없음)")
        text = tr("감시 %s   ·   주기 %.1f초   ·   갱신 %s   ·   세션 누적 %d회") % (
            shown, self.interval, self.last_update, self.session_count)
        warning = self.warning_text()
        if warning:
            # 뒤에 붙이면 960x640 에서 잘려 보이지 않으므로 맨 앞에 둡니다.
            text = "⚠ %s   ·   %s" % (warning, text)
        self.wallpaper.set_status(text, version.label())
        # 월페이퍼에는 맨 아래 줄이 없으므로 버전 왼쪽에 경고만 적습니다.
        self.wallpaper.set_warning("⚠ " + warning if warning else "")

    def warning_text(self):
        """감시 폴더와 녹화 볼륨의 경고입니다. 문제가 없으면 빈 문자열입니다.

        폴더 경로는 길어서 적지 않고 개수만 적습니다. 어느 폴더인지는 환경설정
        창이 빨간 테두리로 보여 줍니다. 트레이 툴팁도 이 문구를 씁니다.
        """
        missing, denied = self._folder_problems
        parts = []
        # 감시할 수 있는 폴더가 하나도 없으면 환경설정으로 안내합니다. 이때는 폴더
        # 개수 문구가 같은 말을 되풀이하고 좁은 자리에서 말줄임표로 잘리므로 뺍니다.
        guide = not self.dirs or len(missing) + len(denied) == len(self.dirs)
        if guide:
            parts.append(tr("환경설정에서 녹화 폴더를 확인하세요"))
        if self._low_disks:
            drive, free = self._low_disks[0]
            parts.append(tr("디스크 공간 부족 · %s %.1f GiB") % (_short_path(drive), free / GIB))
            if len(self._low_disks) > 1:
                parts[-1] = tr("%s 외 %d곳") % (parts[-1], len(self._low_disks) - 1)
        if missing and not guide:
            parts.append(tr("감시 폴더 %d곳을 찾을 수 없습니다") % len(missing))
        if denied and not guide:
            parts.append(tr("감시 폴더 %d곳을 읽을 권한이 없습니다") % len(denied))
        return " · ".join(parts)

    def add_log(self, text, kind="", detail=""):
        """이벤트 로그에 한 줄 올립니다.

        ``kind`` 는 색을 고르는 데 쓰는 한국어 원문(``시작``·``중단``·``오류``)이며,
        화면에 적을 때에만 쓰는 말로 옮깁니다. ``detail`` 을 주면 그것을 적고
        없으면 ``text`` 를 적습니다. 둘 다 옮기지 않은 한국어 원문이나
        ``(틀, 값, ...)`` 으로 주십시오. 적을 때마다 옮기므로(:func:`i18n.phrase`)
        실행 중에 쓰는 말을 바꿔도 이미 올라간 줄까지 따라 바뀝니다.
        """
        self.log_rows.appendleft(
            (system_time.strftime("%H:%M:%S"), kind, detail or text))
        if self.wallpaper is not None:
            self.wallpaper.set_log(list(self.log_rows))

    def _set_recording(self, active):
        if active == self.recording:
            return
        self.recording = active
        self._sync_view()
        if not active and self._pending_watch is not None:
            settings, self._pending_watch = self._pending_watch, None
            self._restart_watch(settings)
            self._refresh_status()

    def _apply_state(self, event):
        # 창이 숨어 있거나 월페이퍼여도 마지막 녹화 값은 들고 있습니다.
        self._last_state = event if event.get("active") else None
        self._set_recording(bool(event.get("active")))
        if self._render_state():
            self._refresh_status()

    def _render_state(self):
        """들고 있는 마지막 녹화 값을 녹화 화면에 적습니다. 적었으면 True 입니다."""
        event = self._last_state
        if event is None or self.wallpaper is None or self.wallpaper.mode != "rec":
            return False
        path = event["path"]
        mbps = event.get("mbps")
        since = event["since_growth"]
        name, root = recorder_of(path, self._watching)
        self._active_root = root
        self.wallpaper.show_recording(
            self._source_label(path, name, root), hms(event["elapsed"]),
            human(event["size"]),
            "%.1f Mbps" % mbps if mbps else tr("측정 중"),
            tr("%.1f초 전 증가") % since, os.path.basename(path))
        return True

    def _source_label(self, path, name, root):
        """녹화 화면 위쪽에 적는 이름입니다.

        ShadowPlay 는 게임마다 만드는 하위 폴더(게임 이름)를 적고, 한 폴더에
        모아 저장하는 AVerMedia·Veyra 는 프로그램 이름을 적습니다.
        """
        if name and name != SHADOWPLAY:
            return name
        return folder_label(path, [root] if root else self.dirs)

    def _handle(self, event):
        kind = event.get("kind")
        if kind == "state":
            # 맨 아래 줄은 녹화 화면에만 보이므로 _apply_state() 가 그 화면일
            # 때만 다시 적습니다. 월페이퍼에서 매 틱 적던 일을 덜었습니다.
            self.last_update = system_time.strftime("%H:%M:%S")
            self._apply_state(event)
        elif kind == "start":
            name, root = recorder_of(event["path"], self._watching)
            self._active_root = root
            # 새 녹화의 첫 값으로 바꿔 둡니다. 첫 폴링 값이 오기 전에 화면이 바뀌어도
            # 이전 녹화의 경과·용량·파일 이름이 섞여 보이지 않습니다.
            self._last_state = {"kind": "state", "active": True, "path": event["path"],
                                "elapsed": 0.0, "size": event.get("size") or 0,
                                "mbps": None, "since_growth": 0.0}
            self._set_recording(True)
            shown = relative_path(event["path"], [root] if root else self.dirs)
            if name and name != SHADOWPLAY:
                # 한 폴더에 모아 저장하는 프로그램은 파일 이름만으로는 어디서 온
                # 녹화인지 알 수 없으므로 프로그램 이름을 앞에 붙입니다.
                shown = "%s · %s" % (name, shown)
            self.add_log("[시작] " + shown, "시작", shown)
        elif kind == "stop":
            path = event.get("path")
            if path:
                source, _root = recorder_of(path, self._watching)
                self.history.appendleft(Recording(
                    source, path, system_time.strftime("%Y-%m-%d %H:%M:%S"),
                    event["dur"], event["peak"]))
                if self._history_window is not None and self._history_window.window.winfo_exists():
                    self._history_window.refresh(self.history)
            self._active_root = ""
            self._last_state = None
            self.session_count += 1
            self.add_log("[중단]", "중단", (
                "%s · %s · %s", event.get("reason", ""), hms(event["dur"]),
                human(event["peak"])))
            self._set_recording(False)
        elif kind == "health":
            # 감시 스레드가 매 틱 보내므로 상태가 바뀔 때만 다시 적습니다.
            problems = (tuple(event.get("missing") or ()), tuple(event.get("denied") or ()))
            if problems != self._folder_problems:
                self._log_folder_change(problems)
                self._folder_problems = problems
                self._refresh_status()
        elif kind == "error":
            # ``reason`` 은 옮길 수 있는 한국어 원문이고 ``message`` 는 예외 문구입니다.
            reason = event.get("reason", "")
            message = str(event.get("message", ""))
            self.add_log("[오류] " + message, "오류",
                         ("%s: %s", reason, message) if reason else message)

    def _log_folder_change(self, problems):
        """감시 폴더에 문제가 생기거나 풀릴 때 한 번씩 기록합니다."""
        before = set(self._folder_problems[0]) | set(self._folder_problems[1])
        for label, folders in (("찾을 수 없음", problems[0]), ("읽을 권한 없음", problems[1])):
            for folder in folders:
                if folder not in before:
                    log("[감시] 폴더에 접근할 수 없습니다(%s): %s" % (label, folder))
        if before and not any(problems):
            log("[감시] 모든 감시 폴더에 다시 접근할 수 있습니다")

    def _drain(self):
        try:
            while True:
                event = self.queue.get_nowait()
                # 감시를 다시 시작하기 전에 들어온 옛 감시자의 사건은 버립니다. 녹화
                # 중단 사건이 미뤄 둔 설정을 적용하면 같은 차례 안에서도 세대가 바뀌므로
                # 하나씩 꺼낼 때마다 묻습니다.
                if self.event_filter(event):
                    self._handle(event)
        except queue.Empty:
            pass
        except Exception:
            log("[UI 오류] " + traceback.format_exc().rstrip())
        finally:
            if self.disk_watch is not None and self.disk_watch.low != self._low_disks:
                self._low_disks = self.disk_watch.low
                self._refresh_status()
            # stop_wallpaper() 가 멈춘 뒤에는 다시 걸지 않습니다.
            if self._drain_after is not None:
                self._drain_after = self.root.after(100, self._drain)
