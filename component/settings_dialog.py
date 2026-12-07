"""환경설정 창입니다.

사람마다 녹화 폴더와 임시 파일 폴더가 다르므로, 파일을 직접 고쳐 쓰지 않고
창에서 골라 저장할 수 있게 했습니다. 저장하면 config.json 에 적고 감시를
새 설정으로 다시 시작합니다.
"""

import math
import os
import ssl
import threading
import tkinter as tk

from . import cities, dialogs, display, i18n, icons, weather
from .config import LIMITS, RECORDERS, save_config, settings_to_config, within
from .display import primary_rect
from .paths import detail, log
from .scan import folder_state
from .text import fit_text
from .theme import (C_BG, C_DIM, C_FG, C_FIELD, C_LINE, C_MUTED, C_PANEL,
                    C_REC_TEXT, C_SKY, MONO_FAMILIES, UI_FAMILIES, WIN_H, WIN_W,
                    pick_font)

# 960x640 패널 안에 타이틀바까지 들어가야 하므로 넉넉히 잡지 않습니다.
# 높이는 기준값일 뿐이며, 실제로는 내용에 맞춰 늘립니다. 화면 배율이 높으면
# pt 로 지정한 글자가 그만큼 커져서 고정 높이로는 아래쪽이 잘립니다.
DIALOG_W, DIALOG_H = 600, 400
# 주 모니터 작업 영역의 위아래에 남길 여백의 합입니다.
MARGIN = 16
# 작업 영역이 낮을 때 줄 사이 간격을 이만큼으로 줄입니다. (보통 → 좁힘)
TIGHT_GAPS = {9: 3, 3: 1}
# 도시 후보를 보여 주는 목록의 줄 수와 한 줄 높이입니다.
SUGGEST_ROWS = 7
# 글자를 친 뒤 이만큼 쉬면 인터넷에서도 도시를 찾아봅니다. 글자마다 부르면
# 조회가 밀리기만 하고 후보가 늦게 나옵니다.
SUGGEST_DELAY = 320
# 이름이 같은 두 후보가 위도·경도 모두 이만큼(도) 안에 있으면 같은 도시로
# 봅니다. 담아 둔 목록의 좌표는 도시 중심의 대략값이라 지오코딩과 조금 다릅니다.
SAME_PLACE = 0.3
# 모니터 칸 오른쪽 끝과 ▾ 사이, 그리고 칸 왼쪽 안쪽 여백과 글자가 ▾ 앞에서
# 멈출 간격을 더한 값입니다. 가장 긴 한국어 글자(「2번 창보다 작음 → 1번 ·
# 3840×2160」, 234px)가 줄지 않고 들어가게 잡았습니다.
MONITOR_ARROW_PAD = 6
MONITOR_TEXT_PAD = 7


def _merge_places(rows, found):
    """담아 둔 후보 뒤에 인터넷에서 찾은 곳을 덧붙입니다.

    이름만 같고 떨어진 곳(미국의 여러 Portland 등)은 다른 도시로 남기고, 지역
    이름을 나라 앞에 붙여 가립니다. 2.7.4 까지는 이름만 비교해 같은 이름의 두 번째
    도시부터 후보에서 빠졌습니다.
    """
    rows = list(rows)
    for place in found:
        name, country, latitude, longitude = place[:4]
        region = place[4] if len(place) > 4 else ""
        key = cities.fold(name)
        if any(cities.fold(row[0]) == key
               and abs(row[3] - latitude) < SAME_PLACE
               and abs(row[4] - longitude) < SAME_PLACE for row in rows):
            continue
        where = ", ".join(part for part in (region, country) if part)
        rows.append((name, "", where, latitude, longitude))
    return rows


