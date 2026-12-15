"""Spack manifest discovery and installation."""

from __future__ import annotations

import contextlib
import gc
import json
import os
import re
import shlex
import socket
import subprocess
import sys
from pathlib import Path
from typing import Mapping, Optional
from unittest import mock

DEFAULT_SPACK_URL = "https://github.com/spack/spack"
DEFAULT_SPACK_REF = "develop"
SPACK_URL_PATTERN = re.compile(r"^#.*\sspack-url: ([^\s]+)", re.MULTILINE)
SPACK_REF_PATTERN = re.compile(r"^#.*\sspack-ref: ([^\s]+)", re.MULTILINE)
SYSTEM_HOSTNAME_PATTERNS: dict[str, tuple[re.Pattern[str], ...]] = {
    "ursa": (re.compile(r"^ufe.*"),),
}


def determine_system(fqdn: Optional[str] = None) -> str:
    """Return the configured system name for a supported fully qualified hostname."""
    hostname = socket.getfqdn() if fqdn is None else fqdn
    for system, patterns in SYSTEM_HOSTNAME_PATTERNS.items():
        if any(pattern.match(hostname) for pattern in patterns):
            return system
    raise ValueError(
        f"unsupported host {hostname!r}"
    )


def find_manifest(cwd: Optional[Path] = None) -> Path:
    """Find spack.yaml in the working directory or its spack/ subdirectory."""
    working_directory = Path.cwd() if cwd is None else Path(cwd)
    candidates = (
        working_directory / "spack.yaml",
        working_directory / "spack" / "spack.yaml",
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    raise FileNotFoundError(
        f"could not find spack.yaml in {working_directory} or {working_directory / 'spack'}"
    )


def warn_if_python_missing(manifest: Path) -> None:
    """Warn when the manifest does not visibly mention a Python spec."""
    content = re.sub(r"#.*", "", manifest.read_text(encoding="utf-8"))
    if not re.search(r"(?<![\w-])python(?=$|[\s@+~%^=:\[\],'\"])", content, re.MULTILINE):
        print(
            "nwstackify: warning: spack.yaml does not appear to specify Python; "
            "the combined installation requires Python in the Spack view",
            file=sys.stderr,
        )


def warn_if_installer_missing(manifest: Path) -> None:
    """Warn when neither supported installer is visibly specified."""
    content = re.sub(r"#.*", "", manifest.read_text(encoding="utf-8"))
    if not re.search(
        r"(?<![\w-])(?:py-pip|py-uv)(?=$|[\s@+~%^=:\[\],'\"])",
        content,
        re.MULTILINE,
    ):
        print(
            "nwstackify: warning: spack.yaml does not appear to specify py-pip "
            "or py-uv; the combined installation needs an installer in the Spack view",
            file=sys.stderr,
        )


def read_spack_source(manifest: Path) -> tuple[str, str]:
    """Read the optional Spack URL and ref comments from a manifest."""
    content = manifest.read_text(encoding="utf-8")
    url_match = SPACK_URL_PATTERN.search(content)
    ref_match = SPACK_REF_PATTERN.search(content)
    return (
        url_match.group(1) if url_match else DEFAULT_SPACK_URL,
        ref_match.group(1) if ref_match else DEFAULT_SPACK_REF,
    )


def prompt_compiler() -> str:
    """Prompt for the compiler name to export as $COMPILER; empty leaves it unset."""
    return input(
        "Compiler (e.g., 'gcc', 'intel', 'oneapi', 'oneapi@2025.3.1'); "
        "see common.yaml for available options; leave empty to let Spack auto-config: "
    ).strip()


class UserAbort(Exception):
    """Raised when the user declines to continue."""


def confirm_continue() -> bool:
    """Ask whether to proceed with the installation; anything but yes declines."""
    try:
        answer = input("Proceed with installation? [y/N]: ").strip().lower()
    except EOFError:
        return False
    return answer in ("y", "yes")


def run_git(spack_root: Path, *args: str, debug: bool = False) -> None:
    """Run git in the checkout, hiding its output unless debugging or it fails."""
    command = ["git", "-C", str(spack_root), *args]
    if debug:
        subprocess.run(command, check=True)
        return
    result = subprocess.run(
        command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
    )
    if result.returncode:
        sys.stderr.write(result.stdout)
        raise subprocess.CalledProcessError(result.returncode, command)


def fetch_spack(spack_root: Path, url: str, ref: str, debug: bool = False) -> None:
    """Fetch the requested Spack ref into a fresh checkout directory."""
    spack_root.mkdir()
    run_git(spack_root, "init", "--quiet", debug=debug)
    run_git(spack_root, "remote", "add", "origin", url, debug=debug)
    run_git(spack_root, "fetch", "--quiet", "--depth=1", "origin", ref, debug=debug)
    run_git(
        spack_root,
        "-c",
        "advice.detachedHead=false",
        "checkout",
        "--quiet",
        "--detach",
        "FETCH_HEAD",
        debug=debug,
    )


def run_environment(
    spack_root: Path,
    manifest: Path,
    install_root: Path,
    env: Optional[Mapping[str, str]] = None,
    confirm: bool = False,
    debug: bool = False,
    spack_debug: bool = False,
) -> None:
    """Run Spack with `env` added to the process environment, restoring it afterwards."""
    # Keep the user cache, user config and bootstrap store inside the checkout so the
    # Spack instance is self-contained. These variables are read when Spack is
    # imported, which happens inside the patched environment below.
    self_contained = {
        "SPACK_USER_CACHE_PATH": str(spack_root / ".user-cache"),
        "SPACK_USER_CONFIG_PATH": str(spack_root / ".user-config"),
        **(env or {}),
    }
    # Spack runs in-process, so its environment is this process's environment.
    with mock.patch.dict(os.environ, self_contained):
        _run_environment(spack_root, manifest, install_root, confirm, debug, spack_debug)


def _run_environment(
    spack_root: Path,
    manifest: Path,
    install_root: Path,
    confirm: bool = False,
    debug: bool = False,
    spack_debug: bool = False,
) -> None:
    """Concretize and install the manifest in place with temporary overrides."""
    spack_lib = spack_root / "lib" / "spack"
    sys.path.insert(0, str(spack_lib))
    try:
        import spack.main
    except ImportError as error:
        raise RuntimeError(f"could not import Spack from {spack_root}") from error

    # The environment lives in the source directory itself, so relative paths in the
    # manifest (develop paths, model-packages) resolve against the real tree.
    environment_dir = manifest.parent

    print(f"Environment directory: {environment_dir}")

    # The environment's own scope outranks CONFIG.override(), so the view
    # location (e.g. the manifest's "view: true") is forced via the command-line scope.
    view_config = {"default": {"root": str(install_root / "view"), "link_type": "symlink"}}
    modules_root = install_root / "modules"
    core_compilers = (
        "gcc,oneapi,intel,intel-oneapi-compilers,aocc,llvm,nvhpc,apple-clang"
    )
    # Passed on every command line (not via CONFIG.override) so that install, view and
    # module commands all see the same install tree.
    config_overrides = (
        f"config:install_tree:root:{install_root / 'pkgs'}",
        'config:install_tree:projections:all:"{name}-{version}-{hash}"',
        f"view:{json.dumps(view_config)}",
        f"bootstrap:root:{spack_root / '.bootstrap'}",
    )
    module_overrides = (
        "modules:default:lmod:hierarchy::[]",
        f"modules:default:lmod:core_compilers::[{core_compilers}]",
        f"modules:default:roots:lmod:{modules_root}",
        "modules:default:arch_folder:false",
    )

    def config_args(overrides: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(arg for value in overrides for arg in ("--config", value))

    def run_spack(
        *args: str,
        global_args: tuple[str, ...] = (),
        overrides: tuple[str, ...] = (),
    ) -> None:
        # spack.main.main streams to the real stdout/stdin (unlike SpackCommand,
        # which captures output), keeping the interactive install keys working.
        debug_args = ("--debug",) if spack_debug else ()
        argv = [
            *debug_args,
            *config_args(config_overrides + overrides),
            *global_args,
            "-e",
            str(environment_dir),
            *args,
        ]
        if debug:
            # stderr, since stdout may be redirected to the receipt.
            print(
                f"[nwstackify debug] spack {shlex.join(argv)}\n"
                f"[nwstackify debug]   cwd: {os.getcwd()}\n"
                f"[nwstackify debug]   SITE={os.environ.get('SITE')!r} "
                f"COMPILER={os.environ.get('COMPILER')!r}",
                file=sys.stderr,
            )
        # spack.main.main() multiplies the GC threshold on every call, which overflows
        # after a few calls in one process, so restore it afterwards.
        gc_threshold = gc.get_threshold()
        try:
            rc = spack.main.main(argv)
        finally:
            gc.set_threshold(*gc_threshold)
        if rc:
            raise RuntimeError(f"spack {args[0]} failed with exit code {rc}")

    def write_config_receipt() -> None:
        receipt = install_root / "spack-config.txt"
        with receipt.open("w", encoding="utf-8") as handle:
            with contextlib.redirect_stdout(handle):
                run_spack("config", "blame", overrides=module_overrides)
        print(f"Wrote configuration receipt: {receipt}")

    def write_concretization() -> None:
        # `spack concretize` prints little, so record the concretized specs with
        # `spack spec`, which reuses the environment's lock after concretization.
        output = install_root / "concretization.txt"
        with output.open("w", encoding="utf-8") as handle:
            with contextlib.redirect_stdout(handle):
                run_spack("spec", "--long", "--install-status")
        print(f"Wrote concretization: {output}")

    write_config_receipt()
    print("Concretizing environment...")
    run_spack("concretize", "--force")
    write_concretization()
    if confirm and not confirm_continue():
        raise UserAbort("installation cancelled")
    print("Installing packages...")
    run_spack("install")
    print("Generating Lmod modules...")
    run_spack(
        "module", "lmod", "refresh", "--upstream-modules", "--yes-to-all",
        overrides=module_overrides,
    )
