"""Git-first release evidence source.

Releaseledger is git-first: the authoritative evidence of shipped changes is the
git commit range between the previous shipped release (``base``) and the new
release target (``head``). This module reads that range using only the standard
library ``subprocess`` and turns each reachable commit into a
:class:`GitSourceCandidate` whose ``source_ref`` (``git:<full-sha>``) is a
first-class coverable source ref.

Coverage rule (design doc §3.1, §9.3):

    git rev-list --reverse --topo-order <base>..<head>

i.e. every commit reachable from ``head`` but not from ``base``. This is correct
for normal merges, rebases, squashes, and amends — it tracks what actually
shipped. First-parent is intentionally NOT used as the default: it would miss
branch commits (design §3.2).

Merge policy (design §6.5):

    include_merges = "never"      skip all merge commits
    include_merges = "always"     include all merge commits
    include_merges = "nontrivial" (default) skip merge commits as candidate
                                              entries but preserve PR metadata

Nontrivial conflict-resolution detection is deferred to a later phase; the
initial implementation skips merges while keeping their PR metadata for grouping.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from releaseledger.domain.git_oid import (
    GIT_OBJECT_FORMAT_LENGTHS,
    GitObjectFormat,
    is_full_git_oid,
    normalize_full_git_oid,
)
from releaseledger.domain.release import ReleaseRecord
from releaseledger.errors import CODE_USAGE_ERROR, LaunchError

__all__ = [
    "EMPTY_TREE_SHA",
    "GIT_DEFAULT_HEAD",
    "GIT_DEFAULT_INCLUDE_MERGES",
    "GIT_DEFAULT_MAX_COMMITS",
    "GIT_DEFAULT_MAX_DIFF_CHARS",
    "MERGE_POLICIES",
    "GitContributorHistory",
    "GitRepositoryInfo",
    "GitSourceCandidate",
    "build_git_range_summary",
    "collect_git_candidates",
    "contributor_identity_key",
    "detect_git_object_format",
    "export_git_evidence",
    "generate_git_scaffold_batch",
    "is_git_worktree",
    "is_root_base_ref",
    "release_snapshot_drift_report",
    "repository_git_info",
    "resolve_base_sha",
    "resolve_empty_tree_oid",
    "resolve_git_ref",
    "resolve_release_snapshot",
]


GIT_DEFAULT_HEAD = "HEAD"
GIT_DEFAULT_INCLUDE_MERGES = "nontrivial"
GIT_DEFAULT_MAX_DIFF_CHARS = 12000
GIT_DEFAULT_MAX_COMMITS = 500
MERGE_POLICIES = ("never", "always", "nontrivial")

# Legacy SHA-1 empty-tree alias. Kept for API compatibility; internal logic derives
# the empty-tree object ID from the active repository's object format.
LEGACY_SHA1_EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
EMPTY_TREE_SHA = LEGACY_SHA1_EMPTY_TREE
ROOT_BASE_SENTINELS = {":root", "ROOT", "EMPTY"}


@dataclass(frozen=True, slots=True)
class GitRepositoryInfo:
    object_format: GitObjectFormat
    oid_length: int
    empty_tree_oid: str


def is_root_base_ref(ref: str, workspace_root: Path | None = None) -> bool:
    """Return whether ref denotes the repository's first-release root."""
    if ref in ROOT_BASE_SENTINELS or ref == LEGACY_SHA1_EMPTY_TREE:
        return True
    return (
        workspace_root is not None
        and is_full_git_oid(ref)
        and ref.lower() == resolve_empty_tree_oid(workspace_root)
    )


def resolve_base_sha(workspace_root: Path, base_ref: str) -> str:
    """Resolve a base ref, mapping root aliases to this repository's empty tree."""
    if is_root_base_ref(base_ref, workspace_root):
        return resolve_empty_tree_oid(workspace_root)
    return resolve_git_ref(workspace_root, base_ref)


def resolve_release_snapshot(
    workspace_root: Path,
    release: ReleaseRecord,
    *,
    explicit_base: str | None = None,
    explicit_head: str | None = None,
    default_head: str = GIT_DEFAULT_HEAD,
) -> ReleaseSnapshot:
    """Resolve the immutable git snapshot for a stored release.

    Explicit refs intentionally trigger a live range resolution. Without explicit
    refs, stored SHAs win over symbolic refs so a moving branch does not silently
    expand an in-progress release.
    """

    def _missing_range_error() -> LaunchError:
        return LaunchError(
            f"No git range for {release.version}. Pass --base/--head, or store the "
            "release range first.",
            code=CODE_USAGE_ERROR,
            exit_code=2,
            remediation=[
                (
                    f"Run `releaseledger release update {release.version} --git-base PREV "
                    "--git-head HEAD` first, or pass --base/--head."
                )
            ],
        )

    if explicit_base is not None or explicit_head is not None:
        base_ref = explicit_base or release.git_base_ref or release.git_base_sha
        if base_ref is None:
            raise _missing_range_error()
        head_ref = explicit_head or default_head
        base_spec = base_ref
        head_spec = head_ref
        source = "explicit"
    elif release.git_base_sha and release.git_head_sha:
        base_ref = release.git_base_ref or release.git_base_sha
        head_ref = release.git_head_ref or release.git_head_sha
        base_spec = release.git_base_sha
        head_spec = release.git_head_sha
        source = "stored_sha"
    elif release.git_base_ref and release.git_head_ref:
        base_ref = release.git_base_ref
        head_ref = release.git_head_ref
        base_spec = base_ref
        head_spec = head_ref
        source = "stored_ref"
    else:
        raise _missing_range_error()

    base_sha = resolve_base_sha(workspace_root, base_spec)
    head_sha = resolve_git_ref(workspace_root, head_spec)
    return ReleaseSnapshot(
        base_ref=base_ref,
        head_ref=head_ref,
        base_spec=base_spec,
        head_spec=head_spec,
        base_sha=base_sha,
        head_sha=head_sha,
        source=source,
    )


