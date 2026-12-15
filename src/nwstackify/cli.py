"""Command-line installer for local Spack and Python environments."""

from __future__ import annotations

import argparse
import glob
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import traceback
from pathlib import Path
from typing import Literal, Optional, Sequence

from .activation import write_activation_script
from .python import find_python_inputs, install_python
from .spack import (
    UserAbort,
    determine_system,
    fetch_spack,
    find_manifest,
    prompt_compiler,
    read_spack_source,
    run_environment,
    warn_if_installer_missing,
    warn_if_python_missing,
)
from .update import TARGETS, update_manifest


def find_install_inputs(
    cwd: Optional[Path] = None, requirements: Optional[Path] = None
) -> tuple[Optional[Path], list[Path]]:
    """Find Spack and Python inputs, including from the repository's spack directory."""
    working_directory = (Path.cwd() if cwd is None else Path(cwd)).resolve()
    try:
        manifest = find_manifest(working_directory)
    except FileNotFoundError:
        manifest = None
    project_root = working_directory
    if manifest and working_directory.name == "spack" and manifest.parent == working_directory:
        project_root = working_directory.parent

    return manifest, find_python_inputs(project_root, requirements)


def select_installation(
    manifest: Optional[Path], python_inputs: list[Path]
) -> tuple[Optional[Path], Optional[Path]]:
    """Select an installation, defaulting to Spack plus pyproject.toml."""
    options: list[tuple[Optional[Path], Optional[Path]]] = []
    if manifest:
        options.append((manifest, None))
    for python_input in python_inputs:
        options.append((None, python_input))
        if manifest:
            options.append((manifest, python_input))
    if not options:
        raise FileNotFoundError("no spack.yaml, requirements file, or pyproject.toml found")
    if len(options) == 1:
        return options[0]

    default = next(
        (option for option in options if option[0] and option[1]
         and option[1].name == "pyproject.toml"),
        next((option for option in options if option[0] and option[1]), options[-1]),
    )
    print("Available installations:")
    for index, (spack_input, python_input) in enumerate(options, 1):
        names = ([str(spack_input)] if spack_input else []) + (
            [str(python_input)] if python_input else []
        )
        print(f"  {index}. {' + '.join(names)}")
    default_index = options.index(default) + 1
    while True:
        try:
            answer = input(f"Choose an installation [{default_index}]: ").strip()
        except EOFError as error:
            raise ValueError("installation selection requires interactive input") from error
        if not answer:
            return default
        if answer.isdigit() and 1 <= int(answer) <= len(options):
            return options[int(answer) - 1]
        print("Please enter a valid selection.", file=sys.stderr)


def complete_path(text: str, state: int) -> Optional[str]:
    """Return a readline completion candidate for an installation path."""
    expanded = os.path.expanduser(text)
    directory, partial = os.path.split(expanded)
    search_directory = directory or "."
    matches = sorted(glob.glob(os.path.join(search_directory, partial) + "*"))
    if state >= len(matches):
        return None

    match = matches[state]
    if match.startswith("./"):
        match = match[2:]
    if os.path.isdir(match):
        match += os.sep
    return match


def resolve_install_root(value: str) -> Path:
    """Resolve and validate an installation root."""
    path = Path(value).expanduser().resolve()
    if path == path.parent:
        raise ValueError(
            "the filesystem root cannot be used as the installation directory"
        )
    return path


def manifest_hash(manifest: Optional[Path], python_input: Optional[Path]) -> str:
    """Hash the contents and roles of the selected manifests."""
    digest = hashlib.sha256()
    for role, path in (
        (b"spack", manifest),
        (b"pyproject" if python_input and python_input.name == "pyproject.toml"
         else b"requirements", python_input),
    ):
        if path is not None:
            file_digest = hashlib.sha256()
            with path.open("rb") as handle:
                for chunk in iter(lambda: handle.read(65536), b""):
                    file_digest.update(chunk)
            digest.update(role + b"\0" + file_digest.digest())
    return digest.hexdigest()[:7]


def default_install_root(cwd: Optional[Path]) -> Path:
    """Choose a default installation directory under the working directory."""
    directory = Path.cwd() if cwd is None else Path(cwd)
    return directory.resolve() / "stack"


