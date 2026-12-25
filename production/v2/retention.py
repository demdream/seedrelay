"""Safe, allowlisted, symlink-aware log/report/sent-notification retention for SeedRelay V2."""

import ctypes
import ctypes.util
import errno
import json
import os
import platform
import re
import secrets
import stat
import sys
import time
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ACTIVE_LOG_RE = re.compile(r"^active-([0-9]{4}-[0-9]{2}-[0-9]{2})\.jsonl\Z", re.ASCII)
WORKER_LOG_RE = re.compile(r"^(worker|late-crossseed)\.jsonl(?:\.([1-9][0-9]*))?\Z", re.ASCII)
CLEANER_REPORT_RE = re.compile(r"^cleaner-([0-9]{4}-[0-9]{2}-[0-9]{2})\.json\Z", re.ASCII)
SENT_NOTICE_RE = re.compile(
    r"^(?:cleaner-([0-9]{4}-[0-9]{2}-[0-9]{2})|critical-([0-9a-f]{16}|[0-9]{1,24}))\.json\Z",
    re.ASCII,
)

BASELINE_FILE = "retention_baseline.json"
DEFAULT_MAX_SCAN = 2000
MAX_ROTATION_FILES = 50
RECEIPT_DAY_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}\Z", re.ASCII)
RECEIPT_CRIT_RE = re.compile(r"^critical-(?:[0-9a-f]{16}|[0-9]{1,24})\.json\Z", re.ASCII)
_SCAN_ITERS: dict[tuple[str, int, int], object] = {}


def reset_scanners() -> None:
    """Close and clear all cached in-process directory scan iterators."""
    for cached in list(_SCAN_ITERS.values()):
        it = cached[0] if isinstance(cached, list) else cached
        try:
            it.close()
        except OSError:
            pass
    _SCAN_ITERS.clear()


DEFAULT_RETENTION = {
    "logs_days": 30,
    "cleaner_reports_days": 90,
    "sent_notifications_days": 90,
    "jsonl_max_bytes": 10 * 1024 * 1024,
    "jsonl_max_files": 5,
}


def _is_owned_by_current(st: os.stat_result) -> bool:
    euid = os.geteuid()
    return euid == 0 or st.st_uid == euid


def _open_safe_root(state: Path) -> int | None:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        fd = os.open(state, flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISDIR(st.st_mode) or not _is_owned_by_current(st):
            os.close(fd)
            return None
        return fd
    except OSError:
        os.close(fd)
        return None


def _open_safe_dir_at(parent_fd: int, name: str) -> int | None:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        fd = os.open(name, flags, dir_fd=parent_fd)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISDIR(st.st_mode) or not _is_owned_by_current(st):
            os.close(fd)
            return None
        return fd
    except OSError:
        os.close(fd)
        return None


def _open_safe_subpath(root_fd: int, parts: tuple[str, ...]) -> int | None:
    cur_fd = os.dup(root_fd)
    for part in parts:
        nxt = _open_safe_dir_at(cur_fd, part)
        os.close(cur_fd)
        if nxt is None:
            return None
        cur_fd = nxt
    return cur_fd


def ensure_safe_subpath(state: Path, parts: tuple[str, ...]) -> int:
    """Open/create subdirectories anchored at state without following symlinks or wrong owners."""
    cur_fd = _open_safe_root(state)
    if cur_fd is None:
        raise ValueError("UNSAFE_STATE_DIR")
    for part in parts:
        nxt = _open_safe_dir_at(cur_fd, part)
        if nxt is None:
            try:
                os.mkdir(part, 0o700, dir_fd=cur_fd)
            except FileExistsError:
                pass
            except OSError as exc:
                os.close(cur_fd)
                raise ValueError("UNSAFE_SUBPATH") from exc
            nxt = _open_safe_dir_at(cur_fd, part)
        os.close(cur_fd)
        if nxt is None:
            raise ValueError("UNSAFE_SUBPATH")
        cur_fd = nxt
    return cur_fd


def _safe_regular_file_at(dir_fd: int, name: str) -> os.stat_result | None:
    try:
        st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode):
        return None
    if not _is_owned_by_current(st) or st.st_nlink != 1:
        return None
    return st


def read_json_at(dir_fd: int, name: str, max_bytes: int = 64_000_000):
    """Safely read a regular JSON file anchored to dir_fd without following symlinks."""
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dir_fd)
    except OSError as exc:
        raise ValueError("UNSAFE_JSON") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or not _is_owned_by_current(st) or st.st_size >= max_bytes:
            raise ValueError("UNSAFE_JSON")
        with os.fdopen(fd, "r", encoding="utf-8", closefd=False) as f:
            return json.load(f)
    finally:
        os.close(fd)


def _open_exclusive_staging_dir_at(dir_fd: int, name: str) -> tuple[int, str, os.stat_result]:
    """Create and open an exclusive 0o700 staging directory anchored to dir_fd."""
    for _ in range(8):
        candidate = f".{name}.stage.{os.getpid()}.{secrets.token_hex(6)}"
        try:
            os.mkdir(candidate, 0o700, dir_fd=dir_fd)
        except FileExistsError:
            continue
        stage_fd: int | None = None
        try:
            stage_fd = os.open(
                candidate, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd
            )
            st = os.fstat(stage_fd)
            if not stat.S_ISDIR(st.st_mode) or not _is_owned_by_current(st):
                raise ValueError("UNSAFE_STAGING_DIR")
            if stat.S_IMODE(st.st_mode) != 0o700:
                os.chmod(stage_fd, 0o700)
                st = os.fstat(stage_fd)
            if (stat.S_IMODE(st.st_mode) & 0o077) != 0:
                raise ValueError("UNSAFE_STAGING_DIR")
            return stage_fd, candidate, st
        except Exception:
            if stage_fd is not None:
                os.close(stage_fd)
            raise
    raise RuntimeError("STAGING_DIR_COLLISION")


