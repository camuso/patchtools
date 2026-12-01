"""GitLab Merge Request integration via direct REST API.

Uses the gitlab_api module for all GitLab communication.
No dependency on the lab CLI.  Credentials are read from
~/.config/lab/lab.toml for backward compatibility.
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Optional

from rich.console import Console
from rich.prompt import Confirm, Prompt
from rich.table import Table

from . import gitlab_api
from .gitlab_api import GitLabAPIError
from .config import Config
from .utils import run_git, git_get_current_branch

console = Console()


def _subject_slug(patch_text: str, max_len: int = 60) -> str:
    """Extract the subject from patch text and turn it into a filename slug.

    Mimics git format-patch naming: lowercase, spaces/special chars become
    hyphens, truncated to max_len.
    """
    for line in patch_text.splitlines():
        if line.startswith("Subject:"):
            subj = line.split("]")[-1].strip() if "]" in line else line[8:].strip()
            slug = re.sub(r"[^a-zA-Z0-9]+", "-", subj).strip("-").lower()
            return slug[:max_len].rstrip("-")
    return ""


# -------------------------------------------------------------------
# Helpers
# -------------------------------------------------------------------

def _get_origin() -> str:
    """Extract the first remote name from .git/config."""
    config_path = Path(".git/config")
    if not config_path.exists():
        return "origin"
    for line in config_path.read_text().splitlines():
        line = line.strip()
        if line.startswith("[remote"):
            name = line.split('"')[1] if '"' in line else "origin"
            return name
    return "origin"


def _get_project_path(origin: Optional[str] = None) -> Optional[str]:
    """Derive the GitLab project path from the git remote URL."""
    if origin is None:
        origin = _get_origin()
    r = run_git("remote", "get-url", origin, check=False)
    if r.returncode != 0:
        return None
    return gitlab_api.project_path_from_remote(r.stdout.strip())


def _check_api() -> bool:
    """Verify we have a GitLab token configured."""
    if not gitlab_api.get_token():
        console.print(
            "[bold red]No GitLab token found.[/bold red]\n"
            "Add one to [bold]~/.config/lab/lab.toml[/bold] under [core]:\n\n"
            "  [core]\n"
            '    host = "https://gitlab.com"\n'
            '    token = "<your-gitlab-token>"\n'
            '    user = "<your-gitlab-username>"'
        )
        return False
    return True


def _edit_text(prompt_header: str = "") -> Optional[str]:
    """Open $EDITOR for the user to compose text; return the result.

    Returns the text entered, or None if the user left it empty / aborted.
    Works the same way as ``git commit`` — writes a temp file with an
    optional header comment, opens the editor, reads the result.
    """
    editor = os.environ.get("EDITOR") or os.environ.get("VISUAL") or "vi"
    header = ""
    if prompt_header:
        header = "\n".join(f"# {line}" for line in prompt_header.splitlines())
        header += "\n# Lines starting with '#' will be stripped.\n\n"

    try:
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".md", delete=False, prefix="mr-review-",
        ) as tmp:
            tmp.write(header)
            tmp_path = tmp.name

        subprocess.run([editor, tmp_path], check=True)

        text = Path(tmp_path).read_text()
        lines = [ln for ln in text.splitlines() if not ln.startswith("#")]
        result = "\n".join(lines).strip()
        return result if result else None
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def _https_repo_url(project: str) -> Optional[str]:
    """Build an HTTPS remote URL with oauth2 token for GitLab fetch."""
    token = gitlab_api.get_token()
    if not token or not project:
        return None
    host = (
        gitlab_api.get_host()
        .rstrip("/")
        .replace("https://", "")
        .replace("http://", "")
    )
    return f"https://oauth2:{token}@{host}/{project}.git"


def _fetch_mr_ref(mr_iid: int, origin: str) -> bool:
    """Fetch the MR head ref so its commits are available locally.

    Tries the configured remote first (usually SSH).  If that fails,
    retries over HTTPS using the GitLab token from lab.toml so we can
    still format-patch unmerged MR commits without a working SSH key.
    """
    ref = f"refs/merge-requests/{mr_iid}/head"
    r = run_git("fetch", origin, ref, check=False)
    if r.returncode == 0:
        return True

    project = _get_project_path(origin)
    url = _https_repo_url(project) if project else None
    if not url:
        return False
    r = run_git("fetch", url, ref, check=False)
    return r.returncode == 0


def _ensure_commit_local(sha: str, project: str) -> bool:
    """Ensure *sha* exists as a local commit object, fetching if needed."""
    r = run_git("cat-file", "-t", sha, check=False)
    if r.returncode == 0 and r.stdout.strip() == "commit":
        return True
    url = _https_repo_url(project)
    if not url:
        return False
    r = run_git("fetch", "--no-tags", url, sha, check=False)
    if r.returncode != 0:
        return False
    r = run_git("cat-file", "-t", sha, check=False)
    return r.returncode == 0 and r.stdout.strip() == "commit"


def _download_mr_patches_via_git(
    project: str, iid: int,
) -> dict[str, str]:
    """Build MR patches with ``git format-patch`` (oldest-first).

    Prefers real format-patch output (index lines, file stats, etc.) over
    reconstructing diffs from the REST API.  Fetches missing commit
    objects over HTTPS when necessary.
    """
    commits = gitlab_api.get_mr_commits(project, iid)
    if not commits:
        return {}

    commits = list(reversed(commits))  # oldest-first
    _fetch_mr_ref(iid, _get_origin())

    patches: dict[str, str] = {}
    for commit in commits:
        sha = commit["id"]
        if not _ensure_commit_local(sha, project):
            return {}
        r = run_git(
            "format-patch", "-1", "-k", "--stdout", sha,
            check=False,
        )
        if r.returncode != 0 or not r.stdout.strip():
            return {}
        text = r.stdout
        if not text.endswith("\n"):
            text += "\n"
        patches[sha] = text
    return patches


def _parse_dependency(mrcomments: Optional[str]) -> Optional[str]:
    """Extract the dependency base commit from MR comments text.

    Looks for ``Dependencies::<sha>`` where sha is NOT 'OK' or 'none'.
    Returns the base commit SHA, or None if there is no dependency.
    """
    if not mrcomments:
        return None
    for m in re.finditer(r"Dependencies::([^,\s]*)", mrcomments):
        val = m.group(1).strip()
        if val.lower() not in ("ok", "none", ""):
            return val
    return None


# -------------------------------------------------------------------
# MR listing
# -------------------------------------------------------------------

def mr_list(
    specifier: Optional[str] = None,
    origin: Optional[str] = None,
) -> list[tuple[str, str]]:
    """Get list of merge requests.

    Returns list of (mr_number, description) tuples.
    """
    if not _check_api():
        return []

    if origin is None:
        origin = _get_origin()

    project = _get_project_path(origin)
    if not project:
        console.print("[bold red]Could not determine GitLab project path.[/bold red]")
        return []

    # Parse specifier into API parameters
    state = "opened"
    author = None
    target = None
    if specifier:
        parts = specifier.split()
        for i, p in enumerate(parts):
            if p == "--state" and i + 1 < len(parts):
                state = parts[i + 1]
            elif p == "--author" and i + 1 < len(parts):
                author = parts[i + 1]
            elif p in ("-t", "--target") and i + 1 < len(parts):
                target = parts[i + 1]

    try:
        mrs_data = gitlab_api.list_mrs(
            project, state=state, author=author, target_branch=target,
        )
    except GitLabAPIError as exc:
        console.print(f"[bold red]GitLab API error: {exc}[/bold red]")
        return []

    results = []
    for mr in mrs_data:
        mr_num = str(mr["iid"])
        desc = mr.get("title", "")
        results.append((mr_num, desc))

    results.sort(key=lambda x: int(x[0]) if x[0].isdigit() else 0)
    return results


# -------------------------------------------------------------------
# MR show (comments / details)
# -------------------------------------------------------------------

def mr_show(
    mr_number: str,
    full: bool = False,
    comments_only: bool = False,
    origin: Optional[str] = None,
) -> str:
    """Show MR details.  Returns the output text."""
    if origin is None:
        origin = _get_origin()

    project = _get_project_path(origin)
    if not project:
        return ""

    iid = int(mr_number)
    try:
        mr_data = gitlab_api.get_mr(project, iid)
        notes = gitlab_api.get_mr_notes(project, iid)
        try:
            approvals = gitlab_api.get_mr_approvals(project, iid)
        except GitLabAPIError:
            approvals = None
        return gitlab_api.format_mr_text(
            mr_data, notes,
            approvals=approvals,
            full=full,
            comments_only=comments_only,
        )
    except GitLabAPIError as exc:
        console.print(f"[bold red]API error fetching MR {mr_number}: {exc}[/bold red]")
        return ""


# -------------------------------------------------------------------
# MR commit extraction (the critical patch-retrieval path)
# -------------------------------------------------------------------

def mr_get_commits(
    mr_number: str,
    bp_commits_file: Path,
    mrcomments: Optional[str] = None,
    origin: Optional[str] = None,
) -> int:
    """Extract commit hashes from MR into bp_commits_file.

    Strategy:
      1. Check for Dependencies:: in mrcomments.
      2. Normal MR  → API /commits gives us the exact set.
      3. Dependency MR → fetch the MR ref, then
         ``git log <dep_base>..FETCH_HEAD`` to isolate new commits.

    In both cases we ``git fetch`` the MR ref so that the commits
    are available locally for ``git format-patch`` later.

    Returns the number of commits found.
    """
    if origin is None:
        origin = _get_origin()

    project = _get_project_path(origin)
    iid = int(mr_number)

    dep_base = _parse_dependency(mrcomments)

    # ------------------------------------------------------------------
    # Dependency MR: we must filter out the dependency's commits
    # ------------------------------------------------------------------
    if dep_base:
        console.print(
            f"[bold cyan]Dependency MR — base {dep_base}; "
            f"fetching MR ref to isolate new commits.[/bold cyan]"
        )
        if not _fetch_mr_ref(iid, origin):
            console.print(
                "[bold red]git fetch of MR ref failed.[/bold red]"
            )
            bp_commits_file.write_text("")
            return 0

        r = run_git(
            "log", "--reverse", f"{dep_base}..FETCH_HEAD",
            "--format=%H", check=False,
        )
        commits = [h.strip() for h in r.stdout.splitlines() if h.strip()]

        if not commits:
            console.print(
                f"[yellow]No commits found between {dep_base[:12]} "
                f"and FETCH_HEAD.[/yellow]"
            )

        bp_commits_file.write_text(
            "\n".join(commits) + "\n" if commits else ""
        )
        return len(commits)

    # ------------------------------------------------------------------
    # Normal MR: get commit list from the API
    # ------------------------------------------------------------------
    commits: list[str] = []

    if project:
        try:
            api_commits = gitlab_api.get_mr_commits(project, iid)
            commits = [c["id"] for c in reversed(api_commits)]
        except GitLabAPIError as exc:
            console.print(
                f"[bold red]API error fetching commits: {exc}[/bold red]"
            )

    if not commits:
        bp_commits_file.write_text("")
        return 0

    # Fetch the MR ref whenever ANY commit is missing locally.
    # Checking only commits[0] is wrong: earlier commits may already
    # be on the local branch while later MR-only commits are not.
    # Repository commit API also 404s for unmerged MR commits, so
    # the local MR ref is the reliable source for format-patch.
    from .utils import git_show_exists
    missing_local = [c for c in commits if not git_show_exists(c)]
    if missing_local:
        console.print(
            f"[bold cyan]Fetching MR !{iid} ref "
            f"({len(missing_local)} commit(s) not local)...[/bold cyan]"
        )
        if not _fetch_mr_ref(iid, origin):
            console.print(
                "[yellow]git fetch of MR ref failed — "
                "will try GitLab API per missing commit.[/yellow]"
            )

    bp_commits_file.write_text("\n".join(commits) + "\n")
    return len(commits)


# -------------------------------------------------------------------
# Full patch extraction pipeline
# -------------------------------------------------------------------

def mr_extract_patches(
    mr_number: str,
    cfg: Config,
) -> bool:
    """Download patches from a GitLab MR into indir.

    Always pulls the MR's .patch series from GitLab (unmerged MRs).
    Upstream formatting is a separate later step.
    Returns True on success.
    """
    if not _check_api():
        return False

    indir = cfg.indir
    outdir = cfg.outdir
    if not indir or not outdir:
        console.print("[bold red]Patch or Work directory not configured.[/bold red]")
        return False

    indir.mkdir(parents=True, exist_ok=True)
    outdir.mkdir(parents=True, exist_ok=True)

    origin = _get_origin()
    bp_commits_file = outdir / "bp-commits.log"

    r = run_git("remote", "get-url", origin, check=False)
    repo_url = r.stdout.strip() if r.returncode == 0 else "(unknown)"
    console.print(f"\n[bold]MR {mr_number}[/bold] from [bold]{repo_url}[/bold]")

    # Get MR comments via API
    from rich.progress import Progress, SpinnerColumn, TextColumn
    with Progress(
        SpinnerColumn(),
        TextColumn("[bold cyan]Getting comments for MR {task.description}...[/bold cyan]"),
        console=console, transient=True,
    ) as progress:
        progress.add_task(mr_number, total=None)
        mrcomments = mr_show(mr_number, comments_only=True, origin=origin)

    if not mrcomments or not mrcomments.strip():
        console.print(
            f"[bold red]MR {mr_number} not found or returned no data.[/bold red]"
        )
        console.print(
            f"[yellow]Repo: {repo_url}[/yellow]\n"
            "[yellow]Make sure this MR belongs to the current repo.[/yellow]"
        )
        return False

    mrcomments_file = outdir / "mrcomments.log"
    mrcomments_file.write_text(mrcomments)

    from .utils import confirm, display_in_pager

    already_reviewed = False
    lab_user = gitlab_api.get_user()
    if lab_user and "Approved By" in mrcomments:
        for line in mrcomments.splitlines():
            if "Approved By" in line and lab_user in line:
                already_reviewed = True
                console.print(
                    f"[yellow]You have already approved MR {mr_number}.[/yellow]"
                )
                break

    if cfg.show_comments:
        display_in_pager(mrcomments)

    if cfg.ask_continue or already_reviewed:
        if not confirm("Continue with review?"):
            return False

    existing = list(indir.glob("*.patch"))
    if existing:
        console.print(
            f"[yellow]There are already {len(existing)} patch files "
            f"in {indir}[/yellow]"
        )
        if cfg.ask_replace:
            if not confirm("Replace them?"):
                return False
        for f in indir.iterdir():
            if f.is_file():
                f.unlink()
        for f in outdir.glob("*.patch"):
            f.unlink()

    project = _get_project_path(origin)
    if not project:
        console.print("[bold red]Cannot determine GitLab project path.[/bold red]")
        return False

    # Prefer git format-patch (real index lines / stats).  Fall back to
    # reconstructing diffs from the REST API — never the web UI .patch
    # URL, which Cloudflare often challenges with a 403.
    iid = int(mr_number)
    series: dict[str, str] = {}
    with Progress(
        SpinnerColumn(),
        TextColumn(
            "[bold cyan]Downloading MR !{task.description} "
            "patches...[/bold cyan]"
        ),
        console=console, transient=True,
    ) as progress:
        progress.add_task(mr_number, total=None)
        try:
            series = _download_mr_patches_via_git(project, iid)
        except GitLabAPIError:
            series = {}
        if not series:
            try:
                series = gitlab_api.download_mr_patches(project, iid)
            except GitLabAPIError as exc:
                console.print(
                    f"[bold red]Failed to download patches for "
                    f"MR !{mr_number}: {exc}[/bold red]"
                )
                return False

    if not series:
        console.print(
            f"[bold red]No patches found in MR !{mr_number}[/bold red]\n"
            f"[yellow]Repo: {repo_url}[/yellow]\n"
            "[yellow]Make sure this MR belongs to the current repo.[/yellow]"
        )
        return False

    # Both download paths return oldest-first
    ordered = list(series.items())
    bp_commits_file.write_text("\n".join(sha for sha, _ in ordered) + "\n")

    from rich.progress import (
        Progress as Prog, BarColumn, TextColumn as TC, MofNCompleteColumn,
    )
    with Prog(
        TC("[progress.description]{task.description}"),
        BarColumn(),
        MofNCompleteColumn(),
        console=console,
    ) as progress:
        task = progress.add_task("Writing patches...", total=len(ordered))
        for i, (sha, patch_text) in enumerate(ordered, 1):
            pfx = f"{i:04d}"
            slug = _subject_slug(patch_text)
            fname = (
                f"{pfx}-{slug}.patch" if slug
                else f"{pfx}-{sha[:12]}.patch"
            )
            (indir / fname).write_text(patch_text)
            progress.update(task, advance=1)

    console.print(
        f"Downloaded [bold]{len(ordered)}[/bold] patch(es) from "
        f"MR !{mr_number}"
    )

    cfg.set("current_mr", mr_number)
    cfg.set("b_reviewed", False)
    cfg.set("b_acked", False)
    cfg.set("b_nacked", False)
    cfg.save()

    return True


# -------------------------------------------------------------------
# Approve / unapprove (API-based)
# -------------------------------------------------------------------

def _format_merged_at(iso_date: str) -> str:
    """Shorten a GitLab ISO timestamp for error messages."""
    if not iso_date:
        return "unknown date"
    # 2026-11-12T20:44:13.924Z → 2026-11-12
    return iso_date.replace("Z", "").split("T")[0]


def _approve_failure_detail(project: str, iid: int, mr_number: str) -> str:
    """Explain why an approve call failed (merged, already approved, etc.)."""
    me = gitlab_api.get_user()

    try:
        mr = gitlab_api.get_mr(project, iid)
    except GitLabAPIError:
        mr = {}

    state = (mr.get("state") or "").lower()
    if state == "merged":
        merger = (mr.get("merged_by") or mr.get("merge_user") or {})
        by = merger.get("username") or "unknown"
        when = _format_merged_at(mr.get("merged_at") or "")
        msg = f"MR !{mr_number} is already merged (by {by} on {when})."
        try:
            approvals = gitlab_api.get_mr_approvals(project, iid)
            names = [
                u.get("user", {}).get("username", "")
                for u in approvals.get("approved_by", [])
                if u.get("user", {}).get("username")
            ]
            if names:
                msg += f" Approvals: {', '.join(names)}."
        except GitLabAPIError:
            pass
        return msg

    if state == "closed":
        return f"MR !{mr_number} is closed; it cannot be approved."

    try:
        approvals = gitlab_api.get_mr_approvals(project, iid)
    except GitLabAPIError as exc:
        return str(exc)

    approved_by = [
        u.get("user", {}).get("username", "")
        for u in approvals.get("approved_by", [])
    ]
    if me and (approvals.get("user_has_approved") or me in approved_by):
        return f"MR !{mr_number} is already approved by you ({me})."

    if approvals.get("user_can_approve") is False:
        return (
            f"Permission denied: your token may lack approval rights "
            f"for MR !{mr_number}."
        )

    return (
        f"Permission denied: your token may lack approval rights "
        f"for MR !{mr_number}."
    )


def is_approve_informational(message: str) -> bool:
    """True when approve was refused for an expected MR state.

    Merged, closed, and already-approved are not hard failures — callers
    should show them as notices, not as ``Approve failed``.
    """
    text = (message or "").lower()
    return any(
        phrase in text
        for phrase in (
            "already merged",
            "already approved",
            "is closed",
        )
    )


def mr_approve(mr_number: str, with_comment: bool = False) -> tuple[bool, str]:
    """Approve a merge request.

    Returns (success, error_message).
    """
    origin = _get_origin()
    project = _get_project_path(origin)
    if not project:
        return False, "Cannot determine GitLab project path"

    iid = int(mr_number)

    # Fail fast with a clear message when the MR is not open
    try:
        mr = gitlab_api.get_mr(project, iid)
        state = (mr.get("state") or "").lower()
        if state in ("merged", "closed"):
            return False, _approve_failure_detail(project, iid, mr_number)
    except GitLabAPIError:
        pass

    try:
        gitlab_api.approve_mr(project, iid)
    except GitLabAPIError as exc:
        if exc.status in (401, 403, 405, 409):
            try:
                return False, _approve_failure_detail(project, iid, mr_number)
            except GitLabAPIError:
                pass
        return False, str(exc)

    if with_comment:
        comment = _edit_text(f"Approval comment for MR !{mr_number}")
        if comment:
            try:
                gitlab_api.add_note(project, iid, comment)
            except GitLabAPIError as exc:
                return True, f"Approved, but comment failed: {exc}"

    return True, ""


def mr_unapprove(mr_number: str) -> bool:
    """Unapprove a merge request."""
    origin = _get_origin()
    project = _get_project_path(origin)
    if not project:
        return False
    try:
        gitlab_api.unapprove_mr(project, int(mr_number))
        return True
    except GitLabAPIError:
        return False


def mr_block(mr_number: str) -> bool:
    """Block a merge request by starting a discussion thread."""
    origin = _get_origin()
    project = _get_project_path(origin)
    if not project:
        console.print("[bold red]Cannot determine GitLab project path.[/bold red]")
        return False

    body = _edit_text(f"Discussion / block comment for MR !{mr_number}")
    if not body:
        console.print("[yellow]Empty comment — block cancelled.[/yellow]")
        return False

    try:
        gitlab_api.create_discussion(project, int(mr_number), body)
        return True
    except GitLabAPIError as exc:
        console.print(f"[bold red]Failed to create discussion: {exc}[/bold red]")
        return False


def mr_comment(mr_number: str) -> bool:
    """Add a comment to a merge request (opens editor)."""
    origin = _get_origin()
    project = _get_project_path(origin)
    if not project:
        console.print("[bold red]Cannot determine GitLab project path.[/bold red]")
        return False

    body = _edit_text(f"Comment on MR !{mr_number}")
    if not body:
        console.print("[yellow]Empty comment — cancelled.[/yellow]")
        return False

    try:
        gitlab_api.add_note(project, int(mr_number), body)
        return True
    except GitLabAPIError as exc:
        console.print(f"[bold red]Failed to post comment: {exc}[/bold red]")
        return False


# -------------------------------------------------------------------
# Display helpers
# -------------------------------------------------------------------

def display_mr_list(mrs: list[tuple[str, str]]):
    """Display MR list in a Rich table."""
    if not mrs:
        console.print("[yellow]No merge requests found.[/yellow]")
        return

    table = Table(
        title="Merge Requests",
        show_header=True,
        header_style="bold cyan",
    )
    table.add_column("MR#", style="bold", width=8)
    table.add_column("Description")

    for mr_num, desc in mrs:
        table.add_row(mr_num, desc)

    console.print(table)


def select_mr_from_list(mrs: list[tuple[str, str]]) -> Optional[str]:
    """Display MR list and let user select one."""
    display_mr_list(mrs)
    if not mrs:
        return None

    mr_nums = {m[0] for m in mrs}
    while True:
        choice = Prompt.ask(
            "\nEnter MR number (or 'q' to quit)"
        )
        if choice.lower() == "q":
            return None
        if choice in mr_nums:
            return choice
        console.print(f"[bold red]{choice} is not in the list.[/bold red]")
