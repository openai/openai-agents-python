"""Run multiple example entry points with optional auto mode and logging.

Features:
* Discovers ``__main__``-guarded example files under ``examples/``.
* Skips interactive/server/audio/external examples unless explicitly included.
* Auto mode (``EXAMPLES_INTERACTIVE_MODE=auto``) enables deterministic inputs,
  auto-approvals, and turns on interactive examples by default.
* Writes per-example logs to ``.tmp/examples-start-logs`` and a main summary log.
"""

from __future__ import annotations

import argparse
import datetime
import functools
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from urllib.parse import urlparse

ROOT_DIR = Path(__file__).resolve().parent.parent
EXAMPLES_DIR = ROOT_DIR / "examples"
MAIN_PATTERN = re.compile(r"__name__\s*==\s*['\"]__main__['\"]")

LOG_DIR_DEFAULT = ROOT_DIR / ".tmp" / "examples-start-logs"
ARTIFACTS_DIR_DEFAULT = ROOT_DIR / ".tmp" / "examples-artifacts"
DEFAULT_MAIN_LOG = LOG_DIR_DEFAULT / f"main_{datetime.datetime.now().strftime('%Y%m%d-%H%M%S')}.log"
REDIS_SESSION_EXAMPLE = "examples/memory/redis_session_example.py"
DAPR_SESSION_EXAMPLE = "examples/memory/dapr_session_example.py"
DEFAULT_REDIS_URL = "redis://localhost:6379/0"
LOCAL_REDIS_HOSTS = {"127.0.0.1", "::1", "localhost"}

MCP_V2_EXAMPLES = {
    "examples/mcp/manager_example/smoke_test.py",
    "examples/mcp/sse_example/main.py",
    "examples/mcp/sse_remote_example/main.py",
    "examples/mcp/streamablehttp_custom_client_example/main.py",
    "examples/mcp/streamablehttp_example/main.py",
    "examples/sandbox/sandbox_agent_with_tools.py",
}

COMMON_PATH_HINTS = (
    Path.home() / ".local" / "bin",
    Path("/opt/homebrew/bin"),
    Path("/opt/homebrew/sbin"),
    Path("/usr/local/bin"),
    Path("/usr/local/sbin"),
)

DISCOVERY_EXCLUDE = {
    # Uploading a temporary skill requires an explicit --create argument.
    "examples/skills/openai_skills.py",
    "examples/run_examples.py",
    "examples/sandbox/tutorials/data/dataroom/setup.py",
}

