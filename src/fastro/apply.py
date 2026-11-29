"""A repo's tracked files, and a plan's changes made in a directory: copies, writes and deletes, and nothing else."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import os
import shlex
import shutil
import signal
import stat
import subprocess
import tempfile
import time
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO

from fastro.engine.files import file_kind, present, shown, utf8
from fastro.engine.plan import Plan
from fastro.engine.spec import RepoPath
from fastro.tools import require

GITLINK = "160000"
SYMLINK = "120000"
ATTRIBUTES = ".gitattributes"
NAMES = "surrogateescape"
EXPORT_IGNORE = "export-ignore"
EXPORT_SUBST = "export-subst"
EXTRAHEADER = "http.https://github.com/.extraheader"
CHUNK = 1 << 16
LOW_SPEED = 1000
STALL = 60
CONNECT = 30
POLL = 0.05


class RepositoryError(Exception):
    """A directory whose tracked files were asked for isn't a git repository."""


class AttributesError(Exception):
    """git failed to check the attributes of a tree's files. The message says where and what git said."""


class GitError(Exception):
    """A git command fastro ran failed. The message is what git said."""


class TooBig(Exception):
    """A fetch whose objects passed the most fastro lets one take on disk, or a file fastro reads from git that's over
    the most it reads."""


class Stalled(Exception):
    """An SSH fetch whose objects stopped growing for longer than fastro waits."""


class ApplyError(Exception):
    """A change apply refuses to make: outside the target, through a symlink, not one this step may change, at a
    directory or anything else that isn't a regular file, or under a file where a directory should be."""


@dataclass(frozen=True)
class Change:
    """One change to a directory: ``copy`` a source file (the one at ``source``, or at ``path`` when ``source`` is
    empty), ``write`` ``text`` as UTF-8 with its newlines as given, or ``delete`` a file."""

    kind: str
    path: str
    text: str = ""
    source: str = ""


def tracked_files(repo: Path, untracked: bool = False, exported: bool = True) -> tuple[RepoPath, ...]:
    """The files git tracks in ``repo``, sorted by path in code point order, leaving out one deleted from the working
    tree, a path git records as a submodule (``gitlinks``) whatever is in its place and, while ``exported`` holds, one
    ``export-ignore`` marks, as ``git archive`` does (spec 1.7, 2.13). With ``untracked``, the files git doesn't
    track or ignore are listed too, as ``--include-untracked`` asks (1.7). ``repo`` may be a directory inside a work
    tree: the paths are relative to it, and the work tree's own ``.gitattributes`` decide. A path that isn't UTF-8 is
    read as Python reads such a file name, each byte UTF-8 can't decode a lone surrogate, so ``files.shown`` can
    name it.

    One fastro can't check, in a directory it isn't allowed to search, is kept, so whoever reads it says why it can't.

    Raises:
        MissingToolError: ``git`` isn't on ``PATH``.
        RepositoryError: ``repo`` isn't a git repository, or isn't in its work tree.
        AttributesError: git fails to check their attributes.
    """
    git = require("git")
    others = ["--others", "--exclude-standard"] if untracked else []
    listed = subprocess.run([git, "-C", str(repo), "ls-files", "-z", "--cached", *others], capture_output=True)
    if listed.returncode != 0:
        raise RepositoryError(f"{shown(str(repo))} isn't a git repository: {_stderr(listed)}")
    top, prefix = _place(repo)
    listed_names = {name for name in listed.stdout.decode("utf-8", NAMES).split("\0") if name and not name.endswith("/")}
    submodules = gitlinks(repo)
    names = sorted(name for name in listed_names if name not in submodules and _in_working_tree(repo / name))
    if not exported:
        return tuple(RepoPath(name) for name in names)
    directories = sorted({directory for name in names for directory in _above(prefix + name)})
    ignored = _set(Path(top), [*(prefix + name for name in names), *directories], EXPORT_IGNORE)
    return tuple(RepoPath(name) for name in names if ignored.isdisjoint([prefix + name, *_above(prefix + name)]))


