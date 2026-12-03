"""Durable checkpoint, agent-facing JSON views and a process-wide workspace lock."""
import errno
import json
import os
import tempfile
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from pathlib import Path

CHINA = timezone(timedelta(hours=8))
_CURRENT_REQUEST_FILE = ContextVar("boss_submit_stop_file", default=None)


def now():
    return datetime.now(CHINA)


def work_dir(data_dir=None):
    value = data_dir or os.environ.get("BOSS_WORK_DIR") or os.environ.get("BOSS_SUBMIT_DATA_DIR")
    if value:
        return Path(value).expanduser().resolve()
    from legacy_history import legacy_serial, legacy_stream
    cwd = Path.cwd()
    for name, matches in (
        ("serial_progress.json", legacy_serial), ("stream_progress.json", legacy_stream),
        ("user_profile.json", lambda p: isinstance(p, dict) and bool(p.get("target_city") or p.get("city_code")) and "search_keywords" in p),
    ):
        if matches(read_json(cwd / name, {})):
            return cwd
    return Path.home() / ".boss-submit"


def read_json(path, default=None):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise ValueError(f"无法读取 {path}，请先修复该文件：{exc}") from exc


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix="." + path.name + "-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as out:
            json.dump(data, out, ensure_ascii=False, indent=2, allow_nan=False)
            out.write("\n")
            out.flush()
            os.fsync(out.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def append_log(path, data):
    with path.open("a", encoding="utf-8") as out:
        out.write(json.dumps({"time": now().isoformat(), **data}, ensure_ascii=False) + "\n")
        out.flush()


def _take(lock):
    """The first byte is the mutex shared with earlier installs, even before EOF."""
    lock.seek(0)
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK) or getattr(exc, "winerror", None) == 33:
            return False
        raise
    return True


