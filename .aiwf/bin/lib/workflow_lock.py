"""Cooperative locking and interrupted-write detection for local AIWF storage."""

from __future__ import annotations

import contextvars
import errno
import json
import os
import re
import stat
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path

from safe_paths import SafePathError, linux_mount_id

try:
    import fcntl
except ImportError:
    fcntl = None


MARKER = ".aiwf-mutation-pending"
LOCK_TIMEOUT = 5.0


class WorkflowLockError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message
        self.operation_status = {
            "AIWF-LOCK-BUSY": "timeout", "AIWF-LOCK-UNSUPPORTED": "unsupported",
            "AIWF-RECOVERY-REQUIRED": "blocked", "AIWF-MUTATION-INCOMPLETE": "failed",
        }[code]
        self.requires_reconciliation = code in {"AIWF-RECOVERY-REQUIRED", "AIWF-MUTATION-INCOMPLETE"}
        self.mutation_state = "unknown" if code == "AIWF-MUTATION-INCOMPLETE" else "not_applied"


def unsupported(reason: str = "lock_unavailable") -> WorkflowLockError:
    messages = {
        "unsupported_filesystem": "The filesystem or platform has no qualified local lock backend.",
        "unqualified_mount": "Cannot qualify the effective repository mount.",
        "ambiguous_storage_owner": "Cannot establish one initialized owner for the configured workflow storage.",
        "nested_storage_mount": "Workflow storage crosses a separate mount.",
        "unsafe_storage_path": "Workflow storage must use repository-local paths and unshared regular files.",
        "lock_unavailable": "Cannot establish a supported single-owner local storage lock.",
    }
    return WorkflowLockError("AIWF-LOCK-UNSUPPORTED", f"{reason}: {messages[reason]}")


def mutation_root_writable(root: Path) -> bool:
    """Check effective directory permissions without creating a probe file."""
    try:
        return os.access(root, os.W_OK | os.X_OK, effective_ids=True)
    except NotImplementedError:
        return (os.getuid() == os.geteuid() and os.getgid() == os.getegid()
                and os.access(root, os.W_OK | os.X_OK))


def marker_permission_error() -> WorkflowLockError:
    return WorkflowLockError("AIWF-LOCK-UNSUPPORTED",
                             "marker_permission_denied: The Runtime process needs write and search access to the worktree root "
                             "to manage its recovery marker. Use read-only mode for this account.")


def incomplete() -> WorkflowLockError:
    return WorkflowLockError("AIWF-MUTATION-INCOMPLETE", "Write outcome requires reconciliation. Preserve the marker and inspect both event logs, task metadata, manifest and index before further mutation.")


def recovery_required() -> WorkflowLockError:
    return WorkflowLockError("AIWF-RECOVERY-REQUIRED", "A prior writer left an incomplete-operation marker. Inspect preserved task, index and event evidence before resuming.")


@dataclass
class _Lease:
    root: Path
    fd: int
    writer: bool
    operation: str
    target: str | None
    pid: int
    mountpoints: frozenset[Path]
    subdirectory_mount: bool
    started: bool = False
    uncertain: bool = False


_lease = contextvars.ContextVar("_workflow_lease", default=None)


def participating() -> bool:
    return _lease.get() is not None


def on_subdirectory_mount() -> bool:
    lease = _lease.get()
    return bool(lease and lease.subdirectory_mount)


def mutation_started() -> bool:
    lease = _lease.get()
    return bool(lease and lease.started)


def require_reconciliation() -> None:
    lease = _lease.get()
    if lease is not None:
        lease.uncertain = True


def set_allocated_target(root: Path, task: Path) -> None:
    lease = _lease.get()
    if lease is not None and not lease.started and lease.operation == "new-task":
        lease.target = task.relative_to(root).as_posix()


