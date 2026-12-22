"""screen 창 안에서 지금 무엇이 돌고 있는지 알아낸다. Linux 는 /proc, macOS 는 darwin 모듈을 쓴다."""

from __future__ import annotations

import fcntl
import os
import struct
import sys
import termios
from dataclasses import dataclass, field
from pathlib import Path

from . import darwin

PROC = Path("/proc")


@dataclass
class Proc:
    pid: int
    ppid: int
    comm: str
    tpgid: int
    argv: list[str]
    children: list[int] = field(default_factory=list)
    uid: int = -1          # uid, started 는 macOS 에서만 채운다
    started: float = 0.0

    @property
    def exe_name(self) -> str:
        return os.path.basename(self.argv[0]) if self.argv else self.comm


def use_darwin(proc_root: Path = PROC) -> bool:
    """macOS 방식으로 읽을지. 테스트처럼 다른 proc_root 를 주면 그 디렉터리를 읽는다."""
    return sys.platform == "darwin" and proc_root == PROC


def parse_stat(text: str) -> tuple[str, int, int]:
    """/proc/<pid>/stat 에서 (comm, ppid, tpgid). comm 에 공백·괄호가 있을 수 있다."""
    lpar, rpar = text.index("("), text.rindex(")")
    comm = text[lpar + 1:rpar]
    rest = text[rpar + 2:].split()
    # rest[0]=state, [1]=ppid, [2]=pgrp, [3]=session, [4]=tty_nr, [5]=tpgid
    return comm, int(rest[1]), int(rest[5])


def _link_children(procs: dict[int, Proc]) -> dict[int, Proc]:
    for p in procs.values():
        if p.ppid in procs and p.ppid != p.pid:
            procs[p.ppid].children.append(p.pid)
    return procs


def _snapshot_darwin() -> dict[int, Proc]:
    uid = os.getuid()
    return _link_children({
        r["pid"]: Proc(r["pid"], r["ppid"], r["comm"], r["tpgid"],
                       darwin.procargs(r["pid"])[0] if r["uid"] == uid else [],
                       uid=r["uid"], started=r["started"])
        for r in darwin.ps()
    })


def snapshot(proc_root: Path = PROC) -> dict[int, Proc]:
    if use_darwin(proc_root):
        return _snapshot_darwin()
    procs: dict[int, Proc] = {}
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            comm, ppid, tpgid = parse_stat((entry / "stat").read_text(errors="replace"))
            argv = (entry / "cmdline").read_bytes().split(b"\0")
        except (OSError, ValueError, IndexError):
            continue
        pid = int(entry.name)
        procs[pid] = Proc(pid, ppid, comm, tpgid, [a.decode(errors="replace") for a in argv if a])
    return _link_children(procs)


def start_time(pid: int, proc_root: Path = PROC) -> float | None:
    """프로세스 시작 시각(유닉스 초)."""
    if use_darwin(proc_root):
        rows = darwin.ps(pid)
        return rows[0]["started"] if rows else None
    try:
        stat = (proc_root / str(pid) / "stat").read_text()
        rest = stat[stat.rindex(")") + 2:].split()
        ticks = int(rest[19])  # 22번째 필드 starttime
        btime = next(int(l.split()[1]) for l in (proc_root / "stat").read_text().splitlines()
                     if l.startswith("btime "))
    except (OSError, ValueError, IndexError, StopIteration):
        return None
    return btime + ticks / os.sysconf("SC_CLK_TCK")


def read_environ_var(pid: int, name: str) -> str | None:
    if use_darwin():
        return next((e[len(name) + 1:] for e in darwin.procargs(pid)[1] if e.startswith(name + "=")), None)
    try:
        data = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return None
    prefix = name.encode() + b"="
    for item in data.split(b"\0"):
        if item.startswith(prefix):
            return item[len(prefix):].decode(errors="replace")
    return None


def cwd_of(pid: int) -> str | None:
    if use_darwin():
        return darwin.cwd_of(pid)
    try:
        return os.readlink(f"/proc/{pid}/cwd")
    except OSError:
        return None


def open_files(pid: int) -> list[str]:
    if use_darwin():
        return darwin.open_files(pid)
    fd_dir = f"/proc/{pid}/fd"
    try:
        names = os.listdir(fd_dir)
    except OSError:
        return []
    paths = []
    for n in names:
        try:
            paths.append(os.readlink(os.path.join(fd_dir, n)))
        except OSError:
            pass
    return paths