# Examples that are noisy, require extra credentials, or hang in auto runs.
DEFAULT_AUTO_SKIP = {
    "examples/agent_patterns/llm_as_a_judge.py",
    "examples/hosted_mcp/connectors.py",
    "examples/mcp/git_example/main.py",
    # Dapr setup requires separate PostgreSQL credentials.
    "examples/memory/dapr_session_example.py",
    # These are helper daemons or multi-process components exercised by sibling examples.
    "examples/mcp/manager_example/app.py",
    "examples/mcp/manager_example/mcp_server.py",
    "examples/mcp/prompt_server/server.py",
    "examples/mcp/sse_example/server.py",
    "examples/mcp/streamablehttp_custom_client_example/server.py",
    "examples/mcp/streamablehttp_example/server.py",
    # These provider examples default to OpenRouter and require its API key.
    "examples/model_providers/any_llm_auto.py",
    "examples/model_providers/any_llm_provider.py",
    "examples/model_providers/custom_example_agent.py",
    "examples/model_providers/custom_example_global.py",
    "examples/model_providers/custom_example_provider.py",
    "examples/model_providers/litellm_auto.py",
    "examples/model_providers/litellm_provider.py",
    "examples/reasoning_content/gpt_oss_stream.py",
    "examples/realtime/app/server.py",
    "examples/realtime/cli/demo.py",
    "examples/realtime/twilio/server.py",
    "examples/sandbox/misc/reference_policy_mcp_server.py",
    "examples/sandbox/docker/mounts/azure_mount_read_write.py",
    "examples/sandbox/docker/mounts/gcs_mount_read_write.py",
    "examples/sandbox/docker/mounts/s3_mount_read_write.py",
    # Blaxel 0.3.2 still imports an MCP v1 module that was removed in MCP v2.
    "examples/sandbox/extensions/blaxel_runner.py",
    "examples/sandbox/extensions/cloudflare_runner.py",
    # Cloud backends require provider credentials in addition to OPENAI_API_KEY.
    "examples/sandbox/extensions/daytona/daytona_runner.py",
    "examples/sandbox/extensions/daytona/usaspending_text2sql/agent.py",
    "examples/sandbox/extensions/daytona/usaspending_text2sql/setup_db.py",
    "examples/sandbox/extensions/e2b_runner.py",
    "examples/sandbox/extensions/modal_runner.py",
    # These examples give model-selected shell commands access to the host.
    "examples/sandbox/extensions/temporal/local_hello_workflow.py",
    "examples/sandbox/extensions/temporal/temporal_sandbox_agent.py",
    "examples/sandbox/sandbox_agent_with_tools.py",
    # Vercel also requires its own provider credentials.
    "examples/sandbox/extensions/vercel_runner.py",
    "examples/sandbox/memory_s3.py",
    "examples/sandbox/sandbox_agent_with_remote_snapshot.py",
    "examples/sandbox/tax_prep.py",
    "examples/sandbox/tutorials/dataroom_metric_extract/evals.py",
    "examples/sandbox/tutorials/dataroom_metric_extract/main.py",
    "examples/sandbox/tutorials/dataroom_qa/main.py",
    "examples/sandbox/tutorials/repo_code_review/evals.py",
    "examples/sandbox/tutorials/repo_code_review/main.py",
    "examples/sandbox/tutorials/vision_website_clone/main.py",
    "examples/tools/codex_same_thread.py",
    # Host shell execution requires a person to review every command batch.
    "examples/tools/local_shell_skill.py",
    "examples/tools/shell.py",
    "examples/tools/shell_human_in_the_loop.py",
    "examples/voice/static/main.py",
    "examples/voice/streamed/main.py",
}


@dataclass
class ExampleScript:
    path: Path
    tags: set[str] = field(default_factory=set)

    @property
    def relpath(self) -> str:
        return normalize_relpath(str(self.path.relative_to(ROOT_DIR)))

    @property
    def module(self) -> str:
        relative = self.path.relative_to(ROOT_DIR).with_suffix("")
        return ".".join(relative.parts)

    @property
    def command(self) -> list[str]:
        # Run via module path so relative imports inside examples work.
        if self.relpath in MCP_V2_EXAMPLES:
            # These local servers require MCP v2. The default Blaxel extra requires v1.
            command = ["uv", "run", "--isolated", "--with", "mcp==2.3.0"]
        else:
            command = build_uv_run_command()
        if self.relpath.startswith("examples/a2a/"):
            command.extend(["--extra", "a2a"])
        if self.relpath == "examples/memory/mongodb_session_example.py":
            command.extend(["--extra", "mongodb"])
        if self.relpath.startswith("examples/decisions/"):
            # These recipes need the native Decisions resource without changing the lockfile.
            command.extend(["--with", "openai>=3.26.0,<4"])
        return [*command, "python", "-u", "-m", self.module]


@dataclass
class ExampleResult:
    script: ExampleScript
    status: str
    reason: str = ""
    log_path: Path | None = None
    exit_code: int | None = None


@dataclass
class TemporaryRedisServer:
    process: subprocess.Popen[bytes]
    temp_dir: tempfile.TemporaryDirectory[str]
    url: str

    def close(self) -> None:
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)
        self.temp_dir.cleanup()


def normalize_relpath(relpath: str) -> str:
    normalized = relpath.replace("\\", "/")
    return str(PurePosixPath(normalized))


def split_path_entries(path_value: str) -> list[str]:
    return [entry for entry in path_value.split(os.pathsep) if entry]


def split_words(value: str) -> list[str]:
    return [entry for entry in value.split() if entry]


def build_uv_run_command() -> list[str]:
    command = ["uv", "run"]
    for extra in split_words(os.environ.get("EXAMPLES_UV_EXTRAS", "")):
        command.extend(["--extra", extra])
    return command


def dedupe_existing_paths(paths: Iterable[str]) -> list[str]:
    deduped: list[str] = []
    seen: set[str] = set()
    for entry in paths:
        expanded = os.path.expanduser(entry)
        if not expanded or expanded in seen:
            continue
        if not Path(expanded).exists():
            continue
        deduped.append(expanded)
        seen.add(expanded)
    return deduped


