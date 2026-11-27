"""``fastro sync`` in a ``source = true`` repo: the wiring only, written, deleted or diffed (spec 3, 8; rev 1.30)."""

import errno
import os
import shutil
from collections.abc import Callable
from pathlib import Path

import pytest
from typer.testing import CliRunner

from fastro import sync as syncing
from fastro.apply import Change
from fastro.cli import app
from fastro.engine.render import RenderError

MINI = Path(__file__).parent / "fixtures" / "blueprints" / "mini"
NO_CATALOG = (
    "there's no blueprint.toml beside fastro.toml. fastro {command} runs in a blueprint repo, which has both; in a "
    "project it isn't here yet."
)
EXTENDS = 'requires_fastro = ">=0.1.0.dev0"\nextends = { name = "base", version = "1.0.0" }'
EXTENDING = "error: blueprint.toml extends {name}, and this fastro can't merge an extending catalog with its base yet.\n"
FASTRO_TOML_PROBLEMS = {
    "not-toml": lambda text: text + "bogus = [\n",
    "stray-key": lambda text: text + "bogus_key = 1\n",
    "not-source": lambda text: text.replace("source = true\n", ""),
}
MENU = "frontend/menu.ts"
SITE = "backend/src/wiring/admin.py"
APP = "backend/src/wiring/app.py"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "mini"
    shutil.copytree(MINI, root)
    monkeypatch.chdir(root)
    return root


def _sync(*arguments: str) -> tuple[int, str, str]:
    result = CliRunner().invoke(app, ["sync", *arguments])
    assert result.exception is None or isinstance(result.exception, SystemExit), result.exception
    return result.exit_code, result.stdout, result.stderr


def _tree(root: Path) -> dict[str, bytes]:
    return {str(path.relative_to(root)): path.read_bytes() for path in sorted(root.rglob("*")) if path.is_file()}


def _without_admin(root: Path) -> None:
    toml = root / "fastro.toml"
    toml.write_text(toml.read_text().replace(', "admin"]', "]"))


def test_a_repo_in_sync_needs_nothing(repo: Path) -> None:
    before = _tree(repo)

    assert _sync("--check") == (0, "", "")
    assert _sync("--dry-run") == (0, "", "")
    assert _sync() == (0, "", "")
    assert _tree(repo) == before


def test_check_prints_the_diff_of_an_edited_wiring_file_and_exits_1_without_writing(repo: Path) -> None:
    (repo / APP).write_text((repo / APP).read_text().replace('"/billing"', '"/bills"'))
    before = _tree(repo)

    code, out, _ = _sync("--check")

    assert code == 1
    assert out.startswith(f"--- a/{APP}\n+++ b/{APP}\n@@ ")
    assert '-    Mount(billing_router, "/bills"),\n+    Mount(billing_router, "/billing"),\n' in out
    assert _tree(repo) == before


def test_dry_run_prints_each_path_it_would_write_and_writes_nothing(repo: Path) -> None:
    (repo / APP).write_text("edited\n")
    (repo / "backend/src/wiring/health.py").unlink()
    before = _tree(repo)

    assert _sync("--dry-run") == (0, "backend/src/wiring/app.py\nbackend/src/wiring/health.py\n", "")
    assert _tree(repo) == before


def test_sync_rewrites_an_edited_or_missing_wiring_file_and_touches_nothing_else(repo: Path) -> None:
    committed = _tree(repo)
    (repo / APP).write_text("edited\n")
    (repo / "backend/src/wiring/health.py").unlink()
    (repo / "backend/src/app.py").write_text("my own edit\n")

    code, out, _ = _sync()

    assert (code, out) == (0, "wrote backend/src/wiring/app.py\nwrote backend/src/wiring/health.py\n")
    assert _tree(repo) == {**committed, "backend/src/app.py": b"my own edit\n"}


def test_a_rewritten_wiring_file_keeps_the_mode_of_the_one_it_replaces_and_a_new_one_takes_the_default(
    repo: Path,
) -> None:
    (repo / APP).write_text("edited\n")
    (repo / APP).chmod(0o4751)
    (repo / "backend/src/wiring/health.py").unlink()
    fresh = repo / "fresh"
    fresh.touch()

    assert _sync()[0] == 0

    assert (repo / APP).stat().st_mode & 0o7777 == 0o4751
    assert (repo / "backend/src/wiring/health.py").stat().st_mode & 0o7777 == fresh.stat().st_mode & 0o7777