def release_snapshot_drift_report(
    workspace_root: Path,
    release: ReleaseRecord,
) -> dict[str, object] | None:
    """Return current-vs-stored drift information for stored symbolic refs."""

    checks: list[dict[str, object]] = []
    targets = (
        ("base", release.git_base_ref, release.git_base_sha),
        ("head", release.git_head_ref, release.git_head_sha),
    )
    for label, ref, stored_sha in targets:
        if stored_sha is None:
            continue
        if ref is None:
            checks.append(
                {
                    "label": label,
                    "ref": None,
                    "stored_sha": stored_sha,
                    "current_sha": stored_sha,
                    "status": "pinned",
                    "provenance": "immutable_sha",
                }
            )
            continue
        try:
            current_sha = (
                resolve_base_sha(workspace_root, ref)
                if label == "base"
                else resolve_git_ref(workspace_root, ref)
            )
            status = "drifted" if current_sha != stored_sha else "current"
            check: dict[str, object] = {
                "label": label,
                "ref": ref,
                "stored_sha": stored_sha,
                "current_sha": current_sha,
                "status": status,
                "provenance": "symbolic_ref",
            }
        except LaunchError as exc:
            check = {
                "label": label,
                "ref": ref,
                "stored_sha": stored_sha,
                "current_sha": None,
                "status": "unknown",
                "provenance": "symbolic_ref",
                "message": exc.message,
            }
        checks.append(check)
    if not checks:
        return None
    if any(check["status"] == "drifted" for check in checks):
        status = "drifted"
    elif any(check["status"] == "unknown" for check in checks):
        status = "unknown"
    elif all(check["status"] == "pinned" for check in checks):
        status = "pinned"
    else:
        status = "current"
    return {"status": status, "checks": checks}


# Conventional-commit prefix -> releaseledger entry kind inference.
# Used for candidate entries; review/strict only WARNs on uncertain inference.
_CONVENTIONAL_KIND_MAP = (
    (re.compile(r"^\w+\(\)", re.IGNORECASE), None),  # scoped, decide by type
    (re.compile(r"^feat(\(.+\))?!?:", re.IGNORECASE), "added"),
    (re.compile(r"^fix(\(.+\))?!?:", re.IGNORECASE), "fixed"),
    (re.compile(r"^docs?(\(.+\))?!?:", re.IGNORECASE), "docs"),
    (re.compile(r"^perf(\(.+\))?!?:", re.IGNORECASE), "changed"),
    (re.compile(r"^refactor(\(.+\))?!?:", re.IGNORECASE), "changed"),
    (re.compile(r"^revert(\(.+\))?!?:", re.IGNORECASE), "fixed"),
    (re.compile(r"^chore(\(.+\))?!?:", re.IGNORECASE), "internal"),
    (re.compile(r"^test(\(.+\))?!?:", re.IGNORECASE), "internal"),
    (re.compile(r"^build(\(.+\))?!?:", re.IGNORECASE), "internal"),
    (re.compile(r"^ci(\(.+\))?!?:", re.IGNORECASE), "internal"),
    (re.compile(r"^style(\(.+\))?!?:", re.IGNORECASE), "internal"),
)

# Free-text subject heuristics when there is no conventional prefix.
_SUBJECT_KIND_MAP = (
    (re.compile(r"\badd(ed|ing)?\b", re.IGNORECASE), "added"),
    (re.compile(r"\bnew\b", re.IGNORECASE), "added"),
    (re.compile(r"\bfix(ed|es|ing)?\b", re.IGNORECASE), "fixed"),
    (re.compile(r"\bbug\b", re.IGNORECASE), "fixed"),
    (re.compile(r"\bremov(e|ed|ing|al)\b", re.IGNORECASE), "removed"),
    (re.compile(r"\bdeprecat(e|ed|ing|ion)\b", re.IGNORECASE), "removed"),
    (re.compile(r"\bdocument(ed|ing|ation)\b", re.IGNORECASE), "docs"),
    (re.compile(r"\brefactor", re.IGNORECASE), "changed"),
    (re.compile(r"\bupdat(e|ed|ing)\b", re.IGNORECASE), "changed"),
    (re.compile(r"\bchang(e|ed|ing)\b", re.IGNORECASE), "changed"),
    (re.compile(r"\bimprov(e|ed|ing|ement)\b", re.IGNORECASE), "changed"),
)

# PR/issue reference patterns in commit subjects/bodies (GitHub style).
_PR_HASH_RE = re.compile(r"#(\d+)")
_ISSUE_REF_RE = re.compile(r"\bissues?/(\d+)\b", re.IGNORECASE)

# GitHub merge commit pattern: "Merge pull request #3 from user/branch"
_MERGE_PR_RE = re.compile(
    r"^Merge pull request #(\d+) from ([^/\s]+)",
    re.IGNORECASE,
)

# GitHub noreply email patterns for contributor handle extraction
_NOREPLY_EMAIL_RE = re.compile(
    r"(?:\d+\+)?([^@]+)@users\.noreply\.github\.com",
    re.IGNORECASE,
)


