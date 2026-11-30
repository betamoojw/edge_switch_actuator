"""Web UI and release build contracts, using stub npm and esptool commands."""

import hashlib
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from release_artifacts import build_identity, package_release
from web_ui import BUNDLE, input_fingerprints, prepare_web_ui, verify_deployed_bundle, verify_web_ui


def build_stub(interface, *args):
    if args == ("run", "build"):
        build = interface / "build"
        bundle = build / BUNDLE
        bundle.parent.mkdir(parents=True)
        bundle.write_text(input_fingerprints(interface.parent)[1], encoding="utf-8")
        (build / "index.html").write_text("<html></html>", encoding="utf-8")


class WebUITests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="web ui tests ")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.interface = self.root / "interface"
        self.header = self.root / "lib/framework/WWWData.h"
        self.write_input("src/app.ts")
        self.write_input("package.json")
        self.npm = self.enterContext(patch("web_ui.run_npm", side_effect=build_stub))

    def write_input(self, name, content="old"):
        path = self.interface / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def test_content_names_and_deletion_invalidate_only_the_relevant_stage(self):
        prepare_web_ui(self.root, True)
        with patch("web_ui.gzip_bytes", side_effect=AssertionError("unexpected recompression")):
            prepare_web_ui(self.root, True)
        self.assertEqual(self.npm.call_count, 2)

        for name, installs in (
            ("src/app.ts", False), ("static/logo.svg", False), ("vite.config.ts", False),
            ("svelte.config.js", False), ("package-lock.json", True), ("vendor/local/index.js", True),
            ("../docs/actuator-modbus-map.md", False),
        ):
            with self.subTest(name=name):
                self.write_input(name, "new")
                previous = [call.args[1:] for call in self.npm.call_args_list]
                prepare_web_ui(self.root, True)
                commands = [call.args[1:] for call in self.npm.call_args_list]
                self.assertEqual(commands[len(previous):], ([("ci",)] if installs else []) + [("run", "build")])

        path = self.interface / "static/logo.svg"
        stat = path.stat()
        path.write_text("old", encoding="utf-8")
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        self.npm.reset_mock()
        proof = prepare_web_ui(self.root, True)
        path.unlink()
        self.assertNotEqual(proof, prepare_web_ui(self.root, True))
        self.assertEqual([call.args[1:] for call in self.npm.call_args_list], [("run", "build")] * 2)

    def test_generated_output_damage_recovers_in_both_modes(self):
        prepare_web_ui(self.root, True)
        header_bytes = self.header.read_bytes()
        self.header.write_bytes(b"corrupt")
        with self.assertRaisesRegex(RuntimeError, "stale or damaged"):
            verify_web_ui(self.root, True)
        prepare_web_ui(self.root, True)
        self.assertEqual(self.header.read_bytes(), header_bytes)
        verify_deployed_bundle(self.root, True)

        prepare_web_ui(self.root, False)
        littlefs = self.root / "data/www"
        (littlefs / "index.html.gz").unlink()
        (littlefs / "old.js.gz").write_bytes(b"stale")
        self.assertEqual(self.npm.call_count, 2)
        prepare_web_ui(self.root, False)
        self.assertFalse((littlefs / "old.js.gz").exists())
        verify_deployed_bundle(self.root, False)
        self.assertEqual(self.npm.call_count, 2)

        (self.interface / "build" / BUNDLE).write_bytes(b"corrupt")
        prepare_web_ui(self.root, True)
        self.assertEqual(self.npm.call_args.args[1:], ("run", "build"))
        self.assertEqual(self.npm.call_count, 3)
        verify_deployed_bundle(self.root, True)

    def test_npm_failures_do_not_certify_old_outputs_or_skip_required_retry(self):
        prepare_web_ui(self.root, True)
        for command, changed_file in (("ci", "package-lock.json"), ("run", "src/app.ts")):
            with self.subTest(command=command):
                self.write_input(changed_file, "changed")
                with patch("web_ui.run_npm", side_effect=subprocess.CalledProcessError(1, command)) as npm:
                    with self.assertRaises(subprocess.CalledProcessError):
                        prepare_web_ui(self.root, True)
                    self.assertEqual(npm.call_args.args[1], command)
                self.assertTrue(self.header.is_file())
                with self.assertRaisesRegex(RuntimeError, "stale or damaged"):
                    verify_web_ui(self.root, True)
                self.npm.reset_mock()
                prepare_web_ui(self.root, True)
                self.assertEqual(self.npm.call_args_list[0].args[1], command)
                verify_web_ui(self.root, True)

    def test_failed_compression_keeps_old_header_but_does_not_certify_it(self):
        prepare_web_ui(self.root, True)
        before = self.header.read_bytes()
        self.write_input("src/app.ts", "changed")
        with patch("web_ui.gzip_bytes", side_effect=OSError("compression failed")):
            with self.assertRaisesRegex(OSError, "compression failed"):
                prepare_web_ui(self.root, True)
        self.assertEqual(self.header.read_bytes(), before)
        with self.assertRaisesRegex(RuntimeError, "stale or damaged"):
            verify_web_ui(self.root, True)
        prepare_web_ui(self.root, True)
        verify_deployed_bundle(self.root, True)
        self.assertEqual(self.npm.call_count, 3)

    def test_build_that_produces_no_bundle_cannot_reuse_previous_build_directory(self):
        prepare_web_ui(self.root, True)
        self.write_input("src/app.ts", "changed")
        with patch("web_ui.run_npm", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "did not generate"):
                prepare_web_ui(self.root, True)
        with self.assertRaisesRegex(RuntimeError, "stale or damaged"):
            verify_web_ui(self.root, True)

    def test_build_that_produces_empty_entry_files_preserves_previous_resources(self):
        for name, embed, deployed in (
            ("index.html", True, self.header),
            (BUNDLE, False, self.root / "data/www" / (BUNDLE + ".gz")),
        ):
            with self.subTest(name=name):
                prepare_web_ui(self.root, embed)
                previous = deployed.read_bytes()
                self.write_input("src/app.ts", name)

                def build_with_empty_file(interface, *args):
                    build_stub(interface, *args)
                    if args == ("run", "build"):
                        (interface / "build" / name).write_bytes(b"")

                with patch("web_ui.run_npm", side_effect=build_with_empty_file):
                    with self.assertRaisesRegex(RuntimeError, "did not generate nonempty"):
                        prepare_web_ui(self.root, embed)
                self.assertEqual(deployed.read_bytes(), previous)
                with self.assertRaisesRegex(RuntimeError, "stale or damaged"):
                    verify_web_ui(self.root, embed)
                prepare_web_ui(self.root, embed)
                verify_deployed_bundle(self.root, embed)