def test_a_missing_wiring_file_diffs_from_dev_null(repo: Path) -> None:
    (repo / "backend/src/wiring/health.py").unlink()

    code, out, _ = _sync("--check")

    assert code == 1
    assert out.startswith("--- /dev/null\n+++ b/backend/src/wiring/health.py\n")


def test_a_wiring_file_the_selection_no_longer_renders_is_deleted_and_diffs_to_dev_null(repo: Path) -> None:
    _without_admin(repo)

    code, out, _ = _sync("--check")

    assert code == 1
    assert f"--- a/{MENU}\n+++ /dev/null\n" in out
    assert "-from ..modules.admin.site import site as SITE\n+from ..admin_default import site as SITE\n" in out
    assert _sync("--dry-run")[1].splitlines() == [SITE, MENU]


def test_sync_deletes_the_wiring_files_the_selection_no_longer_renders_and_nothing_else(repo: Path) -> None:
    _without_admin(repo)
    before = _tree(repo)

    code, out, _ = _sync()

    assert code == 0
    assert out.splitlines() == [f"wrote {SITE}", f"deleted {MENU}"]
    after = _tree(repo)
    assert set(before) - set(after) == {MENU}
    assert {path for path in after if after[path] != before[path]} == {SITE}
    assert _sync("--check") == (0, "", "")


def test_a_disk_side_without_a_final_newline_is_marked_so_patch_can_read_the_diff(repo: Path) -> None:
    rendered = (repo / APP).read_text()
    last = rendered.splitlines()[-1]
    (repo / APP).write_text(rendered.removesuffix("\n"))

    code, out, _ = _sync("--check")

    assert code == 1
    assert out.endswith(f"-{last}\n\\ No newline at end of file\n+{last}\n")


def test_a_rendered_side_without_a_final_newline_is_marked_too(repo: Path) -> None:
    change = Change("write", APP, "a\nb")
    (repo / APP).write_text("a\nc\n")

    assert syncing.diff(repo, change) == (
        f"--- a/{APP}\n+++ b/{APP}\n@@ -1,2 +1,2 @@\n a\n-c\n+b\n\\ No newline at end of file\n"
    )


@pytest.mark.parametrize("separator", ["\f", "\r", "\u2028", "\x0b"])
def test_the_diff_splits_lines_at_newline_only(repo: Path, separator: str) -> None:
    change = Change("write", APP, "a\nb\n")
    (repo / APP).write_text(f"a\nb{separator}c\n", newline="")

    assert syncing.diff(repo, change) == f"--- a/{APP}\n+++ b/{APP}\n@@ -1,2 +1,2 @@\n a\n-b{separator}c\n+b\n"
    assert syncing.diff(repo, Change("write", APP, f"a\nb{separator}c\n")) == ""


def test_a_file_that_isnt_utf_8_differs_and_diffs_as_git_shows_a_binary_file(repo: Path) -> None:
    (repo / APP).write_bytes(b"\xff\xfe")

    code, out, _ = _sync("--check")

    assert (code, out) == (1, f"Binary files a/{APP} and b/{APP} differ\n")


def test_a_file_that_isnt_utf_8_and_goes_diffs_to_dev_null(repo: Path) -> None:
    _without_admin(repo)
    (repo / MENU).write_bytes(b"\xff\xfe")

    code, out, _ = _sync("--check")

    assert code == 1
    assert out.endswith(f"Binary files a/{MENU} and /dev/null differ\n")


def test_check_and_dry_run_together_are_a_usage_error(repo: Path) -> None:
    code, _, err = _sync("--check", "--dry-run")

    assert code == 2
    assert "--check and --dry-run" in err


def test_a_directory_without_fastro_toml_is_a_usage_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)

    code, _, err = _sync("--check")

    assert code == 2
    assert f"{tmp_path} has no fastro.toml. Run fastro sync in a blueprint repo or a project." in err


def test_a_project_s_sync_isnt_here_yet_and_says_so(repo: Path) -> None:
    toml = repo / "fastro.toml"
    toml.write_text(toml.read_text().replace("source = true\n", ""))

    code, _, err = _sync("--check")

    assert code == 2
    assert "doesn't set source = true" in err


def test_a_catalog_problem_is_reported_and_exits_1(repo: Path) -> None:
    catalog = repo / "blueprint.toml"
    catalog.write_text(catalog.read_text().replace("schema = 1", 'schema = "one"'))

    code, _, err = _sync("--check")

    assert code == 1
    assert "blueprint.toml:4: blueprint.schema: should be an integer, not a string." in err