def _extract_contributor_handles(
    author_name: str, author_email: str, subject: str
) -> tuple[str, ...]:
    """Extract contributor handles from commit metadata.

    Returns a tuple of canonical contributor tokens (e.g. '@neurlang').
    Handles are extracted from:
    1. GitHub noreply email addresses
    2. Merge commit messages ("Merge pull request #N from user/branch")
    """
    handles: list[str] = []
    seen: set[str] = set()

    # Try noreply email
    noreply_match = _NOREPLY_EMAIL_RE.search(author_email)
    if noreply_match:
        handle = noreply_match.group(1)
        if handle and handle not in seen:
            seen.add(handle)
            handles.append(f"@{handle}")

    # Try merge commit subject
    merge_match = _MERGE_PR_RE.match(subject)
    if merge_match:
        handle = merge_match.group(2)
        if handle and handle not in seen:
            seen.add(handle)
            handles.append(f"@{handle}")

    return tuple(handles)


@dataclass(frozen=True)
class _CommitMeta:
    """Internal typed commit metadata (NUL-delimited git show -s parse)."""

    sha: str
    short_sha: str
    parents: tuple[str, ...]
    author_name: str
    author_email: str
    authored_at: str
    committed_at: str
    subject: str
    body: str


def contributor_identity_key(value: str) -> str:
    """Return the case-insensitive identity key for a contributor handle."""
    return value.removeprefix("@").casefold()


@dataclass(frozen=True, slots=True)
class GitContributorHistory:
    """Contributor identities found in Git ancestry through a boundary."""

    handles: tuple[str, ...]
    complete: bool
    through_sha: str | None
    basis: str
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class GitSourceCandidate:
    """One reachable commit in a release range, as release-note evidence."""

    sha: str
    short_sha: str
    source_ref: str  # "git:<full-sha>"
    subject: str
    body: str
    author_name: str
    author_email: str
    authored_at: str
    committed_at: str
    parents: tuple[str, ...]
    is_merge: bool
    include_by_default: bool
    paths: tuple[str, ...]
    additions: int | None
    deletions: int | None
    pr_refs: tuple[str, ...]
    issue_refs: tuple[str, ...]
    contributors: tuple[str, ...]
    inferred_kind: str
    inferred_summary: str
    diff_excerpt: str | None


@dataclass(frozen=True)
class ReleaseSnapshot:
    """Resolved release snapshot used by git-backed release commands.

    ``base_ref`` / ``head_ref`` are display-oriented values that preserve stored
    symbolic refs where possible. ``base_spec`` / ``head_spec`` are the actual
    immutable refs resolved for git commands.
    """

    base_ref: str
    head_ref: str
    base_spec: str
    head_spec: str
    base_sha: str
    head_sha: str
    source: str


# --------------------------------------------------------------------------
# Low-level subprocess helper
# --------------------------------------------------------------------------


def _run_git(
    workspace_root: Path, args: list[str], *, input_text: str | None = None
) -> subprocess.CompletedProcess[str]:
    """Run git with captured text output (never raises CalledProcessError)."""
    return subprocess.run(
        ["git", "-C", str(workspace_root), *args],
        check=False,
        text=True,
        input=input_text,
        capture_output=True,
    )


def _require_git_available(
    result: subprocess.CompletedProcess[str], *, what: str
) -> None:
    """Turn a git invocation failure into an actionable LaunchError."""
    if result.returncode == 0:
        return
    err = (result.stderr or "").strip()
    low = err.lower()
    if "not a git repository" in low or "not a git worktree" in low:
        raise LaunchError(
            f"{what}: {workspace_root_hint()}{err}",
            code=CODE_USAGE_ERROR,
            exit_code=2,
            remediation=[
                "Run releaseledger inside a git worktree.",
                "Initialize one with `git init` if needed.",
            ],
        )
    if "usage:" in low and "git" in low:
        raise LaunchError(
            f"{what}: git rejected the request: {err}",
            code=CODE_USAGE_ERROR,
            exit_code=2,
        )
    raise LaunchError(
        f"{what}: git exited {result.returncode}: {err}",
        code=CODE_USAGE_ERROR,
        exit_code=2,
    )


def workspace_root_hint() -> str:
    return ""


def _check_git_installed() -> None:
    """Raise a clear error if git is not installed at all."""
    try:
        result = subprocess.run(
            ["git", "--version"],
            check=False,
            text=True,
            capture_output=True,
        )
    except FileNotFoundError as exc:
        raise LaunchError(
            "git is not installed or not on PATH; git-first features require git.",
            code=CODE_USAGE_ERROR,
            exit_code=2,
            remediation=["Install git and ensure `git --version` works."],
        ) from exc
    if result.returncode != 0:
        raise LaunchError(
            f"git is not usable: {result.stderr.strip()}",
            code=CODE_USAGE_ERROR,
            exit_code=2,
        )


# --------------------------------------------------------------------------
# Public API
# --------------------------------------------------------------------------


def is_git_worktree(workspace_root: Path) -> bool:
    """Return True when ``workspace_root`` is inside a git worktree."""
    result = _run_git(workspace_root, ["rev-parse", "--is-inside-work-tree"])
    if result.returncode != 0:
        return False
    return result.stdout.strip().lower() == "true"


def detect_git_object_format(workspace_root: Path) -> GitObjectFormat:
    """Return the repository's storage object format or raise an actionable error."""
    _check_git_installed()
    if not is_git_worktree(workspace_root):
        raise LaunchError(
            f"Not a git worktree: {workspace_root}",
            code=CODE_USAGE_ERROR,
            exit_code=2,
            remediation=["Run releaseledger inside a git worktree."],
        )
    result = _run_git(workspace_root, ["rev-parse", "--show-object-format=storage"])
    _require_git_available(result, what="git rev-parse --show-object-format=storage")
    object_format = result.stdout.strip().lower()
    if object_format not in GIT_OBJECT_FORMAT_LENGTHS:
        raise LaunchError(
            f"Unsupported Git object format {object_format!r}. "
            "Releaseledger supports Git SHA-1 and SHA-256 repositories.",
            code=CODE_USAGE_ERROR,
            exit_code=2,
        )
    return object_format


