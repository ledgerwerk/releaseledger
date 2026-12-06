"""Release service: create, tag, finalize, list, and show releases.

Services return plain dict payloads and raise :class:`LaunchError`. They never
print or call ``typer.Exit``. Every mutation persists the record, appends one
event, and rebuilds the indexes.
"""

from __future__ import annotations

import datetime
import json
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, cast

import ledgercore
import yaml

from releaseledger.domain.audit import (
    CommitAuditSheetRecord,
    audit_sheet_to_dict,
)
from releaseledger.domain.event import (
    EVENT_RELEASE_CANCELED,
    EVENT_RELEASE_CHAIN_REPAIRED,
    EVENT_RELEASE_CREATED,
    EVENT_RELEASE_FINALIZED,
    EVENT_RELEASE_RENAMED,
    EVENT_RELEASE_RESTORED,
    EVENT_RELEASE_TAGGED,
    EVENT_RELEASE_UPDATED,
)
from releaseledger.domain.release import (
    ReleaseRecord,
    parse_release_version_tuple,
    release_identity_key,
)
from releaseledger.domain.source_ref import normalize_source_ref
from releaseledger.domain.states import RELEASE_STATUSES
from releaseledger.domain.versioning import bump_versioning
from releaseledger.errors import (
    CODE_CONFLICT,
    CODE_NOT_FOUND,
    CODE_USAGE_ERROR,
    CODE_VALIDATION_ERROR,
    LaunchError,
)
from releaseledger.services.audit import (
    CommitAuditPreparation,
    create_commit_audit_sheet,
    plan_commit_audit_preparation,
    refresh_commit_audit_sheet,
    render_commit_audit_decisions_template,
)
from releaseledger.services.changelog_build import (
    find_release_section,
    remove_release_section,
    rename_release_section,
)
from releaseledger.services.events import append_event
from releaseledger.services.git_sources import (
    GIT_DEFAULT_HEAD,
    GIT_DEFAULT_INCLUDE_MERGES,
    ReleaseSnapshot,
    build_git_range_summary,
    collect_git_candidates,
    export_git_evidence,
    generate_git_scaffold_batch,
    is_root_base_ref,
    release_snapshot_drift_report,
    resolve_base_sha,
    resolve_git_ref,
    resolve_release_snapshot,
)
from releaseledger.storage.paths import resolve_project_paths
from releaseledger.storage.store import (
    commit_audit_path,
    list_releases,
    load_commit_audit_sheet,
    load_entries,
    load_release,
    rebuild_indexes,
    release_markdown_path,
    rename_release_bundle,
    replace_canceled_release_bundle,
    save_commit_audit_sheet,
    save_release,
    validate_release_version,
)

__all__ = [
    "cancel_release",
    "check_release_chain",
    "create_release",
    "finalize_release",
    "group_releases_by_identity",
    "import_tags",
    "list_release_records",
    "prepare_release",
    "reconcile_releases",
    "rename_release",
    "repair_release_chain",
    "resolve_release_selector",
    "restore_release",
    "set_release_status",
    "show_release",
    "tag_release",
    "update_release",
]

# Sentinel for clearable optional fields on ``update_release``: distinguishes
# "not supplied" (``UNSET``) from "explicitly clear to None".
UNSET: object = object()

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_FINALIZABLE_STATUSES = frozenset({"planned", "draft", "candidate"})

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_FINALIZABLE_STATUSES = frozenset({"planned", "draft", "candidate"})


def _validate_released_at_for_status(
    status: str,
    released_at: str | None,
    *,
    explicit: bool = True,
) -> None:
    """Enforce that ``released_at`` records completed publication only."""
    if explicit and released_at is not None and status != "released":
        raise LaunchError(
            "--released-at is the actual release date persisted only after publication "
            "and cannot be set "
            "YYYY-MM-DD` for a proposed date, or `release finalize VERSION "
            "--released-at YYYY-MM-DD` when shipped.",
            code=CODE_VALIDATION_ERROR,
            exit_code=2,
            remediation=[
                "Use `release prepare VERSION --released-at YYYY-MM-DD` while preparing.",
                "Use `release finalize VERSION --released-at YYYY-MM-DD` when shipped.",
            ],
        )


def resolve_release_selector(workspace_root: Path, selector: str) -> str:
    """Resolve a raw release version or its unique semantic alias."""
    validate_release_version(selector)
    records = list_releases(workspace_root)
    exact = next((record for record in records if record.version == selector), None)
    if exact is not None:
        return exact.version
    identity = release_identity_key(selector)
    matches = [
        record.version
        for record in records
        if release_identity_key(record.version) == identity
    ]
    if not matches:
        raise LaunchError(
            f"Release not found: {selector}",
            code=CODE_NOT_FOUND,
            exit_code=2,
        )
    if len(matches) > 1:
        raise LaunchError(
            f"Release selector {selector!r} is ambiguous: {', '.join(sorted(matches))}",
            code=CODE_CONFLICT,
            exit_code=2,
            data={"selector": selector, "matches": sorted(matches)},
        )
    return matches[0]


def _canonicalize_previous_selector(workspace_root: Path, selector: str) -> str:
    """Validate and canonicalize a known predecessor release identity."""
    selector = validate_release_version(selector)
    records = list_releases(workspace_root)
    identity = release_identity_key(selector)
    matches = [
        record.version
        for record in records
        if release_identity_key(record.version) == identity
    ]
    if len(matches) > 1:
        raise LaunchError(
            f"Predecessor selector {selector!r} is ambiguous: "
            f"{', '.join(sorted(matches))}",
            code=CODE_CONFLICT,
            exit_code=2,
            data={"selector": selector, "matches": sorted(matches)},
        )
    return matches[0] if matches else selector


def _today() -> str:
    return datetime.datetime.now(tz=datetime.timezone.utc).date().isoformat()


def _validate_date(value: str, field_name: str) -> str:
    if not _DATE_RE.fullmatch(value):
        raise LaunchError(
            f"{field_name} must be a YYYY-MM-DD date, got {value!r}.",
            code=CODE_USAGE_ERROR,
            exit_code=2,
        )
    # Validate real calendar date
    try:
        datetime.date.fromisoformat(value)
    except ValueError as exc:
        raise LaunchError(
            f"{field_name} must be a valid calendar date, got {value!r}.",
            code=CODE_USAGE_ERROR,
            exit_code=2,
        ) from exc
    return value


def _predecessor_key(
    version: str | None,
    released_at: str | None,
) -> tuple[str, tuple[int, int, int] | None, str]:
    """Return the legacy deterministic key used for display ordering."""
    return (
        released_at or "",
        parse_release_version_tuple(version or ""),
        version or "",
    )


def _compare_release_order(
    predecessor_version: str,
    predecessor_released_at: str | None,
    record_version: str,
    record_released_at: str | None,
) -> tuple[int | None, str]:
    """Compare two release records using a meaningful shared ordering basis."""
    if predecessor_released_at and record_released_at:
        if predecessor_released_at != record_released_at:
            return (
                1 if predecessor_released_at > record_released_at else -1,
                "release_date",
            )
        predecessor_semver = parse_release_version_tuple(predecessor_version)
        record_semver = parse_release_version_tuple(record_version)
        if predecessor_semver is not None and record_semver is not None:
            if predecessor_semver == record_semver:
                return 0, "release_date+semantic_version"
            return (
                1 if predecessor_semver > record_semver else -1,
                "release_date+semantic_version",
            )
        return None, "ambiguous_previous_order"
    predecessor_semver = parse_release_version_tuple(predecessor_version)
    record_semver = parse_release_version_tuple(record_version)
    if predecessor_semver is not None and record_semver is not None:
        if predecessor_semver == record_semver:
            return 0, "semantic_version"
        return (
            1 if predecessor_semver > record_semver else -1,
            "semantic_version",
        )
    return None, "ambiguous_previous_order"


def _is_strictly_newer(
    candidate_key: tuple[str, tuple[int, int, int] | None, str],
    reference_key: tuple[str, tuple[int, int, int] | None, str],
) -> bool:
    """Compatibility helper for callers using the old tuple key."""
    cand_date, cand_semver, cand_ver = candidate_key
    ref_date, ref_semver, ref_ver = reference_key
    if cand_date != ref_date:
        return cand_date > ref_date
    if cand_semver is not None and ref_semver is not None:
        return cand_semver > ref_semver
    return bool(cand_semver is None and ref_semver is None and cand_ver > ref_ver)


def _infer_previous_version(
    workspace_root: Path,
    *,
    candidate_version: str | None = None,
    candidate_released_at: str | None = None,
) -> tuple[str | None, list[str]]:
    """Infer the previous released release version for a new/edited release.

    Returns ``(previous_version_or_None, warnings)``. Excludes canceled
    releases and never infers a predecessor that is strictly newer than the
    candidate, so historical backfills (e.g. adding ``v0.1.0`` after
    ``v0.4.3``) no longer infer a future predecessor. Emits a warning when
    the ordering is ambiguous (same date, non-parseable versions).
    """
    warnings: list[str] = []
    released = [r for r in list_releases(workspace_root) if r.status == "released"]
    if not released:
        return None, warnings
    eligible: list[ReleaseRecord] = []
    ambiguity_seen = False
    for record in released:
        if candidate_version is not None and record.version == candidate_version:
            continue
        comparison, _basis = _compare_release_order(
            record.version,
            record.released_at,
            candidate_version or "",
            candidate_released_at,
        )
        if comparison is None:
            ambiguity_seen = True
            continue
        if comparison > 0:
            continue
        eligible.append(record)
    if not eligible:
        if ambiguity_seen:
            warnings.append(
                "Previous-version inference is ambiguous; pass --previous to "
                "set it explicitly."
            )
        return None, warnings
    eligible.sort(
        key=lambda r: (
            parse_release_version_tuple(r.version) is None,
            parse_release_version_tuple(r.version) or (),
            r.version,
        )
    )
    return eligible[-1].version, warnings


def _validate_source_metadata(
    *,
    boundary_ref: str | None,
    source_refs: tuple[str, ...],
    source_count: int | None,
) -> tuple[str | None, tuple[str, ...], int | None]:
    boundary: str | None = None
    if boundary_ref is not None:
        try:
            boundary = normalize_source_ref(boundary_ref)
        except LaunchError as exc:
            raise LaunchError(
                f"Invalid release boundary ref {boundary_ref!r}: {exc.message}",
                code=CODE_VALIDATION_ERROR,
                exit_code=2,
            ) from exc
    refs: list[str] = []
    for ref in source_refs:
        try:
            canonical = normalize_source_ref(ref)
        except LaunchError as exc:
            raise LaunchError(
                f"Invalid release source ref {ref!r}: {exc.message}",
                code=CODE_VALIDATION_ERROR,
                exit_code=2,
            ) from exc
        if canonical not in refs:
            refs.append(canonical)
    refs_tuple = tuple(refs)
    if source_count is not None and source_count < 0:
        raise LaunchError(
            "--source-count must be zero or greater.",
            code=CODE_VALIDATION_ERROR,
            exit_code=2,
        )
    return boundary, refs_tuple, source_count


def _resolve_git_range(
    workspace_root: Path,
    *,
    existing: ReleaseRecord,
    git_base_ref: str | None,
    git_head_ref: str | None,
    clear_git_range: bool,
) -> dict[str, object]:
    """Resolve --git-base/--git-head into stored git metadata.

    Returns the six git_* fields (refs/SHAs/range/count). When neither ref is
    supplied and clear_git_range is False, returns the existing values unchanged
    (so absence does not wipe stored git metadata). Per design §7.2, resolving
    the range does NOT auto-add source refs.

    Raises LaunchError when the workspace is not a git worktree or a ref cannot
    be resolved (git is optional overall, but --git-base/--git-head are an
    explicit git operation).
    """
    keys = (
        "git_base_ref",
        "git_base_sha",
        "git_head_ref",
        "git_head_sha",
        "git_range",
        "git_commit_count",
    )
    if clear_git_range:
        return {key: None for key in keys}
    base_supplied = git_base_ref is not None and git_base_ref is not UNSET
    head_supplied = git_head_ref is not None and git_head_ref is not UNSET
    if not base_supplied and not head_supplied:
        return {key: getattr(existing, key) for key in keys}
    base = git_base_ref if base_supplied else existing.git_base_ref
    head = git_head_ref if head_supplied else existing.git_head_ref
    if base is None:
        raise LaunchError(
            "--git-head requires --git-base (or a previously stored git base).",
            code=CODE_USAGE_ERROR,
            exit_code=2,
            remediation=["Pass --git-base to set the release range base."],
        )
    if head is None:
        head = GIT_DEFAULT_HEAD
    base_sha = resolve_base_sha(workspace_root, str(base))
    head_sha = resolve_git_ref(workspace_root, str(head))
    summary = build_git_range_summary(
        workspace_root, base_ref=str(base), head_ref=str(head)
    )
    base_ref_display = (
        ":root" if is_root_base_ref(str(base), workspace_root) else str(base)
    )
    return {
        "git_base_ref": base_ref_display,
        "git_base_sha": base_sha,
        "git_head_ref": str(head),
        "git_head_sha": head_sha,
        "git_range": summary["range"],
        "git_commit_count": summary["commit_count"],
    }


