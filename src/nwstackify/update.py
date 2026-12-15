"""Update the Spack and spack-packages pins in a spack.yaml to the latest develop."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Callable, Collection

from .spack import SPACK_REF_PATTERN, fetch_spack, read_spack_source

DEVELOP_BRANCH = "develop"
TARGETS = ("spack", "packages")

SPACK_REF_LINE_PATTERN = re.compile(r"^(#.*\sspack-ref: )[^\s]+", re.MULTILINE)


def resolve_branch_head(url: str, branch: str = DEVELOP_BRANCH) -> str:
    """Return the commit hash at the head of a branch of a remote repository."""
    result = subprocess.run(
        ["git", "ls-remote", url, f"refs/heads/{branch}"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if result.returncode:
        raise RuntimeError(
            f"could not query {url}: {result.stderr.strip() or 'git ls-remote failed'}"
        )
    fields = result.stdout.split()
    if not fields:
        raise RuntimeError(f"branch {branch!r} not found in {url}")
    return fields[0]


def create_backup(manifest: Path) -> Path:
    """Copy the manifest to a new file next to it, never overwriting an existing one."""
    index = 0
    while True:
        suffix = ".bak" if index == 0 else f".bak.{index}"
        target = manifest.with_name(manifest.name + suffix)
        try:
            # Exclusive creation closes the race between choosing a name and writing.
            with manifest.open("rb") as source, target.open("xb") as destination:
                shutil.copyfileobj(source, destination)
        except FileExistsError:
            index += 1
            continue
        shutil.copystat(manifest, target)
        return target


def update_spack_ref(text: str, commit: str) -> str:
    """Set the `spack-ref` comment to a commit, adding it at the top if missing."""
    if SPACK_REF_PATTERN.search(text):
        return SPACK_REF_LINE_PATTERN.sub(lambda m: m.group(1) + commit, text, count=1)
    newline = "\r\n" if "\r\n" in text else "\n"
    return f"# spack-ref: {commit}{newline}{text}"


def run_spack(spack_root: Path, environment_dir: Path, *args: str) -> str:
    """Run Spack on the environment, isolated from the user's own Spack config."""
    env = {
        **os.environ,
        "SPACK_USER_CACHE_PATH": str(spack_root / ".user-cache"),
        "SPACK_USER_CONFIG_PATH": str(spack_root / ".user-config"),
    }
    result = subprocess.run(
        [sys.executable, str(spack_root / "bin" / "spack"), "-e", str(environment_dir), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    if result.returncode:
        raise RuntimeError(f"spack {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout


def builtin_repo(spack_root: Path, environment_dir: Path) -> dict:
    """Return the effective config of the builtin repository, including Spack's defaults."""
    output = run_spack(spack_root, environment_dir, "config", "get", "--json", "repos")
    repos = json.loads(output)
    builtin = repos.get("repos", repos).get("builtin")
    if not isinstance(builtin, dict) or "git" not in builtin:
        raise ValueError("could not determine the git URL of the builtin package repository")
    return builtin


def stage_environment(manifest: Path, stage_dir: Path, text: str) -> Path:
    """Create a scratch environment holding `text` as its spack.yaml.

    The other entries of the manifest's directory are symlinked in so that relative
    includes keep resolving, while the real manifest is never touched.
    """
    stage_dir.mkdir()
    for entry in manifest.parent.iterdir():
        if entry.name not in (manifest.name, ".spack-env", "spack.lock"):
            (stage_dir / entry.name).symlink_to(entry)
    staged = stage_dir / manifest.name
    with staged.open("w", encoding="utf-8", newline="") as handle:
        handle.write(text)
    return staged


def replace_manifest(manifest: Path, updated: str) -> Path:
    """Replace the manifest with `updated` and return the backup of the original.

    The new content is fully written next to the manifest before the backup is made
    and swapped in atomically, so a failure never leaves a half-written manifest.
    """
    handle, name = tempfile.mkstemp(dir=manifest.parent, prefix=f".{manifest.name}.")
    temporary = Path(name)
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="") as stream:
            stream.write(updated)
        shutil.copymode(manifest, temporary)
        backup = create_backup(manifest)
        os.replace(temporary, manifest)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    return backup


def pin_packages(
    manifest: Path,
    text: str,
    spack_url: str,
    spack_ref: str,
    resolve: Callable[[str], str],
) -> str:
    """Return `text` with the builtin repository pinned to the latest develop commit.

    `text` itself is returned when the pin is already current. The edit is made by
    Spack in a scratch environment, so the real manifest is never touched here.
    """
    with tempfile.TemporaryDirectory(prefix="nwstackify-") as directory:
        root = Path(directory)
        spack_root = root / "spack"
        fetch_spack(spack_root, spack_url, spack_ref)
        staged = stage_environment(manifest, root / "env", text)
        builtin = builtin_repo(spack_root, staged.parent)
        url = builtin["git"]
        commit = resolve(url)
        print(f"spack-packages {DEVELOP_BRANCH}: {commit} ({url})")
        if builtin.get("commit") == commit and "tag" not in builtin:
            return text

        run_spack(spack_root, staged.parent, "config", "add", f"repos:builtin:commit:{commit}")
        # Remove tag that could contradict the commit.
        run_spack(spack_root, staged.parent, "config", "rm", "repos:builtin:tag")
        with staged.open("r", encoding="utf-8", newline="") as handle:
            return handle.read()


def update_manifest(
    manifest: Path,
    targets: Collection[str] = TARGETS,
    resolve: Callable[[str], str] = resolve_branch_head,
) -> Path | None:
    """Update the manifest in place; return the backup path, or None if unchanged.

    `targets` selects what to update: "spack" (the spack-ref comment) and/or
    "packages" (the builtin package repository's commit).
    """
    unknown = set(targets) - set(TARGETS)
    if unknown:
        raise ValueError(f"unknown update target: {', '.join(sorted(unknown))}")
    with manifest.open("r", encoding="utf-8", newline="") as handle:
        original = handle.read()

    spack_url, spack_ref = read_spack_source(manifest)
    updated = original
    if "spack" in targets:
        spack_commit = resolve(spack_url)
        print(f"Spack {DEVELOP_BRANCH}: {spack_commit} ({spack_url})")
        updated = update_spack_ref(updated, spack_commit)
        spack_ref = DEVELOP_BRANCH
    if "packages" in targets:
        # A Spack checkout is needed to edit the manifest with `spack config`; use the
        # one the manifest selects, or develop if it is being updated as well.
        updated = pin_packages(manifest, updated, spack_url, spack_ref, resolve)

    if updated == original:
        print(f"{manifest} is already up to date")
        return None
    backup = replace_manifest(manifest, updated)
    print(f"Updated {manifest} (backup: {backup})")
    return backup