def durable_json_at(
    dir_fd: int, name: str, payload: dict, *, exclusive: bool = False
) -> os.stat_result:
    """Atomically write JSON anchored to dir_fd, using a 0o700 staging directory.

    When exclusive=True (initial creation), publishes via _rename_noreplace_at so an existing
    or concurrently created target raises FileExistsError without overwriting or using os.replace.
    Note: 0o700 staging isolates against other UIDs, not against concurrent same-UID writers.
    Returns the stat_result of the written temp file before rename.
    """
    try:
        os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        if exclusive:
            raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), name)
        if _safe_regular_file_at(dir_fd, name) is None:
            raise ValueError("UNSAFE_TARGET_FILE")
    except FileNotFoundError:
        pass

    stage_fd, stage_name, stage_st = _open_exclusive_staging_dir_at(dir_fd, name)
    tmp_name = "payload.tmp"
    fd: int | None = None
    replaced = False
    st: os.stat_result | None = None
    try:
        fd = os.open(
            tmp_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=stage_fd,
        )
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or not _is_owned_by_current(st) or st.st_nlink != 1:
            raise ValueError("UNSAFE_TMP_FILE")
        os.chmod(fd, 0o600)
        data = json.dumps(payload, sort_keys=True).encode("utf-8")
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            view = view[written:]
        os.fsync(fd)
        tmp_st = _safe_regular_file_at(stage_fd, tmp_name)
        if tmp_st is None or (tmp_st.st_dev, tmp_st.st_ino) != (st.st_dev, st.st_ino):
            raise ValueError("UNSAFE_TMP_FILE")
        if exclusive:
            _rename_noreplace_at(stage_fd, tmp_name, name, dst_dir_fd=dir_fd)
        else:
            os.replace(tmp_name, name, src_dir_fd=stage_fd, dst_dir_fd=dir_fd)
        replaced = True
        os.fsync(dir_fd)
        return st
    finally:
        try:
            if not replaced and st is not None:
                try:
                    os.unlink(tmp_name, dir_fd=stage_fd)
                except OSError:
                    pass
        finally:
            if fd is not None:
                os.close(fd)
            os.close(stage_fd)
            try:
                cur_stage_st = os.stat(stage_name, dir_fd=dir_fd, follow_symlinks=False)
                if stat.S_ISDIR(cur_stage_st.st_mode) and (
                    cur_stage_st.st_dev,
                    cur_stage_st.st_ino,
                ) == (stage_st.st_dev, stage_st.st_ino):
                    os.rmdir(stage_name, dir_fd=dir_fd)
            except OSError:
                pass


def _parse_day(day_str: str) -> date | None:
    try:
        return datetime.strptime(day_str, "%Y-%m-%d").date()
    except ValueError:
        return None


class AtomicRenameUnsupportedError(OSError):
    """Raised when atomic no-replace dir_fd rename is unavailable on this OS or filesystem."""


_LIBC_CACHE = None
_LINUX_RENAMEAT2_NOREPLACE = 1
_DARWIN_RENAMEATX_EXCL = 4
_LINUX_SYS_RENAMEAT2 = {
    "x86_64": 316,
    "amd64": 316,
    "aarch64": 276,
    "arm64": 276,
    "riscv64": 276,
    "i386": 353,
    "i686": 353,
    "armv7l": 382,
}


def _get_libc():
    global _LIBC_CACHE
    if _LIBC_CACHE is not None:
        return _LIBC_CACHE
    if sys.platform == "darwin":
        libc = ctypes.CDLL("libc.dylib", use_errno=True)
    elif sys.platform.startswith("linux"):
        libc_name = ctypes.util.find_library("c") or "libc.so.6"
        libc = ctypes.CDLL(libc_name, use_errno=True)
    else:
        raise AtomicRenameUnsupportedError(
            errno.ENOSYS, f"ATOMIC_RENAME_UNSUPPORTED_PLATFORM:{sys.platform}"
        )
    _LIBC_CACHE = libc
    return libc


def _atomic_primitive_name() -> str:
    if sys.platform.startswith("linux"):
        return "renameat2(RENAME_NOREPLACE)"
    if sys.platform == "darwin":
        return "renameatx_np(RENAME_EXCL)"
    return f"unsupported({sys.platform})"


