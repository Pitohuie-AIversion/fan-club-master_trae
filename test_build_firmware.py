import shutil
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

    def _published(self):
        output = self.builder.output_dir
        output.mkdir(exist_ok=True)
        paths = [output / src.name for src in self.expected]
        for path in paths:
            path.write_bytes(b"prior")
        return paths

    def _build(self, second=b"new", change_first=None):
        def run(cmd, **kwargs):
            if cmd[1] == "compile":
                if kwargs["cwd"] == self.builder.slave_dir:
                    self.expected[0].write_bytes(b"new")
                else:
                    if second is not None:
                        self.expected[1].write_bytes(second)
                    if change_first is not None:
                        self.expected[0].write_bytes(change_first)
            return subprocess.CompletedProcess(cmd, 0)

        with patch("build_firmware.subprocess.run", side_effect=run):
            return self.builder.build_all()

    def test_incomplete_build_preserves_the_published_pair(self):
        for second in (None, b""):
            with self.subTest(second=second):
                paths = self._published()
                self.assertFalse(self._build(second=second))
                self.assertEqual([p.read_bytes() for p in paths], [b"prior"] * 2)

    def test_changed_image_after_compile_is_not_published(self):
        for changed in (b"", b"bad"):
            with self.subTest(changed=changed):
                paths = self._published()
                self.assertFalse(self._build(change_first=changed))
                self.assertEqual([p.read_bytes() for p in paths], [b"prior"] * 2)

    def test_successful_incremental_build_can_reuse_cached_images(self):
        paths = self._published()
        for image in self.expected:
            image.write_bytes(b"cached")
        self.assertTrue(self.builder.build_all())
        self.assertEqual([p.read_bytes() for p in paths], [b"cached"] * 2)

    def test_rebuild_and_unchanged_incremental_build_succeed(self):
        paths = self._published()
        self.assertTrue(self._build())
        self.assertTrue(self.builder.build_all())
        self.assertEqual([p.read_bytes() for p in paths], [b"new"] * 2)
        self.assertCountEqual(self.builder.output_dir.iterdir(), paths)

    def test_second_staging_error_preserves_both_outputs(self):
        paths = self._published()
        copy = shutil.copy2

        def fail_second(src, dst):
            if src == self.expected[1]:
                raise OSError("disk full")
            return copy(src, dst)

        with patch("build_firmware.shutil.copy2", side_effect=fail_second):
            self.assertFalse(self._build())
        self.assertEqual([p.read_bytes() for p in paths], [b"prior"] * 2)
        self.assertCountEqual(self.builder.output_dir.iterdir(), paths)

    def test_second_replace_failure_rolls_back_the_first(self):
        for existed in (True, False):
            with self.subTest(existed=existed):
                paths = self._published()
                if not existed:
                    paths[0].unlink()
                replace = Path.replace

                def fail_second(src, dst):
                    if dst == paths[1]:
                        raise OSError("target locked")
                    return replace(src, dst)

                with patch.object(Path, "replace", fail_second):
                    self.assertFalse(self._build())
                self.assertEqual(paths[0].exists(), existed)
                if existed:
                    self.assertEqual(paths[0].read_bytes(), b"prior")
                self.assertEqual(paths[1].read_bytes(), b"prior")
                self.assertCountEqual(self.builder.output_dir.iterdir(),
                                      paths if existed else paths[1:])

    def test_incomplete_backup_prevents_publication(self):
        paths = self._published()
        copy = shutil.copy2

        def truncate_backup(src, dst):
            if src == paths[1]:
                return dst.write_bytes(b"")
            return copy(src, dst)

        with patch("build_firmware.shutil.copy2", side_effect=truncate_backup):
            self.assertFalse(self._build())
        self.assertEqual([p.read_bytes() for p in paths], [b"prior"] * 2)

    def test_rollback_failure_preserves_backup_for_recovery(self):
        paths = self._published()
        replace = Path.replace

        def fail_publish_and_rollback(src, dst):
            if dst == paths[1] or src.suffix == ".previous":
                raise OSError("target locked")
            return replace(src, dst)

        with patch.object(Path, "replace", fail_publish_and_rollback):
            self.assertFalse(self._build())
        backups = list(self.builder.output_dir.glob("*/" + paths[0].name + ".previous"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), b"prior")
        self.assertTrue(any(str(backups[0].parent) in call.args[0]
                            for call in self.builder.log.call_args_list))