def untracked_repos(repo: Path) -> tuple[str, ...]:
    """The untracked directories in ``repo`` that are git repos of their own, which ``git ls-files`` names with a
    trailing ``/`` rather than listing what's in them, relative to ``repo`` and sorted, so ``tracked_files`` with
    ``untracked`` leaves them out, as ``git archive`` would (spec 1.7).

    Raises:
        MissingToolError: ``git`` isn't on ``PATH``.
        RepositoryError: ``repo`` isn't a git repository, or isn't in its work tree.
    """
    git = require("git")
    listed = subprocess.run([git, "-C", str(repo), "ls-files", "-z", "--others", "--exclude-standard"], capture_output=True)
    if listed.returncode != 0:
        raise RepositoryError(f"{shown(str(repo))} isn't a git repository: {_stderr(listed)}")
    names = listed.stdout.decode("utf-8", NAMES).split("\0")
    return tuple(sorted(name.removesuffix("/") for name in names if name.endswith("/")))


def gitlinks(repo: Path) -> frozenset[str]:
    """The paths, relative to ``repo``, that git's index records as a submodule (mode 160000) rather than a file,
    whatever the working tree holds there. During a merge, a path counts only when every stage it has is one.

    Raises:
        MissingToolError: ``git`` isn't on ``PATH``.
        RepositoryError: ``repo`` isn't a git repository, or isn't in its work tree.
    """
    git = require("git")
    listed = subprocess.run([git, "-C", str(repo), "ls-files", "-z", "--stage"], capture_output=True)
    if listed.returncode != 0:
        raise RepositoryError(f"{shown(str(repo))} isn't a git repository: {_stderr(listed)}")
    modes: dict[str, set[str]] = {}
    for entry in filter(None, listed.stdout.decode("utf-8", NAMES).split("\0")):
        stage, name = entry.split("\t", 1)
        modes.setdefault(name, set()).add(stage.split(" ", 1)[0])
    return frozenset(name for name, found in modes.items() if found == {GITLINK})


def export_ignored(top: Path, name: str) -> bool:
    """Whether ``export-ignore`` marks ``name``, or a directory above it checked as ``dir/``, by the
    ``.gitattributes`` files under ``top`` alone (spec 1.7), as ``git archive`` would leave it out.

    Raises:
        MissingToolError: ``git`` isn't on ``PATH``.
        AttributesError: git fails to check its attributes.
    """
    return bool(_set(top, [name, *_above(name)], EXPORT_IGNORE))


def _above(name: str) -> list[str]:
    """Each directory ``name`` sits in, written as ``dir/``, which is how an ``export-ignore`` directory pattern
    matches it."""
    parts = name.split("/")[:-1]
    return [f"{'/'.join(parts[: count + 1])}/" for count in range(len(parts))]


def _place(repo: Path) -> tuple[Path, str]:
    """The top of the work tree ``repo`` sits in, and ``repo``'s path inside it as git writes a prefix (``a/b/``).

    Raises:
        RepositoryError: git says ``repo`` isn't in a work tree, quoting it.
    """
    git = require("git")
    where = subprocess.run([git, "-C", str(repo), "rev-parse", "--show-toplevel", "--show-prefix"], capture_output=True)
    if where.returncode != 0:
        raise RepositoryError(f"{shown(str(repo))} isn't in a git work tree: {_stderr(where)}")
    top, prefix = where.stdout.decode("utf-8", NAMES).split("\n")[:2]
    return Path(top), prefix


def head_commit(repo: Path) -> str | None:
    """The full commit ``HEAD`` names in the work tree ``repo`` sits in, or ``None`` before its first commit.

    Raises:
        MissingToolError: ``git`` isn't on ``PATH``.
        RepositoryError: git says ``repo`` isn't in a work tree.
    """
    _place(repo)
    git = require("git")
    head = subprocess.run([git, "-C", str(repo), "rev-parse", "--verify", "-q", "HEAD"], capture_output=True)
    return head.stdout.decode("ascii", "replace").strip() if head.returncode == 0 else None