def _resolve_empty_tree_oid(
    workspace_root: Path, object_format: GitObjectFormat
) -> str:
    result = _run_git(
        workspace_root, ["hash-object", "-t", "tree", "--stdin"], input_text=""
    )
    _require_git_available(result, what="git hash-object -t tree --stdin")
    raw_oid = result.stdout.strip()
    expected_length = GIT_OBJECT_FORMAT_LENGTHS[object_format]
    try:
        oid = normalize_full_git_oid(raw_oid)
    except LaunchError as exc:
        raise LaunchError(
            f"Git returned an invalid {object_format} empty-tree object ID: "
            f"expected {expected_length} hexadecimal characters, got {raw_oid!r}.",
            code=CODE_USAGE_ERROR,
            exit_code=2,
        ) from exc
    if len(oid) != expected_length:
        raise LaunchError(
            f"Git returned an invalid {object_format} empty-tree object ID: "
            f"expected {expected_length} hexadecimal characters, got {len(oid)}.",
            code=CODE_USAGE_ERROR,
            exit_code=2,
        )
    return oid


def resolve_empty_tree_oid(workspace_root: Path) -> str:
    """Derive the repository-format-specific empty-tree OID without writing it."""
    object_format = detect_git_object_format(workspace_root)
    return _resolve_empty_tree_oid(workspace_root, object_format)


def repository_git_info(workspace_root: Path) -> GitRepositoryInfo:
    """Return supported repository object-format and empty-tree information."""
    object_format = detect_git_object_format(workspace_root)
    return GitRepositoryInfo(
        object_format=object_format,
        oid_length=GIT_OBJECT_FORMAT_LENGTHS[object_format],
        empty_tree_oid=_resolve_empty_tree_oid(workspace_root, object_format),
    )


def resolve_git_ref(workspace_root: Path, ref: str) -> str:
    """Return the full Git commit object ID for ``ref``.

    Raises :class:`LaunchError` when Git is missing, the workspace is not a
    worktree, the object format is unsupported, or ``ref`` cannot resolve to a
    commit object of the repository's expected ID length.
    """
    object_format = detect_git_object_format(workspace_root)
    result = _run_git(workspace_root, ["rev-parse", "--verify", f"{ref}^{{commit}}"])
    if result.returncode != 0:
        raise LaunchError(
            f"Cannot resolve git ref {ref!r}: {(result.stderr or '').strip()}",
            code=CODE_USAGE_ERROR,
            exit_code=2,
            remediation=[
                f"Check the ref with `git rev-parse --verify {ref}^{{commit}}`.",
            ],
        )
    raw_oid = result.stdout.strip()
    expected_length = GIT_OBJECT_FORMAT_LENGTHS[object_format]
    try:
        oid = normalize_full_git_oid(raw_oid)
    except LaunchError as exc:
        raise LaunchError(
            f"Resolved ref {ref!r} returned an invalid {object_format} commit "
            f"object ID: expected {expected_length} hexadecimal characters, "
            f"got {raw_oid!r}.",
            code=CODE_USAGE_ERROR,
            exit_code=2,
        ) from exc
    if len(oid) != expected_length:
        raise LaunchError(
            f"Resolved ref {ref!r} returned an invalid {object_format} commit "
            f"object ID: expected {expected_length} hexadecimal characters, "
            f"got {len(oid)}.",
            code=CODE_USAGE_ERROR,
            exit_code=2,
        )
    return oid


def _collect_history_handles(
    workspace_root: Path, *, through_sha: str
) -> tuple[str, ...]:
    """Collect contributor handles from all commits reachable from ``through_sha``."""
    fmt = "%H%x00%an%x00%ae%x00%s%x1e"
    result = _run_git(
        workspace_root,
        ["log", "--format=" + fmt, "--no-decorate", through_sha],
    )
    _require_git_available(result, what=f"git log {through_sha}")
    displays: dict[str, str] = {}
    for record in result.stdout.split("\x1e"):
        fields = record.rstrip("\n").split("\x00")
        if len(fields) < 4:
            continue
        _, author_name, author_email, subject = fields[:4]
        for handle in _extract_contributor_handles(author_name, author_email, subject):
            displays.setdefault(contributor_identity_key(handle), handle)
    return tuple(displays.values())


def collect_contributor_history(
    workspace_root: Path, *, through_ref: str
) -> GitContributorHistory:
    """Collect verified contributor history through a Git release boundary.

    The scan is local-only and includes every commit reachable from the resolved
    boundary, including merge commits. A shallow repository is reported as
    incomplete because its ancestry cannot prove that no earlier contributor
    exists. The available handles are retained for diagnostics but must not be
    used for first-contribution claims when ``complete`` is false.
    """
    _check_git_installed()
    if is_root_base_ref(through_ref, workspace_root):
        return GitContributorHistory(
            handles=(),
            complete=True,
            through_sha=resolve_empty_tree_oid(workspace_root),
            basis="git_ancestry",
        )
    through_sha = resolve_git_ref(workspace_root, through_ref)
    shallow_result = _run_git(workspace_root, ["rev-parse", "--is-shallow-repository"])
    _require_git_available(shallow_result, what="git rev-parse --is-shallow-repository")
    handles = _collect_history_handles(workspace_root, through_sha=through_sha)
    if shallow_result.stdout.strip().lower() == "true":
        return GitContributorHistory(
            handles=handles,
            complete=False,
            through_sha=through_sha,
            basis="shallow_git_history",
            warnings=(
                "Git contributor history is incomplete because the repository is shallow.",
            ),
        )
    return GitContributorHistory(
        handles=handles,
        complete=True,
        through_sha=through_sha,
        basis="git_ancestry",
    )