def _release_payload(
    workspace_root: Path,
    record: ReleaseRecord,
    event_id: str | None = None,
) -> dict[str, object]:
    paths = resolve_project_paths(workspace_root)
    payload: dict[str, object] = {
        "kind": "release",
        "ledger_ref": paths.ledger_ref,
        "release": record.to_dict(),
    }
    if event_id is not None:
        payload["events"] = [event_id]
    return payload


def _persist_new_release(
    workspace_root: Path,
    record: ReleaseRecord,
    *,
    event_name: str,
    warnings: list[str] | None = None,
) -> dict[str, object]:
    paths = resolve_project_paths(workspace_root)
    if release_markdown_path(paths, record.version).is_file():
        raise LaunchError(
            f"Release version already exists: {record.version}",
            code=CODE_CONFLICT,
            exit_code=2,
            remediation=[f"Run `releaseledger release show {record.version}`."],
        )
    save_release(workspace_root, record, overwrite=False)
    event = append_event(
        workspace_root,
        event=event_name,
        release_version=record.version,
        record_revisions={f"release:{record.version}": record.versioning.revision},
        data={"status": record.status},
    )
    rebuild_indexes(workspace_root)
    payload = _release_payload(workspace_root, record, event.event_id)
    if warnings:
        payload["warnings"] = list(warnings)
    return payload


def create_release(
    workspace_root: Path,
    *,
    version: str,
    title: str | None = None,
    status: str = "planned",
    history_state: str = "curated",
    note: str | None = None,
    previous_version: str | None = None,
    changelog_file: str | None = None,
    released_at: str | None = None,
    boundary_ref: str | None = None,
    source_refs: tuple[str, ...] = (),
    source_count: int | None = None,
) -> dict[str, object]:
    """Create a new release record. Fails if the version already exists."""
    validate_release_version(version)
    if status not in RELEASE_STATUSES:
        raise LaunchError(
            f"Unsupported release status: {status!r}",
            code=CODE_VALIDATION_ERROR,
            exit_code=2,
        )
    if history_state not in {"discovered", "audited", "curated"}:
        raise LaunchError(
            f"Unsupported release history_state: {history_state!r}",
            code=CODE_VALIDATION_ERROR,
            exit_code=2,
        )
    if released_at is not None:
        _validate_date(released_at, "--released-at")
    _validate_released_at_for_status(status, released_at)
    warnings: list[str] = []
    if previous_version is None:
        previous_version, warnings = _infer_previous_version(
            workspace_root,
            candidate_version=version,
            candidate_released_at=released_at,
        )
    else:
        previous_version = _canonicalize_previous_selector(
            workspace_root, previous_version
        )
    boundary_ref, source_refs, source_count = _validate_source_metadata(
        boundary_ref=boundary_ref,
        source_refs=source_refs,
        source_count=source_count,
    )
    record = ReleaseRecord(
        version=version,
        status=status,
        history_state=history_state,
        title=title,
        released_at=released_at,
        previous_version=previous_version,
        note=note,
        changelog_file=changelog_file,
        boundary_ref=boundary_ref,
        source_refs=source_refs,
        source_count=source_count,
    )
    return _persist_new_release(
        workspace_root,
        record,
        event_name=EVENT_RELEASE_CREATED,
        warnings=warnings,
    )


def tag_release(
    workspace_root: Path,
    *,
    version: str,
    note: str | None = None,
    previous_version: str | None = None,
    changelog_file: str | None = None,
    released_at: str | None = None,
    boundary_ref: str | None = None,
    source_refs: tuple[str, ...] = (),
    source_count: int | None = None,
) -> dict[str, object]:
    """Create a release with status 'released' (released_at defaults to today)."""
    validate_release_version(version)
    if released_at is not None:
        _validate_date(released_at, "--released-at")
    else:
        released_at = _today()
    warnings: list[str] = []
    if previous_version is None:
        previous_version, warnings = _infer_previous_version(
            workspace_root,
            candidate_version=version,
            candidate_released_at=released_at,
        )
    else:
        previous_version = _canonicalize_previous_selector(
            workspace_root, previous_version
        )
    boundary_ref, source_refs, source_count = _validate_source_metadata(
        boundary_ref=boundary_ref,
        source_refs=source_refs,
        source_count=source_count,
    )
    record = ReleaseRecord(
        version=version,
        status="released",
        title=f"Release {version}",
        released_at=released_at,
        previous_version=previous_version,
        note=note,
        changelog_file=changelog_file,
        boundary_ref=boundary_ref,
        source_refs=source_refs,
        source_count=source_count,
    )
    return _persist_new_release(
        workspace_root,
        record,
        event_name=EVENT_RELEASE_TAGGED,
        warnings=warnings,
    )


def finalize_release(
    workspace_root: Path,
    *,
    version: str,
    released_at: str | None = None,
    changelog_file: str | None = None,
) -> dict[str, object]:
    """Transition a planned, draft, or candidate release to released."""
    validate_release_version(version)
    resolved_version = resolve_release_selector(workspace_root, version)
    existing = load_release(workspace_root, resolved_version)
    if existing.status == "released":
        if released_at is not None:
            _validate_date(released_at, "--released-at")
            if released_at != existing.released_at:
                raise LaunchError(
                    f"Release {version} is already released with date "
                    f"{existing.released_at!r}; retry metadata conflicts.",
                    code=CODE_CONFLICT,
                    exit_code=2,
                )
        if changelog_file is not None and changelog_file != existing.changelog_file:
            raise LaunchError(
                f"Release {version} is already released with a different "
                "changelog_file; retry metadata conflicts.",
                code=CODE_CONFLICT,
                exit_code=2,
            )
        result = _release_payload(workspace_root, existing)
        result.update({"already_finalized": True, "written": False, "events": []})
        return result
    if existing.status not in _FINALIZABLE_STATUSES:
        raise LaunchError(
            f"Release {version} is already {existing.status!r}"
            " and cannot be finalized.",
            code=CODE_CONFLICT,
            exit_code=2,
        )
    if released_at is not None:
        _validate_date(released_at, "--released-at")
    else:
        released_at = _today()
    updated = replace(
        existing,
        status="released",
        released_at=released_at,
        changelog_file=changelog_file or existing.changelog_file,
        versioning=bump_versioning(existing.versioning),
    )
    save_release(workspace_root, updated, overwrite=True)
    event = append_event(
        workspace_root,
        event=EVENT_RELEASE_FINALIZED,
        release_version=resolved_version,
        record_revisions={f"release:{resolved_version}": updated.versioning.revision},
        data={"released_at": released_at},
    )
    rebuild_indexes(workspace_root)
    result = _release_payload(workspace_root, updated, event.event_id)
    result["invalidated_changelog_sections"] = [updated.version]
    return result


def _git_tag_details(workspace_root: Path, tag: str) -> tuple[str, str]:
    """Return the commit SHA and commit date for an exact Git tag."""
    result = subprocess.run(
        ["git", "-C", str(workspace_root), "tag", "--list", tag],
        check=False,
        capture_output=True,
        text=True,
    )
    tags = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if tag not in tags:
        raise LaunchError(
            f"Git tag not found: {tag}",
            code=CODE_NOT_FOUND,
            exit_code=2,
        )
    sha = resolve_git_ref(workspace_root, tag)
    date_result = subprocess.run(
        ["git", "-C", str(workspace_root), "log", "-1", "--format=%cs", tag],
        check=False,
        capture_output=True,
        text=True,
    )
    tag_date = date_result.stdout.strip() if date_result.returncode == 0 else ""
    if not tag_date:
        raise LaunchError(
            f"Git tag {tag} has no resolvable commit date.",
            code=CODE_VALIDATION_ERROR,
            exit_code=2,
        )
    return sha, tag_date


def restore_release(
    workspace_root: Path,
    *,
    version: str,
    reason: str,
    to_status: str | None = None,
    from_tag: str | None = None,
    git_base_ref: str | None = None,
    previous_version: Any = UNSET,
    clear_previous: bool = False,
    released_at: str | None = None,
    dry_run: bool = False,
) -> dict[str, object]:
    """Restore a canceled release or correct it from a shipped Git tag."""
    if not reason.strip():
        raise LaunchError(
            "--reason is required for release restore.",
            code=CODE_USAGE_ERROR,
            exit_code=2,
        )
    resolved_version = resolve_release_selector(workspace_root, version)
    existing = load_release(workspace_root, resolved_version)
    if existing.status != "canceled":
        raise LaunchError(
            f"Release {version} is {existing.status!r}; only canceled releases "
            "can be restored.",
            code=CODE_CONFLICT,
            exit_code=2,
        )
    mode = "from_tag" if from_tag is not None else "reopen"
    if from_tag is not None and release_identity_key(from_tag) != release_identity_key(
        existing.version
    ):
        raise LaunchError(
            f"Git tag {from_tag!r} does not match release {existing.version!r}.",
            code=CODE_CONFLICT,
            exit_code=2,
        )
    if from_tag is not None:
        tag_sha, tag_date = _git_tag_details(workspace_root, from_tag)
        target_status = "released"
        if to_status is not None and to_status != target_status:
            raise LaunchError(
                "--to must be 'released' when --from-tag is used.",
                code=CODE_USAGE_ERROR,
                exit_code=2,
            )
        effective_released_at = released_at or tag_date
        _validate_date(effective_released_at, "--released-at")
    else:
        target_status = to_status or "candidate"
        if target_status not in _FINALIZABLE_STATUSES:
            raise LaunchError(
                "--to must be planned, draft, or candidate when reopening.",
                code=CODE_USAGE_ERROR,
                exit_code=2,
            )
        if released_at is not None:
            _validate_date(released_at, "--released-at")
        effective_released_at = None
        tag_sha = None
        tag_date = None
    resolved_previous = _resolve_optional_field(
        "previous",
        previous_version,
        existing.previous_version,
        clear=clear_previous,
    )
    if resolved_previous is not None:
        if previous_version is not UNSET:
            resolved_previous = _canonicalize_previous_selector(
                workspace_root, str(resolved_previous)
            )
        else:
            resolved_previous = validate_release_version(str(resolved_previous))
    resolved_git: dict[str, object] = {
        "git_base_ref": existing.git_base_ref,
        "git_base_sha": existing.git_base_sha,
        "git_head_ref": existing.git_head_ref,
        "git_head_sha": existing.git_head_sha,
        "git_range": existing.git_range,
        "git_commit_count": existing.git_commit_count,
    }
    if from_tag is not None:
        base = git_base_ref or existing.git_base_ref
        if base is not None:
            resolved_git = _resolve_git_range(
                workspace_root,
                existing=existing,
                git_base_ref=base,
                git_head_ref=from_tag,
                clear_git_range=False,
            )
        else:
            resolved_git.update(
                {
                    "git_head_ref": from_tag,
                    "git_head_sha": tag_sha,
                    "git_range": None,
                    "git_commit_count": None,
                }
            )
    restored = replace(
        existing,
        status=target_status,
        released_at=effective_released_at,
        previous_version=resolved_previous,
        cancel_reason=None,
        superseded_by=None,
        versioning=bump_versioning(existing.versioning),
        git_base_ref=cast(str | None, resolved_git["git_base_ref"]),
        git_base_sha=cast(str | None, resolved_git["git_base_sha"]),
        git_head_ref=cast(str | None, resolved_git["git_head_ref"]),
        git_head_sha=cast(str | None, resolved_git["git_head_sha"]),
        git_range=cast(str | None, resolved_git["git_range"]),
        git_commit_count=cast(int | None, resolved_git["git_commit_count"]),
    )
    preview: dict[str, object] = {
        "kind": "release_restore_preview" if dry_run else "release_restore",
        "release": restored.to_dict(),
        "mode": mode,
        "reason": reason,
        "tag": from_tag,
        "tag_sha": tag_sha,
        "tag_date": tag_date,
        "written": not dry_run,
    }
    if dry_run:
        preview["events"] = []
        return preview
    save_release(workspace_root, restored, overwrite=True)
    event = append_event(
        workspace_root,
        event=EVENT_RELEASE_RESTORED,
        release_version=resolved_version,
        record_revisions={f"release:{resolved_version}": restored.versioning.revision},
        data={
            "reason": reason,
            "previous_status": existing.status,
            "previous_cancel_reason": existing.cancel_reason,
            "previous_superseded_by": existing.superseded_by,
            "mode": mode,
            "tag": from_tag,
            "tag_sha": tag_sha,
            "released_at": effective_released_at,
        },
    )
    rebuild_indexes(workspace_root)
    payload = _release_payload(workspace_root, restored, event.event_id)
    payload.update(
        {
            "mode": mode,
            "reason": reason,
            "tag": from_tag,
            "tag_sha": tag_sha,
            "written": True,
        }
    )
    return payload


