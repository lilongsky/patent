import hashlib
import importlib.util
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock


SCRIPT = Path(__file__).parents[1] / "scripts/prepare_ocr_staging.py"
SPEC = importlib.util.spec_from_file_location("prepare_ocr_staging", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC.loader
SPEC.loader.exec_module(MODULE)


class PrepareOcrStagingTest(unittest.TestCase):
    def test_stages_between_different_roots_and_restores_with_hash(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            worktree = root / "worktree" / "workspace" / "case"
            configured = root / "main" / "workspace"
            worktree.mkdir(parents=True)
            configured.mkdir(parents=True)
            source = worktree / "attempts/fetch_doc/attempt_002/downloads/doc.pdf"
            source.parent.mkdir(parents=True)
            source.write_bytes(b"%PDF-1.7\nsource")

            staged = MODULE.stage_input(
                worktree, "attempts/fetch_doc/attempt_002/downloads/doc.pdf",
                configured, ".ocr-staging/case/fetch_doc/attempt_002",
            )
            self.assertEqual(staged["source_sha256"], hashlib.sha256(source.read_bytes()).hexdigest())
            self.assertEqual(staged["source_sha256"], staged["staged_sha256"])
            self.assertTrue(Path(staged["staged_input_path"]).is_file())
            self.assertRegex(Path(staged["staging_relative"]).name, r"^[0-9a-f]{16}-[0-9a-f]{16}$")

            ocr_output = Path(staged["candidate_path"])
            ocr_output.write_text("# OCR success", encoding="utf-8")
            restored = MODULE.restore_output(
                configured, staged["staging_relative"], staged["candidate_relative"],
                worktree, "attempts/fetch_doc/attempt_002/artifacts/candidate.md",
            )
            self.assertEqual(restored["target_sha256"], hashlib.sha256(ocr_output.read_bytes()).hexdigest())
            self.assertEqual(
                (worktree / "attempts/fetch_doc/attempt_002/artifacts/candidate.md").read_text(),
                "# OCR success",
            )
            cleaned = MODULE.cleanup_staging(
                configured, staged["staging_relative"], staged["source_sha256"], restored["staged_sha256"],
            )
            self.assertTrue(cleaned["cleaned"])
            self.assertFalse((configured / staged["staging_relative"]).exists())

    def test_rejects_source_override_and_immutable_collision(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            worktree = root / "worktree"
            configured = root / "main"
            worktree.mkdir()
            configured.mkdir()
            source = worktree / "input.pdf"
            source.write_bytes(b"%PDF-1.7\nsource")
            with self.assertRaisesRegex(ValueError, "source_relative"):
                MODULE.stage_input(worktree, "../input.pdf", configured, "input.pdf")

            staged = MODULE.stage_input(worktree, "input.pdf", configured, ".ocr-staging")
            Path(staged["staged_input_path"]).write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "immutable destination collision"):
                MODULE.copy_immutable(source, Path(staged["staged_input_path"]), staged["source_sha256"])
            Path(staged["staged_input_path"]).write_bytes(source.read_bytes())
            MODULE.cleanup_staging(configured, staged["staging_relative"], staged["source_sha256"])

    def test_cleanup_parent_swap_does_not_delete_outside_victim(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            configured = root / "main"
            configured.mkdir()
            staging = configured / ".ocr-staging" / "0123456789abcdef-0123456789abcdef"
            staging.mkdir(parents=True)
            staged_input = staging / "input.pdf"
            staged_input.write_bytes(b"staged input")
            candidate = staging / "candidate.md"
            candidate.write_bytes(b"OCR output")
            outside = root / "outside"
            outside.mkdir()
            victim_input = outside / "input.pdf"
            victim_candidate = outside / "candidate.md"
            victim_input.write_bytes(b"outside input")
            victim_candidate.write_bytes(b"outside output")
            moved = configured / ".ocr-staging-moved"
            swapped = False
            real_unlink = MODULE.SECURITY.unlink_path

            def swap_parent(path, label="snapshot"):
                nonlocal swapped
                if not swapped:
                    swapped = True
                    staging.rename(moved)
                    staging.symlink_to(outside, target_is_directory=True)
                return real_unlink(path, label)

            try:
                with mock.patch.object(MODULE.SECURITY, "unlink_path", side_effect=swap_parent):
                    with self.assertRaisesRegex(ValueError, "parent path|untrusted symlink"):
                        MODULE.cleanup_staging(
                            configured,
                            str(staging.relative_to(configured)),
                            hashlib.sha256(staged_input.read_bytes()).hexdigest(),
                            hashlib.sha256(candidate.read_bytes()).hexdigest(),
                        )
            finally:
                if staging.is_symlink():
                    staging.unlink()
                if moved.exists():
                    moved.rename(staging)
            self.assertTrue(swapped)
            self.assertEqual(victim_input.read_bytes(), b"outside input")
            self.assertEqual(victim_candidate.read_bytes(), b"outside output")
            self.assertEqual(staged_input.read_bytes(), b"staged input")
            self.assertEqual(candidate.read_bytes(), b"OCR output")

    def test_restore_rejects_target_outside_worktree(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            configured = root / "main"
            worktree = root / "worktree"
            configured.mkdir()
            worktree.mkdir()
            staged_dir = configured / ".ocr-staging" / "0123456789abcdef-0123456789abcdef"
            staged_dir.mkdir(parents=True)
            staged = staged_dir / "candidate.md"
            staged.write_text("OCR", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "target_relative"):
                MODULE.restore_output(
                    configured, str(staged_dir.relative_to(configured)),
                    str(staged.relative_to(configured)), worktree, "../outside.md",
                )

    def test_copy_immutable_race_keeps_different_competitor(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.txt"
            destination = root / "destination.txt"
            source.write_text("source", encoding="utf-8")
            expected = hashlib.sha256(source.read_bytes()).hexdigest()

            def competing_link(temporary, target, *args, **kwargs):
                destination.write_text("competitor", encoding="utf-8")
                raise FileExistsError

            with mock.patch.object(MODULE.SECURITY.os, "link", side_effect=competing_link):
                with self.assertRaisesRegex(ValueError, "immutable destination collision"):
                    MODULE.copy_immutable(source, destination, expected)
            self.assertEqual(destination.read_text(encoding="utf-8"), "competitor")
            self.assertEqual(list(root.glob(".*.tmp")), [])

    def test_copy_immutable_race_accepts_same_bytes_competitor(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.txt"
            destination = root / "destination.txt"
            source.write_text("source", encoding="utf-8")
            expected = hashlib.sha256(source.read_bytes()).hexdigest()

            def competing_link(temporary, target, *args, **kwargs):
                destination.write_bytes(source.read_bytes())
                raise FileExistsError

            with mock.patch.object(MODULE.SECURITY.os, "link", side_effect=competing_link):
                MODULE.copy_immutable(source, destination, expected)
            self.assertEqual(destination.read_bytes(), source.read_bytes())

    def test_copy_immutable_rejects_hardlinked_destination(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.txt"
            destination = root / "destination.txt"
            alias = root / "destination-alias.txt"
            source.write_text("source", encoding="utf-8")
            alias.write_bytes(source.read_bytes())
            os.link(alias, destination)
            try:
                with self.assertRaisesRegex(ValueError, "unique regular file"):
                    MODULE.copy_immutable(source, destination, hashlib.sha256(source.read_bytes()).hexdigest())
            finally:
                destination.unlink()
                alias.unlink()

    def test_copy_parent_rename_to_symlink_stays_on_open_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.txt"
            parent = root / "target"
            destination = parent / "copy.txt"
            outside = root / "outside"
            source.write_text("source", encoding="utf-8")
            parent.mkdir()
            outside.mkdir()
            moved = root / "target-moved"
            real_new_temp = MODULE.SECURITY._new_temp
            raced = False

            def replace_parent_then_open(parent_fd, prefix, suffix):
                nonlocal raced
                if not raced:
                    raced = True
                    parent.rename(moved)
                    parent.symlink_to(outside, target_is_directory=True)
                return real_new_temp(parent_fd, prefix, suffix)

            try:
                with mock.patch.object(MODULE.SECURITY, "_new_temp", side_effect=replace_parent_then_open):
                    MODULE.copy_immutable(source, destination, hashlib.sha256(source.read_bytes()).hexdigest())
                self.assertTrue(raced)
                self.assertEqual((moved / "copy.txt").read_text(encoding="utf-8"), "source")
                self.assertFalse((outside / "copy.txt").exists())
            finally:
                parent.unlink()
                moved.rename(parent)


if __name__ == "__main__":
    unittest.main()