@functools.lru_cache(maxsize=1)
def interactive_shell_path() -> str | None:
    shell = os.environ.get("SHELL")
    if not shell:
        return None

    shell_name = Path(shell).name
    if shell_name not in {"bash", "zsh"}:
        return None

    try:
        result = subprocess.run(
            [shell, "-lic", 'printf "%s" "$PATH"'],
            capture_output=True,
            check=True,
            cwd=ROOT_DIR,
            text=True,
        )
    except (OSError, subprocess.SubprocessError):
        return None

    path_value = result.stdout.strip()
    return path_value or None


def build_command_path(base_path: str | None = None) -> str:
    candidates: list[str] = []
    if base_path is None:
        base_path = os.environ.get("PATH", "")
    candidates.extend(split_path_entries(base_path))

    shell_path = interactive_shell_path()
    if shell_path:
        candidates.extend(split_path_entries(shell_path))

    candidates.extend(str(path) for path in COMMON_PATH_HINTS)
    return os.pathsep.join(dedupe_existing_paths(candidates))


def build_python_path(base_path: str | None = None) -> str:
    candidates = [str(ROOT_DIR)]
    if base_path:
        candidates.extend(split_path_entries(base_path))
    return os.pathsep.join(dedupe_existing_paths(candidates))


def choose_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        address = sock.getsockname()
        return int(address[1])


def redis_url_host_port(url: str) -> tuple[str, int] | None:
    try:
        parsed = urlparse(url)
        if parsed.scheme not in {"redis", "rediss"}:
            return None
        host = parsed.hostname or "localhost"
        port = parsed.port or 6379
    except ValueError:
        # Leave invalid configuration to the example without logging URL parser errors.
        return None
    return host, port


def redis_url_is_local(url: str) -> bool:
    host_port = redis_url_host_port(url)
    if host_port is None:
        return False
    host, _ = host_port
    return host in LOCAL_REDIS_HOSTS


def redis_ping_url(url: str, timeout: float = 0.5) -> bool:
    host_port = redis_url_host_port(url)
    if host_port is None:
        return False
    host, port = host_port
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            sock.settimeout(timeout)
            sock.sendall(b"*1\r\n$4\r\nPING\r\n")
            return sock.recv(16).startswith(b"+PONG")
    except OSError:
        return False


def truthy_env_value(value: str | None) -> bool:
    return value is not None and value.strip().lower() in {"1", "true", "yes", "on"}


def dapr_sidecar_available(env: Mapping[str, str], timeout: float = 0.5) -> bool:
    endpoint = env.get("DAPR_HTTP_ENDPOINT", "http://127.0.0.1:3500")
    parsed = urlparse(endpoint)
    host = parsed.hostname or "127.0.0.1"
    if parsed.port is not None:
        port = parsed.port
    elif parsed.scheme == "https":
        port = 443
    else:
        port = 80

    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def prerequisite_skip_reasons(
    relpath: str,
    *,
    auto_mode: bool,
    env: Mapping[str, str],
) -> set[str]:
    if not auto_mode:
        return set()
    if relpath != DAPR_SESSION_EXAMPLE:
        return set()
    if truthy_env_value(env.get("EXAMPLES_FORCE_DAPR")):
        return set()
    if dapr_sidecar_available(env):
        return set()
    return {"missing-dapr-sidecar"}


