"""``fastro new NAME [DIR]`` (spec 1.7, 3, 4, 8): a project written from a source and a selection, the summary and
"Next:" after it, and each refusal with its exit code before anything is written."""

import json
import os
import shutil
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import NoReturn

import pytest
from packaging.version import Version
from typer.testing import CliRunner, Result

from fastro import cli
from fastro.apply import RepositoryError
from fastro.engine import lock
from fastro.engine.files import shown
from fastro.sources import NotFound, Source, Tree, open_gh, open_path, parse
from fastro.tools import NotInstalled

MINI = Path(__file__).parent / "fixtures" / "blueprints" / "mini"
NOT_UTF8_SOURCE = "isn't UTF-8, and a source's path, OWNER/REPO, URL, REF and #SUBDIR must be (1.7, 8). Name it in UTF-8."
PRESETS_KEY = 'requires_fastro = ">=0.1.0.dev0"\n'


def _git(root: Path, *arguments: str) -> str:
    return subprocess.run(["git", "-C", str(root), *arguments], check=True, capture_output=True, text=True).stdout


def _commit(root: Path) -> str:
    _git(root, "init", "-q")
    _git(root, "add", "-A", "-f")
    _git(root, "-c", "user.email=a@b", "-c", "user.name=a", "commit", "-qm", "x")
    return _git(root, "rev-parse", "HEAD").strip()