def _rename_noreplace_at(dir_fd: int, src: str, dst: str, dst_dir_fd: int | None = None) -> None:
    """Atomically rename src (in dir_fd) to dst (in dst_dir_fd or dir_fd).

    Fails with EEXIST if dst exists.

    Uses Linux renameat2(RENAME_NOREPLACE) or macOS renameatx_np(RENAME_EXCL). Never falls back
    to non-atomic link/unlink or overwriting rename/replace.
    """
    if not src or not dst or "/" in src or "/" in dst or "\x00" in src or "\x00" in dst:
        raise ValueError("INVALID_RENAME_NAME")
    target_dir_fd = dir_fd if dst_dir_fd is None else dst_dir_fd
    libc = _get_libc()
    src_b = os.fsencode(src)
    dst_b = os.fsencode(dst)
    ctypes.set_errno(0)

    if sys.platform.startswith("linux"):
        if hasattr(libc, "renameat2"):
            fn = libc.renameat2
            fn.argtypes = [
                ctypes.c_int,
                ctypes.c_char_p,
                ctypes.c_int,
                ctypes.c_char_p,
                ctypes.c_uint,
            ]
            fn.restype = ctypes.c_int
            rc = fn(dir_fd, src_b, target_dir_fd, dst_b, _LINUX_RENAMEAT2_NOREPLACE)
        else:
            sysno = _LINUX_SYS_RENAMEAT2.get(platform.machine().lower())
            if sysno is None:
                raise AtomicRenameUnsupportedError(
                    errno.ENOSYS, f"RENAMEAT2_SYSCALL_UNAVAILABLE:{platform.machine()}"
                )
            sc = libc.syscall
            sc.argtypes = [
                ctypes.c_long,
                ctypes.c_int,
                ctypes.c_char_p,
                ctypes.c_int,
                ctypes.c_char_p,
                ctypes.c_uint,
            ]
            sc.restype = ctypes.c_long
            rc = sc(sysno, dir_fd, src_b, target_dir_fd, dst_b, _LINUX_RENAMEAT2_NOREPLACE)
    elif sys.platform == "darwin":
        if not hasattr(libc, "renameatx_np"):
            raise AtomicRenameUnsupportedError(errno.ENOSYS, "RENAMEATX_NP_UNAVAILABLE")
        fn = libc.renameatx_np
        fn.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        fn.restype = ctypes.c_int
        rc = fn(dir_fd, src_b, target_dir_fd, dst_b, _DARWIN_RENAMEATX_EXCL)
    else:
        raise AtomicRenameUnsupportedError(
            errno.ENOSYS, f"ATOMIC_RENAME_UNSUPPORTED_PLATFORM:{sys.platform}"
        )

    if rc != 0:
        err = ctypes.get_errno() or errno.EIO
        unsupported_errnos = {errno.ENOSYS, errno.ENOTSUP, errno.EINVAL}
        if hasattr(errno, "EOPNOTSUPP"):
            unsupported_errnos.add(errno.EOPNOTSUPP)
        if err in unsupported_errnos:
            raise AtomicRenameUnsupportedError(
                err, f"ATOMIC_RENAME_FS_UNSUPPORTED:{_atomic_primitive_name()}:{os.strerror(err)}"
            )
        raise OSError(err, os.strerror(err), src, None, dst)


def probe_atomic_noreplace_support(target_dir: Path, parts: tuple[str, ...] = ()) -> dict:
    """Verify atomic no-replace rename support on a disposable directory on the exact target FS."""
    primitive = _atomic_primitive_name()
    if parts:
        try:
            root_fd = ensure_safe_subpath(target_dir, parts)
        except ValueError as exc:
            return {
                "supported": False,
                "platform": sys.platform,
                "primitive": primitive,
                "diagnostic": str(exc),
            }
    else:
        root_fd = _open_safe_root(target_dir)
        if root_fd is None:
            return {
                "supported": False,
                "platform": sys.platform,
                "primitive": primitive,
                "diagnostic": "UNSAFE_OR_MISSING_TARGET_DIR",
            }
    probe_name = f".seedrelay-fs-probe.{os.getpid()}.{secrets.token_hex(6)}"
    probe_fd = None
    try:
        os.mkdir(probe_name, 0o700, dir_fd=root_fd)
        probe_fd = _open_safe_dir_at(root_fd, probe_name)
        if probe_fd is None:
            return {
                "supported": False,
                "platform": sys.platform,
                "primitive": primitive,
                "diagnostic": "UNSAFE_PROBE_DIR",
            }
        for fname, data in (("src", b"probe-data"), ("existing", b"keep-existing")):
            fd = os.open(
                fname,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
                dir_fd=probe_fd,
            )
            try:
                os.write(fd, data)
            finally:
                os.close(fd)

        try:
            _rename_noreplace_at(probe_fd, "src", "existing")
            return {
                "supported": False,
                "platform": sys.platform,
                "primitive": primitive,
                "diagnostic": "EEXIST_NOT_ENFORCED",
            }
        except FileExistsError:
            pass

        _rename_noreplace_at(probe_fd, "src", "dst")
        st_dst = _safe_regular_file_at(probe_fd, "dst")
        if st_dst is None:
            return {
                "supported": False,
                "platform": sys.platform,
                "primitive": primitive,
                "diagnostic": "PROBE_DST_INVALID",
            }
        return {
            "supported": True,
            "platform": sys.platform,
            "primitive": primitive,
            "diagnostic": "OK",
        }
    except AtomicRenameUnsupportedError as exc:
        return {
            "supported": False,
            "platform": sys.platform,
            "primitive": primitive,
            "diagnostic": str(exc),
        }
    except OSError as exc:
        return {
            "supported": False,
            "platform": sys.platform,
            "primitive": primitive,
            "diagnostic": f"PROBE_OS_ERROR:{exc.errno}:{exc.strerror}",
        }
    finally:
        if probe_fd is not None:
            for fn in ("src", "existing", "dst"):
                try:
                    os.unlink(fn, dir_fd=probe_fd)
                except OSError:
                    pass
            os.close(probe_fd)
        try:
            os.rmdir(probe_name, dir_fd=root_fd)
        except OSError:
            pass
        os.close(root_fd)


def _validate_rotation_slot(dir_fd: int, name: str) -> tuple[bool, bool, os.stat_result | None]:
    """Return (is_safe, exists, stat_result) for a rotation slot without following symlinks."""
    try:
        st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return True, False, None
    except OSError:
        return False, True, None
    if not stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode):
        return False, True, None
    if not _is_owned_by_current(st) or st.st_nlink != 1:
        return False, True, None
    return True, True, st


def _effective_jsonl_max_files(max_files: int) -> int:
    """Return the effective bounded generation count for rotation and purge."""
    val = int(max_files)
    return min(val, MAX_ROTATION_FILES) if val >= 1 else 0


def _parse_worker_generation(name: str, max_files: int) -> tuple[str, int] | None:
    """Parse an ASCII canonical rotated worker/late-crossseed filename within the bound."""
    bounded_max = _effective_jsonl_max_files(max_files)
    if bounded_max < 1:
        return None
    m = WORKER_LOG_RE.fullmatch(name)
    if not m or m.group(2) is None:
        return None
    idx = int(m.group(2))
    if not (1 <= idx <= bounded_max):
        return None
    return f"{m.group(1)}.jsonl", idx


