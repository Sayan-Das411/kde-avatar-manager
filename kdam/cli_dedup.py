"""cli_dedup.py — `kdam dedup` group and subcommands for visual duplicate detection."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import click
from rich.progress import (
    BarColumn,
    MofNCompleteColumn,
    Progress,
    SpinnerColumn,
    TaskID,
    TaskProgressColumn,
    TextColumn,
    TimeElapsedColumn,
)
from rich.table import Table

from . import dedup as dedup_mod
from ._cli_shared import (
    _complete_configured_dirs,
    _complete_image_name,
    _resolve_image_path,
    console,
    load_config,
    save_config,
)
from .db import ImageDB


class _DedupGroup(click.Group):
    """Click group that routes `kdam dedup [targets/options]` to `scan` automatically."""

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        if not args:
            return super().parse_args(ctx, ["scan"])
        if args[0] in ("--help", "-h"):
            return super().parse_args(ctx, args)
        if args[0] in self.commands:
            return super().parse_args(ctx, args)
        return super().parse_args(ctx, ["scan", *args])


@click.group(name="dedup", cls=_DedupGroup)
def dedup_cmd() -> None:
    """Find and resolve exact and visually duplicate avatar images.

    \b
    HOW DEDUP WORKS:
    ─────────────────────────────────────────────────────────────────────────────
    Uses a 3-stage pipeline built for large (100k+) image libraries:
      1. Exact digest    — instant byte-level match (BLAKE2b).
      2. Multi-view hash — full, horizontal flip, and side/center crop hashes
                           cached in ~/.kde-avatar-manager/dedup.db.
      3. Geometric proof — ORB + RANSAC alignment + overlap correlation so
                           side-cropped, resized, re-encoded, and mirrored copies
                           match while different photos of the same person stay
                           separate.

    \b
    DEFAULT & TARGET MODES:
      kdam dedup                         — Check all images registered in kdam
      kdam dedup -d <dir> [--depth N]    — Check registered or arbitrary folder(s)
      kdam dedup <dir1> <dir2>           — Compare unrelated folders (no registration)
      kdam dedup <img1> <img2>           — Compare specific images
      kdam dedup "*.jpg"                 — Compare wildcard/glob-matched files

    \b
    SUB-COMMANDS:
      kdam dedup scan [TARGETS...]       — Scan for duplicates (default action)
      kdam dedup ignore <img1> <img2>    — Mark a pair as NOT duplicates
      kdam dedup unignore <img1> <img2>  — Remove an ignored pair
      kdam dedup ignored                 — List all ignored pairs
      kdam dedup stats                   — Show dedup index statistics
      kdam dedup prune                   — Remove missing files from dedup cache
    """


def _fmt_size(num_bytes: int) -> str:
    if num_bytes >= 1024 * 1024:
        return f"{num_bytes / (1024 * 1024):.1f} MB"
    if num_bytes >= 1024:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes} B"


def _member_status_label(path: str, db: ImageDB, panic_r: str | None, current_r: str | None) -> str:
    entry = db.get(path)
    tags: list[str] = []
    if panic_r and path == panic_r:
        tags.append("[magenta]panic[/magenta]")
    if current_r and path == current_r:
        tags.append("[bold cyan]current[/bold cyan]")
    if entry is None:
        tags.append("[dim]unregistered[/dim]")
    elif not entry.configured:
        tags.append("[yellow]unconfigured[/yellow]")
    elif entry.enabled:
        tags.append("[green]active[/green]")
    else:
        tags.append("[dim]disabled[/dim]")
    return ", ".join(tags)


def _apply_resolution_action(
    keeper: dedup_mod.ImageFingerprint,
    others: list[dedup_mod.ImageFingerprint],
    action: str,
    db: ImageDB,
    config: Any,
    dedup_db: dedup_mod.DedupDB,
    dry_run: bool,
) -> tuple[int, int, int]:
    """Apply disable / remove / delete action to *others*.

    Returns (disabled_count, removed_count, deleted_count).
    """
    panic_r = str(Path(config.panic.path).resolve()) if config.panic.path else None
    disabled_n = 0
    removed_n = 0
    deleted_n = 0
    cfg_dirty = False
    db_dirty = False
    dedup_remove: list[str] = []

    for m in others:
        if panic_r and m.path == panic_r and action == "delete":
            console.print(f"  [yellow]Skipping delete of configured panic image: {m.path}[/yellow]")
            continue

        if dry_run:
            if action == "disable":
                console.print(f"  [dim][dry-run] Would disable in registry: {m.path}[/dim]")
            elif action == "remove":
                console.print(f"  [dim][dry-run] Would remove from registry: {m.path}[/dim]")
            elif action == "delete":
                console.print(f"  [dim][dry-run] Would DELETE file and clean registry: {m.path}[/dim]")
            continue

        entry = db.get(m.path)
        if action == "disable":
            if entry is not None and entry.enabled:
                entry.enabled = False
                db.set(m.path, entry)
                db_dirty = True
                disabled_n += 1
            if m.path in config.state.deck:
                config.state.deck = [p for p in config.state.deck if p != m.path]
                cfg_dirty = True

        elif action in ("remove", "delete"):
            if entry is not None:
                db.remove(m.path)
                db_dirty = True
                removed_n += 1
            if m.path in config.state.deck:
                config.state.deck = [p for p in config.state.deck if p != m.path]
                cfg_dirty = True

            if action == "delete":
                try:
                    Path(m.path).unlink(missing_ok=True)
                    deleted_n += 1
                    dedup_remove.append(m.path)
                except OSError as exc:
                    console.print(f"  [red]Could not delete {m.path}: {exc}[/red]")
                    continue
                if config.state.last_image_path:
                    try:
                        if str(Path(config.state.last_image_path).resolve()) == m.path:
                            config.state.last_image_path = keeper.path if db.has(keeper.path) else None
                            cfg_dirty = True
                    except OSError:
                        pass

    if db_dirty:
        db.save()
    if cfg_dirty:
        save_config(config)
    if dedup_remove:
        dedup_db.remove_paths(dedup_remove)

    return disabled_n, removed_n, deleted_n


def _print_group(
    grp: dedup_mod.DuplicateGroup,
    keeper: dedup_mod.ImageFingerprint | None,
    db: ImageDB,
    panic_r: str | None,
    current_r: str | None,
) -> None:
    t = Table(
        title=(
            f"[bold]Group {grp.group_id}[/bold] — [cyan]{grp.kind}[/cyan] (confidence {grp.confidence:.0%})"
        ),
        show_header=True,
        header_style="bold cyan",
        border_style="dim",
    )
    t.add_column("#", width=3, justify="right")
    t.add_column("Resolution", width=11)
    t.add_column("Size", width=9, justify="right")
    t.add_column("kdam Status", width=22)
    t.add_column("Path", overflow="fold")

    for idx, m in enumerate(grp.members, 1):
        res_str = f"{m.width}×{m.height}"
        sz_str = _fmt_size(m.file_size)
        status_str = _member_status_label(m.path, db, panic_r, current_r)
        if keeper and m.path == keeper.path:
            status_str = f"[bold green]KEEP[/bold green] ({status_str})"
        t.add_row(str(idx), res_str, sz_str, status_str, m.path)

    console.print(t)


def _interactive_review(
    groups: list[dedup_mod.DuplicateGroup],
    keep_strategy: str,
    db: ImageDB,
    config: Any,
    dedup_db: dedup_mod.DedupDB,
    dry_run: bool,
) -> None:
    panic_r = str(Path(config.panic.path).resolve()) if config.panic.path else None
    current_r: str | None = None
    if config.state.last_image_path:
        try:
            current_r = str(Path(config.state.last_image_path).resolve())
        except OSError:
            pass

    for grp in groups:
        default_keeper = dedup_mod.choose_keeper(grp.members, keep_strategy, config, db)
        _print_group(grp, default_keeper, db, panic_r, current_r)
        console.print(
            "[dim]Actions: [bold]k[/bold]=keep one & disable others  "
            "[bold]r[/bold]=keep & remove from registry  "
            "[bold]d[/bold]=keep & DELETE files  "
            "[bold]n[/bold]=not duplicates (ignore)  "
            "[bold]s[/bold]=skip  "
            "[bold]q[/bold]=quit[/dim]"
        )
        choice = click.prompt("Choice", default="s", show_default=True).strip().lower()
        if choice == "q":
            console.print("[dim]Stopped interactive review.[/dim]")
            return
        if choice == "s":
            continue
        if choice == "n":
            if dry_run:
                console.print("  [dim][dry-run] Would ignore all pairs in this group.[/dim]")
                continue
            added = 0
            for i in range(len(grp.members)):
                for j in range(i + 1, len(grp.members)):
                    dedup_db.ignore_pair(grp.members[i].path, grp.members[j].path)
                    added += 1
            console.print(f"  [green]✓ Ignored {added} pair(s) in this group.[/green]")
            continue

        if choice not in ("k", "r", "d"):
            console.print("[dim]Unrecognized choice — skipping group.[/dim]")
            continue

        default_idx = grp.members.index(default_keeper) + 1
        keep_idx = click.prompt(
            f"Keep which image [1-{len(grp.members)}]",
            type=click.IntRange(1, len(grp.members)),
            default=default_idx,
        )
        keeper = grp.members[keep_idx - 1]
        others = [m for m in grp.members if m.path != keeper.path]

        if choice == "d" and not dry_run:
            if not click.confirm(
                f"Permanently delete {len(others)} duplicate file(s) from disk?",
                default=False,
            ):
                console.print("[dim]Delete cancelled.[/dim]")
                continue

        action_map = {"k": "disable", "r": "remove", "d": "delete"}
        dis_n, rem_n, del_n = _apply_resolution_action(
            keeper, others, action_map[choice], db, config, dedup_db, dry_run
        )
        if not dry_run:
            console.print(
                f"  [green]✓ Kept {Path(keeper.path).name}[/green] "
                f"(disabled={dis_n}, removed={rem_n}, deleted={del_n})"
            )


@dedup_cmd.command(name="scan")
@click.argument("targets", nargs=-1, required=False)
@click.option(
    "--dir",
    "-d",
    "dirs",
    multiple=True,
    shell_complete=_complete_configured_dirs,
    help="Directory to include (registered or external). Repeatable.",
)
@click.option(
    "--depth",
    "-L",
    default="all",
    show_default=True,
    help="Max directory depth (1 = top-level only, N = N levels, 'all' = unlimited).",
)
@click.option(
    "--sensitivity",
    "-s",
    type=click.Choice(["strict", "balanced", "relaxed"], case_sensitive=False),
    default="balanced",
    show_default=True,
    help="Visual match sensitivity.",
)
@click.option("--exact-only", is_flag=True, help="Only check exact byte-identical duplicates.")
@click.option("--reindex", is_flag=True, help="Recompute fingerprints ignoring cache.")
@click.option("--workers", "-w", type=int, default=None, help="Parallel worker count.")
@click.option(
    "--keep",
    type=click.Choice(
        ["configured", "highest-res", "largest", "newest", "oldest", "first"],
        case_sensitive=False,
    ),
    default="configured",
    show_default=True,
    help="Strategy to choose which copy to keep when acting on duplicates.",
)
@click.option("--interactive", "-i", is_flag=True, help="Review each duplicate group interactively.")
@click.option(
    "--disable-dupes",
    is_flag=True,
    help="Disable non-kept duplicates in kdam's registry (keeps files on disk).",
)
@click.option(
    "--remove-from-registry",
    is_flag=True,
    help="Remove non-kept duplicates from kdam's registry (keeps files on disk).",
)
@click.option(
    "--delete-file",
    is_flag=True,
    help="Delete non-kept duplicate files from disk (prompts unless --yes).",
)
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation prompt on --delete-file.")
@click.option("--dry-run", is_flag=True, help="Preview actions without changing files or registry.")
@click.option("--json", "as_json", is_flag=True, help="Print results as JSON.")
def dedup_scan(
    targets: tuple[str, ...],
    dirs: tuple[str, ...],
    depth: str,
    sensitivity: str,
    exact_only: bool,
    reindex: bool,
    workers: int | None,
    keep: str,
    interactive: bool,
    disable_dupes: bool,
    remove_from_registry: bool,
    delete_file: bool,
    yes: bool,
    dry_run: bool,
    as_json: bool,
) -> None:
    """Scan registered kdam images, directories, files, or wildcards for duplicates."""
    try:
        parsed_depth = dedup_mod.parse_depth(depth)
    except ValueError:
        console.print(f"[red]Invalid --depth value {depth!r}. Use a positive integer or 'all'.[/red]")
        raise SystemExit(1) from None

    config = load_config()
    db = ImageDB()
    dedup_db = dedup_mod.DedupDB()

    try:
        files, missing_n, has_external = dedup_mod.collect_target_files(
            targets=targets,
            dirs=dirs,
            depth=parsed_depth,
            config=config,
            db=db,
        )
    except FileNotFoundError as exc:
        console.print(f"[red]{exc}[/red]")
        raise SystemExit(1) from None

    if not files:
        if as_json:
            click.echo(json.dumps({"scanned_count": 0, "groups": []}, indent=2))
        else:
            console.print("[yellow]No existing image files found to compare.[/yellow]")
        return

    show_progress = (not as_json) and console.is_terminal
    stage_labels = {
        "indexing": "Indexing fingerprints",
        "candidates": "Candidate hash search",
        "verifying": "Geometric verification",
    }
    stage_tasks: dict[str, TaskID] = {}

    if show_progress:
        console.print()

    with Progress(
        SpinnerColumn(spinner_name="dots", style="bold cyan"),
        TextColumn("[bold cyan]{task.description:<24}[/bold cyan]"),
        BarColumn(bar_width=32, style="bright_black", complete_style="cyan", finished_style="green"),
        MofNCompleteColumn(),
        TaskProgressColumn(),
        TimeElapsedColumn(),
        TextColumn("[dim]{task.fields[detail]}[/dim]"),
        console=console,
        disable=not show_progress,
        transient=False,
    ) as progress:

        def _on_progress(stage: str, completed: int, total: int, detail: str) -> None:
            task_id = stage_tasks.get(stage)
            if task_id is None:
                label = stage_labels.get(stage, stage.capitalize())
                task_id = progress.add_task(label, total=max(1, total), detail=detail)
                stage_tasks[stage] = task_id
            progress.update(
                task_id,
                total=max(1, total),
                completed=min(completed, max(1, total)),
                detail=detail,
            )

        res = dedup_mod.find_duplicates(
            files,
            dedup_db,
            sensitivity=sensitivity.lower(),
            exact_only=exact_only,
            reindex=reindex,
            workers=workers,
            progress_cb=_on_progress if show_progress else None,
        )

    if as_json:
        payload = {
            "scanned_count": res.scanned_count,
            "newly_indexed": res.newly_indexed,
            "skipped_unreadable": res.skipped_unreadable,
            "missing_targets": missing_n,
            "ignored_edges_skipped": res.ignored_edges_skipped,
            "external_targets": has_external,
            "groups": [
                {
                    "group_id": g.group_id,
                    "kind": g.kind,
                    "confidence": g.confidence,
                    "keeper": dedup_mod.choose_keeper(g.members, keep.lower(), config, db).path,
                    "members": [
                        {
                            "path": m.path,
                            "width": m.width,
                            "height": m.height,
                            "file_size": m.file_size,
                            "in_kdam": db.has(m.path),
                        }
                        for m in g.members
                    ],
                    "edges": [
                        {
                            "path_a": e.path_a,
                            "path_b": e.path_b,
                            "kind": e.kind,
                            "confidence": e.confidence,
                            "inliers": e.inliers,
                            "ncc": e.ncc,
                            "hash_distance": e.hash_distance,
                        }
                        for e in g.edges
                    ],
                }
                for g in res.groups
            ],
        }
        click.echo(json.dumps(payload, indent=2))
        return

    scope_note = "registered + external targets" if has_external else "kdam scope"
    console.print(
        f"\n[bold]KDAM Duplicate Scan[/bold] [dim]({scope_note}, {res.scanned_count} image(s), "
        f"{res.newly_indexed} newly indexed, sensitivity={sensitivity.lower()})[/dim]"
    )
    if missing_n:
        console.print(f"[dim]Skipped {missing_n} missing target(s).[/dim]")
    if res.skipped_unreadable:
        console.print(f"[yellow]Skipped {res.skipped_unreadable} unreadable image(s).[/yellow]")
    if res.ignored_edges_skipped:
        console.print(f"[dim]Ignored {res.ignored_edges_skipped} whitelisted pair(s).[/dim]")

    if not res.groups:
        console.print("[green]✓ No duplicates found.[/green]\n")
        return

    total_dupes = sum(len(g.members) - 1 for g in res.groups)
    console.print(
        f"[yellow]Found {len(res.groups)} duplicate group(s) ({total_dupes} extra copy/copies).[/yellow]\n"
    )

    if interactive:
        _interactive_review(res.groups, keep.lower(), db, config, dedup_db, dry_run)
        return

    panic_r = str(Path(config.panic.path).resolve()) if config.panic.path else None
    current_r: str | None = None
    if config.state.last_image_path:
        try:
            current_r = str(Path(config.state.last_image_path).resolve())
        except OSError:
            pass

    auto_action: str | None = None
    if delete_file:
        auto_action = "delete"
    elif remove_from_registry:
        auto_action = "remove"
    elif disable_dupes:
        auto_action = "disable"

    keepers: list[
        tuple[dedup_mod.DuplicateGroup, dedup_mod.ImageFingerprint, list[dedup_mod.ImageFingerprint]]
    ] = []
    for g in res.groups:
        keeper = dedup_mod.choose_keeper(g.members, keep.lower(), config, db)
        others = [m for m in g.members if m.path != keeper.path]
        keepers.append((g, keeper, others))
        _print_group(g, keeper, db, panic_r, current_r)

    if auto_action is None:
        console.print(
            "[dim]Tip: Use [bold]--interactive[/bold] (-i) to review, "
            "[bold]--disable-dupes[/bold] / [bold]--remove-from-registry[/bold] / "
            "[bold]--delete-file[/bold] to resolve, or "
            "[bold]kdam dedup ignore <img1> <img2>[/bold] to whitelist a pair.[/dim]\n"
        )
        return

    if auto_action == "delete" and not dry_run and not yes:
        total_del = sum(len(others) for _, _, others in keepers)
        if not click.confirm(
            f"Permanently delete {total_del} non-kept duplicate file(s) from disk?",
            default=False,
        ):
            console.print("[dim]Cancelled — no files deleted.[/dim]")
            return

    tot_dis = tot_rem = tot_del = 0
    for _, keeper, others in keepers:
        d_n, r_n, del_n = _apply_resolution_action(keeper, others, auto_action, db, config, dedup_db, dry_run)
        tot_dis += d_n
        tot_rem += r_n
        tot_del += del_n

    if not dry_run:
        console.print(
            f"[green]✓ Resolved {len(keepers)} group(s):[/green] "
            f"disabled={tot_dis}, removed={tot_rem}, deleted={tot_del}\n"
        )


def _resolve_dedup_arg(query: str, db: ImageDB) -> str:
    p = Path(query).expanduser()
    if p.exists():
        return str(p.resolve())
    resolved = _resolve_image_path(query, db, interactive=True)
    if resolved:
        return str(Path(resolved).resolve())
    return str(p.resolve())


@dedup_cmd.command(name="ignore")
@click.argument("image_a", shell_complete=_complete_image_name)
@click.argument("image_b", shell_complete=_complete_image_name)
def dedup_ignore(image_a: str, image_b: str) -> None:
    """Mark two images as NOT duplicates so future scans skip the pair."""
    db = ImageDB()
    pa = _resolve_dedup_arg(image_a, db)
    pb = _resolve_dedup_arg(image_b, db)
    dedup_db = dedup_mod.DedupDB()
    try:
        ca, cb = dedup_db.ignore_pair(pa, pb)
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        raise SystemExit(1) from None
    console.print(f"[green]✓ Ignored pair:[/green] {Path(ca).name} ↔ {Path(cb).name}")
    console.print(f"  [dim]{ca}[/dim]")
    console.print(f"  [dim]{cb}[/dim]")


@dedup_cmd.command(name="unignore")
@click.argument("image_a", shell_complete=_complete_image_name)
@click.argument("image_b", shell_complete=_complete_image_name)
def dedup_unignore(image_a: str, image_b: str) -> None:
    """Remove an ignored pair so future scans can match them again."""
    db = ImageDB()
    pa = _resolve_dedup_arg(image_a, db)
    pb = _resolve_dedup_arg(image_b, db)
    dedup_db = dedup_mod.DedupDB()
    if dedup_db.unignore_pair(pa, pb):
        console.print(f"[green]✓ Removed ignore rule:[/green] {Path(pa).name} ↔ {Path(pb).name}")
    else:
        console.print("[yellow]Pair was not in the ignore list.[/yellow]")


@dedup_cmd.command(name="ignored")
def dedup_ignored() -> None:
    """List all image pairs marked as not duplicates."""
    dedup_db = dedup_mod.DedupDB()
    pairs = dedup_db.list_ignored()
    if not pairs:
        console.print("[dim]No ignored pairs.[/dim]")
        return

    t = Table(show_header=True, header_style="bold cyan", border_style="dim", show_lines=True)
    t.add_column("#", width=4, justify="right")
    t.add_column("Ignored Pair", ratio=1, overflow="fold")
    t.add_column("Ignored At", width=19)
    for idx, (a, b, ts) in enumerate(pairs, 1):
        pair_text = f"[bold]{Path(a).name}[/bold] ↔ [bold]{Path(b).name}[/bold]\n[dim]{a}\n{b}[/dim]"
        t.add_row(str(idx), pair_text, ts[:19].replace("T", " "))
    console.print(t)


@dedup_cmd.command(name="stats")
def dedup_stats() -> None:
    """Show statistics for the duplicate detection index."""
    st = dedup_mod.DedupDB().stats()
    console.print("\n[bold]KDAM Dedup Index Stats[/bold]")
    console.print(f"  Database       : {st['db_path']} ({_fmt_size(st['db_bytes'])})")
    console.print(f"  Indexed images : {st['indexed_images']}")
    console.print(f"  Exact clusters : {st['cached_exact_groups']}")
    console.print(f"  Ignored pairs  : {st['ignored_pairs']}\n")


@dedup_cmd.command(name="prune")
def dedup_prune() -> None:
    """Remove cached fingerprints and ignore rules for deleted files."""
    removed = dedup_mod.DedupDB().prune_missing()
    console.print(f"[green]✓ Pruned {removed} missing entry(ies) from dedup cache.[/green]")