def _resolve_optional_field(
    field_name: str,
    supplied: object,
    existing: object,
    *,
    clear: bool = False,
) -> Any:
    """Resolve a clearable optional field supplied through the update API.

    ``UNSET`` means "not supplied" (keep existing), ``clear=True" means clear
    to ``None`` (or empty for collections), and any other value is the new value.
    Supplying both a new value and ``clear=True`` is a usage error.
    """
    if clear:
        if supplied is not UNSET:
            raise LaunchError(
                f"--{field_name} conflicts with its clear flag; supply one.",
                code=CODE_USAGE_ERROR,
                exit_code=2,
            )
        return None
    if supplied is UNSET:
        return existing
    return supplied


def _validate_generic_status_transition(
    existing: ReleaseRecord,
    requested_status: str | None,
) -> None:
    """Keep generic metadata updates out of lifecycle transitions."""
    if requested_status is None or requested_status == existing.status:
        return
    if existing.status in {"released", "canceled", "yanked"}:
        raise LaunchError(
            f"Cannot change terminal release {existing.version} from "
            f"{existing.status!r} through generic update.",
            code=CODE_CONFLICT,
            exit_code=2,
            remediation=["Use release restore, finalize, or cancel as appropriate."],
        )
    if requested_status in {"released", "canceled", "yanked"}:
        raise LaunchError(
            f"Cannot set release status to {requested_status!r} through generic "
            "update.",
            code=CODE_USAGE_ERROR,
            exit_code=2,
            remediation=["Use release finalize, cancel, or the lifecycle command."],
        )


def update_release(
    workspace_root: Path,
    *,
    version: str,
    title: str | None = None,
    history_state: str | None = None,
    status: str | None = None,
    note: str | None = None,
    previous_version: Any = UNSET,
    changelog_file: Any = UNSET,
    boundary_ref: Any = UNSET,
    source_refs: Any = UNSET,
    source_count: Any = UNSET,
    released_at: Any = UNSET,
    clear_previous: bool = False,
    clear_changelog_file: bool = False,
    clear_boundary_ref: bool = False,
    clear_source_refs: bool = False,
    clear_source_count: bool = False,
    clear_released_at: bool = False,
    git_base_ref: Any = UNSET,
    git_head_ref: Any = UNSET,
    clear_git_range: bool = False,
    force: bool = False,
    reason: str | None = None,
) -> dict[str, object]:
    """Update explicitly supplied release metadata.

    Clearable optional fields use the ``UNSET`` sentinel to distinguish
    "not supplied" from "explicitly clear to None". Each ``--clear-*`` flag
    conflicts with its matching setter option. Clearing ``released_at`` on a
    release whose effective status is ``released`` is rejected unless
    ``force=True``.
    """
    version = resolve_release_selector(workspace_root, version)
    existing = load_release(workspace_root, version)
    if status is not None and status not in RELEASE_STATUSES:
        raise LaunchError(
            f"Unsupported release status: {status!r}",
            code=CODE_VALIDATION_ERROR,
            exit_code=2,
        )
    if history_state is not None and history_state not in {
        "discovered",
        "audited",
        "curated",
    }:
        raise LaunchError(
            f"Unsupported release history_state: {history_state!r}",
            code=CODE_VALIDATION_ERROR,
            exit_code=2,
        )
    _validate_generic_status_transition(existing, status)
    effective_status = status if status is not None else existing.status
    if clear_released_at and effective_status == "released" and not force:
        raise LaunchError(
            "Clearing released_at on a released release requires --force.",
            code=CODE_USAGE_ERROR,
            exit_code=2,
        )
    # Resolve each clearable optional field against the UNSET sentinel.
    resolved_previous = _resolve_optional_field(
        "previous",
        previous_version,
        existing.previous_version,
        clear=clear_previous,
    )
    if resolved_previous is not None:
        if previous_version is not UNSET:
            resolved_previous = _canonicalize_previous_selector(
                workspace_root, str(resolved_previous)
            )
        else:
            resolved_previous = validate_release_version(str(resolved_previous))
    resolved_changelog_file = _resolve_optional_field(
        "changelog-file",
        changelog_file,
        existing.changelog_file,
        clear=clear_changelog_file,
    )
    resolved_boundary_raw = _resolve_optional_field(
        "boundary-ref",
        boundary_ref,
        existing.boundary_ref,
        clear=clear_boundary_ref,
    )
    resolved_source_refs_raw = _resolve_optional_field(
        "source-refs",
        source_refs,
        existing.source_refs,
        clear=clear_source_refs,
    )
    resolved_source_count = _resolve_optional_field(
        "source-count",
        source_count,
        existing.source_count,
        clear=clear_source_count,
    )
    resolved_released_at = _resolve_optional_field(
        "released-at",
        released_at,
        existing.released_at,
        clear=clear_released_at,
    )
    if resolved_released_at is not None:
        _validate_date(str(resolved_released_at), "--released-at")
    if (
        effective_status != "released"
        and resolved_released_at is not None
        and (released_at is not UNSET or status is not None)
    ):
        _validate_released_at_for_status(effective_status, resolved_released_at)
    boundary, refs, count = _validate_source_metadata(
        boundary_ref=resolved_boundary_raw,
        source_refs=(
            resolved_source_refs_raw
            if isinstance(resolved_source_refs_raw, tuple)
            else existing.source_refs
        ),
        source_count=resolved_source_count,
    )
    if clear_source_refs:
        refs = ()
    # Git range resolution: when --git-base/--git-head are supplied, resolve
    # them to full SHAs, store the range metadata, and count commits. Does NOT
    # auto-add source refs (the user/agent curates entries from `git import`).
    resolved_git = _resolve_git_range(
        workspace_root,
        existing=existing,
        git_base_ref=git_base_ref,
        git_head_ref=git_head_ref,
        clear_git_range=clear_git_range,
    )
    values: dict[str, object] = {
        "title": title if title is not None else existing.title,
        "history_state": history_state
        if history_state is not None
        else existing.history_state,
        "status": status if status is not None else existing.status,
        "note": note if note is not None else existing.note,
        "previous_version": resolved_previous,
        "changelog_file": resolved_changelog_file,
        "released_at": resolved_released_at,
        "boundary_ref": boundary,
        "source_refs": refs,
        "source_count": count,
        **resolved_git,
    }
    if all(getattr(existing, key) == value for key, value in values.items()):
        raise LaunchError(
            "Release update did not change any fields.",
            code=CODE_CONFLICT,
            exit_code=2,
        )
    updated = replace(
        existing,
        history_state=history_state
        if history_state is not None
        else existing.history_state,
        title=title if title is not None else existing.title,
        status=status if status is not None else existing.status,
        note=note if note is not None else existing.note,
        previous_version=resolved_previous,
        changelog_file=resolved_changelog_file,
        released_at=resolved_released_at,
        boundary_ref=boundary,
        source_refs=refs,
        source_count=count,
        git_base_ref=cast(str | None, resolved_git["git_base_ref"]),
        git_base_sha=cast(str | None, resolved_git["git_base_sha"]),
        git_head_ref=cast(str | None, resolved_git["git_head_ref"]),
        git_head_sha=cast(str | None, resolved_git["git_head_sha"]),
        git_range=cast(str | None, resolved_git["git_range"]),
        git_commit_count=cast(int | None, resolved_git["git_commit_count"]),
        versioning=bump_versioning(existing.versioning),
    )
    save_release(workspace_root, updated, overwrite=True)
    event = append_event(
        workspace_root,
        event=EVENT_RELEASE_UPDATED,
        release_version=version,
        record_revisions={f"release:{version}": updated.versioning.revision},
        data={
            "fields": sorted(
                key for key, value in values.items() if getattr(existing, key) != value
            ),
            **({"reason": reason} if reason else {}),
        },
    )
    rebuild_indexes(workspace_root)
    result = _release_payload(workspace_root, updated, event.event_id)
    if any(
        key in {"title", "status", "released_at", "previous_version", "changelog_file"}
        and getattr(existing, key) != getattr(updated, key)
        for key in values
    ):
        result["invalidated_changelog_sections"] = [updated.version]
    return result


def set_release_status(
    workspace_root: Path,
    *,
    version: str,
    status: str,
    reason: str,
    dry_run: bool = False,
) -> dict[str, object]:
    """Set a nonterminal status without bypassing terminal workflows."""
    if not reason.strip():
        raise LaunchError(
            "--reason is required for release status transitions.",
            code=CODE_USAGE_ERROR,
            exit_code=2,
        )
    existing = load_release(workspace_root, version)
    if status not in {"planned", "draft", "candidate"}:
        raise LaunchError(
            "Terminal release states require `release finalize` or `release cancel`.",
            code=CODE_USAGE_ERROR,
            exit_code=2,
            remediation=[
                "Use `release finalize VERSION` for released.",
                "Use `release cancel VERSION --reason TEXT` for canceled.",
            ],
        )
    if existing.status in {"released", "canceled", "yanked"}:
        raise LaunchError(
            f"Cannot change terminal release {version} from {existing.status!r}.",
            code=CODE_CONFLICT,
            exit_code=4,
        )
    if existing.status == status:
        raise LaunchError(
            f"Release {version} already has status {status!r}.",
            code=CODE_CONFLICT,
            exit_code=4,
        )
    if dry_run:
        return {
            "kind": "release_status_change",
            "version": version,
            "from": existing.status,
            "to": status,
            "reason": reason,
            "dry_run": True,
        }
    result = update_release(
        workspace_root,
        version=version,
        status=status,
        reason=reason,
    )
    result["kind"] = "release_status_change"
    result["reason"] = reason
    return result


def list_release_records(workspace_root: Path) -> list[dict[str, object]]:
    """Return release dicts sorted deterministically."""
    return [record.to_dict() for record in list_releases(workspace_root)]


def show_release(workspace_root: Path, version: str) -> dict[str, object]:
    """Return a release with its entries for display."""
    resolved_version = resolve_release_selector(workspace_root, version)
    record = load_release(workspace_root, resolved_version)
    entries = [
        entry.to_dict() for entry in load_entries(workspace_root, resolved_version)
    ]
    payload = _release_payload(workspace_root, record)
    payload["entries"] = entries
    payload["entry_count"] = len(entries)
    drift = release_snapshot_drift_report(workspace_root, record)
    if drift is not None:
        payload["snapshot_drift"] = drift
    return payload


