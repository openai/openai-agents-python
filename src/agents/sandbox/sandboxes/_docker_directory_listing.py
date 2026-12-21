from collections.abc import Iterator
from dataclasses import replace

from ..files import FileEntry
from ..util.parse_utils import parse_ls_la

# Keep the actual path separate from ls's human-readable filename field.
LIST_DIRECTORY_SCRIPT = r"""
set -eu
LC_ALL=C
TIME_STYLE=locale
export LC_ALL TIME_STYLE

# Keep control characters in displayed names and link targets off separate
# lines. Never use the displayed name to determine a path.
flags=-ldQ
if ! ls "$flags" -- / >/dev/null 2>&1; then
    flags=-ldq
    if ! ls "$flags" -- / >/dev/null 2>&1; then
        flags=-ld
    fi
fi

# A batch is the count, that many exact paths and one metadata block.
# NUL separates the fields. Use the same operands for paths and metadata.
emit_batch() {
    printf '%s\000' "$#"
    for name do
        printf '%s/%s\000' "$directory" "$name"
    done
    ls "$flags" -- "$@"
    printf '\000'
}

# Keep each C-sorted glob separate and pass only basenames to ls. Batches
# bound argument size even for deeply nested directories.
emit_group() {
    if [ "$#" -eq 1 ] && [ ! -e "$1" ] && [ ! -L "$1" ]; then
        return
    fi
    # The loop iterates over the original arguments as we rebuild "$@".
    count=0
    for entry do
        if [ "$count" -eq 0 ]; then
            set --
        fi
        set -- "$@" "$entry"
        count=$((count + 1))
        if [ "$count" -eq 128 ]; then
            emit_batch "$@"
            count=0
        fi
    done
    if [ "$count" -gt 0 ]; then
        emit_batch "$@"
    fi
}

if [ -d "$1" ] && [ ! -L "$1" ]; then
    directory=${1%/}
    cd -P "$1"
    # Detect unreadable directories before expanding the three disjoint globs.
    ls -la -- . > /dev/null
    emit_group .[!.]*
    emit_group ..?*
    emit_group *
else
    printf '1\000%s\000' "$1"
    ls "$flags" -- "$1"
    printf '\000'
fi
"""


def _listing_records(output: bytes) -> Iterator[tuple[bytes, bytes]]:
    fields = output.split(b"\0")
    if fields.pop() != b"":
        raise ValueError("Incomplete directory listing")
    index = 0
    while index < len(fields):
        raw_count = fields[index]
        if not raw_count.isdigit() or len(raw_count) > 3 or not 1 <= int(raw_count) <= 128:
            raise ValueError("Invalid directory listing batch size")
        index += 1
        end = index + int(raw_count)
        if end >= len(fields) or not fields[end].endswith(b"\n"):
            raise ValueError("Incomplete directory listing batch")
        # ls sorts by the original bytes in the C locale. Quoted or replaced
        # display characters can make two different names look identical.
        paths = sorted(fields[index:end])
        rows = fields[end][:-1].split(b"\n")
        if len(paths) != len(rows):
            raise ValueError("Directory listing metadata does not match the batch")
        yield from zip(paths, rows, strict=True)
        index = end + 1


def parse_directory_listing(output: bytes, *, base: str) -> list[FileEntry]:
    base_bytes = base.encode("utf-8", errors="surrogateescape")
    prefix = base_bytes.rstrip(b"/") + b"/"
    entries: list[tuple[bytes, FileEntry]] = []
    seen: set[bytes] = set()
    for path, metadata in _listing_records(output):
        # A record must name the requested file or exactly one directory child.
        name = path.removeprefix(prefix)
        if path != base_bytes and (
            not path.startswith(prefix) or name in {b"", b".", b".."} or b"/" in name
        ):
            raise ValueError("Directory listing path is not a direct child of the requested path")
        if path in seen:
            raise ValueError("Duplicate directory listing path")
        seen.add(path)
        # Reuse GNU/BSD metadata parsing with a synthetic, safe filename.
        header = metadata.decode("utf-8", errors="surrogateescape").split(maxsplit=9)
        column_count = 8
        if header and header[0][:1] in {"c", "b"} and len(header) > 4:
            if header[4].endswith(","):
                column_count = 9
        if len(header) <= column_count or not path:
            raise ValueError("Invalid directory listing metadata")
        parsed = parse_ls_la(" ".join(header[:column_count]) + " entry", base="/")
        if len(parsed) != 1:
            raise ValueError("Invalid directory listing metadata")
        entries.append(
            (path, replace(parsed[0], path=path.decode("utf-8", errors="surrogateescape")))
        )
    if base_bytes in seen and (len(entries) != 1 or entries[0][1].is_dir()):
        raise ValueError(
            "Directory listing contains the requested directory instead of its children"
        )
    # Shell glob groups are separate; restore ls's C-locale filename ordering.
    return [entry for _, entry in sorted(entries, key=lambda item: item[0])]