def prompt_install_root(default: Path) -> str:
    """Prompt for the shared install-tree and view root with path tab completion."""
    try:
        import readline
    except ImportError:
        readline = None

    if readline is not None:
        readline.set_completer(complete_path)
        readline.set_completer_delims("\t\n")
        readline.parse_and_bind("tab: complete")

    entered_path = input(
        f"Installation base directory [{default}] (use {{hash}} for manifest hash): "
    ).strip()
    return entered_path or str(default)


class ReportedError(Exception):
    """Raised after a failure has already been reported to the user."""

    def __init__(self, returncode: int) -> None:
        super().__init__(returncode)
        self.returncode = returncode


EXPECTED_ERRORS = (
    FileNotFoundError,
    OSError,
    ValueError,
    subprocess.CalledProcessError,
    RuntimeError,
)


def report_error(error: BaseException, debug: bool = False) -> int:
    """Print a failure to stderr and return the process exit code."""
    if isinstance(error, UserAbort):
        print(f"nwstackify: {error}", file=sys.stderr)
        return 1
    if isinstance(error, KeyboardInterrupt):
        print("nwstackify: interrupted", file=sys.stderr)
        return 130
    if isinstance(error, EXPECTED_ERRORS):
        print(f"nwstackify: error: {error}", file=sys.stderr)
        if debug:
            traceback.print_exception(error)
    else:
        print(f"nwstackify: unexpected error: {error!r}", file=sys.stderr)
        traceback.print_exception(error)
    return 1


