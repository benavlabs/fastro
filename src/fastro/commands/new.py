"""``fastro new NAME [DIR]``: a project written from a source and a selection (spec 1.7, 3, 4, 8)."""

from __future__ import annotations

import os
import shlex
import sys
from collections.abc import Mapping, Sequence
from functools import partial
from pathlib import Path
from typing import NoReturn

import typer

from .. import sync as syncing
from ..apply import AttributesError, RepositoryError, export_subst, export_subst_in
from ..engine import catalog_check, project
from ..engine.blueprint import Blueprint, IncompatibleCatalog
from ..engine.files import shown, utf8
from ..engine.lock import Provenance
from ..engine.problems import CatalogError
from ..engine.resolve import OptionError, Selection, UnknownFeature, select
from ..lint import NAME_RULE
from ..overlay import listed
from ..sources import (
    CATALOG,
    NAMED,
    UNCONFIRMED,
    FetchError,
    Source,
    SourceError,
    Tree,
    cache_dir,
    default_source,
    open_gh,
    open_git,
    open_path,
    parse,
)
from ..tools import MissingToolError, NotInstalled, installed_version
from ..writer import Created, Refused, create

DEFAULT_PRESET = "standard"


def new(
    name: str | None = typer.Argument(None, metavar="NAME", help="The project's name.", show_default=False),
    directory: str | None = typer.Argument(
        None, metavar="DIR", help="Where to write it. Defaults to ./NAME.", show_default=False
    ),
    template: str | None = typer.Option(None, "--template", help="The preset to start from. Defaults to standard."),
    preset: str | None = typer.Option(None, "--preset", hidden=True),
    with_: list[str] = typer.Option([], "--with", help="Add a feature. Repeat it for each."),
    without: list[str] = typer.Option([], "--without", help="Take a feature away. Repeat it for each."),
    option: list[str] = typer.Option([], "-o", "--option", help="Set an option, as feature.option=value. Repeat it for each."),
    blueprint: str | None = typer.Option(None, "--blueprint", help="A named blueprint: fastapi-boilerplate or fastroai."),
    from_: str | None = typer.Option(
        None, "--from", help="A source: PATH, gh:OWNER/REPO or git+URL, each with an optional @REF."
    ),
    offline: bool = typer.Option(False, "--offline", help="Fetch nothing; use the cache."),
    include_untracked: bool = typer.Option(
        False, "--include-untracked", help="Take a PATH source's untracked files too, unless git ignores them."
    ),
    force: bool = typer.Option(False, "--force", help="Write into a directory that isn't empty, replacing what it writes."),
    no_input: bool = typer.Option(False, "--no-input", help="Never ask anything."),
) -> None:
    """Start a project from a blueprint."""
    if template is not None and preset is not None:
        _fail("--template and --preset are one flag. Pass it once.", 2)
    if name is None:
        _fail("fastro new needs NAME, the project's name: fastro new NAME.", 2)
    if not project.PROJECT_NAME.fullmatch(name):
        _fail(f"{shown(name, quoted=True)} isn't a project name: {NAME_RULE}", 2)
    if directory == "":
        _fail("DIR is empty. Name a directory, or leave DIR out to write into ./NAME.", 2)
    if from_ == "":
        _fail("--from is empty. Name a source, or leave --from out.", 2)
    if blueprint == "":
        _fail("--blueprint is empty. Name a blueprint, or leave --blueprint out.", 2)
    if blueprint is not None and blueprint not in (*NAMED, *UNCONFIRMED):
        _fail(
            f"{shown(blueprint, quoted=True)} isn't a named blueprint: use {' or '.join((*NAMED, *UNCONFIRMED))}, or "
            "pass a source with --from.",
            2,
        )
    if both := next((feature for feature in with_ if feature in without), None):
        _fail(f"--with {shown(both)} and --without {shown(both)} ask for opposite things. Pass one of them.", 2)
    chosen = _chosen(option)
    target = Path(directory if directory is not None else name)
    if not utf8(str(target.absolute())):
        where = directory if directory is not None and not utf8(directory) else str(target.absolute())
        _fail(
            f"{shown(where)} isn't a UTF-8 path, and fastro new writes a project only at one (1.7). Name a directory "
            "whose path is UTF-8.",
            2,
        )
    source, tree = _opened(default_source(os.environ, blueprint, from_), include_untracked, offline)
    if tree.untracked_repos:
        names, _ = listed(tree.untracked_repos)
        what = "an untracked git repo of its own" if len(tree.untracked_repos) == 1 else "untracked git repos of their own"
        typer.echo(f"note: --include-untracked leaves out {names}, {what}, as git archive would.", err=True)
    catalog = _catalog(tree)
    asked, selection = _selection(catalog, template or preset, with_, without, chosen)
    origin = Provenance(catalog.info.name, catalog.info.version, _recorded(source, tree, target), tree.commit)
    made = (catalog, selection, asked, chosen, name, target, origin, force)
    try:
        if tree.attributes is not None:
            top = tree.top or tree.root
            prefix = "" if top == tree.root else f"{tree.root.relative_to(top).as_posix()}/"
            created = create(tree, *made, marked=partial(export_subst_in, tree.attributes, prefix=prefix))
        elif tree.commit is not None:
            created = create(tree, *made, marked=partial(export_subst, tree.root))
        else:
            created = create(tree, *made)
    except Refused as error:
        _fail(str(error), 1)
    except (MissingToolError, RepositoryError, AttributesError) as error:
        _fail(str(error), 3)
    except OSError as error:
        _fail(_unreadable(error), 3)
    typer.echo(_summary(name, catalog, selection, chosen, created, directory if directory is not None else name))