def refresh_release(
    workspace_root: Path,
    *,
    version: str,
    git_head: str = GIT_DEFAULT_HEAD,
    git_base: str | None = None,
    decisions_output: Path | None = None,
    allow_remove: bool = False,
) -> dict[str, object]:
    """Refresh a release snapshot and its audit worksheet in one operation."""
    resolved_version = resolve_release_selector(workspace_root, version)
    release = load_release(workspace_root, resolved_version)
    old_head = release.git_head_sha or release.git_head_ref
    update_kwargs: dict[str, object] = {
        "version": resolved_version,
        "git_head_ref": git_head,
    }
    if git_base is not None:
        update_kwargs["git_base_ref"] = git_base
    update_release(workspace_root, **update_kwargs)  # type: ignore[arg-type]
    refreshed = load_release(workspace_root, resolved_version)
    existing_sheet = load_commit_audit_sheet(workspace_root, resolved_version)
    if existing_sheet is None:
        audit_result = create_commit_audit_sheet(
            workspace_root, version=resolved_version
        )
        audit_result = dict(audit_result)
        audit_result.setdefault("preserved_reviewed_rows", 0)
        audit_result.setdefault("removed_rows", 0)
        audit_result.setdefault("new_rows", audit_result.get("row_count", 0))
    else:
        audit_result = refresh_commit_audit_sheet(
            workspace_root,
            version=resolved_version,
            git_base=git_base,
            git_head=git_head,
            allow_remove=allow_remove,
        )
    pending = render_commit_audit_decisions_template(
        workspace_root, version=resolved_version, pending_only=True
    )
    pending_rows = pending.get("rows", [])
    pending_count = len(pending_rows) if isinstance(pending_rows, list) else 0
    if decisions_output is not None:
        output = Path(decisions_output)
        if not output.is_absolute():
            output = workspace_root / output
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(
            yaml.safe_dump(pending, sort_keys=False, default_flow_style=False),
            encoding="utf-8",
        )
    sheet = load_commit_audit_sheet(workspace_root, resolved_version)
    stale_count = sum(1 for row in sheet.rows if row.stale) if sheet else 0
    return {
        "kind": "release_refresh",
        "version": refreshed.version,
        "old_head": old_head,
        "new_head": refreshed.git_head_sha or refreshed.git_head_ref,
        "git_base_ref": refreshed.git_base_ref,
        "git_range": refreshed.git_range,
        "preserved_reviewed_rows": audit_result.get("preserved_reviewed_rows", 0),
        "new_rows": audit_result.get("new_rows", 0),
        "stale_rows": stale_count,
        "pending_rows": pending_count,
        "decisions_output": str(decisions_output) if decisions_output else None,
        "audit": audit_result,
    }


@dataclass(frozen=True)
class ReleasePreparationPlan:
    version: str
    existing_release: ReleaseRecord | None
    candidate_release: ReleaseRecord
    previous_version: str | None
    released_at: str | None
    git_base_ref: str | None
    git_head_ref: str | None
    snapshot: ReleaseSnapshot
    range_summary: dict[str, object]
    audit: CommitAuditPreparation
    scaffold: dict[str, object]
    decisions: dict[str, object]
    output_dir: Path
    refresh: bool


def _with_git_metadata(
    release: ReleaseRecord, values: dict[str, object]
) -> ReleaseRecord:
    return replace(
        release,
        git_base_ref=cast(str | None, values["git_base_ref"]),
        git_base_sha=cast(str | None, values["git_base_sha"]),
        git_head_ref=cast(str | None, values["git_head_ref"]),
        git_head_sha=cast(str | None, values["git_head_sha"]),
        git_range=cast(str | None, values["git_range"]),
        git_commit_count=cast(int | None, values["git_commit_count"]),
    )


def _plan_release_preparation(
    workspace_root: Path,
    *,
    version: str,
    previous_version: str | None,
    released_at: str | None,
    git_base_ref: str | None,
    git_head_ref: str | None,
    output_dir: Path,
    refresh: bool,
) -> ReleasePreparationPlan:
    version = validate_release_version(version)
    if released_at is not None:
        _validate_date(released_at, "--released-at")
    paths = resolve_project_paths(workspace_root)
    output_dir = Path(output_dir)
    if not output_dir.is_absolute():
        output_dir = workspace_root / output_dir
    if output_dir.name == "work" and output_dir.parent.name == "releaseledger":
        output_dir = output_dir / version
    output_dir = output_dir.resolve()
    if (
        output_dir == workspace_root
        or output_dir in workspace_root.parents
        or output_dir == paths.project_root
        or output_dir in paths.project_root.parents
    ):
        raise LaunchError(
            f"Preparation workspace overlaps the project root: {output_dir}.",
            code=CODE_USAGE_ERROR,
            exit_code=2,
        )
    protected_paths = (
        paths.ledger_dir,
        paths.releases_dir,
        paths.events_dir,
        paths.indexes_dir,
        release_markdown_path(paths, version).parent,
    )
    if any(
        output_dir == protected
        or protected in output_dir.parents
        or output_dir in protected.parents
        for protected in protected_paths
    ):
        raise LaunchError(
            f"Preparation workspace overlaps release storage: {output_dir}.",
            code=CODE_USAGE_ERROR,
            exit_code=2,
        )
    if output_dir.exists() and not output_dir.is_dir():
        raise LaunchError(
            f"Preparation workspace is not a directory: {output_dir}.",
            code=CODE_USAGE_ERROR,
            exit_code=2,
        )
    if output_dir.is_dir() and any(output_dir.iterdir()) and not refresh:
        raise LaunchError(
            f"Preparation workspace is not empty: {output_dir}. Pass --refresh to overwrite it.",
            code=CODE_CONFLICT,
            exit_code=2,
            remediation=["Review or remove the workspace, or rerun with --refresh."],
        )

    try:
        existing_release = load_release(workspace_root, version)
    except LaunchError as exc:
        if exc.code != CODE_NOT_FOUND:
            raise
        existing_release = None

    if existing_release is None:
        candidate_previous = previous_version
        if candidate_previous is None:
            candidate_previous, _warnings = _infer_previous_version(
                workspace_root, candidate_version=version
            )
        else:
            candidate_previous = _canonicalize_previous_selector(
                workspace_root, candidate_previous
            )
        candidate_release = ReleaseRecord(
            version=version,
            status="planned",
            previous_version=candidate_previous,
        )
    else:
        candidate_release = existing_release
        if previous_version is not None:
            candidate_release = replace(
                candidate_release,
                previous_version=_canonicalize_previous_selector(
                    workspace_root, previous_version
                ),
            )

    if git_base_ref is not None or git_head_ref is not None:
        git_values = _resolve_git_range(
            workspace_root,
            existing=candidate_release,
            git_base_ref=git_base_ref,
            git_head_ref=git_head_ref,
            clear_git_range=False,
        )
        candidate_release = _with_git_metadata(candidate_release, git_values)

    snapshot = resolve_release_snapshot(workspace_root, candidate_release)
    range_summary = build_git_range_summary(
        workspace_root,
        base_ref=snapshot.base_spec,
        head_ref=snapshot.head_spec,
    )
    existing_audit = load_commit_audit_sheet(workspace_root, version)
    audit_candidates = (
        collect_git_candidates(
            workspace_root,
            base_ref=snapshot.base_spec,
            head_ref=snapshot.head_spec,
            include_merges=GIT_DEFAULT_INCLUDE_MERGES,
        )
        if existing_audit is None or refresh
        else []
    )
    audit = plan_commit_audit_preparation(
        version=version,
        base_ref=snapshot.base_ref,
        head_ref=snapshot.head_ref,
        summary=range_summary,
        candidates=audit_candidates,
        existing=existing_audit,
        refresh=refresh,
    )
    scaffold = generate_git_scaffold_batch(
        workspace_root,
        release_version=version,
        base_ref=snapshot.base_spec,
        head_ref=snapshot.head_spec,
    )
    decisions = render_commit_audit_decisions_template(
        workspace_root,
        version=version,
        sheet=audit.sheet,
    )
    return ReleasePreparationPlan(
        version=version,
        existing_release=existing_release,
        candidate_release=candidate_release,
        previous_version=previous_version,
        released_at=released_at,
        git_base_ref=git_base_ref,
        git_head_ref=git_head_ref,
        snapshot=snapshot,
        range_summary=range_summary,
        audit=audit,
        scaffold=scaffold,
        decisions=decisions,
        output_dir=output_dir,
        refresh=refresh,
    )


@dataclass(frozen=True)
class _PreparationStateSnapshot:
    files: dict[Path, bytes | None]
    release_bundle_existed: bool
    audit_dir_existed: bool


def _capture_preparation_state(
    workspace_root: Path, version: str
) -> _PreparationStateSnapshot:
    paths = resolve_project_paths(workspace_root)
    release_file = release_markdown_path(paths, version)
    audit_file = commit_audit_path(paths, version)
    targets = (
        release_file,
        audit_file,
        paths.events_path,
        paths.releases_index_path,
        paths.entries_index_path,
    )
    return _PreparationStateSnapshot(
        files={path: path.read_bytes() if path.is_file() else None for path in targets},
        release_bundle_existed=release_file.parent.exists(),
        audit_dir_existed=audit_file.parent.exists(),
    )


def _restore_preparation_state(
    snapshot: _PreparationStateSnapshot,
    *,
    workspace_root: Path,
    version: str,
) -> None:
    paths = resolve_project_paths(workspace_root)
    release_file = release_markdown_path(paths, version)
    audit_file = commit_audit_path(paths, version)
    if not snapshot.release_bundle_existed:
        shutil.rmtree(release_file.parent, ignore_errors=True)
    for path, content in snapshot.files.items():
        if content is None:
            if path.is_file():
                path.unlink()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
    if not snapshot.audit_dir_existed and audit_file.parent.is_dir():
        try:
            audit_file.parent.rmdir()
        except OSError:
            pass


def _stage_release_preparation(
    workspace_root: Path, plan: ReleasePreparationPlan, stage_dir: Path
) -> None:
    stage_dir.mkdir(parents=True, exist_ok=True)
    if plan.refresh and plan.output_dir.is_dir():
        shutil.copytree(plan.output_dir, stage_dir, dirs_exist_ok=True)
    audit_yaml = yaml.safe_dump(
        audit_sheet_to_dict(plan.audit.sheet),
        sort_keys=False,
        default_flow_style=False,
        allow_unicode=True,
    )
    decisions_yaml = yaml.safe_dump(
        plan.decisions, sort_keys=False, default_flow_style=False
    )
    scaffold_yaml = yaml.safe_dump(
        plan.scaffold, sort_keys=False, default_flow_style=False
    )
    ledgercore.atomic_write_text(
        stage_dir / "range.json",
        json.dumps(plan.range_summary, indent=2, sort_keys=True) + "\n",
    )
    ledgercore.atomic_write_text(stage_dir / "audit.yaml", audit_yaml)
    ledgercore.atomic_write_text(stage_dir / "audit-decisions.yaml", decisions_yaml)
    ledgercore.atomic_write_text(stage_dir / "entries.yaml", scaffold_yaml)
    project_config = resolve_project_paths(workspace_root).project.config
    export_git_evidence(
        workspace_root,
        release_version=plan.version,
        base_ref=plan.snapshot.base_spec,
        head_ref=plan.snapshot.head_spec,
        include_merges=project_config.git_include_merges,
        output_dir=stage_dir / "evidence",
    )


def _install_preparation_output(stage_dir: Path, output_dir: Path) -> Path | None:
    backup: Path | None = None
    if output_dir.exists():
        backup = Path(
            tempfile.mkdtemp(
                prefix=f".{output_dir.name}.backup-", dir=output_dir.parent
            )
        )
        backup.rmdir()
        os.replace(output_dir, backup)
    try:
        os.replace(stage_dir, output_dir)
    except OSError:
        if backup is not None:
            os.replace(backup, output_dir)
        raise
    return backup


def _restore_preparation_output(output_dir: Path, backup: Path | None) -> None:
    if output_dir.is_dir():
        shutil.rmtree(output_dir)
    elif output_dir.exists():
        output_dir.unlink()
    if backup is not None and backup.exists():
        os.replace(backup, output_dir)