def _rotate_jsonl_at_status(
    dir_fd: int,
    base_name: str,
    max_bytes: int,
    max_files: int,
    *,
    allow_unlink: bool = True,
    max_scan: int = DEFAULT_MAX_SCAN,
    diagnostics: list[str] | None = None,
    stats: dict | None = None,
) -> tuple[int, bool]:
    """Atomically rotate cumulative JSONL in a single no-replace rename to a free generation.

    Uses dir_fd-anchored atomic no-replace rename (Linux renameat2 RENAME_NOREPLACE / macOS
    renameatx_np RENAME_EXCL) from base_name to the lowest free slot in 1..bounded_max.
    - No chain shifting, no mutable rotate-state plan, no stash file, no unlink, no rollback layer.
    - Any pre-existing legacy .rotate-state.json or isolated .rotate-stash.* (safe or unsafe)
      is preserved untouched and causes rotation to refuse with a diagnostic so ambiguous state
      is never mutated.
    - Legacy stash detection uses a bounded directory scan (max_scan); if the directory exceeds
      max_scan or cannot be scanned completely, rotation refuses with ROTATE_STASH_SCAN_INCOMPLETE.
    - If all bounded generations 1..bounded_max are occupied, rotation refuses with
      NO_FREE_GENERATION without deleting or overwriting historical archives.
    """
    del allow_unlink  # Single no-replace rename never unlinks or overwrites any archive.

    def _diag(msg: str) -> None:
        if diagnostics is not None:
            diagnostics.append(f"{base_name}:{msg}")

    state_name = f".{base_name}.rotate-state.json"
    safe_state, exists_state, _ = _validate_rotation_slot(dir_fd, state_name)
    if not safe_state:
        _diag("UNSAFE_ROTATE_STATE")
        return 0, True
    if exists_state:
        _diag("LEGACY_ROTATE_STATE_PRESENT")
        return 0, True

    if max_files < 1:
        return 0, False
    bounded_max = _effective_jsonl_max_files(max_files)
    safe_base, exists_base, st = _validate_rotation_slot(dir_fd, base_name)
    if not safe_base:
        _diag("UNSAFE_BASE_LOG")
        return 0, True
    if not exists_base or st is None:
        return 0, False
    if st.st_size <= max_bytes:
        return 0, False

    if max_scan < 1:
        _diag("ROTATE_STASH_SCAN_INCOMPLETE")
        return 0, True

    stash_prefix = f".{base_name}.rotate-stash."
    stash_exact = f".{base_name}.rotate-stash"
    scanned = 0
    try:
        # On Linux, os.scandir(dir_fd) shares the open file description's directory offset.
        # Rewind so repeated scans on the same dir_fd always start from the beginning.
        os.lseek(dir_fd, 0, os.SEEK_SET)
        with os.scandir(dir_fd) as it:
            while True:
                if scanned >= max_scan:
                    _diag("ROTATE_STASH_SCAN_INCOMPLETE")
                    return 0, True
                entry = next(it, None)
                if entry is None:
                    break
                scanned += 1
                if stats is not None:
                    stats["entries_scanned"] += 1
                if entry.name.startswith(stash_prefix) or entry.name == stash_exact:
                    safe_stash, _, _ = _validate_rotation_slot(dir_fd, entry.name)
                    if not safe_stash:
                        _diag("UNSAFE_ROTATE_STASH")
                        return 0, True
                    _diag("LEGACY_ROTATE_STASH_PRESENT")
                    return 0, True
    except OSError:
        _diag("ROTATE_STASH_SCAN_INCOMPLETE")
        return 0, True

    first_free: int | None = None
    for idx in range(1, bounded_max + 1):
        safe, exists, _ = _validate_rotation_slot(dir_fd, f"{base_name}.{idx}")
        if not safe:
            _diag(f"UNSAFE_ROTATION_SLOT:{idx}")
            return 0, True
        if not exists and first_free is None:
            first_free = idx

    if first_free is None:
        _diag("NO_FREE_GENERATION")
        return 0, True

    dst = f"{base_name}.{first_free}"
    try:
        _rename_noreplace_at(dir_fd, base_name, dst)
    except FileExistsError:
        _diag(f"ROTATE_DST_COLLISION:{first_free}")
        return 0, True
    except AtomicRenameUnsupportedError as exc:
        _diag(str(exc))
        return 0, True
    except OSError as exc:
        _diag(f"ROTATE_FAILED:{exc.errno}:{exc.strerror}")
        return 0, True

    os.fsync(dir_fd)
    return 1, False


def _rotate_jsonl_at(
    dir_fd: int, base_name: str, max_bytes: int, max_files: int, *, allow_unlink: bool = True
) -> int:
    """Atomically rotate cumulative JSONL when over max_bytes.

    Never truncates or overwrites on conflict.
    """
    rot, _ = _rotate_jsonl_at_status(
        dir_fd, base_name, max_bytes, max_files, allow_unlink=allow_unlink
    )
    return rot


