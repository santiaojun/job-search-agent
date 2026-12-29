"""Lightweight, sequential execution on a memory-constrained laptop (16 GB, user request 2026-12-14).

- Memory checks before resource-intensive steps (application browser, Codex call). When free memory stays below
  the configured minimum, the step is paused (ResourcePaused): nothing has been changed yet, so re-running the
  same command resumes from the saved application state.
- At most one application browser and one Codex call at a time, across processes (pid lock files).
- Cleanup of *orphaned project-owned* browser processes only: Chrome processes whose --user-data-dir lies inside
  this project's browser profile folder, and only while no live tool process holds the browser lock. Nothing
  else is ever terminated.
No browser security feature is disabled here.
"""
from __future__ import annotations

import ctypes
import json
import os
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator


class ResourcePaused(RuntimeError):
    """Not enough free memory after waiting: the step was not started; re-run to resume."""


class LockBusy(RuntimeError):
    """Another live tool process holds this lock (e.g. an application browser is already open)."""


# ------------------------------------------------------------------ memory
def available_mb() -> float | None:
    """Available physical memory in MB, or None when it cannot be read."""
    if sys.platform == "win32":
        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
        st = MEMORYSTATUSEX()
        st.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
            return st.ullAvailPhys / (1024 * 1024)
        return None
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) / 1024
    except OSError:
        pass
    return None


@dataclass
class Settings:
    min_free_mb_browser: int = 1500
    min_free_mb_codex: int = 1000
    wait_max_s: int = 600
    poll_s: int = 20
    lock_dir: Path | None = None          # None (e.g. in unit tests): locks are not used
    profiles_dir: Path | None = None
    cleanup_orphans: bool = True


SETTINGS = Settings()
_PROBE: Callable[[], float | None] = available_mb
_SLEEP: Callable[[float], None] = time.sleep


def configure(cfg) -> None:
    """Called once per CLI process with the loaded AppConfig."""
    r = cfg.resources
    SETTINGS.min_free_mb_browser, SETTINGS.min_free_mb_codex = r.min_free_mb_browser, r.min_free_mb_codex
    SETTINGS.wait_max_s, SETTINGS.poll_s, SETTINGS.cleanup_orphans = r.wait_max_s, r.poll_s, r.cleanup_orphans
    SETTINGS.lock_dir = cfg.path(r.lock_dir)
    SETTINGS.profiles_dir = cfg.path(cfg.browser.profiles_dir)


def wait_for_memory(min_mb: int, what: str, max_wait_s: float | None = None, poll_s: float | None = None,
                    probe: Callable[[], float | None] | None = None,
                    sleep: Callable[[float], None] | None = None, log: Callable[[str], None] | None = None) -> float:
    """Wait (bounded) until at least `min_mb` MB are free. Returns the free MB, or raises ResourcePaused.
    An unreadable value never blocks work."""
    probe, sleep = probe or _PROBE, sleep or _SLEEP
    max_wait_s = SETTINGS.wait_max_s if max_wait_s is None else max_wait_s
    poll_s = SETTINGS.poll_s if poll_s is None else poll_s
    waited = 0.0
    while True:
        free = probe()
        if free is None or free >= min_mb:
            return free if free is not None else float("nan")
        if waited >= max_wait_s:
            raise ResourcePaused(f"{what}: only {free:.0f} MB free, need {min_mb} MB (waited {waited:.0f}s). "
                                 "Nothing was started; close other programs and re-run the same command to resume.")
        if log:
            log(f"{what}: {free:.0f} MB free, need {min_mb} MB; waiting {poll_s:.0f}s ...")
        sleep(poll_s)
        waited += poll_s


# ------------------------------------------------------------------ process locks
def pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    if sys.platform == "win32":
        k = ctypes.windll.kernel32
        h = k.OpenProcess(0x1000, False, int(pid))        # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        code = ctypes.c_ulong()
        ok = k.GetExitCodeProcess(h, ctypes.byref(code))
        k.CloseHandle(h)
        return bool(ok) and code.value == 259             # STILL_ACTIVE
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, ValueError):
        return False