def _verify_ancestry(
    workspace_root: Path, *, base_sha: str, head_sha: str, allow_diverged: bool
) -> None:
    result = _run_git(
        workspace_root, ["merge-base", "--is-ancestor", base_sha, head_sha]
    )
    if result.returncode == 0:
        return
    if result.returncode == 1 and allow_diverged:
        # base is not an ancestor but caller accepted divergence.
        return
    if result.returncode == 1:
        raise LaunchError(
            f"Base commit {base_sha[:7]} is not an ancestor of head {head_sha[:7]}.",
            code=CODE_USAGE_ERROR,
            exit_code=2,
            remediation=[
                (
                    "Use a base ref that is an ancestor of the head ref, or pass"
                    " --allow-diverged-base."
                ),
            ],
        )
    _require_git_available(result, what="git merge-base --is-ancestor")


def collect_git_candidates(
    workspace_root: Path,
    *,
    base_ref: str,
    head_ref: str = GIT_DEFAULT_HEAD,
    include_merges: str = GIT_DEFAULT_INCLUDE_MERGES,
    max_diff_chars: int = GIT_DEFAULT_MAX_DIFF_CHARS,
    max_commits: int = GIT_DEFAULT_MAX_COMMITS,
    allow_diverged_base: bool = False,
    require_clean_worktree: bool = False,
) -> list[GitSourceCandidate]:
    """Collect release-note candidate commits in ``base_ref..head_ref``.

    Uses ``git rev-list --reverse --topo-order <base>..<head>`` so every commit
    reachable from head but not base is included (correct for merges, rebases,
    squashes, amends). Merge policy controls whether merge commits become
    candidate entries (design §6.5).

    Raises :class:`LaunchError` for: git not installed, not a worktree,
    unresolvable base/head, base not an ancestor (unless
    ``allow_diverged_base``), dirty worktree (when ``require_clean_worktree``),
    and range overruns (``max_commits``).
    """
    if include_merges not in MERGE_POLICIES:
        raise LaunchError(
            f"Invalid include_merges {include_merges!r}; expected one of"
            f" {', '.join(MERGE_POLICIES)}.",
            code=CODE_USAGE_ERROR,
            exit_code=2,
        )
    _check_git_installed()
    if not is_git_worktree(workspace_root):
        raise LaunchError(
            f"Not a git worktree: {workspace_root}",
            code=CODE_USAGE_ERROR,
            exit_code=2,
            remediation=["Run releaseledger inside a git worktree."],
        )
    if require_clean_worktree:
        _require_clean(workspace_root)
    if is_root_base_ref(base_ref, workspace_root):
        base_sha = resolve_empty_tree_oid(workspace_root)
        head_sha = resolve_git_ref(workspace_root, head_ref)
        rev_list_args = ["rev-list", "--reverse", "--topo-order", head_sha]
    else:
        base_sha = resolve_git_ref(workspace_root, base_ref)
        head_sha = resolve_git_ref(workspace_root, head_ref)
        if base_sha == head_sha:
            return []
        _verify_ancestry(
            workspace_root,
            base_sha=base_sha,
            head_sha=head_sha,
            allow_diverged=allow_diverged_base,
        )
        rev_list_args = [
            "rev-list",
            "--reverse",
            "--topo-order",
            f"{base_sha}..{head_sha}",
        ]
    rev_list = _run_git(workspace_root, rev_list_args)
    _require_git_available(rev_list, what="git rev-list")
    shas = [line.strip() for line in rev_list.stdout.splitlines() if line.strip()]
    if len(shas) > max_commits:
        raise LaunchError(
            f"Git range {base_ref}..{head_ref} contains {len(shas)} commits;"
            f" exceeds max_commits={max_commits}.",
            code=CODE_USAGE_ERROR,
            exit_code=2,
            remediation=[
                "Narrow the range, or raise [git] max_commits in .releaseledger.toml.",
            ],
        )
    candidates: list[GitSourceCandidate] = []
    # Track skipped merge metadata for attribution propagation.
    # For each skipped merge, identify commits introduced by that merge
    # and attach PR/contributor metadata to them.
    skipped_merges: list[
        tuple[str, tuple[str, ...], tuple[str, ...]]
    ] = []  # (merge_sha, prs, contributors)
    for sha in shas:
        meta = _commit_metadata(workspace_root, sha)
        is_merge = len(meta.parents) >= 2
        if is_merge and include_merges == "nontrivial":
            # Extract PR/contributor from the merge commit message
            pr_refs, _ = _extract_refs(meta.subject, meta.body)
            contributors = _extract_contributor_handles(
                meta.author_name, meta.author_email, meta.subject
            )
            if pr_refs or contributors:
                skipped_merges.append((sha, tuple(pr_refs), contributors))
        candidate = _build_candidate(
            workspace_root,
            sha=sha,
            include_merges=include_merges,
            max_diff_chars=max_diff_chars,
        )
        if candidate is None:
            continue
        candidates.append(candidate)

    # Propagate skipped merge attribution to non-merge candidates.
    # For each skipped merge, find commits introduced by the merge (second parent lineage)
    # and add the merge's PR/contributor metadata if not already present.
    if skipped_merges and include_merges == "nontrivial":
        for merge_sha, merge_prs, merge_contributors in skipped_merges:
            merge_meta = _commit_metadata(workspace_root, merge_sha)
            if len(merge_meta.parents) < 2:
                continue
            second_parent = merge_meta.parents[1]
            # Get commits in second parent lineage that are in our range
            try:
                introduced_result = _run_git(
                    workspace_root,
                    [
                        "rev-list",
                        second_parent,
                        "--not",
                        merge_meta.parents[0],
                        "--reverse",
                    ],
                )
                if introduced_result.returncode == 0:
                    introduced_shas = {
                        line.strip()
                        for line in introduced_result.stdout.splitlines()
                        if line.strip()
                    }
                    # Attach attribution to matching candidates
                    for i, candidate in enumerate(candidates):
                        if candidate.sha in introduced_shas:
                            # Merge PR refs and contributors
                            existing_prs = set(candidate.pr_refs)
                            existing_contributors = set(candidate.contributors)
                            new_prs = existing_prs | set(merge_prs)
                            new_contributors = existing_contributors | set(
                                merge_contributors
                            )
                            if (
                                new_prs != existing_prs
                                or new_contributors != existing_contributors
                            ):
                                from dataclasses import replace

                                # Deduplicate contributors preserving order
                                seen_contrib: set[str] = set()
                                merged_contributors: list[str] = []
                                for c in [*candidate.contributors, *merge_contributors]:
                                    if c not in seen_contrib:
                                        seen_contrib.add(c)
                                        merged_contributors.append(c)
                                candidates[i] = replace(
                                    candidate,
                                    pr_refs=tuple(sorted(new_prs)),
                                    contributors=tuple(merged_contributors),
                                )
            except Exception:
                pass  # Best-effort attribution propagation

    return candidates


