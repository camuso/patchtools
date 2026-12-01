"""Rich-based terminal UI for interactive mr-review sessions.

Provides the main menu, config menu, MR ack/nack menu, and helpers
for prompts, directory selection, and editor selection.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

from rich.console import Console
from rich.prompt import Confirm, IntPrompt, Prompt
from rich.table import Table
from rich.text import Text

from . import __version__
from .config import Config
from .utils import (
    git_get_current_branch,
    git_get_head_oneline,
    git_get_last_tag,
    git_is_repo,
    get_patch_files,
)

console = Console()


def _context_line(cfg: Config) -> str:
    """Build a cwd/repo/MR context string shown on every menu refresh.

    Always uses the live working directory so the user can see which
    directory is active after switching repos or changing directories.
    """
    cwd = os.getcwd()
    mr = cfg.current_mr
    if mr:
        return f"cwd: {cwd}  MR: {mr}"
    return f"cwd: {cwd}"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def prompt_directory(label: str, current: Optional[Path] = None) -> Optional[Path]:
    """Prompt user for a directory path."""
    if current:
        console.print(f"  Current {label}: [bold]{current}[/bold]")
        console.print("  Press Enter to keep, or type a new path (q to cancel):")

    val = Prompt.ask(f"  {label}", default=str(current) if current else "")
    if val.lower() == "q":
        return current

    p = Path(val).expanduser().resolve()
    if not p.exists():
        from .utils import confirm
        if confirm(f"  {p} does not exist. Create it?"):
            p.mkdir(parents=True, exist_ok=True)
        else:
            return current
    return p


def prompt_editor() -> str:
    """Prompt user to select a diff editor."""
    from .utils import prompt_key
    console.print("\n  Select a diff editor:")
    console.print("  [bold]1[/bold] - vimdiff")
    console.print("  [bold]2[/bold] - meld")
    console.print("  [bold]3[/bold] - tkdiff")
    console.print("  [bold]4[/bold] - emacs")

    choice = prompt_key("  Choice", valid={"1", "2", "3", "4"})
    editors = {"1": "vimdiff", "2": "meld", "3": "tkdiff", "4": "emacs"}
    return editors[choice]


def prompt_remote_dir_and_branch(
    cfg: Config,
) -> tuple[Optional[Path], str, str]:
    """Prompt user for upstream directory, remote repo, and branch."""
    remote_dir = prompt_directory("Upstream directory", cfg.remote_dir)
    if not remote_dir or not remote_dir.is_dir():
        return None, "", ""

    # List remotes in that directory
    from .utils import run_git
    r = run_git("remote", cwd=remote_dir, check=False)
    remotes = [x.strip() for x in r.stdout.strip().splitlines() if x.strip()]

    if not remotes:
        console.print("[bold red]No remotes found in upstream directory.[/bold red]")
        return remote_dir, "", ""

    if len(remotes) == 1:
        repo = remotes[0]
    else:
        console.print("\n  Available remotes:")
        for i, rem in enumerate(remotes, 1):
            console.print(f"  [bold]{i}[/bold] - {rem}")
        idx = IntPrompt.ask(
            "  Select remote",
            choices=[str(i) for i in range(1, len(remotes) + 1)],
        )
        repo = remotes[idx - 1]

    # List branches for selected remote
    r = run_git("branch", "-r", cwd=remote_dir, check=False)
    branches = []
    for line in r.stdout.strip().splitlines():
        line = line.strip()
        if "->" in line:
            continue
        if line.startswith(f"{repo}/"):
            branches.append(line.split("/", 1)[1])

    if not branches:
        console.print(f"[bold red]No branches for remote {repo}.[/bold red]")
        return remote_dir, repo, ""

    if len(branches) == 1:
        branch = branches[0]
    else:
        console.print(f"\n  Branches in {repo}:")
        for i, br in enumerate(branches, 1):
            console.print(f"  [bold]{i}[/bold] - {br}")
        idx = IntPrompt.ask(
            "  Select branch",
            choices=[str(i) for i in range(1, len(branches) + 1)],
        )
        branch = branches[idx - 1]

    return remote_dir, repo, branch


# ---------------------------------------------------------------------------
# Repo selection
# ---------------------------------------------------------------------------

def select_repo(cfg: Config) -> bool:
    """Present discovered kernel repos and let user switch.

    Returns True if the working directory was changed, False otherwise.
    """
    from .repos import get_repos
    from .utils import prompt_key

    repos = get_repos()
    if not repos:
        console.print("[yellow]  No kernel repos found. Triggering rescan...[/yellow]")
        repos = get_repos(force_rescan=True)
        if not repos:
            console.print("[bold red]  No kernel repos discovered on this system.[/bold red]")
            return False

    cwd = os.getcwd()

    S = "      "  # 6-space submenu indent
    while True:
        console.print(f"\n{S}[bold]Kernel Repositories[/bold]")
        console.print(f"{S}[bold cyan]{_context_line(cfg)}[/bold cyan]")
        for i, repo in enumerate(repos, 1):
            marker = "  <-- current" if os.path.realpath(repo) == os.path.realpath(cwd) else ""
            console.print(f"{S}[bold bright_magenta]{i:3d}[/bold bright_magenta]  [bold bright_magenta]{repo}[/bold bright_magenta][bold green]{marker}[/bold green]")

        console.print(f"\n{S}[bold]R[/bold]  Rescan filesystem")
        console.print(f"{S}[bold]q[/bold]  Cancel")

        if len(repos) < 10:
            choice = prompt_key(f"\n{S}Enter number, R, or q")
        else:
            choice = Prompt.ask(f"\n{S}Enter number, R, or q").strip()

        if choice.lower() == "q":
            return False
        if choice.upper() == "R":
            from .repos import get_repos
            console.print()
            repos = get_repos(force_rescan=True)
            cwd = os.getcwd()
            if not repos:
                console.print("[bold red]  No kernel repos discovered.[/bold red]")
                return False
            continue

        if not choice.isdigit():
            continue
        idx = int(choice)
        if idx < 1 or idx > len(repos):
            console.print(f"[yellow]  Please enter 1-{len(repos)}[/yellow]")
            continue

        target = repos[idx - 1]
        if not os.path.isdir(target):
            console.print(f"[bold red]  {target} no longer exists.[/bold red]")
            continue
        if not os.path.isdir(os.path.join(target, ".git")):
            console.print(f"[bold red]  {target} is not a git repo.[/bold red]")
            continue

        os.chdir(target)
        cfg.reload(target)
        if not cfg.outdir:
            outdir = Path(target) / ".data" / "patches" / "work"
            outdir.mkdir(parents=True, exist_ok=True)
            cfg.set("outdir", outdir)
        if not cfg.indir:
            indir = Path(target) / ".patches"
            if indir.is_dir():
                cfg.set("indir", indir)
        cfg.save()
        console.print(f"[bold green]  Switched to {target}[/bold green]")
        return True


# ---------------------------------------------------------------------------
# Config menu
# ---------------------------------------------------------------------------

def config_menu(cfg: Config):
    """Interactive configuration menu."""
    S = "      "  # 6-space submenu indent
    while True:
        remote_str = f"{cfg.remote_dir} : {cfg.remote_repo}/{cfg.remote_branch}"

        console.print(f"\n{S}[bold]Configuration[/bold]")
        console.print(f"{S}[bold cyan]{_context_line(cfg)}[/bold cyan]")
        console.print(f"{S}[bold]d[/bold]  Patch directory      : [bold]{cfg.indir or '(not set)'}[/bold]")
        console.print(f"{S}[bold]w[/bold]  Work directory       : [bold]{cfg.outdir or '(not set)'}[/bold]")
        console.print(f"{S}[bold]u[/bold]  Upstream dir/branch  : [bold]{remote_str}[/bold]")
        console.print(f"{S}[bold]e[/bold]  Diff editor          : [bold]{cfg.editor}[/bold]")
        console.print(f"{S}[bold]f[/bold]  Patch validation fuzz: [bold]{cfg.patchvalfuzz}[/bold]")
        console.print(f"{S}[bold]v[/bold]  Verbose mode         : [bold]{'ON' if cfg.verbose else 'OFF'}[/bold]")
        console.print(f"{S}[bold]s[/bold]  Auto seek fixes      : [bold]{'ON' if cfg.seek_fixes else 'OFF'}[/bold]")
        console.print(f"{S}[bold]t[/bold]  Mega-merge threshold : [bold]{cfg.mega_merge_threshold}[/bold]")
        console.print(f"{S}[bold]m[/bold]  Mega-merge strategy  : [bold]{cfg.mega_merge_default_strategy}[/bold]")
        console.print()
        console.print(f"{S}[bold cyan]Review Prompts[/bold cyan]")
        console.print(f"{S}[bold]1[/bold]  Ask before continuing: [bold]{'ON' if cfg.ask_continue else 'OFF'}[/bold]")
        console.print(f"{S}[bold]2[/bold]  Ask before replacing : [bold]{'ON' if cfg.ask_replace else 'OFF'}[/bold]")
        console.print(f"{S}[bold]3[/bold]  Ask before MR actions: [bold]{'ON' if cfg.ask_commit else 'OFF'}[/bold]")
        console.print(f"{S}[bold]4[/bold]  Show comments first  : [bold]{'ON' if cfg.show_comments else 'OFF'}[/bold]")
        console.print(f"{S}[bold]q[/bold]  Return to main menu")

        from .utils import prompt_key
        choice = prompt_key(f"\n{S}Enter one of the above")

        if choice == "q":
            cfg.save()
            return
        elif choice == "d":
            p = prompt_directory("Patch directory", cfg.indir)
            if p:
                cfg.set("indir", p)
        elif choice == "w":
            p = prompt_directory("Work directory", cfg.outdir)
            if p:
                cfg.set("outdir", p)
        elif choice == "u":
            rd, repo, branch = prompt_remote_dir_and_branch(cfg)
            if rd:
                cfg.set("remote_dir", rd)
                cfg.set("remote_repo", repo)
                cfg.set("remote_branch", branch)
        elif choice == "e":
            cfg.set("editor", prompt_editor())
        elif choice == "f":
            fuzz = prompt_key(
                "  Fuzz level (0=exact, 1=icase, 2=no commas, 3=no punct)",
                valid={"0", "1", "2", "3"},
            )
            cfg.set("patchvalfuzz", int(fuzz))
        elif choice == "v":
            cfg.set("b_verbose", not cfg.verbose)
        elif choice == "s":
            cfg.set("b_seekfixes", not cfg.seek_fixes)
        elif choice == "t":
            val = IntPrompt.ask(
                "  Mega-merge threshold (commit count)",
                default=cfg.mega_merge_threshold,
            )
            cfg.set("mega_merge_threshold", val)
        elif choice == "m":
            strat = Prompt.ask(
                "  Strategy",
                choices=["prompt", "group", "filter", "skip"],
                default=cfg.mega_merge_default_strategy,
            )
            cfg.set("mega_merge_default_strategy", strat)
        elif choice == "1":
            cfg.set("b_ask_continue", not cfg.ask_continue)
        elif choice == "2":
            cfg.set("b_ask_replace", not cfg.ask_replace)
        elif choice == "3":
            cfg.set("b_ask_commit", not cfg.ask_commit)
        elif choice == "4":
            cfg.set("b_show_comments", not cfg.show_comments)

        cfg.save()


# ---------------------------------------------------------------------------
# MR ack/nack menu
# ---------------------------------------------------------------------------

def acknack_menu(cfg: Config, conflict_count: int = 0) -> Optional[str]:
    """Interactive MR approval/rejection menu.

    Returns an action string or None to quit:
      'new_mr', 'list_mr', 'review', or None
    """
    from .mr import (
        mr_approve, mr_unapprove, mr_block, mr_comment,
        mr_show, display_mr_list, mr_list, select_mr_from_list,
    )

    mr_num = cfg.current_mr
    if not mr_num:
        console.print("[yellow]No MR currently selected.[/yellow]")
        return None

    S = "      "  # 6-space submenu indent
    while True:
        console.print(f"\n{S}[bold]Merge Request Review: MR {mr_num}[/bold]")
        console.print(f"{S}[bold cyan]{_context_line(cfg)}[/bold cyan]")

        reviewed = cfg.get_bool("b_reviewed")
        acked = cfg.get_bool("b_acked")
        nacked = cfg.get_bool("b_nacked")

        if reviewed:
            if acked:
                console.print(f"{S}Status: [bold green]Approved[/bold green]")
            elif nacked:
                console.print(f"{S}Status: [bold red]Blocked[/bold red]")

        console.print(f"{S}[bold]a[/bold]  Approve")
        console.print(f"{S}[bold]A[/bold]  Approve with comment")
        console.print(f"{S}[bold]b[/bold]  Block and start discussion")
        console.print(f"{S}[bold]u[/bold]  Unapprove")
        console.print(f"{S}[bold]c[/bold]  Comment only")
        console.print(f"{S}[bold]v[/bold]  View comments for {mr_num}")
        console.print(f"{S}[bold]H[/bold]  Review history")
        console.print(f"{S}[bold]W[/bold]  Select a working repo")
        console.print(f"{S}[bold]M[/bold]  Review another MR")
        console.print(f"{S}[bold]m[/bold]  Display list of MRs")
        console.print(f"{S}[bold]P[/bold]  Review diffs for {mr_num}")
        console.print(f"{S}[bold]D[/bold]  Review all diffs (conflicts or not)")
        console.print(f"{S}[bold]q[/bold]  Return to main menu")

        from .utils import prompt_key, confirm as confirm_key
        choice = prompt_key(f"\n{S}Enter one of the above")

        from .history import update_history
        patch_count = len(get_patch_files(cfg.indir)) if cfg.indir else 0

        if choice == "q":
            return None
        elif choice in ("a", "A"):
            # Check cached MR comments for prior approval
            mrcomments_file = cfg.outdir / "mrcomments.log" if cfg.outdir else None
            if mrcomments_file and mrcomments_file.exists():
                from .gitlab_api import get_user
                lab_user = get_user()
                comments_text = mrcomments_file.read_text(errors="replace")
                if lab_user and "Approved By" in comments_text:
                    for cline in comments_text.splitlines():
                        if "Approved By" in cline and lab_user in cline:
                            console.print(
                                f"[yellow]  MR {mr_num} is already approved "
                                f"by you.[/yellow]"
                            )
                            break

            with_comment = (choice == "A")
            if not cfg.ask_commit or confirm_key(f"  Approve MR {mr_num}?"):
                from .mr import is_approve_informational
                ok, err = mr_approve(mr_num, with_comment=with_comment)
                if ok:
                    action = "Approved with comment" if with_comment else "Approved"
                    cfg.set("b_acked", True)
                    cfg.set("b_nacked", False)
                    cfg.set("b_reviewed", True)
                    cfg.save()
                    update_history(mr_num, action, patch_count, conflict_count)
                    console.print(f"[green]MR {mr_num} approved.[/green]")
                elif is_approve_informational(err):
                    console.print(f"[yellow]{err}[/yellow]")
                else:
                    console.print(f"[bold red]Approve failed: {err}[/bold red]")
        elif choice == "b":
            if not cfg.ask_commit or confirm_key(f"  Block MR {mr_num}?"):
                if mr_block(mr_num):
                    cfg.set("b_nacked", True)
                    cfg.set("b_acked", False)
                    cfg.set("b_reviewed", True)
                    cfg.save()
                    update_history(mr_num, "Blocked/Discussion", patch_count, conflict_count)
                    console.print(f"[bold red]MR {mr_num} blocked.[/bold red]")
        elif choice == "u":
            if not cfg.ask_commit or confirm_key(f"  Unapprove MR {mr_num}?"):
                if mr_unapprove(mr_num):
                    cfg.set("b_acked", False)
                    cfg.set("b_reviewed", True)
                    cfg.save()
                    update_history(mr_num, "Unapproved", patch_count, conflict_count)
                    console.print(f"[yellow]MR {mr_num} unapproved.[/yellow]")
        elif choice == "c":
            mr_comment(mr_num)
            update_history(mr_num, "Comment-only", patch_count, conflict_count)
        elif choice == "v":
            from .utils import display_in_pager
            text = mr_show(mr_num, full=True)
            display_in_pager(text)
        elif choice == "H":
            _history_menu(cfg)
        elif choice == "W":
            select_repo(cfg)
        elif choice == "M":
            return "new_mr"
        elif choice == "m":
            return "list_mr"
        elif choice == "P":
            return "review"
        elif choice == "D":
            return "review_all"


# ---------------------------------------------------------------------------
# History menu
# ---------------------------------------------------------------------------

def _history_menu(cfg: Config):
    """Interactive review history menu."""
    from .history import (
        view_all_history, view_history_for_mr, clear_history, HISTORY_FILE,
    )
    from .utils import prompt_key, confirm as confirm_key, display_in_pager

    S = "      "  # 6-space submenu indent
    while True:
        console.print(f"\n{S}[bold]Review History[/bold]")
        console.print(f"{S}[bold cyan]{_context_line(cfg)}[/bold cyan]")
        console.print(f"{S}File: [bold]{HISTORY_FILE}[/bold]")
        console.print(f"{S}[bold]v[/bold]  View all review history")
        console.print(f"{S}[bold]m[/bold]  View history for current MR: [bold]{cfg.current_mr or '(none)'}[/bold]")
        console.print(f"{S}[bold]s[/bold]  Specify a different MR history to view")
        console.print(f"{S}[bold]C[/bold]  Clear MR review history")
        console.print(f"{S}[bold]q[/bold]  Return")

        choice = prompt_key(f"\n{S}Enter one of the above")

        if choice == "q":
            return
        elif choice == "v":
            text = view_all_history()
            if text.strip():
                display_in_pager(text)
            else:
                console.print("[yellow]  No review history yet.[/yellow]")
        elif choice == "m":
            if cfg.current_mr:
                text = view_history_for_mr(cfg.current_mr)
                if text:
                    console.print(f"\n{text}")
                else:
                    console.print(
                        f"[yellow]  MR {cfg.current_mr} is not in your "
                        f"review history.[/yellow]"
                    )
            else:
                console.print("[yellow]  No MR currently selected.[/yellow]")
        elif choice == "s":
            mr_id = Prompt.ask("  Enter the MR number")
            if mr_id.strip():
                text = view_history_for_mr(mr_id.strip())
                if text:
                    console.print(f"\n{text}")
                else:
                    console.print(
                        f"[yellow]  MR {mr_id} is not in your "
                        f"review history.[/yellow]"
                    )
        elif choice == "C":
            if confirm_key("  Are you sure you want to clear all Review History?"):
                clear_history()
                console.print("[green]  History cleared.[/green]")


# ---------------------------------------------------------------------------
# Main interactive menu
# ---------------------------------------------------------------------------

def _collect_missing_commits(
    indir: Optional[Path], outdir: Optional[Path],
) -> list[tuple[str, str]]:
    """Collect missing upstream commits from placeholder files.

    Checks both indir (extract-failed) and outdir (notfound/nocommit)
    for failed patches.  Returns list of (patch_number, commit_hash).
    """
    import re
    missing: list[tuple[str, str]] = []
    hash_re = re.compile(r"[0-9a-f]{40}")

    # Extract-failed files in indir contain "Failed to format commit: <hash>"
    if indir and indir.is_dir():
        for f in sorted(indir.glob("*-extract-failed.patch")):
            num = f.name.split("-")[0]
            text = f.read_text(errors="replace")
            m = hash_re.search(text)
            commit = m.group() if m else "(unknown)"
            missing.append((num, commit))

    # Notfound files in outdir contain "Commit <hash> not found"
    if outdir and outdir.is_dir():
        for f in sorted(outdir.glob("*-notfound.patch")):
            num = f.name.split("-")[0]
            text = f.read_text(errors="replace")
            m = hash_re.search(text)
            commit = m.group() if m else "(unknown)"
            # Avoid duplicates if same patch number already listed
            if not any(n == num for n, _ in missing):
                missing.append((num, commit))

    return missing


def main_menu(cfg: Config):
    """Main interactive menu loop."""
    from .format import format_upstream_patches
    from .fixes import seek_missing_fixes
    from .compare import run_compare
    from .mr import (
        mr_extract_patches, mr_list, select_mr_from_list,
        display_mr_list,
    )

    def _run_mr_pipeline(cfg: Config, mr_num: str) -> tuple[bool, int]:
        """Run the full review pipeline for a single MR (extract, format,
        seek fixes, compare).  Returns (success, conflict_count)."""
        from .utils import confirm as confirm_key, get_patch_files as _get_patches
        if not cfg.editor or cfg.editor not in ("vimdiff", "meld", "tkdiff", "emacs"):
            cfg.set("editor", prompt_editor())
            cfg.save()
        if not mr_extract_patches(mr_num, cfg):
            return False, 0
        fmt_ok = format_upstream_patches(cfg)

        # Check for commits that could not be extracted or formatted
        missing = _collect_missing_commits(cfg.indir, cfg.outdir)
        if missing:
            console.print(
                f"\n[bold red]{len(missing)} upstream patch(es) could not "
                f"be formatted.[/bold red]"
            )
            console.print("[bold red]Missing upstream commits:[/bold red]")
            for num, commit in missing:
                console.print(f"  [bold]{num}[/bold]: {commit}")
            console.print(
                "\n[yellow]Hint: the upstream repo may be missing a "
                "remote or branch containing these commits.\n"
                "Use 'git remote add' and 'git fetch' in your upstream "
                "tree, then retry.[/yellow]"
            )
            if not confirm_key("Continue with review despite missing upstream patches?"):
                return True, 0

        if not fmt_ok:
            return True, 0

        if cfg.seek_fixes:
            seek_missing_fixes(cfg)
        _ok, n_conflicts = run_compare(cfg)
        return True, n_conflicts

    if not git_is_repo():
        console.print(
            "[bold red]Not in a git repository. "
            "Please run from a kernel git tree.[/bold red]"
        )
        return

    # Ensure essential directories and settings exist.
    # On first run, ask upstream first, then patch/work dirs with defaults.
    if not cfg.remote_dir:
        console.print("[yellow]Upstream directory not set.[/yellow]")
        rd, repo, branch = prompt_remote_dir_and_branch(cfg)
        if rd:
            cfg.set("remote_dir", rd)
            cfg.set("remote_repo", repo)
            cfg.set("remote_branch", branch)
            cfg.save()

    default_indir = Path(cfg.repo_dir) / ".patches"
    if not cfg.indir:
        console.print(f"[yellow]Patch directory not set.[/yellow]")
        p = prompt_directory("Patch directory", default_indir)
        if p:
            cfg.set("indir", p)
            cfg.save()

    default_outdir = Path(cfg.repo_dir) / ".patches" / "tmp"
    if not cfg.outdir:
        console.print(f"[yellow]Work directory not set.[/yellow]")
        p = prompt_directory("Work directory", default_outdir)
        if p:
            cfg.set("outdir", p)
            cfg.save()

    if not cfg.editor or cfg.editor not in ("vimdiff", "meld", "tkdiff", "emacs"):
        cfg.set("editor", prompt_editor())
        cfg.save()

    # Trampoline: acknack_menu can set next_action to feed back into
    # the main loop, just like patchreview's case_qanret / menu_parser.
    next_action = None
    last_conflict_count = 0

    while True:
        # If acknack set a follow-up action, execute it directly
        # instead of showing the main menu.
        if next_action:
            choice = next_action
            next_action = None
        else:
            last_tag = git_get_last_tag()
            head = git_get_head_oneline()
            branch = git_get_current_branch()
            patch_count = len(get_patch_files(cfg.indir)) if cfg.indir else 0
            remote_str = (
                f"{cfg.remote_dir} : {cfg.remote_repo}/{cfg.remote_branch}"
                if cfg.remote_dir else "(not set)"
            )

            mr_status = ""
            if cfg.current_mr:
                mr_status = f"  MR [bold]{cfg.current_mr}[/bold]"
                if cfg.get_bool("b_acked"):
                    mr_status += " [green]Approved[/green]"
                elif cfg.get_bool("b_nacked"):
                    mr_status += " [bold red]Blocked[/bold red]"

            console.print(f"\n  [bold]mr-review v{__version__}[/bold]{mr_status}")
            console.print(f"  [bold cyan]{_context_line(cfg)}[/bold cyan]")
            console.print(f"  [bold]c[/bold]  Config menu")
            console.print(f"      Most recent tag      : [bold]{last_tag}[/bold]")
            console.print(f"      Current head         : [bold]{head}[/bold]")
            console.print(f"      Branch               : [bold]{branch}[/bold]")
            console.print(f"  [bold]d[/bold]  Patch directory        : [bold]{cfg.indir}[/bold] ({patch_count} patches)")
            console.print(f"  [bold]w[/bold]  Work directory         : [bold]{cfg.outdir}[/bold]")
            console.print(f"  [bold]u[/bold]  Upstream dir/branch    : [bold]{remote_str}[/bold]")

            console.print(f"\n  [bold cyan]Main Controls[/bold cyan]")
            console.print(f"  [bold]W[/bold]  Select a working repo")
            console.print(f"  [bold]M[/bold]  Enter a specific MR for review")
            console.print(f"  [bold]m[/bold]  Show list of MRs and select one")
            console.print(f"  [bold]v[/bold]  View comments for current MR")
            console.print(f"  [bold]a[/bold]  Ack/Nack/Comment on MR")

            console.print(f"\n  [bold cyan]Operations[/bold cyan]")
            console.print(f"  [bold]F[/bold]  Format upstream patches")
            console.print(f"  [bold]S[/bold]  Seek missing fixes")
            console.print(f"  [bold]P[/bold]  Compare patches")
            console.print(f"  [bold]D[/bold]  Review all diffs (conflicts or not)")
            console.print(f"  [bold]H[/bold]  Review history")
            console.print(f"  [bold]h[/bold]  Help")
            console.print(f"  [bold]q[/bold]  Quit")

            from .utils import prompt_key
            choice = prompt_key("\n  Enter one of the above")

        if choice == "q":
            cfg.save()
            return
        elif choice == "c":
            config_menu(cfg)
        elif choice == "d":
            p = prompt_directory("Patch directory", cfg.indir)
            if p:
                cfg.set("indir", p)
                cfg.save()
        elif choice == "w":
            p = prompt_directory("Work directory", cfg.outdir)
            if p:
                cfg.set("outdir", p)
                cfg.save()
        elif choice == "u":
            rd, repo, branch = prompt_remote_dir_and_branch(cfg)
            if rd:
                cfg.set("remote_dir", rd)
                cfg.set("remote_repo", repo)
                cfg.set("remote_branch", branch)
                cfg.save()
        elif choice == "W":
            select_repo(cfg)
        elif choice == "M":
            mr_num = Prompt.ask("  Enter MR number (q to cancel)")
            if mr_num.lower() == "q" or not mr_num.isdigit():
                continue
            ok, last_conflict_count = _run_mr_pipeline(cfg, mr_num)
            if ok:
                result = acknack_menu(cfg, last_conflict_count)
                if result in ("new_mr", "list_mr", "review", "review_all"):
                    next_action = {"new_mr": "M", "list_mr": "m", "review": "P", "review_all": "D"}[result]
        elif choice == "m":
            from rich.progress import Progress, SpinnerColumn, TextColumn
            with Progress(
                SpinnerColumn(),
                TextColumn("[bold cyan]Fetching merge requests...[/bold cyan]"),
                console=console, transient=True,
            ) as spin:
                spin.add_task("", total=None)
                mrs = mr_list()
            mr_num = select_mr_from_list(mrs)
            if mr_num:
                ok, last_conflict_count = _run_mr_pipeline(cfg, mr_num)
                if ok:
                    result = acknack_menu(cfg, last_conflict_count)
                    if result in ("new_mr", "list_mr", "review", "review_all"):
                        next_action = {"new_mr": "M", "list_mr": "m", "review": "P", "review_all": "D"}[result]
        elif choice == "v":
            from .utils import display_in_pager
            if cfg.current_mr:
                from .mr import mr_show
                text = mr_show(cfg.current_mr, full=True)
                display_in_pager(text)
            else:
                mr_num = Prompt.ask("  Enter MR number")
                if mr_num.isdigit():
                    from .mr import mr_show
                    text = mr_show(mr_num, full=True)
                    display_in_pager(text)
        elif choice == "a":
            if cfg.current_mr:
                result = acknack_menu(cfg, last_conflict_count)
                if result in ("new_mr", "list_mr", "review", "review_all"):
                    next_action = {"new_mr": "M", "list_mr": "m", "review": "P", "review_all": "D"}[result]
            else:
                console.print("[yellow]No MR selected. Use M first.[/yellow]")
        elif choice == "H":
            _history_menu(cfg)
        elif choice == "F":
            format_upstream_patches(cfg)
        elif choice == "S":
            seek_missing_fixes(cfg)
        elif choice == "P":
            _ok, last_conflict_count = run_compare(cfg)
            if cfg.current_mr:
                result = acknack_menu(cfg, last_conflict_count)
                if result in ("new_mr", "list_mr", "review", "review_all"):
                    next_action = {"new_mr": "M", "list_mr": "m", "review": "P", "review_all": "D"}[result]
        elif choice == "D":
            from .compare import interactive_compare
            interactive_compare(cfg)
            if cfg.current_mr:
                result = acknack_menu(cfg, last_conflict_count)
                if result in ("new_mr", "list_mr", "review", "review_all"):
                    next_action = {"new_mr": "M", "list_mr": "m", "review": "P", "review_all": "D"}[result]
        elif choice == "h":
            _show_help()


def _show_help():
    """Display help text in pager with colors, wait for keypress to return."""
    from io import StringIO
    from .utils import display_in_pager, readchar

    help_markup = """\
