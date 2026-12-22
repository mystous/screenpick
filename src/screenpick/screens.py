"""screen 명령으로 세션 목록과 창 정보를 얻는다."""

from __future__ import annotations

import logging
import re
import subprocess
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache

log = logging.getLogger(__name__)

# 예: "\t12345.pts-0.myhost\t(11/02/26 19:16:07)\t(Detached)"
_LS_RE = re.compile(
    r"^\s+(?P<pid>\d+)\.(?P<name>\S+)\s+(?:\((?P<date>[^)]*\d[^)]*)\)\s+)?\((?P<state>[^)]+)\)\s*$"
)
# 예: "(3,45)/(178,47)+1024 -flow mouse UTF-8 0(bash)"
_INFO_RE = re.compile(r"\((\d+),(\d+)\)/\((\d+),(\d+)\)")
_INFO_WIN_RE = re.compile(r"(\d+)\(([^)]*)\)\s*$")


@dataclass(frozen=True)
class Session:
    pid: int
    name: str
    date: str
    state: str  # Attached / Detached / Dead ??? 등 screen이 보여주는 그대로

    @property
    def id(self) -> str:
        return f"{self.pid}.{self.name}"

    @property
    def attached(self) -> bool:
        return "attached" in self.state.lower()

    @property
    def dead(self) -> bool:
        return "dead" in self.state.lower()


@dataclass(frozen=True)
class WindowInfo:
    cols: int
    rows: int
    number: int
    title: str


def parse_ls(text: str) -> list[Session]:
    sessions = []
    for line in text.splitlines():
        m = _LS_RE.match(line)
        if m:
            sessions.append(Session(int(m["pid"]), m["name"], m["date"] or "", m["state"].strip()))
    return sessions


def parse_info(text: str) -> WindowInfo | None:
    m = _INFO_RE.search(text)
    if not m:
        return None
    w = _INFO_WIN_RE.search(text.strip())
    return WindowInfo(
        cols=int(m[3]),
        rows=int(m[4]),
        number=int(w[1]) if w else 0,
        title=w[2] if w else "",
    )


_DATE_FORMATS = ("%m/%d/%y %H:%M:%S", "%m/%d/%Y %H:%M:%S", "%d/%m/%y %H:%M:%S", "%Y-%m-%d %H:%M:%S")


def parse_date(text: str) -> float:
    """screen -ls 의 날짜를 정렬용 타임스탬프로. 실패하면 0."""
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(text.strip(), fmt).timestamp()
        except ValueError:
            continue
    return 0.0


def list_sessions(screen_bin: str) -> list[Session]:
    # screen -ls 는 세션이 있어도 종료코드 1을 돌려주므로 코드는 보지 않는다.
    out = subprocess.run([screen_bin, "-ls"], capture_output=True, text=True, errors="replace")
    return parse_ls(out.stdout)


def parse_version(text: str) -> tuple[int, int] | None:
    m = re.search(r"version (\d+)\.(\d+)", text)
    return (int(m[1]), int(m[2])) if m else None


@lru_cache(maxsize=None)
def supports_query(screen_bin: str) -> bool:
    """`-Q` 를 쓸 수 있는지. macOS 기본 screen 4.00.03 에는 없다. 버전을 모르면 있다고 본다."""
    out = subprocess.run([screen_bin, "--version"], capture_output=True, text=True, errors="replace")
    version = parse_version(out.stdout)
    return version is None or version >= (4, 1)


def window_info(screen_bin: str, session_id: str, attempts: int = 2) -> WindowInfo | None:
    for _ in range(attempts):
        try:
            out = subprocess.run(
                [screen_bin, "-S", session_id, "-Q", "info"],
                capture_output=True, text=True, errors="replace", timeout=2,
            )
        except subprocess.TimeoutExpired:
            continue
        info = parse_info(out.stdout)
        if info:
            return info
    log.warning("screen -Q info 실패, 이번에는 화면 캡처를 건너뜀: %s", session_id)
    return None


def check_session_name(name: str) -> str | None:
    """screen 세션 이름으로 쓸 수 없으면 이유를, 괜찮으면 None."""
    if any(c.isspace() for c in name):
        return "세션 이름에 공백을 쓸 수 없습니다."
    if any(c in name for c in "./:"):
        return "세션 이름에 . / : 는 쓸 수 없습니다."
    if not all(c.isprintable() for c in name):
        return "세션 이름에 제어 문자를 쓸 수 없습니다."
    if len(name.encode()) > 80:
        return "세션 이름이 너무 깁니다."
    return None


def new_session_args(screen_bin: str, name: str = "") -> list[str]:
    """새 세션을 만들고 바로 붙는 명령. 이름이 없으면 screen 이 정한다."""
    return [screen_bin, "-S", name] if name else [screen_bin]


def attach_args(screen_bin: str, session: Session, attached_mode: str) -> list[str]:
    if session.attached:
        flag = ["-x"] if attached_mode == "share" else ["-d", "-r"]
    else:
        flag = ["-r"]
    return [screen_bin, *flag, session.id]
