"""Build/installer artefacts are validated as files, on any platform.

The Windows-only parts (compiling ``LOKI-Setup.exe``, the registry PATH write,
Start Menu shortcuts) can only be executed on Windows — ``.github/workflows/
windows.yml`` does exactly that, with a silent install, a PATH smoke test and
an uninstall that must keep user data.  What can be checked everywhere is that
the packaging definitions are coherent, reference real files, never bundle
model weights, never edit a machine-wide PATH, and never delete user data
without an explicit answer.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

from loki.version import __version__

REPO = Path(__file__).resolve().parents[1]
PACKAGING = REPO / "packaging" / "windows"
WORKFLOW = REPO / ".github" / "workflows" / "windows.yml"


class PackagingFilesTests(unittest.TestCase):
    def test_expected_files_exist(self) -> None:
        for name in ("loki.spec", "loki.iss", "build.ps1", "entry_cli.py",
                     "entry_desktop.py", "version_cli.txt", "version_desktop.txt"):
            self.assertTrue((PACKAGING / name).exists(), name)

    def test_entry_points_call_the_package(self) -> None:
        desktop = (PACKAGING / "entry_desktop.py").read_text(encoding="utf-8")
        cli = (PACKAGING / "entry_cli.py").read_text(encoding="utf-8")
        self.assertIn("loki.desktop.main", desktop)
        self.assertIn("loki.cli.main", cli)
        # Freeze support is required for a frozen app that spawns engines.
        self.assertIn("freeze_support", desktop)
        self.assertIn("freeze_support", cli)

    def test_version_resources_match_the_package(self) -> None:
        major, minor, patch = (__version__.split(".") + ["0", "0"])[:3]
        expected = f"filevers=({major}, {minor}, {patch}, 0)"
        for name in ("version_cli.txt", "version_desktop.txt"):
            text = (PACKAGING / name).read_text(encoding="utf-8")
            self.assertIn(expected, text)
            self.assertIn(f"'{__version__}'", text)

    def test_icon_is_a_windows_icon(self) -> None:
        icon = REPO / "loki" / "assets" / "loki.ico"
        self.assertTrue(icon.exists())
        head = icon.read_bytes()[:4]
        self.assertEqual(head, b"\x00\x00\x01\x00", "not an .ico file")


class PyInstallerSpecTests(unittest.TestCase):
    def setUp(self) -> None:
        self.spec = (PACKAGING / "loki.spec").read_text(encoding="utf-8")

    def test_two_executables_are_built(self) -> None:
        self.assertIn('name="LOKI"', self.spec)
        self.assertIn('name="loki"', self.spec)
        self.assertIn("console=False", self.spec)  # the window has no console
        self.assertIn("console=True", self.spec)   # the CLI keeps stdout

    def test_engine_and_desktop_modules_are_included(self) -> None:
        for module in ("loki.daemon", "loki.client", "loki.desktop.qt.app", "loki.cli.main"):
            self.assertIn(module, self.spec)

    def test_web_assets_and_icons_are_bundled(self) -> None:
        self.assertIn("loki/web/static", self.spec)
        self.assertIn("loki/assets", self.spec)

    def test_no_model_weights_are_bundled(self) -> None:
        lowered = self.spec.lower()
        for pattern in (".gguf", ".safetensors", "models/", "ollama blobs"):
            self.assertNotIn(pattern, lowered)


class InnoSetupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.iss = (PACKAGING / "loki.iss").read_text(encoding="utf-8")

    def test_per_user_install(self) -> None:
        self.assertIn("PrivilegesRequired=lowest", self.iss)
        self.assertIn("DefaultDirName={localappdata}", self.iss)
        self.assertIn("ArchitecturesAllowed=x64compatible", self.iss)

    def test_start_menu_and_optional_desktop_shortcut(self) -> None:
        self.assertIn('Name: "{group}\\{#AppName}"', self.iss)
        self.assertIn("desktopicon", self.iss)
        self.assertIn("Flags: unchecked", self.iss)  # the desktop icon is opt-in

    def test_path_is_user_scope_and_opt_in(self) -> None:
        self.assertIn("HKCU", self.iss)
        self.assertNotIn("HKLM, Environment", self.iss)
        self.assertNotIn("HKLM, 'SYSTEM", self.iss)
        self.assertIn('Name: "modifypath"', self.iss)
        self.assertIn("WizardIsTaskSelected('modifypath')", self.iss)
        # The machine PATH must never be touched.
        self.assertNotIn("HKEY_LOCAL_MACHINE, 'SYSTEM\\CurrentControlSet\\Control\\Session Manager\\Environment'", self.iss)

    def test_existing_terminals_get_an_instruction(self) -> None:
        self.assertIn("Open a NEW terminal", self.iss)
        self.assertIn("docs", self.iss.lower())

    def test_uninstall_preserves_data_by_default(self) -> None:
        code = self.iss
        # The data directory is only deleted after an explicit "No".
        self.assertIn("MB_DEFBUTTON1", code)
        self.assertIn("Keep your LOKI data?", code)
        self.assertIn("DelTree(DataDir", code)
        index_question = code.index("Keep your LOKI data?")
        index_delete = code.index("DelTree(DataDir")
        self.assertLess(index_question, index_delete)
        # [UninstallDelete] must not list the data directory.
        uninstall_delete = code.split("[UninstallDelete]", 1)[1].split("[", 1)[0]
        self.assertNotIn("{localappdata}\\LOKI", uninstall_delete)
        self.assertNotIn("Delete", uninstall_delete.replace("[UninstallDelete]", ""))

    def test_uninstall_stops_the_engine_gracefully(self) -> None:
        self.assertIn("[UninstallRun]", self.iss)
        self.assertIn('Parameters: "stop"', self.iss)

    def test_installer_does_ship_docs_and_no_weights(self) -> None:
        self.assertIn("docs\\CLI.md", self.iss)
        self.assertIn("docs\\WINDOWS.md", self.iss)
        self.assertNotIn(".gguf", self.iss)
        self.assertNotIn(".safetensors", self.iss)

    def test_app_id_is_stable(self) -> None:
        match = re.search(r'#define AppId "(\{+[0-9A-Fa-f\-]+\}+)"', self.iss)
        self.assertIsNotNone(match, "AppId must be a fixed GUID so upgrades replace the app")
        self.assertEqual(match.group(1).count("-"), 4)


class BuildScriptTests(unittest.TestCase):
    def setUp(self) -> None:
        self.script = (PACKAGING / "build.ps1").read_text(encoding="utf-8")

    def test_runs_tests_before_packaging(self) -> None:
        self.assertIn("unittest discover", self.script)
        self.assertLess(self.script.index("unittest discover"), self.script.index("-m PyInstaller"))

    def test_smoke_tests_the_frozen_build(self) -> None:
        for command in ("version", "doctor", "start", "status", "stop"):
            self.assertIn(command, self.script)
        self.assertIn("loki.exe", self.script)
        self.assertIn("LOKI.exe", self.script)

    def test_reads_the_version_from_the_package(self) -> None:
        self.assertIn("loki.version", self.script)
        self.assertIn("/DAppVersion=", self.script)


class WorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.assertTrue(WORKFLOW.exists(), "the Windows workflow is missing")
        self.text = WORKFLOW.read_text(encoding="utf-8")

    def test_runs_on_windows(self) -> None:
        self.assertIn("runs-on: windows-latest", self.text)

    def test_installs_the_installer_and_verifies_it(self) -> None:
        self.assertIn("LOKI-Setup.exe", self.text)
        self.assertIn("/VERYSILENT", self.text)
        self.assertIn("unins000.exe", self.text)

    def test_checks_path_integration(self) -> None:
        self.assertIn('GetEnvironmentVariable("Path", "User")', self.text)

    def test_checks_uninstall_keeps_user_data(self) -> None:
        self.assertIn("user-marker.txt", self.text)
        self.assertIn("deleted user data without asking", self.text)

    def test_uploads_the_artifacts(self) -> None:
        self.assertIn("upload-artifact", self.text)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
