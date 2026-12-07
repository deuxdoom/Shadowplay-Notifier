"""감시 폴더가 놓인 볼륨의 여유 공간을 별도 스레드에서 확인합니다."""

import ctypes
import os
import shutil
import threading
from ctypes import wintypes as w

GIB = 1 << 30
CHECK_SECONDS = 60.0

_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_volume_path = _kernel32.GetVolumePathNameW
_volume_path.argtypes = [w.LPCWSTR, w.LPWSTR, w.DWORD]
_volume_path.restype = w.BOOL
_volume_name = _kernel32.GetVolumeNameForVolumeMountPointW
_volume_name.argtypes = _volume_path.argtypes
_volume_name.restype = w.BOOL
_volume_info = _kernel32.GetVolumeInformationW
_volume_info.argtypes = [w.LPCWSTR, w.LPWSTR, w.DWORD, ctypes.POINTER(w.DWORD),
                         ctypes.POINTER(w.DWORD), ctypes.POINTER(w.DWORD), w.LPWSTR, w.DWORD]
_volume_info.restype = w.BOOL


def serial(root):
    """볼륨 일련번호를 돌려줍니다. 읽지 못하면 None 입니다.

    네트워크 공유(`\\\\localhost\\e$`)나 연결한 드라이브 문자도 원래 볼륨의 번호를
    돌려주므로, 볼륨 이름(GUID)으로는 가릴 수 없는 별칭을 묶는 데 씁니다.
    """
    number = w.DWORD()
    if _volume_info(root, None, 0, ctypes.byref(number), None, None, None, 0):
        return number.value
    return None


def volume(path):
    """조회 경로와 중복 확인에 쓰는 볼륨 이름을 돌려줍니다."""
    mount = ctypes.create_unicode_buffer(32768)
    if not _volume_path(path, mount, len(mount)):
        # UNC와 연결이 일시적으로 끊긴 드라이브에는 로컬 볼륨 이름이 없을 수 있습니다.
        drive, _tail = os.path.splitdrive(path)
        root = drive + os.sep if drive else path
        return root, os.path.normcase(root)
    root = mount.value
    name = ctypes.create_unicode_buffer(64)
    key = name.value if _volume_name(root, name, len(name)) else root
    return root, os.path.normcase(key)


def low_volumes(paths, minimum):
    """같은 볼륨을 한 번씩 읽어, 기준보다 작은 곳의 (이름, 남은 바이트)를 모읍니다.

    같은 볼륨 이름(GUID)이면 다시 조회하지 않습니다. 네트워크 공유처럼 GUID 를
    얻지 못하는 별칭은 조회한 뒤 (일련번호, 전체 크기)가 같으면 한 번만 적습니다.
    """
    found, seen = [], set()
    for path in paths:
        try:
            root, key = volume(path)
            if key in seen:
                continue
            usage = shutil.disk_usage(root)
            number = serial(root)
        except (OSError, ValueError):
            continue
        seen.add(key)
        total = getattr(usage, "total", None)
        if number is not None and total is not None:
            alias = ("serial", number, total)
            if alias in seen:
                continue
            seen.add(alias)
        if usage.free < minimum:
            found.append((root.rstrip("\\/"), usage.free))
    return tuple(sorted(found, key=lambda item: item[1]))


class DiskWatch(threading.Thread):
    def __init__(self):
        super().__init__(name="disk-space", daemon=True)
        self.low = ()
        self._paths = ()
        self._minimum = 0
        self._generation = 0
        self._changed = threading.Condition()
        self._closed = False

    def configure(self, paths, gib):
        paths, minimum = tuple(paths), gib * GIB
        with self._changed:
            if (paths, minimum) == (self._paths, self._minimum):
                return
            self._paths, self._minimum = paths, minimum
            self.low = ()
            self._generation += 1
            self._changed.notify()

    def run(self):
        while True:
            with self._changed:
                self._changed.wait_for(lambda: self._closed or (self._paths and self._minimum))
                if self._closed:
                    return
                generation = self._generation
                paths, minimum = self._paths, self._minimum
            low = low_volumes(paths, minimum)
            with self._changed:
                if not self._closed and generation == self._generation:
                    self.low = low
                    self._changed.wait_for(
                        lambda: self._closed or generation != self._generation, CHECK_SECONDS)

    def stop(self):
        with self._changed:
            self._closed = True
            self._changed.notify()