class ProcessLock:
    """A pid file. Held while its owner process is alive; a stale file (dead owner) is taken over."""

    def __init__(self, path: Path, alive: Callable[[int | None], bool] | None = None):
        self.path, self.held = path, False
        self.alive = alive or (lambda pid: pid_alive(pid))      # late-bound (tests replace pid_alive)
        self._fd: int | None = None                              # OS lock: released by the OS if the owner dies

    def _os_lock(self) -> bool:
        """Atomic, non-blocking OS lock on a sidecar file (two processes can never both get it)."""
        fd = os.open(str(self.path.with_suffix(self.path.suffix + ".oslock")), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        self._fd = fd
        return True

    def _os_unlock(self) -> None:
        if self._fd is None:
            return
        try:
            if os.name == "nt":
                import msvcrt
                os.lseek(self._fd, 0, 0)
                msvcrt.locking(self._fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self._fd, fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            os.close(self._fd)
            self._fd = None

    def holder(self) -> int | None:
        try:
            pid = json.loads(self.path.read_text(encoding="utf-8")).get("pid")
        except (OSError, ValueError):
            return None
        return pid if self.alive(pid) else None

    def acquire(self, what: str = "") -> None:
        if self.held:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        busy = (f"{what or self.path.stem} is already in use by another process; finish or close it first (one at "
                "a time on this computer)")
        if not self._os_lock():
            owner = self.holder()
            raise LockBusy(busy.replace("another process", f"process {owner}") if owner else busy)
        owner = self.holder()                       # an older owner that predates the OS lock (or a test double)
        if owner is not None and owner != os.getpid():
            self._os_unlock()
            raise LockBusy(busy.replace("another process", f"process {owner}"))
        try:
            self.path.write_text(json.dumps({"pid": os.getpid(), "since": time.strftime("%Y-%m-%dT%H:%M:%S")}),
                                 encoding="utf-8")
        except BaseException:
            self._os_unlock()
            raise
        self.held = True

    def release(self) -> None:
        if self.held:
            try:
                if json.loads(self.path.read_text(encoding="utf-8")).get("pid") == os.getpid():
                    self.path.unlink()
            except (OSError, ValueError):
                pass
            self._os_unlock()
            self.held = False


@contextmanager
def slot(name: str, what: str) -> Iterator[None]:
    """Exclusive slot across processes (no-op when locks are not configured)."""
    if SETTINGS.lock_dir is None:
        yield
        return
    lk = ProcessLock(SETTINGS.lock_dir / f"{name}.lock")
    lk.acquire(what)
    try:
        yield
    finally:
        lk.release()


@contextmanager
def codex_slot() -> Iterator[None]:
    """One Codex call at a time, only with enough free memory."""
    if SETTINGS.lock_dir is not None:
        wait_for_memory(SETTINGS.min_free_mb_codex, "Codex call")
    with slot("codex", "a Codex call"):
        yield


def browser_lock() -> ProcessLock | None:
    return ProcessLock(SETTINGS.lock_dir / "browser.lock") if SETTINGS.lock_dir is not None else None


# ------------------------------------------------------------------ orphaned project browsers
Lister = Callable[[], list[dict]]


def list_processes() -> list[dict]:
    """[{pid, ppid, name, cmd}] for chrome.exe (Windows, read-only CIM query)."""
    if sys.platform != "win32":
        return []
    ps = ("Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | "
          "Select-Object ProcessId,ParentProcessId,Name,CommandLine | ConvertTo-Json -Compress")
    try:
        cp = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], capture_output=True,
                            text=True, timeout=60, shell=False)
        raw = json.loads(cp.stdout or "[]")
    except (OSError, ValueError, subprocess.SubprocessError):
        return []
    raw = [raw] if isinstance(raw, dict) else raw
    return [{"pid": r.get("ProcessId"), "ppid": r.get("ParentProcessId"), "name": r.get("Name") or "",
             "cmd": r.get("CommandLine") or ""} for r in raw]


def _norm(p: str) -> str:
    return p.replace("\\", "/").rstrip("/").lower()