@pytest.fixture
def mini(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """mini as a committed git repo at ``blueprints/mini``, with the current directory an empty ``work`` beside it."""
    root = tmp_path / "blueprints" / "mini"
    shutil.copytree(MINI, root)
    _commit(root)
    (tmp_path / "work").mkdir()
    monkeypatch.chdir(tmp_path / "work")
    monkeypatch.delenv("FASTRO_BLUEPRINT", raising=False)
    return root


def _new(*arguments: str, environ: Mapping[str, str] | None = None) -> Result:
    result = CliRunner().invoke(cli.app, ["new", *arguments], env=dict(environ or {}))
    assert result.exception is None or isinstance(result.exception, SystemExit), result.exception
    return result


def _files(root: Path) -> list[str]:
    return sorted(path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file())


def _edit(root: Path, old: str, new: str) -> None:
    catalog = root / "blueprint.toml"
    catalog.write_text(catalog.read_text().replace(old, new, 1))
    _git(root, "-c", "user.email=a@b", "-c", "user.name=a", "commit", "-qam", "edit")


def test_new_writes_the_project_into_a_directory_named_for_it_and_prints_the_summary_and_next(mini: Path) -> None:
    result = _new("acme", "--from", "../blueprints/mini", "--template", "minimal")

    assert result.exit_code == 0, result.output
    written = _files(Path("acme"))
    assert {"fastro.toml", ".fastro/lock.toml", ".fastro/blueprint.toml"} <= set(written)
    assert result.stdout == (
        f"acme  (mini 0.1.0)\n  features  accounts\nwrote {len(written)} files in ./acme\n\nNext:\n  cd acme\n"
    )
    assert result.stderr == ""


def test_new_writes_into_the_directory_given_and_says_so(mini: Path) -> None:
    result = _new("acme", "../out/here", "--from", "../blueprints/mini", "--template", "minimal")

    assert result.exit_code == 0, result.output
    assert (Path("../out/here") / "fastro.toml").is_file()
    assert result.stdout.endswith("files in ../out/here\n\nNext:\n  cd ../out/here\n")


def test_the_selection_flags_shape_what_fastro_toml_records_and_the_summary_shows(mini: Path) -> None:
    result = _new(
        "acme",
        "--from",
        "../blueprints/mini",
        "--template",
        "minimal",
        "--with",
        "cache",
        "--with",
        "billing",
        "-o",
        "billing.provider=paddle",
        "--option",
        "cache.backend=memory",
    )

    assert result.exit_code == 0, result.output
    assert Path("acme/fastro.toml").read_text() == (
        'blueprint = { name = "mini", version = "0.1.0" }\nfeatures = ["accounts", "billing", "cache"]\n\n'
        '[project]\nname = "acme"\n\n[options]\n"billing.provider" = "paddle"\n"cache.backend" = "memory"\n'
    )
    assert result.stdout.startswith(
        "acme  (mini 0.1.0)\n  features  accounts billing cache\n  options   billing.provider=paddle cache.backend=memory\n"
    )


def test_a_feature_another_needs_is_added_and_the_summary_says_why(mini: Path) -> None:
    _edit(mini, "minimal = [", 'lean = ["admin"]\nminimal = [')

    result = _new("acme", "--from", "../blueprints/mini", "--template", "lean")

    assert result.exit_code == 0, result.output
    assert 'features = ["admin"]\n' in Path("acme/fastro.toml").read_text()
    assert result.stdout.startswith("acme  (mini 0.1.0)\n  features  accounts admin\n  added     accounts (needed by admin)\n")
    assert lock.load(".fastro/lock.toml", Path("acme/.fastro/lock.toml").read_text()).features == ("accounts", "admin")


def test_without_takes_a_preset_s_feature_away(mini: Path) -> None:
    result = _new("acme", "--from", "../blueprints/mini", "--template", "full", "--without", "tasks", "--without", "cache")

    assert result.exit_code == 0, result.output
    assert 'features = ["accounts", "billing", "admin"]\n' in Path("acme/fastro.toml").read_text()


def test_preset_is_an_alias_of_template_and_records_the_same_features(mini: Path) -> None:
    assert _new("one", "--from", "../blueprints/mini", "--template", "full").exit_code == 0
    assert _new("two", "--from", "../blueprints/mini", "--preset", "full").exit_code == 0

    assert Path("one/fastro.toml").read_text().replace("one", "two") == Path("two/fastro.toml").read_text()
    assert "--preset" not in _new("--help").stdout


def test_the_default_preset_is_standard_when_the_catalog_has_one(mini: Path) -> None:
    _edit(mini, "minimal = [", 'standard = ["cache"]\nminimal = [')

    result = _new("acme", "--from", "../blueprints/mini")

    assert result.exit_code == 0, result.output
    assert 'features = ["cache"]\n' in Path("acme/fastro.toml").read_text()


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ((), "error: fastro new needs NAME, the project's name: fastro new NAME.\n"),
        (
            ("acme!", "--template", "minimal"),
            "error: 'acme!' isn't a project name: use letters, digits, '.', '_' and '-', starting and ending with a "
            "letter or digit, as PEP 508 says.\n",
        ),
        (
            ("acme",),
            "error: mini has no standard preset, so fastro new needs --template. Its presets: minimal, full.\n",
        ),
        (("acme", "--template", "huge"), "error: 'huge' isn't a preset of mini. Its presets: minimal, full.\n"),
        (("acme", "--template", "full", "--preset", "full"), "error: --template and --preset are one flag. Pass it once.\n"),
        (
            ("acme", "--template", "minimal", "--with", "cach"),
            "error: 'cach' isn't a feature of this catalog. Did you mean 'cache'?\n",
        ),
        (
            ("acme", "--template", "minimal", "--without", "nope"),
            "error: 'nope' isn't a feature of this catalog. The features are accounts, billing, cache, tasks, admin.\n",
        ),
        (
            ("acme", "--template", "full", "--without", "accounts"),
            "error: billing and admin need accounts, so --without accounts can't leave it out. Leave them out too, or "
            "keep accounts.\n",
        ),
        (
            ("acme", "--template", "minimal", "--with", "admin", "--without", "accounts"),
            "error: admin needs accounts, so --without accounts can't leave it out. Leave it out too, or keep accounts.\n",
        ),
        (
            ("acme", "--template", "minimal", "-o", "cache.backend=redis"),
            "error: -o cache.backend=redis sets an option of cache, which this selection doesn't include. Add --with "
            "cache, or leave the option out.\n",
        ),
        (
            ("acme", "--template", "full", "-o", "cache.backend=disk"),
            "error: 'disk' isn't a choice of cache.backend. The choices are memory, redis.\n",
        ),
        (
            ("acme", "--template", "full", "-o", "cache.backend"),
            "error: -o takes feature.option=value, and 'cache.backend' isn't that.\n",
        ),
        (
            ("acme", "--template", "full", "-o", ".backend=x"),
            "error: -o takes feature.option=value, and '.backend=x' isn't that.\n",
        ),
        (
            ("acme", "--template", "full", "-o", "cache.=x"),
            "error: -o takes feature.option=value, and 'cache.=x' isn't that.\n",
        ),
        (
            ("acme", "--template", "full", "-o", "cache.backend=redis", "-o", "cache.backend=memory"),
            "error: -o cache.backend is given twice.\n",
        ),
        (
            ("acme", "--template", "full", "-o", "cache.backend=redis", "--option", "cache.backend=redis"),
            "error: -o cache.backend is given twice.\n",
        ),
        (
            (
                "acme",
                "--template",
                "minimal",
                "--with",
                "billing",
                "--with",
                "cache",
                "--without",
                "tasks",
                "--without",
                "cache",
            ),
            "error: --with cache and --without cache ask for opposite things. Pass one of them.\n",
        ),
        (
            ("acme", "--template", "minimal", "--with", "caf\udce9", "--without", "caf\udce9"),
            "error: --with caf\\xe9 and --without caf\\xe9 ask for opposite things. Pass one of them.\n",
        ),
        (
            ("acme", "--template", "minimal", "--with", "cach\udce9"),
            "error: 'cach\\xe9' isn't a feature of this catalog. Did you mean 'cache'?\n",
        ),
        (
            ("acme", "--template", "minimal", "--without", "zz\udce9"),
            "error: 'zz\\xe9' isn't a feature of this catalog. The features are accounts, billing, cache, tasks, admin.\n",
        ),
        (
            ("acme", "--template", "full", "-o", "zz\udce9.backend=redis"),
            "error: 'zz\\xe9' isn't a feature of this catalog. The features are accounts, billing, cache, tasks, admin.\n",
        ),
        (
            ("acme", "--template", "full", "-o", "cache.zz\udce9=redis"),
            "error: 'cache.zz\\xe9' isn't an option of cache. The options of cache are backend.\n",
        ),
        (
            ("acme", "--template", "full", "-o", "cache.backend=dis\udce9"),
            "error: 'dis\\xe9' isn't a choice of cache.backend. The choices are memory, redis.\n",
        ),
    ],
    ids=[
        "no-name",
        "bad-name",
        "no-default-preset",
        "unknown-preset",
        "both-preset-flags",
        "unknown-with",
        "unknown-without",
        "without-required",
        "without-required-once",
        "option-unselected",
        "bad-choice",
        "bad-option-form",
        "no-feature",
        "no-option",
        "option-twice",
        "option-twice-same-value-long-flag",
        "with-and-without",
        "with-and-without-not-utf-8",
        "unknown-with-not-utf-8",
        "unknown-without-not-utf-8",
        "unknown-option-feature-not-utf-8",
        "unknown-option-not-utf-8",
        "bad-choice-not-utf-8",
    ],
)
def test_a_usage_error_exits_2_and_writes_nothing(mini: Path, arguments: tuple[str, ...], message: str) -> None:
    result = _new(*arguments, "--from", "../blueprints/mini")

    assert (result.exit_code, result.stderr) == (2, message)
    assert os.listdir(".") == []


