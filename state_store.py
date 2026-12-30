"""POSIX state persistence. Hold state_lock across each read/modify/write."""
import fcntl
import json
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator


def _invalid_number(value: str):
    raise ValueError(f"无效的状态文件数字 {value}")


def read_state(path: Path) -> dict:
    """Only a missing file represents an uninitialized state."""
    try:
        data = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    state = json.loads(data, parse_constant=_invalid_number)
    if not isinstance(state, dict):
        raise ValueError("会议状态文件必须是 JSON 对象")
    return state


def write_state(path: Path, state: dict) -> None:
    """Sync a private file on the same volume before publishing it atomically."""
    if not isinstance(state, dict):
        raise TypeError("会议状态必须为字典")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.", delete=False
    )
    try:
        with temporary:
            json.dump(state, temporary, ensure_ascii=False, allow_nan=False)
            temporary.flush()
            os.fsync(temporary.fileno())
        os.replace(temporary.name, path)
    except BaseException:
        Path(temporary.name).unlink(missing_ok=True)
        raise


@contextmanager
def state_lock(path: Path) -> Iterator[None]:
    """Lock a stable sibling inode since replacing state.json changes its inode."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_name("state.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield  # Closing this handle also releases the lock on exceptions.


@contextmanager
def poller_lock(path: Path) -> Iterator[None]:
    """Acquire before joining and retain until the polling session exits."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_name("poller.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("该运行目录已有会议轮询进程，请先停止现有进程") from exc
        yield


def poller_is_running(path: Path) -> bool:
    """Probe the OS lock, which is released even on an unclean shutdown."""
    try:
        with poller_lock(path):
            return False
    except RuntimeError:
        return True