def project_browser_processes(profiles_dir: Path, lister: Lister = list_processes) -> list[dict]:
    """Top-level Chrome processes started on this project's profile folder (never the user's own Chrome)."""
    root = _norm(str(profiles_dir.resolve()))
    out = []
    for p in lister():
        cmd = p.get("cmd") or ""
        if "--type=" in cmd:                       # renderer/GPU/utility children exit with their browser
            continue
        low = _norm(cmd)
        i = low.find("--user-data-dir=")
        if i < 0:
            continue
        udd = low[i + len("--user-data-dir="):].strip().strip('"')
        udd = udd.split('" ')[0].split(" --")[0].strip('"')
        if udd.startswith(root + "/") or udd == root:
            out.append(p)
    return out


def cleanup_orphans(profiles_dir: Path, lock: ProcessLock | None, lister: Lister = list_processes,
                    killer: Callable[[int], bool] | None = None) -> list[int]:
    """Stop orphaned project browsers. Does nothing while ANOTHER live tool process holds the browser lock (the
    caller itself holds it while cleaning up, so no new browser can start meanwhile)."""
    if lock is not None and lock.holder() not in (None, os.getpid()):
        return []
    kill = killer or _taskkill
    return [p["pid"] for p in project_browser_processes(profiles_dir, lister) if p.get("pid") and kill(p["pid"])]


def _taskkill(pid: int) -> bool:
    if sys.platform != "win32":
        return False
    cp = subprocess.run(["taskkill", "/PID", str(int(pid)), "/T", "/F"], capture_output=True, text=True,
                        timeout=60, shell=False)
    return cp.returncode == 0


# ------------------------------------------------------------------ "Restore pages?" after a killed session
def mark_profile_clean(profile_dir: Path, lister: Lister | None = None) -> bool:
    """A project browser that was killed (low memory, a stopped watcher, orphan cleanup) leaves its profile
    marked as crashed, and the next launch shows Chrome's "Restore pages?" bubble over the application form.
    Before launching, mark ONLY this project's own profile as cleanly exited - and never while any Chrome
    process is still using it. Returns True when the profile was changed."""
    prefs = Path(profile_dir) / "Default" / "Preferences"
    if not prefs.is_file():
        return False
    target = _norm(str(Path(profile_dir).resolve()))
    for p in project_browser_processes(Path(profile_dir).parent, lister or list_processes):
        low = _norm(p.get("cmd") or "")
        if target in low:
            return False                               # in use: leave it alone
    try:
        data = json.loads(prefs.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    prof = data.setdefault("profile", {})
    if prof.get("exit_type") in (None, "Normal") and prof.get("exited_cleanly") is not False:
        return False
    prof["exit_type"], prof["exited_cleanly"] = "Normal", True
    tmp = prefs.with_suffix(".ja-tmp")
    tmp.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, prefs)
    return True


# ================================================================== ResourceManager (user request 2026-12-15)
# Adaptive limits from AVAILABLE RAM (thresholds in `resources.tiers_gb`), sequential heavy phases, resumable
# checkpoints, a registry of project-owned workers, and one snapshot for the dashboard. Reduces concurrency,
# never the daily targets. Nothing outside this project is ever stopped.
from datetime import datetime, timezone  # noqa: E402

HEAVY_PHASES = ("application_review", "resume_preparation", "job_discovery")
LIGHT_PHASES = ("startup_research", "gmail_drafts", "mail_sync", "export")


@dataclass(frozen=True)
class Tier:
    name: str               # normal | reduced | low | critical | emergency | unknown
    max_tabs: int           # application tabs allowed now
    background: bool        # non-essential background tasks allowed
    new_work: bool          # new work may start (False: checkpoint and pause)
    stop_nonessential: bool # project-owned non-essential workers must stop (state is preserved)
    message: str