def mark_mutation_started(path: Path | None = None) -> None:
    """Install the intent before the first governed write. Internal direct calls have no CLI lease."""
    lease = _lease.get()
    if lease is None:
        return
    if not lease.writer:
        raise unsupported()
    if path is not None:
        verify_path(lease.root, path)
    if lease.started:
        return
    payload = {"version": 1, "operation": lease.operation, "target": lease.target}
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW
    try:
        fd = os.open(MARKER, flags, 0o600, dir_fd=lease.fd)
        lease.started = True
        with os.fdopen(fd, "w", encoding="utf-8") as marker:
            json.dump(payload, marker)
            marker.write("\n")
            marker.flush()
            os.fsync(marker.fileno())
        os.fsync(lease.fd)
    except OSError as exc:
        if lease.started:
            raise incomplete() from exc
        if exc.errno in {errno.EACCES, errno.EPERM, errno.EROFS}:
            raise marker_permission_error() from exc
        raise unsupported() from exc


@dataclass(frozen=True)
class _Mount:
    parent: str
    point: Path
    fsroot: str
    kind: str
    device: str


def _decode_mount_path(value: str) -> str:
    return value.replace(r"\040", " ").replace(r"\011", "\t").replace(r"\012", "\n").replace(r"\134", "\\")


def _linux_mounts() -> dict[str, _Mount]:
    mounts = {}
    try:
        # procfs separates fields with ASCII spaces and records with LF.
        # Preserve literal carriage returns, non-UTF-8 bytes and Unicode spaces
        # exactly as the operating system represents them in filesystem paths.
        data = os.fsdecode(Path("/proc/self/mountinfo").read_bytes())
        for line in data.removesuffix("\n").split("\n"):
            pre, post = line.split(" - ", 1)
            # A filesystem may emit spaces in its own superblock options
            # (e.g. a 9p aname). Only type and source are separate tokens.
            fields, filesystem = pre.split(" "), post.split(" ", 2)
            if (len(fields) < 6 or len(filesystem) != 3
                    or "" in fields or "" in filesystem or filesystem[2].startswith(" ")
                    or not fields[0].isdigit() or not fields[1].isdigit() or fields[0] in mounts
                    or not re.fullmatch(r"[0-9]+:[0-9]+", fields[2])
                    or not fields[4].startswith("/")):
                raise ValueError("invalid mountinfo record")
            mounts[fields[0]] = _Mount(fields[1], Path(_decode_mount_path(fields[4])),
                                       _decode_mount_path(fields[3]), filesystem[0], fields[2])
    except (OSError, ValueError) as exc:
        raise unsupported("unqualified_mount") from exc
    return mounts


def _effective_mount(fd: int, root: Path, mounts: dict[str, _Mount]) -> str:
    # The kernel identifies the visible mount of this exact directory handle,
    # even when several mounts are stacked at the same pathname.
    try:
        mount_id = linux_mount_id(fd)
    except SafePathError as exc:
        raise unsupported("unqualified_mount") from exc
    if mount_id not in mounts or not root.is_relative_to(mounts[mount_id].point):
        raise unsupported("unqualified_mount")
    return mount_id


def _mountpoints_below(root: Path, owner_id: str, mounts: dict[str, _Mount]) -> frozenset[Path]:
    points = set()
    for mount_id, mount in mounts.items():
        if mount.point == root or not mount.point.is_relative_to(root):
            continue
        current = mount_id
        seen = set()
        while current != owner_id:
            ancestor = mounts.get(current)
            if ancestor is None or current in seen:
                raise unsupported("unqualified_mount")
            if root.is_relative_to(ancestor.point):
                # Under a different, covered mount at/above the repo.
                break
            seen.add(current)
            current = ancestor.parent
        else:
            points.add(mount.point)
    return frozenset(points)


