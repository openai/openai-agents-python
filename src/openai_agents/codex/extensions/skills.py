"""Reviewed programmatic skills for the selected embedded Session executor.

Bundle registration and discovery never execute code or read a lazy directory.
Only trusted application code supplies sources, reviewed digests and live policy.
Dependency strings describe requirements; they do not install or grant anything.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path, PurePath
from typing import TYPE_CHECKING, Literal, TypeVar
from weakref import WeakValueDictionary

from openai_agents.codex._local_files import _absolute, _read

if TYPE_CHECKING:
    from openai_agents.classic.sandbox.capabilities.skills import Skill
    from openai_agents.classic.sandbox.entries import BaseEntry
    from openai_agents.codex.session import Session

__all__ = [
    "Skill",
    "SkillAccess",
    "SkillBundle",
    "SkillBundles",
    "SkillBundleReceipt",
    "SkillInput",
]
SkillAccess = Literal["allow", "describe", "hidden", "deny"]


def __getattr__(name: str) -> object:
    if name == "Skill":
        from openai_agents.classic.sandbox.capabilities.skills import Skill

        return Skill
    raise AttributeError(name)


def _name(value: str | PurePath) -> str:
    name = value.as_posix() if isinstance(value, PurePath) else value
    if (
        not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,62}", name)
        or name.endswith(".")
        or re.fullmatch(r"(?i)(con|prn|aux|nul|com\d|lpt\d)", name.split(".")[0])
    ):
        raise ValueError("Supply a portable skill or reference name")
    return name


_BUNDLE_FILES = 64
_BUNDLE_BYTES = 2 * 1024 * 1024
_MAIN_PROMPT_BYTES = 8_000


def _is_utf8(data: bytes) -> bool:
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def _bundle_name(value: str) -> str:
    # Python packages commonly contain __init__.py; keep the portable path checks.
    return "_" + _name("a" + value[1:])[1:] if value.startswith("_") else _name(value)


def _bundle_file(value: str) -> str:
    if (
        not isinstance(value, str)
        or len(value.encode()) > 1024
        or len(value.split("/")) > 16
        or value != "/".join(_bundle_name(part) for part in value.split("/"))
    ):
        raise ValueError("Supply portable bundle-relative file paths")
    parts = value.split("/")
    if value != "SKILL.md" and (
        len(parts) < 2 or parts[0] not in ("scripts", "references", "assets")
    ):
        raise ValueError("Bundle files must be SKILL.md or named scripts, references or assets")
    return value


_Validated = TypeVar("_Validated")


def _validate(operation: Callable[[], _Validated]) -> _Validated | Exception:
    # Payload-owning validation frames must finish before a public exception is raised.
    try:
        return operation()
    except OSError as failure:
        return OSError(failure.errno, failure.strerror, failure.filename)
    except Exception as failure:
        if type(failure) in (ValueError, NotImplementedError):
            return type(failure)(*failure.args)
        # Model validation errors can retain their rejected input as well as its repr.
        return ValueError("Invalid skill bundle")


def _clear_staging_frames(failure: BaseException) -> None:
    # Staging has unwound, including transport and cleanup. Leave application frames
    # and exception objects intact; only detached SDK frames can release their locals.
    package = Path(__file__).resolve().parents[2]
    pending = [failure]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        trace = current.__traceback__
        while trace is not None:
            frame = trace.tb_frame
            if frame.f_globals.get("__name__", "").startswith("openai_agents.") and Path(
                frame.f_code.co_filename
            ).resolve().is_relative_to(package):
                try:
                    frame.clear()
                except RuntimeError:
                    # The public boundary is still executing and owns no payloads.
                    pass
            trace = trace.tb_next
        pending.extend(
            error for error in (current.__cause__, current.__context__) if error is not None
        )


@dataclass(frozen=True)
class SkillBundle:
    """A bounded, explicitly reviewed Classic Skill or lazy directory file manifest.

    Directory metadata is an app assertion, not a claim that files are loaded.
    Only the exact reviewed files are read on selection; no tree scan, dependency
    installation, code execution or implicit source grant occurs. Keep sources
    stable. Each file must retain its digest and contain no filesystem links.
    Keep source files private from executor processes; a reviewed digest does not
    make an already shared source confidential.
    SKILL.md must fit the pinned executor's 8,000 UTF-8 byte prompt limit; move
    longer supporting material into references. All files share a 2 MiB budget.

    Explicit File permissions are unsupported: the executor API cannot preserve
    requested modes at creation. Omit permissions to use executor defaults.
    On Unix, files use 0666 and directories 0777 filtered by the executor umask
    (0644 and 0755 with umask 022). Staging does not apply chmod afterward.
    """

    name: str
    description: str
    _digests: dict[str, str] = field(repr=False)
    _inline: Skill | None = field(default=None, repr=False)
    _directory: Path | None = field(default=None, repr=False)
    dependencies: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _name(self.name)
        files = dict(self._digests)
        if (
            not files
            or "SKILL.md" not in files
            or len(files) > _BUNDLE_FILES
            or len({path.casefold() for path in files}) != len(files)
            or any(
                _bundle_file(path) != path
                or not isinstance(digest, str)
                or re.fullmatch(r"[a-f0-9]{64}", digest) is None
                for path, digest in files.items()
            )
        ):
            raise ValueError("Supply a bounded exact reviewed bundle manifest")
        if (
            not isinstance(self.description, str)
            or not self.description.strip()
            or len(self.description.encode()) > 4096
            or isinstance(self.dependencies, str)
            or len(self.dependencies) > 16
            or any(
                not isinstance(item, str)
                or not item.strip()
                or len(item.encode()) > 256
                or any(ord(char) < 32 for char in item)
                for item in self.dependencies
            )
        ):
            raise ValueError("Supply bounded descriptive bundle metadata")
        if (self._inline is None) == (self._directory is None):
            raise ValueError("Select one inline bundle or explicit directory")
        if self._directory is not None:
            _absolute(self._directory)
        folded = {path.casefold() for path in files}
        if any(other.startswith(path + "/") for path in folded for other in folded):
            raise ValueError("Bundle file paths cannot contain another declared file")
        object.__setattr__(self, "_digests", files)
        object.__setattr__(self, "dependencies", tuple(self.dependencies))

    @classmethod
    def inline(
        cls, skill: Skill, *, reviewed: Mapping[str, str], dependencies: Sequence[str] = ()
    ) -> SkillBundle:
        """Snapshot inline File artifacts; preserve no ambient host file references."""
        result = _validate(partial(cls._inline_bundle, skill, reviewed, dependencies))
        del skill, reviewed, dependencies
        if isinstance(result, Exception):
            raise result
        return result

    @classmethod
    def _inline_bundle(
        cls, skill: Skill, reviewed: Mapping[str, str], dependencies: Sequence[str]
    ) -> SkillBundle:
        if isinstance(dependencies, str):
            raise ValueError("Supply separate descriptive dependency strings")
        result = cls(
            skill.name,
            skill.description,
            dict(reviewed),
            _inline=skill.model_copy(deep=True),
            dependencies=tuple(dependencies),
        )
        result._load_files()
        return result

    @classmethod
    def directory(
        cls,
        directory: Path,
        *,
        name: str,
        description: str,
        reviewed: Mapping[str, str],
        dependencies: Sequence[str] = (),
    ) -> SkillBundle:
        """Lazily read an app-private reviewed manifest through no-link host reads."""
        result = _validate(
            partial(cls._directory_bundle, directory, name, description, reviewed, dependencies)
        )
        del directory, name, description, reviewed, dependencies
        if isinstance(result, Exception):
            raise result
        return result

    @classmethod
    def _directory_bundle(
        cls,
        directory: Path,
        name: str,
        description: str,
        reviewed: Mapping[str, str],
        dependencies: Sequence[str],
    ) -> SkillBundle:
        if isinstance(dependencies, str):
            raise ValueError("Supply separate descriptive dependency strings")
        return cls(
            name,
            description,
            dict(reviewed),
            _directory=_absolute(directory),
            dependencies=tuple(dependencies),
        )

    def _load(self) -> Skill:
        result = _validate(self._load_files)
        del self
        if isinstance(result, Exception):
            raise result
        return result

    def _load_files(self) -> Skill:
        from openai_agents.classic.sandbox.capabilities.skills import Skill
        from openai_agents.classic.sandbox.entries import File

        entries: dict[str, File] = {}
        default_permissions = File(content=b"").permissions
        if self._inline is not None:
            skill = self._inline
            source = {"SKILL.md": skill.content_artifact()}
            for category in ("scripts", "references", "assets"):
                source.update(
                    {
                        f"{category}/{path}": entry
                        for path, entry in getattr(skill, category).items()
                    }
                )
            if set(source) != set(self._digests):
                raise ValueError("Review the exact inline bundle file manifest")
        else:
            if self._directory is None:
                raise ValueError("Supply an inline bundle or explicit source directory")
            source = {}
        remaining = _BUNDLE_BYTES
        for path, digest in self._digests.items():
            _bundle_file(path)
            if self._inline is not None:
                entry = source[path]
                if type(entry) is not File or entry.group is not None or entry.ephemeral:
                    raise ValueError(
                        "Inline bundles require non-ephemeral File artifacts without group changes"
                    )
                if (
                    "permissions" in entry.model_fields_set
                    or entry.permissions != default_permissions
                ):
                    raise ValueError(
                        "Explicit file permissions are unsupported by executor staging"
                    )
                data = entry.content
            else:
                assert self._directory is not None
                loaded = _read(self._directory / path, remaining, optional=False)
                assert loaded is not None
                data = loaded
            remaining -= len(data)
            if remaining < 0 or hashlib.sha256(data).hexdigest() != digest:
                raise ValueError("Bundle size or reviewed digest changed")
            if path == "SKILL.md" and len(data) > _MAIN_PROMPT_BYTES:
                raise ValueError(
                    "SKILL.md exceeds 8,000 UTF-8 bytes; move supporting material into references"
                )
            if (path == "SKILL.md" or path.startswith("references/")) and not _is_utf8(data):
                raise ValueError("Skill text must be UTF-8")
            entries[path] = File(content=data)
        primary = entries.pop("SKILL.md")
        groups: dict[str, dict[str | Path, BaseEntry]] = {
            category: {
                path.removeprefix(category + "/"): entry
                for path, entry in entries.items()
                if path.startswith(category + "/")
            }
            for category in ("scripts", "references", "assets")
        }
        return Skill(
            name=self.name,
            description=self.description,
            content=primary,
            scripts=groups["scripts"],
            references=groups["references"],
            assets=groups["assets"],
        )


@dataclass(frozen=True)
class SkillBundleReceipt:
    """A verified manifest and the executor-relative path used during selected turns.

    Materialization validates in private SDK memory and creates no executor copy.
    Files exist at path only after a selected turn is authorized for release.
    A receipt grants no commands, dependencies or access to a future turn.
    """

    source: str
    path: str
    files: tuple[str, ...]
    dependencies: tuple[str, ...]


@dataclass(frozen=True)
class SkillInput:
    """An exact, application-issued source/name selection.

    Call SkillBundles.select() to obtain a selection from the registry.
    Materialize this source in the live Session before passing the selection,
    optionally alongside text parts, to Session.run(). Selection grants neither
    commands nor another executor. The issuing policy/owner is checked at dispatch.
    """

    name: str
    path: str = field(repr=False)
    _issuer: object = field(repr=False, compare=False)


class SkillBundles:
    """An explicit app-owned registry of reviewed Python bundles.

    Sources such as legacy, admin or plugin are application labels, not authority.
    policy(path) checks current restrictions and entitlements. Only allow and
    explicitly selected hidden sources can materialize. describe exposes metadata
    only; deny exposes nothing. Metadata discovery never claims files are readable.
    Keep sources stable and the executor workspace exclusive during staging and
    selected turns, including cleanup. Do not modify or move SDK skill files.
    Tools with workspace access can read or copy them during an authorized turn.
    Revocation cannot retract copies or conversation history already released.

    The executor, its workspace and all retained processes must belong to one
    trusted principal for their entire lifetime. An owner callback is an SDK
    admission check, not executor isolation: changing it cannot revoke a process's
    filesystem access. Independent principals require fresh, operator-isolated
    executors and private workspaces; a new Session, LocalEnvironment object or
    directory on the same host does not supply that isolation. A change in owner
    or policy can stop the next file write or inference. It cannot recall bytes
    already dispatched. Callbacks read current state and may run repeatedly.
    """

    def __init__(
        self, bundles: Mapping[str, SkillBundle], *, policy: Callable[[str], SkillAccess]
    ) -> None:
        self._bundles = deepcopy(dict(bundles))
        self._policy = policy
        self._issued: WeakValueDictionary[int, SkillInput] = WeakValueDictionary()
        if len(self._bundles) > 32:
            raise ValueError("Supply at most 32 explicit bundle sources")
        seen = set()
        for path, bundle in self._bundles.items():
            parts = path.split("/")
            if (
                len(parts) != 2
                or path != f"{_name(parts[0])}/{_name(bundle.name)}"
                or path.casefold() in seen
            ):
                raise ValueError("Use unique source/name bundle paths")
            seen.add(path.casefold())

    def _access(self, path: str) -> SkillAccess:
        if path not in self._bundles:
            return "deny"
        access = self._policy(path)
        if access not in ("allow", "describe", "hidden", "deny"):
            raise ValueError("Invalid skill access policy")
        return access

    def discover(self) -> list[dict[str, str]]:
        """List visible sources and descriptions without reading any files.

        Discovery has no session. Use the receipt from materialize() to check
        which files the registry delivered to a specific executor.
        """
        return [
            {"source": path, "description": bundle.description}
            for path, bundle in self._bundles.items()
            if self._access(path) in ("allow", "describe")
        ]

    def select(self, name: str, *, path: str | None = None) -> SkillInput:
        """Select by name, requiring the exact source/name path when ambiguous.

        Materialize the source in the selected Session before invocation. The
        result cannot select an arbitrary host/executor file or grant commands.
        """
        _name(name)
        candidates = [
            key
            for key, bundle in self._bundles.items()
            if bundle.name == name
            and (path is None or key == path)
            and self._access(key) in ("allow", "hidden")
        ]
        if len(candidates) != 1:
            raise ValueError("Select one available skill by its exact source/name path")
        selected = SkillInput(name, candidates[0], self)
        self._issued[id(selected)] = selected
        return selected

    async def materialize(
        self, path: str, *, session: Session, owner: Callable[[], str | None]
    ) -> SkillBundleReceipt:
        """Bind a privately validated bundle to the idle session's selected executor.

        Validation uses the private source or SDK memory; no verification bytes are
        copied to the executor. A selected turn rechecks current application
        authority before staging and before each file write. Directory sources
        receive full integrity checks before staging and inference; per-file
        checks only renew the live grant for the reviewed snapshot. It verifies the
        temporary copy outside native discovery roots. Another admission check
        precedes inference. The SDK waits for cleanup before returning a result.
        Dependencies stay descriptive and no tools are granted.

        Trust the executor and every retained process to receive selected files
        for one principal throughout its lifetime. Independent principals need a
        fresh operator-isolated executor and private workspace, not merely a new
        Session or LocalEnvironment object. If cleanup fails or the process exits
        abruptly, discard the workspace before reuse. The SDK cannot revoke
        previously released bytes or process filesystem authority.
        """
        try:
            return await self._stage(path, session=session, owner=owner)
        except BaseException as failure:
            _clear_staging_frames(failure)
            raise

    async def _stage(
        self, path: str, *, session: Session, owner: Callable[[], str | None]
    ) -> SkillBundleReceipt:
        from secrets import token_hex

        from openai_agents.classic.sandbox.entries import File
        from openai_agents.codex._threads import run_sync
        from openai_agents.codex.session import Session

        if not isinstance(session, Session):
            raise TypeError("Supply the live embedded Agents Session")
        principal = owner()
        if not isinstance(principal, str) or not principal.strip():
            raise PermissionError("An authenticated bundle owner is required")

        def check() -> None:
            if owner() != principal or self._access(path) not in ("allow", "hidden"):
                raise PermissionError("The explicit bundle grant is no longer active")

        check()
        # Reject an unavailable executor or active model callback before reading sources.
        session._check_skill_workspace()
        skill = await run_sync(self._bundles[path]._load, preserve_cancellation=True)
        check()
        primary = skill.content_artifact()
        assert isinstance(primary, File)
        files = {"SKILL.md": primary.content}
        for category, entries in (
            ("scripts", skill.scripts),
            ("references", skill.references),
            ("assets", skill.assets),
        ):
            for name, entry in entries.items():
                assert isinstance(entry, File)
                files[f"{category}/{name}"] = entry.content
        relative = ".sdk_skill_" + token_hex(16)
        token = token_hex(32)
        receipt = SkillBundleReceipt(path, relative, tuple(files), self._bundles[path].dependencies)
        binding = _SkillBinding(receipt, skill.name, token, check, self._bundles[path])
        await session._materialize_skill(self, binding, files)
        return receipt


@dataclass(frozen=True)
class _SkillBinding:
    receipt: SkillBundleReceipt
    name: str
    owner: str
    check: Callable[[], None]
    bundle: SkillBundle


@dataclass(frozen=True)
class _SkillTurn:
    parts: tuple[str | SkillInput, ...]

    @classmethod
    def parse(cls, value: object) -> _SkillTurn:
        if isinstance(value, SkillInput):
            parts = (value,)
        elif isinstance(value, Sequence) and not isinstance(value, str):
            parts = tuple(value)
        else:
            raise TypeError("Supply text and application-issued SkillInput parts")
        if not 1 <= len(parts) <= 32 or any(
            not isinstance(part, (str, SkillInput)) for part in parts
        ):
            raise ValueError("Supply one to 32 text or SkillInput parts")
        if not any(
            isinstance(part, SkillInput) or (isinstance(part, str) and part.strip())
            for part in parts
        ):
            from openai_agents.codex.errors import RunError

            raise RunError("Turn input is required", code="invalid_input")
        return cls(parts)

    async def request(
        self, session: Session
    ) -> tuple[list[dict[str, str]], Callable[[bool], Awaitable[None]]]:
        from openai_agents.codex._threads import run_sync

        result: list[dict[str, str]] = []
        bindings: list[tuple[SkillInput, _SkillBinding]] = []
        for part in self.parts:
            if isinstance(part, str):
                result.append({"type": "text", "text": part})
                continue
            registry = part._issuer
            if not isinstance(registry, SkillBundles) or registry._issued.get(id(part)) is not part:
                raise PermissionError("The skill selection was not issued by this registry")
            binding = session._skill_bindings.get((registry, part.path))
            if binding is None or binding.name != part.name:
                raise PermissionError("Materialize the exact selected skill in this live session")
            binding.check()
            await run_sync(binding.bundle._load, preserve_cancellation=True)
            bindings.append((part, binding))
            result.append(
                {
                    "type": "skill",
                    "name": part.name,
                    "directory": binding.receipt.path,
                    "owner": binding.owner,
                }
            )

        def check() -> None:
            if session._callbacks is None or session._closing is not None:
                raise PermissionError("The skill session is no longer live")
            for selection, binding in bindings:
                if session._skill_bindings.get((selection._issuer, selection.path)) is not binding:
                    raise PermissionError("The selected skill binding changed")
                binding.check()

        directories = [b.bundle for _, b in bindings if b.bundle._directory is not None]

        async def authorize(revalidate_sources: bool = True) -> None:
            if directories and revalidate_sources:
                check()
                for bundle in directories:
                    await run_sync(bundle._load, preserve_cancellation=True)
            # Every file release checks the live grant; full reads belong to admission.
            # Source-validation checkpoints also check the grant after their reads.
            check()

        check()
        return result, authorize