def export_subst(repo: Path, files: Iterable[RepoPath]) -> tuple[RepoPath, ...]:
    """Each of ``files`` that git's ``export-subst`` attribute is set on itself, by the ``.gitattributes`` files of
    the work tree ``repo`` sits in (spec 1.7), in the order given.

    Raises:
        MissingToolError: ``git`` isn't on ``PATH``.
        RepositoryError: git says ``repo`` isn't in a work tree.
        AttributesError: git fails to check their attributes.
    """
    given = [path.text for path in files]
    top, prefix = _place(repo)
    marked = _set(top, [prefix + name for name in given], EXPORT_SUBST)
    return tuple(RepoPath(name) for name in given if prefix + name in marked)


def export_subst_in(top: Path, files: Iterable[RepoPath], prefix: str = "") -> tuple[RepoPath, ...]:
    """Each of ``files``, at ``prefix`` under ``top``, that git's ``export-subst`` attribute is set on itself, by the
    ``.gitattributes`` files under ``top`` alone: the ones of a fetched source's commit, kept at their paths in the
    tree it was archived as, with ``prefix`` the ``#SUBDIR`` its files sit in (spec 1.7), in the order given.

    Raises:
        MissingToolError: ``git`` isn't on ``PATH``.
        AttributesError: git fails to check their attributes.
    """
    given = [path.text for path in files]
    marked = _set(top, [prefix + name for name in given], EXPORT_SUBST)
    return tuple(RepoPath(name) for name in given if prefix + name in marked)


def _set(repo: Path, names: Sequence[str], attribute: str) -> set[str]:
    """Which of ``names`` ``attribute`` is set on, by the working tree's ``.gitattributes`` files alone, matched case
    by case as on Linux: never ``core.attributesFile``, the system's attributes, ``$GIT_DIR/info/attributes``, a git
    template's, or a repo the environment's git variables name (spec 1.7).

    Raises:
        AttributesError: git fails to check them.
    """
    if not names:
        return set()
    git = require("git")
    try:
        env = _environment()
    except GitError as error:
        raise AttributesError(f"git can't check the attributes of the files in {shown(str(repo))}: {error}") from None
    with tempfile.TemporaryDirectory(prefix="fastro-attributes-") as empty:
        made = subprocess.run([git, "init", "-q", "--bare", "--template=", empty], capture_output=True, env=env)
        if made.returncode != 0:
            raise _unchecked(repo, made)
        checked = subprocess.run(
            [
                git,
                f"--git-dir={empty}",
                f"--work-tree={repo}",
                "-c",
                f"core.attributesFile={os.devnull}",
                "-c",
                "core.ignoreCase=false",
                "check-attr",
                "-z",
                "--stdin",
                attribute,
            ],
            input=("\0".join(names) + "\0").encode("utf-8", NAMES),
            capture_output=True,
            env=env,
        )
    if checked.returncode != 0:
        raise _unchecked(repo, checked)
    fields = checked.stdout.decode("utf-8", NAMES).split("\0")
    return {fields[index] for index in range(0, len(fields) - 2, 3) if fields[index + 2] == "set"}


def _unchecked(repo: Path, done: subprocess.CompletedProcess[bytes]) -> AttributesError:
    return AttributesError(f"git can't check the attributes of the files in {shown(str(repo))}: {_stderr(done)}")


def _stderr(done: subprocess.CompletedProcess[bytes]) -> str:
    return done.stderr.decode("utf-8", "replace").strip() or f"git exited {done.returncode}"