def _require_clean(workspace_root: Path) -> None:
    status = _run_git(workspace_root, ["status", "--porcelain"])
    _require_git_available(status, what="git status --porcelain")
    if status.stdout.strip():
        raise LaunchError(
            "Worktree is dirty and require_clean_worktree is enabled.",
            code=CODE_USAGE_ERROR,
            exit_code=2,
            remediation=[
                (
                    "Commit or stash changes before scanning, or set"
                    " [git] require_clean_worktree = false."
                ),
            ],
        )


def _build_candidate(
    workspace_root: Path,
    *,
    sha: str,
    include_merges: str,
    max_diff_chars: int,
) -> GitSourceCandidate | None:
    meta = _commit_metadata(workspace_root, sha)
    is_merge = len(meta.parents) >= 2
    # Merge policy: never/always are explicit. nontrivial skips merges as
    # candidate entries but keeps their PR metadata available to the caller via
    # the returned candidate list when include_merges == "always"; for
    # "nontrivial"/"never" the merge is skipped from candidate entries.
    if is_merge and (include_merges == "never" or include_merges == "nontrivial"):
        # Skipped from candidate entries. PR metadata is preserved on the
        # commit but not surfaced as a candidate (design §6.5).
        return None
        # include_merges == "always": fall through and include it.
    paths, additions, deletions = _changed_paths(workspace_root, sha)
    pr_refs, issue_refs = _extract_refs(meta.subject, meta.body)
    contributors = _extract_contributor_handles(
        meta.author_name, meta.author_email, meta.subject
    )
    inferred_kind = _infer_kind(meta.subject)
    # Intentionally blank: commit subjects are evidence, not changelog prose.
    # Agents must write release-entry summaries from reviewed behavior/diffs.
    inferred_summary = ""
    diff_excerpt = _diff_excerpt(workspace_root, sha, max_diff_chars)
    return GitSourceCandidate(
        sha=sha,
        short_sha=meta.short_sha,
        source_ref=f"git:{sha}",
        subject=meta.subject,
        body=meta.body,
        author_name=meta.author_name,
        author_email=meta.author_email,
        authored_at=meta.authored_at,
        committed_at=meta.committed_at,
        parents=meta.parents,
        is_merge=is_merge,
        include_by_default=True,
        paths=tuple(paths),
        additions=additions,
        deletions=deletions,
        pr_refs=tuple(pr_refs),
        issue_refs=tuple(issue_refs),
        contributors=contributors,
        inferred_kind=inferred_kind,
        inferred_summary=inferred_summary,
        diff_excerpt=diff_excerpt,
    )


# %H%x00%h%x00%P%x00%an%x00%ae%x00%aI%x00%cI%x00%s%x00%b
_META_FIELDS = (
    "sha",
    "short_sha",
    "parents",
    "author_name",
    "author_email",
    "authored_at",
    "committed_at",
    "subject",
    "body",
)


def _commit_metadata(workspace_root: Path, sha: str) -> _CommitMeta:
    fmt = "%H%x00%h%x00%P%x00%an%x00%ae%x00%aI%x00%cI%x00%s%x00%b"
    result = _run_git(workspace_root, ["show", "-s", f"--format={fmt}", sha])
    _require_git_available(result, what=f"git show -s {sha}")
    raw = result.stdout
    # %b can contain newlines; only split on NUL.
    parts = raw.split("\x00")
    # Pad in case %b is empty (trailing NUL may be absent).
    while len(parts) < len(_META_FIELDS):
        parts.append("")
    values = list(zip(_META_FIELDS, parts, strict=False))
    fields = dict(values)
    parents = tuple(p for p in str(fields.get("parents", "")).split() if p)
    return _CommitMeta(
        sha=str(fields.get("sha", sha)),
        short_sha=str(fields.get("short_sha", sha[:7])),
        parents=parents,
        author_name=str(fields.get("author_name", "")),
        author_email=str(fields.get("author_email", "")),
        authored_at=str(fields.get("authored_at", "")),
        committed_at=str(fields.get("committed_at", "")),
        subject=str(fields.get("subject", "")).rstrip("\n"),
        body=str(fields.get("body", "")).rstrip("\n"),
    )


