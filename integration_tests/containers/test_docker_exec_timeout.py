from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack

import pytest

from agents.sandbox.config import DEFAULT_PYTHON_SANDBOX_IMAGE
from agents.sandbox.errors import ExecTimeoutError
from agents.sandbox.manifest import Environment, Manifest
from integration_tests.conftest import skip_or_fail


@pytest.mark.containers
@pytest.mark.parametrize("image", [DEFAULT_PYTHON_SANDBOX_IMAGE, "busybox:1.36.1"])
async def test_docker_timeout_isolates_overlapping_commands(image: str) -> None:
    import docker  # type: ignore[import-untyped]

    from agents.sandbox.sandboxes.docker import DockerSandboxClient, DockerSandboxClientOptions

    try:
        engine = docker.from_env()
    except docker.errors.DockerException:
        skip_or_fail("Docker exec timeout coverage requires a local Docker daemon.")
        return

    client = DockerSandboxClient(engine)
    try:
        session = await client.create(
            manifest=Manifest(
                environment=Environment(
                    value={"action": "deploy", "_agents_token": "", "_agents_watcher": "original"}
                )
            ),
            options=DockerSandboxClientOptions(image=image, network_mode="none"),
        )
        try:
            async with session:
                # Inherited variable names must keep their original values, including empty strings.
                command = 'printf "%s|%s|%s" "$action" "${_agents_token-unset}" "$_agents_watcher"'
                control = await session.exec(command)
                timed = await session.exec(command, timeout=5)
                assert timed.stdout == control.stdout == b"deploy||original"

                # The supervisor and its children die together. Give PID 1 a
                # bounded interval to collect the orphans in this idle container.
                zombie_pids = (
                    'for f in /proc/[0-9]*/stat; do read pid comm state rest < "$f" && '
                    'test "$state" = Z && echo "$pid"; done; :'
                )
                before = await session.exec(zombie_pids)
                assert before.ok()
                for _ in range(2):
                    with pytest.raises(ExecTimeoutError) as stopped:
                        await session.exec("echo $$ >> sleepers; exec sleep 30", timeout=0.5)
                    assert stopped.value.context["termination_confirmed"] is False
                pids = (await session.exec("cat sleepers")).stdout.splitlines()
                assert len(pids) == 2
                for _ in range(20):
                    after = await session.exec(zombie_pids)
                    assert after.ok()
                    if after.stdout == before.stdout:
                        break
                    await asyncio.sleep(0.05)
                assert after.stdout == before.stdout

                for pid in pids:
                    assert (await session.exec(f"test ! -d /proc/{int(pid)}")).ok()

                # Direct Docker execution must not interpret a file without a shebang.
                assert (await session.exec("echo 'touch ran' > tool; chmod +x tool")).ok()
                direct = await session.exec("./tool", shell=False, timeout=5)
                assert not direct.ok()
                assert not (await session.exec("test -f ran")).ok()

                for shell in (False, ["sh", "-lc"]):
                    with pytest.raises(ExecTimeoutError) as native:
                        await session.exec("sleep", "1", shell=shell, timeout=0.1)
                    assert native.value.context["termination_confirmed"] is False

                signal = "kill -INT $$; echo continued"
                control = await session.exec(signal)
                timed = await session.exec(signal, timeout=5)
                assert (timed.exit_code, timed.stdout, timed.stderr) == (
                    control.exit_code,
                    control.stdout,
                    control.stderr,
                )

                # Both shells have the same command prefix. Release the survivor only after
                # observing the timeout, so a command-line match cannot pass by chance.
                command = (
                    "sh -c 'echo ready >> started; while test ! -f release; do sleep 0.05; done; "
                    "echo done >> finished'; echo parent"
                )
                survivor = asyncio.create_task(session.exec(command + "; echo survived"))
                try:
                    ready = await session.exec(
                        "while test ! -f started; do sleep 0.05; done", timeout=5
                    )
                    assert ready.ok()
                    with pytest.raises(ExecTimeoutError) as error:
                        await session.exec(command, timeout=1)
                    assert error.value.context["termination_confirmed"] is False
                    assert (await session.exec("cat started")).stdout == b"ready\nready\n"
                finally:
                    await session.exec("touch release")
                    result = await asyncio.wait_for(survivor, timeout=5)
                assert (result.exit_code, result.stdout) == (0, b"parent\nsurvived\n")
                assert (await session.exec("cat finished")).stdout == b"done\n"

                if image == DEFAULT_PYTHON_SANDBOX_IMAGE:
                    # A child can leave the group and close its streams before the supervisor exits.
                    detached = (
                        "import os, time; os.setsid(); "
                        "open('detached', 'w').close(); time.sleep(10)"
                    )
                    with pytest.raises(ExecTimeoutError) as timeout:
                        await session.exec(
                            f'python -c "{detached}" </dev/null >/dev/null 2>&1 & wait',
                            timeout=1,
                        )
                    assert (await session.exec("test -f detached")).ok()
                    assert timeout.value.context["termination_confirmed"] is False
        finally:
            await client.delete(session)
    finally:
        engine.close()


@pytest.mark.containers
async def test_docker_native_timeouts_release_workers_for_another_session() -> None:
    import docker  # type: ignore[import-untyped]

    from agents.sandbox.sandboxes.docker import DockerSandboxClient, DockerSandboxClientOptions

    try:
        engine = docker.from_env()
    except docker.errors.DockerException:
        skip_or_fail("Docker exec timeout coverage requires a local Docker daemon.")
        return

    client = DockerSandboxClient(engine)
    options = DockerSandboxClientOptions(image=DEFAULT_PYTHON_SANDBOX_IMAGE, network_mode="none")
    async with AsyncExitStack() as stack:
        stack.callback(engine.close)
        busy = await client.create(options=options)
        stack.push_async_callback(client.delete, busy)
        await stack.enter_async_context(busy)
        other = await client.create(options=options)
        stack.push_async_callback(client.delete, other)
        await stack.enter_async_context(other)

        async def run_sleeper() -> None:
            with pytest.raises(ExecTimeoutError):
                await busy.exec("sleep", "30", shell=False, timeout=1)

        # Occupy all eight shared workers, then prove the second session can
        # run while every native command is still alive in the first container.
        await asyncio.gather(*(run_sleeper() for _ in range(8)))
        result = await asyncio.wait_for(other.exec("true", shell=False), timeout=3)
        assert result.ok()
        sleepers = await busy.exec(
            'for f in /proc/[0-9]*/comm; do read name < "$f" && '
            'test "$name" = sleep && echo sleep; done; :',
            timeout=3,
        )
        assert sleepers.stdout.splitlines() == [b"sleep"] * 8