def purge_worker_generations_at(
    dir_fd: int,
    max_files: int,
    logs_days: int,
    *,
    now_epoch: float | None = None,
    lock_fd: int | None = None,
    all_writers_locked: bool = False,
    refused_bases: set[str] | None = None,
    max_ops: int = 200,
    max_scan: int = DEFAULT_MAX_SCAN,
    diagnostics: list[str] | None = None,
    allow_unlink: bool = True,
) -> tuple[int, bool]:
    """Non-destructive purge gate for worker/late-crossseed generations in SeedRelay V2.

    UID / Lock / Atomicity model:
    - stat followed by os.unlink is NOT atomic (TOCTOU window if another process can mutate dir_fd).
    - 0o700 directory permissions isolate against other UIDs, NOT against same-UID processes.
    - In SeedRelay V2, cooperating JS writers (tick.js, worker/main.js) do not implement a
      verifiable shared lock protocol bound to dir_fd; a caller-supplied boolean or arbitrary
      file descriptor cannot prove writer exclusivity.
    - Therefore, queue/logs generation purge is systematically suspended (no-op, never unlinks)
      and always returns (0, True) with a diagnostic.
    """
    del max_files, logs_days, now_epoch, refused_bases, max_ops, max_scan

    def _diag(msg: str) -> None:
        if diagnostics is not None:
            diagnostics.append(f"queue/logs:{msg}")

    if not allow_unlink:
        _diag("PURGE_REFUSED_PRESERVATION_WINDOW")
        return 0, True

    if not all_writers_locked or lock_fd is None or lock_fd < 0:
        _diag("PURGE_REFUSED_NO_PROVEN_EXCLUSIVITY")
        return 0, True

    try:
        dir_st = os.fstat(dir_fd)
    except OSError:
        _diag("PURGE_REFUSED_UNCONTROLLED_DIR")
        return 0, True
    if (
        not stat.S_ISDIR(dir_st.st_mode)
        or not _is_owned_by_current(dir_st)
        or (stat.S_IMODE(dir_st.st_mode) & 0o077) != 0
    ):
        _diag("PURGE_REFUSED_UNCONTROLLED_DIR")
        return 0, True

    try:
        lock_st = os.fstat(lock_fd)
    except OSError:
        _diag("PURGE_REFUSED_NO_PROVEN_EXCLUSIVITY")
        return 0, True
    if not stat.S_ISREG(lock_st.st_mode) or not _is_owned_by_current(lock_st):
        _diag("PURGE_REFUSED_NO_PROVEN_EXCLUSIVITY")
        return 0, True

    _diag("PURGE_REFUSED_NO_PROVEN_EXCLUSIVITY")
    return 0, True


def validate_receipts(raw) -> bool:
    """Strictly validate receipts.json schema to fail closed on corrupt or unexpected payloads."""
    if not isinstance(raw, dict):
        return False
    if set(raw.keys()) != {"schema", "cleaner_purged_before", "cleaner_dates", "critical_names"}:
        return False
    if type(raw["schema"]) is not int or raw["schema"] != 1:
        return False
    pb = raw["cleaner_purged_before"]
    if pb is not None and (
        not isinstance(pb, str) or RECEIPT_DAY_RE.fullmatch(pb) is None or _parse_day(pb) is None
    ):
        return False
    cdates = raw["cleaner_dates"]
    if not isinstance(cdates, list) or not all(
        isinstance(d, str) and RECEIPT_DAY_RE.fullmatch(d) is not None and _parse_day(d) is not None
        for d in cdates
    ):
        return False
    cnames = raw["critical_names"]
    if not isinstance(cnames, list) or not all(
        isinstance(n, str) and RECEIPT_CRIT_RE.fullmatch(n) is not None for n in cnames
    ):
        return False
    return True


def _record_sent_receipts_at(notif_fd: int, purged_names: list[str]) -> None:
    """Persist all purged sent notification keys before unlinking so dedup survives crashes."""
    if not purged_names:
        return
    existing = {
        "schema": 1,
        "cleaner_purged_before": None,
        "cleaner_dates": [],
        "critical_names": [],
    }
    try:
        os.stat("receipts.json", dir_fd=notif_fd, follow_symlinks=False)
    except FileNotFoundError:
        pass
    else:
        try:
            raw = read_json_at(notif_fd, "receipts.json")
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            raise ValueError("INVALID_RECEIPTS") from exc
        if not validate_receipts(raw):
            raise ValueError("INVALID_RECEIPTS")
        existing = raw

    cleaner_dates = set(existing.get("cleaner_dates", []))
    critical_names = set(existing.get("critical_names", []))
    for name in purged_names:
        if name.startswith("cleaner-") and name.endswith(".json"):
            cleaner_dates.add(name[len("cleaner-") : -len(".json")])
        elif name.startswith("critical-"):
            critical_names.add(name)

    sorted_dates = sorted(cleaner_dates)
    purged_before = existing.get("cleaner_purged_before")
    if len(sorted_dates) > 400:
        cutoff_idx = len(sorted_dates) - 400
        candidate = sorted_dates[cutoff_idx - 1]
        if not purged_before or candidate > purged_before:
            purged_before = candidate
        sorted_dates = sorted_dates[cutoff_idx:]

    payload = {
        "schema": 1,
        "cleaner_purged_before": purged_before,
        "cleaner_dates": sorted_dates,
        "critical_names": sorted(critical_names),
    }
    durable_json_at(notif_fd, "receipts.json", payload)


class _DirScanSession:
    """Bounded directory scanner that resumes an open scandir stream without unbounded skips."""

    def __init__(self, key: str, dir_fd: int, old_offset: int, max_scan: int, stats: dict):
        self.key = key
        self.max_scan = max(0, max_scan)
        self.stats = stats
        self.exhausted = False
        self.processed = 0
        self.read_count = 0
        st = os.fstat(dir_fd)
        self.cache_key = (key, st.st_dev, st.st_ino)
        cached = _SCAN_ITERS.get(self.cache_key)
        if old_offset == 0 and cached is not None:
            cached[0].close()
            _SCAN_ITERS.pop(self.cache_key, None)
            cached = None
        if cached is None:
            if len(_SCAN_ITERS) >= 32:
                for old_k, (old_it, _) in list(_SCAN_ITERS.items()):
                    old_it.close()
                    _SCAN_ITERS.pop(old_k, None)
            os.lseek(dir_fd, 0, os.SEEK_SET)
            it = os.scandir(dir_fd)
            remaining_skip = max(0, old_offset)
            _SCAN_ITERS[self.cache_key] = [it, remaining_skip]
        else:
            it = cached[0]
            remaining_skip = cached[1]

        while remaining_skip > 0 and self.read_count < self.max_scan:
            entry = next(it, None)
            if entry is None:
                it.close()
                _SCAN_ITERS.pop(self.cache_key, None)
                self.exhausted = True
                self.it = None
                return
            self.stats["entries_scanned"] += 1
            self.read_count += 1
            remaining_skip -= 1

        if self.cache_key in _SCAN_ITERS:
            _SCAN_ITERS[self.cache_key][1] = remaining_skip
        self.it = it

    def next_name(self) -> str | None:
        if self.it is None or self.read_count >= self.max_scan:
            return None
        if self.cache_key in _SCAN_ITERS and _SCAN_ITERS[self.cache_key][1] > 0:
            return None
        entry = next(self.it, None)
        if entry is None:
            self.it.close()
            _SCAN_ITERS.pop(self.cache_key, None)
            self.it = None
            self.exhausted = True
            return None
        self.stats["entries_scanned"] += 1
        self.read_count += 1
        self.processed += 1
        return entry.name


