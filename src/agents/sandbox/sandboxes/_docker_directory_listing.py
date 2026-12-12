from dataclasses import replace

from ..files import FileEntry
from ..util.parse_utils import parse_ls_la

# Keep the actual path separate from ls's human-readable filename field.
LIST_DIRECTORY_SCRIPT = r"""
set -eu
LC_ALL=C
export LC_ALL
emit() {
    printf '%s\000' "$1"
    ls -ld -- "$1"
    printf '\000'
}
if [ -d "$1" ] && [ ! -L "$1" ]; then
    # Report unreadable directories rather than treating failed globbing as empty.
    ls -la -- "$1" > /dev/null
    directory=${1%/}
    for entry in "$directory"/.[!.]* "$directory"/..?* "$directory"/*; do
        if [ -e "$entry" ] || [ -L "$entry" ]; then
            emit "$entry"
        fi
    done
else
    emit "$1"
fi
"""


def parse_directory_listing(output: bytes, *, base: str) -> list[FileEntry]:
    if not output:
        return []
    fields = output.split(b"\0")
    if fields.pop() != b"" or len(fields) % 2:
        raise ValueError("Incomplete directory listing")

    base_bytes = base.encode("utf-8", errors="surrogateescape")
    prefix = base_bytes.rstrip(b"/") + b"/"
    entries: list[tuple[bytes, FileEntry]] = []
    seen: set[bytes] = set()
    for path, metadata in zip(fields[::2], fields[1::2], strict=True):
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