def test_a_target_holding_files_new_would_write_is_refused_naming_them_and_force_replaces_them(mini: Path) -> None:
    Path("acme").mkdir()
    Path("acme/fastro.toml").write_text("mine\n")
    Path("acme/notes.txt").write_text("mine\n")

    refused = _new("acme", "--from", "../blueprints/mini", "--template", "minimal")

    assert refused.exit_code == 1
    assert refused.stderr == (
        "error: acme isn't empty, and fastro new would write over fastro.toml there, so nothing was written. Name an "
        "empty directory, or pass --force to replace it.\n"
    )
    assert _files(Path("acme")) == ["fastro.toml", "notes.txt"]

    forced = _new("acme", "--from", "../blueprints/mini", "--template", "minimal", "--force")

    assert forced.exit_code == 0, forced.output
    assert "\nreplaced  fastro.toml\n\nNext:\n  cd acme\n" in forced.stdout
    assert Path("acme/notes.txt").read_text() == "mine\n"


def test_a_catalog_with_a_problem_is_reported_and_exits_1(mini: Path) -> None:
    _edit(mini, 'name = "mini"', 'name = "mini"\nbogus = 1')

    result = _new("acme", "--from", "../blueprints/mini", "--template", "minimal")

    assert result.exit_code == 1
    assert "bogus" in result.stderr
    assert not Path("acme").exists()


def test_a_catalog_for_another_fastro_exits_3(mini: Path) -> None:
    _edit(mini, PRESETS_KEY, 'requires_fastro = ">=99"\n')

    result = _new("acme", "--from", "../blueprints/mini", "--template", "minimal")

    assert result.exit_code == 3
    assert ">=99" in result.stderr
    assert not Path("acme").exists()


def test_a_path_source_that_doesn_t_exist_is_a_usage_error(mini: Path) -> None:
    result = _new("acme", "--from", "./caf\u00e9", "--template", "minimal")

    assert (result.exit_code, result.stderr) == (2, "error: caf\u00e9 doesn't exist. Pass a blueprint repo's directory.\n")


def test_the_lock_records_a_path_source_relative_to_the_project_with_its_subdir_and_commit(tmp_path: Path, mini: Path) -> None:
    repo = tmp_path / "repo"
    shutil.copytree(MINI, repo / "bp")
    commit = _commit(repo)

    assert _new("acme", "--from", "../repo#bp", "--template", "minimal").exit_code == 0
    assert _new("other", "nested/other", "--from", "../blueprints/mini", "--template", "minimal").exit_code == 0

    first = lock.load(".fastro/lock.toml", Path("acme/.fastro/lock.toml").read_text()).blueprint
    second = lock.load(".fastro/lock.toml", Path("nested/other/.fastro/lock.toml").read_text()).blueprint
    assert (first.source, first.commit, first.version) == ("../../repo#bp", commit, Version("0.1.0"))
    assert (second.source, second.commit) == ("../../../blueprints/mini", _git(mini, "rev-parse", "HEAD").strip())


def test_a_git_work_tree_source_is_checked_for_export_subst_by_the_attributes_of_its_whole_work_tree(
    tmp_path: Path, mini: Path
) -> None:
    repo = tmp_path / "repo"
    shutil.copytree(MINI, repo / "bp")
    (repo / ".gitattributes").write_text("bp/backend/src/app.py export-subst\n")
    _commit(repo)

    result = _new("acme", "--from", "../repo#bp", "--template", "minimal")

    assert result.exit_code == 1
    assert result.stderr.startswith("error: backend/src/app.py has git's export-subst attribute set")


def test_include_untracked_adds_a_file_git_doesn_t_track(mini: Path) -> None:
    (mini / "backend" / "src" / "draft.py").write_text("x = 1\n")

    assert _new("plain", "--from", "../blueprints/mini", "--template", "minimal").exit_code == 0
    assert _new("draft", "--from", "../blueprints/mini", "--template", "minimal", "--include-untracked").exit_code == 0

    assert not Path("plain/backend/src/draft.py").exists()
    assert Path("draft/backend/src/draft.py").read_text() == "x = 1\n"


def test_a_source_that_isn_t_a_git_work_tree_applies_no_attributes(tmp_path: Path, mini: Path) -> None:
    plain = tmp_path / "plain"
    shutil.copytree(MINI, plain)
    (plain / ".gitattributes").write_text("backend/src/app.py export-subst\n")

    result = _new("acme", "--from", str(plain), "--template", "minimal", environ={"PATH": ""})

    assert result.exit_code == 0, result.output
    assert Path("acme/backend/src/app.py").read_bytes() == (MINI / "backend" / "src" / "app.py").read_bytes()