def _load_or_init_baseline(state_fd: int, now_ts: float, today_local: date) -> tuple[dict, bool]:
    """Load baseline marker or create it on first deploy. Returns (baseline, newly_initialized)."""
    try:
        os.stat(BASELINE_FILE, dir_fd=state_fd, follow_symlinks=False)
        raw = read_json_at(state_fd, BASELINE_FILE)
        if isinstance(raw, dict) and isinstance(raw.get("baseline_day"), str):
            raw.setdefault("cursors", {})
            raw.setdefault("scan_turn", 0)
            return raw, False
    except FileNotFoundError:
        pass
    baseline = {
        "schema": 1,
        "initialized_at": now_ts,
        "baseline_day": today_local.isoformat(),
        "cursors": {},
        "scan_turn": 0,
    }
    durable_json_at(state_fd, BASELINE_FILE, baseline)
    return baseline, True


def ensure_baseline(c, *, now_epoch: float | None = None) -> bool:
    """Ensure the first-deploy retention baseline marker exists. Returns True if newly created."""
    state = Path(c["state"])
    now_ts = time.time() if now_epoch is None else now_epoch
    tz = ZoneInfo(c["timezone"])
    today_local = datetime.fromtimestamp(now_ts, tz).date()
    state_fd = _open_safe_root(state)
    if state_fd is None:
        return False
    try:
        _, created = _load_or_init_baseline(state_fd, now_ts, today_local)
        return created
    finally:
        os.close(state_fd)


