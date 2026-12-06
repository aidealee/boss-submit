"""Durable checkpoint, agent-facing JSON views and a process-wide workspace lock."""
import errno
import hashlib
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
    default = Path.home() / ".boss-submit"
    for candidate in (cwd, *cwd.parents):
        if candidate == default:
            return default
        db = candidate / "job_records.sqlite3"
        if db.is_file():
            with db.open("rb") as stream:
                if stream.read(16) == b"SQLite format 3\0":
                    return candidate
        for name in ("serial_progress.json", "boss_submit_serial_progress.json"):
            state = read_json(candidate / name, {})
            if legacy_serial(state) or (isinstance(state, dict) and state.get("phase") and state.get("session_id")):
                return candidate
        if legacy_stream(read_json(candidate / "stream_progress.json", {})):
            return candidate
        if candidate == cwd and default not in cwd.parents:
            profile = read_json(cwd / "user_profile.json", {})
            if isinstance(profile, dict) and "search_keywords" in profile and any(
                    k in profile for k in ("daily_target", "target_city", "city_code", "location_mode")):
                return candidate
        if candidate == Path.home():
            break
    return default


def profile_source(directory, explicit=None, *, state=None, use_checkpoint=True, location_mode=None,
                   independent=False, fresh_task=False):
    """Resolve the run profile independently of the directory holding the shared ledger."""
    root = Path(directory).expanduser().resolve()
    state = Checkpoint(root).state if state is None else state
    if fresh_task:
        state = {"phase": "finished"}
    serial = state.get("profile_binding") or {}
    halted = state.get("stop_config") if state.get("phase") == "halted" else None
    env_path = os.environ.get("BOSS_SUBMIT_PROFILE")
    try:
        standalone = {} if fresh_task else read_json(root / "standalone_profile_binding.json", {})
    except ValueError:
        if explicit is None and not env_path:
            raise
        standalone = {}
    sources = [s for s in (halted, serial, standalone) if isinstance(s, dict) and s.get("profile_loaded")
               and s.get("profile_path")]
    if state.get("phase") == "finished" or independent:
        sources.sort(key=lambda s: s.get("loaded_at", ""), reverse=True)
    bound = sources[0] if sources else {}
    cursor = Path.cwd()
    local = root / "profile.json"
    while root in cursor.parents:
        if (cursor / "profile.json").is_file():
            local = cursor / "profile.json"
            break
        cursor = cursor.parent
    run_directory = str(local.parent) if local.is_file() else None
    new_batch = (run_directory and local.parent != root and run_directory != bound.get("run_directory")
                 and str(local) != bound.get("profile_path"))
    bound_origin = ("stop_config" if bound is halted else
                    "checkpoint" if bound is serial else "standalone_binding")
    revised = state.get("revision_profile_path")
    active_revision = revised and (state.get("phase") != "finished" or use_checkpoint and not independent)
    if active_revision and (use_checkpoint or state.get("phase") not in (None, "finished")):
        if explicit is not None and Path(explicit).expanduser().resolve() != Path(revised):
            raise ValueError("本轮已绑定修订画像；请以 revise-round 修改当前画像或省略 --profile 继续。")
        if location_mode is not None:
            raise ValueError("本轮地点范围已绑定；请用 revise-round 修改 profile.location_mode。")
        path, origin = Path(revised), "round_revision"
    elif explicit is not None:
        path, origin = Path(explicit), "--profile"
    elif env_path:
        path, origin = Path(env_path), "BOSS_SUBMIT_PROFILE"
    elif new_batch:
        path, origin = local, "run_directory"
    elif use_checkpoint and bound and (independent or state.get("phase") not in (None, "finished")):
        path, origin = Path(bound["profile_path"]), bound_origin
    elif local.is_file():
        path, origin = local, "run_directory"
    elif bound and (use_checkpoint or state.get("phase") != "finished"):
        path, origin = Path(bound["profile_path"]), bound_origin
    else:
        path, origin = root / "user_profile.json", "data_directory"
    path = path.expanduser().resolve()
    inherited = next((s for s in sources if Path(s["profile_path"]) == path), {})
    fresh = (origin == "run_directory" and new_batch) or (
        not use_checkpoint and origin in ("--profile", "BOSS_SUBMIT_PROFILE", "run_directory"))
    override = location_mode
    inherited_sha = None
    if override is None and not fresh and inherited.get("location_mode_override") is not None:
        override = inherited["location_mode_override"]
        inherited_sha = inherited.get("profile_sha256")
    prior_goal = {}
    if state.get("phase") not in (None, "finished") and state.get("daily_target") and state.get("profile_hash"):
        prior_goal = {"saved_target": state["daily_target"], "saved_profile_hash": state["profile_hash"]}
    return {**prior_goal, "data_dir": str(root), "run_directory": run_directory, "profile_path": str(path), "profile_source": origin,
            "location_mode_override": override, "override_profile_sha256": inherited_sha, "profile_loaded": False}


