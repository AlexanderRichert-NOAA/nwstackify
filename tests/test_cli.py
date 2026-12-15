import re
import os
import json
import importlib.util
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from nwstackify.activation import write_activation_script
from nwstackify.cli import (
    complete_path,
    default_install_root,
    find_install_inputs,
    install,
    main,
    manifest_hash,
    prompt_install_root,
    select_installation,
)
from nwstackify.python import install_python, view_python_layout
from nwstackify.spack import (
    DEFAULT_SPACK_REF,
    DEFAULT_SPACK_URL,
    SYSTEM_HOSTNAME_PATTERNS,
    determine_system,
    find_manifest,
    read_spack_source,
    warn_if_installer_missing,
    warn_if_python_missing,
)


class CliTests(unittest.TestCase):
    def setUp(self):
        activation = patch("nwstackify.cli.write_activation_script")
        self.write_activation = activation.start()
        self.addCleanup(activation.stop)

    def test_detects_ursa_from_fqdn(self):
        self.assertEqual(determine_system("ufe-login.example.org"), "ursa")

    def test_rejects_unconfigured_fqdn(self):
        with self.assertRaisesRegex(ValueError, "unsupported host"):
            determine_system("other.example.org")

    def test_selects_system_from_extensible_hostname_mapping(self):
        with patch.dict(
            SYSTEM_HOSTNAME_PATTERNS,
            {"new-system": (re.compile(r"^newhost.*"),)},
        ):
            self.assertEqual(determine_system("newhost.example.org"), "new-system")

    def test_prefers_manifest_in_current_directory(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            direct_manifest = root / "spack.yaml"
            direct_manifest.touch()
            (root / "spack").mkdir()
            (root / "spack" / "spack.yaml").touch()
            self.assertEqual(find_manifest(root), direct_manifest)

    def test_falls_back_to_spack_subdirectory(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            nested_manifest = root / "spack" / "spack.yaml"
            nested_manifest.parent.mkdir()
            nested_manifest.touch()
            self.assertEqual(find_manifest(root), nested_manifest)

    def test_reads_source_comments_and_defaults(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            manifest = Path(temporary_directory) / "spack.yaml"
            manifest.write_text(
                "# metadata spack-url: https://example.org/spack\n"
                "# metadata spack-ref: abc123\n"
            )
            self.assertEqual(
                read_spack_source(manifest),
                ("https://example.org/spack", "abc123"),
            )
            manifest.write_text("spack:\n  specs: []\n")
            self.assertEqual(read_spack_source(manifest), (DEFAULT_SPACK_URL, DEFAULT_SPACK_REF))

    def test_path_completion(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            (root / "install-dir").mkdir()
            candidate = complete_path(str(root / "install"), 0)
            self.assertEqual(candidate, str(root / "install-dir") + "/")
            self.assertIsNone(complete_path(str(root / "missing"), 0))

    def test_hash_depends_on_selected_manifests_and_their_roles(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            spack = root / "spack.yaml"
            requirements = root / "requirements.txt"
            project = root / "pyproject.toml"
            spack.write_text("same")
            requirements.write_text("same")
            project.write_text("same")
            initial = manifest_hash(spack, requirements)
            self.assertRegex(initial, r"^[0-9a-f]{7}$")
            self.assertEqual(initial, manifest_hash(spack, requirements))
            self.assertNotEqual(initial, manifest_hash(spack, project))
            self.assertNotEqual(
                manifest_hash(spack, None),
                manifest_hash(None, requirements),
            )
            project.write_text("unselected change")
            self.assertEqual(initial, manifest_hash(spack, requirements))
            spack.write_text("changed")
            self.assertNotEqual(initial, manifest_hash(spack, requirements))
            spack.write_text("same")
            requirements.write_text("changed")
            self.assertNotEqual(initial, manifest_hash(spack, requirements))

    def test_install_root_prompt_default_and_override(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            default = root / "stack-default"
            with patch("builtins.input", return_value=""):
                self.assertEqual(prompt_install_root(default), str(default))
            with patch("builtins.input", return_value=str(root / "custom")):
                self.assertEqual(prompt_install_root(default), str(root / "custom"))

    def test_install_uses_selected_manifests_for_default_root(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            manifest = root / "spack.yaml"
            manifest.write_text("spack:\n  specs: [python]\n")
            requirements = root / "requirements.txt"
            requirements.write_text("example")
            with patch("builtins.input", side_effect=["3", ""]), \
                 patch("nwstackify.cli.fetch_spack"), \
                 patch("nwstackify.cli.run_environment") as spack, \
                 patch("nwstackify.cli.install_python") as python:
                install(cwd=root, compiler="", site="test")
            expected = root / "stack"
            self.assertEqual(spack.call_args.args[2], expected)
            python.assert_called_once_with(requirements, expected, combined=True, installer="auto")
            self.assertTrue(expected.is_dir())
            self.write_activation.assert_called_once_with(expected)

    def test_python_only_install_uses_default_root(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            project = root / "pyproject.toml"
            project.write_text("[project]\nname = 'example'\n")
            with patch("builtins.input", return_value=""), \
                 patch("nwstackify.cli.install_python") as python:
                install(cwd=root)
            python.assert_called_once_with(
                project, root / "stack", combined=False, installer="auto"
            )
            self.write_activation.assert_called_once_with(root / "stack")

    def test_spack_only_writes_activation_script(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            (root / "spack.yaml").write_text("spack:\n  specs: []\n")
            with patch("nwstackify.cli.fetch_spack"), \
                 patch("nwstackify.cli.run_environment"):
                install(cwd=root, install_root=root / "install", compiler="", site="test")
            self.write_activation.assert_called_once_with(root / "install")

    def test_append_hash_for_custom_and_default_roots(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            requirements = root / "requirements.txt"
            requirements.write_text("example")
            default = default_install_root(root)
            suffix = manifest_hash(None, requirements)
            custom = root / "custom"
            expected = root / f"custom-{suffix}"
            with patch("nwstackify.cli.install_python") as python:
                install(cwd=root, install_root=custom, append_hash=True)
                python.assert_called_with(requirements, expected, combined=False, installer="auto")
                with patch("builtins.input", return_value=str(custom)):
                    install(cwd=root, append_hash=True)
                python.assert_called_with(requirements, expected, combined=False, installer="auto")
                with patch("builtins.input", return_value=""):
                    install(cwd=root, append_hash=True)
                python.assert_called_with(requirements, root / f"stack-{suffix}", combined=False, installer="auto")
                with patch("builtins.input", return_value=""):
                    install(cwd=root)
                python.assert_called_with(requirements, default, combined=False, installer="auto")

            requirements.write_text("changed")
            with patch("nwstackify.cli.install_python") as python:
                install(cwd=root, install_root=custom, append_hash=True)
            self.assertNotEqual(python.call_args.args[1], expected)

    def test_append_hash_uses_both_selected_manifests(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            manifest = root / "spack.yaml"
            manifest.write_text("spack:\n  specs: [python]\n")
            requirements = root / "requirements.txt"
            requirements.write_text("example")
            custom = root / "custom"
            suffix = manifest_hash(manifest, requirements)
            expected = root / f"custom-{suffix}"
            with patch("builtins.input", return_value="3"), \
                 patch("nwstackify.cli.fetch_spack"), \
                 patch("nwstackify.cli.run_environment") as spack, \
                 patch("nwstackify.cli.install_python") as python:
                install(cwd=root, install_root=custom, append_hash=True, compiler="", site="test")
            self.assertEqual(spack.call_args.args[2], expected)
            python.assert_called_once_with(requirements, expected, combined=True, installer="auto")

    def test_prompt_hash_placeholder_and_flag(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            requirements = root / "requirements.txt"
            requirements.write_text("example")
            suffix = manifest_hash(None, requirements)
            template = str(root / "prefix-{hash}" / "stack-{hash}")
            expected = root / f"prefix-{suffix}" / f"stack-{suffix}"
            for append_hash in (False, True):
                with self.subTest(append_hash=append_hash), \
                     patch("builtins.input", return_value=template), \
                     patch("nwstackify.cli.install_python") as python:
                    install(cwd=root, append_hash=append_hash)
                python.assert_called_once_with(requirements, expected, combined=False, installer="auto")

    def test_exit_if_exists_skips_after_resolving_hash(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            manifest = root / "spack.yaml"
            manifest.write_text("spack:\n  specs: [python]\n")
            requirements = root / "requirements.txt"
            requirements.touch()
            suffix = manifest_hash(manifest, requirements)
            existing = root / f"stack-{suffix}"
            existing.mkdir()
            with patch("builtins.input", side_effect=["3", ""]), \
                 patch("nwstackify.cli.fetch_spack") as fetch, \
                 patch("nwstackify.cli.install_python") as python, \
                 patch("nwstackify.cli.prompt_compiler") as compiler:
                code = install(cwd=root, append_hash=True, exit_if_exists=17)
            self.assertEqual(code, 17)
            fetch.assert_not_called()
            python.assert_not_called()
            compiler.assert_not_called()
            self.write_activation.assert_not_called()

    def test_exit_if_exists_missing_directory_and_existing_file(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            requirements = root / "requirements.txt"
            requirements.touch()
            target = root / "install"
            with patch("nwstackify.cli.install_python") as python:
                self.assertEqual(install(cwd=root, install_root=target, exit_if_exists=9), 0)
                python.assert_called_once_with(requirements, target, combined=False, installer="auto")
                python.reset_mock()
                self.assertEqual(install(cwd=root, install_root=target), 0)
                python.assert_called_once_with(requirements, target, combined=False, installer="auto")
            existing_file = root / "file"
            existing_file.touch()
            with self.assertRaises(FileExistsError):
                install(cwd=root, install_root=existing_file, exit_if_exists=0)

    def test_exit_if_exists_cli_status(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            (root / "requirements.txt").touch()
            target = root / "install"
            target.mkdir()
            env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))
            command = [
                sys.executable, "-m", "nwstackify.cli",
                "--install-root", str(target), "--exit-if-exists",
            ]
            for arguments, expected in (([], 0), (["7"], 7), (["256"], 2)):
                with self.subTest(arguments=arguments):
                    result = subprocess.run(
                        command + arguments, cwd=root, env=env, capture_output=True, text=True
                    )
                    self.assertEqual(result.returncode, expected)

    def test_discovers_inputs_from_root_and_spack_directory(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            manifest = root / "spack" / "spack.yaml"
            manifest.parent.mkdir()
            manifest.touch()
            requirements = root / "custom.txt"
            requirements.touch()
            project = root / "pyproject.toml"
            project.touch()
            for cwd in (root, root / "spack"):
                self.assertEqual(
                    find_install_inputs(cwd, Path("custom.txt")),
                    (manifest, [requirements, project]),
                )
            with self.assertRaisesRegex(FileNotFoundError, "requirements file not found"):
                find_install_inputs(root, Path("missing.txt"))

    def test_selection_defaults_to_combined_project_and_can_choose(self):
        spack = Path("/project/spack.yaml")
        requirements = Path("/project/requirements.txt")
        project = Path("/project/pyproject.toml")
        with patch("builtins.input", return_value=""):
            self.assertEqual(
                select_installation(spack, [requirements, project]), (spack, project)
            )
        with patch("builtins.input", side_effect=["invalid", "2"]):
            self.assertEqual(
                select_installation(spack, [requirements, project]), (None, requirements)
            )
        with patch("builtins.input", side_effect=EOFError):
            with self.assertRaisesRegex(ValueError, "interactive input"):
                select_installation(spack, [requirements])
        self.assertEqual(select_installation(None, [project]), (None, project))
        with self.assertRaises(FileNotFoundError):
            select_installation(None, [])

    def test_python_warning_ignores_comments_and_python_packages(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            manifest = Path(temporary_directory) / "spack.yaml"
            manifest.write_text("spack:\n  specs:\n  - py-numpy\n  # - python\n")
            output = StringIO()
            with redirect_stderr(output):
                warn_if_python_missing(manifest)
            self.assertIn("warning", output.getvalue())
            manifest.write_text("spack:\n  specs:\n  - python@3.12\n")
            output = StringIO()
            with redirect_stderr(output):
                warn_if_python_missing(manifest)
            self.assertEqual(output.getvalue(), "")

    def test_installer_warning_ignores_comments_and_other_packages(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            manifest = Path(temporary_directory) / "spack.yaml"
            for content, expect_warning in (
                ("specs: [python, py-uvicorn] # py-pip\n", True),
                ("specs: [python, py-pip@24:]\n", False),
                ("specs: [python, py-uv]\n", False),
            ):
                with self.subTest(content=content):
                    manifest.write_text(content)
                    output = StringIO()
                    with redirect_stderr(output):
                        warn_if_installer_missing(manifest)
                    self.assertEqual("warning" in output.getvalue(), expect_warning)

    def test_installer_selection_prefers_view_uv_and_honors_pip(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            requirements = root / "requirements.txt"
            requirements.touch()
            binary_dir = root / "view" / "bin"
            binary_dir.mkdir(parents=True)
            python = binary_dir / "python"
            python.touch()
            uv = binary_dir / "uv"
            uv.touch()
            with patch("nwstackify.python.subprocess.run") as run, \
                 patch("nwstackify.python.view_python_layout", return_value=([root / "view" / "lib"], [binary_dir])):
                install_python(requirements, root, combined=True)
                self.assertEqual(run.call_args.args[0][:5], [
                    str(uv), "pip", "install", "--python", str(python)
                ])
                self.assertIn("--prefix", run.call_args.args[0])
                install_python(requirements, root, combined=True, installer="pip")
                self.assertEqual(run.call_args.args[0][:4], [
                    str(python), "-m", "pip", "install"
                ])
                self.assertIn("--ignore-installed", run.call_args.args[0])
            uv.unlink()
            with patch("nwstackify.python.subprocess.run") as run, \
                 patch("nwstackify.python.view_python_layout", return_value=([root / "view" / "lib"], [binary_dir])):
                install_python(requirements, root, combined=True)
                self.assertEqual(run.call_args.args[0][:4], [
                    str(python), "-m", "pip", "install"
                ])
            with self.assertRaisesRegex(FileNotFoundError, "uv was requested"):
                install_python(requirements, root, combined=True, installer="uv")
            with patch("nwstackify.python.shutil.which", return_value=None):
                with self.assertRaisesRegex(FileNotFoundError, "uv was requested"):
                    install_python(requirements, root, combined=False, installer="uv")
            with patch("nwstackify.python.shutil.which", return_value="/tools/uv"), \
                 patch("nwstackify.python.subprocess.run") as run:
                install_python(requirements, root / "python-only", combined=False, installer="uv")
                self.assertEqual(run.call_args.args[0][:5], [
                    "/tools/uv", "pip", "install", "--python",
                    str(root / "python-only" / "view" / "bin" / "python"),
                ])

    def test_combined_install_orders_spack_before_python(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            manifest = root / "spack.yaml"
            manifest.write_text("spack:\n  specs: [python]\n")
            requirements = root / "requirements.txt"
            requirements.touch()
            events = []
            with patch("builtins.input", return_value="3"), \
                 patch("nwstackify.cli.fetch_spack"), \
                 patch("nwstackify.cli.run_environment", side_effect=lambda *a, **k: events.append("spack")), \
                 patch("nwstackify.cli.install_python", side_effect=lambda *a, **k: events.append("python")):
                install(cwd=root, install_root=root / "install", compiler="", site="test")
            self.assertEqual(events, ["spack", "python"])

    def test_python_only_avoids_spack_and_preserves_existing_view(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            (root / "requirements.txt").touch()
            with patch("nwstackify.cli.fetch_spack") as fetch, \
                 patch("nwstackify.cli.install_python") as python:
                install(cwd=root, install_root=root / "install")
            fetch.assert_not_called()
            python.assert_called_once_with(root / "requirements.txt", root / "install", combined=False, installer="auto")
            (root / "install" / "view").mkdir()
            with self.assertRaisesRegex(ValueError, "not a virtual environment"):
                install_python(root / "requirements.txt", root / "install", combined=False)

    def test_missing_python_and_pip_failure_are_errors(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            requirements = root / "requirements.txt"
            requirements.touch()
            with self.assertRaisesRegex(FileNotFoundError, "Python not found"):
                install_python(requirements, root, combined=True)
            with patch("nwstackify.python.subprocess.run", side_effect=[None, subprocess.CalledProcessError(1, "pip")]):
                with self.assertRaises(subprocess.CalledProcessError):
                    install_python(requirements, root, combined=False)

    def test_pyproject_installs_project_directory(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            project = root / "pyproject.toml"
            project.touch()
            with patch("nwstackify.python.subprocess.run") as run:
                install_python(project, root / "install", combined=False)
            self.assertEqual(run.call_args.args[0][-1], str(root))
            self.assertNotIn("-r", run.call_args.args[0])

    def test_main_passes_existing_cli_options(self):
        with patch("nwstackify.cli.install", return_value=0) as install_mock:
            self.assertEqual(main(["--ask", "--cleanup-tmp", "--requirements", "dev.txt", "--append-hash", "--python-installer", "uv"]), 0)
        self.assertTrue(install_mock.call_args.kwargs["confirm"])
        self.assertTrue(install_mock.call_args.kwargs["cleanup"])
        self.assertEqual(install_mock.call_args.kwargs["requirements"], Path("dev.txt"))
        self.assertTrue(install_mock.call_args.kwargs["append_hash"])
        self.assertEqual(install_mock.call_args.kwargs["python_installer"], "uv")

    def test_python_installs_are_importable(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            wheel = root / "sample_pkg-1.0-py3-none-any.whl"
            files = {
                "sample_pkg.py": "def main():\n    print('installed')\n",
                "sample_pkg-1.0.dist-info/METADATA": "Metadata-Version: 2.1\nName: sample-pkg\nVersion: 1.0\n",
                "sample_pkg-1.0.dist-info/WHEEL": "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
                "sample_pkg-1.0.dist-info/entry_points.txt": "[console_scripts]\nsample-command = sample_pkg:main\n",
            }
            files["sample_pkg-1.0.dist-info/RECORD"] = "".join(
                f"{name},,\n" for name in files
            ) + "sample_pkg-1.0.dist-info/RECORD,,\n"
            with zipfile.ZipFile(wheel, "w") as archive:
                for name, content in files.items():
                    archive.writestr(name, content)
            requirements = root / "requirements.txt"
            requirements.write_text(str(wheel) + "\n")

            install_python(requirements, root / "venv", combined=False)
            venv_python = root / "venv" / "view" / "bin" / "python"
            subprocess.run([str(venv_python), "-c", "import sample_pkg"], check=True)

            view = root / "combined" / "view"
            (view / "bin").mkdir(parents=True)
            (view / "bin" / "python").symlink_to(sys.executable)
            install_python(requirements, root / "combined", combined=True)
            python_paths, script_paths = view_python_layout(view)
            self.assertTrue(any(
                (path / "sample_pkg.py").is_file()
                for path in python_paths
            ))
            self.assertFalse((view / ".nwstackify-python").exists())
            script = next(path / "sample-command" for path in script_paths
                          if (path / "sample-command").is_file())
            self.assertTrue(script.stat().st_mode & 0o111)
            write_activation_script(root / "combined")
            result = subprocess.run(
                ["/bin/sh", "-c",
                 '. "$1"; "$VIEW_ROOT/bin/python" "$2"',
                 "activation-test", str(view / "activate_view.sh"), str(script)],
                check=True, text=True, capture_output=True,
            )
            self.assertEqual(result.stdout.strip(), "installed")

            pipless_root = root / "pipless"
            pipless_view = pipless_root / "view"
            subprocess.run(
                [sys.executable, "-m", "venv", "--without-pip", str(pipless_view)],
                check=True,
            )
            with patch.dict(os.environ, {"PYTHONPATH": ""}):
                with self.assertRaises(subprocess.CalledProcessError):
                    install_python(requirements, pipless_root, combined=True, installer="pip")
                pip_spec = importlib.util.find_spec("pip")
                self.assertIsNotNone(pip_spec)
                site_packages = view_python_layout(pipless_view)[0][0]
                site_packages.mkdir(parents=True, exist_ok=True)
                (site_packages / "pip").symlink_to(
                    Path(pip_spec.origin).parent, target_is_directory=True
                )
                install_python(requirements, pipless_root, combined=True, installer="pip")
            self.assertTrue((site_packages / "sample_pkg.py").is_file())

            with patch("nwstackify.cli.write_activation_script", side_effect=write_activation_script):
                install(cwd=root, install_root=root / "cli")
            result = subprocess.run(
                ["/bin/sh", "-c", '. "$1"; python -c "import sample_pkg; sample_pkg.main()"',
                 "activation-test", str(root / "cli" / "view" / "activate_view.sh")],
                check=True, text=True, capture_output=True,
            )
            self.assertEqual(result.stdout.strip(), "installed")

            uv_binary = shutil.which("uv")
            if uv_binary:
                uv_root = root / "uv"
                uv_bin = uv_root / "view" / "bin"
                uv_bin.mkdir(parents=True)
                (uv_bin / "python").symlink_to(sys.executable)
                (uv_bin / "uv").symlink_to(uv_binary)
                with patch.dict(os.environ, {"UV_OFFLINE": "1", "UV_CACHE_DIR": str(root / "uv-cache")}):
                    install_python(requirements, uv_root, combined=True)
                uv_view = uv_root / "view"
                uv_python_paths, _ = view_python_layout(uv_view)
                self.assertTrue(any(
                    (path / "sample_pkg.py").is_file()
                    for path in uv_python_paths
                ))
                self.assertFalse((uv_view / ".nwstackify-python").exists())
                uv_script = uv_bin / "sample-command"
                self.assertEqual(uv_script.read_text().splitlines()[0], f"#!{uv_bin / 'python'}")
                write_activation_script(uv_root)
                result = subprocess.run(
                    ["/bin/sh", "-c",
                     '. "$1"; "$VIEW_ROOT/bin/python" "$VIEW_ROOT/bin/sample-command"',
                     "activation-test", str(uv_view / "activate_view.sh")],
                    check=True, text=True, capture_output=True,
                )
                self.assertEqual(result.stdout.strip(), "installed")


if __name__ == "__main__":
    unittest.main()