def test_offline_with_an_empty_cache_is_a_fetch_failure_that_exits_3(tmp_path: Path, mini: Path) -> None:
    result = _new(
        "acme",
        "--from",
        "gh:acme/mini@v0.1.0",
        "--template",
        "minimal",
        "--offline",
        environ={"FASTRO_CACHE_DIR": str(tmp_path / "cache")},
    )

    assert result.exit_code == 3
    assert "gh:acme/mini@v0.1.0 isn't in the cache, and --offline fetches nothing." in result.stderr
    assert not Path("acme").exists()


def _cached(repo: Path, cache: Path, source: str = "gh:acme/mini@v0.1.0") -> str:
    """``repo``'s HEAD archived as GitHub builds a tarball and put in ``cache`` as ``gh:acme/mini@v0.1.0``."""
    commit = _git(repo, "rev-parse", "HEAD").strip()
    tarball = subprocess.run(
        ["git", "-C", str(repo), "archive", "--format=tar.gz", f"--prefix=mini-{commit}/", "HEAD"],
        check=True,
        capture_output=True,
    ).stdout
    api = "https://api.github.com/repos/acme/mini"
    listed = []
    answers = {f"{api}/commits/v0.1.0": commit.encode(), f"{api}/tarball/{commit}": tarball}
    for line in _git(repo, "ls-tree", "-r", "-t", "HEAD").splitlines():
        info, path = line.split("\t")
        mode, kind, sha = info.split()
        listed.append({"path": path, "mode": mode, "type": kind, "sha": sha})
        if kind == "blob":
            answers[f"{api}/contents/{path}?ref={commit}"] = _git(repo, "show", f"HEAD:{path}").encode()
    answers[f"{api}/git/trees/{commit}?recursive=1"] = json.dumps({"tree": listed, "truncated": False}).encode()

    def fetch(url: str, headers: Mapping[str, str], limit: int | None = None) -> bytes:
        if url not in answers:
            raise NotFound(f"{url} answered 404 Not Found", 404)
        return answers[url]

    open_gh(parse(source), Version("0.1.0.dev1"), cache, fetch=fetch, environ={})
    return commit


def test_a_gh_source_is_written_from_the_cache_and_recorded_with_the_ref_it_resolved_to(tmp_path: Path, mini: Path) -> None:
    commit = _cached(mini, tmp_path / "cache")

    result = _new(
        "acme",
        "--from",
        "gh:acme/mini@v0.1.0",
        "--template",
        "minimal",
        "--offline",
        environ={"FASTRO_CACHE_DIR": str(tmp_path / "cache")},
    )

    assert result.exit_code == 0, result.output
    locked = lock.load(".fastro/lock.toml", Path("acme/.fastro/lock.toml").read_text()).blueprint
    assert (locked.source, locked.commit) == ("gh:acme/mini@v0.1.0", commit)


def test_a_gh_source_s_subdir_is_checked_for_export_subst_by_the_attributes_of_its_whole_tree(
    tmp_path: Path, mini: Path
) -> None:
    repo = tmp_path / "repo"
    shutil.copytree(MINI, repo / "bp")
    (repo / ".gitattributes").write_text("bp/backend/src/app.py export-subst\n")
    _commit(repo)
    _cached(repo, tmp_path / "cache", "gh:acme/mini@v0.1.0#bp")

    result = _new(
        "acme",
        "--from",
        "gh:acme/mini@v0.1.0#bp",
        "--template",
        "minimal",
        "--offline",
        environ={"FASTRO_CACHE_DIR": str(tmp_path / "cache")},
    )

    assert result.exit_code == 1
    assert result.stderr.startswith("error: backend/src/app.py has git's export-subst attribute set")
    assert not Path("acme").exists()