def _apply_release_preparation(
    workspace_root: Path,
    plan: ReleasePreparationPlan,
    stage_dir: Path,
) -> dict[str, object]:
    output_dir = plan.output_dir
    output_dir.parent.mkdir(parents=True, exist_ok=True)
    state_snapshot = _capture_preparation_state(workspace_root, plan.version)
    output_installed = False
    backup: Path | None = None
    try:
        if plan.existing_release is None:
            create_release(
                workspace_root,
                version=plan.version,
                status="planned",
                previous_version=plan.previous_version,
            )
        elif plan.previous_version is not None:
            update_release(
                workspace_root,
                version=plan.version,
                previous_version=plan.previous_version,
            )
        if plan.git_base_ref is not None or plan.git_head_ref is not None:
            update_release(
                workspace_root,
                version=plan.version,
                git_base_ref=(
                    plan.git_base_ref if plan.git_base_ref is not None else UNSET
                ),
                git_head_ref=(
                    plan.git_head_ref if plan.git_head_ref is not None else UNSET
                ),
            )
        if plan.audit.event is not None:
            saved_audit = save_commit_audit_sheet(
                workspace_root,
                plan.audit.sheet,
                overwrite=plan.audit.event != "audit.created",
            )
            append_event(
                workspace_root,
                event=plan.audit.event,
                release_version=plan.version,
                record_revisions={
                    "commit_audit_sheet": saved_audit.versioning.revision
                },
                data=plan.audit.event_data,
            )
        backup = _install_preparation_output(stage_dir, output_dir)
        output_installed = True
        project = resolve_project_paths(workspace_root).project
        changelog_target = str(project.config.changelog_output)
        evidence_dir = output_dir / "evidence"
        decisions_path = output_dir / "audit-decisions.yaml"
        scaffold_path = output_dir / "entries.yaml"
        next_actions: list[dict[str, object]] = [
            {
                "code": "inspect_audit_evidence",
                "command": f"ls {evidence_dir}",
                "mutates": False,
            },
            {
                "code": "audit_apply_dry_run",
                "command": (
                    f"releaseledger audit apply {plan.version} --file {decisions_path} --dry-run"
                ),
                "mutates": False,
            },
            {
                "code": "audit_apply",
                "command": f"releaseledger audit apply {plan.version} --file {decisions_path}",
                "mutates": True,
                "requires_confirmation": True,
            },
            {
                "code": "audit_validate_evidence",
                "command": f"releaseledger audit validate {plan.version} --phase evidence --strict",
                "mutates": False,
            },
            {
                "code": "edit_entries_from_reviewed_behavior",
                "command": f"edit {scaffold_path}",
                "mutates": True,
                "manual_action_required": True,
                "reason": "Write summaries from reviewed behavior, not commit subjects.",
            },
            {
                "code": "entry_apply_dry_run",
                "command": (
                    f"releaseledger entry apply {plan.version} --file {scaffold_path} "
                    "--dry-run --strict --guard-commit-subjects"
                ),
                "mutates": False,
            },
            {
                "code": "entry_apply",
                "command": (
                    f"releaseledger entry apply {plan.version} --file {scaffold_path} "
                    "--strict --guard-commit-subjects --sync-audit"
                ),
                "mutates": True,
                "requires_confirmation": True,
            },
            {
                "code": "audit_validate_complete",
                "command": f"releaseledger audit validate {plan.version} --phase complete --strict",
                "mutates": False,
            },
        ]
        if plan.released_at:
            next_actions.extend(
                [
                    {
                        "code": "release_check_finalize",
                        "command": (
                            f"releaseledger release check {plan.version} --phase finalize "
                            f"--released-at {plan.released_at} --strict --target-file "
                            f"{changelog_target}"
                        ),
                        "mutates": False,
                    },
                    {
                        "code": "release_finalize",
                        "command": (
                            f"releaseledger release finalize {plan.version} "
                            f"--released-at {plan.released_at}"
                        ),
                        "mutates": True,
                        "requires_confirmation": True,
                    },
                    {
                        "code": "changelog_build_released",
                        "command": (
                            f"releaseledger changelog build {plan.version} --strict "
                            f"--output {changelog_target}"
                        ),
                        "mutates": True,
                        "requires_confirmation": True,
                    },
                ]
            )
            if project.config.git_tag_creation == "external":
                next_actions.append(
                    {
                        "code": "await_external_git_tag",
                        "instruction": (
                            "Publish/create the release in the external release system "
                            f"so it creates Git tag v{plan.version.lstrip('v')}. "
                            "Do not create the tag locally."
                        ),
                        "manual_action_required": True,
                        "mutates": True,
                        "requires_confirmation": False,
                        "suggested_tag": f"v{plan.version.lstrip('v')}",
                        "reason": (
                            "git.tag_creation=external assigns Git tag creation to the "
                            "external publication workflow."
                        ),
                    }
                )
            next_actions.append(
                {
                    "code": "release_check_published",
                    "command": (
                        f"releaseledger release check {plan.version} --phase published "
                        f"--strict --target-file {changelog_target}"
                    ),
                    "mutates": False,
                }
            )
        else:
            next_actions.extend(
                [
                    {
                        "code": "release_check_current",
                        "command": (
                            f"releaseledger release check {plan.version} --phase current --strict "
                            f"--target-file {changelog_target}"
                        ),
                        "mutates": False,
                    },
                    {
                        "code": "changelog_build_unreleased_dry_run",
                        "command": (
                            f"releaseledger changelog build {plan.version} --dry-run --strict "
                            f"--unreleased --output {changelog_target}"
                        ),
                        "mutates": False,
                    },
                ]
            )
        result: dict[str, object] = {
            "kind": "release_prepare",
            "version": plan.version,
            "release": load_release(workspace_root, plan.version).to_dict(),
            "publication_policy": {"tag_creation": project.config.git_tag_creation},
            "proposed_released_at": plan.released_at,
            "git_object_format": str(plan.range_summary["git_object_format"]),
            "audit": plan.audit.result,
            "outputs": {
                "range_json": str(output_dir / "range.json"),
                "audit_yaml": str(output_dir / "audit.yaml"),
                "entries_yaml": str(scaffold_path),
                "audit_decisions_yaml": str(decisions_path),
                "evidence_manifest": str(evidence_dir / "manifest.json"),
                "work_dir": str(output_dir),
            },
            "next_actions": next_actions,
        }
    except BaseException as exc:
        if output_installed:
            _restore_preparation_output(output_dir, backup)
        _restore_preparation_state(
            state_snapshot,
            workspace_root=workspace_root,
            version=plan.version,
        )
        if isinstance(exc, (OSError, ledgercore.AtomicWriteError)):
            raise LaunchError(
                f"Failed to commit preparation workspace: {exc}",
                code=CODE_USAGE_ERROR,
                exit_code=2,
            ) from exc
        raise
    else:
        if backup is not None:
            shutil.rmtree(backup, ignore_errors=True)
        return result


def prepare_release(
    workspace_root: Path,
    *,
    version: str,
    previous_version: str | None = None,
    released_at: str | None = None,
    git_base_ref: str | None = None,
    git_head_ref: str | None = None,
    output_dir: Path,
    refresh: bool = False,
) -> dict[str, object]:
    """Preflight Git and artifacts before committing a prepared release."""
    workspace_root = workspace_root.expanduser().resolve()
    plan = _plan_release_preparation(
        workspace_root,
        version=version,
        previous_version=previous_version,
        released_at=released_at,
        git_base_ref=git_base_ref,
        git_head_ref=git_head_ref,
        output_dir=output_dir,
        refresh=refresh,
    )
    try:
        plan.output_dir.parent.mkdir(parents=True, exist_ok=True)
        stage_dir = Path(
            tempfile.mkdtemp(
                prefix=f".{plan.output_dir.name}.stage-", dir=plan.output_dir.parent
            )
        )
    except OSError as exc:
        raise LaunchError(
            f"Failed to stage preparation workspace: {exc}",
            code=CODE_USAGE_ERROR,
            exit_code=2,
        ) from exc
    try:
        try:
            _stage_release_preparation(workspace_root, plan, stage_dir)
        except (OSError, ledgercore.AtomicWriteError) as exc:
            raise LaunchError(
                f"Failed to stage preparation workspace: {exc}",
                code=CODE_USAGE_ERROR,
                exit_code=2,
            ) from exc
        return _apply_release_preparation(workspace_root, plan, stage_dir)
    finally:
        shutil.rmtree(stage_dir, ignore_errors=True)


def _resolve_changelog_target(workspace_root: Path, target_file: Path) -> Path:
    path = Path(target_file)
    return path if path.is_absolute() else (workspace_root / path)


def _rename_changelog_plan(
    workspace_root: Path,
    *,
    existing: ReleaseRecord,
    old_version: str,
    new_version: str,
    target_file: Path | None,
    rename_section: bool,
    replace_existing: bool,
) -> tuple[dict[str, object], Path, str | None]:
    """Inspect and preflight the changelog side of a release rename."""
    paths = resolve_project_paths(workspace_root)
    chosen = target_file or Path(
        existing.changelog_file or paths.config.changelog_output
    )
    target = _resolve_changelog_target(workspace_root, chosen)
    text = target.read_text(encoding="utf-8") if target.is_file() else ""
    old_found = find_release_section(text, old_version) is not None
    new_found = find_release_section(text, new_version) is not None
    staged: str | None = None
    if rename_section:
        # Run the full transformation against the in-memory document before
        # moving the release bundle so destination conflicts fail pre-write.
        staged = rename_release_section(
            text,
            old_version,
            new_version,
            replace_existing=replace_existing,
        )
        action = "rename"
    elif old_found:
        action = "report_stale"
    else:
        action = "none"
    target_display = str(chosen)
    plan: dict[str, object] = {
        "target_file": target_display,
        "old_changelog_section_found": old_found,
        "new_changelog_section_found": new_found,
        "changelog_action": action,
        "rename_requested": rename_section,
        "would_write": False,
    }
    if old_found and not rename_section:
        plan["warning"] = f"old section {old_version} still exists in {target_display}"
        plan["next_action"] = (
            "releaseledger changelog-section rename-section "
            f"{old_version} {new_version} --target-file {target_display}"
        )
    return plan, target, staged


def _rewrite_changelog_section(
    target_file: Path,
    old_version: str,
    new_version: str | None,
    *,
    mode: str,
    replace_existing: bool = False,
    ignore_missing: bool = False,
) -> dict[str, object]:
    """Apply a changelog section rename/remove to ``target_file`` in place.

    ``mode='rename'`` rewrites the heading from ``old_version`` to
    ``new_version``; ``mode='remove'`` drops the section. Returns a
    deterministic result dict with the relative target path and outcome flags.
    """
    target = Path(target_file)
    text = target.read_text(encoding="utf-8") if target.is_file() else ""
    if mode == "rename":
        assert new_version is not None
        updated = rename_release_section(
            text,
            old_version,
            new_version,
            ignore_missing=ignore_missing,
            replace_existing=replace_existing,
        )
        outcome_key = "section_renamed"
    elif mode == "remove":
        updated = remove_release_section(
            text,
            old_version,
            ignore_missing=ignore_missing,
        )
        outcome_key = "section_removed"
    else:  # pragma: no cover - defensive
        raise LaunchError(
            f"Unsupported changelog section mode: {mode!r}",
            code=CODE_USAGE_ERROR,
            exit_code=2,
        )
    ledgercore.ensure_dir(target.parent)
    ledgercore.atomic_write_text(target, updated)
    return {
        "target_file": str(target),
        outcome_key: True,
        "old_version": old_version,
        "new_version": new_version,
    }


def rename_changelog_section(
    workspace_root: Path,
    *,
    old_version: str,
    new_version: str,
    target_file: Path,
    ignore_missing: bool = False,
    replace_existing: bool = False,
    dry_run: bool = False,
) -> dict[str, object]:
    """Rename a changelog section heading without touching release records."""
    target = _resolve_changelog_target(workspace_root, target_file)
    text = target.read_text(encoding="utf-8") if target.is_file() else ""
    updated = rename_release_section(
        text,
        old_version,
        new_version,
        ignore_missing=ignore_missing,
        replace_existing=replace_existing,
    )
    result: dict[str, object] = {
        "kind": "changelog_section_rename",
        "target_file": str(target),
        "old_version": old_version,
        "new_version": new_version,
        "section_renamed": find_release_section(text, old_version) is not None,
    }
    if dry_run:
        result["updated"] = False
        result["dry_run"] = True
        return result
    ledgercore.ensure_dir(target.parent)
    ledgercore.atomic_write_text(target, updated)
    result["updated"] = True
    return result


def remove_changelog_section(
    workspace_root: Path,
    *,
    version: str,
    target_file: Path,
    ignore_missing: bool = False,
    dry_run: bool = False,
) -> dict[str, object]:
    """Remove a changelog section without touching release records."""
    target = _resolve_changelog_target(workspace_root, target_file)
    text = target.read_text(encoding="utf-8") if target.is_file() else ""
    updated = remove_release_section(
        text,
        version,
        ignore_missing=ignore_missing,
    )
    result: dict[str, object] = {
        "kind": "changelog_section_remove",
        "target_file": str(target),
        "version": version,
        "section_removed": find_release_section(text, version) is not None,
    }
    if dry_run:
        result["updated"] = False
        result["dry_run"] = True
        return result
    ledgercore.ensure_dir(target.parent)
    ledgercore.atomic_write_text(target, updated)
    result["updated"] = True
    return result