def _environment(remote: bool = False, token: str | None = None, cwd: Path | None = None, stall: int = STALL) -> dict[str, str]:
    """This process's environment for a git that reads no repo the environment's git variables name and no
    system attributes (spec 1.7). With ``remote``, git never prompts, through a terminal, an askpass program or
    SSH, accepts no new host key, traces nothing, whatever its config says, and, given ``token``, sends it to
    ``https://github.com/`` as a header, set through git's environment config so it's in no argv and no config
    file. Its transfer aborts below ``LOW_SPEED`` bytes a second for ``stall`` seconds, and SSH gives up connecting
    after ``CONNECT`` seconds (spec 1.7). ``cwd`` is where git runs, and no repo is looked for above it, or in it
    unless it's one. A configured ``core.sshCommand`` reaches ssh byte for byte, UTF-8 or not.

    Raises:
        MissingToolError: ``git`` isn't on ``PATH``.
        GitError: git can't list the variables that name a repo.
    """
    git = require("git")
    local = subprocess.run([git, "rev-parse", "--local-env-vars"], capture_output=True)
    if local.returncode != 0:
        raise GitError(f"git can't list the variables that name a repo: {_stderr(local)}")
    unset = {*local.stdout.decode("ascii", "replace").split(), "GIT_ATTR_SOURCE"}
    env = {name: value for name, value in os.environ.items() if name not in unset} | {"GIT_ATTR_NOSYSTEM": "1"}
    if not remote:
        return env
    quiet = {
        "GIT_ASKPASS",
        "SSH_ASKPASS",
        "GIT_CURL_VERBOSE",
        "GIT_SSH",
        "GIT_SSH_COMMAND",
        "GIT_CEILING_DIRECTORIES",
        "GIT_HTTP_LOW_SPEED_LIMIT",
        "GIT_HTTP_LOW_SPEED_TIME",
    }
    env = {name: value for name, value in env.items() if name not in quiet and not name.startswith("GIT_TRACE")}
    env |= {
        "GIT_TRACE2": "0",
        "GIT_TRACE2_EVENT": "0",
        "GIT_TRACE2_PERF": "0",
        "GIT_ASKPASS": "",
        "GIT_TERMINAL_PROMPT": "0",
        "GCM_INTERACTIVE": "never",
    }
    if cwd is not None:
        env["GIT_CEILING_DIRECTORIES"] = os.path.realpath(cwd.parent)
    ssh = os.environ.get("GIT_SSH_COMMAND", "")
    if not ssh:
        configured = subprocess.run(
            [git, "config", "--get", "core.sshCommand"],
            capture_output=True,
            env=env,
            stdin=subprocess.DEVNULL,
            cwd=cwd,
        )
        ssh = os.fsdecode(configured.stdout.strip())
    if not ssh:
        ssh = shlex.quote(os.environ["GIT_SSH"]) if os.environ.get("GIT_SSH") else "ssh"
    env["GIT_SSH_COMMAND"] = f"{ssh} -o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout={CONNECT}"
    settings = {"http.lowSpeedLimit": str(LOW_SPEED), "http.lowSpeedTime": str(stall)}
    if token:
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        settings = {EXTRAHEADER: f"AUTHORIZATION: basic {basic}", **settings}
    env["GIT_CONFIG_COUNT"] = str(len(settings))
    for index, (key, value) in enumerate(settings.items()):
        env |= {f"GIT_CONFIG_KEY_{index}": key, f"GIT_CONFIG_VALUE_{index}": value}
    return env


def _git(arguments: Sequence[str], env: Mapping[str, str], cwd: Path | None = None) -> str:
    """What git prints on stdout for ``arguments``, run with ``env`` in ``cwd`` and nothing on stdin.

    Raises:
        GitError: git exits with an error.
    """
    git = require("git")
    done = subprocess.run([git, *arguments], capture_output=True, env=dict(env), stdin=subprocess.DEVNULL, cwd=cwd)
    if done.returncode != 0:
        raise GitError(_stderr(done))
    return done.stdout.decode("utf-8", "replace")


def remote_refs(url: str, token: str | None, stall: int = STALL) -> dict[str, str]:
    """Each ref the remote at ``url`` lists, by its full name, with the object it names, listed from an empty
    directory so no repo's own config steers it. An annotated tag's commit is under the tag's name plus ``^{}``,
    as ``git ls-remote`` writes it.

    An SSH remote that hasn't listed them within ``stall`` seconds is stopped, with what it started (spec 1.7).

    Raises:
        MissingToolError: ``git`` isn't on ``PATH``.
        GitError: git can't list the remote's refs, or an SSH remote didn't in time.
    """
    git = require("git")
    with tempfile.TemporaryDirectory(prefix="fastro-git-") as empty:
        env = _environment(True, token, Path(empty), stall)
        with subprocess.Popen(
            [git, "ls-remote", "--", url],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=empty,
            start_new_session=True,
        ) as process:
            try:
                listed, said = process.communicate(timeout=stall if url.startswith("ssh://") else None)
            except subprocess.TimeoutExpired:
                _stop(process)
                raise GitError(f"it hadn't finished after {stall} seconds.") from None
            except BaseException:
                _stop(process)
                raise
    if process.returncode != 0:
        raise GitError(said.decode("utf-8", "replace").strip() or f"git exited {process.returncode}")
    lines = listed.decode("utf-8", "replace").splitlines()
    return {name: sha for sha, _, name in (line.partition("\t") for line in lines) if name}