def test_a_git_source_is_opened_from_the_cache_and_recorded_with_the_ref_it_resolved_to(
    mini: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commit = _git(mini, "rev-parse", "HEAD").strip()
    asked: list[tuple[str, bool]] = []

    def opened(source: Source, tool: Version, cache: Path, offline: bool = False) -> Tree:
        asked.append((source.location, offline))
        return replace(open_path(parse(str(mini))), ref="v0.1.0", commit=commit)

    monkeypatch.setattr("fastro.commands.new.open_git", opened)

    result = _new("acme", "--from", "git+ssh://git@example.com/acme/mini.git", "--template", "minimal", "--offline")

    assert result.exit_code == 0, result.output
    assert asked == [("git+ssh://git@example.com/acme/mini.git", True)]
    locked = lock.load(".fastro/lock.toml", Path("acme/.fastro/lock.toml").read_text()).blueprint
    assert (locked.source, locked.commit) == ("git+ssh://git@example.com/acme/mini.git@v0.1.0", commit)


def test_the_help_names_each_source_form_with_its_optional_ref(mini: Path) -> None:
    help_text = " ".join(_new("--help").stdout.replace("│", " ").split())

    assert "gh:OWNER/REPO or git+URL, each with an optional @REF" in help_text
    assert "NAME" in help_text and "DIR" in help_text


@pytest.mark.parametrize(
    ("given", "message"),
    [
        (
            "../blueprints/mini#caf\udce9",
            f"'../blueprints/mini#caf\\xe9' {NOT_UTF8_SOURCE}",
        ),
        (
            "git+https://h/p\udce9@",
            "'git+https://h/p\\xe9@' isn't a source: a ref follows @. Name one, or leave out the @.",
        ),
        (
            "caf\udce9",
            "'caf\\xe9' isn't a source: write a path (absolute, ./ or ../), gh:OWNER/REPO[@REF], git+ssh://… or "
            "git+https://…, or a registry name, then an optional #SUBDIR.",
        ),
        (
            "gh:ac\udce9me/mini",
            "'gh:ac\\xe9me/mini' isn't a source: write a path (absolute, ./ or ../), gh:OWNER/REPO[@REF], git+ssh://… or "
            "git+https://…, or a registry name, then an optional #SUBDIR.",
        ),
    ],
    ids=["subdir-not-utf-8", "empty-ref", "not-a-source", "gh-repo"],
)
def test_a_source_given_with_bytes_that_aren_t_utf_8_is_named_with_escapes(mini: Path, given: str, message: str) -> None:
    result = _new("acme", "--from", given, "--template", "minimal")

    assert (result.exit_code, result.stderr) == (2, f"error: {message}\n")


def test_an_empty_dir_is_a_usage_error(mini: Path) -> None:
    result = _new("acme", "", "--from", "../blueprints/mini", "--template", "minimal")

    assert (result.exit_code, result.stderr) == (
        2,
        "error: DIR is empty. Name a directory, or leave DIR out to write into ./NAME.\n",
    )


def test_git_missing_for_a_work_tree_source_exits_3(mini: Path) -> None:
    result = _new("acme", "--from", "../blueprints/mini", "--template", "minimal", environ={"PATH": ""})

    assert result.exit_code == 3
    assert "git" in result.stderr
    assert not Path("acme").exists()


@pytest.mark.parametrize("where", ["fastro.sync.installed_version", "fastro.commands.new.installed_version"])
def test_a_fastro_whose_version_can_t_be_found_exits_3(
    tmp_path: Path, mini: Path, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    def missing() -> Version:
        raise NotInstalled("fastro's own version can't be found. Reinstall it.")

    monkeypatch.setattr(where, missing)
    source = "../blueprints/mini" if where.startswith("fastro.sync") else "gh:acme/mini@v0.1.0"

    result = _new("acme", "--from", source, "--template", "minimal", environ={"FASTRO_CACHE_DIR": str(tmp_path / "c")})

    assert (result.exit_code, result.stderr) == (3, "error: fastro's own version can't be found. Reinstall it.\n")


def test_a_target_fastro_can_t_write_exits_3_naming_it(mini: Path) -> None:
    Path("locked").mkdir()
    Path("locked").chmod(0o500)
    try:
        result = _new("acme", "locked/acme", "--from", "../blueprints/mini", "--template", "minimal")
    finally:
        Path("locked").chmod(0o700)

    assert result.exit_code == 3
    assert result.stderr.startswith("error: ") and result.stderr.endswith(
        "locked/acme: Permission denied. Fix that, then run fastro new again.\n"
    )


def test_the_summary_lists_options_in_catalog_order_each_addition_with_its_cause_and_a_cd_that_pastes(
    tmp_path: Path, mini: Path
) -> None:
    _edit(mini, "minimal = [", 'lean = ["admin", "tasks"]\nminimal = [')
    _edit(mini, "[features.tasks]\n", '[features.tasks]\nrequires = ["cache"]\n')

    spaced = _new("acme", "my acme", "--from", "../blueprints/mini", "--template", "lean", "-o", "cache.backend=redis")
    absolute = _new(
        "acme",
        str(tmp_path / "abs"),
        "--from",
        "../blueprints/mini",
        "--template",
        "full",
        "-o",
        "cache.backend=redis",
        "-o",
        "billing.provider=paddle",
    )

    assert spaced.exit_code == 0, spaced.output
    assert spaced.stdout.startswith(
        "acme  (mini 0.1.0)\n  features  accounts cache tasks admin\n"
        "  added     accounts (needed by admin), cache (needed by tasks)\n  options   cache.backend=redis\n"
    )
    assert "files in ./my acme\n\nNext:\n  cd 'my acme'\n" in spaced.stdout
    assert "  options   billing.provider=paddle cache.backend=redis\n" in absolute.stdout
    assert f"files in {tmp_path / 'abs'}\n\nNext:\n  cd {tmp_path / 'abs'}\n" in absolute.stdout


def test_git_missing_for_a_fetched_source_s_attributes_exits_3(tmp_path: Path, mini: Path) -> None:
    _cached(mini, tmp_path / "cache")

    result = _new(
        "acme",
        "--from",
        "gh:acme/mini@v0.1.0",
        "--template",
        "minimal",
        "--offline",
        environ={"FASTRO_CACHE_DIR": str(tmp_path / "cache"), "PATH": ""},
    )

    assert result.exit_code == 3
    assert "git" in result.stderr
    assert not Path("acme").exists()


def test_a_submodule_named_env_in_a_work_tree_source_s_subdir_doesn_t_count_and_isn_t_written(
    tmp_path: Path, mini: Path
) -> None:
    repo = tmp_path / "repo"
    shutil.copytree(MINI, repo / "bp")
    _git(repo, "init", "-q")
    _git(repo, "add", "-A", "-f")
    _git(repo, "update-index", "--add", "--cacheinfo", f"160000,{'e' * 40},bp/vendor/.env")
    _git(repo, "-c", "user.email=a@b", "-c", "user.name=a", "commit", "-qm", "x")

    result = _new("acme", "--from", "../repo#bp", "--template", "minimal")

    assert (result.exit_code, result.stderr) == (0, "")
    assert not Path("acme/vendor").exists()


def test_a_gh_source_cached_through_a_symlink_is_written_with_or_without_a_subdir(tmp_path: Path, mini: Path) -> None:
    repo = tmp_path / "repo"
    shutil.copytree(MINI, repo / "bp")
    _commit(repo)
    (tmp_path / "real").mkdir()
    (tmp_path / "linked").symlink_to(tmp_path / "real")
    _cached(repo, tmp_path / "linked", "gh:acme/mini@v0.1.0#bp")

    tree = open_gh(parse("gh:acme/mini@v0.1.0#bp"), Version("0.1.0.dev1"), tmp_path / "linked", offline=True, environ={})
    result = _new(
        "acme",
        "--from",
        "gh:acme/mini@v0.1.0#bp",
        "--template",
        "minimal",
        "--offline",
        environ={"FASTRO_CACHE_DIR": str(tmp_path / "linked")},
    )

    assert tree.top == tree.root.parent and tree.top == tree.top.resolve()
    assert result.exit_code == 0, result.output


@pytest.mark.parametrize("name", [".bp", "..bp"])
def test_a_dot_named_source_is_recorded_so_the_lock_reads_back(mini: Path, name: str) -> None:
    shutil.copytree(MINI, Path(name))

    result = _new("acme", ".", "--from", f"./{name}", "--template", "minimal", "--force")

    assert result.exit_code == 0, result.output
    assert lock.load(".fastro/lock.toml", Path(".fastro/lock.toml").read_text()).blueprint.source == f"./{name}"


def test_a_dir_that_starts_with_a_dash_gets_a_cd_that_pastes(mini: Path) -> None:
    result = _new("acme", "--from", "../blueprints/mini", "--template", "minimal", "--", "-dash")

    assert result.exit_code == 0, result.output
    assert result.stdout.endswith("files in ./-dash\n\nNext:\n  cd ./-dash\n")


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (
            ("--blueprint", "../blueprints/mini"),
            "'../blueprints/mini' isn't a named blueprint: use fastapi-boilerplate or fastroai, or pass a source with --from.",
        ),
        (("--blueprint", ""), "--blueprint is empty. Name a blueprint, or leave --blueprint out."),
        (("--from", ""), "--from is empty. Name a source, or leave --from out."),
    ],
    ids=["blueprint-not-named", "blueprint-empty", "from-empty"],
)
def test_a_source_flag_that_names_no_source_is_a_usage_error(mini: Path, arguments: tuple[str, ...], message: str) -> None:
    result = _new("acme", *arguments, "--template", "minimal")

    assert (result.exit_code, result.stderr) == (2, f"error: {message}\n")
    assert os.listdir(".") == []


