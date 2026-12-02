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
    ("pkg_mgr", "corruption"),
    [
        ("apk", "none"),
        ("apt", "none"),
        ("apk", "package"),
        ("apt", "package"),
        ("apt", "key"),
        ("apt", "wrong-archive"),
    ],
)
@pytest.mark.skipif(sys.platform != "linux", reason="Linux shell/checksum fixture prerequisites")
def test_gcsfuse_installer_verifies_before_installing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pkg_mgr: str, corruption: str
) -> None:
    # This fixture has been checking ordering with inert bytes; real APT owns package handling.
    ar, tar, shell, checksum = (shutil.which(name) for name in ("ar", "tar", "sh", "sha256sum"))
    if ar is None or tar is None or shell is None or checksum is None:
        pytest.skip("ar, tar, sh, and sha256sum are required for the local package fixture")
    help_result = subprocess.run([checksum, "--help"], capture_output=True, text=True)
    if help_result.returncode != 0 or "--strict" not in help_result.stdout:
        pytest.skip("sha256sum --strict is required for the Linux package fixture")
    payload, helper = b"synthetic main executable\n", b"synthetic mount helper\n"
    data = tmp_path / "data.tar.xz"
    with tarfile.open(data, "w:xz") as archive:
        for name, content in [("./usr/bin/gcsfuse", payload), ("./sbin/mount.gcsfuse", helper)]:
            member = tarfile.TarInfo(name)
            member.size, member.mode = len(content), 0o755
            archive.addfile(member, io.BytesIO(content))
    deb = tmp_path / "fixture.deb"
    subprocess.run([ar, "rc", str(deb), str(data)], check=True)
    monkeypatch.setitem(
        mounts._GCSFUSE_SHA256_BY_ARCH, "amd64", hashlib.sha256(deb.read_bytes()).hexdigest()
    )
    key = tmp_path / "fixture.asc"
    key.write_bytes(b"synthetic public key\n")
    monkeypatch.setattr(
        mounts, "_GCSFUSE_GOOGLE_KEY_SHA256", hashlib.sha256(key.read_bytes()).hexdigest()
    )
    if corruption == "package":
        deb.write_bytes(deb.read_bytes() + b"corruption")
    if corruption == "key":
        key.write_bytes(key.read_bytes() + b"corruption")
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    events = tmp_path / "events"

    def stub(name: str, body: str) -> None:
        path = stubs / name
        path.write_text("#!/bin/sh\nset -eu\n" + body)
        path.chmod(0o755)

    stub("apk", "exit 0\n")
    cached_name = (
        "gcsfuse_4.0.1_amd64.deb" if corruption == "wrong-archive" else "gcsfuse_4.0.0_amd64.deb"
    )
    download_args, install_args = tmp_path / "download-args", tmp_path / "install-args"
    stub(
        "apt-get",
        f"""for arg in "$@"; do
    case "$arg" in Dir::Cache::archives=*) cache=${{arg#*=}} ;; esac
done
case " $* " in
    *" --download-only "*)
        printf '%s\\n' "$@" > {shlex.quote(str(download_args))}
        test "$(stat -c %a "$cache")" = 711
        test ! -e "$cache/{cached_name}"
        cp {shlex.quote(str(deb))} "$cache/{cached_name}"
        ;;
    *" --no-download "*)
        printf '%s\\n' "$@" > {shlex.quote(str(install_args))}
        cmp {shlex.quote(str(deb))} "$cache/gcsfuse_4.0.0_amd64.deb"
        printf 'apt-package\\n' >> {shlex.quote(str(events))}
        ;;
esac
""",
    )
    host = "github.com" if pkg_mgr == "apk" else "packages.cloud.google.com"
    stub(
        "curl",
        f"""while [ $# -gt 0 ]; do
    url="$1"
    if [ "$1" = --output ]; then shift; dest="$1"; fi
    shift
done
case "$url" in https://{host}/*) ;; *) exit 22 ;; esac
case "$url" in
    https://packages.cloud.google.com/apt/doc/apt-key.gpg) cp {shlex.quote(str(key))} "$dest" ;;
    https://github.com/*) cp {shlex.quote(str(deb))} "$dest" ;;
    *) exit 22 ;;
esac
""",
    )
    for name, executable in [("ar", ar), ("tar", tar)]:
        stub(
            name,
            f"printf '%s\\n' {name} >> {shlex.quote(str(events))}\n"
            f'exec {shlex.quote(executable)} "$@"\n',
        )
    target_dir, helpers = tmp_path / "bin", tmp_path / "sbin"
    target_dir.mkdir(mode=0o700)
    helpers.mkdir(mode=0o700)
    target = target_dir / "gcsfuse"
    target.write_bytes(b"previous installation")
    keyring, repository = tmp_path / "trusted.asc", tmp_path / "gcsfuse.list"
    os_release = tmp_path / "os-release"
    os_release.write_text("VERSION_CODENAME=noble\n")
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    command = mounts._gcsfuse_install_command(pkg_mgr, "amd64")
    system_keyring = "/usr/share/keyrings/gcsfuse.asc"
    for old, new in [
        ("/usr/bin", target_dir),
        ("/sbin", helpers),
        (system_keyring, keyring),
        ("/etc/apt/sources.list.d/gcsfuse.list", repository),
        ("/etc/os-release", os_release),
        ("/tmp/gcsfuse.", downloads / "gcsfuse."),
    ]:
        # The leading space keeps archive member names and the literal signed-by path intact.
        command = command.replace(" " + old, " " + shlex.quote(str(new)))
    result = subprocess.run(
        [shell, "-c", command],
        env={
            **os.environ,
            "LC_ALL": "C",
            "PATH": str(stubs) + os.pathsep + os.environ["PATH"],
            "TMPDIR": str(downloads),
        },
        capture_output=True,
        text=True,
    )
    assert list(downloads.iterdir()) == []
    assert target_dir.stat().st_mode & 0o777 == helpers.stat().st_mode & 0o777 == 0o700
    assert list(target_dir.iterdir()) == [target]
    if corruption != "none":
        assert result.returncode == mounts._GCSFUSE_CHECKSUM_MISMATCH_EXIT
        assert target.read_bytes() == b"previous installation"
        assert not events.exists()
        assert not install_args.exists()
        if pkg_mgr == "apt" and corruption != "key":
            assert keyring.exists() and repository.exists()
            assert download_args.exists()
        else:
            assert not keyring.exists() and not repository.exists()
            assert not download_args.exists()
        assert list(helpers.iterdir()) == []
    else:
        assert result.returncode == 0, result.stderr
        if pkg_mgr == "apk":
            assert target.read_bytes() == payload and target.stat().st_mode & 0o777 == 0o755
            assert (helpers / "mount.gcsfuse").read_bytes() == helper
            assert (helpers / "mount.fuse.gcsfuse").readlink() == Path("mount.gcsfuse")
            assert events.read_text().splitlines() == ["ar", "tar", "tar"]
        else:
            assert events.read_text().splitlines() == ["apt-package"]
            download = download_args.read_text().splitlines()
            install = install_args.read_text().splitlines()
            for args in (download, install):
                assert {"--reinstall", "--no-remove", "gcsfuse=4.0.0"} <= set(args)
                assert "--allow-downgrades" not in args
            cache_option = next(arg for arg in download if arg.startswith("Dir::Cache::archives="))
            assert cache_option in install
            cache = Path(cache_option.split("=", 1)[1])
            assert cache.parent == downloads
            assert result.stdout.splitlines() == [
                f"{cache}/google.asc: OK",
                f"{cache}/gcsfuse_4.0.0_amd64.deb: OK",
            ]
            assert keyring.read_bytes() == key.read_bytes()
            assert keyring.stat().st_mode & 0o777 == 0o644
            assert f"[signed-by={system_keyring}]" in repository.read_text()
            assert (
                "https://packages.cloud.google.com/apt gcsfuse-noble main" in repository.read_text()
            )


@pytest.mark.parametrize("arch", ["amd64", "arm64"])
@pytest.mark.parametrize("pkg_mgr", ["apk", "apt"])
def test_gcsfuse_installer_uses_published_pin(arch: str, pkg_mgr: str) -> None:
    command = mounts._gcsfuse_install_command(pkg_mgr, arch)
    assert mounts._GCSFUSE_SHA256_BY_ARCH[arch] in command
    assert "releases/latest" not in command and "api.github.com" not in command
    if pkg_mgr == "apk":
        assert f"/v4.0.0/gcsfuse_4.0.0_{arch}.deb" in command
        assert command.index("sha256sum --check --strict") < command.index("ar p ")
        assert command.index("/sbin/mount.fuse.gcsfuse") < command.index('mv -f "$target_tmp"')
    else:
        assert f"gcsfuse_4.0.0_{arch}.deb" in command
        assert "/apt/pool/" not in command
        assert "github.com" not in command
        assert mounts._GCSFUSE_GOOGLE_KEY_SHA256 in command