def fetch(url: str, ref: str, token: str | None, repo: Path, most: int, stall: int = STALL) -> str:
    """Fetch ``ref`` from ``url`` alone, one commit deep, into a new bare repo at ``repo``, and give its commit.
    Its objects may take no more than ``most`` bytes on disk, checked while git fetches, stopping it and what it
    started when they don't, and once it's done. Over SSH, it's stopped too when they haven't passed their largest
    total for ``stall`` seconds, counted from when git starts (spec 1.7).

    Raises:
        MissingToolError: ``git`` isn't on ``PATH``.
        GitError: git can't fetch it.
        TooBig: its objects take more than ``most`` bytes.
        Stalled: an SSH fetch's objects stopped growing for ``stall`` seconds.
    """
    env = _environment(True, token, repo.parent, stall)
    _git(["init", "-q", "--bare", "--template=", str(repo)], env, repo.parent)
    git = require("git")
    with tempfile.TemporaryFile() as errors:
        process = subprocess.Popen(
            [
                git,
                f"--git-dir={repo}",
                "-c",
                "maintenance.auto=false",
                "-c",
                "gc.auto=0",
                "fetch",
                "-q",
                "--depth",
                "1",
                "--",
                url,
                ref,
            ],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=errors,
            start_new_session=True,
        )
        watching, largest, grew = url.startswith("ssh://"), 0, time.monotonic()
        try:
            while process.poll() is None:
                size = _size(repo / "objects")
                if size > most:
                    raise TooBig
                if size > largest:
                    largest, grew = size, time.monotonic()
                elif watching and time.monotonic() - grew > stall:
                    raise Stalled
                time.sleep(POLL)
        except BaseException:
            _stop(process)
            raise
        if process.returncode != 0:
            raise GitError(_said(errors, process.returncode))
    if _size(repo / "objects") > most:
        raise TooBig
    return _git([f"--git-dir={repo}", "rev-parse", "--verify", "-q", "FETCH_HEAD^{commit}"], env, repo.parent).strip()


