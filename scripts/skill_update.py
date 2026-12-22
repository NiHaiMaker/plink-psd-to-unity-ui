#!/usr/bin/env python3
"""Check and update a portable skill installation without requiring local .git."""

import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

if __name__ == "__main__":
    sys.dont_write_bytecode = True
from read_skill import require_read

REPOSITORY = "https://github.com/NiHaiMaker/plink-psd-to-unity-ui.git"
VERSION_PATTERN = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
COMMIT_PATTERN = re.compile(r"[0-9a-f]{40}")


class StopUpdate(Exception):
    def __init__(self, status, reason):
        self.status = status
        self.reason = reason


def run_git(directory, timeout, *args, allow_failure=False, network=False):
    env = dict(os.environ)
    env.update({"GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "Never"})
    env.setdefault("GIT_SSH_COMMAND", "ssh -oBatchMode=yes")
    try:
        result = subprocess.run(
            ["git", "-C", str(directory), *args], env=env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=timeout, check=False,
        )
    except FileNotFoundError:
        raise StopUpdate("unavailable", "git_not_found") from None
    except subprocess.TimeoutExpired:
        raise StopUpdate("unavailable", "fetch_timeout" if network else "git_timeout") from None
    except OSError:
        raise StopUpdate("unavailable", "git_unavailable") from None
    if result.returncode and not allow_failure:
        raise StopUpdate("unavailable" if network else "blocked",
                         "fetch_failed" if network else "git_command_failed")
    return result


def git_text(directory, timeout, *args):
    try:
        return run_git(directory, timeout, *args).stdout.decode("utf-8").strip()
    except UnicodeDecodeError:
        raise StopUpdate("blocked", "invalid_git_output") from None


def read_version_file(path, reason):
    try:
        value = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        raise StopUpdate("blocked", reason) from None
    if not VERSION_PATTERN.fullmatch(value):
        raise StopUpdate("blocked", reason)
    return value


def version_numbers(version):
    return tuple(int(part) for part in version.split("."))


def clone_remote(temp_root, timeout):
    repository = temp_root / "repository"
    repository.mkdir()
    run_git(repository, timeout, "init", "--quiet")
    run_git(repository, timeout, "remote", "add", "origin", REPOSITORY)
    run_git(repository, timeout, "fetch", "--quiet", "--force", "--tags",
            "--no-recurse-submodules", "origin",
            "+refs/heads/main:refs/remotes/origin/main", network=True)
    head = git_text(repository, timeout, "rev-parse", "refs/remotes/origin/main^{commit}")
    return repository, head


def version_at(repository, timeout, revision):
    raw = run_git(repository, timeout, "show", f"{revision}:VERSION", allow_failure=True)
    if raw.returncode:
        raise StopUpdate("blocked", "remote_version_missing")
    try:
        value = raw.stdout.decode("utf-8").strip()
    except UnicodeDecodeError:
        raise StopUpdate("blocked", "invalid_version_encoding") from None
    if not VERSION_PATTERN.fullmatch(value):
        raise StopUpdate("blocked", "invalid_version")
    return value


def release_notes_at(repository, timeout, revision, version):
    raw = run_git(repository, timeout, "show", f"{revision}:CHANGELOG.md",
                  allow_failure=True)
    if raw.returncode:
        return None
    try:
        content = raw.stdout.decode("utf-8")
    except UnicodeDecodeError:
        return None
    match = re.search(
        rf"^## {re.escape(version)}(?:\s+-[^\n]+)?\s*$\n(.*?)(?=^## |\Z)",
        content, re.MULTILINE | re.DOTALL,
    )
    return match.group(1).strip() if match else None


def checkout(repository, timeout, revision):
    run_git(repository, timeout, "checkout", "--quiet", "--force", "--detach", revision)


def files_under(root):
    result = set()
    for path in root.rglob("*"):
        relative = path.relative_to(root)
        if relative.parts[0] == ".git":
            continue
        if "__pycache__" in relative.parts[:-1] and relative.suffix == ".pyc":
            continue
        if path.is_file():
            result.add(relative.as_posix())
    return result


def release_commit(repository, timeout, version, reason):
    tag = f"refs/tags/v{version}^{{commit}}"
    ref = run_git(repository, timeout, "rev-parse", "--verify", tag, allow_failure=True)
    if ref.returncode:
        raise StopUpdate("blocked", reason)
    return ref.stdout.decode("ascii").strip()


def verify_files(directory, repository, reason, *, allow_legacy_license_eol=False):
    expected = files_under(repository)
    if (directory / ".git").exists() or files_under(directory) != expected:
        raise StopUpdate("blocked", reason)
    for relative in sorted(expected):
        original = (repository / relative).read_bytes()
        actual = (directory / relative).read_bytes()
        # A 2.x checkout can retain CRLF for the unchanged LICENSE during upgrade.
        if allow_legacy_license_eol and relative == "LICENSE":
            original = original.replace(b"\r\n", b"\n")
            actual = actual.replace(b"\r\n", b"\n")
        if original != actual:
            raise StopUpdate("blocked", reason)


def ensure_matches_baseline(skill_dir, repository, timeout, version):
    baseline = release_commit(repository, timeout, version, "current_version_tag_unavailable")
    checkout(repository, timeout, baseline)
    verify_files(skill_dir, repository, "local_files_changed", allow_legacy_license_eol=True)


def cleanup_directory(directory, result):
    try:
        shutil.rmtree(directory)
    except OSError:
        result.setdefault("cleanup_pending", []).append(str(directory))


@contextmanager
def remote_workspace(result):
    directory = Path(tempfile.mkdtemp(prefix="plink-psd-to-unity-ui-update-"))
    try:
        yield directory
    finally:
        cleanup_directory(directory, result)


def install_revision(skill_dir, repository, timeout, target, version, result):
    checkout(repository, timeout, target)
    work = Path(tempfile.mkdtemp(prefix=f".{skill_dir.name}-update-", dir=skill_dir.parent))
    staging, backup = work / "new", work / "previous"
    keep_backup = False
    try:
        shutil.copytree(repository, staging, ignore=shutil.ignore_patterns(".git"))
        verify_files(staging, repository, "staging_incomplete")
        if read_version_file(staging / "VERSION", "staging_version_invalid") != version:
            raise StopUpdate("blocked", "staging_version_mismatch")
        skill_dir.rename(backup)
        keep_backup = True
        switched = False
        try:
            staging.rename(skill_dir)
            switched = True
            verify_files(skill_dir, repository, "installed_files_mismatch")
        except (OSError, StopUpdate, KeyboardInterrupt):
            try:
                if switched:
                    skill_dir.rename(staging)
                backup.rename(skill_dir)
                keep_backup = False
            except OSError:
                result.update(current_version=None, recovery_path=str(backup))
                raise StopUpdate("blocked", "restore_failed_backup_preserved") from None
            raise
        result.update(status="updated", reason="confirmed_target_installed",
                      current_version=version)
        keep_backup = False
    finally:
        if not keep_backup:
            cleanup_directory(work, result)


def inspect_remote(skill_dir, timeout, result, action, target=None):
    current_version = read_version_file(skill_dir / "VERSION", "local_version_invalid")
    result["current_version"] = current_version
    with remote_workspace(result) as temp:
        repository, remote_head = clone_remote(temp, timeout)
        current = version_numbers(current_version)
        if action == "check":
            remote_version = version_at(repository, timeout, remote_head)
            result["remote_version"] = remote_version
            latest = version_numbers(remote_version)
            if latest < current:
                raise StopUpdate("local_ahead", "remote_version_older")
            if latest == current:
                raise StopUpdate("current", "already_current")
            target = release_commit(repository, timeout, remote_version, "target_tag_unavailable")
        elif not target or not COMMIT_PATTERN.fullmatch(target):
            raise StopUpdate("blocked", "full_target_commit_required")
        target_type = run_git(repository, timeout, "cat-file", "-t", target,
                              allow_failure=True)
        if target_type.returncode or target_type.stdout.strip() != b"commit":
            raise StopUpdate("blocked", "target_commit_unavailable")
        if run_git(repository, timeout, "merge-base", "--is-ancestor", target,
                   remote_head, allow_failure=True).returncode:
            raise StopUpdate("blocked", "target_not_on_remote_main")
        target_version = version_at(repository, timeout, target)
        if action == "check":
            if target_version != remote_version:
                raise StopUpdate("blocked", "target_tag_version_mismatch")
        elif release_commit(repository, timeout, target_version, "target_tag_unavailable") != target:
            raise StopUpdate("blocked", "target_tag_commit_mismatch")
        result.update(remote_version=target_version, target_commit=target,
                      release_notes=release_notes_at(repository, timeout, target, target_version))
        if version_numbers(target_version) <= current:
            raise StopUpdate("blocked", "target_version_not_newer")
        if action == "check":
            result.update(status="update_available", reason="newer_version_available")
            return
        ensure_matches_baseline(skill_dir, repository, timeout, current_version)
        install_revision(skill_dir, repository, timeout, target, target_version, result)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("check", "update"):
        subparser = commands.add_parser(command)
        subparser.add_argument("--skill-dir", type=Path,
                               default=Path(__file__).resolve().parents[1])
        subparser.add_argument("--timeout", type=int, default=25)
        subparser.add_argument("--read-proof", help="READ_PROOF from read_skill.py --verify")
        subparser.add_argument("--task", help="same optional task ID used with read_skill.py")
        if command == "update":
            subparser.add_argument("--target-commit", required=True)
    args = parser.parse_args()
    result = {"status": "blocked", "reason": None, "repository": REPOSITORY,
              "current_version": None, "remote_version": None,
              "target_commit": None, "release_notes": None,
              "installation_mode": "portable"}
    try:
        if not 1 <= args.timeout <= 180:
            raise StopUpdate("blocked", "timeout_must_be_between_1_and_180")
        skill_dir = args.skill_dir.expanduser().resolve()
        if not skill_dir.is_dir():
            raise StopUpdate("blocked", "skill_directory_missing")
        try:
            require_read(args.read_proof, skill_dir, args.task)
        except (OSError, ValueError) as error:
            result["detail"] = str(error)
            raise StopUpdate("blocked", "skill_read_required") from error
        inspect_remote(skill_dir, args.timeout, result, args.command,
                       getattr(args, "target_commit", None))
    except StopUpdate as exc:
        result.update(status=exc.status, reason=exc.reason)
    except (OSError, ValueError):
        result.update(status="blocked", reason="local_state_unavailable")
    print(json.dumps(result, ensure_ascii=True))
    return 0 if result["status"] in {
        "current", "update_available", "local_ahead", "updated"
    } else 1


if __name__ == "__main__":
    sys.exit(main())
