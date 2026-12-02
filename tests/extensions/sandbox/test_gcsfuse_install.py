from __future__ import annotations

import hashlib
import io
import os
import shlex
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from agents.extensions.sandbox.blaxel import mounts


@pytest.mark.parametrize(
    ("pkg_mgr", "fuse_provider"), [("apk", "absent"), ("apt", "absent"), ("apt", "fuse3")]
)
@pytest.mark.parametrize("valid_checksum", [False, True])
@pytest.mark.skipif(sys.platform != "linux", reason="Linux shell/checksum fixture prerequisites")
def test_gcsfuse_installer_verifies_before_extracting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pkg_mgr: str,
    fuse_provider: str,
    valid_checksum: bool,
) -> None:
    # This fixture has been exercising the generated shell with local inert package bytes only.
    ar = shutil.which("ar")
    tar = shutil.which("tar")
    shell = shutil.which("sh")
    checksum = shutil.which("sha256sum")
    if ar is None or tar is None or shell is None or checksum is None:
        pytest.skip("ar, tar, sh, and sha256sum are required for the local package fixture")
    checksum_help = subprocess.run([checksum, "--help"], capture_output=True, text=True)
    if checksum_help.returncode != 0 or "--strict" not in checksum_help.stdout:
        pytest.skip("sha256sum --strict is required for the Linux package fixture")
    payload = b"synthetic gcsfuse binary fixture\n"
    tar_path = tmp_path / "data.tar.xz"
    with tarfile.open(tar_path, "w:xz") as archive:
        member = tarfile.TarInfo("./usr/bin/gcsfuse")
        member.size = len(payload)
        member.mode = 0o755
        archive.addfile(member, io.BytesIO(payload))
    deb = tmp_path / "fixture.deb"
    subprocess.run([ar, "rc", str(deb), str(tar_path)], check=True)
    digest = hashlib.sha256(deb.read_bytes()).hexdigest()
    monkeypatch.setitem(mounts._GCSFUSE_SHA256_BY_ARCH, "amd64", digest)
    if not valid_checksum:
        deb.write_bytes(deb.read_bytes() + b"ordinary fixture corruption")

    stubs = tmp_path / "stubs"
    stubs.mkdir()
    events = tmp_path / "events"
    apk = stubs / "apk"
    apk.write_text("#!/bin/sh\nexit 0\n")
    apk.chmod(0o755)
    apt_requests = tmp_path / "apt-requests"
    apt = stubs / "apt-get"
    apt.write_text(
        '#!/bin/sh\nif [ "$1" = install ]; then\n'
        f"  printf '%s\\n' \"$@\" > {shlex.quote(str(apt_requests))}\n"
        "fi\nexit 0\n"
    )
    apt.chmod(0o755)
    dpkg_query = stubs / "dpkg-query"
    package_status = (
        "installed fuse3 fuse (= 3.14.0-5build1)" if fuse_provider == "fuse3" else "installed libc6"
    )
    dpkg_query.write_text(f"#!/bin/sh\nprintf '%s\\n' {shlex.quote(package_status)}\n")
    dpkg_query.chmod(0o755)
    curl = stubs / "curl"
    allowed_host = "github.com" if pkg_mgr == "apk" else "packages.cloud.google.com"
    curl.write_text(
        "#!/bin/sh\nwhile [ $# -gt 0 ]; do\n"
        '  url="$1"\n'
        '  if [ "$1" = "--output" ]; then shift; dest="$1"; fi\n'
        "  shift\ndone\n"
        f'case "$url" in https://{allowed_host}/*) ;; *) exit 22 ;; esac\n'
        f'cp {shlex.quote(str(deb))} "$dest"\n'
    )
    curl.chmod(0o755)
    for name, executable in [("ar", ar), ("tar", tar)]:
        path = stubs / name
        path.write_text(
            f"#!/bin/sh\nprintf '%s\\n' {name} >> {shlex.quote(str(events))}\n"
            f'exec {shlex.quote(executable)} "$@"\n'
        )
        path.chmod(0o755)
    target_dir = tmp_path / "installed"
    target_dir.mkdir(mode=0o700)
    target = target_dir / "gcsfuse"
    target.write_bytes(b"previous installation")
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    command = mounts._gcsfuse_install_command(pkg_mgr, "amd64").replace(
        " /usr/bin", " " + str(target_dir)
    )
    env = {
        **os.environ,
        "PATH": str(stubs) + os.pathsep + os.environ["PATH"],
        "TMPDIR": str(downloads),
    }
    result = subprocess.run([shell, "-c", command], env=env, capture_output=True, text=True)
    assert list(downloads.iterdir()) == []
    assert list(target_dir.iterdir()) == [target]
    assert target_dir.stat().st_mode & 0o777 == 0o700
    if pkg_mgr == "apt":
        assert ("fuse" in apt_requests.read_text().splitlines()) == (fuse_provider == "absent")
    if valid_checksum:
        assert result.returncode == 0, result.stderr
        assert target.read_bytes() == payload
        assert target.stat().st_mode & 0o777 == 0o755
        assert events.read_text().splitlines() == ["ar", "tar"]
    else:
        assert result.returncode == mounts._GCSFUSE_CHECKSUM_MISMATCH_EXIT
        assert target.read_bytes() == b"previous installation"
        assert not events.exists()


@pytest.mark.parametrize("arch", ["amd64", "arm64"])
@pytest.mark.parametrize("pkg_mgr", ["apk", "apt"])
def test_gcsfuse_installer_uses_published_pin(arch: str, pkg_mgr: str) -> None:
    command = mounts._gcsfuse_install_command(pkg_mgr, arch)
    if pkg_mgr == "apk":
        assert f"/v3.13.0/gcsfuse_3.13.0_{arch}.deb" in command
    else:
        assert "https://packages.cloud.google.com/apt/pool/gcsfuse-bookworm/" in command
        assert "github.com" not in command
    assert mounts._GCSFUSE_SHA256_BY_ARCH[arch] in command
    assert "releases/latest" not in command
    assert "api.github.com" not in command
    assert 'mv -f "$target_tmp" /usr/bin/gcsfuse' in command
    assert command.index("sha256sum --check --strict") < command.index("ar p ")
    assert command.index("tar -xJOf") < command.index('mv -f "$target_tmp"')