def _maintenance_mount_entry(path: Path, mounts: dict[str, _Mount]) -> tuple[str, Path]:
    # procfs renders the spelling of this exact dentry, including on casefolded
    # directories. O_PATH can inspect a file that rename is allowed to move
    # even when opening that file for reading would fail.
    fd = os.open(path, getattr(os, "O_PATH", os.O_RDONLY | os.O_NONBLOCK) | os.O_NOFOLLOW)
    try:
        try:
            kernel_path = Path(os.readlink(f"/proc/self/fd/{fd}"))
        except OSError as exc:
            raise SafePathError(f"cannot resolve the open Linux directory entry for {path}") from exc
        return _effective_mount(fd, kernel_path, mounts), kernel_path
    finally:
        os.close(fd)


@dataclass
class MaintenanceMounts:
    points: frozenset[Path]
    subdirectory_ext4: bool
    _mounts: dict[str, _Mount]
    _attachments: set[tuple[str, Path]]
    _ambiguous_devices: set[str]

    def is_attachment(self, path: Path) -> bool:
        """Is this existing directory entry covered here or through another bind?"""
        try:
            identifier, entry = _maintenance_mount_entry(path, self._mounts)
        except FileNotFoundError:
            return False
        except (OSError, WorkflowLockError) as exc:
            raise SafePathError(f"cannot determine the effective Linux mount of {path}") from exc
        owner = self._mounts[identifier]
        if entry == owner.point:
            return True
        if owner.device in self._ambiguous_devices or not owner.fsroot.startswith("/"):
            raise SafePathError(f"cannot identify mount attachments on the filesystem of {path}")
        filesystem_path = Path(owner.fsroot) / entry.relative_to(owner.point)
        return (owner.device, filesystem_path) in self._attachments


def maintenance_mounts(root: Path) -> MaintenanceMounts:
    """Inspect one Linux mount namespace without taking a daily workflow lock."""
    try:
        mounts = _linux_mounts()
        identifier, kernel_root = _maintenance_mount_entry(root, mounts)
        owner = mounts[identifier]
        effective_points = _mountpoints_below(kernel_root, identifier, mounts)
        points = frozenset(root / p.relative_to(kernel_root) for p in effective_points)
    except (OSError, WorkflowLockError) as exc:
        raise SafePathError(f"cannot determine the effective Linux mount of {root}") from exc
    attachments = set()
    ambiguous = set()
    for child_id, child in mounts.items():
        parent = mounts.get(child.parent)
        if parent is None or child.parent == child_id:
            # The process root can have a parent outside its mountinfo.
            continue
        if not parent.fsroot.startswith("/") or not child.point.is_relative_to(parent.point):
            ambiguous.add(parent.device)
            continue
        # The attached dentry belongs to the *parent's* filesystem. A bind
        # source at another pathname is harmless until a mount covers it.
        underlying = Path(parent.fsroot) / child.point.relative_to(parent.point)
        attachments.add((parent.device, underlying))
    return MaintenanceMounts(points, owner.kind == "ext4" and owner.fsroot != "/", mounts, attachments, ambiguous)