def _stop(process: subprocess.Popen[bytes]) -> None:
    """Kill ``process`` and every process it started in its session, and wait for it."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGKILL)
    process.wait()


def _said(errors: IO[bytes], code: int) -> str:
    errors.seek(0)
    return errors.read().decode("utf-8", "replace").strip() or f"git exited {code}"


def _size(directory: Path) -> int:
    total = 0
    for top, _, files in os.walk(directory):
        for name in files:
            with contextlib.suppress(FileNotFoundError):
                total += os.lstat(os.path.join(top, name)).st_size
    return total


def blob_id(data: bytes) -> str:
    """The id git gives ``data`` as a blob in a SHA-1 repo."""
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def attribute_files(repo: Path, commit: str) -> dict[str, str]:
    """The blob id of each ``.gitattributes`` file in ``commit``'s tree in the bare repo ``repo``, by its path, leaving
    out one that's a symlink, which git doesn't read, and anything at such a path that isn't a file, a submodule among
    them (spec 1.7).

    Raises:
        MissingToolError: ``git`` isn't on ``PATH``.
        GitError: git can't list the tree.
    """
    env = _environment() | {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    git = require("git")
    listed = subprocess.run(
        [git, f"--git-dir={repo}", "ls-tree", "-r", "-z", "--full-tree", commit], capture_output=True, env=env, cwd=repo.parent
    )
    if listed.returncode != 0:
        raise GitError(_stderr(listed))
    found = {}
    for entry in filter(None, listed.stdout.split(b"\0")):
        info, _, name = entry.partition(b"\t")
        mode, kind, sha = info.decode().split(" ")
        path = name.decode("utf-8", NAMES)
        if kind == "blob" and mode != SYMLINK and path.rsplit("/", 1)[-1] == ATTRIBUTES:
            found[path] = sha
    return found


def blob(repo: Path, sha: str, most: int) -> bytes:
    """The blob ``sha`` in the bare repo ``repo``, as long as it's no more than ``most`` bytes, its size asked first.

    Raises:
        MissingToolError: ``git`` isn't on ``PATH``.
        GitError: git can't read it.
        TooBig: it's over ``most`` bytes.
    """
    env = _environment() | {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    git = require("git")
    size = subprocess.run([git, f"--git-dir={repo}", "cat-file", "-s", sha], capture_output=True, env=env, cwd=repo.parent)
    if size.returncode != 0:
        raise GitError(_stderr(size))
    if int(size.stdout) > most:
        raise TooBig
    read = subprocess.run([git, f"--git-dir={repo}", "cat-file", "blob", sha], capture_output=True, env=env, cwd=repo.parent)
    if read.returncode != 0:
        raise GitError(_stderr(read))
    return read.stdout


@contextlib.contextmanager
def archive(repo: Path, commit: str) -> Iterator[Iterator[bytes]]:
    """``git archive --format=tar.gz --prefix=archive/`` of ``commit`` in the bare repo ``repo``, its bytes as git
    writes them, with attributes from the commit alone and none of the user's or the system's git config, so the
    tree is what ``git archive`` on GitHub writes (spec 1.7). git and what it started are stopped when the caller
    raises.

    Raises:
        GitError: git exits with an error, raised as its last bytes are read, before anything after them.
    """
    env = _environment() | {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    git = require("git")
    attributes = f"core.attributesFile={os.devnull}"
    with tempfile.TemporaryFile() as errors:
        process = subprocess.Popen(
            [git, f"--git-dir={repo}", "-c", attributes, "archive", "--format=tar.gz", "--prefix=archive/", commit],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=errors,
            cwd=repo.parent,
            start_new_session=True,
        )
        assert process.stdout is not None
        output = process.stdout

        def pieces() -> Iterator[bytes]:
            yield from iter(lambda: output.read(CHUNK), b"")
            if process.wait() != 0:
                raise GitError(_said(errors, process.returncode))

        try:
            yield pieces()
        except BaseException:
            _stop(process)
            raise
        finally:
            output.close()
            process.wait()


def _in_working_tree(path: Path) -> bool:
    try:
        return present(path)
    except OSError:
        return True


def changes(plan: Plan, rendered: Mapping[str, str]) -> list[Change]:
    """The changes ``plan`` makes: a copy for each ``copy`` op, a write of ``rendered`` text for each ``render`` op,
    and a delete for each ``delete`` op, in the plan's order. A ``skip`` changes nothing."""
    found = []
    for op in plan.ops:
        if op.op == "copy":
            found.append(Change("copy", op.path))
        elif op.op == "render":
            found.append(Change("write", op.path, rendered[op.path]))
        elif op.op == "delete":
            found.append(Change("delete", op.path))
    return found


def check(
    found: Iterable[Change], source: Path, target: Path, only: Collection[str] | None = None
) -> list[tuple[Change, Path, Path | None]]:
    """Each change with where it lands in ``target`` and, for a copy, the file it copies from ``source``, once every
    one is known to be allowed. Nothing is changed.

    A path, and the file a copy reads from, must be UTF-8. A path must stay inside ``target`` once resolved, and no
    part of it there, nor of a copied file in ``source``, may be a symlink, and a copied file must be a regular file
    there. In ``target``, no part of the way to it may be a file, and what's already at it must be a regular file. A
    copy can't land on the file it copies from. With ``only``, each change's path must be one of them.

    Raises:
        ApplyError: a change breaks one of those rules.
    """
    checked = []
    for change in found:
        if odd := next((name for name in (change.path, change.source or change.path) if not utf8(name)), None):
            raise ApplyError(
                f"{shown(odd, quoted=True)} is at a path that isn't UTF-8, which no source can carry, so nothing was "
                "changed. Rename it to a path that's UTF-8."
            )
        if only is not None and change.path not in only:
            raise ApplyError(f"{shown(change.path, quoted=True)} isn't a file this step may change, so nothing was changed.")
        destination = _inside(target, change.path, "the target")
        _regular_or_absent(target, destination, change.path)
        origin = None
        if change.kind == "copy":
            origin = _inside(source, change.source or change.path, "the source")
            _regular_source(origin, change.source or change.path)
            if same_file(origin, destination):
                raise ApplyError(
                    f"{shown(change.path, quoted=True)} is the file it would be copied from, so nothing was changed."
                )
        checked.append((change, destination, origin))
    return checked


