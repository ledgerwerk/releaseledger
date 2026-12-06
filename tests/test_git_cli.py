"""Tests for the `releaseledger git` CLI commands (Phase 2/3, design §7)."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any, cast

import pytest
import yaml
from typer.testing import CliRunner

from releaseledger.cli import app
from releaseledger.storage.config import update_project_config

runner = CliRunner()


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


def _git(repo: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Tester",
        "GIT_AUTHOR_EMAIL": "tester@example.com",
        "GIT_COMMITTER_NAME": "Tester",
        "GIT_COMMITTER_EMAIL": "tester@example.com",
        "GIT_CONFIG_NOSYSTEM": "1",
        "HOME": str(repo),
    }
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        text=True,
        capture_output=True,
        env=env,
    )
    return result.stdout


def _commit(repo: Path, message: str, content_name: str | None = None) -> str:
    if content_name is None:
        content_name = f"file-{abs(hash(message)) % 100000}.txt"
    (repo / content_name).write_text(f"content of {content_name}\n")
    _git(repo, "add", content_name)
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD").strip()


def _init_repo(tmp_path: Path, *, object_format: str = "sha1") -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    env = {
        **os.environ,
        "GIT_CONFIG_NOSYSTEM": "1",
        "HOME": str(repo),
    }
    args = ["git", "init", "-q", "-b", "main"]
    if object_format != "sha1":
        args.append(f"--object-format={object_format}")
    args.append(str(repo))
    try:
        subprocess.run(args, check=True, text=True, capture_output=True, env=env)
    except subprocess.CalledProcessError as exc:
        if object_format == "sha256":
            pytest.skip(
                f"installed Git cannot create SHA-256 repositories: {exc.stderr}"
            )
        raise
    return repo


def _run(repo: Path, *cmd: str) -> str:
    """Run a CLI command with --cwd set to repo."""
    result = runner.invoke(app, ["--cwd", str(repo), *cmd])
    return result.output


def _jrun(repo: Path, *cmd: str) -> dict[str, Any]:
    """Run a CLI command with --json and --cwd, return parsed result."""
    result = runner.invoke(app, ["--cwd", str(repo), "--json", *cmd])
    assert result.exit_code == 0, f"exit={result.exit_code}: {result.output}"
    return cast(dict[str, Any], json.loads(result.output))


def _setup_release(
    tmp_path: Path, *, object_format: str = "sha1"
) -> tuple[Path, str, str]:
    """Create a repo with v0.1.0 + two commits and releaseledger state."""
    repo = _init_repo(tmp_path, object_format=object_format)
    _commit(repo, "root", "README.md")
    _git(repo, "tag", "v0.1.0")
    sha_a = _commit(repo, "feat: add a", "a.txt")
    sha_b = _commit(repo, "fix: handle b", "b.txt")
    result = runner.invoke(app, ["--cwd", str(repo), "init"])
    assert result.exit_code == 0, result.output
    result = runner.invoke(
        app,
        [
            "--cwd",
            str(repo),
            "release",
            "create",
            "0.2.0",
            "--previous",
            "0.1.0",
        ],
    )
    assert result.exit_code == 0, result.output
    result = runner.invoke(
        app,
        [
            "--cwd",
            str(repo),
            "release",
            "update",
            "0.2.0",
            "--git-base",
            "v0.1.0",
            "--git-head",
            "HEAD",
        ],
    )
    assert result.exit_code == 0, result.output
    return repo, sha_a, sha_b


# --------------------------------------------------------------------------
# git range
# --------------------------------------------------------------------------


def test_git_range_shows_candidates(tmp_path: Path) -> None:
    repo, sha_a, sha_b = _setup_release(tmp_path)
    result = runner.invoke(app, ["--cwd", str(repo), "git", "range", "0.2.0"])
    assert result.exit_code == 0, result.output
    assert "GIT RANGE 0.2.0" in result.output
    assert sha_a[:7] in result.output
    assert sha_b[:7] in result.output
    assert "added" in result.output
    assert "fixed" in result.output


@pytest.mark.parametrize("object_format", ["sha1", "sha256"])
def test_git_range_json(tmp_path: Path, object_format: str) -> None:
    repo, sha_a, sha_b = _setup_release(tmp_path, object_format=object_format)
    data = _jrun(repo, "git", "range", "0.2.0")
    assert data["ok"] is True
    assert data["result"]["version"] == "0.2.0"
    assert data["result"]["candidate_count"] == 2
    sha_refs = {c["source_ref"] for c in data["result"]["candidates"]}
    assert f"git:{sha_a}" in sha_refs
    assert f"git:{sha_b}" in sha_refs

    assert data["result"]["git_object_format"] == object_format
    oid_length = {"sha1": 40, "sha256": 64}[object_format]
    assert all(
        len(candidate["sha"]) == oid_length
        for candidate in data["result"]["candidates"]
    )


def test_git_range_uses_stored_head_not_current_head(tmp_path: Path) -> None:
    """Regression: without --head, use the stored release head, not current HEAD."""
    repo = _init_repo(tmp_path)
    _commit(repo, "root", "README.md")
    _git(repo, "tag", "v0.1.0")
    sha_a = _commit(repo, "feat: add a", "a.txt")
    sha_b = _commit(repo, "fix: handle b", "b.txt")
    # Tag the release head at a fixed commit, then move HEAD past it.
    _git(repo, "tag", "v0.2.0")
    extra_sha = _commit(repo, "feat: add c", "c.txt")
    runner.invoke(app, ["--cwd", str(repo), "init"])
    result = runner.invoke(
        app,
        [
            "--cwd",
            str(repo),
            "release",
            "create",
            "0.2.0",
            "--previous",
            "0.1.0",
        ],
    )
    assert result.exit_code == 0, result.output
    result = runner.invoke(
        app,
        [
            "--cwd",
            str(repo),
            "release",
            "update",
            "0.2.0",
            "--git-base",
            "v0.1.0",
            "--git-head",
            "v0.2.0",
        ],
    )
    assert result.exit_code == 0, result.output
    # Without --head: stored range v0.1.0..v0.2.0 -> 2 commits, not the extra one.
    data = _jrun(repo, "git", "range", "0.2.0")
    assert data["result"]["head_ref"] == "v0.2.0"
    assert data["result"]["commit_count"] == 2
    sha_refs = {c["source_ref"] for c in data["result"]["candidates"]}
    assert f"git:{sha_a}" in sha_refs
    assert f"git:{sha_b}" in sha_refs
    assert f"git:{extra_sha}" not in sha_refs
    # Explicit --head HEAD scans to current HEAD and includes the extra commit.
    data_head = _jrun(repo, "git", "range", "0.2.0", "--head", "HEAD")
    assert data_head["result"]["head_ref"] == "HEAD"
    assert data_head["result"]["commit_count"] == 3
    head_refs = {c["source_ref"] for c in data_head["result"]["candidates"]}
    assert f"git:{extra_sha}" in head_refs


def test_git_import_uses_stored_head_not_current_head(tmp_path: Path) -> None:
    """Regression: git import should scaffold from the pinned stored snapshot."""
    repo = _init_repo(tmp_path)
    _commit(repo, "root", "README.md")
    _git(repo, "tag", "v0.1.0")
    sha_a = _commit(repo, "feat: add a", "a.txt")
    sha_b = _commit(repo, "fix: handle b", "b.txt")
    runner.invoke(app, ["--cwd", str(repo), "init"])
    result = runner.invoke(
        app,
        [
            "--cwd",
            str(repo),
            "release",
            "create",
            "0.2.0",
            "--previous",
            "0.1.0",
        ],
    )
    assert result.exit_code == 0, result.output
    result = runner.invoke(
        app,
        [
            "--cwd",
            str(repo),
            "release",
            "update",
            "0.2.0",
            "--git-base",
            "v0.1.0",
            "--git-head",
            "HEAD",
        ],
    )
    assert result.exit_code == 0, result.output
    extra_sha = _commit(repo, "feat: add c", "c.txt")
    out = repo / "entries.yaml"
    payload = _jrun(repo, "git", "import", "0.2.0", "--output", str(out))
    assert payload["result"]["head_ref"] == "HEAD"
    assert payload["result"]["head_sha"] == sha_b
    assert payload["result"]["entry_count"] == 2
    batch = yaml.safe_load(out.read_text(encoding="utf-8"))
    refs = {entry["source_refs"][0] for entry in batch["entries"]}
    assert f"git:{sha_a}" in refs
    assert f"git:{sha_b}" in refs
    assert f"git:{extra_sha}" not in refs

    assert payload["result"]["git_object_format"] == "sha1"
    assert batch["git_object_format"] == "sha1"


def test_git_scaffold_alias_emits_metadata_rich_batch(tmp_path: Path) -> None:
    repo, sha_a, sha_b = _setup_release(tmp_path)
    out = repo / "entries.yaml"
    payload = _jrun(repo, "git", "scaffold", "0.2.0", "--output", str(out))
    assert payload["command"] == "git.scaffold"
    assert payload["result_type"] == "git_scaffold"
    batch = yaml.safe_load(out.read_text(encoding="utf-8"))
    assert payload["result"]["git_object_format"] == batch["git_object_format"]
    assert payload["result"]["entry_count"] == 2
    assert batch["schema"] == "releaseledger.entry-batch.v1"
    assert batch["operation"] == "create"
    assert batch["object_type"] == "release_entry_batch"
    assert batch["release_version"] == "0.2.0"
    oid_length = {"sha1": 40, "sha256": 64}[batch["git_object_format"]]
    assert len(batch["git_base_sha"]) == oid_length
    assert len(batch["git_head_sha"]) == oid_length
    refs = {entry["source_refs"][0] for entry in batch["entries"]}
    assert refs == {f"git:{sha_a}", f"git:{sha_b}"}


def test_git_scaffold_batch_applies_without_legacy_warning(tmp_path: Path) -> None:
    repo, _sha_a, _sha_b = _setup_release(tmp_path)
    out = repo / "entries.yaml"
    _jrun(repo, "git", "scaffold", "0.2.0", "--output", str(out))
    batch = yaml.safe_load(out.read_text(encoding="utf-8"))
    for entry in batch["entries"]:
        entry["summary"] = "Describe the reviewed user-facing change"
    out.write_text(yaml.safe_dump(batch, sort_keys=False), encoding="utf-8")

    applied = runner.invoke(
        app,
        [
            "--cwd",
            str(repo),
            "--json",
            "entry",
            "apply",
            "0.2.0",
            "--file",
            str(out),
            "--dry-run",
        ],
    )
    assert applied.exit_code == 0, applied.output
    result = json.loads(applied.stdout)
    assert not any(w.get("code") == "legacy_input" for w in result["warnings"])


# --------------------------------------------------------------------------
# git range --evidence
# --------------------------------------------------------------------------


def test_git_range_evidence_json_includes_full_fields(tmp_path: Path) -> None:
    repo, sha_a, _sha_b = _setup_release(tmp_path)
    data = _jrun(repo, "git", "range", "0.2.0", "--evidence")
    assert data["ok"] is True
    candidates = data["result"]["candidates"]
    assert len(candidates) == 2
    by_ref = {c["source_ref"]: c for c in candidates}
    cand_a = by_ref[f"git:{sha_a}"]
    # Evidence-only fields must be present and populated.
    for field in ("paths", "additions", "deletions", "pr_refs", "issue_refs"):
        assert field in cand_a, f"missing evidence field: {field}"
    assert isinstance(cand_a["paths"], list)
    assert "a.txt" in cand_a["paths"]
    assert cand_a["additions"] is not None and cand_a["additions"] >= 1
    assert cand_a["deletions"] is not None and cand_a["deletions"] >= 0
    assert cand_a["pr_refs"] == []
    assert cand_a["issue_refs"] == []
    # diff_excerpt is optional in the dataclass but populated for real diffs.
    assert cand_a["diff_excerpt"] is None or isinstance(cand_a["diff_excerpt"], str)


def test_git_range_evidence_human_output_marks_evidence(tmp_path: Path) -> None:
    repo, _sha_a, _sha_b = _setup_release(tmp_path)
    result = runner.invoke(
        app,
        ["--cwd", str(repo), "git", "range", "0.2.0", "--evidence"],
    )
    assert result.exit_code == 0, result.output
    assert "evidence:" in result.output
    assert "paths:" in result.output


def test_git_range_without_evidence_omits_fields(tmp_path: Path) -> None:
    repo, _sha_a, _sha_b = _setup_release(tmp_path)
    data = _jrun(repo, "git", "range", "0.2.0")
    candidates = data["result"]["candidates"]
    cand = candidates[0]
    # Default view keeps the compact fields only.
    assert set(cand.keys()) == {
        "sha",
        "short_sha",
        "source_ref",
        "inferred_kind",
        "subject",
    }


@pytest.mark.parametrize("object_format", ["sha1", "sha256"])
def test_git_evidence_exports_manifest_and_full_oid_patches(
    tmp_path: Path, object_format: str
) -> None:
    repo, sha_a, sha_b = _setup_release(tmp_path, object_format=object_format)
    out_dir = tmp_path / "evidence"
    payload = _jrun(repo, "git", "evidence", "0.2.0", "--output-dir", str(out_dir))
    assert payload["result"]["candidate_count"] == 2
    assert payload["result"]["git_object_format"] == object_format
    manifest = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["object_type"] == "git_evidence_manifest"
    assert manifest["git_object_format"] == object_format
    patch_files = {candidate["patch_file"] for candidate in manifest["candidates"]}
    assert patch_files == {f"{sha_a}.patch", f"{sha_b}.patch"}
    for patch_file in patch_files:
        assert (out_dir / patch_file).is_file()


def _new_preparation_project(tmp_path: Path) -> Path:
    repo = _init_repo(tmp_path)
    _commit(repo, "root", "README.md")
    initialized = runner.invoke(app, ["--cwd", str(repo), "init"])
    assert initialized.exit_code == 0, initialized.output
    return repo


def _assert_unprepared(
    repo: Path,
    version: str,
    output_dir: Path,
    events_before: list,
) -> None:
    from releaseledger.services.events import load_events
    from releaseledger.storage.paths import resolve_project_paths
    from releaseledger.storage.store import (
        commit_audit_path,
        load_commit_audit_sheet,
        release_markdown_path,
    )

    paths = resolve_project_paths(repo)
    assert not release_markdown_path(paths, version).exists()
    assert not commit_audit_path(paths, version).exists()
    assert load_commit_audit_sheet(repo, version) is None
    assert load_events(repo) == events_before
    assert not output_dir.exists()
    assert not list(output_dir.parent.glob(f".{output_dir.name}.stage-*"))
    assert not list(output_dir.parent.glob(f".{output_dir.name}.backup-*"))


@pytest.mark.parametrize(
    ("base_ref", "head_ref"),
    [("MISSING_BASE", "HEAD"), (":root", "MISSING_HEAD")],
)
def test_prepare_git_preflight_failure_conserves_new_release(
    tmp_path: Path, base_ref: str, head_ref: str
) -> None:
    from releaseledger.services.events import load_events

    repo = _new_preparation_project(tmp_path)
    events_before = load_events(repo)
    output_dir = tmp_path / "prepared"
    result = runner.invoke(
        app,
        [
            "--cwd",
            str(repo),
            "release",
            "prepare",
            "0.5.0",
            "--git-base",
            base_ref,
            "--git-head",
            head_ref,
            "--output-dir",
            str(output_dir),
        ],
    )
    assert result.exit_code != 0
    _assert_unprepared(repo, "0.5.0", output_dir, events_before)


def test_prepare_unsupported_object_format_conserves_new_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from releaseledger.errors import CODE_VALIDATION_ERROR, LaunchError
    from releaseledger.services import git_sources
    from releaseledger.services.events import load_events

    repo = _new_preparation_project(tmp_path)
    events_before = load_events(repo)
    output_dir = tmp_path / "prepared"

    def unsupported(_workspace_root: Path) -> str:
        raise LaunchError(
            "unsupported Git object format",
            code=CODE_VALIDATION_ERROR,
            exit_code=2,
        )

    monkeypatch.setattr(git_sources, "detect_git_object_format", unsupported)
    result = runner.invoke(
        app,
        [
            "--cwd",
            str(repo),
            "release",
            "prepare",
            "0.5.0",
            "--git-base",
            "HEAD",
            "--git-head",
            "HEAD",
            "--output-dir",
            str(output_dir),
        ],
    )
    assert result.exit_code != 0
    _assert_unprepared(repo, "0.5.0", output_dir, events_before)


def test_prepare_evidence_failure_conserves_new_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from releaseledger.errors import CODE_VALIDATION_ERROR, LaunchError
    from releaseledger.services import releases
    from releaseledger.services.events import load_events

    repo = _new_preparation_project(tmp_path)
    events_before = load_events(repo)
    output_dir = tmp_path / "prepared"

    def fail_export(*_args: object, **_kwargs: object) -> dict[str, object]:
        raise LaunchError(
            "injected evidence export failure",
            code=CODE_VALIDATION_ERROR,
            exit_code=2,
        )

    monkeypatch.setattr(releases, "export_git_evidence", fail_export)
    result = runner.invoke(
        app,
        [
            "--cwd",
            str(repo),
            "release",
            "prepare",
            "0.5.0",
            "--git-base",
            ":root",
            "--git-head",
            "HEAD",
            "--output-dir",
            str(output_dir),
        ],
    )
    assert result.exit_code != 0
    _assert_unprepared(repo, "0.5.0", output_dir, events_before)


def test_prepare_audit_save_failure_rolls_back_release_and_events(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from releaseledger.errors import CODE_VALIDATION_ERROR, LaunchError
    from releaseledger.services import releases
    from releaseledger.services.events import load_events

    repo = _new_preparation_project(tmp_path)
    events_before = load_events(repo)
    output_dir = tmp_path / "prepared"

    def fail_audit_save(*_args: object, **_kwargs: object) -> None:
        raise LaunchError(
            "injected audit save failure",
            code=CODE_VALIDATION_ERROR,
            exit_code=2,
        )

    monkeypatch.setattr(releases, "save_commit_audit_sheet", fail_audit_save)
    result = runner.invoke(
        app,
        [
            "--cwd",
            str(repo),
            "release",
            "prepare",
            "0.5.0",
            "--git-base",
            ":root",
            "--git-head",
            "HEAD",
            "--output-dir",
            str(output_dir),
        ],
    )
    assert result.exit_code != 0
    _assert_unprepared(repo, "0.5.0", output_dir, events_before)


def test_prepare_output_write_failure_precedes_durable_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from releaseledger.services import releases
    from releaseledger.services.events import load_events

    repo = _new_preparation_project(tmp_path)
    events_before = load_events(repo)
    output_dir = tmp_path / "prepared"

    def fail_write(*_args: object, **_kwargs: object) -> None:
        raise OSError("injected output write failure")

    monkeypatch.setattr(releases.ledgercore, "atomic_write_text", fail_write)
    result = runner.invoke(
        app,
        [
            "--cwd",
            str(repo),
            "release",
            "prepare",
            "0.5.0",
            "--git-base",
            ":root",
            "--git-head",
            "HEAD",
            "--output-dir",
            str(output_dir),
        ],
    )
    assert result.exit_code != 0
    _assert_unprepared(repo, "0.5.0", output_dir, events_before)


def test_prepare_output_commit_failure_rolls_back_new_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from releaseledger.services import releases
    from releaseledger.services.events import load_events

    repo = _new_preparation_project(tmp_path)
    events_before = load_events(repo)
    output_dir = tmp_path / "prepared"

    def fail_install(*_args: object, **_kwargs: object) -> None:
        raise OSError("injected output commit failure")

    monkeypatch.setattr(releases, "_install_preparation_output", fail_install)
    result = runner.invoke(
        app,
        [
            "--cwd",
            str(repo),
            "release",
            "prepare",
            "0.5.0",
            "--git-base",
            ":root",
            "--git-head",
            "HEAD",
            "--output-dir",
            str(output_dir),
        ],
    )
    assert result.exit_code != 0
    assert "Failed to commit preparation workspace" in result.output
    _assert_unprepared(repo, "0.5.0", output_dir, events_before)


def test_prepare_git_preflight_failure_preserves_existing_release(
    tmp_path: Path,
) -> None:
    from releaseledger.services.events import load_events
    from releaseledger.storage.paths import resolve_project_paths
    from releaseledger.storage.store import release_markdown_path

    repo, _sha_a, _sha_b = _setup_release(tmp_path)
    release_file = release_markdown_path(resolve_project_paths(repo), "0.2.0")
    release_before = release_file.read_bytes()
    events_before = load_events(repo)
    output_dir = tmp_path / "existing-prepared"
    result = runner.invoke(
        app,
        [
            "--cwd",
            str(repo),
            "release",
            "prepare",
            "0.2.0",
            "--git-base",
            "MISSING_BASE",
            "--git-head",
            "HEAD",
            "--output-dir",
            str(output_dir),
        ],
    )
    assert result.exit_code != 0
    assert release_file.read_bytes() == release_before
    assert load_events(repo) == events_before
    assert not output_dir.exists()


def test_prepare_obeys_branch_guard(tmp_path: Path) -> None:
    repo = _new_preparation_project(tmp_path)
    _git(repo, "checkout", "-b", "feature")
    update_project_config(
        repo / ".ledger" / "releaseledger" / "config.toml",
        {"ledger_branch_guard": "on"},
    )
    output_dir = tmp_path / "prepared"
    result = runner.invoke(
        app,
        [
            "--cwd",
            str(repo),
            "release",
            "prepare",
            "0.5.0",
            "--git-base",
            ":root",
            "--git-head",
            "HEAD",
            "--output-dir",
            str(output_dir),
        ],
    )
    assert result.exit_code != 0
    assert "ledger_branch_guard='on'" in result.output
    assert not output_dir.exists()
    from releaseledger.storage.paths import resolve_project_paths
    from releaseledger.storage.store import release_markdown_path

    assert not release_markdown_path(resolve_project_paths(repo), "0.5.0").exists()


def test_prepare_obeys_write_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from filelock import FileLock

    from releaseledger.storage import locking
    from releaseledger.storage.paths import resolve_project_paths
    from releaseledger.storage.store import release_markdown_path

    repo = _new_preparation_project(tmp_path)
    original_acquire = locking.acquire_write_lock

    def short_acquire(root: Path) -> Any:
        return original_acquire(root, timeout=0.01)

    monkeypatch.setattr(locking, "acquire_write_lock", short_acquire)
    lock_path = locking.releaseledger_lock_path(repo)
    with FileLock(str(lock_path)):
        output_dir = tmp_path / "prepared"
        result = runner.invoke(
            app,
            [
                "--cwd",
                str(repo),
                "release",
                "prepare",
                "0.5.0",
                "--git-base",
                ":root",
                "--git-head",
                "HEAD",
                "--output-dir",
                str(output_dir),
            ],
        )
    assert result.exit_code != 0
    assert "locked by another command" in result.output
    assert not output_dir.exists()
    assert not release_markdown_path(resolve_project_paths(repo), "0.5.0").exists()


def test_prepare_command_inventory_marks_external_writes() -> None:
    from releaseledger.command_registry import build_command_inventory

    metadata = next(
        item
        for item in build_command_inventory()._entries
        if item.path == "release prepare"
    )
    assert metadata.effect == "external-write"


@pytest.mark.parametrize("object_format", ["sha1", "sha256"])
def test_release_prepare_exports_snapshot_artifacts(
    tmp_path: Path, object_format: str
) -> None:
    repo = _init_repo(tmp_path, object_format=object_format)
    _commit(repo, "root", "README.md")
    _git(repo, "tag", "v0.1.0")
    _commit(repo, "feat: add a", "a.txt")
    _commit(repo, "fix: handle b", "b.txt")
    runner.invoke(app, ["--cwd", str(repo), "init"])
    out_dir = tmp_path / "prep"
    payload = _jrun(
        repo,
        "release",
        "prepare",
        "0.2.0",
        "--previous",
        "0.1.0",
        "--released-at",
        "2026-06-14",
        "--git-base",
        "v0.1.0",
        "--git-head",
        "HEAD",
        "--output-dir",
        str(out_dir),
    )
    assert payload["result_type"] == "release_prepare"
    assert payload["result"]["release"]["released_at"] is None
    assert payload["result"]["proposed_released_at"] == "2026-06-14"
    actions = payload["result"]["next_actions"]
    assert actions[0]["code"] == "inspect_audit_evidence"
    assert actions[-1]["code"] == "release_check_published"
    assert "--phase finalize" in actions[-4]["command"]
    assert (out_dir / "range.json").is_file()
    range_data = json.loads((out_dir / "range.json").read_text(encoding="utf-8"))
    assert range_data["git_object_format"] == object_format
    assert payload["result"]["git_object_format"] == object_format
    assert (out_dir / "audit.yaml").is_file()
    assert (out_dir / "entries.yaml").is_file()
    assert (out_dir / "audit-decisions.yaml").is_file()
    assert (out_dir / "evidence" / "manifest.json").is_file()
    prepared_batch = yaml.safe_load(
        (out_dir / "entries.yaml").read_text(encoding="utf-8")
    )
    assert prepared_batch["schema"] == "releaseledger.entry-batch.v1"
    assert prepared_batch["operation"] == "create"


@pytest.mark.parametrize("object_format", ["sha1", "sha256"])
def test_first_release_root_prepare_audit_review_and_changelog(
    tmp_path: Path, object_format: str
) -> None:
    repo = _init_repo(tmp_path, object_format=object_format)
    sha = _commit(repo, "docs: add initial project docs", "README.md")
    initialized = runner.invoke(app, ["--cwd", str(repo), "init"])
    assert initialized.exit_code == 0, initialized.output

    output_dir = tmp_path / "prepared"
    prepared = _jrun(
        repo,
        "release",
        "prepare",
        "0.1.0",
        "--git-base",
        ":root",
        "--git-head",
        "HEAD",
        "--output-dir",
        str(output_dir),
    )
    release = prepared["result"]["release"]
    oid_length = {"sha1": 40, "sha256": 64}[object_format]
    empty_tree = subprocess.run(
        ["git", "-C", str(repo), "hash-object", "-t", "tree", "--stdin"],
        check=True,
        text=True,
        input="",
        capture_output=True,
    ).stdout.strip()
    assert len(sha) == oid_length
    assert release["git_head_sha"] == sha
    assert release["git_base_sha"] == empty_tree
    assert release["git_range"].startswith(":root..")
    assert release["git_commit_count"] == 1
    assert prepared["result"]["git_object_format"] == object_format
    range_data = json.loads((output_dir / "range.json").read_text(encoding="utf-8"))
    assert range_data["git_object_format"] == object_format
    manifest = json.loads(
        (output_dir / "evidence" / "manifest.json").read_text(encoding="utf-8")
    )
    assert manifest["candidate_count"] == 1
    assert manifest["candidates"][0]["sha"] == sha
    assert manifest["candidates"][0]["patch_file"] == f"{sha}.patch"

    audit = _jrun(repo, "audit", "show", "0.1.0", "--format", "json")
    sheet = audit["result"]["sheet"]
    assert len(sheet["git_base_sha"]) == oid_length
    assert len(sheet["git_head_sha"]) == oid_length
    assert len(sheet["rows"]) == 1
    assert sheet["rows"][0]["sha"] == sha
    assert sheet["rows"][0]["source_ref"] == f"git:{sha}"

    entries_path = output_dir / "entries.yaml"
    batch = yaml.safe_load(entries_path.read_text(encoding="utf-8"))
    assert batch["git_object_format"] == object_format
    assert len(batch["entries"]) == 1
    batch["entries"][0]["status"] = "accepted"
    batch["entries"][0]["summary"] = "Documented initial project documentation"
    entries_path.write_text(yaml.safe_dump(batch, sort_keys=False), encoding="utf-8")
    applied = _jrun(
        repo,
        "entry",
        "apply",
        "0.1.0",
        "--file",
        str(entries_path),
        "--strict",
        "--guard-commit-subjects",
        "--sync-audit",
    )
    assert len(applied["result"]["entries"]) == 1

    decisions_path = output_dir / "audit-decisions.yaml"
    decisions = yaml.safe_load(decisions_path.read_text(encoding="utf-8"))
    for row in decisions["rows"]:
        row["inspected"] = True
        row["inspected_paths"] = ["README.md"]
        row["observed_behavior"] = "Added the initial project documentation."
        row["public_impact"] = "docs"
        row["decision"] = "accepted"
    decisions_path.write_text(
        yaml.safe_dump(decisions, sort_keys=False), encoding="utf-8"
    )
    _jrun(repo, "audit", "apply", "0.1.0", "--file", str(decisions_path))
    _jrun(repo, "audit", "validate", "0.1.0", "--phase", "complete", "--strict")

    review = _jrun(repo, "review", "0.1.0", "--git", "--strict")
    assert review["ok"] is True
    assert review["result"]["checks"]["git_coverage_ok"] is True
    changelog = _jrun(
        repo,
        "changelog",
        "build",
        "0.1.0",
        "--dry-run",
        "--strict",
        "--unreleased",
    )
    assert changelog["ok"] is True


def test_release_prepare_external_tag_policy_has_manual_handoff(tmp_path: Path) -> None:
    (tmp_path / "dated").mkdir()
    repo, _sha_a, _sha_b = _setup_release(tmp_path / "dated")
    update_project_config(
        repo / ".ledger" / "releaseledger" / "config.toml",
        {"git.tag_creation": "external"},
    )
    payload = _jrun(
        repo,
        "release",
        "prepare",
        "0.2.0",
        "--released-at",
        "2026-06-14",
        "--output-dir",
        str(tmp_path / "dated-work"),
    )
    result = payload["result"]
    assert result["publication_policy"]["tag_creation"] == "external"
    actions = result["next_actions"]
    handoff_index = next(
        i
        for i, action in enumerate(actions)
        if action["code"] == "await_external_git_tag"
    )
    published_index = next(
        i
        for i, action in enumerate(actions)
        if action["code"] == "release_check_published"
    )
    assert handoff_index < published_index
    assert not actions[handoff_index].get("command")
    assert "Do not create the tag locally" in actions[handoff_index]["instruction"]


def test_release_prepare_external_undated_keeps_upcoming_flow(tmp_path: Path) -> None:
    (tmp_path / "undated").mkdir()
    repo, _sha_a, _sha_b = _setup_release(tmp_path / "undated")
    update_project_config(
        repo / ".ledger" / "releaseledger" / "config.toml",
        {"git.tag_creation": "external"},
    )
    payload = _jrun(repo, "release", "prepare", "0.2.0")
    actions = payload["result"]["next_actions"]
    assert not any(action["code"] == "await_external_git_tag" for action in actions)
    assert actions[-2]["code"] == "release_check_current"
    assert actions[-1]["code"] == "changelog_build_unreleased_dry_run"


def test_release_prepare_default_workspace_is_versioned_and_refreshable(
    tmp_path: Path,
) -> None:
    repo, _sha_a, _sha_b = _setup_release(tmp_path)
    first = runner.invoke(app, ["--cwd", str(repo), "release", "prepare", "0.2.0"])
    assert first.exit_code == 0, first.output
    work = repo / ".ledger" / "releaseledger" / "work" / "0.2.0"
    assert "Next:" in first.output
    assert "--phase current --strict" in first.output
    assert "--dry-run --strict --unreleased" in first.output
    assert work.is_dir()
    assert (work / "evidence" / "manifest.json").is_file()
    blocked = runner.invoke(app, ["--cwd", str(repo), "release", "prepare", "0.2.0"])
    assert blocked.exit_code == 2
    assert "--refresh" in blocked.output
    refreshed = runner.invoke(
        app,
        ["--cwd", str(repo), "release", "prepare", "0.2.0", "--refresh"],
    )
    assert refreshed.exit_code == 0, refreshed.output


def test_release_refresh_updates_snapshot_and_pending_decisions(
    tmp_path: Path,
) -> None:
    repo, _sha_a, sha_b = _setup_release(tmp_path)
    prepared = _jrun(repo, "release", "prepare", "0.2.0")
    assert prepared["result_type"] == "release_prepare"
    _commit(repo, "fix: new behavior", "new.txt")
    current_actions = prepared["result"]["next_actions"]
    assert current_actions[-2]["code"] == "release_check_current"
    assert "--unreleased" in current_actions[-1]["command"]
    output = tmp_path / "pending.yaml"
    refreshed = _jrun(
        repo,
        "release",
        "refresh",
        "0.2.0",
        "--decisions-output",
        str(output),
    )
    result = refreshed["result"]
    assert result["old_head"] == sha_b
    assert result["new_rows"] == 1
    assert result["pending_rows"] == 3
    pending = yaml.safe_load(output.read_text(encoding="utf-8"))
    assert len(pending["rows"]) == 3


def test_prepare_to_apply_two_commit_end_to_end(tmp_path: Path) -> None:
    repo, _sha_a, _sha_b = _setup_release(tmp_path)
    payload = _jrun(repo, "release", "prepare", "0.2.0")
    work = Path(payload["result"]["outputs"]["work_dir"])
    batch_path = work / "entries.yaml"
    batch = yaml.safe_load(batch_path.read_text(encoding="utf-8"))
    for index, entry in enumerate(batch["entries"], 1):
        entry["status"] = "accepted"
        action = {"added": "Added", "fixed": "Fixed"}[entry["kind"]]
        entry["summary"] = f"{action} user-visible behavior {index}"
    batch_path.write_text(yaml.safe_dump(batch, sort_keys=False), encoding="utf-8")
    applied = _jrun(
        repo,
        "entry",
        "apply",
        "0.2.0",
        "--file",
        str(batch_path),
        "--strict",
        "--guard-commit-subjects",
    )
    assert len(applied["result"]["entries"]) == 2
    decisions_path = work / "audit-decisions.yaml"
    decisions = yaml.safe_load(decisions_path.read_text(encoding="utf-8"))
    for row in decisions["rows"]:
        row["inspected"] = True
        row["decision"] = "accepted"
        row["observed_behavior"] = "Reviewed behavior from the patch."
        row["inspected_paths"] = ["."]
    decisions_path.write_text(
        yaml.safe_dump(decisions, sort_keys=False), encoding="utf-8"
    )
    _jrun(repo, "audit", "apply", "0.2.0", "--file", str(decisions_path))
    _jrun(repo, "release", "import-tags", "--apply")
    checked = _jrun(
        repo,
        "release",
        "check",
        "0.2.0",
        "--phase",
        "finalize",
        "--released-at",
        "2026-06-14",
        "--strict",
    )
    assert checked["result"]["ok"] is True


# --------------------------------------------------------------------------
# git range next
# --------------------------------------------------------------------------


def test_git_range_next_no_release_required(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _commit(repo, "root", "README.md")
    _git(repo, "tag", "v0.1.0")
    sha_a = _commit(repo, "feat: add a", "a.txt")
    runner.invoke(app, ["--cwd", str(repo), "init"])
    # No release create — just project init.
    result = runner.invoke(
        app,
        [
            "--cwd",
            str(repo),
            "git",
            "range",
            "next",
            "--base",
            "v0.1.0",
            "--head",
            "HEAD",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "GIT RANGE next" in result.output
    assert sha_a[:7] in result.output


def test_git_range_next_requires_base(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _commit(repo, "root", "README.md")
    result = runner.invoke(
        app,
        ["--cwd", str(repo), "git", "range", "next", "--head", "HEAD"],
    )
    assert result.exit_code != 0


def test_git_range_next_root_base_returns_all_commits(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    sha_a = _commit(repo, "feat: add a", "a.txt")
    sha_b = _commit(repo, "feat: add b", "b.txt")
    runner.invoke(app, ["--cwd", str(repo), "init"])
    data = _jrun(repo, "git", "range", "next", "--base", ":root", "--head", "HEAD")
    assert data["result"]["base_ref"] == ":root"
    assert data["result"]["commit_count"] == 2
    refs = {c["source_ref"] for c in data["result"]["candidates"]}
    assert f"git:{sha_a}" in refs
    assert f"git:{sha_b}" in refs


def test_release_update_root_base_persists_range(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _commit(repo, "root", "README.md")
    _commit(repo, "feat: add a", "a.txt")
    _git(repo, "tag", "v0.1.0")
    _commit(repo, "feat: add b", "b.txt")
    _git(repo, "tag", "v0.2.0")
    runner.invoke(app, ["--cwd", str(repo), "init"])
    runner.invoke(
        app,
        ["--cwd", str(repo), "release", "create", "0.2.0", "--previous", "0.1.0"],
    )
    upd = runner.invoke(
        app,
        [
            "--cwd",
            str(repo),
            "release",
            "update",
            "0.2.0",
            "--git-base",
            ":root",
            "--git-head",
            "v0.2.0",
        ],
    )
    assert upd.exit_code == 0, upd.output
    show = _jrun(repo, "release", "show", "0.2.0")
    release = show["result"]["release"]
    assert release["git_base_ref"] == ":root"
    # Empty-tree base covers all commits from the start of the repo (3 total).
    assert release["git_commit_count"] == 3


# --------------------------------------------------------------------------
# git import
# --------------------------------------------------------------------------


def test_git_import_writes_entry_yaml(tmp_path: Path) -> None:
    repo, sha_a, sha_b = _setup_release(tmp_path)
    out_file = repo / "batch.yaml"
    result = runner.invoke(
        app,
        [
            "--cwd",
            str(repo),
            "git",
            "import",
            "0.2.0",
            "--base",
            "v0.1.0",
            "--head",
            "HEAD",
            "--status",
            "draft",
            "--output",
            str(out_file),
        ],
    )
    assert result.exit_code == 0, result.output
    assert out_file.is_file()
    batch = yaml.safe_load(out_file.read_text())
    assert "entries" in batch
    assert len(batch["entries"]) == 2
    all_src_refs = {
        ref for entry in batch["entries"] for ref in entry.get("source_refs", [])
    }
    assert f"git:{sha_a}" in all_src_refs
    assert f"git:{sha_b}" in all_src_refs
    for entry in batch["entries"]:
        assert entry["status"] == "draft"
        assert entry["summary"] == ""
    # dry-run rejects the scaffold until summaries are manually written
    result2 = runner.invoke(
        app,
        [
            "--cwd",
            str(repo),
            "entry",
            "add-many",
            "0.2.0",
            "--file",
            str(out_file),
            "--dry-run",
        ],
    )
    assert result2.exit_code != 0
    assert "Entry batch validation failed" in result2.output


def test_git_import_next_no_release_required(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _commit(repo, "root", "README.md")
    _git(repo, "tag", "v0.1.0")
    _commit(repo, "feat: add a", "a.txt")
    runner.invoke(app, ["--cwd", str(repo), "init"])
    out_file = repo / "batch.yaml"
    result = runner.invoke(
        app,
        [
            "--cwd",
            str(repo),
            "git",
            "import",
            "next",
            "--base",
            "v0.1.0",
            "--head",
            "HEAD",
            "--status",
            "draft",
            "--output",
            str(out_file),
        ],
    )
    assert result.exit_code == 0, result.output
    assert out_file.is_file()


# --------------------------------------------------------------------------
# release update --git-base/--git-head
# --------------------------------------------------------------------------


@pytest.mark.parametrize("object_format", ["sha1", "sha256"])
def test_release_update_stores_git_metadata(tmp_path: Path, object_format: str) -> None:
    repo, _sha_a, _sha_b = _setup_release(tmp_path, object_format=object_format)
    data = _jrun(repo, "release", "show", "0.2.0")
    release = data["result"]["release"]
    assert release["git_base_ref"] == "v0.1.0"
    assert release["git_head_ref"] == "HEAD"
    assert release["git_commit_count"] == 2
    assert release["git_range"] is not None
    oid_length = {"sha1": 40, "sha256": 64}[object_format]
    assert len(release["git_base_sha"]) == oid_length
    assert len(release["git_head_sha"]) == oid_length


def test_release_update_clear_git_range(tmp_path: Path) -> None:
    repo, _sha_a, _sha_b = _setup_release(tmp_path)
    result = runner.invoke(
        app,
        ["--cwd", str(repo), "release", "update", "0.2.0", "--clear-git-range"],
    )
    assert result.exit_code == 0, result.output
    data = _jrun(repo, "release", "show", "0.2.0")
    release = data["result"]["release"]
    assert release["git_base_ref"] is None
    assert release["git_range"] is None


# --------------------------------------------------------------------------
# Error handling
# --------------------------------------------------------------------------


def test_git_range_fails_without_base(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _commit(repo, "root", "README.md")
    _git(repo, "tag", "v0.1.0")
    _commit(repo, "feat: add a", "a.txt")
    runner.invoke(app, ["--cwd", str(repo), "init"])
    runner.invoke(
        app,
        [
            "--cwd",
            str(repo),
            "release",
            "create",
            "0.2.0",
            "--previous",
            "0.1.0",
        ],
    )
    result = runner.invoke(app, ["--cwd", str(repo), "git", "range", "0.2.0"])
    assert result.exit_code != 0