@pytest.mark.parametrize(
    ("old", "new", "said"),
    [
        (
            'requires_fastro = ">=0.1.0.dev0"',
            'requires_fastro = ">=99"',
            "blueprint.toml:5: blueprint.requires_fastro: is '>=99', which doesn't include this fastro,",
        ),
        ("schema = 1", "schema = 2", "blueprint.toml:4: blueprint.schema: is 2, and this fastro reads schema 1.\n"),
    ],
)
@pytest.mark.parametrize("flags", [[], ["--check"], ["--dry-run"]])
def test_a_catalog_for_another_fastro_is_reported_and_exits_3(
    repo: Path, old: str, new: str, said: str, flags: list[str]
) -> None:
    catalog = repo / "blueprint.toml"
    catalog.write_text(catalog.read_text().replace(old, new))
    before = _tree(repo)

    code, out, err = _sync(*flags)

    assert (code, out) == (3, "")
    assert err.startswith(said)
    assert err.endswith("\n  Upgrade fastro (uv tool upgrade fastro), then run this again.\n")
    assert err.count("\n") == 2
    assert _tree(repo) == before


def test_a_fastro_toml_problem_is_reported_and_exits_1(repo: Path) -> None:
    toml = repo / "fastro.toml"
    toml.write_text(toml.read_text().replace('"billing.provider" = "stripe"', '"billing.provider" = "square"'))

    code, _, err = _sync("--check")

    assert code == 1
    assert "fastro.toml:" in err and "square" in err


def test_a_selection_the_catalog_refuses_exits_1(repo: Path) -> None:
    toml = repo / "fastro.toml"
    toml.write_text(toml.read_text() + '\n[app]\ncontributes = { admin_site = ["src.app_site:site"] }\n')

    code, _, err = _sync("--check")

    assert code == 1
    assert "'admin_site' is a one point" in err


def test_the_repo_s_options_decide_what_its_wiring_renders(repo: Path) -> None:
    catalog = repo / "blueprint.toml"
    catalog.write_text(
        catalog.read_text().replace(
            'if = "cache.backend=redis"\nservices = ["redis"]\n',
            'if = "cache.backend=redis"\nservices = ["redis"]\ncontributes = { health_checks = ["src.health:redis"] }\n',
        )
    )
    assert _sync("--check")[0] == 0
    toml = repo / "fastro.toml"
    toml.write_text(toml.read_text().replace('"cache.backend" = "memory"', '"cache.backend" = "redis"'))

    code, out, _ = _sync("--check")

    assert code == 1
    assert "+from ..health import database, redis\n" in out


def test_changes_are_listed_by_path_not_in_catalog_order(repo: Path) -> None:
    (repo / APP).write_text("edited\n")
    (repo / SITE).write_text("edited\n")

    assert _sync("--dry-run")[1].splitlines() == [SITE, APP]