def load_run_profile(source, *, require_browser=True):
    """Fingerprint and normalize the same bytes. Missing round profiles are never substituted."""
    from policy import location_mode, normalize_profile
    path = Path(source["profile_path"])
    source["profile_loaded"] = False
    for key in ("profile_hash", "location_mode", "location_mode_source", "screening_mode", "loaded_at", "profile_sha256"):
        source.pop(key, None)
    try:
        content = path.read_bytes()
        source["profile_sha256"] = hashlib.sha256(content).hexdigest()
        original = json.loads(content.decode("utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"无法读取本轮画像 {path}（{source['profile_source']}）：{exc}") from exc
    if source.get("override_profile_sha256") and source["override_profile_sha256"] != source["profile_sha256"]:
        source.update(location_mode_override=None, override_profile_sha256=None)
    if source.get("location_mode_override") is not None:
        if not isinstance(original, dict):
            raise ValueError(f"本轮画像 {path} 须为 JSON 对象。")
        original = dict(original, location_mode=source["location_mode_override"])
        mode_source = "bound_override" if source.get("override_profile_sha256") else "--location-mode"
    else:
        mode_source = "profile" if isinstance(original, dict) and "location_mode" in original else "target_city"
    try:
        profile = normalize_profile(original, require_browser=require_browser)
    except ValueError as exc:
        raise ValueError(f"本轮画像 {path}（{source['profile_source']}）无效：{exc}") from exc
    def canonical_bytes(value):
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    # Older releases inserted a target into the effective profile. Restore only an
    # already recorded target whose entire profile still matches that checkpoint.
    if "daily_target" not in original and source.get("saved_target"):
        previous = dict(profile, daily_target=source["saved_target"])
        variants = (previous, dict(previous, screening_mode="card_first"), dict(previous, screening_mode="full_jd_first"))
        if any(hashlib.sha256(canonical_bytes(v)).hexdigest() == source["saved_profile_hash"] for v in variants):
            profile = previous
    canonical = canonical_bytes(profile)
    source.update(profile_loaded=True, loaded_at=now().isoformat(), location_mode=location_mode(profile),
                  screening_mode="full_jd_first",
                  location_mode_source=mode_source,
                  profile_hash=hashlib.sha256(canonical).hexdigest())
    return profile


def is_location_stop(code, detail=""):
    if code == "city_mismatch":
        return True
    if code != "account_mismatch" or not isinstance(detail, str):
        return False
    if detail == "当前页面城市代码与用户画像不一致":
        return True
    prefix = "页面未显示画像的目标城市 "
    return detail.startswith(prefix) and detail[len(prefix):].isalpha()


def legacy_account_unverified(code, detail):
    # 2.0.0 recorded these exact missing-observation messages as a positive login gate.
    if code == "account_mismatch":
        return detail in ("已绑定页面的登录账号未能再次确认", "操作筛选前未能确认本轮登录账号")
    return code == "auth_fail" and detail in (
        "已打开职位页，但无法确认之前使用的登录账号", "职位页没有可核实的登录账号",
        "筛选页缺少可核实的登录账号", "页面没有可验证的已登录账户信息，请人工确认登录状态",
        "缺少已绑定的登录账号，无法核实当前职位页", "并行采集需要先核实本轮会话和登录账号")


def recheckable_profile_stop(code, detail):
    return is_location_stop(code, detail) or legacy_account_unverified(code, detail)


def clear_location_stop(directory, observed):
    """Called under the workspace lock after the current page passed profile verification."""
    marker = Path(directory) / "batch_delivery_stop.json"
    if (isinstance(observed, dict) and recheckable_profile_stop(observed.get("code"), observed.get("detail"))
            and read_json(marker) == observed):
        marker.unlink(missing_ok=True)


def _share_retry(action, *args):
    """A Windows reader or atomic replacer can momentarily deny the other side a handle."""
    deadline = time.monotonic() + 1.0
    delay = 0.005
    while True:
        try:
            return action(*args)
        except OSError as exc:
            winerror = getattr(exc, "winerror", None)
            sharing = winerror in {5, 32, 33} or (
                os.name == "nt" and winerror is None and exc.errno == errno.EACCES)
            if not sharing or time.monotonic() >= deadline:
                raise
            time.sleep(delay)
            delay = min(0.05, delay * 2)


def file_stamp(path):
    """Cheap change detector for checkpoint/stop polling, including Windows replace contention."""
    try:
        stat = _share_retry(path.stat)
    except FileNotFoundError:
        return None
    return stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def read_json(path, default=None):
    try:
        raw = _share_retry(path.read_bytes)
    except FileNotFoundError:
        return default
    except OSError as exc:
        raise ValueError(f"无法读取 {path}，请先修复该文件：{exc}") from exc
    try:
        return json.loads(raw.decode("utf-8-sig"))
    except (UnicodeError, ValueError) as exc:
        raise ValueError(f"无法读取 {path}，请先修复该文件：{exc}") from exc


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix="." + path.name + "-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as out:
            out.write(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False))
            out.write("\n")
            out.flush()
            os.fsync(out.fileno())
        _share_retry(os.replace, name, path)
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

    def save(self, *, refresh_views=True):
        s = self.state
        s["updated_at"] = now().isoformat()
        write_json(self.path, s)
        if not refresh_views:
            return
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

