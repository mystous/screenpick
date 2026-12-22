"""macOS 에서 프로세스 정보를 읽는다. /proc 가 없으므로 ps 와 libproc·sysctl 을 쓴다.

다른 사용자의 프로세스(예: root 로 도는 login)는 ps 가 주는 것까지만 알 수 있다.
"""

from __future__ import annotations

import ctypes
import os
import struct
import subprocess
import time
from functools import lru_cache

_CTL_KERN = 1
_KERN_PROCARGS2 = 49

# <sys/proc_info.h>
_PROC_PIDLISTFDS = 1
_PROC_PIDVNODEPATHINFO = 9
_PROC_PIDFDVNODEPATHINFO = 2
_PROX_FDTYPE_VNODE = 1
_MAXPATHLEN = 1024
_VNODE_INFO_SIZE = 152                                          # struct vnode_info
_VNODE_PATH_SIZE = _VNODE_INFO_SIZE + _MAXPATHLEN               # struct vnode_info_path
_FILEINFO_SIZE = 24                                             # struct proc_fileinfo

_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_PS_FIELDS = "pid=,ppid=,tpgid=,uid=,stat=,tty=,lstart=,ucomm="


@lru_cache(maxsize=1)
def _libc() -> ctypes.CDLL:
    lib = ctypes.CDLL(None, use_errno=True)
    lib.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
    lib.proc_pidinfo.restype = ctypes.c_int
    lib.proc_pidfdinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_int]
    lib.proc_pidfdinfo.restype = ctypes.c_int
    lib.sysctl.argtypes = [ctypes.POINTER(ctypes.c_int), ctypes.c_uint, ctypes.c_void_p,
                           ctypes.POINTER(ctypes.c_size_t), ctypes.c_void_p, ctypes.c_size_t]
    lib.sysctl.restype = ctypes.c_int
    return lib


def parse_ps_line(line: str) -> dict | None:
    """`ps -o _PS_FIELDS` 한 줄. 마지막 ucomm 에는 공백이 있을 수 있다."""
    parts = line.split(None, 11)
    if len(parts) < 12:
        return None
    try:
        # lstart 예: "Tue Dec 22 23:03:22 2026" (LC_ALL=C).
        # strptime 의 %a %b 는 이 프로세스의 로케일(한국어 등)을 따르므로 쓰지 않는다.
        hour, minute, sec = map(int, parts[9].split(":"))
        started = time.mktime((int(parts[10]), _MONTHS.index(parts[7]) + 1, int(parts[8]),
                               hour, minute, sec, 0, 0, -1))
        return {
            "pid": int(parts[0]), "ppid": int(parts[1]), "tpgid": int(parts[2]), "uid": int(parts[3]),
            "stat": parts[4], "tty": "" if parts[5].startswith("?") else "/dev/" + parts[5],
            "started": started, "comm": parts[11].strip(),
        }
    except (ValueError, OverflowError):
        return None


def ps(pid: int | None = None) -> list[dict]:
    """프로세스 목록. pid 를 주면 그것만."""
    select = ["-ax"] if pid is None else ["-p", str(pid)]
    out = subprocess.run(["/bin/ps", *select, "-o", _PS_FIELDS], capture_output=True, text=True,
                         errors="replace", env={**os.environ, "LC_ALL": "C"})
    return [row for row in map(parse_ps_line, out.stdout.splitlines()) if row]


def parse_procargs(data: bytes) -> tuple[list[str], list[str]]:
    """KERN_PROCARGS2 버퍼 → (argv, 환경변수 목록).

    argc(int) · 실행 파일 경로 · NUL 채움 · argv... · 환경변수... 순서이다.
    시스템 프로그램(/bin/zsh 등)은 커널이 환경변수를 빼고 준다.
    """
    if len(data) < 4:
        return [], []
    argc = struct.unpack_from("i", data)[0]
    end = data.find(b"\0", 4)
    if end < 0:
        return [], []
    while end < len(data) and data[end] == 0:
        end += 1
    items = data[end:].split(b"\0")
    env = []
    for item in items[argc:]:
        if not item:
            break
        env.append(item.decode(errors="replace"))
    return [a.decode(errors="replace") for a in items[:argc]], env


def procargs(pid: int) -> tuple[list[str], list[str]]:
    lib = _libc()
    mib = (ctypes.c_int * 3)(_CTL_KERN, _KERN_PROCARGS2, pid)
    size = ctypes.c_size_t(os.sysconf("SC_ARG_MAX"))
    buf = ctypes.create_string_buffer(size.value)
    if lib.sysctl(mib, 3, buf, ctypes.byref(size), None, 0) != 0:
        return [], []
    return parse_procargs(buf.raw[:size.value])


def _path_at(buf, offset: int) -> str | None:
    raw = buf.raw[offset:offset + _MAXPATHLEN].split(b"\0", 1)[0]
    return os.fsdecode(raw) if raw else None


def cwd_of(pid: int) -> str | None:
    buf = ctypes.create_string_buffer(2 * _VNODE_PATH_SIZE)  # 현재 디렉터리, 루트 디렉터리
    if _libc().proc_pidinfo(pid, _PROC_PIDVNODEPATHINFO, 0, buf, len(buf)) != len(buf):
        return None
    return _path_at(buf, _VNODE_INFO_SIZE)


def open_files(pid: int) -> list[str]:
    lib = _libc()
    need = lib.proc_pidinfo(pid, _PROC_PIDLISTFDS, 0, None, 0)
    if need <= 0:
        return []
    fds = ctypes.create_string_buffer(need)
    got = lib.proc_pidinfo(pid, _PROC_PIDLISTFDS, 0, fds, need)
    paths = []
    for fd, kind in struct.iter_unpack("iI", fds.raw[:max(0, got) // 8 * 8]):
        if kind != _PROX_FDTYPE_VNODE:
            continue
        buf = ctypes.create_string_buffer(_FILEINFO_SIZE + _VNODE_PATH_SIZE)
        if lib.proc_pidfdinfo(pid, fd, _PROC_PIDFDVNODEPATHINFO, buf, len(buf)) == len(buf):
            path = _path_at(buf, _FILEINFO_SIZE + _VNODE_INFO_SIZE)
            if path:
                paths.append(path)
    return paths