def cancel_release(
    workspace_root: Path,
    *,
    version: str,
    reason: str | None = None,
    superseded_by: str | None = None,
    force_released_unshipped: bool = False,
    rewrite_successors: bool = False,
    successor_previous_version: Any = UNSET,
    target_file: Path | None = None,
    remove_changelog_section: bool = False,
    ignore_missing_section: bool = False,
    dry_run: bool = False,
) -> dict[str, object]:
    """Cancel an unshipped release without leaving invalid successor links."""
    existing = load_release(workspace_root, version)
    if existing.status == "canceled":
        raise LaunchError(
            f"Release {version} is already canceled.",
            code=CODE_CONFLICT,
            exit_code=2,
        )
    if existing.status == "released" and not force_released_unshipped:
        raise LaunchError(
            f"Release {version} is 'released'; canceling a shipped release "
            "requires --force-released-unshipped.",
            code=CODE_USAGE_ERROR,
            exit_code=2,
            remediation=[
                "Use release rename if the version number was wrong but it did ship.",
                (
                    "Pass --force-released-unshipped if it was recorded as released "
                    "but never actually shipped."
                ),
            ],
        )
    if superseded_by is not None:
        validate_release_version(superseded_by)
    successors = [
        record
        for record in list_releases(workspace_root)
        if (
            record.previous_version is not None
            and release_identity_key(record.previous_version)
            == release_identity_key(version)
            and record.version != version
        )
    ]
    if successors and not rewrite_successors:
        raise LaunchError(
            f"{len(successors)} release(s) reference {version} as their "
            "previous_version; pass --rewrite-successors to update them or "
            "correct them first.",
            code=CODE_CONFLICT,
            exit_code=2,
            data={"successors": sorted(record.version for record in successors)},
        )
    if successors:
        successor_target: str | None
        if successor_previous_version is not UNSET:
            successor_target = successor_previous_version
        else:
            successor_target = existing.previous_version
            target_record = next(
                (
                    r
                    for r in list_releases(workspace_root)
                    if (
                        r.version == successor_target
                        or (
                            successor_target is not None
                            and release_identity_key(r.version)
                            == release_identity_key(str(successor_target))
                        )
                    )
                ),
                None,
            )
            if target_record is None or target_record.status == "canceled":
                successor_target = None
        if successor_target is not None and release_identity_key(
            str(successor_target)
        ) == release_identity_key(version):
            raise LaunchError(
                "Successor previous_version cannot point to the canceled release.",
                code=CODE_CONFLICT,
                exit_code=2,
            )
        if successor_target is not None:
            successor_target = _canonicalize_previous_selector(
                workspace_root, str(successor_target)
            )
            target_record = load_release(workspace_root, successor_target)
            if target_record.status == "canceled":
                raise LaunchError(
                    f"Successor previous release {successor_target} is canceled.",
                    code=CODE_CONFLICT,
                    exit_code=2,
                )
        if successor_target is None and rewrite_successors:
            raise LaunchError(
                "Successor rewrite requires --successor-previous when the "
                "canceled release has no valid predecessor.",
                code=CODE_CONFLICT,
                exit_code=2,
            )
    else:
        successor_target = None
    changelog_result: dict[str, object] | None = None
    changelog_target: Path | None = None
    changelog_updated: str | None = None
    changelog_before: str | None = None
    if remove_changelog_section:
        if target_file is None:
            raise LaunchError(
                "--remove-changelog-section requires --target-file.",
                code=CODE_USAGE_ERROR,
                exit_code=2,
            )
        changelog_target = _resolve_changelog_target(workspace_root, target_file)
        changelog_before = (
            changelog_target.read_text(encoding="utf-8")
            if changelog_target.is_file()
            else ""
        )
        changelog_updated = remove_release_section(
            changelog_before, version, ignore_missing=ignore_missing_section
        )
        changelog_result = {
            "target_file": str(changelog_target),
            "section_removed": find_release_section(changelog_before, version)
            is not None,
            "updated": not dry_run,
        }
    canceled = replace(
        existing,
        status="canceled",
        cancel_reason=reason,
        superseded_by=superseded_by,
        versioning=bump_versioning(existing.versioning),
    )
    successor_changes = [
        {"version": successor.version, "from": version, "to": successor_target}
        for successor in successors
    ]
    if dry_run:
        return {
            "kind": "release_cancel",
            "release": canceled.to_dict(),
            "successor_changes": successor_changes,
            "rewrote_successors": bool(successors),
            "changelog": changelog_result,
            "dry_run": True,
            "written": False,
        }
    record_revisions = {f"release:{version}": canceled.versioning.revision}
    save_release(workspace_root, canceled, overwrite=True)
    for successor in successors:
        updated_successor = replace(
            successor,
            previous_version=successor_target,
            versioning=bump_versioning(successor.versioning),
        )
        save_release(workspace_root, updated_successor, overwrite=True)
        record_revisions[f"release:{successor.version}"] = (
            updated_successor.versioning.revision
        )
    if changelog_target is not None and changelog_updated is not None:
        ledgercore.ensure_dir(changelog_target.parent)
        ledgercore.atomic_write_text(changelog_target, changelog_updated)
    event = append_event(
        workspace_root,
        event=EVENT_RELEASE_CANCELED,
        release_version=version,
        record_revisions=record_revisions,
        data={
            "reason": reason,
            "previous_status": existing.status,
            "superseded_by": superseded_by,
            "force_released_unshipped": bool(force_released_unshipped),
            "rewrote_successors": bool(successors),
            "successor_versions": [successor.version for successor in successors],
            "successor_previous_version": successor_target,
            "changelog_section_removed": bool(
                changelog_result and changelog_result.get("section_removed")
            ),
        },
    )
    rebuild_indexes(workspace_root)
    payload = _release_payload(workspace_root, canceled, event.event_id)
    payload["successor_changes"] = successor_changes
    payload["rewrote_successors"] = bool(successors)
    payload["changelog"] = changelog_result
    return payload


def rename_release(  # noqa: C901 - coordinates bundle, entry, and successor rewrites
    workspace_root: Path,
    *,
    old_version: str,
    new_version: str,
    previous_version: Any = UNSET,
    title: str | None = None,
    released_at: Any = UNSET,
    force_released_unshipped: bool = False,
    rewrite_successors: bool = False,
    target_file: Path | None = None,
    rename_changelog_section: bool = False,
    replace_existing_section: bool = False,
    replace_canceled_target: bool = False,
    reason: str | None = None,
    dry_run: bool = False,
) -> dict[str, object]:
    """Rename a release from ``old_version`` to ``new_version``.

    Moves the release bundle, rewrites the release and entry front matter to
    the new version, optionally rewrites successor ``previous_version``
    references, and appends a ``release.renamed`` event. Refuses a ``released``
    source unless ``force_released_unshipped`` is set (the version number was
    wrong but the release never actually shipped under that tag).
    """
    validate_release_version(old_version)
    validate_release_version(new_version)
    if old_version == new_version:
        raise LaunchError(
            "Rename source and target versions must differ.",
            code=CODE_USAGE_ERROR,
            exit_code=2,
        )
    existing = load_release(workspace_root, old_version)
    if existing.status == "released" and not force_released_unshipped:
        raise LaunchError(
            f"Release {old_version} is 'released'; renaming a shipped release"
            " requires --force-released-unshipped.",
            code=CODE_USAGE_ERROR,
            exit_code=2,
            remediation=[
                "Use release cancel to keep a tombstone if it never shipped.",
                "Pass --force-released-unshipped if the version number was wrong.",
            ],
        )
    paths = resolve_project_paths(workspace_root)
    target_path = release_markdown_path(paths, new_version)
    target_record: ReleaseRecord | None = None
    if target_path.is_file():
        if not replace_canceled_target:
            raise LaunchError(
                f"Release version already exists: {new_version}",
                code=CODE_CONFLICT,
                exit_code=2,
                remediation=[f"Run `releaseledger release show {new_version}`."],
            )
        if not reason or not reason.strip():
            raise LaunchError(
                "--reason is required when replacing a canceled target.",
                code=CODE_USAGE_ERROR,
                exit_code=2,
            )
        target_record = load_release(workspace_root, new_version)
        if target_record.status != "canceled":
            raise LaunchError(
                f"Replacement target {new_version} must be canceled; got "
                f"{target_record.status!r}.",
                code=CODE_CONFLICT,
                exit_code=2,
            )
    elif replace_canceled_target:
        raise LaunchError(
            "--replace-canceled-target requires an existing canceled target.",
            code=CODE_NOT_FOUND,
            exit_code=2,
        )
    if replace_canceled_target:
        active_aliases = [
            record.version
            for record in list_releases(workspace_root)
            if record.version not in {old_version, new_version}
            and release_identity_key(record.version)
            == release_identity_key(new_version)
            and record.status != "canceled"
        ]
        if active_aliases:
            raise LaunchError(
                f"Active release aliases would remain ambiguous: "
                f"{', '.join(sorted(active_aliases))}.",
                code=CODE_CONFLICT,
                exit_code=2,
            )
    if released_at is not UNSET and released_at is not None:
        _validate_date(str(released_at), "--released-at")
    resolved_released_at = (
        released_at if released_at is not UNSET else existing.released_at
    )
    resolved_previous = (
        previous_version if previous_version is not UNSET else existing.previous_version
    )
    if resolved_previous is not None:
        if previous_version is not UNSET:
            resolved_previous = _canonicalize_previous_selector(
                workspace_root, str(resolved_previous)
            )
        else:
            resolved_previous = validate_release_version(str(resolved_previous))
    resolved_title: str | None
    if title is not None:
        resolved_title = title
    elif existing.title == f"Release {old_version}":
        resolved_title = f"Release {new_version}"
    else:
        resolved_title = existing.title
    # Successor check: any release pointing at the old version as a predecessor.
    successors = [
        r
        for r in list_releases(workspace_root)
        if (
            r.previous_version is not None
            and release_identity_key(r.previous_version)
            == release_identity_key(old_version)
            and r.version != old_version
        )
    ]
    if successors and not rewrite_successors:
        raise LaunchError(
            f"{len(successors)} release(s) reference {old_version} as their"
            " previous_version; pass --rewrite-successors to update them or"
            " correct them first.",
            code=CODE_CONFLICT,
            exit_code=2,
            data={"successors": sorted(r.version for r in successors)},
        )
    changelog_plan, changelog_target, staged_changelog = _rename_changelog_plan(
        workspace_root,
        existing=existing,
        old_version=old_version,
        new_version=new_version,
        target_file=target_file,
        rename_section=rename_changelog_section,
        replace_existing=replace_existing_section,
    )
    source_audit = load_commit_audit_sheet(workspace_root, old_version)
    rename_plan: dict[str, object] = {
        "old_version": old_version,
        "new_version": new_version,
        "bundle_move": True,
        "replace_canceled_target": replace_canceled_target,
        "reason": reason,
        "entries_to_rewrite": len(load_entries(workspace_root, old_version)),
        "source_entry_count": len(load_entries(workspace_root, old_version)),
        "displaced_target_entry_count": (
            len(load_entries(workspace_root, new_version)) if target_record else 0
        ),
        "successors_to_rewrite": len(successors) if rewrite_successors else 0,
        "audit_to_move": source_audit is not None,
        "source_audit_present": source_audit is not None,
        "target_audit_present": (
            load_commit_audit_sheet(workspace_root, new_version) is not None
            if target_record
            else False
        ),
        **changelog_plan,
        "would_write": not dry_run,
    }
    new_record = replace(
        existing,
        version=new_version,
        title=resolved_title,
        released_at=resolved_released_at,
        previous_version=resolved_previous,
        versioning=bump_versioning(existing.versioning),
    )
    rename_plan["release_before"] = existing.to_dict()
    rename_plan["release_after"] = new_record.to_dict()
    rename_plan["field_changes"] = {
        field: [getattr(existing, field), getattr(new_record, field)]
        for field in ("version", "title", "previous_version")
    }
    rename_plan["audit_rewritten"] = source_audit is not None
    if dry_run:
        rename_plan["release"] = existing.to_dict()
        return {"kind": "release_rename_preview", **rename_plan}
    if replace_canceled_target:
        replace_canceled_release_bundle(workspace_root, old_version, new_record)
    else:
        rename_release_bundle(workspace_root, old_version, new_record)
    rewritten_audit: CommitAuditSheetRecord | None = None
    if source_audit is not None:
        rewritten_audit = replace(
            source_audit,
            release_version=new_version,
            versioning=bump_versioning(source_audit.versioning),
        )
        save_commit_audit_sheet(workspace_root, rewritten_audit, overwrite=True)
    rewrote_successors = False
    record_revisions = {
        f"release:{new_version}": new_record.versioning.revision,
    }
    if rewritten_audit is not None:
        record_revisions[f"audit:{new_version}"] = rewritten_audit.versioning.revision
    for entry in load_entries(workspace_root, new_version):
        record_revisions[f"entry:{new_version}/{entry.entry_id}"] = (
            entry.versioning.revision
        )
    if successors:
        for successor in successors:
            updated_successor = replace(
                successor,
                previous_version=new_version,
                versioning=bump_versioning(successor.versioning),
            )
            save_release(workspace_root, updated_successor, overwrite=True)
            record_revisions[f"release:{successor.version}"] = (
                updated_successor.versioning.revision
            )
        rewrote_successors = True
    event = append_event(
        workspace_root,
        event=EVENT_RELEASE_RENAMED,
        release_version=new_version,
        record_revisions=record_revisions,
        data={
            "old_release_version": old_version,
            "rewrote_successors": bool(rewrote_successors),
            "replace_canceled_target": replace_canceled_target,
            "reason": reason,
            "audit_rewritten": rewritten_audit is not None,
        },
    )
    rebuild_indexes(workspace_root)
    payload = _release_payload(workspace_root, new_record, event.event_id)
    payload["invalidated_changelog_sections"] = [old_version, new_version]
    if rename_changelog_section:
        assert staged_changelog is not None
        ledgercore.ensure_dir(changelog_target.parent)
        ledgercore.atomic_write_text(changelog_target, staged_changelog)
        payload["changelog"] = {
            **changelog_plan,
            "updated": True,
            "section_renamed": True,
        }
    else:
        payload["changelog"] = {**changelog_plan, "updated": False}
    payload["rename_plan"] = rename_plan
    rename_plan["audit_rewritten"] = rewritten_audit is not None
    payload["audit_rewritten"] = rewritten_audit is not None
    if (
        released_at is not UNSET
        and released_at is not None
        and existing.status != "released"
    ):
        payload["status_warning"] = (
            f"released_at set to {resolved_released_at}; status retained as "
            f"{existing.status}"
        )
    return payload