def _fail(message: str, code: int) -> NoReturn:
    typer.echo(f"error: {message}", err=True)
    raise typer.Exit(code)


def _chosen(given: Sequence[str]) -> dict[tuple[str, str], str]:
    """Each ``-o feature.option=value``, by feature and option.

    Raises:
        typer.Exit: one isn't written so, or sets an option another already set (spec 8: exit 2).
    """
    chosen: dict[tuple[str, str], str] = {}
    for text in given:
        key, equals, value = text.partition("=")
        feature, dot, name = key.partition(".")
        if not (equals and dot and feature and name):
            _fail(f"-o takes feature.option=value, and {shown(text, quoted=True)} isn't that.", 2)
        if (feature, name) in chosen:
            _fail(f"-o {shown(key)} is given twice.", 2)
        chosen[(feature, name)] = value
    return chosen


def _opened(text: str, include_untracked: bool, offline: bool) -> tuple[Source, Tree]:
    """The source ``text`` names, opened: a ``PATH`` where it is, a ``gh:`` or ``git+`` one from the cache, fetched
    into it unless ``offline`` (spec 1.7).

    Raises:
        typer.Exit: the source doesn't read, ``include_untracked`` is given for one that isn't a ``PATH`` or
            ``offline`` for one that is, or a ``PATH`` one isn't a blueprint repo (exit 2), or it can't be fetched, a
            tool it needs is missing, git fails to check its attributes, fastro's own version can't be found, or the
            system won't let fastro read it (exit 3).
    """
    try:
        source = parse(text)
        if include_untracked and source.kind != "path":
            _fail(
                f"--include-untracked adds a PATH source's untracked files, and {shown(text)} isn't a PATH source. "
                "Leave --include-untracked out.",
                2,
            )
        if offline and source.kind == "path":
            _fail(
                f"--offline reads a fetched source from the cache alone, and {shown(text)} is a PATH source, which "
                "fastro never fetches. Leave --offline out.",
                2,
            )
        if source.kind == "path":
            return source, open_path(source, include_untracked)
        cache = cache_dir(os.environ, sys.platform, Path.home())
        opener = open_gh if source.kind == "gh" else open_git
        return source, opener(source, installed_version(), cache, offline=offline)
    except SourceError as error:
        _fail(str(error), 2)
    except (FetchError, MissingToolError, NotInstalled, AttributesError) as error:
        _fail(str(error), 3)
    except OSError as error:
        _fail(_unreadable(error), 3)


def _catalog(tree: Tree) -> Blueprint:
    """The source's ``blueprint.toml``, loaded.

    Raises:
        typer.Exit: it has a problem (exit 1), or rules out this fastro, extends another catalog, or can't be read,
            or fastro's own version can't be found (exit 3).
    """
    try:
        return syncing.load_catalog(catalog_check.read_text(tree.root / CATALOG))
    except (syncing.Extending, NotInstalled) as error:
        _fail(str(error), 3)
    except CatalogError as error:
        for problem in error.problems:
            typer.echo(str(problem), err=True)
        raise typer.Exit(3 if isinstance(error, IncompatibleCatalog) else 1) from None
    except OSError as error:
        _fail(_unreadable(error), 3)


