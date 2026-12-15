import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import call, patch

from nwstackify.cli import main
from nwstackify.update import (
    TARGETS,
    create_backup,
    stage_environment,
    update_manifest,
    update_spack_ref,
)

SPACK_SHA = "a" * 40
PACKAGES_SHA = "b" * 40
DEFAULT_URL = "https://github.com/spack/spack-packages.git"


class UpdateTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.manifest = Path(self.directory.name) / "spack.yaml"
        self.calls = []
        self.manifest_during_calls = []
        self.urls = []
        self.builtin = {"git": DEFAULT_URL}
        self.fail_on = None
        self.fetched = []
        for name, replacement in (
            ("fetch_spack", lambda root, url, ref, **kwargs: self.fetched.append((url, ref))),
            ("run_spack", self.fake_spack),
        ):
            patcher = patch(f"nwstackify.update.{name}", replacement)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch("builtins.print")
        patcher.start()
        self.addCleanup(patcher.stop)

    def fake_spack(self, spack_root, environment_dir, *args):
        self.calls.append(args)
        self.manifest_during_calls.append(self.manifest.read_text())
        if args[:2] == ("config", "get"):
            return json.dumps({"repos": {"builtin": self.builtin}})
        if args[1] == self.fail_on:
            raise RuntimeError("boom")
        return ""

    def resolve(self, url):
        self.urls.append(url)
        return PACKAGES_SHA if "packages" in url else SPACK_SHA

    def update(self, text, targets=TARGETS):
        self.manifest.write_text(text)
        return update_manifest(self.manifest, targets, self.resolve)

    def test_updates_spack_ref_and_runs_spack_config(self):
        original = "# a spack-ref: old\nspack:\n  specs: []\n"
        backup = self.update(original)
        self.assertEqual(self.manifest.read_text(), original.replace("old", SPACK_SHA))
        self.assertEqual(backup.read_text(), original)
        self.assertEqual(self.manifest_during_calls, [original] * len(self.calls))
        self.assertEqual(
            self.calls[1:],
            [
                ("config", "add", f"repos:builtin:commit:{PACKAGES_SHA}"),
                ("config", "rm", "repos:builtin:tag"),
            ],
        )

    def test_uses_repository_urls_from_the_manifest(self):
        self.builtin = {"git": "https://example.org/my-packages.git"}
        self.update("# x spack-url: https://example.org/myspack\nspack:\n  specs: []\n")
        self.assertEqual(
            self.urls, ["https://example.org/myspack", "https://example.org/my-packages.git"]
        )

    def test_spack_only_edits_the_ref_without_running_spack(self):
        original = "# a spack-ref: old\nspack:\n  repos:\n    builtin:\n      branch: x\n"
        self.update(original, ("spack",))
        self.assertEqual(self.manifest.read_text(), original.replace("old", SPACK_SHA))
        self.assertEqual((self.calls, self.fetched), ([], []))
        self.assertEqual(self.urls, ["https://github.com/spack/spack"])

    def test_packages_only_keeps_spack_ref_and_uses_the_pinned_spack(self):
        original = "# a spack-ref: pinned\nspack:\n  specs: []\n"
        self.update(original, ("packages",))
        self.assertEqual(self.manifest.read_text(), original)
        self.assertEqual(self.fetched, [("https://github.com/spack/spack", "pinned")])
        self.assertEqual(self.urls, [DEFAULT_URL])
        self.assertEqual(self.calls[1][:2], ("config", "add"))

    def test_rejects_unknown_target(self):
        with self.assertRaisesRegex(ValueError, "unknown update target: nope"):
            self.update("spack:\n", ("nope",))

    def test_current_manifest_is_left_alone_without_backup(self):
        self.builtin = {"git": DEFAULT_URL, "commit": PACKAGES_SHA}
        original = f"# spack-ref: {SPACK_SHA}\nspack:\n  specs: []\n"
        self.assertIsNone(self.update(original))
        self.assertEqual(self.manifest.read_text(), original)
        self.assertEqual(list(Path(self.directory.name).iterdir()), [self.manifest])
        self.assertEqual(len(self.calls), 1)

    def test_failure_restores_manifest_and_removes_backup(self):
        self.fail_on = "rm"
        original = "spack:\n  specs: []\n"
        with self.assertRaises(RuntimeError):
            self.update(original)
        self.assertEqual(self.manifest.read_text(), original)
        self.assertEqual(list(Path(self.directory.name).iterdir()), [self.manifest])

    def test_staged_environment_keeps_relative_includes_resolvable(self):
        root = Path(self.directory.name)
        self.manifest.write_text("original")
        (root / "extra.yaml").write_text("extra")
        (root / ".spack-env").mkdir()
        staged = stage_environment(self.manifest, root / "stage", "edited")
        self.assertEqual(staged.read_text(), "edited")
        self.assertEqual((staged.parent / "extra.yaml").read_text(), "extra")
        self.assertFalse((staged.parent / ".spack-env").exists())
        self.assertEqual(self.manifest.read_text(), "original")

    def test_spack_ref_is_replaced_or_added(self):
        self.assertEqual(update_spack_ref("# spack-ref: x\na\n", "c1"), "# spack-ref: c1\na\n")
        self.assertEqual(update_spack_ref("a\r\n", "c1"), "# spack-ref: c1\r\na\r\n")

    def test_backup_never_overwrites(self):
        self.manifest.write_text("new")
        (self.manifest.parent / "spack.yaml.bak").write_text("old")
        (self.manifest.parent / "spack.yaml.bak.1").write_text("older")
        backup = create_backup(self.manifest)
        self.assertEqual(backup.name, "spack.yaml.bak.2")
        self.assertEqual(backup.read_text(), "new")
        self.assertEqual((self.manifest.parent / "spack.yaml.bak").read_text(), "old")
        self.assertEqual((self.manifest.parent / "spack.yaml.bak.1").read_text(), "older")

    def test_cli_option_updates_instead_of_installing(self):
        with patch("nwstackify.cli.find_manifest", return_value=Path("spack.yaml")), \
                patch("nwstackify.cli.update_manifest") as update, \
                patch("nwstackify.cli.install") as install:
            self.assertEqual(main(["--update"]), 0)
            self.assertEqual(main(["-u", "packages"]), 0)
        self.assertEqual(
            update.call_args_list,
            [
                call(Path("spack.yaml"), ("spack", "packages")),
                call(Path("spack.yaml"), ("packages",)),
            ],
        )
        install.assert_not_called()


if __name__ == "__main__":
    unittest.main()
