"""Exact endpoint attachments and the effective repository view are different queries."""

import os
from pathlib import Path

from test_ai_workflow import ai_workflow


def test_attachment_uses_parent_tree_and_decodes_both_mount_paths(tmp_path, monkeypatch):
    workflow_lock = ai_workflow.workflow_lock
    root = tmp_path / "project folder"
    docs = root / "docs"
    docs.mkdir(parents=True)
    for name in ("source", "stacked", "ordinary"):
        (docs / name).mkdir()

    def escaped(path):
        return str(path).replace(" ", r"\040")

    rows = [
        f"11 1 8:1 /work\\040tree {escaped(root)} rw - ext4 /dev/test rw",
        "12 1 8:1 /work\\040tree/docs /alias\\040docs rw - ext4 /dev/test rw",
        "13 12 0:10 / /alias\\040docs/source rw - tmpfs tmpfs rw",
        "14 1 8:1 /work\\040tree/docs/stacked /other rw - ext4 /dev/test rw",
        "15 14 0:11 / /other rw - tmpfs tmpfs rw",
        "16 1 8:1 /work\\040tree/docs/ordinary /elsewhere rw - ext4 /dev/test rw",
        "17 1 0:20 / /unrelated rw - tmpfs tmpfs rw",
    ]
    read_bytes = Path.read_bytes

    def read_table(path):
        if str(path) == "/proc/self/mountinfo":
            return ("\n".join(rows) + "\n").encode()
        return read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", read_table)
    monkeypatch.setattr(workflow_lock, "linux_mount_id", lambda fd: "11")
    inode_paths = {path.stat().st_ino: str(path) for path in (root, *docs.iterdir())}
    readlink = os.readlink

    def read_fd(path, *args, **kwargs):
        if str(path).startswith("/proc/self/fd/"):
            return inode_paths[os.fstat(int(Path(path).name)).st_ino]
        return readlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "readlink", read_fd)
    mounts = workflow_lock.maintenance_mounts(root)
    assert mounts.subdirectory_ext4
    assert mounts.points == frozenset()
    assert mounts.is_attachment(docs / "source")
    assert mounts.is_attachment(docs / "stacked")
    assert not mounts.is_attachment(docs / "ordinary")
