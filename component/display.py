"""모니터 배율과 좌표를 다루고, 창을 놓을 자리를 정합니다."""

import ctypes
import sys

from .paths import detail
from .theme import WIN_H, WIN_W


def enable_dpi_awareness():
    """배율 설정에서 창이 흐리게 늘어나지 않도록 DPI 인식을 켭니다.

    모니터마다 배율이 다를 수 있으므로 모니터별 인식(2)을 먼저 시도합니다.
    """
    if not sys.platform.startswith("win"):
        return
    for awareness in (2, 1):
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(awareness)
            return
        except Exception:
            continue
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


class _RECT(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


def monitor_rects():
    """연결된 모니터의 물리 좌표를 (좌, 상, 너비, 높이) 목록으로 돌려줍니다."""
    if not sys.platform.startswith("win"):
        return []
    rects = []
    try:
        proc = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_void_p,
                                  ctypes.c_void_p, ctypes.POINTER(_RECT),
                                  ctypes.c_ssize_t)

        def collect(_monitor, _hdc, lprect, _data):
            r = lprect.contents
            rects.append((r.left, r.top, r.right - r.left, r.bottom - r.top))
            return 1

        ctypes.windll.user32.EnumDisplayMonitors(0, 0, proc(collect), 0)
    except Exception as exc:
        detail("[표시] 모니터 목록을 읽지 못했습니다: %s" % exc)
        return []
    rects.sort(key=lambda item: (item[0], item[1]))
    return rects


def monitor_for_point(x, y):
    """주어진 좌표를 품고 있는 모니터의 (좌, 상, 너비, 높이) 를 돌려줍니다."""
    for left, top, width, height in monitor_rects():
        if left <= x < left + width and top <= y < top + height:
            return (left, top, width, height)
    return None


def primary_rect():
    """주 모니터에서 작업 표시줄을 뺀 영역을 (좌, 상, 너비, 높이) 로 돌려줍니다.

    환경설정·업데이트·알림 같은 팝업은 본 창이 떠 있는 작은 보조 모니터가
    아니라 사용자가 보고 있는 주 모니터 가운데에 띄웁니다. 읽지 못하면
    주 모니터 전체를, 그것도 못 읽으면 None 을 돌려줍니다.
    """
    if sys.platform.startswith("win"):
        area = _RECT()
        try:
            # SPI_GETWORKAREA 는 주 모니터의 작업 영역입니다.
            if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(area), 0):
                return (area.left, area.top, area.right - area.left, area.bottom - area.top)
        except Exception as exc:
            detail("[표시] 주 모니터 작업 영역을 읽지 못했습니다: %s" % exc)
    return monitor_for_point(0, 0)


def center_in(rect):
    left, top, width, height = rect
    return (left + max(0, (width - WIN_W) // 2),
            top + max(0, (height - WIN_H) // 2))


# 실제로 쓸 모니터를 고른 까닭입니다. 환경설정 창이 결과를 설명할 때 씁니다.
CHOSEN = "chosen"     # 지정한 모니터를 그대로 씁니다
AUTO = "auto"         # 자동 선택입니다
MISSING = "missing"   # 지정한 번호의 모니터가 연결되어 있지 않습니다
SMALL = "small"       # 지정한 모니터가 창보다 작습니다


def primary_index(rects):
    """모니터 목록에서 주 모니터(좌표 0,0 을 품은 화면)의 번호를 돌려줍니다."""
    for number, (left, top, width, height) in enumerate(rects):
        if left <= 0 < left + width and top <= 0 < top + height:
            return number
    return 0 if rects else None


def choose_monitor(index, rects=None):
    """설정한 번호로 실제로 창을 놓을 모니터를 정합니다.

    (모니터 번호, 까닭) 을 돌려줍니다. 번호는 :func:`monitor_rects` 목록의
    자리이고, 모니터를 못 읽으면 None 입니다. index 가 0 이상이면 그 모니터를
    쓰되, 없거나(MISSING) 창보다 작으면(SMALL) 자동 선택으로 물러섭니다.
    자동 선택은 창 크기와 정확히 같은 모니터를 먼저 찾고, 그런 모니터가 없으면
    주 모니터를 씁니다. 보조 모니터가 없거나 해상도가 다른 환경에서도 창이
    화면 밖으로 나가지 않게 하기 위해서입니다.
    """
    rects = monitor_rects() if rects is None else list(rects)
    reason = AUTO
    if index >= 0:
        if index >= len(rects):
            reason = MISSING
        elif rects[index][2] >= WIN_W and rects[index][3] >= WIN_H:
            return index, CHOSEN
        else:
            reason = SMALL
    for number, rect in enumerate(rects):
        if rect[2] == WIN_W and rect[3] == WIN_H:
            return number, reason
    return primary_index(rects), reason


def window_position(index):
    """창을 놓을 좌표를 정합니다. 모니터를 못 읽으면 None 을 돌려줍니다.

    어느 모니터를 쓸지는 :func:`choose_monitor` 가 정합니다.
    """
    rects = monitor_rects()
    if not rects:
        return None
    number, reason = choose_monitor(index, rects)
    rect = rects[number]
    if reason == SMALL:
        detail("[표시] %d번 모니터(%dx%d)가 창보다 작아 자동 선택으로 넘어갑니다."
               % (index, rects[index][2], rects[index][3]))
    elif reason == MISSING:
        detail("[표시] %d번 모니터가 없어 자동 선택으로 넘어갑니다. (연결된 모니터 %d개)"
               % (index, len(rects)))
    if reason != CHOSEN:
        if rect[2] == WIN_W and rect[3] == WIN_H:
            detail("[표시] 창 크기와 같은 모니터를 찾았습니다: %s" % (rect,))
        else:
            detail("[표시] 주 모니터 한가운데에 표시합니다: %s" % (rect,))
    return center_in(rect)