def _process(pid):
    """Report process liveness and creation identity. Access denial is inconclusive."""
    if type(pid) is not int or pid <= 0:
        return "unknown", None
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel.GetProcessTimes.argtypes = (wintypes.HANDLE,) + (ctypes.POINTER(wintypes.FILETIME),) * 4
        kernel.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            return ("gone" if ctypes.get_last_error() == 87 else "unknown"), None
        try:
            exit_code = wintypes.DWORD()
            if not kernel.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return "unknown", None
            if exit_code.value != 259:
                return "gone", None
            times = [wintypes.FILETIME() for _ in range(4)]
            if not kernel.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
                return "alive", None
            return "alive", (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return "gone", None
    except PermissionError:
        return "unknown", None
    try:
        fields = Path(f"/proc/{pid}/stat").read_bytes().rsplit(b")", 1)[1].split()
        return "alive", int(fields[19])
    except (OSError, IndexError, ValueError):
        return "alive", None


def _metadata(lock):
    lock.seek(1)
    raw = lock.read(8192)
    try:
        value = json.loads(raw.decode("utf-8")) if raw else {}
    except (ValueError, UnicodeError):
        value = {}
    return (value if isinstance(value, dict) else {}), bool(raw)


def _occupied(lock):
    if os.name == "nt":
        # The Windows byte-range lock prevents other handles from reading byte zero.
        lock.seek(0)
        try:
            lock.read(1)
        except OSError as exc:
            if getattr(exc, "winerror", None) == 33 or exc.errno == errno.EACCES:
                return True
            raise
        return False
    import fcntl
    try:
        fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    fcntl.flock(lock, fcntl.LOCK_UN)
    return False


def _request_file(path, record):
    token = record.get("token")
    if isinstance(token, str) and len(token) == 32 and all(c in "0123456789abcdef" for c in token):
        return path.with_name(".run.stop." + token)
    return None


def _remove_request(marker):
    if marker:
        marker.unlink(missing_ok=True)


def _info(path, active, record, residue):
    state = "active" if active else "stale" if residue else "idle"
    life, birth = _process(record.get("pid")) if record else ("unknown", None)
    if birth and record.get("process_start") and birth != record["process_start"]:
        life = "pid_reused"
    holder = record if active and record and life not in ("pid_reused", "gone") else None
    marker = _request_file(path, holder or {})
    pending = bool(marker and marker.exists())
    if state == "stale":
        message = "内核锁已释放，有上次占用说明。可用 --clear 清理，或直接开始下一步。"
    elif state == "active" and holder:
        message = f"正在执行 {holder.get('step', '?')}，PID {holder.get('pid', '?')}，开始于 {holder.get('started', '?')}。"
    elif state == "active":
        message = "其他步骤正持有锁，暂未取得持锁者信息（启动中或较早版本）。"
    else:
        message = "当前空闲。"
    if pending:
        message += " 已请求此步骤在下一个安全节点结束。"
    return {"path": str(path), "state": state, "active": active, "holder": holder,
            "recorded_holder": record or None, "process_state": life, "clearable": state == "stale",
            "supports_stop": marker is not None, "stop_pending": pending, "message": message}


def _legacy_lock(path):
    """Read an upstream exclusive-create lock. A just-created empty file has a live grace period."""
    try:
        with path.open("rb") as stream:
            stat = os.fstat(stream.fileno())
            try:
                holder = json.load(stream)
            except (ValueError, UnicodeError):
                holder = None
    except FileNotFoundError:
        return None
    holder = holder if isinstance(holder, dict) else {}
    pid = holder.get("pid")
    if pid:
        try:
            life, birth = _process(int(pid))
        except (TypeError, ValueError):
            life, birth = "unknown", None
        active = life != "gone"
        if active and os.name == "nt" and birth and holder.get("proc_start"):
            try:
                active = abs(birth / 10**7 - 11644473600 - float(holder["proc_start"])) <= 2
            except (TypeError, ValueError):
                pass
    else:
        active = time.time() - stat.st_mtime < 10
    info = _info(path, active, holder, True)
    info.update(supports_stop=False, lock_format="upstream", stop_pending=False)
    return info, (stat.st_dev, stat.st_ino, stat.st_mtime_ns)


def _remove_legacy(path, observed):
    current = _legacy_lock(path)
    if current and current[1] == observed[1] and not current[0]["active"]:
        path.unlink(missing_ok=True)
        return True
    return False


@contextmanager
def _legacy_lease(directory, payload):
    path = directory / "run.lock"
    legacy = dict(payload)
    birth = payload.get("process_start")
    legacy["proc_start"] = birth / 10**7 - 11644473600 if birth and os.name == "nt" else None
    for attempt in range(3):
        try:
            stream = path.open("x", encoding="utf-8")
            break
        except FileExistsError:
            observed = _legacy_lock(path)
            if observed and observed[0]["active"]:
                raise RunLocked(observed[0])
            if observed:
                _remove_legacy(path, observed)
    else:
        raise RunLocked(_info(path, True, {}, False))
    try:
        with stream:
            json.dump(legacy, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        yield
    finally:
        observed = _legacy_lock(path)
        if observed and (observed[0].get("recorded_holder") or {}).get("token") == payload["token"]:
            path.unlink(missing_ok=True)


def lock_info(directory):
    path = Path(directory) / ".run.lock"
    try:
        with path.open("rb", buffering=0) as lock:
            active = _occupied(lock)
            record, residue = _metadata(lock)
            native = _info(path, active, record, residue)
    except FileNotFoundError:
        native = _info(path, False, {}, False)
    if not native["active"]:
        legacy = _legacy_lock(path.with_name("run.lock"))
        if legacy:
            return legacy[0]
    return native


class RunLocked(ValueError):
    code = "run_locked"

    def __init__(self, info):
        self.info = info
        super().__init__(info["message"])


class StopRequested(ValueError):
    code = "stop_requested"


def check_stop_requested():
    """Only call between complete operations or before a browser command with durable intent."""
    marker = _CURRENT_REQUEST_FILE.get()
    if marker and marker.exists():
        raise StopRequested("已按本人的停止请求结束当前步骤。请查看 status 获取断点或待核对的投递回执。")


@contextmanager
def exclusive(directory, step="workflow"):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / ".run.lock"
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags, 0o600), "r+b", buffering=0) as lock:
        if not _take(lock):
            record, residue = _metadata(lock)
            raise RunLocked(_info(path, True, record, residue))
        old, _ = _metadata(lock)
        _remove_request(_request_file(path, old))
        payload = {"pid": os.getpid(), "step": step, "started": now().isoformat(timespec="seconds"),
                   "process_start": _process(os.getpid())[1], "token": uuid.uuid4().hex}
        marker = _request_file(path, payload)
        lock.seek(0)
        lock.write(b"0" + json.dumps(payload, ensure_ascii=False).encode("utf-8"))
        lock.truncate()
        bound = _CURRENT_REQUEST_FILE.set(marker)
        try:
            with _legacy_lease(directory, payload):
                yield payload
        finally:
            _CURRENT_REQUEST_FILE.reset(bound)
            _remove_request(marker)
            # Preserve the file named by old clients. Handle closure releases the OS lock.
            lock.truncate(1)