def _selection(
    catalog: Blueprint,
    preset: str | None,
    added: Sequence[str],
    removed: Sequence[str],
    chosen: Mapping[tuple[str, str], str],
) -> tuple[list[str], Selection]:
    """The features the user asked for, the preset's with ``added`` and without ``removed``, and the selection they
    close to with ``chosen`` (spec 3).

    Raises:
        typer.Exit: the preset, a feature or an option isn't the catalog's, a removed feature is one another selected
            feature needs, or an option is for a feature the selection doesn't include (exit 2).
    """
    presets = ", ".join(catalog.presets) or "none"
    if preset is None:
        if DEFAULT_PRESET not in catalog.presets:
            _fail(
                f"{catalog.info.name} has no {DEFAULT_PRESET} preset, so fastro new needs --template. Its presets: {presets}.",
                2,
            )
        preset = DEFAULT_PRESET
    elif preset not in catalog.presets:
        _fail(f"{shown(preset, quoted=True)} isn't a preset of {catalog.info.name}. Its presets: {presets}.", 2)
    declared = [feature.name for feature in catalog.features]
    if unknown := next((feature for feature in removed if feature not in declared), None):
        _fail(str(UnknownFeature(unknown, declared)), 2)
    asked = [feature for feature in [*catalog.presets[preset], *added] if feature not in removed]
    try:
        selection = select(catalog, asked, options=chosen)
    except (UnknownFeature, OptionError) as error:
        _fail(str(error), 2)
    for feature in removed:
        if feature in selection.features:
            needing = [
                other.name for other in catalog.features if other.name in selection.features and feature in other.requires
            ]
            names, them = listed(needing)
            verb = "needs" if len(needing) == 1 else "need"
            _fail(
                f"{names} {verb} {feature}, so --without {feature} can't leave it out. Leave {them} out too, or keep "
                f"{feature}.",
                2,
            )
    for feature, name in chosen:
        if feature not in selection.features:
            _fail(
                f"-o {feature}.{name}={chosen[(feature, name)]} sets an option of {feature}, which this selection doesn't "
                f"include. Add --with {feature}, or leave the option out.",
                2,
            )
    return asked, selection


def _recorded(source: Source, tree: Tree, target: Path) -> str:
    """The source as the lock records it (spec 4): a ``PATH`` relative to the project's own directory, a ``gh:`` or
    ``git+`` one with the ref it resolved to, each with its ``#SUBDIR``."""
    subdir = f"#{source.subdir}" if source.subdir else ""
    if source.kind == "path":
        relative = Path(os.path.relpath(Path(source.location).resolve(), target.resolve())).as_posix()
        return (relative if relative == ".." or relative.startswith("../") else f"./{relative}") + subdir
    where = f"gh:{source.location}" if source.kind == "gh" else source.location
    return f"{where}@{tree.ref}{subdir}"


def _summary(
    name: str,
    catalog: Blueprint,
    selection: Selection,
    chosen: Mapping[tuple[str, str], str],
    created: Created,
    directory: str,
) -> str:
    """What ``new`` wrote: the project and its blueprint, the closed selection, each feature added and the one that
    needed it, the options chosen in catalog order, how many files it wrote and where, the files it replaced, then
    "Next:" with the ``cd`` into it."""
    lines = [f"{name}  ({catalog.info.name} {catalog.info.version})", f"  features  {' '.join(selection.features)}"]
    if pulled := [feature for feature in selection.features if selection.pulled_by.get(feature) is not None]:
        lines.append(f"  added     {', '.join(f'{feature} (needed by {selection.pulled_by[feature]})' for feature in pulled)}")
    options = [
        f"{feature.name}.{option}={chosen[(feature.name, option)]}"
        for feature in catalog.features
        for option in feature.options
        if (feature.name, option) in chosen
    ]
    if options:
        lines.append(f"  options   {' '.join(options)}")
    where = shown(directory)
    shown_where = where if where.startswith((".", "/")) else f"./{where}"
    lines.append(f"wrote {len(created.written)} files in {shown_where}")
    if created.replaced:
        lines.append(f"replaced  {' '.join(shown(path) for path in created.replaced)}")
    into = f"./{where}" if where.startswith("-") else where
    return "\n".join([*lines, "", "Next:", f"  cd {shlex.quote(into)}"])


def _unreadable(error: OSError) -> str:
    where = f"{shown(str(error.filename))}: " if error.filename else ""
    return f"{where}{error.strerror or error}. Fix that, then run fastro new again."