def test_a_catalog_that_extends_another_exits_3(mini: Path) -> None:
    _edit(mini, PRESETS_KEY, PRESETS_KEY + 'extends = { name = "base", version = "1.0.0" }\n')

    result = _new("acme", "--from", "../blueprints/mini", "--template", "minimal")

    assert result.exit_code == 3
    assert "extends" in result.stderr
    assert not Path("acme").exists()


def test_a_catalog_fastro_can_t_open_exits_3_naming_it(mini: Path) -> None:
    (mini / "blueprint.toml").chmod(0)
    try:
        result = _new("acme", "--from", "../blueprints/mini", "--template", "minimal")
    finally:
        (mini / "blueprint.toml").chmod(0o644)

    assert result.exit_code == 3
    assert result.stderr.endswith("blueprint.toml: Permission denied. Fix that, then run fastro new again.\n")


def test_a_repository_git_won_t_read_while_writing_exits_3(mini: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(repo: Path, files: object) -> NoReturn:
        raise RepositoryError(f"{repo} isn't a git repository: fatal: bad index")

    monkeypatch.setattr("fastro.commands.new.export_subst", broken)

    result = _new("acme", "--from", "../blueprints/mini", "--template", "minimal")

    assert result.exit_code == 3
    assert result.stderr.endswith("isn't a git repository: fatal: bad index\n")


def test_a_project_written_inside_its_source_records_the_source_as_the_parent(
    mini: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(mini)

    result = _new("acme", "--from", ".", "--template", "minimal")

    assert result.exit_code == 0, result.output
    assert lock.load(".fastro/lock.toml", (mini / "acme" / ".fastro" / "lock.toml").read_text()).blueprint.source == ".."


def test_a_target_reached_through_a_symlink_records_the_source_from_where_it_really_is(tmp_path: Path, mini: Path) -> None:
    (tmp_path / "elsewhere").mkdir()
    Path("link").symlink_to(tmp_path / "elsewhere")

    result = _new("acme", "link/acme", "--from", "../blueprints/mini", "--template", "minimal")

    assert result.exit_code == 0, result.output
    locked = lock.load(".fastro/lock.toml", Path("link/acme/.fastro/lock.toml").read_text()).blueprint
    assert locked.source == "../../blueprints/mini"
    assert (tmp_path / "elsewhere" / "acme" / locked.source / "blueprint.toml").resolve() == (mini / "blueprint.toml").resolve()


def test_a_source_path_through_a_symlink_and_up_again_is_recorded_from_where_it_really_is(tmp_path: Path, mini: Path) -> None:
    (tmp_path / "deep" / "a" / "b").mkdir(parents=True)
    Path("link").symlink_to(tmp_path / "deep" / "a" / "b")

    result = _new("acme", "--from", "./link/../../../blueprints/mini", "--template", "minimal")

    assert result.exit_code == 0, result.output
    locked = lock.load(".fastro/lock.toml", Path("acme/.fastro/lock.toml").read_text()).blueprint
    assert locked.source == "../../blueprints/mini"


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (
            ("--from", "gh:acme/mini@v0.1.0", "--include-untracked"),
            "--include-untracked adds a PATH source's untracked files, and gh:acme/mini@v0.1.0 isn't a PATH source. "
            "Leave --include-untracked out.",
        ),
        (
            ("--from", "git+https://example.com/acme/mini@v0.1.0", "--include-untracked"),
            "--include-untracked adds a PATH source's untracked files, and git+https://example.com/acme/mini@v0.1.0 "
            "isn't a PATH source. Leave --include-untracked out.",
        ),
        (
            ("--include-untracked",),
            "--include-untracked adds a PATH source's untracked files, and fastapi-boilerplate isn't a PATH source. "
            "Leave --include-untracked out.",
        ),
        (
            ("--from", "../blueprints/mini", "--offline"),
            "--offline reads a fetched source from the cache alone, and ../blueprints/mini is a PATH source, which fastro "
            "never fetches. Leave --offline out.",
        ),
    ],
    ids=["gh", "git", "default", "path"],
)
def test_a_source_flag_that_does_nothing_for_the_source_is_a_usage_error_before_anything_is_fetched(
    tmp_path: Path, mini: Path, arguments: tuple[str, ...], message: str
) -> None:
    result = _new(
        "acme", *arguments, "--template", "minimal", environ={"FASTRO_CACHE_DIR": str(tmp_path / "cache"), "PATH": ""}
    )

    assert (result.exit_code, result.stderr) == (2, f"error: {message}\n")
    assert os.listdir(".") == []
    assert not (tmp_path / "cache").exists()