[bold cyan]mr-review - Kernel Patch Review Tool[/bold cyan]

This tool compares downstream (RHEL) patches with their upstream
counterparts, helping reviewers identify differences.

[bold]Workflow:[/bold]
  1. Enter an MR number ([bold]M[/bold]) or select from list ([bold]m[/bold])
  2. Patches are extracted from the MR
  3. Upstream commits are identified and formatted
  4. Missing fixes are sought upstream
  5. Patches are compared batch-style, conflicts highlighted
  6. Interactive diff viewer for reviewing conflicts
  7. Approve/Block the MR

[bold]Mega-merge handling:[/bold]
  When a patch contains many upstream commits (e.g. DRM merges),
  you are offered strategies:
    - Group by subsystem (see which areas are touched)
    - Filter by files (only commits touching same files)
    - Skip (mark as bulk import)
    - Manual selection (paginated, searchable list)

[bold cyan]Main menu keys:[/bold cyan]
  [bold]c[/bold]   Config menu
  [bold]d[/bold]   Set patch directory
  [bold]w[/bold]   Set work directory
  [bold]u[/bold]   Set upstream dir/branch
  [bold]W[/bold]   Select a working repo (kernel tree)
  [bold]M[/bold]   Enter a specific MR for review
  [bold]m[/bold]   Show list of MRs and select one
  [bold]v[/bold]   View comments for current MR
  [bold]a[/bold]   Ack/Nack/Comment on MR
  [bold]F[/bold]   Format upstream patches
  [bold]S[/bold]   Seek missing fixes
  [bold]P[/bold]   Compare patches
  [bold]D[/bold]   Review all diffs (conflicts or not)
  [bold]H[/bold]   Review history
  [bold]h[/bold]   This help
  [bold]q[/bold]   Quit