def run_retention(
    c,
    *,
    now_epoch: float | None = None,
    max_ops: int = 200,
    max_scan: int = DEFAULT_MAX_SCAN,
    respect_baseline: bool = True,
) -> dict:
    """Prune expired logs, reports, and sent notifications under strict allowlists.

    All directory and file operations are anchored to open file descriptors from state.
    Never deletes user media, state/guards/jobs/events/transactions/torrents/backups/
    locks/disarm latches, or pending/processing/failed notifications.
    """
    state = Path(c["state"])
    ret = {**DEFAULT_RETENTION, **c.get("retention", {})}
    now_ts = time.time() if now_epoch is None else now_epoch
    tz = ZoneInfo(c["timezone"])
    today_local = datetime.fromtimestamp(now_ts, tz).date()

    stats = {
        "logs_pruned": 0,
        "jsonl_rotated": 0,
        "reports_pruned": 0,
        "sent_pruned": 0,
        "skipped_unsafe": 0,
        "entries_scanned": 0,
        "initialized": False,
        "rotation_diagnostics": [],
    }

    state_fd = _open_safe_root(state)
    if state_fd is None:
        stats["skipped_unsafe"] += 1
        return stats

    try:
        baseline = None
        cursors: dict[str, int] = {}
        if respect_baseline:
            baseline, newly_initialized = _load_or_init_baseline(state_fd, now_ts, today_local)
            cursors = dict(baseline.get("cursors", {}))
            if newly_initialized:
                stats["initialized"] = True
                return stats
        else:
            try:
                os.stat(BASELINE_FILE, dir_fd=state_fd, follow_symlinks=False)
                raw = read_json_at(state_fd, BASELINE_FILE)
                if isinstance(raw, dict):
                    baseline = raw
                    cursors = dict(raw.get("cursors", {}))
            except (FileNotFoundError, ValueError):
                pass

        baseline_day = _parse_day(baseline["baseline_day"]) if baseline else None
        initialized_at = float(baseline["initialized_at"]) if baseline else 0.0

        def _window_elapsed(days: int, *, check_mtime: bool = False) -> bool:
            if not respect_baseline:
                return True
            if baseline_day is None:
                return False
            if (today_local - baseline_day).days <= days:
                return False
            if check_mtime and (now_ts - initialized_at) <= days * 86400:
                return False
            return True

        ops = 0
        cursors_changed = False
        scan_turn = max(0, int(baseline.get("scan_turn", 0))) if baseline else 0
        scan_turn_changed = False

        def _update_cursor(
            key: str, old_offset: int, processed: int, deleted: int, exhausted: bool
        ) -> None:
            nonlocal cursors_changed
            new_offset = 0 if exhausted else max(0, old_offset + processed - deleted)
            if new_offset != old_offset:
                if new_offset == 0:
                    cursors.pop(key, None)
                else:
                    cursors[key] = new_offset
                cursors_changed = True

        def _has_cached_iter(key: str, dir_fd: int) -> bool:
            st = os.fstat(dir_fd)
            return (key, st.st_dev, st.st_ino) in _SCAN_ITERS

        def _run_pim_logs(app: str, log_fd: int, pass_budget: int) -> bool:
            nonlocal ops
            key = f"pim/{app}/logs"
            old_offset = int(cursors.get(key, 0))
            scanner = _DirScanSession(key, log_fd, old_offset, pass_budget, stats)
            deleted = 0
            while ops < max_ops:
                name = scanner.next_name()
                if name is None:
                    break
                m = ACTIVE_LOG_RE.fullmatch(name)
                if not m:
                    continue
                st = _safe_regular_file_at(log_fd, name)
                if st is None:
                    stats["skipped_unsafe"] += 1
                    continue
                file_day = _parse_day(m.group(1))
                if file_day is None:
                    continue
                if (today_local - file_day).days > ret["logs_days"] and _window_elapsed(
                    ret["logs_days"]
                ):
                    os.unlink(name, dir_fd=log_fd)
                    stats["logs_pruned"] += 1
                    ops += 1
                    deleted += 1
            _update_cursor(key, old_offset, scanner.processed, deleted, scanner.exhausted)
            return scanner.exhausted

        def _run_queue_logs(qlog_fd: int, pass_budget: int) -> bool:
            nonlocal ops
            qlog_start_scanned = stats["entries_scanned"]

            def _qlog_remaining() -> int:
                return max(0, pass_budget - (stats["entries_scanned"] - qlog_start_scanned))

            allow_jsonl_unlink = _window_elapsed(ret["logs_days"], check_mtime=True)
            refused_bases: set[str] = set()
            bases = (
                ("worker.jsonl", "late-crossseed.jsonl")
                if scan_turn % 2 == 0
                else ("late-crossseed.jsonl", "worker.jsonl")
            )
            for base in bases:
                if ops >= max_ops:
                    break
                rot, refused = _rotate_jsonl_at_status(
                    qlog_fd,
                    base,
                    ret["jsonl_max_bytes"],
                    ret["jsonl_max_files"],
                    allow_unlink=allow_jsonl_unlink,
                    max_scan=_qlog_remaining(),
                    diagnostics=stats["rotation_diagnostics"],
                    stats=stats,
                )
                if refused:
                    refused_bases.add(base)
                stats["jsonl_rotated"] += rot
                ops += rot
            if ops < max_ops and allow_jsonl_unlink and _qlog_remaining() > 0:
                key = "queue/logs"
                old_offset = int(cursors.get(key, 0))
                scanner = _DirScanSession(key, qlog_fd, old_offset, _qlog_remaining(), stats)
                reported_purge_refusal = False
                while ops < max_ops:
                    name = scanner.next_name()
                    if name is None:
                        break
                    parsed = _parse_worker_generation(name, ret["jsonl_max_files"])
                    if parsed is None:
                        continue
                    base_name, _idx = parsed
                    if base_name in refused_bases:
                        continue
                    st = _safe_regular_file_at(qlog_fd, name)
                    if st is None:
                        stats["skipped_unsafe"] += 1
                        continue
                    age_days = (now_ts - st.st_mtime) / 86400.0
                    if age_days > ret["logs_days"]:
                        # Cooperating JS writers (tick.js / worker/main.js) do not hold a
                        # cooperative flock on queue/logs; without proven exclusivity, stat+unlink
                        # is not atomic against same-UID writers, so purge is suspended for safety.
                        if not reported_purge_refusal:
                            stats["rotation_diagnostics"].append(
                                "queue/logs:PURGE_REFUSED_NO_PROVEN_EXCLUSIVITY"
                            )
                            reported_purge_refusal = True
                _update_cursor(key, old_offset, scanner.processed, 0, scanner.exhausted)
            return True

        def _run_cleaner_reports(reports_fd: int, pass_budget: int) -> bool:
            nonlocal ops
            key = "cleaner/reports"
            old_offset = int(cursors.get(key, 0))
            scanner = _DirScanSession(key, reports_fd, old_offset, pass_budget, stats)
            deleted = 0
            while ops < max_ops:
                name = scanner.next_name()
                if name is None:
                    break
                m = CLEANER_REPORT_RE.fullmatch(name)
                if not m:
                    continue
                st = _safe_regular_file_at(reports_fd, name)
                if st is None:
                    stats["skipped_unsafe"] += 1
                    continue
                file_day = _parse_day(m.group(1))
                if file_day is None:
                    continue
                if (today_local - file_day).days > ret["cleaner_reports_days"] and _window_elapsed(
                    ret["cleaner_reports_days"]
                ):
                    os.unlink(name, dir_fd=reports_fd)
                    stats["reports_pruned"] += 1
                    ops += 1
                    deleted += 1
            _update_cursor(key, old_offset, scanner.processed, deleted, scanner.exhausted)
            return scanner.exhausted

        def _run_sent_notifications(notif_fd: int, sent_fd: int, pass_budget: int) -> bool:
            nonlocal ops
            disarmed = False
            pending_critical = False
            for latch in ("DISARMED.json", "CRITICAL_ALERT_PENDING.json"):
                try:
                    os.stat(latch, dir_fd=state_fd, follow_symlinks=False)
                    if latch == "DISARMED.json":
                        disarmed = True
                    else:
                        pending_critical = True
                except FileNotFoundError:
                    pass
                except OSError:
                    if latch == "DISARMED.json":
                        disarmed = True
                    else:
                        pending_critical = True

            key = "notifications/sent"
            old_offset = int(cursors.get(key, 0))
            scanner = _DirScanSession(key, sent_fd, old_offset, pass_budget, stats)
            candidates: list[str] = []
            while ops < max_ops:
                name = scanner.next_name()
                if name is None:
                    break
                m = SENT_NOTICE_RE.fullmatch(name)
                if not m:
                    continue
                st = _safe_regular_file_at(sent_fd, name)
                if st is None:
                    stats["skipped_unsafe"] += 1
                    continue
                day_str, crit_id = m.group(1), m.group(2)
                if day_str is not None:
                    file_day = _parse_day(day_str)
                    if (
                        file_day
                        and (today_local - file_day).days > ret["sent_notifications_days"]
                        and _window_elapsed(ret["sent_notifications_days"])
                    ):
                        candidates.append(name)
                        ops += 1
                elif crit_id is not None:
                    if disarmed or pending_critical:
                        continue
                    if (now_ts - st.st_mtime) > ret[
                        "sent_notifications_days"
                    ] * 86400 and _window_elapsed(ret["sent_notifications_days"], check_mtime=True):
                        candidates.append(name)
                        ops += 1
            deleted = 0
            if candidates:
                try:
                    _record_sent_receipts_at(notif_fd, candidates)
                except ValueError:
                    stats["skipped_unsafe"] += 1
                    candidates = []
                for cname in candidates:
                    try:
                        os.unlink(cname, dir_fd=sent_fd)
                        stats["sent_pruned"] += 1
                        deleted += 1
                    except FileNotFoundError:
                        pass
            _update_cursor(key, old_offset, scanner.processed, deleted, scanner.exhausted)
            return scanner.exhausted

        # Open active retention categories and rotate starting turn for fair, starvation-free scans.
        opened_fds: list[int] = []
        passes: list[tuple[str, int, object]] = []
        try:
            for app in ("radarr", "sonarr"):
                log_fd = _open_safe_subpath(state_fd, ("pim", app, "logs"))
                if log_fd is not None:
                    opened_fds.append(log_fd)
                    passes.append(
                        (
                            f"pim/{app}/logs",
                            log_fd,
                            lambda b, fd=log_fd, a=app: _run_pim_logs(a, fd, b),
                        )
                    )
            reports_fd = _open_safe_subpath(state_fd, ("cleaner", "reports"))
            if reports_fd is not None:
                opened_fds.append(reports_fd)
                passes.append(
                    (
                        "cleaner/reports",
                        reports_fd,
                        lambda b, fd=reports_fd: _run_cleaner_reports(fd, b),
                    )
                )
            notif_fd = _open_safe_subpath(state_fd, ("notifications",))
            if notif_fd is not None:
                opened_fds.append(notif_fd)
                sent_fd = _open_safe_dir_at(notif_fd, "sent")
                if sent_fd is not None:
                    opened_fds.append(sent_fd)
                    passes.append(
                        (
                            "notifications/sent",
                            sent_fd,
                            lambda b, nfd=notif_fd, sfd=sent_fd: _run_sent_notifications(
                                nfd, sfd, b
                            ),
                        )
                    )
            qlog_fd = _open_safe_subpath(state_fd, ("queue", "logs"))
            if qlog_fd is not None:
                opened_fds.append(qlog_fd)
                passes.append(("queue/logs", qlog_fd, lambda b, fd=qlog_fd: _run_queue_logs(fd, b)))

            num_passes = len(passes)
            if num_passes > 0:
                start = scan_turn % num_passes
                ordered_passes = passes[start:] + passes[:start]
                budget_constrained = False
                ops_constrained = False
                restart_boost_used = False
                first_scanned_idx: int | None = None
                unexhausted_dir_passes: list[tuple[str, int, object]] = []
                for idx, (key, pass_fd, runner) in enumerate(ordered_passes):
                    if ops >= max_ops:
                        ops_constrained = True
                        continue
                    remaining_budget = max(0, max_scan - stats["entries_scanned"])
                    rem_passes = num_passes - idx
                    pass_budget = (
                        (remaining_budget + rem_passes - 1) // rem_passes
                        if remaining_budget > 0
                        else 0
                    )
                    # On restart (no cached scandir iterator), let one pass skip past
                    # its persisted cursor if total remaining_budget allows forward progress.
                    if not restart_boost_used and pass_budget > 0 and key != "queue/logs":
                        old_offset = int(cursors.get(key, 0))
                        if old_offset >= pass_budget and not _has_cached_iter(key, pass_fd):
                            if remaining_budget > old_offset:
                                reserve = max(0, rem_passes - 1)
                                target = min(remaining_budget, old_offset + pass_budget)
                                if remaining_budget - reserve > old_offset:
                                    target = min(
                                        remaining_budget - reserve, old_offset + pass_budget
                                    )
                                pass_budget = max(pass_budget, target)
                                restart_boost_used = True
                    before_scanned = stats["entries_scanned"]
                    exhausted = runner(pass_budget)
                    delta_scanned = stats["entries_scanned"] - before_scanned
                    if delta_scanned > 0 and first_scanned_idx is None:
                        first_scanned_idx = idx
                    if pass_budget == 0 or delta_scanned >= pass_budget:
                        budget_constrained = True
                    if ops >= max_ops and not exhausted:
                        ops_constrained = True
                    if not exhausted and key != "queue/logs":
                        unexhausted_dir_passes.append((key, pass_fd, runner))
                # Redistribute any unused scan budget (e.g. from empty directories) to
                # unexhausted resumable directory scanners.
                if unexhausted_dir_passes and ops < max_ops:
                    rem_count = len(unexhausted_dir_passes)
                    for r_idx, (_key, _pass_fd, runner) in enumerate(unexhausted_dir_passes):
                        if ops >= max_ops:
                            ops_constrained = True
                            break
                        remaining_budget = max(0, max_scan - stats["entries_scanned"])
                        if remaining_budget <= 0:
                            break
                        rem_left = rem_count - r_idx
                        extra_budget = (remaining_budget + rem_left - 1) // rem_left
                        runner(extra_budget)
                if (
                    max_scan > 0 and (budget_constrained or stats["entries_scanned"] >= max_scan)
                ) or ops_constrained:
                    step = (first_scanned_idx + 1) if first_scanned_idx is not None else 1
                    scan_turn = (scan_turn + step) % 1_000_000_000
                    scan_turn_changed = True
        finally:
            for fd in opened_fds:
                try:
                    os.close(fd)
                except OSError:
                    pass

        if cursors_changed or scan_turn_changed:
            if baseline is None:
                baseline = {
                    "schema": 1,
                    "initialized_at": now_ts,
                    "baseline_day": today_local.isoformat(),
                    "cursors": cursors,
                    "scan_turn": scan_turn,
                }
            else:
                baseline["cursors"] = cursors
                baseline["scan_turn"] = scan_turn
            durable_json_at(state_fd, BASELINE_FILE, baseline)

        return stats
    finally:
        os.close(state_fd)