def test_a_dir_that_isn_t_utf_8_is_a_usage_error_named_with_escapes(tmp_path: Path, mini: Path) -> None:
    result = _new("acme", "../out/caf\udce9", "--from", "../blueprints/mini", "--template", "minimal")

    assert (result.exit_code, result.stderr) == (
        2,
        "error: ../out/caf\\xe9 isn't a UTF-8 path, and fastro new writes a project only at one (1.7). Name a "
        "directory whose path is UTF-8.\n",
    )
    assert sorted(os.listdir(tmp_path)) == ["blueprints", "work"]


@pytest.mark.parametrize("directory", [None, "out"])
def test_a_target_under_a_directory_that_isn_t_utf_8_is_a_usage_error_named_with_escapes(
    tmp_path: Path, mini: Path, monkeypatch: pytest.MonkeyPatch, takes_non_utf8_names: bool, directory: str | None
) -> None:
    here = tmp_path / "caf\udce9"
    if not takes_non_utf8_names:
        with pytest.raises(OSError, match="Illegal byte sequence"):
            here.mkdir()
        return
    here.mkdir()
    monkeypatch.chdir(here)

    result = _new("acme", *([directory] if directory else []), "--from", str(mini), "--template", "minimal")

    assert (result.exit_code, result.stderr) == (
        2,
        f"error: {str(tmp_path)}/caf\\xe9/{directory or 'acme'} isn't a UTF-8 path, and fastro new writes a project "
        "only at one (1.7). Name a directory whose path is UTF-8.\n",
    )
    assert os.listdir(here) == []


@pytest.mark.parametrize("source", ["path", "gh"])
def test_a_failing_attribute_check_exits_3_with_fastro_s_message(
    tmp_path: Path, mini: Path, failing_git: Callable[..., str], source: str
) -> None:
    cache = tmp_path / "cache"
    if source == "gh":
        commit = _cached(mini, cache)
        given, where = "gh:acme/mini@v0.1.0", cache / "gh" / "acme" / "mini" / commit / "attributes"
    else:
        given, where = "../blueprints/mini", mini

    result = _new(
        "acme",
        "--from",
        given,
        "--template",
        "minimal",
        *(["--offline"] if source == "gh" else []),
        environ={"FASTRO_CACHE_DIR": str(cache), "PATH": failing_git("check-attr")},
    )

    assert (result.exit_code, result.stderr) == (
        3,
        f"error: git can't check the attributes of the files in {where.resolve()}: fatal: check-attr broke\n",
    )
    assert not Path("acme").exists()


def test_a_work_tree_source_leaves_out_a_checked_out_submodule_as_git_archive_does(mini: Path) -> None:
    vendor = mini / "backend" / "vendor"
    vendor.mkdir()
    (vendor / "inside.py").write_text("x\n")
    _commit(vendor)
    _git(mini, "add", "backend/vendor")
    _git(mini, "-c", "user.email=a@b", "-c", "user.name=a", "commit", "-qm", "vendor")

    result = _new("acme", "--from", "../blueprints/mini", "--template", "minimal")

    assert (result.exit_code, result.stderr) == (0, "")
    assert Path("acme/backend").is_dir()
    assert not Path("acme/backend/vendor").exists()
    assert "backend/vendor" not in Path("acme/.fastro/lock.toml").read_text()