def group_releases_by_identity(
    records: list[ReleaseRecord],
) -> dict[str, list[ReleaseRecord]]:
    """Group stored release records by their external release identity."""
    groups: dict[str, list[ReleaseRecord]] = {}
    for record in records:
        groups.setdefault(release_identity_key(record.version), []).append(record)
    return groups


def _load_git_tags(
    workspace_root: Path,
) -> tuple[dict[str, list[str]], dict[str, str], subprocess.CompletedProcess[str]]:
    """Load semver Git tags keyed by semantic release identity."""
    git_result = subprocess.run(
        ["git", "-C", str(workspace_root), "tag", "--list"],
        check=False,
        capture_output=True,
        text=True,
    )
    raw_tags = [line.strip() for line in git_result.stdout.splitlines() if line.strip()]
    tags_by_identity: dict[str, list[str]] = {}
    valid_tags: set[str] = set()
    for tag in raw_tags:
        tag_version = tag.removeprefix("v")
        if parse_release_version_tuple(tag_version) is None:
            continue
        identity = release_identity_key(tag)
        tags_by_identity.setdefault(identity, []).append(tag)
        valid_tags.add(tag)
    tag_dates: dict[str, str] = {}
    for tag in raw_tags:
        if tag not in valid_tags:
            continue
        tag_result = subprocess.run(
            ["git", "-C", str(workspace_root), "log", "-1", "--format=%cs", tag],
            check=False,
            capture_output=True,
            text=True,
        )
        if tag_result.returncode == 0 and tag_result.stdout.strip():
            tag_dates[tag] = tag_result.stdout.strip()
    return tags_by_identity, tag_dates, git_result


def _parse_changelog_headings(target: Path) -> dict[str, list[str]]:
    """Extract changelog version headings keyed by release identity."""
    changelog_text = target.read_text(encoding="utf-8") if target.is_file() else ""
    _CANONICAL_RE = re.compile(r"^##\s+\[(?P<version>[^\]]+)\]")
    _BARE_RE = re.compile(r"^##\s+(?P<version>v?\d+\.\d+[^\s]*)")
    _LEGACY_VERSION_RE = re.compile(
        r"^##\s+Version\s+(?P<version>v?\d+\.\d+[^\s(]*)",
        re.IGNORECASE,
    )
    headings: dict[str, list[str]] = {}
    for line in changelog_text.splitlines():
        line_stripped = line.strip()
        version: str | None = None
        match = _CANONICAL_RE.match(line_stripped)
        if match:
            version = match.group("version").strip()
        else:
            match = _LEGACY_VERSION_RE.match(line_stripped)
            if match:
                version = match.group("version").strip()
            else:
                match = _BARE_RE.match(line_stripped)
                if match:
                    candidate = match.group("version").strip()
                    if candidate and (
                        candidate[0].isdigit() or candidate[0].lower() == "v"
                    ):
                        candidate_identity = release_identity_key(candidate)
                        if parse_release_version_tuple(candidate_identity) is not None:
                            version = candidate
        if version is None:
            continue
        identity = release_identity_key(version)
        if identity.lower() == "unreleased":
            continue
        headings.setdefault(identity, []).append(line_stripped)
    return headings


def _check_release_record_problems(
    records: list[ReleaseRecord],
    records_by_identity: dict[str, list[ReleaseRecord]],
    tags_by_identity: dict[str, list[str]],
    headings: dict[str, list[str]],
    target: Path,
    tag_dates: dict[str, str],
    git_result: subprocess.CompletedProcess[str],
) -> list[dict[str, object]]:
    """Check release records while assigning shared evidence to one owner."""
    problems: list[dict[str, object]] = []
    for record in records:
        identity = release_identity_key(record.version)
        group = records_by_identity[identity]
        active = [candidate for candidate in group if candidate.status != "canceled"]
        owner = active[0] if len(active) == 1 else None
        tags = tags_by_identity.get(identity, [])
        has_heading = bool(headings.get(identity))
        if record.status == "canceled":
            if owner is None and has_heading:
                problems.append(
                    {
                        "kind": "canceled_with_changelog",
                        "version": record.version,
                    }
                )
            if any(
                r.previous_version is not None
                and release_identity_key(r.previous_version)
                == release_identity_key(record.version)
                for r in records
            ):
                problems.append(
                    {
                        "kind": "canceled_with_successor_reference",
                        "version": record.version,
                    }
                )
            continue
        if owner is not record:
            continue
        if record.status in {"planned", "draft", "candidate"} and tags:
            tag_date = next(
                (tag_dates.get(tag) for tag in tags if tag_dates.get(tag)),
                None,
            )
            problems.append(
                {
                    "kind": "planned_with_tag",
                    "version": record.version,
                    "status": record.status,
                    "tags": tags,
                    "tag_date": tag_date,
                }
            )
        if record.status == "released":
            if not tags and git_result.returncode == 0:
                problems.append(
                    {"kind": "release_without_tag", "version": record.version}
                )
            if record.released_at is None:
                problems.append(
                    {"kind": "released_without_date", "version": record.version}
                )
            if target.is_file() and not has_heading:
                problems.append(
                    {
                        "kind": "released_without_changelog",
                        "version": record.version,
                    }
                )
        if has_heading and record.released_at:
            heading = headings[identity][0]
            heading_date = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", heading)
            if heading_date is None:
                problems.append(
                    {
                        "kind": (
                            "release_changelog_unreleased"
                            if "unreleased" in heading.lower()
                            else "release_changelog_missing_date"
                        ),
                        "version": record.version,
                        "release_date": record.released_at,
                        "heading": heading,
                    }
                )
            else:
                if heading_date.group(1) != record.released_at:
                    problems.append(
                        {
                            "kind": "release_changelog_date_mismatch",
                            "version": record.version,
                            "release_date": record.released_at,
                            "changelog_date": heading_date.group(1),
                        }
                    )
    return problems


def reconcile_releases(
    workspace_root: Path,
    *,
    changelog_file: Path | None = None,
) -> dict[str, object]:
    """Compare release records, Git tags, and changelog headings read-only."""
    records = list_releases(workspace_root)
    by_version = {record.version: record for record in records}
    records_by_identity = group_releases_by_identity(records)
    tags_by_identity, tag_dates, git_result = _load_git_tags(workspace_root)
    paths = resolve_project_paths(workspace_root)
    target = (
        Path(changelog_file)
        if changelog_file is not None
        else workspace_root / paths.config.changelog_output
    )
    if not target.is_absolute():
        target = workspace_root / target
    headings = _parse_changelog_headings(target)

    problems: list[dict[str, object]] = []
    for identity, tags in sorted(tags_by_identity.items()):
        group = records_by_identity.get(identity, [])
        active = [record for record in group if record.status != "canceled"]
        if len(tags) > 1:
            problems.append(
                {
                    "kind": "ambiguous_tag_version",
                    "version": identity,
                    "tags": tags,
                }
            )
        if not group:
            problems.append(
                {"kind": "tag_without_release", "version": identity, "tags": tags}
            )
        elif not active:
            problems.append(
                {
                    "kind": "canceled_with_tag",
                    "version": identity,
                    "tags": tags,
                    "records": sorted(record.version for record in group),
                }
            )
        elif len(active) > 1:
            problems.append(
                {
                    "kind": "ambiguous_active_release_identity",
                    "version": identity,
                    "records": sorted(record.version for record in active),
                }
            )
    for identity in sorted(headings):
        if identity not in records_by_identity:
            problems.append(
                {
                    "kind": "changelog_without_release",
                    "version": identity,
                    "target_file": str(target),
                }
            )
    for identity, group in sorted(records_by_identity.items()):
        active = [record for record in group if record.status != "canceled"]
        if len(active) > 1 and identity not in tags_by_identity:
            problems.append(
                {
                    "kind": "ambiguous_active_release_identity",
                    "version": identity,
                    "records": sorted(record.version for record in active),
                }
            )
    problems.extend(
        _check_release_record_problems(
            records,
            records_by_identity,
            tags_by_identity,
            headings,
            target,
            tag_dates,
            git_result,
        )
    )
    released = sorted(
        (record for record in records if record.status == "released"),
        key=lambda record: (
            parse_release_version_tuple(record.version) is None,
            parse_release_version_tuple(record.version) or (),
            record.version,
        ),
    )
    for index, record in enumerate(released):
        if index and record.previous_version != released[index - 1].version:
            problems.append(
                {
                    "kind": "noncanonical_previous",
                    "version": record.version,
                    "previous_version": record.previous_version,
                    "expected_previous": released[index - 1].version,
                }
            )
    problems.sort(key=lambda item: (str(item.get("kind")), str(item.get("version"))))
    return {
        "kind": "release_reconcile",
        "ok": not problems,
        "problem_count": len(problems),
        "problems": problems,
        "release_versions": sorted(by_version),
        "tags": {
            identity: sorted(tags)
            for identity, tags in sorted(tags_by_identity.items())
        },
        "tag_dates": dict(sorted(tag_dates.items())),
        "changelog_file": str(target),
        "changelog_versions": sorted(headings),
    }