def _changed_paths(
    workspace_root: Path, sha: str
) -> tuple[list[str], int | None, int | None]:
    """Return (paths, additions, deletions) for ``sha``."""
    # name-status for the path list (handles renames via -M).
    ns = _run_git(
        workspace_root,
        ["diff-tree", "--no-commit-id", "--name-status", "-r", "-M", sha],
    )
    _require_git_available(ns, what=f"git diff-tree {sha}")
    paths: list[str] = []
    for line in ns.stdout.splitlines():
        if not line.strip():
            continue
        # name-status lines look like "M\tpath" or "R100\told\tnew".
        bits = line.split("\t")
        if len(bits) >= 2:
            # take the final path (the new path for renames).
            paths.append(bits[-1])
    # numstat for additions/deletions when available.
    numstat = _run_git(
        workspace_root,
        ["diff-tree", "--no-commit-id", "--numstat", "-r", "-M", sha],
    )
    additions: int | None = None
    deletions: int | None = None
    if numstat.returncode == 0:
        add_total = 0
        del_total = 0
        seen_any = False
        for line in numstat.stdout.splitlines():
            cells = line.split("\t")
            if len(cells) < 3:
                continue
            a, d = cells[0], cells[1]
            if a == "-" or d == "-":
                # binary file; cannot count.
                continue
            try:
                add_total += int(a)
                del_total += int(d)
                seen_any = True
            except ValueError:
                continue
        if seen_any:
            additions = add_total
            deletions = del_total
    return paths, additions, deletions


def _diff_excerpt(workspace_root: Path, sha: str, max_chars: int) -> str | None:
    """Return a bounded patch excerpt for ``sha`` or None if empty."""
    if max_chars <= 0:
        return None
    result = _run_git(
        workspace_root,
        [
            "show",
            "--format=",
            "--find-renames",
            "--find-copies",
            "--patch",
            "--stat",
            sha,
        ],
    )
    if result.returncode != 0:
        return None
    text = result.stdout
    if len(text) > max_chars:
        text = text[:max_chars] + "\n... (truncated)"
    return text or None


def _extract_refs(subject: str, body: str) -> tuple[list[str], list[str]]:
    """Extract GitHub-style PR and issue references from a commit.

    Deterministic model:
      - any ``#N`` token (subject first, then body) -> ``github:pr-N``
      - explicit ``issues/N`` / ``issue/N``          -> ``github:issue-N``

    GitHub treats ``Fixes #42`` ambiguously (issue or PR); releaseledger
    surfaces ``#N`` as a PR reference because that is the most common
    provenance users attach to a shipped commit. Reviewers can refine in
    the curated entry.
    """
    text = f"{subject}\n{body}"
    prs: list[str] = []
    seen_pr: set[str] = set()
    for match in _PR_HASH_RE.finditer(text):
        num = match.group(1)
        ref = f"github:pr-{num}"
        if ref not in seen_pr:
            seen_pr.add(ref)
            prs.append(ref)
    issues: list[str] = []
    seen_issue: set[str] = set()
    for match in _ISSUE_REF_RE.finditer(text):
        num = match.group(1)
        ref = f"github:issue-{num}"
        if ref not in seen_issue:
            seen_issue.add(ref)
            issues.append(ref)
    return prs, issues


def _infer_kind(subject: str) -> str:
    for pattern, kind in _CONVENTIONAL_KIND_MAP:
        if kind is None:
            continue
        if pattern.search(subject):
            return kind
    for pattern, kind in _SUBJECT_KIND_MAP:
        if pattern.search(subject):
            return kind
    return "changed"


def build_git_range_summary(
    workspace_root: Path,
    *,
    base_ref: str,
    head_ref: str = GIT_DEFAULT_HEAD,
    include_merges: str = GIT_DEFAULT_INCLUDE_MERGES,
    allow_diverged_base: bool = False,
    require_clean_worktree: bool = False,
) -> dict[str, object]:
    """Return a deterministic summary of a git release range.

    Includes resolved refs, full SHAs, the ``base..head`` range string, the
    total commit count, the number of merge commits in range, and how many
    candidate entries the merge policy produced.
    """
    _check_git_installed()
    head_sha = resolve_git_ref(workspace_root, head_ref)
    if is_root_base_ref(base_ref, workspace_root):
        base_sha = resolve_empty_tree_oid(workspace_root)
        rev_list_args = ["rev-list", "--reverse", "--topo-order", head_sha]
    else:
        base_sha = resolve_git_ref(workspace_root, base_ref)
        _verify_ancestry(
            workspace_root,
            base_sha=base_sha,
            head_sha=head_sha,
            allow_diverged=allow_diverged_base,
        )
        rev_list_args = [
            "rev-list",
            "--reverse",
            "--topo-order",
            f"{base_sha}..{head_sha}",
        ]
    rev_list = _run_git(workspace_root, rev_list_args)
    _require_git_available(rev_list, what="git rev-list")
    all_shas = [line.strip() for line in rev_list.stdout.splitlines() if line.strip()]
    merge_count = 0
    for sha in all_shas:
        meta = _commit_metadata(workspace_root, sha)
        if len(meta.parents) >= 2:
            merge_count += 1
    candidates = collect_git_candidates(
        workspace_root,
        base_ref=base_ref,
        head_ref=head_ref,
        include_merges=include_merges,
        allow_diverged_base=allow_diverged_base,
        require_clean_worktree=require_clean_worktree,
    )
    return {
        "kind": "git_range_summary",
        "base_ref": base_ref,
        "base_sha": base_sha,
        "head_ref": head_ref,
        "head_sha": head_sha,
        "range": (
            f":root..{head_sha}"
            if is_root_base_ref(base_ref, workspace_root)
            else f"{base_sha}..{head_sha}"
        ),
        "commit_count": len(all_shas),
        "merge_commit_count": merge_count,
        "merge_commits_skipped": (
            merge_count if include_merges in ("never", "nontrivial") else 0
        ),
        "candidate_count": len(candidates),
        "git_object_format": detect_git_object_format(workspace_root),
        "include_merges": include_merges,
    }