def apply(
    found: Iterable[Change], source: Path, target: Path, only: Collection[str] | None = None, keep_mode: bool = False
) -> None:
    """Make each change in ``target``, copying from ``source``, once :func:`check` has allowed every one. A file a
    change writes over is replaced by a new one, so nothing is written through a hard link. With ``keep_mode``, the
    new file keeps the mode of the one it replaces (spec 3); otherwise a copy takes its source's mode and a write the
    default.

    Raises:
        ApplyError: a change isn't allowed. Nothing has been changed.
    """
    for change, destination, origin in check(found, source, target, only):
        if change.kind == "delete":
            if file_kind(destination) is not None:
                destination.unlink()
            continue
        destination.parent.mkdir(parents=True, exist_ok=True)
        mode = None
        if file_kind(destination) is not None:
            mode = destination.stat().st_mode
            destination.unlink()
        if origin is not None:
            shutil.copyfile(origin, destination)
            shutil.copymode(origin, destination)
        else:
            destination.write_bytes(change.text.encode("utf-8"))
        if keep_mode and mode is not None:
            destination.chmod(stat.S_IMODE(mode))


def same_file(one: Path, other: Path) -> bool:
    """Whether ``one`` and ``other`` are one file as the file system sees it, however each is spelled: a path that
    differs only in case on a file system that ignores case, or one reached through a symlink."""
    try:
        return os.path.samefile(one, other)
    except OSError:
        return False


def _regular_source(origin: Path, path: str) -> None:
    """Refuse a copy whose file in the source is a directory or anything else that isn't a regular file."""
    kind = file_kind(origin)
    if kind == "directory":
        raise ApplyError(f"{shown(path, quoted=True)} is a directory in the source, so nothing was changed.")
    if kind != "file":
        raise ApplyError(f"{shown(path, quoted=True)} isn't a regular file in the source, so nothing was changed.")


def _regular_or_absent(target: Path, destination: Path, path: str) -> None:
    """Refuse a change whose way in ``target`` passes through a file, or whose path holds anything but a regular
    file."""
    base = target.resolve()
    current = base
    for part in destination.relative_to(base).parts[:-1]:
        current = current / part
        if file_kind(current) not in (None, "directory"):
            reached = current.relative_to(base).as_posix()
            raise ApplyError(
                f"{shown(reached, quoted=True)} is a file in the target where a directory should be, so nothing was changed."
            )
    kind = file_kind(destination)
    if kind == "directory":
        raise ApplyError(f"{shown(path, quoted=True)} is a directory in the target, so nothing was changed.")
    if kind not in (None, "file"):
        raise ApplyError(f"{shown(path, quoted=True)} isn't a regular file in the target, so nothing was changed.")


def _inside(root: Path, path: str, where: str) -> Path:
    """``root / path``, once it's known to stay inside ``root`` with no symlink on the way."""
    base = root.resolve()
    joined = Path(os.path.normpath(base / path))
    if not joined.is_relative_to(base) or joined == base:
        raise ApplyError(f"{shown(path, quoted=True)} resolves outside {where}, so nothing was changed.")
    current = base
    for part in joined.relative_to(base).parts:
        current = current / part
        if file_kind(current, follow=False) == "symlink":
            reached = current.relative_to(base).as_posix()
            raise ApplyError(
                f"{shown(reached, quoted=True)} is a symlink in {where}, and apply doesn't follow one, so nothing was changed."
            )
    return joined
