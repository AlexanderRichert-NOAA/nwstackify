import json
import subprocess
import sys
import sysconfig
import tempfile
import unittest
from pathlib import Path

from nwstackify.activation import write_activation_script


class ActivationTests(unittest.TestCase):
    def test_sourcing_sets_view_paths_and_preserves_existing_values(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            install_root = Path(temporary_directory) / "stack 'quoted' $HOME"
            view = install_root / "view"
            (view / "bin").mkdir(parents=True)
            (view / "bin" / "python").symlink_to(sys.executable)
            version = f"{sys.version_info.major}.{sys.version_info.minor}"
            for library in ("lib", "lib64"):
                (view / library / f"python{version}" / "site-packages").mkdir(parents=True)
            (view / "lib" / "python2.7" / "site-packages").mkdir(parents=True)
            write_activation_script(install_root)
            keys = [
                "VIEW_ROOT", "PATH", "LD_LIBRARY_PATH", "CMAKE_PREFIX_PATH",
                "PKG_CONFIG_PATH", "MANPATH", "PYTHONPATH",
            ]
            env = {
                "PATH": "/usr/bin:/bin",
                "LD_LIBRARY_PATH": "/old/lib",
                "CMAKE_PREFIX_PATH": "/old/cmake",
                "PKG_CONFIG_PATH": "/old/pkgconfig",
                "MANPATH": "/old/man",
                "PYTHONPATH": "/old/python",
            }
            configured = sysconfig.get_paths(vars={"base": str(view), "platbase": str(view)})
            python_paths = list(dict.fromkeys([
                configured["purelib"], configured["platlib"],
                f"{view}/lib/python{version}/site-packages",
                f"{view}/lib/python{version}/dist-packages",
                f"{view}/lib64/python{version}/site-packages",
                f"{view}/lib64/python{version}/dist-packages",
            ]))
            executable_paths = list(dict.fromkeys([f"{view}/bin", configured["scripts"]]))
            python_code = f"import json, os; print(json.dumps({{k: os.environ[k] for k in {keys!r}}}))"
            for shell in ("/bin/sh", "/bin/bash"):
                with self.subTest(shell=shell):
                    result = subprocess.run(
                        [shell, "-c", '. "$1"; "$2" -c "$3"', "activation-test",
                         str(view / "activate_view.sh"), sys.executable, python_code],
                        env=env, check=True, text=True, capture_output=True,
                    )
                    actual = json.loads(result.stdout)
                    self.assertEqual(actual["VIEW_ROOT"], str(view))
                    self.assertEqual(actual["PATH"], ":".join([*executable_paths, "/usr/bin", "/bin"]))
                    self.assertEqual(actual["LD_LIBRARY_PATH"], f"{view}/lib:{view}/lib64:/old/lib")
                    self.assertEqual(actual["CMAKE_PREFIX_PATH"], f"{view}:/old/cmake")
                    self.assertEqual(
                        actual["PKG_CONFIG_PATH"],
                        f"{view}/lib/pkgconfig:{view}/lib64/pkgconfig:{view}/share/pkgconfig:/old/pkgconfig",
                    )
                    self.assertEqual(actual["MANPATH"], f"{view}/share/man:/old/man")
                    self.assertEqual(
                        actual["PYTHONPATH"],
                        ":".join([*python_paths, "/old/python"]),
                    )

    def test_missing_python_and_unset_manpath(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            view = root / "view"
            view.mkdir()
            write_activation_script(root)
            result = subprocess.run(
                ["/bin/sh", "-c", '. "$1"; printf "%s\\n%s\\n" "$PYTHONPATH" "$MANPATH"',
                 "activation-test", str(view / "activate_view.sh")],
                env={"PATH": "/usr/bin:/bin"}, check=True, text=True, capture_output=True,
            )
            self.assertEqual(result.stdout.splitlines(), [
                "", f"{view}/share/man:",
            ])
            self.assertEqual(result.stderr, "")

    def test_refuses_to_overwrite_unrelated_files_or_symlinks(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            view = root / "view"
            view.mkdir()
            script = view / "activate_view.sh"
            script.write_text("custom\n")
            with self.assertRaises(FileExistsError):
                write_activation_script(root)
            self.assertEqual(script.read_text(), "custom\n")
            script.unlink()
            target = root / "target"
            target.write_text("untouched\n")
            script.symlink_to(target)
            with self.assertRaises(FileExistsError):
                write_activation_script(root)
            self.assertEqual(target.read_text(), "untouched\n")

    def test_view_root_is_stable_when_view_is_a_symlink(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            (root / "real-view").mkdir()
            (root / "view").symlink_to(root / "real-view", target_is_directory=True)
            write_activation_script(root)
            result = subprocess.run(
                ["/bin/sh", "-c", '. "$1"; printf "%s" "$VIEW_ROOT"',
                 "activation-test", str(root / "view" / "activate_view.sh")],
                env={"PATH": "/usr/bin:/bin"}, check=True, text=True, capture_output=True,
            )
            self.assertEqual(result.stdout, str(root / "view"))


if __name__ == "__main__":
    unittest.main()
