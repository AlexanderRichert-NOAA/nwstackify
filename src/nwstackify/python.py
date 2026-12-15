"""Python environment installation."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Literal, Optional


def view_python_layout(view: Path) -> tuple[list[Path], list[Path]]:
    """Find package and executable directories for the view's Python."""
    python = view / "bin" / "python"
    output = subprocess.check_output(
        [str(python), "-c",
         "import json, sys, sysconfig; "
         "paths = sysconfig.get_paths(vars={'base': sys.argv[1], 'platbase': sys.argv[1]}); "
         "print(json.dumps([str(sys.version_info.major) + '.' + str(sys.version_info.minor), "
         "paths['purelib'], paths['platlib'], paths['scripts']]))", str(view)],
        text=True,
    )
    version, purelib, platlib, scripts = json.loads(output)
    if not re.fullmatch(r"\d+\.\d+", version):
        raise ValueError(f"invalid Python version from {python}: {version!r}")
    configured = [Path(purelib), Path(platlib), Path(scripts)]
    if any(not path.is_relative_to(view) for path in configured):
        raise ValueError(f"Python installation paths are not under the view: {configured}")
    package_paths = [
        view / lib / f"python{version}" / packages
        for lib in ("lib", "lib64")
        for packages in ("site-packages", "dist-packages")
    ]
    return (
        list(dict.fromkeys([*configured[:2], *package_paths])),
        list(dict.fromkeys([view / "bin", configured[2]])),
    )


def find_python_inputs(project_root: Path, requirements: Optional[Path] = None) -> list[Path]:
    """Find the requirements file and project manifest under the project root."""
    requirements_path = requirements or Path("requirements.txt")
    if not requirements_path.is_absolute():
        requirements_path = project_root / requirements_path
    if requirements is not None and not requirements_path.is_file():
        raise FileNotFoundError(f"requirements file not found: {requirements_path}")
    return [
        path.resolve()
        for path in (requirements_path, project_root / "pyproject.toml")
        if path.is_file()
    ]


def install_python(
    python_input: Path, install_root: Path, combined: bool,
    installer: Literal["auto", "pip", "uv"] = "auto",
) -> None:
    """Install Python packages into a virtual environment or the Spack view."""
    view = install_root.resolve() / "view"
    uv = view / "bin" / "uv"
    if installer == "uv" and not combined:
        uv_path = shutil.which("uv")
        if uv_path is None:
            raise FileNotFoundError("uv was requested but was not found on PATH")
        uv = Path(uv_path)
    if installer == "uv" and combined and not uv.is_file():
        raise FileNotFoundError(f"uv was requested but was not found in the Spack view: {uv}")
    use_uv = installer == "uv" or (installer == "auto" and combined and uv.is_file())
    if combined:
        python = view / "bin" / "python"
        if not python.is_file():
            raise FileNotFoundError(f"Python not found in Spack view: {python}")
    else:
        if view.exists() and not (view / "pyvenv.cfg").is_file():
            raise ValueError(f"installation view already exists and is not a virtual environment: {view}")
        subprocess.run([sys.executable, "-m", "venv", str(view)], check=True)
        python = view / "bin" / "python"
    if use_uv:
        command = [str(uv), "pip", "install", "--python", str(python)]
    else:
        command = [str(python), "-m", "pip", "install"]
    env = None
    if combined:
        command.extend(["--prefix", str(view), "--upgrade"])
        if not use_uv:
            command.append("--ignore-installed")
            python_paths, _ = view_python_layout(view)
            env = os.environ.copy()
            paths = [str(path) for path in python_paths]
            if env.get("PYTHONPATH"):
                paths.append(env["PYTHONPATH"])
            env["PYTHONPATH"] = os.pathsep.join(paths)
    if python_input.name == "pyproject.toml":
        command.append(str(python_input.parent))
    else:
        command.extend(["-r", str(python_input)])
    print(f"Installing Python packages from {python_input}...")
    subprocess.run(command, check=True, env=env)