def _request_stop(directory, path, info):
    target = info["holder"]
    marker = _request_file(path, target or {})
    if not marker:
        raise RunLocked(dict(info, message=info["message"] + " 此持有者尚未公布可用的停止标识，不能对它发出定向停止请求。"))
    # A separate name for each acquisition prevents a late request for an old PID/step
    # from affecting the next owner. Creation alone is the complete, atomic request.
    try:
        marker.touch(exist_ok=False)
    except FileExistsError:
        pass
    deadline = time.monotonic() + 0.8
    while True:
        current = lock_info(directory)
        latest = current.get("holder") or {}
        if not current["active"] or (latest.get("token") and latest["token"] != target["token"]):
            _remove_request(marker)
            return dict(current, request_status="released", target=target, cleared=False,
                        message="指定持有者已释放执行锁。")
        if time.monotonic() >= deadline:
            return dict(current, request_status="pending", target=target, cleared=False,
                        message="已请求指定持有者有序结束，尚未观察到它释放锁。请用 --info 查看进展。")
        time.sleep(0.06)


def clear_lock(directory, force=False):
    path = Path(directory) / ".run.lock"
    try:
        with path.open("r+b", buffering=0) as lock:
            if not _take(lock):
                record, residue = _metadata(lock)
                info = _info(path, True, record, residue)
                if force:
                    return _request_stop(directory, path, info)
                raise RunLocked(info)
            record, residue = _metadata(lock)
            legacy = _legacy_lock(path.with_name("run.lock"))
            if legacy and legacy[0]["active"]:
                raise RunLocked(legacy[0])
            removed_legacy = bool(legacy and _remove_legacy(path.with_name("run.lock"), legacy))
            if residue:
                _remove_request(_request_file(path, record))
                lock.truncate(1)
            return dict(_info(path, False, {}, False), cleared=residue or removed_legacy,
                        previous_holder=record or (legacy[0].get("recorded_holder") if legacy else None))
    except FileNotFoundError:
        legacy = _legacy_lock(path.with_name("run.lock"))
        if legacy and legacy[0]["active"]:
            raise RunLocked(legacy[0])
        removed = bool(legacy and _remove_legacy(path.with_name("run.lock"), legacy))
        return dict(_info(path, False, {}, False), cleared=removed,
                    previous_holder=legacy[0].get("recorded_holder") if legacy else None)


class Checkpoint:
    def __init__(self, directory):
        from legacy_history import legacy_serial
        self.root = Path(directory)
        self.path = self.root / "serial_progress.json"
        self.state = read_json(self.path, {})
        alternate = self.root / "boss_submit_serial_progress.json"
        if legacy_serial(self.state) or (not self.path.exists() and alternate.exists()):
            self.path = alternate
            self.state = read_json(self.path, {})
        if not isinstance(self.state, dict):
            raise ValueError(f"{self.path} 的运行状态无效。")

    def view_path(self, filename, *, fallback=False):
        original = self.root / filename
        if self.path.name == "serial_progress.json":
            return original
        alternate = self.root / ("boss_submit_" + filename)
        return original if fallback and not alternate.exists() else alternate

    def save(self):
        s = self.state
        s["updated_at"] = now().isoformat()
        write_json(self.path, s)
        views = {
            "page_state.json": s["page"],
            "batch_state.json": s["batch"],
            "page_window.json": {"total_cards": len(s["window"]), "jobs": s["window"]},
            "jd_to_read.json": s["queue"],
            "current_jd.json": s["current_jd"],
            "decision.json": s["decision"],
        }
        # The checkpoint is authoritative if the machine stops while writing a view.
        for filename, value in views.items():
            dest = self.view_path(filename)
            try:
                up_to_date = dest.exists() and read_json(dest) == value
            except ValueError:
                up_to_date = False
            if not up_to_date:
                write_json(dest, value)