def test_a_gh_source_refuses_a_file_a_gitattributes_the_tarball_lacks_marks_export_subst(tmp_path: Path, mini: Path) -> None:
    (mini / ".gitattributes").write_text("/.gitattributes export-ignore\nbackend/src/app.py export-subst\n")
    _git(mini, "add", ".gitattributes")
    _git(mini, "-c", "user.email=a@b", "-c", "user.name=a", "commit", "-qm", "attributes")
    _cached(mini, tmp_path / "cache")

    result = _new(
        "acme",
        "--from",
        "gh:acme/mini@v0.1.0",
        "--template",
        "minimal",
        "--offline",
        environ={"FASTRO_CACHE_DIR": str(tmp_path / "cache")},
    )

    assert result.exit_code == 1
    assert "backend/src/app.py has git's export-subst attribute set" in result.stderr
    assert not Path("acme").exists()


@pytest.mark.parametrize(
    "given",
    [
        "../blueprints/caf\udce9",
        "gh:acme/mini@v\udce9",
        "gh:acme/mini@v1#s\udce9",
        "git+https://example.test/b\udce9p",
        "git+https://example.test/bp@r\udce9",
        "git+ssh://git@example.test/bp#s\udce9",
    ],
    ids=["path", "gh-ref", "gh-subdir", "git-url", "git-ref", "git-subdir"],
)
@pytest.mark.parametrize("flags", [(), ("--offline",), ("--include-untracked",)], ids=["plain", "offline", "untracked"])
def test_a_source_that_isn_t_utf_8_is_a_usage_error_before_anything_is_fetched(
    tmp_path: Path, mini: Path, given: str, flags: tuple[str, ...]
) -> None:
    arguments = ["acme", "--from", given, "--template", "minimal", *flags]

    result = _new(*arguments, environ={"FASTRO_CACHE_DIR": str(tmp_path / "cache"), "PATH": ""})

    assert (result.exit_code, result.stderr) == (
        2,
        f"error: {shown(given, quoted=True)} {NOT_UTF8_SOURCE}\n",
    )
    assert not (tmp_path / "cache").exists()
    assert os.listdir(".") == []


def test_a_default_source_that_isn_t_utf_8_is_a_usage_error(tmp_path: Path, mini: Path) -> None:
    result = _new(
        "acme",
        "--template",
        "minimal",
        environ={"FASTRO_BLUEPRINT": "gh:acme/mini@v\udce9", "FASTRO_CACHE_DIR": str(tmp_path / "cache"), "PATH": ""},
    )

    assert (result.exit_code, result.stderr) == (
        2,
        f"error: 'gh:acme/mini@v\\xe9' {NOT_UTF8_SOURCE}\n",
    )
    assert not (tmp_path / "cache").exists()
    assert os.listdir(".") == []


def test_a_path_source_under_a_directory_that_isn_t_utf_8_is_a_usage_error(
    tmp_path: Path, mini: Path, monkeypatch: pytest.MonkeyPatch, takes_non_utf8_names: bool
) -> None:
    odd = tmp_path / "caf\udce9"
    if not takes_non_utf8_names:
        with pytest.raises(OSError, match="Illegal byte sequence"):
            odd.mkdir()
        return
    odd.mkdir()
    shutil.copytree(mini, odd / "mini")
    monkeypatch.chdir(odd)

    result = _new("acme", str(tmp_path / "out"), "--from", "./mini", "--template", "minimal")

    assert (result.exit_code, result.stderr) == (
        2,
        f"error: {tmp_path}/caf\\xe9/mini isn't a UTF-8 path, and fastro reads a source only at one (1.7). Name a "
        "directory whose path is UTF-8.\n",
    )
    assert not (tmp_path / "out").exists()


def test_include_untracked_leaves_out_an_untracked_repo_and_says_so_in_one_line(mini: Path) -> None:
    for name in ("backend/vendor", "notes"):
        (mini / name).mkdir()
        (mini / name / "inside.py").write_text("x\n")
        _git(mini / name, "init", "-q")
    (mini / "backend" / "src" / "draft.py").write_text("x = 1\n")

    result = _new("acme", "--from", "../blueprints/mini", "--template", "minimal", "--include-untracked")

    assert result.exit_code == 0, result.output
    assert result.stderr == (
        "note: --include-untracked leaves out backend/vendor and notes, untracked git repos of their own, as git "
        "archive would.\n"
    )
    assert Path("acme/backend/src/draft.py").exists()
    assert not Path("acme/backend/vendor").exists()
    assert not Path("acme/notes").exists()


def test_without_include_untracked_an_untracked_repo_goes_unmentioned(mini: Path) -> None:
    (mini / "notes").mkdir()
    _git(mini / "notes", "init", "-q")

    result = _new("acme", "--from", "../blueprints/mini", "--template", "minimal")

    assert (result.exit_code, result.stderr) == (0, "")


def test_include_untracked_names_one_untracked_repo_in_the_singular(mini: Path) -> None:
    (mini / "notes").mkdir()
    _git(mini / "notes", "init", "-q")

    result = _new("acme", "--from", "../blueprints/mini", "--template", "minimal", "--include-untracked")

    assert (result.exit_code, result.stderr) == (
        0,
        "note: --include-untracked leaves out notes, an untracked git repo of its own, as git archive would.\n",
    )