def _open_backend(root: Path, stack: ExitStack) -> tuple[int | None, frozenset[Path], bool]:
    if fcntl is None:
        return None, frozenset(), False
    if sys.platform == "darwin":
        # Darwin df -T filters the actual filesystem containing this path.
        result = subprocess.run(["/bin/df", "-T", "apfs,hfs", str(root)],
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                timeout=2, check=False)
        if result.returncode != 0:
            return None, frozenset(), False
    elif not sys.platform.startswith("linux"):
        return None, frozenset(), False
    fd = os.open(root, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    stack.callback(os.close, fd)
    if sys.platform.startswith("linux"):
        mounts = _linux_mounts()
        mount_id = _effective_mount(fd, root, mounts)
        mount = mounts[mount_id]
        if mount.kind not in {"ext2", "ext3", "ext4", "xfs", "btrfs", "tmpfs", "overlay"}:
            if mount.fsroot != "/":
                raise unsupported("unsupported_filesystem")
            return None, frozenset(), False
        # Pseudo-filesystems elsewhere in this namespace can report an opaque
        # FSROOT (for example a namespace handle). A qualified directory
        # filesystem, however, must report its repository mount's root path.
        if not mount.fsroot.startswith("/"):
            raise unsupported("unqualified_mount")
        if mount.fsroot != "/" and mount.kind != "ext4":
            raise unsupported("unqualified_mount")
        return fd, _mountpoints_below(root, mount_id, mounts), mount.fsroot != "/"
    return fd, frozenset(), False


def storage_permission_error(root: Path, path: Path) -> WorkflowLockError:
    location = repr(path.relative_to(root).as_posix()) if path.is_relative_to(root) else "an enclosing workflow directory"
    return WorkflowLockError("AIWF-LOCK-UNSUPPORTED",
                             f"storage_permission_denied: Cannot inspect {location}. Check directory search permissions.")


def path_exists(root: Path, path: Path) -> bool:
    """Probe a workflow path without treating permission denial as a missing entry."""
    try:
        path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    except PermissionError as exc:
        raise storage_permission_error(root, path) from exc
    except OSError as exc:
        raise unsupported("unsafe_storage_path") from exc
    return True


def _is_workflow_root(root: Path, path: Path) -> bool:
    return path_exists(root, path / ".aiwf/config.yaml") or path_exists(root, path / ".aiwf/bin/ai_workflow.py")


def verify_storage_component(attrs: os.stat_result, *, device: int, mounted: bool, expect_directory: bool,
                             is_owner: Callable[[], bool]) -> None:
    """Apply daily storage rules to an existing component in a current or projected layout."""
    if attrs.st_dev != device or mounted:
        raise unsupported("nested_storage_mount")
    if stat.S_ISLNK(attrs.st_mode):
        raise unsupported("unsafe_storage_path")
    if stat.S_ISDIR(attrs.st_mode):
        if is_owner():
            raise unsupported("ambiguous_storage_owner")
    elif expect_directory or not stat.S_ISREG(attrs.st_mode) or attrs.st_nlink != 1:
        raise unsupported("unsafe_storage_path")


def verify_path(root: Path, target: Path, *, mountpoints: frozenset[Path] | None = None,
                directory: bool = False) -> None:
    """Refuse paths that could share writable storage under a different lease."""
    if not target.is_relative_to(root) or ".." in target.parts:
        raise unsupported("unsafe_storage_path")
    device = root.stat().st_dev
    lease = _lease.get()
    if mountpoints is not None:
        mounted = mountpoints
    elif lease is not None and lease.root == root:
        mounted = lease.mountpoints
    elif sys.platform.startswith("linux"):
        mounted = {mount.point for mount in _linux_mounts().values()}
    else:
        mounted = frozenset()
    current = root
    for part in target.relative_to(root).parts:
        current /= part
        try:
            attrs = current.lstat()
        except FileNotFoundError:
            break
        except PermissionError as exc:
            raise storage_permission_error(root, current) from exc
        verify_storage_component(attrs, device=device, mounted=current in mounted,
                                 expect_directory=current != target or directory,
                                 is_owner=lambda: _is_workflow_root(root, current))


def _runtime_identity(root: Path, relative_script: Path, stack: ExitStack) -> tuple[os.stat_result, os.stat_result]:
    lease = _lease.get()
    if lease is not None and lease.pid == os.getpid() and lease.root == root:
        fd, points = lease.fd, lease.mountpoints
    else:
        # A second alias has its own visible mount tree. Inspect its directory
        # handle without taking another lock on the same repository inode.
        fd, points, _ = _open_backend(root, stack)
        if fd is None:
            raise unsupported("unsupported_filesystem")
    directory = os.fstat(fd)
    if not os.path.samestat(directory, root.stat()):
        raise unsupported("ambiguous_storage_owner")
    script = root / relative_script
    verify_path(root, script, mountpoints=points)
    if any(point.is_relative_to(script.parent) for point in points):
        raise unsupported("nested_storage_mount")
    entry = script.stat()
    if not stat.S_ISREG(entry.st_mode):
        raise unsupported("unsafe_storage_path")
    return directory, entry


def same_runtime_installation(root: Path, executing_script: Path) -> bool:
    relative_script = Path(".aiwf/bin/ai_workflow.py")
    script = executing_script.absolute()
    if script.parts[-len(relative_script.parts):] != relative_script.parts:
        return False
    source = script.parents[len(relative_script.parts) - 1].resolve(strict=True)
    with ExitStack() as stack:
        bound_dir, bound_script = _runtime_identity(root, relative_script, stack)
        if source == root:
            return True
        if not os.path.samestat(bound_dir, source.stat()):
            return False
        source_dir, source_script = _runtime_identity(source, relative_script, stack)
        return os.path.samestat(bound_dir, source_dir) and os.path.samestat(bound_script, source_script)


def _verify_subdirectory_mount_owner(root: Path, nested: frozenset[Path], read_layout) -> None:
    # Direct users of the internal lease (e.g. a lock holder in a process
    # test) use the same parser as the CLI and Guidance entry points.
    if read_layout is None:
        from ai_workflow import _query_layout as read_layout
    try:
        verify_path(root, root / ".aiwf/config.yaml")
        layout = read_layout(root, require_initialized=True)
    except SafePathError as exc:
        raise unsupported("unsafe_storage_path") from exc
    except (OSError, ValueError, SystemExit) as exc:
        raise unsupported("ambiguous_storage_owner") from exc
    records = root / layout.record_root
    if any(point.is_relative_to(records) for point in nested):
        raise unsupported("nested_storage_mount")


@contextmanager
def workflow_lock(root: Path, *, writer: bool, operation: str, target: str | None = None,
                  timeout: float = LOCK_TIMEOUT, allow_unlocked_observation: bool = False,
                  read_layout=None):
    root = root.resolve(strict=True)
    parent = _lease.get()
    if parent and parent.pid == os.getpid():
        if parent.root != root or (writer and not parent.writer):
            raise unsupported()
        yield
        return
    # --repo-root also accepts a legacy directory without an installation.
    # A subdirectory cannot independently own its enclosing project's data.
    if not _is_workflow_root(root, root) and any(_is_workflow_root(root, p) for p in root.parents):
        raise unsupported("ambiguous_storage_owner")
    with ExitStack() as stack:
        try:
            fd, mountpoints, subdirectory = _open_backend(root, stack)
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            raise unsupported() from exc
        if fd is None:
            if writer or not allow_unlocked_observation:
                raise unsupported("unsupported_filesystem")
            try:
                (root / MARKER).lstat()
            except FileNotFoundError:
                pass
            except OSError as exc:
                raise unsupported() from exc
            else:
                raise recovery_required()
            print("[WARN] AIWF-LOCK-UNSUPPORTED: Unconfirmed observation without a shared lock. "
                  "Readiness and mutation require qualified local storage.", file=sys.stderr)
            yield
            return
        mode = (fcntl.LOCK_EX if writer else fcntl.LOCK_SH) | fcntl.LOCK_NB
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, mode)
                break
            except OSError as exc:
                if exc.errno not in {errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK}:
                    raise unsupported() from exc
                if time.monotonic() >= deadline:
                    raise WorkflowLockError("AIWF-LOCK-BUSY", "Timed out before acquiring the workflow storage lock.") from exc
                time.sleep(0.025)
        try:
            os.stat(MARKER, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise recovery_required()
        lease = _Lease(root, fd, writer, operation, target, os.getpid(), mountpoints, subdirectory)
        token = _lease.set(lease)
        try:
            try:
                if subdirectory:
                    _verify_subdirectory_mount_owner(root, mountpoints, read_layout)
                yield
            except BaseException as exc:
                if lease.started:
                    raise incomplete() from exc
                raise
            if lease.started and not lease.uncertain:
                try:
                    os.unlink(MARKER, dir_fd=fd)
                    os.fsync(fd)
                except OSError as exc:
                    raise incomplete() from exc
        finally:
            _lease.reset(token)