def finish_temporary_directory(path: Path, succeeded: bool, cleanup: bool) -> None:
    """Delete or keep the temporary directory.

    Deleted without asking if `cleanup` is set. Otherwise the user is asked when
    interactive; the default is to delete after success and to keep after failure.
    """
    delete = succeeded
    if cleanup:
        delete = True
    elif sys.stdin.isatty():
        suffix = "[Y/n]" if succeeded else "[y/N]"
        try:
            answer = input(f"Delete temporary directory {path}? {suffix}: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            answer = ""
        if answer:
            delete = answer in ("y", "yes")
    if delete:
        shutil.rmtree(path, ignore_errors=True)
    else:
        print(f"Temporary directory kept: {path}", file=sys.stderr)


def install(
    cwd: Optional[Path] = None,
    install_root: Optional[Path] = None,
    compiler: Optional[str] = None,
    site: Optional[str] = None,
    debug: bool = False,
    confirm: bool = False,
    spack_debug: bool = False,
    cleanup: bool = False,
    requirements: Optional[Path] = None,
    append_hash: bool = False,
    exit_if_exists: Optional[int] = None,
    python_installer: Literal["auto", "pip", "uv"] = "auto",
) -> int:
    """Run the complete installation workflow."""
    manifest, python_input = select_installation(*find_install_inputs(cwd, requirements))
    used_placeholder = False
    if install_root is None:
        entered_path = prompt_install_root(default_install_root(cwd))
        used_placeholder = "{hash}" in entered_path
        if used_placeholder:
            entered_path = entered_path.replace("{hash}", manifest_hash(manifest, python_input))
        install_root = resolve_install_root(entered_path)
    if append_hash and not used_placeholder:
        suffix = manifest_hash(manifest, python_input)
        install_root = install_root.with_name(f"{install_root.name}-{suffix}")
    if append_hash or used_placeholder:
        print(f"Installation base directory: {install_root}")
    try:
        install_root.mkdir(parents=True, exist_ok=exit_if_exists is None)
    except FileExistsError:
        if exit_if_exists is not None and install_root.is_dir():
            print(f"Installation directory already exists: {install_root}")
            return exit_if_exists
        raise
    if manifest is None:
        assert python_input is not None
        install_python(python_input, install_root, combined=False, installer=python_installer)
        write_activation_script(install_root)
        return 0
    if python_input:
        warn_if_python_missing(manifest)
        warn_if_installer_missing(manifest)
    system: Optional[str] = site or None
    if system is None:
        try:
            system = determine_system()
        except ValueError as error:
            print(
                f"nwstackify: warning: {error}; $SITE will not be set "
                "(use --site to specify it)",
                file=sys.stderr,
            )
    url, ref = read_spack_source(manifest)
    if compiler is None:
        compiler = prompt_compiler()
    if not compiler:
        print("Compiler not set; $COMPILER will not be defined")
    if system:
        print(f"Using system: {system}")
    print(f"Using Spack {ref} from {url}")

    env = {"SITE": system} if system else {}
    if compiler:
        env["COMPILER"] = compiler

    temporary_directory = Path(tempfile.mkdtemp(prefix="nwstackify-"))
    try:
        fetch_spack(temporary_directory / "spack", url, ref, debug=debug)
        run_environment(
            temporary_directory / "spack",
            manifest,
            install_root,
            env=env,
            confirm=confirm,
            debug=debug,
            spack_debug=spack_debug,
        )
        if python_input:
            install_python(python_input, install_root, combined=True, installer=python_installer)
        write_activation_script(install_root)
    except BaseException as error:
        # Report before the cleanup prompt so the error stays visible above it.
        returncode = report_error(error, debug)
        finish_temporary_directory(temporary_directory, succeeded=False, cleanup=cleanup)
        raise ReportedError(returncode) from error
    finish_temporary_directory(temporary_directory, succeeded=True, cleanup=cleanup)
    return 0


def parse_exit_code(value: str) -> int:
    """Parse a portable process exit code."""
    try:
        code = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("exit code must be an integer from 0 to 255") from error
    if not 0 <= code <= 255:
        raise argparse.ArgumentTypeError("exit code must be an integer from 0 to 255")
    return code


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    """Parse command-line arguments; omitted values are prompted for interactively."""
    parser = argparse.ArgumentParser(
        prog="nwstackify",
        description="Install a local Spack stack and/or Python environment.",
    )
    parser.add_argument(
        "-i",
        "--install-root",
        metavar="DIR",
        help="installation base directory (prompted if omitted; default: ./stack)",
    )
    parser.add_argument(
        "--append-hash",
        action="store_true",
        help="append the manifest hash to the installation root",
    )
    parser.add_argument(
        "--exit-if-exists",
        nargs="?",
        const=0,
        default=None,
        type=parse_exit_code,
        metavar="CODE",
        help="skip installation if the installation directory exists (default exit code: 0)",
    )
    parser.add_argument(
        "-d",
        "--debug",
        action="store_true",
        help="show git output and print the exact Spack commands run",
    )
    parser.add_argument(
        "-g",
        "--spack-debug",
        action="store_true",
        help="also pass --debug to Spack",
    )
    parser.add_argument(
        "-a",
        "--ask",
        action="store_true",
        help="ask whether to continue with installation after concretization",
    )
    parser.add_argument(
        "-t",
        "--cleanup-tmp",
        action="store_true",
        help="always delete the temporary directory when finished, even after a "
        "failure, without asking",
    )
    parser.add_argument(
        "-s",
        "--site",
        help="site name exported as $SITE (default: inferred from the hostname)",
    )
    parser.add_argument(
        "-c",
        "--compiler",
        help="compiler exported as $COMPILER, e.g. 'gcc' or 'oneapi@2025.3.1' "
        "(prompted if omitted; pass --compiler '' to leave it unset)",
    )
    parser.add_argument(
        "-r",
        "--requirements",
        metavar="FILE",
        help="requirements file to use instead of requirements.txt (relative to the project root)",
    )
    parser.add_argument(
        "--python-installer",
        choices=("auto", "pip", "uv"),
        default="auto",
        help="Python package installer (default: prefer uv in the Spack view, otherwise pip)",
    )
    parser.add_argument(
        "-u",
        "--update",
        nargs="?",
        const="all",
        choices=("all", *TARGETS),
        metavar="{all,spack,packages}",
        help="instead of installing, update spack.yaml in place to the latest commit of "
        "the 'develop' branch of Spack, spack-packages, or both (default: all); "
        "a backup is kept",
    )
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Run the command-line application."""
    args = parse_args(argv)
    try:
        if args.update:
            update_manifest(find_manifest(), TARGETS if args.update == "all" else (args.update,))
            return 0
        install_root = (
            resolve_install_root(args.install_root) if args.install_root else None
        )
        return install(
            install_root=install_root,
            compiler=args.compiler,
            site=args.site or None,
            debug=args.debug,
            spack_debug=args.spack_debug,
            confirm=args.ask,
            cleanup=args.cleanup_tmp,
            requirements=Path(args.requirements) if args.requirements else None,
            append_hash=args.append_hash,
            exit_if_exists=args.exit_if_exists,
            python_installer=args.python_installer,
        )
    except ReportedError as error:
        return error.returncode
    except (KeyboardInterrupt, *EXPECTED_ERRORS) as error:
        return report_error(error, args.debug)


if __name__ == "__main__":
    raise SystemExit(main())