class BuildEnvironment(dict):
    def __init__(self, root):
        super().__init__(BUILD_FLAGS=[], PIOENV="waveshare-relay-6ch")
        self.root = root
        self.defines = [["APP_VERSION", '\\"0.6.3-beta.1\\"'], ("APP_NAME", '"ESP32-Sveltekit"')]
        self.board = {"build.mcu": "esp32s3", "upload.flash_size": "8MB", "build.flash_mode": "qio"}
        self["FLASH_EXTRA_IMAGES"] = [("0x0", str(root / "boot loader.bin"))]

    def ParseFlags(self, flags):
        return {"CPPDEFINES": self.defines}

    def BoardConfig(self):
        return self.board

    def Flatten(self, items):
        return [value for item in items for value in item]

    def subst(self, value):
        replacements = {
            "$PROJECT_DIR": str(self.root), "$BUILD_DIR": str(self.root / "build input"),
            "${PROGNAME}": "firmware", "$PYTHONEXE": "C:/Python tools/python.exe",
            "$OBJCOPY": "C:/ESP tools/esptool.py", "$ESP32_APP_OFFSET": "0x10000",
        }
        for key, replacement in replacements.items():
            value = value.replace(key, replacement)
        return value


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="release tests ")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.env = BuildEnvironment(self.root)
        inputs = self.root / "build input"
        inputs.mkdir()
        (inputs / "firmware.bin").write_bytes(b"synthetic OTA image")
        (inputs / "firmware.elf").write_bytes(b"synthetic debug symbols")
        self.stem = "edge_switch_actuator_waveshare-relay-6ch_0.6.3-beta.1"
        interface = self.root / "interface"
        interface.mkdir()
        (interface / "package.json").write_text("{}", encoding="utf-8")
        self.enterContext(patch("web_ui.run_npm", side_effect=build_stub))
        self.env["WEB_UI_PROOF"] = prepare_web_ui(self.root, True)

    def merge(self, command, **kwargs):
        self.assertTrue(kwargs["check"])
        self.assertEqual(kwargs["cwd"], str(self.root))
        self.assertEqual(command[0], "C:/Python tools/python.exe")
        self.assertIn(str(self.root / "boot loader.bin"), command)
        self.assertEqual(command[-2], "0x10000")
        self.assertEqual(Path(command[-1]), self.root / "build input/firmware.bin")
        self.assertEqual(command[command.index("--flash-mode") + 1], "dio")
        Path(command[command.index("-o") + 1]).write_bytes(b"synthetic merged image")

    def test_project_board_version_outputs_match_current_build_and_recover_deleted_export(self):
        with patch("release_artifacts.subprocess.run", side_effect=self.merge):
            package_release([], [], self.env)
            output = self.root / "buildRelease"
            self.assertEqual({p.name for p in output.iterdir()}, {
                f"{self.stem}_ota.bin", f"{self.stem}_ota.md5",
                f"{self.stem}_webflash.bin", f"{self.stem}.elf",
            })
            ota = output / f"{self.stem}_ota.bin"
            self.assertEqual(ota.read_bytes(), b"synthetic OTA image")
            self.assertEqual((output / f"{self.stem}.elf").read_bytes(), b"synthetic debug symbols")
            self.assertEqual((output / f"{self.stem}_ota.md5").read_text(), hashlib.md5(ota.read_bytes()).hexdigest())
            ota.unlink()
            package_release([], [], self.env)
            self.assertTrue(ota.exists())

    def test_failed_merge_preserves_previous_release_and_cleans_staging(self):
        with patch("release_artifacts.subprocess.run", side_effect=self.merge):
            package_release([], [], self.env)
        output = self.root / "buildRelease"
        before = {p.name: p.read_bytes() for p in output.iterdir()}
        (self.root / "build input/firmware.bin").write_bytes(b"new firmware")
        with patch("release_artifacts.subprocess.run", side_effect=subprocess.CalledProcessError(1, "esptool")):
            with self.assertRaises(subprocess.CalledProcessError):
                package_release([], [], self.env)
        self.assertEqual(before, {p.name: p.read_bytes() for p in output.iterdir()})

    def test_environment_outputs_do_not_collide(self):
        with patch("release_artifacts.subprocess.run", side_effect=self.merge):
            package_release([], [], self.env)
            self.env["PIOENV"] = "esp32-s3-devkitc-1"
            package_release([], [], self.env)
        self.assertEqual(len(list((self.root / "buildRelease").iterdir())), 8)

    def test_ui_changed_during_merge_preserves_previous_release(self):
        with patch("release_artifacts.subprocess.run", side_effect=self.merge):
            package_release([], [], self.env)
        output = self.root / "buildRelease"
        before = {p.name: p.read_bytes() for p in output.iterdir()}
        (self.root / "build input/firmware.bin").write_bytes(b"new firmware")

        def merge_and_change_ui(command, **kwargs):
            self.merge(command, **kwargs)
            (self.root / "interface/vite.config.ts").write_text("changed", encoding="utf-8")

        with patch("release_artifacts.subprocess.run", side_effect=merge_and_change_ui):
            with self.assertRaisesRegex(RuntimeError, "stale or damaged"):
                package_release([], [], self.env)
        self.assertEqual(before, {p.name: p.read_bytes() for p in output.iterdir()})

    def test_release_refuses_missing_or_changed_prebuild_proof_before_replacing_exports(self):
        project = self.root / "buildRelease"
        with patch("release_artifacts.subprocess.run", side_effect=self.merge):
            package_release([], [], self.env)
        before = {p.name: p.read_bytes() for p in project.iterdir()}
        del self.env["WEB_UI_PROOF"]
        with self.assertRaisesRegex(RuntimeError, "pre-build hook"):
            package_release([], [], self.env)
        self.env["WEB_UI_PROOF"] = prepare_web_ui(self.root, True)
        (self.root / "interface/vite.config.ts").write_text("changed", encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "stale or damaged"):
            package_release([], [], self.env)
        prepare_web_ui(self.root, True)
        with self.assertRaisesRegex(RuntimeError, "stale or damaged"):
            package_release([], [], self.env)
        self.assertEqual(before, {p.name: p.read_bytes() for p in project.iterdir()})

    def test_missing_or_unsafe_version_is_rejected(self):
        for defines in ([], [["APP_VERSION", '"../escape"'], ["APP_NAME", "app"]]):
            self.env.defines = defines
            with self.assertRaises(ValueError):
                build_identity(self.env)


if __name__ == "__main__":
    unittest.main()