def start_temporary_redis_server() -> TemporaryRedisServer | None:
    redis_server = shutil.which("redis-server")
    if redis_server is None:
        return None

    port = choose_loopback_port()
    temp_dir = tempfile.TemporaryDirectory(prefix="examples-redis-")
    url = f"redis://127.0.0.1:{port}/0"
    process = subprocess.Popen(
        [
            redis_server,
            "--bind",
            "127.0.0.1",
            "--port",
            str(port),
            "--save",
            "",
            "--appendonly",
            "no",
            "--dir",
            temp_dir.name,
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    server = TemporaryRedisServer(process=process, temp_dir=temp_dir, url=url)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if process.poll() is not None:
            server.close()
            return None
        if redis_ping_url(url, timeout=0.2):
            return server
        time.sleep(0.1)

    server.close()
    return None


def prepare_redis_for_example(
    relpath: str,
    env: dict[str, str],
) -> tuple[TemporaryRedisServer | None, list[str]]:
    if relpath != REDIS_SESSION_EXAMPLE:
        return None, []

    configured_url = env.get("REDIS_URL")
    redis_url = configured_url or DEFAULT_REDIS_URL
    if redis_url_is_local(redis_url) and redis_ping_url(redis_url):
        env["REDIS_URL"] = redis_url
        return None, ["Using existing local Redis server."]

    if configured_url:
        env["REDIS_URL"] = redis_url
        return None, ["Using configured REDIS_URL; local preflight did not confirm availability."]

    server = start_temporary_redis_server()
    if server is None:
        env["REDIS_URL"] = redis_url
        return None, [
            "redis-server was not found or did not start; running the example without managed Redis."
        ]

    env["REDIS_URL"] = server.url
    return server, [f"Started temporary Redis server at {server.url}."]


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run example scripts sequentially.")
    parser.add_argument(
        "--filter",
        "-f",
        action="append",
        default=[],
        help="Case-insensitive substring filter applied to the relative path.",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="List commands without running them."
    )
    parser.add_argument(
        "--include-interactive",
        action="store_true",
        help="Include examples that prompt for user input or human-in-the-loop approvals.",
    )
    parser.add_argument(
        "--include-server",
        action="store_true",
        help="Include long-running server-style examples (HTTP servers, background services).",
    )
    parser.add_argument(
        "--include-audio",
        action="store_true",
        help="Include voice or realtime audio examples that require a microphone/speaker.",
    )
    parser.add_argument(
        "--include-external",
        action="store_true",
        help="Include examples that rely on extra services like Redis, Dapr, Twilio, or Playwright.",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Show detected tags for each example entry.",
    )
    parser.add_argument(
        "--logs-dir",
        default=str(LOG_DIR_DEFAULT),
        help="Directory for per-example logs and main log.",
    )
    parser.add_argument(
        "--main-log",
        default=str(DEFAULT_MAIN_LOG),
        help="Path to write the main summary log.",
    )
    parser.add_argument(
        "--artifacts-dir",
        default=str(ARTIFACTS_DIR_DEFAULT),
        help="Directory for example-generated artifacts.",
    )
    parser.add_argument(
        "--print-auto-skip",
        action="store_true",
        help="Show the current auto-skip list and exit.",
    )
    parser.add_argument(
        "--auto-mode",
        action="store_true",
        help="Force EXAMPLES_INTERACTIVE_MODE=auto for this run.",
    )
    parser.add_argument(
        "--jobs",
        "-j",
        type=int,
        default=int(os.environ.get("EXAMPLES_JOBS", "4")),
        help="Number of examples to run in parallel (default: 4). Use 1 to force serial execution.",
    )
    parser.add_argument(
        "--no-buffer-output",
        action="store_true",
        help="Stream each example's stdout directly (may interleave). By default output is buffered per example to reduce interleaving.",
    )
    return parser.parse_args()


def detect_tags(path: Path, source: str) -> set[str]:
    tags: set[str] = set()
    lower_source = source.lower()
    lower_parts = [part.lower() for part in path.parts]

    if (
        re.search(r"\binput\s*\(", source)
        or "input_with_fallback(" in lower_source
        or "confirm_with_fallback(" in lower_source
        or "on_shell_approval" in lower_source
        or "prompt_shell_approval" in lower_source
    ):
        tags.add("interactive")
    if "prompt_toolkit" in lower_source or "questionary" in lower_source:
        tags.add("interactive")
    if "human_in_the_loop" in lower_source or "hitl" in lower_source:
        tags.add("interactive")

    if any("server" in part for part in lower_parts):
        tags.add("server")
    if any(keyword in lower_source for keyword in ("uvicorn", "fastapi", "websocket")):
        tags.add("server")

    if any(part in {"voice", "realtime"} for part in lower_parts):
        tags.add("audio")
    if any(keyword in lower_source for keyword in ("sounddevice", "microphone", "audioinput")):
        tags.add("audio")

    if (
        lower_parts[:3] == ["examples", "a2a", "client"]
        or lower_parts == ["examples", "skills", "github_skill.py"]
        or lower_parts == ["examples", "memory", "mongodb_session_example.py"]
        or any(keyword in lower_source for keyword in ("redis", "dapr", "twilio", "playwright"))
    ):
        tags.add("external")

    return tags


def discover_examples(filters: Iterable[str]) -> list[ExampleScript]:
    filters_lower = [f.lower() for f in filters]
    examples: list[ExampleScript] = []

    for path in EXAMPLES_DIR.rglob("*.py"):
        if "__pycache__" in path.parts or path.name.startswith("__"):
            continue

        try:
            source = path.read_text(encoding="utf-8")
        except OSError:
            continue

        if not MAIN_PATTERN.search(source):
            continue

        relpath = normalize_relpath(str(path.relative_to(ROOT_DIR)))
        if relpath in DISCOVERY_EXCLUDE:
            continue

        if filters_lower and not any(
            f in str(path.relative_to(ROOT_DIR)).lower() for f in filters_lower
        ):
            continue

        tags = detect_tags(path.relative_to(ROOT_DIR), source)
        examples.append(ExampleScript(path=path, tags=tags))

    return sorted(examples, key=lambda item: item.relpath)


def should_skip(
    tags: set[str],
    allowed_overrides: set[str],
    auto_skip_set: set[str],
    relpath: str,
    auto_mode: bool,
) -> tuple[bool, set[str]]:
    blocked = {"interactive", "server", "audio", "external"} - allowed_overrides
    active_blockers = tags & blocked
    if auto_mode and relpath in auto_skip_set:
        active_blockers = active_blockers | {"auto-skip"}
    return (len(active_blockers) > 0, active_blockers)


def format_command(cmd: Sequence[str]) -> str:
    return shlex.join(cmd)


def display_path(path: Path) -> str:
    try:
        return str(path.relative_to(ROOT_DIR))
    except ValueError:
        return str(path)


def env_flag(name: str) -> bool | None:
    raw = os.environ.get(name)
    if raw is None:
        return None
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def load_auto_skip() -> set[str]:
    env_value = os.environ.get("EXAMPLES_AUTO_SKIP", "")
    if env_value.strip():
        parts = re.split(r"[\s,]+", env_value.strip())
        return {normalize_relpath(p) for p in parts if p}
    return {normalize_relpath(p) for p in DEFAULT_AUTO_SKIP}


def write_main_log_line(handle, line: str) -> None:
    handle.write(line + "\n")
    handle.flush()


def ensure_dirs(path: Path, is_file: bool | None = None) -> None:
    """Create directories for a file or directory path.

    If `is_file` is True, always create the parent directory. If False, create the
    directory itself. When None, treat paths with a suffix as files and others as
    directories, but suffix-less file names should pass is_file=True to avoid
    accidental directory creation.
    """
    if is_file is None:
        is_file = bool(path.suffix)
    target = path.parent if is_file else path
    target.mkdir(parents=True, exist_ok=True)


def artifact_dir_for_example(relpath: str, artifacts_dir: Path) -> Path:
    """Return a deterministic scratch directory for one example run."""
    stem = normalize_relpath(str(Path(relpath).with_suffix("")))
    return artifacts_dir / stem.replace("/", "__")


def run_examples(examples: Sequence[ExampleScript], args: argparse.Namespace) -> int:
    overrides: set[str] = set()
    if args.include_interactive or env_flag("EXAMPLES_INCLUDE_INTERACTIVE"):
        overrides.add("interactive")
    if args.include_server or env_flag("EXAMPLES_INCLUDE_SERVER"):
        overrides.add("server")
    if args.include_audio or env_flag("EXAMPLES_INCLUDE_AUDIO"):
        overrides.add("audio")
    if args.include_external or env_flag("EXAMPLES_INCLUDE_EXTERNAL"):
        overrides.add("external")

    logs_dir = Path(args.logs_dir).resolve()
    artifacts_dir = Path(args.artifacts_dir).resolve()
    main_log_path = Path(args.main_log).resolve()
    auto_mode = args.auto_mode or os.environ.get("EXAMPLES_INTERACTIVE_MODE", "").lower() == "auto"
    auto_skip_set = load_auto_skip()

    if auto_mode and "interactive" not in overrides:
        overrides.add("interactive")

    ensure_dirs(logs_dir, is_file=False)
    ensure_dirs(artifacts_dir, is_file=False)
    ensure_dirs(main_log_path, is_file=True)
    if not examples:
        print("No example entry points found that match the filters.")
        return 0

    print(f"Interactive mode: {'auto' if auto_mode else 'prompt'}")
    print(f"Found {len(examples)} example entry points under examples/.")

    executed = 0
    skipped = 0
    failed = 0
    results: list[ExampleResult] = []

    jobs = max(1, args.jobs)

    output_lock = threading.Lock()
    main_log_lock = threading.Lock()
    buffer_output = not args.no_buffer_output and os.environ.get(
        "EXAMPLES_BUFFER_OUTPUT", "1"
    ).lower() not in {"0", "false", "no", "off"}
    command_path = build_command_path()
    path_augmented = command_path != os.environ.get("PATH", "")

    if path_augmented:
        print("Augmented subprocess PATH using interactive shell/common tool directories.")

    def safe_write_main(line: str) -> None:
        with main_log_lock:
            write_main_log_line(main_log, line)

    def run_single(example: ExampleScript) -> ExampleResult:
        relpath = example.relpath
        log_filename = f"{relpath.replace('/', '__')}.log"
        log_path = logs_dir / log_filename
        ensure_dirs(log_path, is_file=True)

        env = os.environ.copy()
        env["PATH"] = command_path
        env["PYTHONPATH"] = build_python_path(env.get("PYTHONPATH"))
        env["EXAMPLES_ARTIFACTS_DIR"] = str(artifact_dir_for_example(relpath, artifacts_dir))
        if auto_mode:
            env["EXAMPLES_INTERACTIVE_MODE"] = "auto"
            env["APPLY_PATCH_AUTO_APPROVE"] = "1"
            env.setdefault("AUTO_APPROVE_MCP", "1")

        force_prompt_stream = (not auto_mode) and ("interactive" in example.tags)
        buffer_output_local = buffer_output and not force_prompt_stream
        buffer_lines: list[str] = []
        redis_server: TemporaryRedisServer | None = None
        service_messages: list[str] = []

        with log_path.open("w", encoding="utf-8") as per_log:
            redis_server, service_messages = prepare_redis_for_example(relpath, env)
            for message in service_messages:
                per_log.write(f"[runner] {message}\n")
                if not buffer_output_local:
                    with output_lock:
                        sys.stdout.write(f"[{relpath}] [runner] {message}\n")

            try:
                proc = subprocess.Popen(
                    example.command,
                    cwd=ROOT_DIR,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    env=env,
                )
                assert proc.stdout is not None

                if force_prompt_stream:
                    at_line_start = True
                    while True:
                        char = proc.stdout.read(1)
                        if char == "":
                            break
                        per_log.write(char)
                        with output_lock:
                            if at_line_start:
                                sys.stdout.write(f"[{relpath}] ")
                            sys.stdout.write(char)
                            sys.stdout.flush()
                        at_line_start = char == "\n"
                else:
                    for line in proc.stdout:
                        per_log.write(line)
                        if buffer_output_local:
                            buffer_lines.append(line)
                        else:
                            with output_lock:
                                sys.stdout.write(f"[{relpath}] {line}")
                proc.wait()
                exit_code = proc.returncode
            finally:
                if redis_server is not None:
                    redis_server.close()
                    per_log.write(
                        f"[runner] Stopped temporary Redis server at {redis_server.url}.\n"
                    )

        if buffer_output_local and buffer_lines:
            with output_lock:
                for message in service_messages:
                    sys.stdout.write(f"[{relpath}] [runner] {message}\n")
                for line in buffer_lines:
                    sys.stdout.write(f"[{relpath}] {line}")
                if redis_server is not None:
                    sys.stdout.write(
                        f"[{relpath}] [runner] Stopped temporary Redis server at "
                        f"{redis_server.url}.\n"
                    )

        if exit_code == 0:
            safe_write_main(f"PASSED {relpath} exit=0 log={display_path(log_path)}")
            return ExampleResult(
                script=example,
                status="passed",
                log_path=log_path,
                exit_code=exit_code,
            )

        info = f"exit={exit_code}"
        with output_lock:
            print(f"  !! {relpath} exited with {exit_code}")
        safe_write_main(f"FAILED {relpath} exit={exit_code} log={display_path(log_path)}")
        return ExampleResult(
            script=example,
            status="failed",
            reason=info,
            log_path=log_path,
            exit_code=exit_code,
        )

    with main_log_path.open("w", encoding="utf-8") as main_log:
        safe_write_main(f"# run started {datetime.datetime.now().isoformat()}")
        safe_write_main(f"# filters: {args.filter or '-'}")
        safe_write_main(f"# include: {sorted(overrides)}")
        safe_write_main(f"# auto_mode: {auto_mode}")
        safe_write_main(f"# logs_dir: {logs_dir}")
        safe_write_main(f"# artifacts_dir: {artifacts_dir}")
        safe_write_main(f"# jobs: {jobs}")
        safe_write_main(f"# buffer_output: {buffer_output}")
        safe_write_main(f"# path_augmented: {path_augmented}")

        run_list: list[ExampleScript] = []

        for example in examples:
            relpath = example.relpath
            skip, reasons = should_skip(example.tags, overrides, auto_skip_set, relpath, auto_mode)
            prerequisite_reasons = prerequisite_skip_reasons(
                relpath,
                auto_mode=auto_mode,
                env=os.environ,
            )
            if prerequisite_reasons:
                skip = True
                reasons = reasons | prerequisite_reasons
            tag_label = f" [tags: {', '.join(sorted(example.tags))}]" if args.verbose else ""

            if skip:
                reason_label = f" (skipped: {', '.join(sorted(reasons))})" if reasons else ""
                print(f"- SKIP {relpath}{tag_label}{reason_label}")
                safe_write_main(f"SKIPPED {relpath} reasons={','.join(sorted(reasons))}")
                skipped += 1
                results.append(
                    ExampleResult(script=example, status="skipped", reason=",".join(reasons))
                )
                continue

            print(f"- RUN  {relpath}{tag_label}")
            print(f"  cmd: {format_command(example.command)}")

            if args.dry_run:
                safe_write_main(f"DRYRUN {relpath}")
                results.append(ExampleResult(script=example, status="dry-run"))
                continue

            run_list.append(example)

        interactive_in_run_list = any("interactive" in ex.tags for ex in run_list)
        interactive_requested = "interactive" in overrides

        if run_list and (not auto_mode) and (interactive_in_run_list or interactive_requested):
            if jobs != 1:
                print(
                    "Interactive examples detected; forcing serial execution to avoid shared stdin."
                )
                reason = "interactive" if interactive_in_run_list else "interactive-requested"
                safe_write_main(f"# jobs_adjusted: 1 reason={reason}")
            jobs = 1

        run_results: dict[str, ExampleResult] = {}
        if run_list:
            with ThreadPoolExecutor(max_workers=jobs) as executor:
                future_map = {executor.submit(run_single, ex): ex for ex in run_list}
                for future in as_completed(future_map):
                    result = future.result()
                    run_results[result.script.relpath] = result

        for ex in run_list:
            result = run_results[ex.relpath]
            results.append(result)
            if result.status == "passed":
                executed += 1
            elif result.status == "failed":
                failed += 1
        safe_write_main(f"# summary executed={executed} skipped={skipped} failed={failed}")

    print(f"Main log: {main_log_path}")
    print(f"Done. Ran {executed} example(s), skipped {skipped}, failed {failed}.")

    # Summary table
    status_w = 9
    name_w = 44
    info_w = 32
    print("\nResults:")
    print(f"{'status'.ljust(status_w)} {'example'.ljust(name_w)} {'info'.ljust(info_w)} log")
    print(f"{'-' * status_w} {'-' * name_w} {'-' * info_w} ---")
    for result in results:
        info = result.reason or ("exit 0" if result.status == "passed" else "")
        log_disp = (
            display_path(result.log_path) if result.log_path and result.log_path.exists() else "-"
        )
        print(
            f"{result.status.ljust(status_w)} {result.script.relpath.ljust(name_w)} {info.ljust(info_w)} {log_disp}"
        )

    return 0 if failed == 0 else 1


def main() -> int:
    args = parse_args()
    if args.print_auto_skip:
        for entry in sorted(load_auto_skip()):
            print(entry)
        return 0

    examples = discover_examples(args.filter)
    return run_examples(examples, args)


if __name__ == "__main__":
    sys.exit(main())