def generate_git_scaffold_batch(
    workspace_root: Path,
    *,
    release_version: str,
    base_ref: str,
    head_ref: str = GIT_DEFAULT_HEAD,
    include_merges: str = GIT_DEFAULT_INCLUDE_MERGES,
    status: str = "draft",
) -> dict[str, object]:
    """Return a metadata-rich entry scaffold batch for a git snapshot."""
    base_sha = resolve_base_sha(workspace_root, base_ref)
    head_sha = resolve_git_ref(workspace_root, head_ref)
    candidates = collect_git_candidates(
        workspace_root,
        base_ref=base_ref,
        head_ref=head_ref,
        include_merges=include_merges,
    )
    entries: list[dict[str, object]] = []
    for candidate in candidates:
        entries.append(
            {
                "kind": candidate.inferred_kind,
                "summary": "",
                "status": status,
                "source_refs": [candidate.source_ref],
                "paths": list(candidate.paths),
                "sources": [candidate.source_ref],
                "prs": list(candidate.pr_refs),
                "issues": list(candidate.issue_refs),
                "contributors": list(candidate.contributors),
            }
        )
    return {
        "schema": "releaseledger.entry-batch.v1",
        "operation": "create",
        "schema_version": 1,
        "object_type": "release_entry_batch",
        "release_version": release_version,
        "git_base_ref": base_ref,
        "git_base_sha": base_sha,
        "git_head_ref": head_ref,
        "git_head_sha": head_sha,
        "git_object_format": detect_git_object_format(workspace_root),
        "include_merges": include_merges,
        "entries": entries,
    }


def export_git_evidence(
    workspace_root: Path,
    *,
    release_version: str,
    base_ref: str,
    head_ref: str = GIT_DEFAULT_HEAD,
    include_merges: str = GIT_DEFAULT_INCLUDE_MERGES,
    output_dir: Path,
) -> dict[str, object]:
    """Write deterministic per-commit patch evidence plus a manifest."""
    base_sha = resolve_base_sha(workspace_root, base_ref)
    head_sha = resolve_git_ref(workspace_root, head_ref)
    candidates = collect_git_candidates(
        workspace_root,
        base_ref=base_ref,
        head_ref=head_ref,
        include_merges=include_merges,
    )
    output_dir = output_dir.expanduser().resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    manifest_candidates: list[dict[str, object]] = []
    for candidate in candidates:
        result = _run_git(
            workspace_root,
            [
                "show",
                "--format=",
                "--find-renames",
                "--find-copies",
                "--patch",
                "--stat",
                candidate.sha,
            ],
        )
        _require_git_available(result, what=f"git show {candidate.sha}")
        patch_text = result.stdout
        patch_name = f"{candidate.sha}.patch"
        patch_path = output_dir / patch_name
        patch_path.write_text(patch_text, encoding="utf-8")
        patch_hash = hashlib.sha256(patch_text.encode("utf-8")).hexdigest()
        manifest_candidates.append(
            {
                "sha": candidate.sha,
                "short_sha": candidate.short_sha,
                "source_ref": candidate.source_ref,
                "paths": list(candidate.paths),
                "additions": candidate.additions,
                "deletions": candidate.deletions,
                "patch_file": patch_name,
                "patch_sha256": patch_hash,
            }
        )
    manifest = {
        "schema_version": 1,
        "object_type": "git_evidence_manifest",
        "release_version": release_version,
        "git_base_ref": base_ref,
        "git_base_sha": base_sha,
        "git_head_ref": head_ref,
        "git_head_sha": head_sha,
        "git_object_format": detect_git_object_format(workspace_root),
        "include_merges": include_merges,
        "candidate_count": len(manifest_candidates),
        "candidates": manifest_candidates,
    }
    manifest_path = output_dir / "manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return {
        "kind": "git_evidence",
        "release_version": release_version,
        "output_dir": str(output_dir),
        "manifest": str(manifest_path),
        "git_object_format": detect_git_object_format(workspace_root),
        "candidate_count": len(manifest_candidates),
    }


def net_diff_paths(
    workspace_root: Path, *, base_ref: str, head_ref: str = GIT_DEFAULT_HEAD
) -> list[str]:
    """Return the net-changed paths across ``base..head`` (find-renames).

    Useful for review path-coverage warnings (design §3.3). Does not block
    strict mode unless explicitly enabled.
    """
    base_sha = resolve_base_sha(workspace_root, base_ref)
    head_sha = resolve_git_ref(workspace_root, head_ref)
    result = _run_git(
        workspace_root,
        ["diff", "--name-status", "--find-renames", f"{base_sha}..{head_sha}"],
    )
    head_sha = resolve_git_ref(workspace_root, head_ref)
    result = _run_git(
        workspace_root,
        ["diff", "--name-status", "--find-renames", f"{base_sha}..{head_sha}"],
    )
    _require_git_available(result, what="git diff --name-status")
    paths: list[str] = []
    for line in result.stdout.splitlines():
        if not line.strip():
            continue
        bits = line.split("\t")
        if len(bits) >= 2:
            paths.append(bits[-1])
    return paths


def net_diff_stat(
    workspace_root: Path, *, base_ref: str, head_ref: str = GIT_DEFAULT_HEAD
) -> str:
    """Return ``git diff --stat`` for ``base..head``."""
    base_sha = resolve_base_sha(workspace_root, base_ref)
    head_sha = resolve_git_ref(workspace_root, head_ref)
    result = _run_git(workspace_root, ["diff", "--stat", f"{base_sha}..{head_sha}"])
    head_sha = resolve_git_ref(workspace_root, head_ref)
    result = _run_git(workspace_root, ["diff", "--stat", f"{base_sha}..{head_sha}"])
    _require_git_available(result, what="git diff --stat")
    return result.stdout