def descendants(procs: dict[int, Proc], pid: int) -> list[Proc]:
    """pid 자신을 포함해 너비 우선으로 자손을 돌려준다."""
    out, queue, seen = [], [pid], set()
    while queue:
        cur = queue.pop(0)
        if cur in seen or cur not in procs:
            continue
        seen.add(cur)
        out.append(procs[cur])
        queue.extend(sorted(procs[cur].children))
    return out


def _window_shells_darwin(procs: dict[int, Proc], screen_pid: int) -> dict[int, Proc]:
    """macOS 의 창 번호 → 셸.

    기본 screen 은 셸을 root 소유 login 을 거쳐 띄우므로 그 아래를 셸로 본다.
    시스템 셸은 환경변수를 읽을 수 없어서 자손 중 읽히는 것에서 WINDOW 를 찾고,
    그래도 모르면 만들어진 순서대로 빈 번호를 매긴다(중간 창을 닫았으면 틀릴 수 있다).
    """
    out: dict[int, Proc] = {}
    unknown = []
    kids = [procs[c] for c in procs[screen_pid].children] if screen_pid in procs else []
    for k in sorted(kids, key=lambda p: (p.started, p.pid)):
        if k.comm == "login" and k.children:
            k = procs[min(k.children)]
        nums = (read_environ_var(p.pid, "WINDOW") for p in descendants(procs, k.pid))
        num = next((int(n) for n in nums if n and n.isdigit()), None)
        if num is None or num in out:
            unknown.append(k)
        else:
            out[num] = k
    free = 0
    for k in unknown:
        while free in out:
            free += 1
        out[free] = k
    return out


def window_shells(procs: dict[int, Proc], screen_pid: int) -> dict[int, Proc]:
    """screen 서버의 자식 중 창 번호(WINDOW=n)를 아는 것들. {창 번호: 첫 프로세스}"""
    if use_darwin():
        return _window_shells_darwin(procs, screen_pid)
    kids = [procs[c] for c in sorted(procs[screen_pid].children)] if screen_pid in procs else []
    out: dict[int, Proc] = {}
    for k in kids:
        num = read_environ_var(k.pid, "WINDOW")
        if num is not None and num.isdigit():
            out.setdefault(int(num), k)
    return out


def tty_of(pid: int) -> str | None:
    """프로세스의 표준 입력이 연결된 터미널 장치 경로."""
    if use_darwin():
        rows = darwin.ps(pid)
        return (rows[0]["tty"] or None) if rows else None
    try:
        path = os.readlink(f"/proc/{pid}/fd/0")
    except OSError:
        return None
    return path if path.startswith("/dev/pts/") or path.startswith("/dev/tty") else None


def tty_size(path: str) -> tuple[int, int] | None:
    """터미널 장치의 (cols, rows). screen 에 명령을 보내지 않고 창 크기를 알아낸다."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        rows, cols, _, _ = struct.unpack("HHHH", fcntl.ioctl(fd, termios.TIOCGWINSZ, b"\0" * 8))
    except OSError:
        return None
    finally:
        os.close(fd)
    return (cols, rows) if cols and rows else None


def tty_activity(path: str) -> tuple[float, float]:
    """(마지막 입력 시각, 마지막 출력 시각). 커널이 몇 초 단위로만 갱신하니 대략적인 값."""
    try:
        st = os.stat(path)
    except OSError:
        return (0.0, 0.0)
    return (st.st_atime, st.st_mtime)


def window_shell(procs: dict[int, Proc], screen_pid: int, window: int) -> Proc | None:
    """screen 서버 프로세스의 자식 중 해당 창(WINDOW=n)의 첫 프로세스."""
    if use_darwin():
        shells = window_shells(procs, screen_pid)
        return shells.get(window) or next(iter(shells.values()), None)
    kids = [procs[c] for c in sorted(procs[screen_pid].children)] if screen_pid in procs else []
    for k in kids:
        if read_environ_var(k.pid, "WINDOW") == str(window):
            return k
    return kids[0] if kids else None


def foreground(procs: dict[int, Proc], shell: Proc) -> Proc:
    """터미널의 전경 프로세스 그룹 리더. 셸이 놀고 있으면 셸 자신."""
    if shell.tpgid > 0 and shell.tpgid in procs:
        return procs[shell.tpgid]
    return shell


def is_claude(p: Proc) -> bool:
    return p.comm == "claude" or p.exe_name == "claude"


def is_codex(p: Proc) -> bool:
    if p.comm == "codex" or p.exe_name == "codex":
        return True
    # npm 으로 깐 codex 는 "node .../bin/codex" 형태
    return len(p.argv) >= 2 and os.path.basename(p.argv[0]) in ("node", "nodejs") \
        and os.path.basename(p.argv[1]) == "codex"