def import_tags(
    workspace_root: Path,
    *,
    apply: bool = False,
    version: str | None = None,
    since: str | None = None,
    until: str | None = None,
) -> dict[str, object]:
    """Discover Git tags and create only truly missing release identities."""
    tags_by_identity, tag_dates, _git_result = _load_git_tags(workspace_root)
    existing_records = list_releases(workspace_root)
    existing_versions = {record.version for record in existing_records}
    records_by_identity = group_releases_by_identity(existing_records)

    def _sort_key(item: tuple[str, list[str]]) -> tuple:
        version_str = item[0]
        semver = parse_release_version_tuple(version_str)
        return (semver is None, semver or (), version_str)

    if sum(value is not None for value in (version, since, until)) > 1:
        raise LaunchError(
            "Use only one of --version, --since, or --until for tag import.",
            code=CODE_USAGE_ERROR,
            exit_code=2,
        )
    selected_identity = release_identity_key(version) if version else None
    lower_identity = release_identity_key(since) if since else None
    upper_identity = release_identity_key(until) if until else None

    def _within_boundary(identity: str, boundary: str | None, *, lower: bool) -> bool:
        if boundary is None:
            return True
        candidate_semver = parse_release_version_tuple(identity)
        boundary_semver = parse_release_version_tuple(boundary)
        if candidate_semver is not None and boundary_semver is not None:
            return (
                candidate_semver >= boundary_semver
                if lower
                else candidate_semver <= boundary_semver
            )
        return identity >= boundary if lower else identity <= boundary

    def _selected(identity: str) -> bool:
        return (
            (selected_identity is None or identity == selected_identity)
            and _within_boundary(identity, lower_identity, lower=True)
            and _within_boundary(identity, upper_identity, lower=False)
        )

    selected_tags = {
        identity: tags
        for identity, tags in tags_by_identity.items()
        if _selected(identity)
    }
    sorted_tags = sorted(selected_tags.items(), key=_sort_key)
    earliest_identity: str | None = sorted_tags[0][0] if sorted_tags else None

    def owner_for(identity: str) -> str | None:
        group = records_by_identity.get(identity, [])
        active = [record for record in group if record.status != "canceled"]
        if active:
            return active[0].version
        return group[0].version if group else None

    all_identities = sorted(
        set(records_by_identity) | set(tags_by_identity),
        key=lambda identity: (
            parse_release_version_tuple(identity) is None,
            parse_release_version_tuple(identity) or (),
            identity,
        ),
    )
    predecessor_map: dict[str, str | None] = {}
    for index, identity in enumerate(all_identities):
        predecessor_map[identity] = (
            owner_for(all_identities[index - 1]) if index else None
        )

    planned: list[dict[str, object]] = []
    applied_versions: list[str] = []
    skipped_versions: list[str] = []
    needs_restore_versions: list[str] = []
    for identity, tags in sorted_tags:
        tag = tags[0]
        tag_date = tag_dates.get(tag, "")
        group = records_by_identity.get(identity, [])
        active = [record for record in group if record.status != "canceled"]
        is_ambiguous = len(tags) > 1
        active_ambiguous = len(active) > 1
        if not group:
            action = "create"
        elif active_ambiguous:
            action = "ambiguous"
        elif not active:
            action = "needs_restore"
        else:
            action = "skip"
        predecessor = predecessor_map.get(identity)
        predecessor_identity = (
            release_identity_key(predecessor) if predecessor else None
        )
        predecessor_tag = (
            tags_by_identity.get(predecessor_identity, [predecessor])[0]
            if predecessor_identity
            else None
        )
        entry: dict[str, object] = {
            "version": identity,
            "tag": tag,
            "tags": sorted(tags),
            "released_at": tag_date,
            "previous_version": predecessor,
            "git_base_ref": (
                predecessor_tag
                if predecessor and identity != earliest_identity
                else (":root" if identity == earliest_identity else None)
            ),
            "git_head_ref": tag,
            "action": action,
            "ambiguous": is_ambiguous or active_ambiguous,
            "already_exists": bool(group),
            "records": sorted(record.version for record in group),
        }
        planned.append(entry)
        if apply and (action == "ambiguous" or is_ambiguous):
            raise LaunchError(
                f"Ambiguous release identity for {identity}: "
                f"{', '.join(sorted(tags)) or ', '.join(sorted(record.version for record in active))}. "
                "Resolve the ambiguity before importing.",
                code=CODE_CONFLICT,
                exit_code=2,
            )
        if apply and action == "create":
            base_ref = (
                predecessor_tag
                if predecessor and identity != earliest_identity
                else (":root" if identity == earliest_identity else None)
            )
            create_release(
                workspace_root,
                version=identity,
                status="released",
                history_state="discovered",
                released_at=tag_date or _today(),
                previous_version=predecessor,
            )
            try:
                update_release(
                    workspace_root,
                    version=identity,
                    git_base_ref=base_ref,
                    git_head_ref=tag,
                )
            except LaunchError:
                pass
            applied_versions.append(identity)
        elif action == "needs_restore":
            needs_restore_versions.append(identity)
        elif action == "skip":
            skipped_versions.append(identity)
    return {
        "kind": "release_import_tags",
        "applied": apply,
        "discovered_tag_count": len(tags_by_identity),
        "selected_tag_count": len(selected_tags),
        "import_scope": {
            "version": version,
            "since": since,
            "until": until,
        },
        "existing_release_count": len(existing_versions),
        "planned_count": len([e for e in planned if e["action"] == "create"]),
        "applied_count": len(applied_versions),
        "skipped_count": len(skipped_versions),
        "needs_restore_count": len(needs_restore_versions),
        "plans": planned,
        "applied_versions": applied_versions,
        "skipped_versions": skipped_versions,
        "needs_restore_versions": needs_restore_versions,
    }


def check_release_chain(
    workspace_root: Path,
    *,
    allow_canceled_predecessors: bool = False,
) -> dict[str, object]:
    """Inspect release predecessor links and return deterministic health data."""
    releases = list_releases(workspace_root)
    by_version = {record.version: record for record in releases}
    problems: list[dict[str, object]] = []
    for record in releases:
        prev = record.previous_version
        if prev is None:
            continue
        if release_identity_key(prev) == release_identity_key(record.version):
            problems.append(
                {
                    "kind": "self_previous",
                    "version": record.version,
                    "previous_version": prev,
                    "record_status": record.status,
                    "predecessor_status": record.status,
                    "comparison_basis": "release_identity",
                    "detail": "Release points to itself as its previous_version.",
                }
            )
            continue
        predecessor = next(
            (candidate for candidate in releases if candidate.version == prev),
            None,
        )
        if predecessor is None:
            matches = [
                candidate
                for candidate in releases
                if release_identity_key(candidate.version) == release_identity_key(prev)
            ]
            if len(matches) > 1:
                problems.append(
                    {
                        "kind": "ambiguous_previous_identity",
                        "version": record.version,
                        "previous_version": prev,
                        "record_status": record.status,
                        "predecessor_status": None,
                        "comparison_basis": "release_identity",
                        "matches": sorted(candidate.version for candidate in matches),
                        "detail": (
                            f"previous_version {prev!r} matches multiple release identities."
                        ),
                    }
                )
                continue
            if not matches:
                problems.append(
                    {
                        "kind": "missing_previous",
                        "version": record.version,
                        "previous_version": prev,
                        "record_status": record.status,
                        "predecessor_status": None,
                        "comparison_basis": "none",
                        "detail": f"previous_version {prev!r} has no matching release.",
                    }
                )
                continue
            predecessor = matches[0]
        if predecessor.status == "canceled" and not allow_canceled_predecessors:
            problems.append(
                {
                    "kind": "canceled_previous",
                    "version": record.version,
                    "previous_version": prev,
                    "record_status": record.status,
                    "predecessor_status": predecessor.status,
                    "comparison_basis": "status",
                    "detail": "previous_version points at a canceled release.",
                }
            )
        comparison, basis = _compare_release_order(
            predecessor.version,
            predecessor.released_at,
            record.version,
            record.released_at,
        )
        if comparison is None:
            problems.append(
                {
                    "kind": "ambiguous_previous_order",
                    "version": record.version,
                    "previous_version": prev,
                    "record_status": record.status,
                    "predecessor_status": predecessor.status,
                    "comparison_basis": basis,
                    "detail": "Release order cannot be established from dates"
                    " or semantic versions.",
                }
            )
        elif comparison > 0:
            problems.append(
                {
                    "kind": "future_previous",
                    "version": record.version,
                    "previous_version": prev,
                    "record_status": record.status,
                    "predecessor_status": predecessor.status,
                    "comparison_basis": basis,
                    "detail": "previous_version points at a newer release.",
                }
            )
    semver_releases = [
        r for r in releases if parse_release_version_tuple(r.version) is not None
    ]
    if semver_releases:
        root = min(
            semver_releases,
            key=lambda r: (parse_release_version_tuple(r.version), r.version),
        )
        if root.previous_version is not None:
            predecessor = by_version.get(root.previous_version)
            root_matches: list[ReleaseRecord] = []
            if predecessor is None:
                root_matches = [
                    candidate
                    for candidate in releases
                    if release_identity_key(candidate.version)
                    == release_identity_key(root.previous_version)
                ]
                if len(root_matches) == 1:
                    predecessor = root_matches[0]
            if len(root_matches) > 1:
                problems.append(
                    {
                        "kind": "ambiguous_previous_identity",
                        "version": root.version,
                        "previous_version": root.previous_version,
                        "record_status": root.status,
                        "predecessor_status": None,
                        "comparison_basis": "release_identity",
                        "matches": sorted(
                            candidate.version for candidate in root_matches
                        ),
                        "detail": (
                            f"previous_version {root.previous_version!r} matches "
                            "multiple release identities."
                        ),
                    }
                )
            else:
                problems.append(
                    {
                        "kind": (
                            "root_has_previous"
                            if predecessor is not None
                            else "truncated_history_previous"
                        ),
                        "version": root.version,
                        "previous_version": root.previous_version,
                        "record_status": root.status,
                        "predecessor_status": predecessor.status
                        if predecessor
                        else None,
                        "comparison_basis": "semantic_version",
                        "detail": (
                            "Earliest semantic release should have no predecessor."
                            if predecessor is not None
                            else "Oldest recorded release references history outside the ledger."
                        ),
                    }
                )
    problems.sort(key=lambda item: (str(item["kind"]), str(item["version"])))
    return {
        "kind": "release_chain_check",
        "ok": not problems,
        "problem_count": len(problems),
        "problems": problems,
    }


def repair_release_chain(
    workspace_root: Path,
    *,
    apply_changes: bool = False,
    allow_canceled_predecessors: bool = False,
) -> dict[str, object]:
    """Recompute predecessor links from release order and report/apply fixes.

    Builds the canonical chain by sorting non-canceled releases by
    (released_at, semantic version) and assigning each release's
    ``previous_version`` to the release immediately before it (the first gets
    ``None``). Canceled releases are left untouched. With ``apply_changes``
    False this is a dry run that reports the planned changes; with True it
    writes them, appends a ``release.chain_repaired`` event, and rebuilds
    indexes.
    """
    releases = list_releases(workspace_root)
    released = [r for r in releases if r.status == "released"]
    active = [r for r in releases if r.status not in {"released", "canceled"}]
    released.sort(
        key=lambda r: (
            r.released_at is None,
            r.released_at or "",
            parse_release_version_tuple(r.version) is None,
            parse_release_version_tuple(r.version) or (),
            r.version,
        )
    )
    active.sort(
        key=lambda r: (
            parse_release_version_tuple(r.version) is None,
            parse_release_version_tuple(r.version) or (),
            r.version,
        )
    )
    chain = [*released, *active]
    changes: list[dict[str, object]] = []
    for index, record in enumerate(chain):
        expected = chain[index - 1].version if index > 0 else None
        if record.previous_version != expected:
            changes.append(
                {
                    "version": record.version,
                    "from": record.previous_version,
                    "to": expected,
                }
            )
    payload: dict[str, object] = {
        "kind": "release_chain_repair",
        "applied": bool(apply_changes),
        "change_count": len(changes),
        "changes": changes,
        "ok": not changes,
    }
    if not apply_changes or not changes:
        return payload
    by_version = {record.version: record for record in chain}
    record_revisions: dict[str, int] = {}
    for change in changes:
        record = by_version[str(change["version"])]
        updated = replace(
            record,
            previous_version=change["to"],  # type: ignore[arg-type]
            versioning=bump_versioning(record.versioning),
        )
        save_release(workspace_root, updated, overwrite=True)
        record_revisions[f"release:{record.version}"] = updated.versioning.revision
    event = append_event(
        workspace_root,
        event=EVENT_RELEASE_CHAIN_REPAIRED,
        record_revisions=record_revisions,
        data={
            "changed_releases": [str(change["version"]) for change in changes],
        },
    )
    rebuild_indexes(workspace_root)
    payload["events"] = [event.event_id]
    return payload