[bold cyan]Review menu keys:[/bold cyan]
  [bold]a[/bold]   Approve
  [bold]A[/bold]   Approve with comment
  [bold]b[/bold]   Block and start discussion
  [bold]u[/bold]   Unapprove
  [bold]c[/bold]   Comment only
  [bold]v[/bold]   View MR comments
  [bold]W[/bold]   Select a working repo
  [bold]M[/bold]   Review another MR
  [bold]m[/bold]   Display list of MRs
  [bold]P[/bold]   Review diffs
  [bold]D[/bold]   Review all diffs (conflicts or not)
  [bold]H[/bold]   Review history
  [bold]q[/bold]   Return to main menu

[bold cyan]Diff viewer keys:[/bold cyan]
  [bold]r[/bold]   Replay the last diff
  [bold]b[/bold]   Go back one diff
  [bold]n[/bold]   Jump to a specific patch number
  [bold]p[/bold]   Substitute a different upstream commit
  [bold]c[/bold]   Show conflicting patches
  [bold]m[/bold]   Toggle conflict-only mode
  [bold]f[/bold]   View missing fixes (if any)
  [bold]e[/bold]   Show environment info
  [bold]C[/bold]   Re-run batch comparison
  [bold]q[/bold]   Quit diff viewer
  [bold]any[/bold] Display diff for current patch

[bold cyan]Command line usage:[/bold cyan]
  [bold]mr-review[/bold]                       Interactive mode
  [bold]mr-review mr <number>[/bold]           Review specific MR
  [bold]mr-review mr list[/bold]               List MRs
  [bold]mr-review format[/bold]                Format upstream patches
  [bold]mr-review seek[/bold]                  Seek missing fixes
  [bold]mr-review compare[/bold]               Compare patches
  [bold]mr-review status[/bold]                Show current status
"""
    buf = StringIO()
    ansi_console = Console(file=buf, force_terminal=True)
    ansi_console.print(help_markup)
    display_in_pager(buf.getvalue())
    console.print("\n  [bold cyan]Press any key to continue...[/bold cyan]", end=" ")
    readchar()
    console.print()