class SettingsDialog:
    def __init__(self, parent, settings, on_apply):
        self.parent = parent
        self.settings = settings
        self.on_apply = on_apply

        self.top = tk.Toplevel(parent)
        self.top.title(i18n.tr("환경설정"))
        self.top.configure(bg=C_BG)
        self.top.resizable(False, False)
        self.top.transient(parent)
        # 본 창이 타이틀바를 쓰지 않으므로 이 창도 맞춥니다. 제목과 닫기
        # 버튼은 위쪽 줄에 직접 그리고, 그 줄을 잡으면 창이 끌립니다.
        self.top.overrideredirect(True)
        self._drag_from = None

        # 글꼴은 pt 가 아니라 픽셀(음수)로 잡습니다. pt 로 두면 화면 배율이
        # 200% 인 환경에서 글자가 두 배가 되어, 창이 본 창(960x640)보다 커집니다.
        self.f_label = pick_font(self.top, UI_FAMILIES, -13)
        self.f_field = pick_font(self.top, UI_FAMILIES, -14)
        self.f_mono = pick_font(self.top, MONO_FAMILIES, -14)
        self.f_head = pick_font(self.top, UI_FAMILIES, -20, "bold")
        self.f_note = pick_font(self.top, UI_FAMILIES, -12)
        self.folder_icon = tk.PhotoImage(data=icons.FOLDER_LIT)

        # 도시 후보 상태입니다. 조회는 다른 스레드에서 하고, 화면은 Tk 스레드
        # 에서만 건드립니다. ``_suggest_seq`` 는 마지막 요청의 번호이며 그보다
        # 앞선 요청의 결과는 버립니다. Esc 로 접거나 후보를 고르면 번호를 올려
        # 아직 오지 않은 결과가 목록을 다시 펼치지 못하게 합니다.
        self._city_pick = None
        self._city_quiet = False
        self._suggestions = []
        self._suggest_texts = []
        self._suggest_seq = 0
        self._suggest_pending = False
        self._suggest_after = None
        self._suggest_poll = None
        self._suggest_lock = threading.Lock()
        self._suggest_ready = None
        self._suggest_window = None
        self._suggest_list = None
        self._ssl = ssl.create_default_context()
        # 저장할 때 인터넷으로 찾는 도시입니다. 조회하는 동안 창이 멈추지
        # 않도록 다른 스레드에 맡기고 결과는 ``_poll_city`` 가 받습니다.
        self._city_lookup = None
        self._city_ready = None
        self._city_poll = None
        self._city_found = None
        # 모니터 고르기 상태입니다. 값은 config.json 의 monitor(-1 이면 자동)
        # 그대로이고, 목록은 펼칠 때마다 연결된 모니터를 다시 읽어 만듭니다.
        self._monitor_value = -1
        self._monitor_rects = []
        self._monitor_rows = []
        self._monitor_window = None
        self._monitor_list = None

        self._build()
        self._fill(settings)
        self._place()

        self.top.bind("<Escape>", lambda _event: self.close())
        # 모니터 목록을 펼친 채 창의 다른 곳을 누르면 목록을 접습니다.
        self.top.bind("<Button-1>", lambda _event: self._hide_monitors(), add="+")
        self.top.protocol("WM_DELETE_WINDOW", self.close)
        self.top.grab_set()
        self.top.focus_force()

    # ------------------------------------------------------------ 구성

    def _title_bar(self, parent):
        """제목과 닫기 버튼을 직접 그린 위쪽 줄입니다.

        타이틀바가 없으므로 이 줄이 그 몫을 합니다. 아무 데나 잡아 끌면 창이
        따라오고, 오른쪽 끝의 × 로 닫습니다.
        """
        bar = tk.Frame(parent, bg=C_PANEL)
        bar.pack(fill="x", side="top")
        try:
            # PhotoImage 는 참조를 잃으면 지워지므로 창이 사는 동안 붙듭니다.
            self.app_icon = tk.PhotoImage(data=icons.APP_16)
            tk.Label(bar, image=self.app_icon, bg=C_PANEL, bd=0,
                     highlightthickness=0).pack(side="left", padx=(12, 8), pady=8)
        except tk.TclError as error:
            self.app_icon = None
            log("[설정] 창 아이콘을 넣지 못했습니다: %s" % error)
        title = self._label(bar, i18n.tr("환경설정"), font=self.f_field, color=C_FG,
                            bg=C_PANEL)
        title.pack(side="left", pady=8)
        close = tk.Label(bar, text="×", font=self.f_head, bg=C_PANEL, fg=C_DIM,
                         bd=0, padx=12, highlightthickness=0, cursor="hand2")
        close.pack(side="right")
        close.bind("<Button-1>", lambda _e: self.close())
        close.bind("<Enter>", lambda _e: close.configure(fg=C_FG))
        close.bind("<Leave>", lambda _e: close.configure(fg=C_DIM))
        for widget in (bar, title):
            widget.bind("<Button-1>", self._drag_start)
            widget.bind("<B1-Motion>", self._drag_move)
        return bar

    def _drag_start(self, event):
        self._drag_from = (event.x_root - self.top.winfo_x(),
                           event.y_root - self.top.winfo_y())

    def _drag_move(self, event):
        if self._drag_from is None:
            return
        self.top.geometry("+%d+%d" % (event.x_root - self._drag_from[0],
                                      event.y_root - self._drag_from[1]))

    def _place(self):
        """주 모니터 한가운데에 놓되, 그 화면 밖으로 나가지 않게 다듬습니다.

        본 창은 작은 보조 모니터에 떠 있으므로, 설정을 고치는 창은 사용자가
        보고 있는 주 모니터에 띄웁니다.

        높이는 내용이 요구하는 만큼 씁니다(:meth:`_fit`).
        """
        self.parent.update_idletasks()
        (m_left, m_top, m_width, m_height), width, height = self._fit()
        left = m_left + (m_width - width) // 2
        top = m_top + (m_height - height) // 2
        # 타이틀바가 없는 창은 Z 순서를 스스로 지키지 못해서, 월페이퍼가 다시
        # 그려질 때마다 본 창 뒤로 숨습니다. 잠깐 쓰는 창이므로 맨 위에 둡니다.
        # **자리를 잡기 전에 걸어야 합니다.** 이 속성을 나중에 주면 Tk 가 창을
        # 다시 만들면서 방금 지정한 위치를 0,0 으로 되돌립니다.
        self.top.attributes("-topmost", True)
        self.top.lift()
        self.top.geometry("%dx%d+%d+%d" % (width, height,
                                           max(m_left, left), max(m_top, top)))
        self._placed = True

    def _fit(self):
        """작업 영역 안에서 쓸 (작업 영역, 너비, 높이) 를 정합니다.

        화면 배율이 높으면 글자가 커지므로 창을 고정 높이로 두지 않고 내용이
        요구하는 만큼 씁니다. 작업 영역이 그보다 낮으면(960x640 패널이 주 모니터
        이거나 작업 표시줄이 같은 화면에 있을 때) 먼저 줄 사이 간격을 줄이고,
        그래도 넘치면 칸 아래 설명 두 줄을 감춥니다. 오류 안내와 저장·취소
        단추는 본문 밖에 있으므로 본문이 잘리더라도 늘 보입니다.
        """
        area = primary_rect() or (
            0, 0, self.top.winfo_screenwidth(), self.top.winfo_screenheight())
        room = area[3] - MARGIN
        for level in range(3):
            self._compact(level)
            self.top.update_idletasks()
            if self.top.winfo_reqheight() <= room:
                break
        width = min(max(DIALOG_W, self.top.winfo_reqwidth()), area[2] - MARGIN)
        height = min(max(DIALOG_H, self.top.winfo_reqheight()), room)
        return area, width, height

    def _compact(self, level):
        """0 은 보통 간격, 1 은 줄 사이를 좁힘, 2 는 설명 두 줄까지 감춤입니다."""
        if level == getattr(self, "_level", 0):
            return
        self._level = level
        for widget, (top, bottom) in self._gaps:
            if level:
                top = TIGHT_GAPS.get(top, top)
            widget.grid_configure(pady=(top, bottom))
        for note in self._notes:
            if level >= 2:
                note.grid_remove()
            else:
                note.grid()

    def _say(self, text):
        """오류·안내 한 줄을 적고, 줄 수가 바뀌었으면 창 높이를 다시 맞춥니다."""
        self.message.config(text=text)
        if not getattr(self, "_placed", False):
            return
        (m_left, m_top, m_width, m_height), width, height = self._fit()
        if (width, height) == (self.top.winfo_width(), self.top.winfo_height()):
            return
        # 사용자가 옮겨 둔 자리는 지키되, 늘어난 아래쪽이 작업 영역을 넘으면 올립니다.
        left = min(max(self.top.winfo_x(), m_left), m_left + m_width - width)
        top = min(max(self.top.winfo_y(), m_top), m_top + m_height - height)
        self.top.geometry("%dx%d+%d+%d" % (width, height, left, top))

    def _label(self, parent, text, font=None, color=C_MUTED, bg=C_BG,
               wrap=0):
        return tk.Label(parent, text=text, font=font or self.f_label, bg=bg,
                        fg=color, anchor="w", justify="left", bd=0, padx=0,
                        pady=0, highlightthickness=0, wraplength=wrap)

    def _entry(self, parent, width=None, mono=False):
        entry = tk.Entry(parent, font=self.f_mono if mono else self.f_field,
                         bg=C_FIELD, fg=C_FG, insertbackground=C_FG,
                         relief="flat", highlightthickness=1,
                         highlightbackground=C_LINE, highlightcolor=C_SKY,
                         disabledbackground=C_FIELD)
        if width:
            entry.configure(width=width)
        return entry

    def _folder_row(self, parent, row, title):
        """제목과 경로 칸, 폴더 고르기 단추로 두 줄을 씁니다."""
        self._label(parent, title).grid(row=row, column=0, columnspan=3,
                                        sticky="w", pady=(9, 2))
        entry = self._entry(parent)
        entry.grid(row=row + 1, column=0, columnspan=2, sticky="we", ipady=4)
        # 고쳐 적기 시작하면 접근할 수 없다는 빨간 테두리를 거둡니다.
        entry.bind("<KeyRelease>",
                   lambda _event: entry.configure(highlightbackground=C_LINE), add="+")
        button = tk.Button(parent, image=self.folder_icon, bg=C_FIELD,
                           activebackground=C_LINE, relief="flat", bd=0,
                           highlightthickness=0, cursor="hand2",
                           command=lambda: self._browse(entry))
        button.grid(row=row + 1, column=2, sticky="we", padx=(6, 0), ipadx=8)
        return entry

    def _number_row(self, parent, row, left_title, right_title):
        self._label(parent, left_title).grid(row=row, column=0, sticky="w",
                                             pady=(9, 2))
        self._label(parent, right_title).grid(row=row, column=1, sticky="w",
                                              padx=(14, 0), pady=(9, 2))
        left = self._entry(parent, mono=True)
        left.grid(row=row + 1, column=0, sticky="we", ipady=4)
        right = self._entry(parent, mono=True)
        right.grid(row=row + 1, column=1, sticky="we", padx=(14, 0), ipady=4)
        return left, right

    def _build(self):
        # 테두리가 없는 창이라 배경에 묻히지 않도록 한 줄 선을 두릅니다.
        self.top.configure(highlightthickness=1, highlightbackground=C_LINE,
                           highlightcolor=C_LINE)
        self._title_bar(self.top)
        # 아래쪽 버튼 줄을 먼저 붙여야 합니다. expand 를 쓰는 본문을 먼저 붙이면
        # 본문이 남는 자리를 모두 가져가서 버튼이 잘립니다.
        footer = tk.Frame(self.top, bg=C_PANEL)
        footer.pack(fill="x", side="bottom")
        self._label(footer, i18n.tr("저장하면 config.json 에 적고 감시를 다시 시작합니다."),
                    font=self.f_note, bg=C_PANEL).pack(
            side="left", padx=18, pady=11)
        self.b_save = self._button(footer, i18n.tr("저장"), self.save, C_SKY, "#0b0b0d")
        self.b_save.pack(side="right", padx=(6, 18), pady=9)
        self._button(footer, i18n.tr("취소"), self.close, C_FIELD, C_DIM).pack(
            side="right", pady=9)
        # 오류 안내는 본문 밖, 버튼 줄 바로 위에 둡니다. 작업 영역이 낮아 본문의
        # 아래쪽이 잘려도 이 줄과 버튼은 남습니다.
        self.message = self._label(self.top, "", font=self.f_note, color=C_REC_TEXT,
                                   wrap=DIALOG_W - 48)
        self.message.pack(fill="x", side="bottom", padx=18, pady=(8, 0))

        body = tk.Frame(self.top, bg=C_BG)
        body.pack(fill="both", expand=True, padx=18, pady=(4, 0))
        body.columnconfigure(0, weight=1, uniform="col")
        body.columnconfigure(1, weight=1, uniform="col")
        body.columnconfigure(2, minsize=44)

        # 녹화 프로그램마다 저장 폴더가 따로 있습니다. 쓰지 않는 프로그램은
        # 비워 두면 그 프로그램은 보지 않습니다.
        self.e_folders = {}
        for index, (key, _config_key, _name, title) in enumerate(RECORDERS):
            self.e_folders[key] = self._folder_row(
                body, 1 + index * 2, i18n.tr("%s 녹화 폴더") % title)
        self.e_dir = self.e_folders["dirs"]
        # 960x640 패널에 맞추려고 설명은 세 칸 아래 한 줄로만 둡니다.
        folder_note = self._label(
            body, i18n.tr("녹화 중에 파일이 커지는 폴더입니다. 하위 폴더까지 "
                          "보며, 쓰지 않는 프로그램은 비워 둡니다."),
            font=self.f_note, color=C_MUTED, wrap=DIALOG_W - 48)
        folder_note.grid(row=7, column=0, columnspan=3, sticky="w", pady=(3, 0))

        self.e_interval, self.e_stall = self._number_row(
            body, 8, i18n.tr("폴링 주기 (초)"), i18n.tr("중단 판정 시간 (초)"))
        self.e_min_size, self.e_min_growth = self._number_row(
            body, 10, i18n.tr("최소 파일 크기 (MB)"), i18n.tr("시작 판정 증가량 (KB)"))

        self._label(body, i18n.tr("표시할 모니터")).grid(
            row=12, column=0, sticky="w", pady=(9, 2))
        self._label(body, i18n.tr("날씨를 볼 도시")).grid(
            row=12, column=1, sticky="w", padx=(14, 0), pady=(9, 2))
        # 번호를 적는 대신 연결된 모니터 가운데에서 고릅니다. 칸에는 고른 값과
        # 함께, 자동 선택이나 대체로 실제로 창을 놓을 모니터를 적습니다.
        # 입력 칸과 높이를 맞추려고 읽기 전용 Entry 를 씁니다.
        self.v_monitor = tk.StringVar(master=self.top)
        self.e_monitor = self._entry(body)
        self.e_monitor.configure(textvariable=self.v_monitor, state="readonly",
                                 readonlybackground=C_FIELD, cursor="hand2",
                                 exportselection=False)
        self.e_monitor.grid(row=13, column=0, sticky="we", ipady=4)
        self._monitor_arrow = tk.Label(
            self.e_monitor, text="\u25be", font=self.f_field, bg=C_FIELD, fg=C_DIM,
            bd=0, padx=0, pady=0, highlightthickness=0, cursor="hand2")
        self._monitor_arrow.place(relx=1.0, x=-MONITOR_ARROW_PAD, rely=0.5, anchor="e")
        for widget in (self.e_monitor, self._monitor_arrow):
            widget.bind("<Button-1>", self._toggle_monitors)
            # 읽기 전용 칸의 글자 고르기는 막습니다.
            for sequence in ("<B1-Motion>", "<Double-Button-1>", "<Triple-Button-1>"):
                widget.bind(sequence, lambda _e: "break")
        self.e_monitor.bind("<Down>", lambda _e: self._monitor_key(1))
        self.e_monitor.bind("<Up>", lambda _e: self._monitor_key(-1))
        self.e_monitor.bind("<Return>", self._monitor_enter)
        self.e_monitor.bind("<space>", self._monitor_enter)
        self.e_monitor.bind("<Escape>", self._monitor_escape)
        self.e_monitor.bind("<Tab>", lambda _e: self._hide_monitors(), add="+")
        self.e_monitor.bind("<Configure>", lambda _e: self._show_monitor(), add="+")
        self.e_city = self._entry(body)
        self.e_city.grid(row=13, column=1, sticky="we", padx=(14, 0), ipady=4)
        # 키를 뗄 때가 아니라 글자가 바뀔 때 찾습니다. 한글·일본어 입력기는 조합을
        # 마친 글자를 키를 뗀 뒤에 넣거나(마지막 음절), 키 없이 넣으므로(Enter 로
        # 확정) 키 이벤트만 보면 마지막 글자가 빠진 채로 찾습니다.
        self.v_city = tk.StringVar(master=self.top)
        self.e_city.configure(textvariable=self.v_city)
        self.v_city.trace_add("write", self._city_typed)
        self.e_city.bind("<Down>", lambda _e: self._move_suggestion(1))
        self.e_city.bind("<Up>", lambda _e: self._move_suggestion(-1))
        self.e_city.bind("<Return>", self._take_suggestion)
        self.e_city.bind("<Escape>", self._city_escape)
        city_note = self._label(
            body, i18n.tr("도시는 Seo 까지만 적어도 Seoul 이 후보로 나옵니다. "
                          "골라 두면 그 좌표를 함께 저장합니다."),
            font=self.f_note, color=C_MUTED, wrap=DIALOG_W - 48)
        city_note.grid(row=14, column=0, columnspan=3, sticky="w", pady=(3, 0))
        self._notes = (folder_note, city_note)

        # 화면에 쓰는 말입니다. 고르는 창을 따로 띄우지 않고 한 줄에 늘어놓아,
        # 지금 무엇이 골라져 있는지 열자마자 보이게 했습니다.
        self._label(body, i18n.tr("화면에 쓰는 말")).grid(
            row=15, column=0, columnspan=3, sticky="w", pady=(9, 2))
        languages = tk.Frame(body, bg=C_BG)
        languages.grid(row=16, column=0, columnspan=3, sticky="w")
        self.v_language = tk.StringVar(value=i18n.language())
        for code, label in i18n.LANGUAGES:
            tk.Radiobutton(
                languages, text=label, value=code, variable=self.v_language,
                font=self.f_label, bg=C_BG, fg=C_DIM, selectcolor=C_FIELD,
                activebackground=C_BG, activeforeground=C_FG, bd=0,
                highlightthickness=0, anchor="w",
                cursor="hand2").pack(side="left", padx=(0, 14))

        checks = tk.Frame(body, bg=C_BG)
        checks.grid(row=17, column=0, columnspan=3, sticky="w", pady=(9, 0))
        self.v_topmost = tk.BooleanVar()
        self.v_beep = tk.BooleanVar()
        self.v_reduce_motion = tk.BooleanVar()
        self.v_audio_bars = tk.BooleanVar()
        for text, var in ((i18n.tr("항상 위"), self.v_topmost),
                          (i18n.tr("알림음"), self.v_beep),
                          (i18n.tr("움직임 줄이기"), self.v_reduce_motion),
                          (i18n.tr("소리 막대"), self.v_audio_bars)):
            tk.Checkbutton(
                checks, text=text, variable=var, font=self.f_label, bg=C_BG,
                fg=C_DIM, selectcolor=C_FIELD, activebackground=C_BG,
                activeforeground=C_FG, bd=0, highlightthickness=0,
                anchor="w", cursor="hand2").pack(side="left", padx=(0, 12))

        # 작업 영역이 낮을 때 :meth:`_compact` 가 줄일 위쪽 간격을 기억해 둡니다.
        self._gaps = []
        for widget in body.grid_slaves():
            pady = widget.grid_info()["pady"]
            parts = [int(str(value)) for value in (
                pady if isinstance(pady, (tuple, list)) else str(pady).split())]
            if parts[0] in TIGHT_GAPS:
                self._gaps.append((widget, (parts[0], parts[-1])))

    def _button(self, parent, text, command, bg, fg):
        return tk.Button(parent, text=text, command=command, font=self.f_field,
                         bg=bg, fg=fg, activebackground=bg, activeforeground=fg,
                         relief="flat", bd=0, highlightthickness=0,
                         cursor="hand2", padx=18, pady=6)

    def _fill(self, settings):
        # 칸마다 처음 채운 글자를 기억합니다. 저장할 때 글자가 그대로인 칸은
        # 지금 값을 그대로 씁니다(:meth:`_collect`).
        self._shown = {}

        def put(entry, value):
            entry.delete(0, "end")
            entry.insert(0, str(value))
            self._shown[entry] = str(value).strip()

        troubled = False
        for key, entry in self.e_folders.items():
            folders = settings.get(key) or []
            put(entry, folders[0] if folders else "")
            # 월페이퍼는 경고의 개수만 적으므로, 어느 폴더인지는 여기에서 빨간
            # 테두리로 보여 줍니다. 칸에 보이지 않는 뒤쪽 경로도 함께 봅니다.
            bad = any(folder_state(path) for path in folders)
            entry.configure(highlightbackground=C_REC_TEXT if bad else C_LINE)
            troubled = troubled or bad
        if troubled:
            self._say(i18n.tr("빨간 테두리의 폴더에 접근할 수 없습니다. 경로를 확인하십시오."))
        put(self.e_interval, "%.1f" % settings["interval"])
        put(self.e_stall, "%.1f" % settings["stall"])
        put(self.e_min_size, "%.0f" % (settings["min_size"] / 1048576.0))
        put(self.e_min_growth, "%.0f" % (settings["min_growth"] / 1024.0))
        self._monitor_value = settings["monitor"]
        self._monitor_rects = display.monitor_rects()
        self._show_monitor()
        name = str(settings.get("city") or "")
        self._city_quiet = True
        try:
            put(self.e_city, name)
        finally:
            self._city_quiet = False
        if name:
            found = cities.find(name)
            self._city_pick = (name, found[2] if found else "",
                               settings.get("latitude"), settings.get("longitude"))
        self.v_topmost.set(settings["topmost"])
        self.v_beep.set(settings["beep"])
        self.v_reduce_motion.set(settings.get("reduce_motion", False))
        self.v_audio_bars.set(settings.get("show_audio_bars", True))
        self.v_language.set(settings.get("language", i18n.DEFAULT))

    # ------------------------------------------------------------ 모니터 고르기

    def _monitor_name(self, rects, number):
        """모니터를 「2번 · 960×640」처럼 적습니다. 번호는 1부터 셉니다.

        해상도까지 같은 모니터가 둘 이상이면 왼쪽 위 좌표를 붙여 가립니다.
        """
        rect = rects[number]
        text = "%s · %d×%d" % (i18n.tr("%d번") % (number + 1), rect[2], rect[3])
        if sum(1 for other in rects if other[2:] == rect[2:]) > 1:
            text += "  (%d, %d)" % (rect[0], rect[1])
        return text

    def _monitor_text(self, value, rects):
        """칸에 적을 글자입니다. 고른 값과 실제로 창을 놓을 모니터를 함께 적습니다."""
        number, reason = display.choose_monitor(value, rects)
        if number is None:
            # 모니터 목록을 읽지 못했습니다. 고른 값만 적습니다.
            return i18n.tr("자동") if value < 0 else i18n.tr("%d번") % (value + 1)
        result = self._monitor_name(rects, number)
        if reason == display.CHOSEN:
            return result
        if reason == display.AUTO:
            return "%s → %s" % (i18n.tr("자동"), result)
        why = i18n.tr("연결 안 됨") if reason == display.MISSING else i18n.tr("창보다 작음")
        return "%s %s → %s" % (i18n.tr("%d번") % (value + 1), why, result)

    def _monitor_choices(self, rects):
        """목록에 펼칠 (설정 값, 글자) 줄입니다. 맨 위는 자동입니다."""
        rows = [(-1, self._monitor_text(-1, rects))]
        primary = display.primary_index(rects)
        for number, rect in enumerate(rects[:LIMITS["monitor"][1] + 1]):
            parts = [self._monitor_name(rects, number)]
            if number == primary:
                parts.append(i18n.tr("주 모니터"))
            if rect[2] < WIN_W or rect[3] < WIN_H:
                parts.append(i18n.tr("창보다 작음"))
            rows.append((number, " · ".join(parts)))
        # 지금 연결되지 않은 번호를 골라 두었으면 그 값도 남겨 고를 수 있게 합니다.
        # 모니터를 다시 연결하면 그 화면으로 돌아가야 하기 때문입니다.
        if self._monitor_value >= len(rects):
            rows.append((self._monitor_value, "%s · %s" % (
                i18n.tr("%d번") % (self._monitor_value + 1), i18n.tr("연결 안 됨"))))
        return rows

    def _show_monitor(self):
        """칸의 글자를 고른 값에 맞춥니다. 칸보다 길면 끝을 줄입니다."""
        text = self._monitor_text(self._monitor_value, self._monitor_rects)
        room = (self.e_monitor.winfo_width() - MONITOR_ARROW_PAD
                - self._monitor_arrow.winfo_reqwidth() - MONITOR_TEXT_PAD)
        if room > 0:
            text = fit_text(text, self.f_field, room)
        if self.v_monitor.get() != text:
            self.v_monitor.set(text)

    def _monitors_shown(self):
        return bool(self._monitor_window is not None
                    and self._monitor_window.winfo_ismapped())

    def _open_monitors(self):
        """연결된 모니터를 다시 읽어 칸 아래에 펼칩니다."""
        self._cancel_online()
        self._hide_suggestions()
        self._monitor_rects = display.monitor_rects()
        self._show_monitor()
        self._monitor_rows = self._monitor_choices(self._monitor_rects)
        if self._monitor_window is None:
            self._monitor_window, self._monitor_list = self._drop_list(
                self._click_monitor)
        values = [value for value, _text in self._monitor_rows]
        selected = values.index(self._monitor_value) if self._monitor_value in values else 0
        self._drop_below(self._monitor_window, self._monitor_list, self.e_monitor,
                         [text for _value, text in self._monitor_rows], selected)
        self.e_monitor.focus_set()

    def _hide_monitors(self):
        if self._monitors_shown():
            self._monitor_window.withdraw()

    def _toggle_monitors(self, _event=None):
        if self._monitors_shown():
            self._hide_monitors()
        else:
            self._open_monitors()
        return "break"

    def _pick_monitor(self, index):
        if 0 <= index < len(self._monitor_rows):
            self._monitor_value = self._monitor_rows[index][0]
            self._show_monitor()
        self._hide_monitors()
        self.e_monitor.focus_set()
        self._say("")

    def _click_monitor(self, event):
        self._pick_monitor(self._monitor_list.nearest(event.y))
        return "break"

    def _monitor_key(self, step):
        """위·아래 화살표로 목록을 펼치고, 펼쳐져 있으면 고를 줄을 옮깁니다."""
        if not self._monitors_shown():
            self._open_monitors()
            return "break"
        size = self._monitor_list.size()
        picked = self._monitor_list.curselection()
        index = max(0, min(size - 1, (picked[0] if picked else 0) + step))
        self._monitor_list.selection_clear(0, "end")
        self._monitor_list.selection_set(index)
        self._monitor_list.see(index)
        return "break"

    def _monitor_enter(self, _event=None):
        if not self._monitors_shown():
            self._open_monitors()
            return "break"
        picked = self._monitor_list.curselection()
        self._pick_monitor(picked[0] if picked else 0)
        return "break"

    def _monitor_escape(self, _event=None):
        """목록이 펼쳐져 있으면 그것만 접고 창은 그대로 둡니다."""
        if not self._monitors_shown():
            return None
        self._hide_monitors()
        return "break"

    # ------------------------------------------------------------ 도시 찾기

    def _city_typed(self, *_args):
        """도시 칸의 글자가 바뀔 때마다 후보를 새로 고칩니다.

        목록에 담아 둔 도시로 먼저 채워 곧바로 보여 주고, 손을 잠깐 멈추면
        인터넷에서도 찾아 목록에 없는 곳을 뒤에 덧붙입니다. 창을 열 때나 후보를
        골라 앱이 글자를 넣을 때는 찾지 않습니다.
        """
        if self._city_quiet:
            return
        text = self.e_city.get().strip()
        self._show_suggestions(cities.match(text))
        if self._suggest_after is not None:
            self.top.after_cancel(self._suggest_after)
            self._suggest_after = None
        if len(text) >= 2:
            self._suggest_after = self.top.after(
                SUGGEST_DELAY, lambda: self._ask_online(text))

    def _ask_online(self, text):
        """지오코딩으로 도시를 찾습니다. 조회는 다른 스레드가 맡습니다."""
        self._suggest_after = None
        self._suggest_seq += 1
        self._suggest_pending = True
        seq = self._suggest_seq

        def work():
            found = weather.geocode(text, 8, self._ssl)
            with self._suggest_lock:
                # 늦게 끝난 앞선 요청이 이미 도착한 새 결과를 덮지 않게 합니다.
                if self._suggest_ready is None or self._suggest_ready[0] < seq:
                    self._suggest_ready = (seq, text, found)

        threading.Thread(target=work, name="geocode", daemon=True).start()
        if self._suggest_poll is None:
            self._suggest_poll = self.top.after(80, self._poll_online)

    def _cancel_online(self):
        """기다리던 조회를 버립니다. 결과가 와도 후보를 다시 펼치지 않습니다."""
        if self._suggest_after is not None:
            self.top.after_cancel(self._suggest_after)
            self._suggest_after = None
        self._suggest_seq += 1
        self._suggest_pending = False

    def _poll_online(self):
        """조회 결과를 Tk 스레드에서 받습니다. Tk 는 여기에서만 건드립니다.

        앞선 요청의 결과가 먼저 오면 버리고 마지막 요청의 결과를 계속
        기다립니다. 2.7.4 까지는 여기서 기다리기를 그만두어, 마지막 결과가
        오지 않은 것처럼 남았습니다.
        """
        self._suggest_poll = None
        with self._suggest_lock:
            ready, self._suggest_ready = self._suggest_ready, None
        if ready is not None and ready[0] == self._suggest_seq:
            self._suggest_pending = False
            seq, text, found = ready
            # 그새 달라진 입력에는 맞지 않으니 버립니다.
            if text == self.e_city.get().strip():
                self._show_suggestions(_merge_places(cities.match(text), found))
            return
        if self._suggest_pending:
            self._suggest_poll = self.top.after(80, self._poll_online)

    def _suggest_text(self, row):
        name, korean, country = row[0], row[1], row[2]
        head = "%s (%s)" % (name, korean) if korean and korean != name else name
        return "   " + (("%s, %s" % (head, country)) if country else head)

    def _show_suggestions(self, rows):
        """입력 칸 바로 아래에 후보를 펼칩니다.

        이름과 지역, 나라까지 같은 후보가 둘 이상이면 좌표를 덧붙여 가립니다.
        """
        self._suggestions = list(rows)[:SUGGEST_ROWS]
        texts = [self._suggest_text(row) for row in self._suggestions]
        self._suggest_texts = [
            "%s  (%.2f, %.2f)" % (text, row[3], row[4]) if texts.count(text) > 1
            else text for text, row in zip(texts, self._suggestions)]
        if not self._suggestions:
            self._hide_suggestions()
            return
        self._hide_monitors()
        if self._suggest_window is None:
            self._suggest_window, self._suggest_list = self._drop_list(
                self._click_suggestion)
        self._drop_below(self._suggest_window, self._suggest_list, self.e_city,
                         self._suggest_texts, 0)

    def _drop_list(self, on_click):
        """입력 칸 아래에 펼칠 목록 창을 만듭니다. 도시 후보와 모니터가 함께 씁니다."""
        window = tk.Toplevel(self.top)
        window.overrideredirect(True)
        window.configure(bg=C_LINE)
        window.attributes("-topmost", True)
        listbox = tk.Listbox(
            window, font=self.f_field, bg=C_FIELD, fg=C_FG,
            selectbackground=C_SKY, selectforeground="#0b0b0d",
            relief="flat", bd=0, highlightthickness=0, activestyle="none",
            exportselection=False)
        listbox.pack(fill="both", expand=True, padx=1, pady=1)
        listbox.bind("<Button-1>", on_click)
        return window, listbox

    def _drop_below(self, window, listbox, anchor, texts, selected):
        """목록에 줄을 채우고 칸 바로 아래에 펼칩니다."""
        listbox.delete(0, "end")
        for text in texts:
            listbox.insert("end", text)
        listbox.configure(height=min(SUGGEST_ROWS, len(texts)))
        listbox.selection_clear(0, "end")
        listbox.selection_set(selected)
        listbox.see(selected)
        window.deiconify()
        window.update_idletasks()
        # 나라 이름까지 들어가면 입력 칸보다 넓으므로 가장 긴 줄에 맞춥니다.
        # 대신 창 오른쪽 끝을 넘지 않게 자릅니다.
        wide = max(self.f_field.measure(text) for text in texts)
        left = anchor.winfo_rootx()
        room = self.top.winfo_rootx() + self.top.winfo_width() - left
        width = max(anchor.winfo_width(), min(room, wide + 24))
        top = anchor.winfo_rooty() + anchor.winfo_height()
        height = window.winfo_reqheight()
        # 화면 아래로 넘어가면 입력 칸 위쪽으로 펼칩니다.
        if top + height > self.top.winfo_screenheight() - 8:
            top = max(0, anchor.winfo_rooty() - height)
        window.geometry("%dx%d+%d+%d" % (width, height, left, top))

    def _hide_suggestions(self):
        self._suggestions = []
        if self._suggest_window is not None:
            self._suggest_window.withdraw()

    def _move_suggestion(self, step):
        if not self._suggestions:
            return None
        size = self._suggest_list.size()
        picked = self._suggest_list.curselection()
        index = picked[0] + step if picked else (0 if step > 0 else size - 1)
        index = max(0, min(size - 1, index))
        self._suggest_list.selection_clear(0, "end")
        self._suggest_list.selection_set(index)
        self._suggest_list.see(index)
        return "break"

    def _take_suggestion(self, _event=None):
        if not self._suggestions:
            return None
        picked = self._suggest_list.curselection()
        self._choose_city(self._suggestions[picked[0] if picked else 0])
        return "break"

    def _click_suggestion(self, event):
        index = self._suggest_list.nearest(event.y)
        if 0 <= index < len(self._suggestions):
            self._choose_city(self._suggestions[index])
        return "break"

    def _city_escape(self, _event):
        """후보가 펼쳐져 있으면 그것만 접고 창은 그대로 둡니다.

        기다리던 인터넷 조회도 함께 버립니다. 같은 검색어의 결과가 늦게 와서
        접은 목록을 다시 펼치지 않게 하기 위해서입니다.
        """
        if not self._suggestions:
            return None
        self._cancel_online()
        self._hide_suggestions()
        return "break"

    def _choose_city(self, row):
        name, _korean, country, latitude, longitude = row
        self._city_pick = (name, country, latitude, longitude)
        self._cancel_online()
        self._city_quiet = True
        try:
            self.e_city.delete(0, "end")
            self.e_city.insert(0, name)
        finally:
            self._city_quiet = False
        self._hide_suggestions()
        self.e_city.focus_set()
        self.e_city.icursor("end")
        self._say("")

    def _resolve_city(self):
        """적어 둔 도시를 좌표로 바꿉니다. 못 찾으면 이름이 ``None`` 입니다."""
        text = self.e_city.get().strip()
        if not text:
            self._say(i18n.tr("날씨를 볼 도시를 적으십시오."))
            return None, 0.0, 0.0
        if self._city_pick and cities.fold(self._city_pick[0]) == cities.fold(text):
            return self._city_pick[0], self._city_pick[2], self._city_pick[3]
        found = cities.find(text)
        if found:
            return found[0], found[3], found[4]
        if self._city_found and self._city_found[0] == text:
            return self._city_found[1:]
        # 후보를 고르지 않고 그대로 저장할 때만 인터넷으로 한 번 찾습니다.
        # 결과가 오면 저장을 이어 가므로 여기서는 아직 모른다고 답합니다.
        self._lookup_city(text)
        return None, 0.0, 0.0

    def _lookup_city(self, text):
        """적어 둔 도시를 인터넷으로 찾습니다. 조회는 다른 스레드가 맡습니다."""
        self._city_lookup = text
        self.b_save.config(state="disabled")
        self._say(i18n.tr("도시를 찾는 중…"))

        def work():
            try:
                rows = weather.geocode(text, 1, self._ssl)
            except Exception:
                rows = []
            with self._suggest_lock:
                self._city_ready = (text, rows)

        threading.Thread(target=work, name="geocode-save", daemon=True).start()
        self._city_poll = self.top.after(80, self._poll_city)

    def _poll_city(self):
        """도시 조회 결과를 Tk 스레드에서 받아 저장을 이어 갑니다."""
        self._city_poll = None
        with self._suggest_lock:
            ready, self._city_ready = self._city_ready, None
        if ready is None:
            self._city_poll = self.top.after(80, self._poll_city)
            return
        text, rows = ready
        self._city_lookup = None
        self.b_save.config(state="normal")
        if not rows:
            self._say(i18n.tr("%s 을(를) 찾지 못했습니다. 후보에서 고르십시오.") % text)
            return
        detail("[설정] 도시를 찾았습니다: %s" % (rows[0],))
        self._city_found = (text, rows[0][0], rows[0][2], rows[0][3])
        self._say("")
        self.save()

    # ------------------------------------------------------------ 값 다루기

    def _browse(self, entry):
        current = entry.get().strip()
        start = current if os.path.isdir(current) else None
        chosen = dialogs.askdirectory(parent=self.top, initialdir=start,
                                         title=i18n.tr("폴더 선택"))
        if chosen:
            entry.delete(0, "end")
            entry.insert(0, os.path.normpath(chosen))
            entry.configure(highlightbackground=C_LINE)

    def _untouched(self, entry):
        """창을 열 때 채운 글자에서 손대지 않은 칸인지 봅니다."""
        return entry.get().strip() == self._shown.get(entry)

    def _collect(self):
        """입력값을 검사해서 새 설정을 만듭니다. 잘못되면 None 을 돌려줍니다.

        손대지 않은 칸은 지금 값을 그대로 씁니다. 칸에는 0.25초를 ``0.2`` 로,
        1.5 MiB 를 ``2`` 로 줄여 보여 주므로, 그 글자를 다시 읽으면 건드리지
        않은 값까지 바뀌기 때문입니다. 검사도 바꾼 칸에만 합니다.
        """
        typed = {key: entry.get().strip() for key, entry in self.e_folders.items()}
        if not any(typed.values()):
            self._say(i18n.tr("녹화 폴더를 하나 이상 지정하십시오."))
            return None
        folders = {}
        for key, text in typed.items():
            if self._untouched(self.e_folders[key]):
                # 외장 드라이브를 잠시 뺀 동안에도 다른 설정을 저장할 수 있도록
                # 손대지 않은 폴더는 있는지 다시 묻지 않고 그대로 둡니다.
                continue
            if not text:
                # 비운 칸은 그 프로그램을 보지 않겠다는 뜻이므로 파일로 적어 둔
                # 나머지 경로까지 함께 비웁니다.
                folders[key] = []
                continue
            path = os.path.abspath(os.path.expandvars(text))
            if not os.path.isdir(path):
                self._say(i18n.tr("폴더가 없습니다. 경로를 확인하십시오: %s") % path)
                return None
            # 창에서는 첫 경로만 편집합니다. 파일이나 명령줄로 지정한 나머지
            # 감시 경로까지 지워지지 않도록 그대로 이어 붙입니다.
            folders[key] = [path, *(self.settings.get(key) or [])[1:]]
        # (설정 키, 칸, 읽는 법, 칸의 단위를 바이트로 바꾸는 배수) 입니다.
        fields = (("interval", self.e_interval, float, None),
                  ("stall", self.e_stall, float, None),
                  ("min_size", self.e_min_size, float, 1048576),
                  ("min_growth", self.e_min_growth, float, 1024))
        changed = {}
        try:
            for key, entry, convert, unit in fields:
                if self._untouched(entry):
                    continue
                value = convert(entry.get().strip())
                if isinstance(value, float) and not math.isfinite(value):
                    raise ValueError("유한한 숫자가 아닙니다")
                changed[key] = int(value * unit) if unit else value
        except (ValueError, OverflowError):
            self._say(i18n.tr("숫자 칸에는 숫자만 넣을 수 있습니다."))
            return None
        numbers = {key: changed.get(key, self.settings[key]) for key, *_rest in fields}
        # 모니터는 목록에서만 고르므로 범위를 벗어날 수 없습니다. 연결되지 않은
        # 번호도 그대로 저장합니다. 그 모니터를 다시 연결하면 그리로 돌아갑니다.
        numbers["monitor"] = self._monitor_value
        interval, stall = numbers["interval"], numbers["stall"]
        sizes = [key for key in ("min_size", "min_growth") if key in changed]
        # 범위는 config.json·명령줄과 같은 config.LIMITS 를 씁니다. 파일 쪽은
        # 범위 끝으로 맞추지만, 창에서는 고쳐 적을 수 있게 저장을 막습니다.
        if "interval" in changed and not within("interval", interval):
            self._say(i18n.tr("폴링 주기는 0.2초에서 60초 사이여야 합니다."))
            return None
        if "stall" in changed and not within("stall", stall):
            self._say(i18n.tr("중단 판정 시간은 1초에서 3600초 사이여야 합니다."))
            return None
        if ("interval" in changed or "stall" in changed) and stall < interval * 2:
            self._say(i18n.tr("중단 판정 시간은 폴링 주기의 두 배 이상이어야 합니다."))
            return None
        if any(numbers[key] < LIMITS[key][0] for key in sizes):
            self._say(i18n.tr("크기 값은 0보다 커야 합니다."))
            return None
        if not all(within(key, numbers[key]) for key in sizes):
            self._say(i18n.tr("크기 값이 너무 큽니다."))
            return None
        city, latitude, longitude = self._resolve_city()
        if city is None:
            return None

        # 완료본 폴더(outdir)는 창에서 다루지 않습니다. config.json 에 적어 둔
        # 값이 있으면 그대로 지켜 줍니다.
        updated = dict(self.settings)
        updated.update(folders)
        updated.update(numbers)
        updated.update({
            "city": city,
            "latitude": latitude,
            "longitude": longitude,
            "topmost": bool(self.v_topmost.get()),
            "borderless": True,
            "beep": bool(self.v_beep.get()),
            "reduce_motion": bool(self.v_reduce_motion.get()),
            "show_audio_bars": bool(self.v_audio_bars.get()),
            "language": self.v_language.get(),
        })
        return updated

    def save(self):
        if self._city_lookup is not None:
            return
        updated = self._collect()
        if updated is None:
            return
        # 바뀐 항목만 파일에 적습니다. 명령줄로 덮어쓴 값과 창에서 건드리지 않은
        # 값은 config.json 에 적혀 있던 그대로 남습니다.
        before = settings_to_config(self.settings)
        changes = {key: value for key, value in settings_to_config(updated).items()
                   if before.get(key) != value}
        if changes and not save_config(changes):
            self._say(i18n.tr("설정 파일을 쓰지 못했습니다. 로그를 보십시오."))
            return
        log("[설정] 환경설정을 저장했습니다: %s" % (changes or "바뀐 항목 없음"))
        self.close()
        self.on_apply(updated)

    def close(self):
        # 도시를 찾는 중이었다면 결과를 받지 않고 버립니다.
        for name in ("_suggest_after", "_suggest_poll", "_city_poll"):
            token = getattr(self, name, None)
            if token is not None:
                try:
                    self.top.after_cancel(token)
                except tk.TclError:
                    pass
                setattr(self, name, None)
        # 조회 스레드가 남아 있어도 결과를 받을 곳이 없어 그대로 끝납니다.
        self._suggest_seq += 1
        self._suggest_pending = False
        for name in ("_suggest_window", "_monitor_window"):
            window = getattr(self, name)
            if window is not None:
                window.destroy()
                setattr(self, name, None)
        try:
            self.top.grab_release()
        except tk.TclError:
            pass
        self.top.destroy()