def tier_for(avail_mb: float | None, t: dict | None = None) -> Tier:
    """>6 GB: 5 tabs; 4-6: 3 tabs; 2-4: 1 tab, background suspended; 1-2: checkpoint + pause new work;
    <1: stop project-owned non-essential workers. Unreadable memory never blocks work."""
    t = {"five_tabs": 6.0, "three_tabs": 4.0, "one_tab": 2.0, "pause": 1.0, **(t or {})}
    if avail_mb is None or avail_mb != avail_mb:
        return Tier("unknown", 5, True, True, False, "available memory unreadable: limits not applied")
    gb = avail_mb / 1024
    if gb > t["five_tabs"]:
        return Tier("normal", 5, True, True, False, f"{gb:.1f} GB available: up to 5 tabs")
    if gb >= t["three_tabs"]:
        return Tier("reduced", 3, True, True, False, f"{gb:.1f} GB available: up to 3 tabs")
    if gb >= t["one_tab"]:
        return Tier("low", 1, False, True, False,
                    f"{gb:.1f} GB available: 1 tab, non-essential background tasks suspended")
    if gb >= t["pause"]:
        return Tier("critical", 0, False, False, False,
                    f"{gb:.1f} GB available: progress checkpointed, new work paused")
    return Tier("emergency", 0, False, False, True,
                f"{gb:.1f} GB available: non-essential project workers stopped, state preserved")


def _atomic_write(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False, default=str), encoding="utf-8")
    os.replace(tmp, path)


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Checkpoint:
    """A resumable, idempotent work queue in one JSON file (written atomically after every item).
    `done` keys are never redone; a 'running' checkpoint whose process died reads as 'interrupted'."""

    def __init__(self, root: Path, task: str, alive: Callable[[int | None], bool] | None = None):
        self.path = Path(root) / f"{task}.json"
        self.alive = alive or (lambda pid: pid_alive(pid))
        try:
            self.data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.data = {"task": task, "status": "new", "done": {}, "queue": [], "notes": [], "created": _now()}
        self.data.setdefault("done", {})
        self.data.setdefault("queue", [])

    @property
    def status(self) -> str:
        st = self.data.get("status", "new")
        if st == "running" and not self.alive(self.data.get("pid")):
            return "interrupted"
        return st

    def start(self) -> "Checkpoint":
        prev = self.status                                   # 'interrupted' when the last owner died
        if prev == "running" and self.data.get("pid") != os.getpid():
            raise LockBusy(f"task {self.data['task']} is running in process {self.data.get('pid')}")
        self.data.update(status="running", pid=os.getpid(), resumed_from=prev, started=_now())
        return self.save()

    def is_done(self, key: str) -> bool:
        return str(key) in self.data["done"]

    def mark(self, key: str, result=None) -> None:
        self.data["done"][str(key)] = {"at": _now(), "result": result}
        self.data["queue"] = [k for k in self.data["queue"] if k != str(key)]
        self.save()

    def enqueue(self, keys) -> int:
        new = [str(k) for k in keys if not self.is_done(k) and str(k) not in self.data["queue"]]
        self.data["queue"] += new
        self.save()
        return len(new)

    def pending(self) -> list[str]:
        return [k for k in self.data["queue"] if not self.is_done(k)]

    def pause(self, reason: str) -> None:
        self.data.update(status="paused", reason=reason, paused_at=_now())
        self.save()

    def finish(self) -> None:
        self.data.update(status="complete", finished=_now())
        self.save()

    def save(self) -> "Checkpoint":
        self.data["updated"] = _now()
        _atomic_write(self.path, self.data)
        return self

    def summary(self) -> dict:
        return {"task": self.data.get("task"), "status": self.status, "done": len(self.data["done"]),
                "pending": len(self.pending()), "updated": self.data.get("updated"),
                "reason": self.data.get("reason", "")}


