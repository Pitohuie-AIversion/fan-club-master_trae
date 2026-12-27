import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from build_firmware import FirmwareBuilder


class FirmwareBuildTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        builder = self.builder = FirmwareBuilder()
        builder.slave_dir = root / "slave_upgraded"
        builder.bootloader_dir = root / "slave_bootloader_upgraded"
        builder.output_dir = root / "output"
        self.expected = []
        for project in (builder.slave_dir, builder.bootloader_dir):
            build = project / "BUILD" / builder.target / builder.toolchain
            build.mkdir(parents=True)
            (build / "other.bin").write_bytes(b"stale")
            self.expected.append(build / (project.name + ".bin"))
        for mock in (
            patch.object(builder, "log"),
            patch.object(builder, "check_environment", return_value=True),
            patch("build_firmware.subprocess.run", return_value=subprocess.CompletedProcess([], 0)),
        ):
            mock.start()
            self.addCleanup(mock.stop)

    def test_missing_or_empty_images_fail_without_copying_stale_files(self):
        self.expected[0].touch()
        self.assertFalse(self.builder.build_all())
        self.assertEqual(len(self.builder.build_results), 2)
        self.assertTrue(all(not r["success"] for r in self.builder.build_results))
        self.assertFalse(self.builder.output_dir.exists())

    def test_repeated_build_only_reports_current_images(self):
        self.builder.build_all()
        for image in self.expected:
            image.write_bytes(b"new")
        self.assertTrue(self.builder.build_all())
        self.assertEqual(len(self.builder.build_results), 2)
        self.assertEqual(sorted(p.name for p in self.builder.output_dir.iterdir()),
                         sorted(p.name for p in self.expected))

    def test_copy_failure_keeps_old_firmware_and_fails_build(self):
        for image in self.expected:
            image.write_bytes(b"new")
        self.builder.output_dir.mkdir()
        target = self.builder.output_dir / self.expected[0].name
        target.write_bytes(b"prior")
        with patch("build_firmware.shutil.copy2", side_effect=OSError("disk full")):
            self.assertFalse(self.builder.build_all())
        self.assertEqual(target.read_bytes(), b"prior")
        self.assertEqual(list(self.builder.output_dir.iterdir()), [target])
        self.assertTrue(all("disk full" in r["error"] for r in self.builder.build_results))
