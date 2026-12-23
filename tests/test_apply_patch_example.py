from pathlib import Path

import pytest

from agents.editor import ApplyPatchOperation
from examples.tools.apply_patch import ApprovalTracker, WorkspaceEditor


def test_update_file_preserves_mixed_line_endings(tmp_path: Path) -> None:
    editor = WorkspaceEditor(tmp_path, ApprovalTracker(), auto_approve=True)
    target = tmp_path / "mixed.txt"
    target.write_bytes(b"header\r\ncontext\nold\r\n")

    editor.update_file(
        ApplyPatchOperation(
            type="update_file", path=target.name, diff="@@ header\n context\n-old\n+new"
        )
    )

    assert target.read_bytes() == b"header\r\ncontext\nnew\r\n"


def test_update_file_preserves_replacement_and_extra_line_endings(tmp_path: Path) -> None:
    editor = WorkspaceEditor(tmp_path, ApprovalTracker(), auto_approve=True)
    target = tmp_path / "mixed.txt"
    target.write_bytes(b"one\r\ntwo\nlast")

    editor.update_file(
        ApplyPatchOperation(
            type="update_file",
            path=target.name,
            diff="@@\n-one\n-two\n+first\n+second\n+extra\n last",
        )
    )

    assert target.read_bytes() == b"first\r\nsecond\nextra\r\nlast"


@pytest.mark.parametrize(
    ("diff", "expected"),
    [
        ("+hello\n+world\n+", b"hello\nworld\n"),
        ("+hello\r\n+world\r\n+", b"hello\r\nworld\r\n"),
    ],
)
def test_create_file_preserves_diff_line_endings(
    tmp_path: Path, diff: str, expected: bytes
) -> None:
    editor = WorkspaceEditor(tmp_path, ApprovalTracker(), auto_approve=True)
    target = tmp_path / "created.txt"

    editor.create_file(ApplyPatchOperation(type="create_file", path=target.name, diff=diff))

    assert target.read_bytes() == expected