class ResourceManager:
    """One place that decides how much may run now. Cheap to construct; reads memory on demand."""

    def __init__(self, cfg=None, *, root: Path | None = None, probe: Callable[[], float | None] | None = None,
                 alive: Callable[[int | None], bool] | None = None, lister: Callable[[], list[dict]] | None = None,
                 killer: Callable[[int], bool] | None = None):
        r = getattr(cfg, "resources", None)
        self.tiers = dict(getattr(r, "tiers_gb", None) or {})
        self.concurrent_heavy_gb = float(getattr(r, "concurrent_heavy_min_gb", 8.0))
        base = (Path(root) if root else Path(getattr(cfg, "root", None) or Path.cwd())).resolve()
        self.lock_dir = base / getattr(r, "lock_dir", "data/locks")
        self.ckpt_dir = base / getattr(r, "checkpoint_dir", "data/checkpoints")
        self.drives = [d for d in ("C:/", str(base)[:3]) if sys.platform == "win32"] or [str(base)]
        self.probe = probe or (lambda: _PROBE())
        self.alive = alive or (lambda pid: pid_alive(pid))
        self.lister = lister or (lambda: list_project_processes(base))   # late-bound (tests replace it)
        self.killer = killer or _taskkill

    # ---- limits
    def tier(self) -> Tier:
        return tier_for(self.probe(), self.tiers)

    def max_tabs(self, requested: int) -> int:
        t = self.tier()
        return max(1, min(int(requested), t.max_tabs or 1))

    def checkpoint(self, task: str) -> Checkpoint:
        return Checkpoint(self.ckpt_dir, task, self.alive)

    def guard(self, task: str, ckpt: Checkpoint | None = None, *, essential: bool = False) -> Tier:
        """Call between items of a long task. Critical/emergency (or low for non-essential work): checkpoint and
        raise ResourcePaused; re-running the same command resumes from the checkpoint."""
        t = self.tier()
        stop = (not t.new_work) or (not essential and not t.background and task not in LIGHT_PHASES)
        if stop:
            reason = f"{task} paused: {t.message}"
            if ckpt is not None:
                ckpt.pause(reason)
            self._paused(task, reason)
            raise ResourcePaused(reason + ". Re-run the same command to resume from the checkpoint.")
        self._paused(task, None)
        return t

    # ---- sequential phases
    @contextmanager
    def phase(self, name: str, *, essential: bool = True) -> Iterator[Tier]:
        """Run a phase. Heavy phases are exclusive across processes unless at least `concurrent_heavy_min_gb`
        is available; any phase waits for nothing - it is paused (not started) when memory is short."""
        t = self.guard(name, essential=essential)
        locks: list[ProcessLock] = []
        try:
            if name in HEAVY_PHASES:
                first = ProcessLock(self.lock_dir / "phase_heavy.lock", self.alive)
                try:
                    first.acquire(f"phase {name}")
                    locks.append(first)
                except LockBusy:
                    free = self.probe()
                    if free is None or free / 1024 < self.concurrent_heavy_gb:
                        raise LockBusy(f"{name} not started: another resource-intensive phase "
                                       f"({self._phase_name('phase_heavy')}) is running and less than "
                                       f"{self.concurrent_heavy_gb:.0f} GB is available; it runs after that one")
                    second = ProcessLock(self.lock_dir / "phase_heavy2.lock", self.alive)
                    second.acquire(f"phase {name}")
                    locks.append(second)
            self._set_phase(name, locks[0].path.stem if locks else f"light-{os.getpid()}")
            yield t
        finally:
            for lk in locks:
                lk.release()
            self._clear_phase()

    def _phase_file(self) -> Path:
        return self.lock_dir / "phases.json"

    def _read_phases(self) -> dict:
        try:
            d = json.loads(self._phase_file().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return {k: v for k, v in d.items() if self.alive(v.get("pid"))}

    def _set_phase(self, name: str, slot_name: str) -> None:
        d = self._read_phases()
        d[str(os.getpid())] = {"phase": name, "pid": os.getpid(), "slot": slot_name, "since": _now()}
        _atomic_write(self._phase_file(), d)

    def _clear_phase(self) -> None:
        d = self._read_phases()
        d.pop(str(os.getpid()), None)
        _atomic_write(self._phase_file(), d)

    def _phase_name(self, slot_name: str) -> str:
        return next((v["phase"] for v in self._read_phases().values() if v.get("slot") == slot_name), "unknown")

    def phases(self) -> list[dict]:
        return list(self._read_phases().values())

    # ---- paused tasks
    def _paused(self, task: str, reason: str | None) -> None:
        p = self.ckpt_dir / "paused.json"
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            d = {}
        if reason is None and task not in d:
            return
        if reason is None:
            d.pop(task, None)
        else:
            d[task] = {"reason": reason, "at": _now()}
        _atomic_write(p, d)

    def paused(self) -> dict:
        try:
            return json.loads((self.ckpt_dir / "paused.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def checkpoints(self) -> list[dict]:
        if not self.ckpt_dir.is_dir():
            return []
        return [self.checkpoint(p.stem).summary() for p in sorted(self.ckpt_dir.glob("*.json"))
                if p.name != "paused.json"]

    # ---- project-owned workers
    def register_worker(self, name: str, essential: bool) -> Path:
        p = self.lock_dir / "workers" / f"{os.getpid()}.json"
        _atomic_write(p, {"pid": os.getpid(), "name": name, "essential": essential, "since": _now()})
        return p

    def unregister_worker(self) -> None:
        try:
            (self.lock_dir / "workers" / f"{os.getpid()}.json").unlink()
        except OSError:
            pass

    def workers(self) -> list[dict]:
        out = []
        for p in sorted((self.lock_dir / "workers").glob("*.json")) if (self.lock_dir / "workers").is_dir() else []:
            try:
                w = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if self.alive(w.get("pid")):
                out.append(w)
            else:
                try:
                    p.unlink()                               # stale registration of a finished process
                except OSError:
                    pass
        return out

    def stop_nonessential(self) -> list[int]:
        """Emergency only: stop REGISTERED, non-essential project workers (never this process, never the
        process holding the application browser, never anything unregistered). They checkpoint per item, so
        their work resumes on the next run."""
        if not self.tier().stop_nonessential:
            return []
        browser_owner = ProcessLock(self.lock_dir / "browser.lock", self.alive).holder()
        stopped = []
        for w in self.workers():
            pid = w.get("pid")
            if w.get("essential") or pid in (os.getpid(), browser_owner):
                continue
            if self.killer(pid):
                stopped.append(pid)
                self._paused(w.get("name", "worker"), "stopped below the emergency memory threshold")
        return stopped

    # ---- snapshot for the CLI / dashboard
    def snapshot(self) -> dict:
        import shutil
        free = self.probe()
        disks = {}
        for d in dict.fromkeys(self.drives):
            try:
                u = shutil.disk_usage(d)
                disks[d[:2]] = {"free_gb": round(u.free / 2**30, 1), "total_gb": round(u.total / 2**30)}
            except OSError:
                pass
        t = tier_for(free, self.tiers)
        try:
            procs = self.lister()
        except Exception:                                    # noqa: BLE001
            procs = []
        return {"available_gb": None if free is None else round(free / 1024, 2), "total_gb": _total_gb(),
                "tier": t.name, "max_tabs": t.max_tabs, "message": t.message, "disks": disks,
                "processes": procs, "phases": self.phases(), "paused": self.paused(),
                "checkpoints": self.checkpoints(), "workers": self.workers()}


def _total_gb() -> float | None:
    try:
        import psutil
        return round(psutil.virtual_memory().total / 2**30, 1)
    except Exception:                                        # noqa: BLE001
        return None


def list_project_processes(root: Path | None = None) -> list[dict]:
    """This project's own processes (read-only): python running job_agent, and Chrome top-level processes on
    the project's browser_profiles folder. The user's own Chrome is never listed."""
    try:
        import psutil
    except ImportError:
        return []
    root_s = _norm(str(root or Path.cwd()))
    out = []
    for p in psutil.process_iter(["pid", "name", "cmdline", "memory_info", "create_time"]):
        try:
            cmd = " ".join(p.info["cmdline"] or [])
            low = _norm(cmd)
            name = (p.info["name"] or "").lower()
            kind = None
            if "job_agent" in low and name.startswith("python"):
                kind = "tool"
            elif name == "chrome.exe" and "--type=" not in low and "browser_profiles" in low and \
                    ("job-automation" in low or root_s in low):
                kind = "project browser"
            if kind:
                rss = p.info["memory_info"].rss if p.info["memory_info"] else 0
                args = [a for a in (p.info["cmdline"] or []) if not a.lower().endswith(("python.exe", "python"))]
                label = " ".join(args[:4]) if kind == "tool" else "Chrome (project profile)"
                out.append({"pid": p.info["pid"], "kind": kind, "mb": round(rss / 2**20), "cmd": label[:120]})
        except Exception:                                    # noqa: BLE001 - process exited / access denied
            continue
    return out


SUBCOMMANDS = ("dashboard", "run-day", "daily", "scan", "review-tabs", "submit-assist", "discover", "mail-")


def proc_audit(root: Path, alive: Callable | None = None, procs: list[dict] | None = None) -> dict:
    """Read-only audit of this project's processes: duplicate workers (a venv launcher + its child count once),
    project browsers whose launching tool has exited, and lock/registration files whose owner is dead.
    Nothing outside the project is listed. ``procs`` (tests) is a list of {pid, ppid, name, cmd, mb}."""
    alive = alive or pid_alive
    procs = _project_tree(root) if procs is None else procs
    by_pid = {p["pid"]: p for p in procs}
    tools = [p for p in procs if p["kind"] == "tool"]
    # a Windows venv python.exe is a launcher that starts the real interpreter with the same command line
    real = [p for p in tools if not any(c["ppid"] == p["pid"] and c["cmd"] == p["cmd"] for c in tools)]
    groups: dict[str, list[dict]] = {}
    for p in real:
        sub = next((s for s in SUBCOMMANDS if f" {s}" in f" {p['cmd']}"), "other")
        groups.setdefault(sub, []).append(p)
    duplicates = {k: [p["pid"] for p in v] for k, v in groups.items() if len(v) > 1 and k != "other"}
    browsers = [p for p in procs if p["kind"] == "project browser"]
    orphans = [p for p in browsers if p["ppid"] not in by_pid]
    stale = []
    lock = root / "data" / "run-day.lock"
    if lock.is_file():
        import re as _re
        try:
            m = _re.search(r"pid=(\d+)", lock.read_text(encoding="utf-8"))
        except OSError:
            m = None
        if m and not alive(int(m.group(1))):
            stale.append(str(lock))
    wdir = root / "data" / "locks" / "workers"
    for w in sorted(wdir.glob("*.json")) if wdir.is_dir() else []:
        if w.stem.isdigit() and not alive(int(w.stem)):
            stale.append(str(w))
    mb = sum(p["mb"] for p in procs)
    return {"processes": procs, "total_mb": mb, "duplicates": duplicates, "orphan_browsers": orphans,
            "stale_files": stale}


def clean_stale(audit: dict) -> list[str]:
    """Remove only lock/registration files whose owner process is dead. Never stops a process: duplicate
    workers and browsers are reported for the user to close (a browser may hold a form they are filling)."""
    done = []
    for f in audit["stale_files"]:
        try:
            Path(f).unlink()
            done.append(f)
        except OSError:
            pass
    return done


def _project_tree(root: Path) -> list[dict]:
    try:
        import psutil
    except ImportError:
        return []
    root_s = _norm(str(root))
    out = []
    for p in psutil.process_iter(["pid", "ppid", "name", "cmdline", "memory_info"]):
        try:
            cmd = " ".join(p.info["cmdline"] or [])
            low, name = _norm(cmd), (p.info["name"] or "").lower()
            kind = None
            if "job_agent" in low and name.startswith("python"):
                kind = "tool"
            elif name in ("chrome.exe", "chrome-headless-shell.exe", "msedge.exe") and "--type=" not in low and \
                    "browser_profiles" in low and ("job-automation" in low or root_s in low):
                kind = "project browser"
            if not kind:
                continue
            args = [a for a in (p.info["cmdline"] or []) if not a.lower().endswith(("python.exe", "python"))]
            rss = p.info["memory_info"].rss if p.info["memory_info"] else 0
            if kind == "project browser":                # include its renderer/GPU children in its memory
                for c in p.children(recursive=True):
                    try:
                        rss += c.memory_info().rss
                    except Exception:                    # noqa: BLE001
                        pass
            out.append({"pid": p.info["pid"], "ppid": p.info["ppid"], "kind": kind, "name": name,
                        "mb": round(rss / 2**20), "cmd": (" ".join(args[:4]) if kind == "tool"
                                                          else "browser (project profile)")[:120]})
        except Exception:                                    # noqa: BLE001 - exited / access denied
            continue
    return out