def test_sync_refuses_to_change_a_file_that_isnt_wiring_whatever_it_was_asked(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def outside(source: syncing.Source) -> list[Change]:
        return [Change("write", "backend/src/app.py", "replaced\n")]

    monkeypatch.setattr(syncing, "wiring_changes", outside)
    before = _tree(repo)

    code, _, err = _sync()

    assert code == 1
    assert "'backend/src/app.py' isn't a file this step may change" in err
    assert _tree(repo) == before


def test_a_symlinked_wiring_file_is_refused_and_exits_1(repo: Path, tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere.py"
    elsewhere.write_text("mine\n")
    (repo / APP).unlink()
    (repo / APP).symlink_to(elsewhere)

    code, _, err = _sync()

    assert code == 1
    assert "is a symlink in the target" in err
    assert elsewhere.read_text() == "mine\n"


def test_a_blueprint_repo_without_its_blueprint_toml_is_a_usage_error(repo: Path) -> None:
    (repo / "blueprint.toml").unlink()

    code, _, err = _sync("--check")

    assert code == 2
    assert err == f"error: {NO_CATALOG.format(command='sync')}\n"


@pytest.mark.parametrize("source", ["source = true\n", ""])
def test_without_a_blueprint_toml_sync_says_so_whatever_fastro_toml_holds(repo: Path, source: str) -> None:
    (repo / "blueprint.toml").unlink()
    toml = repo / "fastro.toml"
    toml.write_text(toml.read_text().replace("source = true\n", source) + "bogus = [\n")

    code, _, err = _sync("--check")

    assert (code, err) == (2, f"error: {NO_CATALOG.format(command='sync')}\n")


@pytest.mark.parametrize("name", ["fastro.toml", "blueprint.toml"])
def test_a_file_that_cant_be_read_is_reported_with_its_path_and_exits_3(
    repo: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    read = Path.read_bytes

    def refuse(path: Path) -> bytes:
        if path.name == name:
            raise PermissionError(13, "Permission denied", str(path))
        return read(path)

    monkeypatch.setattr(Path, "read_bytes", refuse)

    code, _, err = _sync("--check")

    assert code == 3
    assert f"error: can't read {repo / name}: Permission denied." in err


@pytest.mark.parametrize("name", ["fastro.toml", "blueprint.toml"])
def test_a_file_that_isnt_utf_8_is_a_problem_at_its_line(repo: Path, name: str) -> None:
    (repo / name).write_bytes((repo / name).read_bytes() + b"# \xff\n")

    code, _, err = _sync("--check")

    assert code == 1
    assert "isn't UTF-8 text." in err


def test_a_byte_order_mark_is_read_past(repo: Path) -> None:
    for name in ("fastro.toml", "blueprint.toml"):
        (repo / name).write_bytes(b"\xef\xbb\xbf" + (repo / name).read_bytes())

    assert _sync("--check") == (0, "", "")


Replace = Callable[[Path, str, str], str]


@pytest.mark.usefixtures("hang_guard")
@pytest.mark.parametrize("make", ["outside", "fifo", "dangling", "directory"])
@pytest.mark.parametrize("name", ["blueprint.toml", "fastro.toml"])
def test_a_config_file_fastro_may_not_read_exits_2_saying_why(repo: Path, replace: Replace, name: str, make: str) -> None:
    reason = replace(repo, name, make)

    code, out, err = _sync("--check")

    assert (code, out) == (2, "")
    assert f"error: {repo / name} {reason}. fastro reads {name} only as a regular file inside the repo." in err


@pytest.mark.parametrize("name", ["blueprint.toml", "fastro.toml"])
def test_a_config_file_whose_symlink_leaves_the_repo_and_comes_back_is_read(repo: Path, replace: Replace, name: str) -> None:
    replace(repo, name, "back")

    assert _sync("--check") == (0, "", "")


REFUSALS = {
    "outside": f"'{APP}' is a symlink in the target, and apply doesn't follow one, so nothing was changed.",
    "dangling": f"'{APP}' is a symlink in the target, and apply doesn't follow one, so nothing was changed.",
    "fifo": f"'{APP}' isn't a regular file in the target, so nothing was changed.",
    "directory": f"'{APP}' is a directory in the target, so nothing was changed.",
}


@pytest.mark.usefixtures("hang_guard")
@pytest.mark.parametrize("flags", [[], ["--check"], ["--dry-run"]], ids=["sync", "check", "dry-run"])
@pytest.mark.parametrize("make", list(REFUSALS))
def test_a_wiring_path_plain_sync_would_refuse_is_refused_by_every_mode_without_reading_it(
    repo: Path, replace: Replace, make: str, flags: list[str]
) -> None:
    replace(repo, APP, make)
    if make == "outside":
        (repo.parent / "outside" / APP).write_text("SECRET = 'outside the repo'\n")
    before = _tree(repo)

    code, out, err = _sync(*flags)

    assert (code, out) == (1, "")
    assert f"error: {REFUSALS[make]}" in err
    assert "outside the repo" not in err
    assert _tree(repo) == before


@pytest.mark.usefixtures("hang_guard")
@pytest.mark.parametrize("flags", [[], ["--check"], ["--dry-run"]], ids=["sync", "check", "dry-run"])
@pytest.mark.parametrize("make", ["file", "fifo"])
@pytest.mark.parametrize("where", ["frontend", "backend/src/wiring"])
def test_a_file_where_a_wiring_path_s_directory_should_be_is_refused_by_every_mode(
    repo: Path, flags: list[str], make: str, where: str
) -> None:
    shutil.rmtree(repo / where)
    if make == "file":
        (repo / where).write_text("in the way\n")
    else:
        os.mkfifo(repo / where)
    before = _tree(repo)

    code, out, err = _sync(*flags)

    assert (code, out) == (1, "")
    assert f"error: '{where}' is a file in the target where a directory should be, so nothing was changed." in err
    assert _tree(repo) == before


@pytest.mark.usefixtures("hang_guard")
@pytest.mark.parametrize("flags", [[], ["--check"], ["--dry-run"]], ids=["sync", "check", "dry-run"])
@pytest.mark.parametrize("make", ["directory", "fifo"])
def test_a_delete_at_a_directory_or_a_fifo_is_refused_by_every_mode(repo: Path, flags: list[str], make: str) -> None:
    _without_admin(repo)
    (repo / MENU).unlink()
    if make == "directory":
        (repo / MENU).mkdir()
    else:
        os.mkfifo(repo / MENU)
    reason = "is a directory" if make == "directory" else "isn't a regular file"
    before = _tree(repo)

    code, out, err = _sync(*flags)

    assert (code, out) == (1, "")
    assert f"error: '{MENU}' {reason} in the target, so nothing was changed." in err
    assert _tree(repo) == before
    assert (repo / MENU).exists()


@pytest.mark.parametrize("name", ["blueprint.toml", "fastro.toml"])
def test_a_config_file_fastro_isnt_allowed_to_resolve_exits_3(repo: Path, name: str) -> None:
    locked = repo.parent / "locked"
    locked.mkdir()
    (locked / name).write_bytes((repo / name).read_bytes())
    (repo / name).unlink()
    (repo / name).symlink_to(locked / name)
    locked.chmod(0)
    try:
        code, out, err = _sync("--check")
    finally:
        locked.chmod(0o755)

    assert (code, out) == (3, "")
    assert f"error: can't read {repo / name}: Permission denied." in err


@pytest.mark.parametrize("flags", [[], ["--check"], ["--dry-run"]], ids=["sync", "check", "dry-run"])
def test_a_wiring_file_fastro_cant_open_exits_3_and_changes_nothing(repo: Path, flags: list[str]) -> None:
    before = _tree(repo)
    (repo / APP).chmod(0)
    try:
        code, out, err = _sync(*flags)
    finally:
        (repo / APP).chmod(0o644)

    assert (code, out) == (3, "")
    assert f"error: can't read {repo / APP}: Permission denied." in err
    assert _tree(repo) == before


@pytest.mark.parametrize("flags", [[], ["--check"], ["--dry-run"]], ids=["sync", "check", "dry-run"])
@pytest.mark.parametrize("rendered", [True, False], ids=["rendered", "stale"])
def test_a_wiring_path_under_a_directory_fastro_cant_search_exits_3(repo: Path, flags: list[str], rendered: bool) -> None:
    if not rendered:
        _without_admin(repo)
    before = _tree(repo)
    (repo / "frontend").chmod(0)
    try:
        code, out, err = _sync(*flags)
    finally:
        (repo / "frontend").chmod(0o755)

    assert (code, out) == (3, "")
    assert f"error: can't read {repo / MENU}: Permission denied." in err
    assert _tree(repo) == before


def test_a_stale_wiring_file_fastro_cant_open_exits_3_under_check_with_nothing_on_stdout(repo: Path) -> None:
    _without_admin(repo)
    before = _tree(repo)
    (repo / MENU).chmod(0)
    try:
        code, out, err = _sync("--check")
        listed = _sync("--dry-run")
    finally:
        (repo / MENU).chmod(0o644)

    assert (code, out) == (3, "")
    assert f"error: can't read {repo / MENU}: Permission denied." in err
    assert listed == (0, f"{SITE}\n{MENU}\n", "")
    assert _tree(repo) == before


def test_a_fastro_toml_fastro_cant_tell_is_there_is_unreadable(tmp_path: Path) -> None:
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0)
    try:
        with pytest.raises(syncing.Unreadable, match=f"can't read {locked / 'fastro.toml'}: Permission denied"):
            syncing.load_source(locked)
    finally:
        locked.chmod(0o755)


def test_a_wiring_file_the_catalog_cant_render_exits_1_saying_why(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*arguments: object) -> object:
        raise RenderError("SITE has no contribution and no fallback.")

    monkeypatch.setattr("fastro.sync.render", broken)

    code, out, err = _sync("--check")

    assert (code, out) == (1, "")
    assert "SITE has no contribution and no fallback." in err


def test_any_other_value_error_in_sync_is_a_bug_and_isnt_caught(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def bug(*arguments: object) -> object:
        raise ValueError("a fastro bug")

    monkeypatch.setattr("fastro.sync.render", bug)

    result = CliRunner().invoke(app, ["sync", "--check"])

    assert type(result.exception) is ValueError


def _catalog(repo: Path, new: str) -> None:
    catalog = repo / "blueprint.toml"
    catalog.write_text(catalog.read_text().replace('requires_fastro = ">=0.1.0.dev0"', new))


@pytest.mark.parametrize("flags", [[], ["--check"], ["--dry-run"]])
def test_an_extending_catalog_is_refused_and_exits_3(repo: Path, flags: list[str]) -> None:
    _catalog(repo, EXTENDS)
    before = _tree(repo)

    code, out, err = _sync(*flags)

    assert (code, out, err) == (3, "", EXTENDING.format(name="base"))
    assert _tree(repo) == before


@pytest.mark.parametrize(
    "extends",
    [
        EXTENDS + "\nbogus = 1",
        'requires_fastro = ">=0.1.0.dev0"\nextends = "base"',
        'requires_fastro = ">=0.1.0.dev0"\nextends = { name = "base" }',
    ],
    ids=["key-problem", "not-a-table", "no-version"],
)
def test_an_extending_catalog_whose_keys_dont_read_is_refused_saying_it_extends(repo: Path, extends: str) -> None:
    _catalog(repo, extends)

    code, out, err = _sync("--check")

    assert (code, out, err) == (3, "", EXTENDING.format(name="another catalog"))


@pytest.mark.parametrize("problem", list(FASTRO_TOML_PROBLEMS))
@pytest.mark.parametrize(
    ("new", "said"),
    [
        ('requires_fastro = ">=99"', "blueprint.toml:5: blueprint.requires_fastro: is '>=99'"),
        (EXTENDS, EXTENDING.format(name="base").rstrip("\n")),
    ],
    ids=["incompatible", "extends"],
)
def test_a_catalog_this_fastro_cant_use_is_refused_whatever_fastro_toml_holds(
    repo: Path, problem: str, new: str, said: str
) -> None:
    _catalog(repo, new)
    toml = repo / "fastro.toml"
    toml.write_text(FASTRO_TOML_PROBLEMS[problem](toml.read_text()))

    code, out, err = _sync("--check")

    assert (code, out) == (3, "")
    assert err.startswith(said)


def test_a_catalog_problem_is_reported_before_fastro_toml_is_read(repo: Path) -> None:
    catalog = repo / "blueprint.toml"
    catalog.write_text(catalog.read_text().replace("schema = 1", 'schema = "one"'))
    toml = repo / "fastro.toml"
    toml.write_text(toml.read_text().replace("source = true\n", "") + "bogus = [\n")

    code, _, err = _sync("--check")

    assert code == 1
    assert err == "blueprint.toml:4: blueprint.schema: should be an integer, not a string.\n"


def _app(repo: Path, contributes: str) -> None:
    toml = repo / "fastro.toml"
    toml.write_text(toml.read_text() + f"\n[app.contributes]\n{contributes}\n")


def _line(repo: Path, text: str) -> int:
    return next(number for number, line in enumerate((repo / "fastro.toml").read_text().splitlines(), 1) if text in line)


@pytest.mark.parametrize("arguments", [(), ("--check",), ("--dry-run",)])
def test_an_app_ref_to_a_module_the_repo_doesnt_have_is_refused_at_its_line_before_anything_is_compared(
    repo: Path, arguments: tuple[str, ...]
) -> None:
    _app(repo, 'routers = [{ ref = "src.nowhere:router", prefix = "/n" }]')
    before = _tree(repo)

    code, out, err = _sync(*arguments)

    assert (code, out) == (1, "")
    assert err.startswith(
        f"fastro.toml:{_line(repo, 'src.nowhere')}: app.contributes.routers[0]: 'src.nowhere:router' names a module "
        "the repo doesn't have: neither backend/src/nowhere.py nor backend/src/nowhere/__init__.py is there."
    )
    assert _tree(repo) == before


@pytest.mark.parametrize(
    "ref",
    ["src.modules.cache:CacheSettings as app_cache", "src.health:database as app_db", "fastapi:FastAPI as app_api"],
    ids=["package", "module", "outside-the-roots"],
)
def test_an_app_ref_to_a_module_file_or_package_or_outside_the_roots_is_fine(repo: Path, ref: str) -> None:
    _app(repo, f'routers = [{{ ref = "{ref}", prefix = "/x" }}]')

    code, out, err = _sync()

    assert (code, err) == (0, "")
    assert ref.split(" as ")[1] in (repo / APP).read_text()


def test_an_app_ref_whose_module_is_a_symlink_out_of_the_repo_is_refused(repo: Path, tmp_path: Path) -> None:
    (tmp_path / "outside.py").write_text("router = 1\n")
    (repo / "backend/src/elsewhere.py").symlink_to(tmp_path / "outside.py")
    _app(repo, 'routers = [{ ref = "src.elsewhere:router", prefix = "/n" }]')

    code, _, err = _sync()

    assert code == 1
    assert "'src.elsewhere:router' names a module the repo doesn't have" in err


def test_an_app_ref_to_a_literal_point_isnt_a_ref(repo: Path) -> None:
    _app(repo, 'task_modules = ["src.nowhere.jobs"]')

    assert _sync()[0] == 0


@pytest.mark.parametrize(
    ("contributes", "ref", "name"),
    [
        (
            'routers = [{ ref = "src.health:database as accounts_router", prefix = "/x" }]',
            "routers[0]: 'src.health:database as accounts_router'",
            "accounts_router",
        ),
        ('settings = ["src.health:Mount"]', "settings[0]: 'src.health:Mount'", "Mount"),
        (
            'routers = [{ ref = "src.health:database as ROUTERS", prefix = "/x" }]',
            "routers[0]: 'src.health:database as ROUTERS'",
            "ROUTERS",
        ),
    ],
    ids=["a-feature-s-alias", "an-import", "a-slot"],
)
def test_an_app_ref_whose_name_its_wiring_file_binds_otherwise_is_refused_naming_the_file(
    repo: Path, contributes: str, ref: str, name: str
) -> None:
    _app(repo, contributes)
    before = _tree(repo)

    code, out, err = _sync("--check")

    assert (code, out) == (1, "")
    assert err == (
        f"fastro.toml:{_line(repo, contributes[:12])}: app.contributes.{ref} binds {name!r} in {APP}, which that file "
        "binds otherwise too.\n  Give it an alias nothing else in that file binds.\n"
    )
    assert _tree(repo) == before


def test_an_app_ref_the_same_as_a_feature_s_import_is_merged_and_fine(repo: Path) -> None:
    _app(repo, 'routers = [{ ref = "src.modules.accounts.routes:router as accounts_router", prefix = "/again" }]')

    assert _sync()[0] == 0
    assert (repo / APP).read_text().count("import router as accounts_router") == 1


def test_of_two_app_refs_binding_one_name_the_later_is_refused_naming_the_first(repo: Path) -> None:
    _app(
        repo,
        'routers = [{ ref = "src.health:database as mine", prefix = "/a" }]\n'
        'settings = ["src.modules.cache.settings:CacheSettings as mine"]',
    )

    code, _, err = _sync()

    assert code == 1
    assert err == (
        f"fastro.toml:{_line(repo, 'CacheSettings as mine')}: app.contributes.settings[0]: "
        f"'src.modules.cache.settings:CacheSettings as mine' binds 'mine' in {APP}, which the app ref "
        "'src.health:database as mine' binds too.\n  Give it an alias nothing else in that file binds.\n"
    )


def test_a_directory_where_an_app_ref_s_module_file_would_be_isnt_one(repo: Path) -> None:
    (repo / "backend/src/nowhere.py").mkdir()
    _app(repo, 'routers = [{ ref = "src.nowhere:router as mine", prefix = "/n" }]')

    code, _, err = _sync()

    assert code == 1
    assert "'src.nowhere:router as mine' names a module the repo doesn't have" in err


def test_the_same_app_ref_twice_binds_one_name_once(repo: Path) -> None:
    _app(
        repo,
        'routers = [{ ref = "src.health:database as mine", prefix = "/a" }, '
        '{ ref = "src.health:database as mine", prefix = "/b" }]',
    )

    assert _sync()[0] == 0


def test_a_third_app_ref_binding_the_name_names_the_first(repo: Path) -> None:
    _app(
        repo,
        'routers = [{ ref = "src.health:database as mine", prefix = "/a" }, '
        '{ ref = "src.modules.accounts.routes:router as mine", prefix = "/b" }]\n'
        'settings = ["src.modules.cache.settings:CacheSettings as mine"]',
    )

    code, _, err = _sync()

    assert code == 1
    assert err.count("which the app ref 'src.health:database as mine' binds too.") == 2


def test_a_reexport_slot_binds_its_own_name_not_the_ref_s(repo: Path) -> None:
    _without_admin(repo)
    toml = repo / "blueprint.toml"
    toml.write_text(
        toml.read_text().replace(
            'admin.py"\ndoc = "The admin site the app mounts."\n',
            'admin.py"\ndoc = "The admin site the app mounts."\nimports = ["from ..health import database"]\n',
        )
    )
    _app(repo, 'admin_site = ["src.modules.admin.site:database"]')

    code, _, err = _sync()

    assert (code, err) == (0, "")
    assert "from ..modules.admin.site import database as SITE" in (repo / SITE).read_text()


def test_a_utf_8_file_holding_one_nul_diffs_as_text(repo: Path) -> None:
    (repo / APP).write_text("\0")

    code, out, _ = _sync("--check")

    assert code == 1
    assert out.startswith(f"--- a/{APP}\n+++ b/{APP}\n@@ -1 +1,")
    assert "-\0\n\\ No newline at end of file\n" in out


def test_an_app_data_contribution_isnt_a_ref(repo: Path) -> None:
    _app(repo, 'menu = [{ data = { href = "/mine", label = "Mine" } }]')

    assert _sync()[0] == 0
    assert "/mine" in (repo / MENU).read_text()


def test_an_app_ref_whose_module_fastro_cant_look_at_exits_3(repo: Path) -> None:
    locked = repo / "backend/src/locked"
    locked.mkdir()
    (locked / "mod.py").write_text("x = 1\n")
    _app(repo, 'routers = [{ ref = "src.locked.mod:x as mine", prefix = "/l" }]')
    locked.chmod(0)
    try:
        code, out, err = _sync()
    finally:
        locked.chmod(0o755)

    assert (code, out) == (3, "")
    assert (
        err == f"error: can't read {locked / 'mod.py'}: Permission denied. Check its permissions, then run fastro sync again.\n"
    )


def test_an_app_ref_merging_with_a_feature_s_import_doesnt_hide_one_that_shadows_it(repo: Path) -> None:
    _app(
        repo,
        'routers = [{ ref = "src.health:database as accounts_router", prefix = "/a" }, '
        '{ ref = "src.modules.accounts.routes:router as accounts_router", prefix = "/b" }]',
    )

    code, _, err = _sync()

    assert code == 1
    assert "routers[0]: 'src.health:database as accounts_router' binds 'accounts_router'" in err
    assert "which that file binds otherwise too." in err
    assert "routers[1]: 'src.modules.accounts.routes:router as accounts_router'" in err


@pytest.mark.parametrize("module", ["scripts.nowhere", "tests.nowhere"])
def test_an_app_ref_under_scripts_or_tests_is_checked_too(repo: Path, module: str) -> None:
    _app(repo, f'routers = [{{ ref = "{module}:x as mine", prefix = "/n" }}]')

    code, _, err = _sync()

    assert code == 1
    assert f"'{module}:x as mine' names a module the repo doesn't have" in err


def test_two_catalog_refs_binding_one_name_are_refused_at_the_later_in_blueprint_toml(repo: Path) -> None:
    toml = repo / "blueprint.toml"
    toml.write_text(toml.read_text().replace("router as billing_router", "router as accounts_router"))
    before = _tree(repo)

    code, out, err = _sync("--check")

    line = next(n for n, text in enumerate(toml.read_text().splitlines(), 1) if "billing.routes" in text)
    assert (code, out) == (1, "")
    assert err.startswith(
        f"blueprint.toml:{line}: features.billing.contributes.routers[0]: 'src.modules.billing.routes:router as "
        "accounts_router' binds 'accounts_router' in backend/src/wiring/app.py, which "
        "'src.modules.accounts.routes:router as accounts_router' at features.accounts.contributes.routers[0] binds "
        "too.\n  Give it, or what it clashes with, an alias nothing else in that file binds.\n"
    )
    assert _tree(repo) == before


@pytest.mark.parametrize("kind", ["missing", "linux-unreadable", "linux-symlink"])
def test_a_current_directory_at_a_name_that_isn_t_utf_8_is_named_with_escapes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, takes_non_utf8_names: bool, kind: str
) -> None:
    odd = tmp_path / os.fsdecode(b"caf\xe9")
    if not takes_non_utf8_names:
        with pytest.raises(OSError) as failed:
            odd.mkdir()
        assert failed.value.errno == errno.EILSEQ
        return
    if kind == "missing":
        odd.mkdir()
    else:
        shutil.copytree(MINI, odd)
    if kind == "linux-unreadable":
        (odd / "fastro.toml").chmod(0)
    elif kind == "linux-symlink":
        (tmp_path / "outside.toml").write_text("")
        (odd / "fastro.toml").unlink()
        (odd / "fastro.toml").symlink_to(tmp_path / "outside.toml")
    monkeypatch.chdir(odd)
    try:
        code, out, err = _sync()
    finally:
        if kind == "linux-unreadable":
            (odd / "fastro.toml").chmod(0o644)

    escaped = f"{tmp_path}/caf\\xe9"
    if kind == "missing":
        assert (code, err) == (2, f"error: {escaped} has no fastro.toml. Run fastro sync in a blueprint repo or a project.\n")
    elif kind == "linux-symlink":
        assert (code, err) == (
            2,
            f"error: {escaped}/fastro.toml leads outside the repo. fastro reads fastro.toml only as a regular file inside "
            "the repo.\n",
        )
    else:
        assert code == 3
        assert err.startswith(f"error: can't read {escaped}/fastro.toml: Permission denied.")
