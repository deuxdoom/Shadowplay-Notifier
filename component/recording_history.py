"""트레이에서 여는 이번 실행의 최근 녹화 이력입니다."""

import os
import tkinter as tk
from dataclasses import dataclass

from . import dialogs
from .i18n import tr
from .paths import log
from .scan import hms, human
from .text import fit_text
from .theme import C_BG, C_DIM, C_FG, C_FIELD, C_LINE, C_SKY, UI_FAMILIES, pick_font

HISTORY_LIMIT = 20


@dataclass(frozen=True)
class Recording:
    source: str
    path: str
    stopped: str
    duration: float
    size: int


class HistoryWindow:
    def __init__(self, parent, rows):
        self.parent = parent
        self.window = tk.Toplevel(parent)
        self.window.withdraw()
        title = tr("최근 녹화")
        self.window.title(title)
        self.window.resizable(False, False)
        dialogs.title_bar(self.window, title, self.window.destroy)
        body = tk.Frame(self.window, bg=C_BG, padx=18, pady=14)
        body.pack(fill="both", expand=True)
        self.font = pick_font(body, UI_FAMILIES, -14)
        listing = tk.Frame(body, bg=C_BG)
        listing.pack(fill="both", expand=True)
        self.listbox = tk.Listbox(listing, height=8, font=self.font, bg=C_FIELD,
                                  fg=C_FG, selectbackground=C_SKY, selectforeground=C_BG,
                                  relief="flat", highlightthickness=1,
                                  highlightbackground=C_LINE, activestyle="none",
                                  exportselection=False)
        scroll = tk.Scrollbar(listing, command=self.listbox.yview)
        self.listbox.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.listbox.pack(side="left", fill="both", expand=True)
        self.listbox.bind("<<ListboxSelect>>", lambda _event: self._show_selected())
        self.detail = tk.Label(body, bg=C_BG, fg=C_DIM, font=self.font,
                               justify="left", anchor="w")
        self.detail.pack(fill="x", pady=(8, 12))
        buttons = tk.Frame(body, bg=C_BG)
        buttons.pack(fill="x")
        dialogs.button(buttons, tr("닫기"), self.window.destroy).pack(side="right")
        self.copy_button = dialogs.button(buttons, tr("파일 경로 복사"), self._copy, True)
        self.copy_button.pack(side="left")
        self.rows = ()
        self.refresh(rows)
        # 다른 팝업처럼 Esc 로도 닫습니다.
        self.window.bind("<Escape>", lambda _event: self.window.destroy())
        dialogs.place(self.window, parent, 600)
        self.listbox.focus_set()

    def refresh(self, rows):
        selected = self._selected()
        self.rows = tuple(rows)
        self.listbox.delete(0, "end")
        for row in self.rows:
            text = "%s   ·   %s" % (row.source or tr("녹화"), os.path.basename(row.path))
            self.listbox.insert("end", fit_text(text, self.font, 515))
        if self.rows:
            index = self.rows.index(selected) if selected in self.rows else 0
            self.listbox.selection_set(index)
            self.listbox.see(index)
        self._show_selected()

    def _selected(self):
        picked = self.listbox.curselection()
        return self.rows[picked[0]] if picked else None

    def _show_selected(self):
        row = self._selected()
        text = ("%s   ·   %s   ·   %s" % (row.stopped, hms(row.duration), human(row.size))
                if row else tr("이번 실행에서 끝난 녹화가 없습니다."))
        self.detail.configure(text=text)
        self.copy_button.configure(state="normal" if row else "disabled")

    def _copy(self):
        row = self._selected()
        if row is None:
            return
        try:
            self.parent.clipboard_clear()
            self.parent.clipboard_append(row.path)
        except tk.TclError as exc:
            log("[녹화 이력] 파일 경로를 복사하지 못했습니다: %s" % exc)
            self.detail.configure(text=tr("파일 경로를 복사하지 못했습니다."))
        else:
            self.detail.configure(text=tr("파일 경로를 복사했습니다."))
