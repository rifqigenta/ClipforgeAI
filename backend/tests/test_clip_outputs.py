import asyncio
import json
import os
import stat
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

from fastapi import HTTPException
from fastapi.testclient import TestClient

import app.main as main
from app.services.clip_storage import (
    ClipOutputBusy,
    ClipOutputNotFound,
    ClipOutputStore,
    ClipStorageUnavailable,
    InvalidClipFilename,
    OWNERSHIP_KEY_NAME,
    MAX_OWNERSHIP_SIDECAR_BYTES,
    RETENTION_ENVIRONMENT_VARIABLE,
)
from app.services.job_manager import InProcessJobManager


def write_managed_clip(store, filename, content=b"fake mp4 bytes"):
    with store.writing(filename) as path:
        path.write_bytes(content)
    return path


def set_clip_mtime(store, path, timestamp):
    os.utime(path, (timestamp, timestamp))
    sidecar = path.parent / store.ownership_filename(path.name)
    record = json.loads(sidecar.read_text(encoding="utf-8"))
    info = path.stat()
    record.update(
        size_bytes=info.st_size,
        mtime_ns=info.st_mtime_ns,
        device=info.st_dev,
        file_id=info.st_ino,
    )
    record["signature"] = store._sign_record(path.parent, record)
    sidecar.write_text(json.dumps(record), encoding="utf-8")


def collect_asgi_response(response):
    async def run():
        events = []
        request_sent = False

        async def receive():
            nonlocal request_sent
            if not request_sent:
                request_sent = True
                return {"type": "http.request", "body": b"", "more_body": False}
            await asyncio.Event().wait()

        async def send(event):
            events.append(event)

        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/clips/test",
            "raw_path": b"/clips/test",
            "query_string": b"",
            "headers": [],
            "server": ("test", 80),
            "client": ("test", 1234),
        }
        await response(scope, receive, send)
        status = next(event["status"] for event in events if event["type"] == "http.response.start")
        headers = {
            key.decode("latin1").lower(): value.decode("latin1")
            for event in events
            if event["type"] == "http.response.start"
            for key, value in event["headers"]
        }
        body = b"".join(
            event.get("body", b"")
            for event in events
            if event["type"] == "http.response.body"
        )
        return status, headers, body

    return asyncio.run(run())


class ClipOutputStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name) / "clips"
        self.store = ClipOutputStore(self.root)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_missing_output_directory_lists_empty_without_creating_it(self):
        result = self.store.list_clips()
        self.assertEqual(result, {"clips": [], "total": 0, "limit": 100, "offset": 0})
        self.assertFalse(self.root.exists())

    def test_listing_sorts_newest_first_and_paginates(self):
        older = write_managed_clip(self.store, "00000000000000000000000000000001.mp4", b"old")
        time.sleep(0.02)
        newest = write_managed_clip(self.store, "00000000000000000000000000000002.mp4", b"newest")
        time.sleep(0.02)
        middle = write_managed_clip(self.store, "00000000000000000000000000000003.mp4", b"middle")

        result = self.store.list_clips(limit=2, offset=0)
        self.assertEqual([clip["filename"] for clip in result["clips"]], [middle.name, newest.name])
        self.assertEqual(result["total"], 3)
        self.assertEqual(result["clips"][0]["size_bytes"], 6)
        self.assertEqual(result["clips"][0]["media_type"], "video/mp4")
        self.assertTrue(result["clips"][0]["created_at"].endswith("+00:00"))
        self.assertEqual(
            [clip["filename"] for clip in self.store.list_clips(limit=2, offset=2)["clips"]],
            [older.name],
        )

    def test_invalid_names_and_missing_clips_are_rejected(self):
        for filename in ("../secret.mp4", r"C:\secret.mp4", "nested/name.mp4", "bad.mp4"):
            with self.subTest(filename=filename):
                with self.assertRaises(InvalidClipFilename):
                    self.store.open_for_read(filename)
                with self.assertRaises(InvalidClipFilename):
                    self.store.delete(filename)
        with self.assertRaises(ClipOutputNotFound):
            self.store.open_for_read("000000000000000000000000deadbeef.mp4")

    def test_matching_pattern_user_and_legacy_files_are_not_adopted(self):
        user_file = self.root / "1234567890abcdef1234567890abcdef.mp4"
        legacy_file = self.root / "deadbeef.mp4"
        user_file.parent.mkdir(parents=True)
        user_file.write_bytes(b"user file")
        legacy_file.write_bytes(b"legacy file")
        old_time = time.time() - 10 * 24 * 60 * 60
        os.utime(user_file, (old_time, old_time))
        os.utime(legacy_file, (old_time, old_time))

        self.assertEqual(self.store.list_clips()["total"], 0)
        with self.assertRaises(ClipOutputNotFound):
            self.store.open_for_read(user_file.name)
        with self.assertRaises(ClipOutputNotFound):
            self.store.delete(user_file.name)
        self.assertEqual(self.store.cleanup(1), 0)
        self.assertTrue(user_file.exists())
        self.assertTrue(legacy_file.exists())

    def test_malformed_missing_and_inconsistent_ownership_records_fail_closed(self):
        missing = self.root / "11111111111111111111111111111111.mp4"
        missing.parent.mkdir(parents=True)
        missing.write_bytes(b"no record")
        malformed = write_managed_clip(self.store, "22222222222222222222222222222222.mp4")
        inconsistent = write_managed_clip(self.store, "33333333333333333333333333333333.mp4")
        (self.root / self.store.ownership_filename(malformed.name)).write_text("{bad", encoding="utf-8")
        inconsistent.write_bytes(b"changed size")

        self.assertEqual(self.store.list_clips()["total"], 0)
        for path in (missing, malformed, inconsistent):
            with self.assertRaises(ClipOutputNotFound):
                self.store.open_for_read(path.name)
            with self.assertRaises(ClipOutputNotFound):
                self.store.delete(path.name)
        self.assertEqual(self.store.cleanup(1), 0)

    def test_ownership_sidecar_at_size_limit_is_accepted(self):
        path = write_managed_clip(self.store, "12121212121212121212121212121212.mp4")
        sidecar = self.root / self.store.ownership_filename(path.name)
        contents = sidecar.read_bytes()
        self.assertLessEqual(len(contents), MAX_OWNERSHIP_SIDECAR_BYTES)
        sidecar.write_bytes(contents + b" " * (MAX_OWNERSHIP_SIDECAR_BYTES - len(contents)))

        self.assertEqual(sidecar.stat().st_size, MAX_OWNERSHIP_SIDECAR_BYTES)
        self.assertTrue(self.store.contains(path.name))
        self.assertEqual(self.store.list_clips()["total"], 1)
        handle = self.store.open_for_read(path.name)
        handle.close()

    def test_oversized_sidecar_fails_closed_for_all_ownership_checks(self):
        path = write_managed_clip(self.store, "13131313131313131313131313131313.mp4")
        old_time = time.time() - 10 * 24 * 60 * 60
        set_clip_mtime(self.store, path, old_time)
        sidecar = self.root / self.store.ownership_filename(path.name)
        with sidecar.open("ab") as output:
            output.write(b" " * (MAX_OWNERSHIP_SIDECAR_BYTES + 1))

        self.assertGreater(sidecar.stat().st_size, MAX_OWNERSHIP_SIDECAR_BYTES)
        self.assertFalse(self.store.contains(path.name))
        self.assertEqual(self.store.list_clips()["total"], 0)
        with self.assertRaises(ClipOutputNotFound):
            self.store.open_for_read(path.name)
        with self.assertRaises(ClipOutputNotFound):
            self.store.delete(path.name)
        self.assertEqual(self.store.cleanup(1), 0)
        self.assertTrue(path.exists())

    def test_ownership_persists_across_store_instances(self):
        path = write_managed_clip(self.store, "44444444444444444444444444444444.mp4")
        restarted_store = ClipOutputStore(self.root)
        self.assertTrue(restarted_store.contains(path.name))
        self.assertEqual(restarted_store.list_clips()["total"], 1)
        record = json.loads((self.root / self.store.ownership_filename(path.name)).read_text())
        self.assertRegex(record["signature"], r"^[0-9a-f]{64}$")
        self.assertTrue((self.root.parent / OWNERSHIP_KEY_NAME).is_file())
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE((self.root.parent / OWNERSHIP_KEY_NAME).stat().st_mode) & 0o077, 0)

    def test_forged_and_modified_signed_sidecars_fail_closed(self):
        self.root.mkdir(parents=True)
        self.store._load_or_create_key(self.root)
        forged_name = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.mp4"
        forged_file = self.root / forged_name
        forged_file.parent.mkdir(parents=True, exist_ok=True)
        forged_file.write_bytes(b"user output")
        old_time = time.time() - 10 * 24 * 60 * 60
        os.utime(forged_file, (old_time, old_time))
        forged_info = forged_file.stat()
        forged_record = {
            "schema_version": 2,
            "filename": forged_name,
            "size_bytes": forged_info.st_size,
            "mtime_ns": forged_info.st_mtime_ns,
            "device": forged_info.st_dev,
            "file_id": forged_info.st_ino,
            "signature": "0" * 64,
        }
        (self.root / self.store.ownership_filename(forged_name)).write_text(
            json.dumps(forged_record), encoding="utf-8"
        )

        modified = write_managed_clip(self.store, "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb.mp4")
        set_clip_mtime(self.store, modified, old_time)
        modified_record_path = self.root / self.store.ownership_filename(modified.name)
        modified_record = json.loads(modified_record_path.read_text(encoding="utf-8"))
        modified_record["size_bytes"] += 1
        modified_record_path.write_text(json.dumps(modified_record), encoding="utf-8")

        self.assertEqual(self.store.list_clips()["total"], 0)
        for filename in (forged_name, modified.name):
            with self.assertRaises(ClipOutputNotFound):
                self.store.open_for_read(filename)
            with self.assertRaises(ClipOutputNotFound):
                self.store.delete(filename)
        self.assertTrue(forged_file.exists())
        self.assertTrue(modified.exists())
        self.assertEqual(self.store.cleanup(1), 0)

    def test_missing_or_corrupt_key_never_regenerates_ownership(self):
        path = write_managed_clip(self.store, "cccccccccccccccccccccccccccccccc.mp4")
        key_path = self.root.parent / OWNERSHIP_KEY_NAME
        key_path.unlink()
        restarted = ClipOutputStore(self.root)
        self.assertFalse(restarted.contains(path.name))
        with self.assertRaises(ClipStorageUnavailable):
            with restarted.writing("dddddddddddddddddddddddddddddddd.mp4") as target:
                target.write_bytes(b"new")
        self.assertFalse(key_path.exists())
        self.assertTrue(path.exists())

        key_path.write_bytes(b"corrupt key")
        self.assertFalse(restarted.contains(path.name))
        self.assertEqual(key_path.read_bytes(), b"corrupt key")

    def test_concurrent_key_initialization_publishes_one_persistent_key(self):
        self.root.mkdir(parents=True)
        barrier = threading.Barrier(8)

        def initialize(_index):
            store = ClipOutputStore(self.root)
            barrier.wait()
            return store._load_or_create_key(self.root)

        with ThreadPoolExecutor(max_workers=8) as workers:
            keys = list(workers.map(initialize, range(8)))
        self.assertEqual(len(set(keys)), 1)
        self.assertEqual(len(keys[0]), 32)

    @unittest.skipIf(os.name == "nt", "Conditional directory-relative unlink is unavailable on Windows")
    def test_registration_failure_removes_the_same_published_output(self):
        filename = "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee.mp4"
        with patch.object(
            self.store, "_publish_record", side_effect=ClipStorageUnavailable("key error")
        ):
            with self.assertRaises(ClipStorageUnavailable):
                with self.store.writing(filename) as path:
                    path.write_bytes(b"published")
                    self.store.record_published_identity(filename, path.stat())
        self.assertFalse((self.root / filename).exists())
        self.assertNotIn(filename, self.store._writers)

    @unittest.skipIf(os.name == "nt", "Conditional directory-relative unlink is unavailable on Windows")
    def test_registration_failure_preserves_replacement_with_different_identity(self):
        filename = "ffffffffffffffffffffffffffffffff.mp4"
        with patch.object(
            self.store, "_publish_record", side_effect=ClipStorageUnavailable("key error")
        ):
            with self.assertRaises(ClipStorageUnavailable):
                with self.store.writing(filename) as path:
                    path.write_bytes(b"original publication")
                    published_info = path.stat()
                    self.store.record_published_identity(filename, published_info)
                    replacement = path.with_name("replacement.tmp")
                    replacement.write_bytes(b"replacement")
                    path.unlink()
                    replacement.rename(path)
        self.assertEqual(path.read_bytes(), b"replacement")
        self.assertNotIn(filename, self.store._writers)

    @unittest.skipIf(os.name == "nt", "Conditional directory-relative unlink is unavailable on Windows")
    def test_registration_failure_leaves_output_when_safe_cleanup_fails(self):
        filename = "abababababababababababababababab.mp4"
        with patch.object(
            self.store, "_publish_record", side_effect=ClipStorageUnavailable("key error")
        ):
            with patch("app.services.clip_storage.os.unlink", side_effect=PermissionError):
                with self.assertRaises(ClipStorageUnavailable):
                    with self.store.writing(filename) as path:
                        path.write_bytes(b"published")
                        self.store.record_published_identity(filename, path.stat())
        self.assertEqual((self.root / filename).read_bytes(), b"published")
        self.assertNotIn(filename, self.store._writers)


    def test_failed_publication_never_creates_an_ownership_record(self):
        filename = "55555555555555555555555555555555.mp4"
        with self.assertRaisesRegex(RuntimeError, "render failed"):
            with self.store.writing(filename) as path:
                path.write_bytes(b"partial publication")
                raise RuntimeError("render failed")
        self.assertFalse((self.root / self.store.ownership_filename(filename)).exists())
        self.assertEqual(self.store.list_clips()["total"], 0)
        self.assertTrue((self.root / filename).exists())

    def test_generated_uuid_collision_retries_and_never_overwrites(self):
        existing_name = f"{UUID(int=1).hex}.mp4"
        next_name = f"{UUID(int=2).hex}.mp4"
        existing = self.root / existing_name
        existing.parent.mkdir(parents=True)
        existing.write_bytes(b"preserve")
        with patch("app.services.clip_storage.uuid4", side_effect=[UUID(int=1), UUID(int=2)]):
            with self.store.writing() as target:
                self.assertEqual(target.name, next_name)
                target.write_bytes(b"new output")
        self.assertEqual(existing.read_bytes(), b"preserve")
        self.assertTrue(self.store.contains(next_name))

    @unittest.skipIf(os.name == "nt", "POSIX no-follow directory handles are unavailable on Windows")
    def test_file_replaced_by_symlink_during_open_is_rejected(self):
        with tempfile.TemporaryDirectory() as outside_dir:
            filename = "88888888888888888888888888888888.mp4"
            path = write_managed_clip(self.store, filename)
            outside = Path(outside_dir) / filename
            outside.write_bytes(b"outside secret")
            real_open = os.open
            replaced = False

            def race_open(file, flags, *args, **kwargs):
                nonlocal replaced
                if file == filename and kwargs.get("dir_fd") is not None and not replaced:
                    replaced = True
                    path.unlink()
                    path.symlink_to(outside)
                return real_open(file, flags, *args, **kwargs)

            with patch("app.services.clip_storage.os.open", side_effect=race_open):
                with self.assertRaises(ClipOutputNotFound):
                    self.store.open_for_read(filename)
            self.assertTrue(outside.exists())

    @unittest.skipIf(os.name == "nt", "POSIX no-follow directory handles are unavailable on Windows")
    def test_output_root_replacement_with_symlink_is_rejected(self):
        self.root.mkdir(parents=True)
        filename = "99999999999999999999999999999999.mp4"
        write_managed_clip(self.store, filename)
        with tempfile.TemporaryDirectory() as outside_dir:
            outside_root = Path(outside_dir) / "clips"
            outside_root.mkdir()
            (outside_root / filename).write_bytes(b"outside")
            moved_root = self.root.with_name("clips-original")
            self.root.rename(moved_root)
            try:
                self.root.symlink_to(outside_root, target_is_directory=True)
            except (OSError, NotImplementedError) as error:
                moved_root.rename(self.root)
                self.skipTest(f"Directory symlink creation unavailable: {error}")
            with self.assertRaises(ClipStorageUnavailable):
                self.store.delete(filename)
            self.assertTrue((outside_root / filename).exists())

    def test_writer_files_are_hidden_and_protected_until_writer_exits(self):
        filename = "000000000000000000000000a1b2c3d4.mp4"
        with self.store.writing(filename) as path:
            path.write_bytes(b"partial output")
            self.assertEqual(self.store.list_clips()["total"], 0)
            with self.assertRaises(ClipOutputBusy):
                self.store.open_for_read(filename)
            self.assertEqual(self.store.cleanup(1), 0)
            with self.assertRaises(ClipOutputBusy):
                self.store.delete(filename)
        self.assertEqual(self.store.list_clips()["total"], 1)

    def test_reader_lease_prevents_delete_and_retention_cleanup(self):
        path = write_managed_clip(self.store, "000000000000000000000000cafebabe.mp4")
        old_time = time.time() - 10 * 24 * 60 * 60
        set_clip_mtime(self.store, path, old_time)

        handle = self.store.open_for_read(path.name)
        deleted = []
        delete_thread = threading.Thread(
            target=lambda: deleted.append(self._try_delete(path.name))
        )
        delete_thread.start()
        delete_thread.join(1)
        self.assertFalse(delete_thread.is_alive())
        self.assertEqual(deleted, ["busy"])
        self.assertEqual(self.store.cleanup(2), 0)
        self.assertTrue(path.exists())
        handle.close()
        self.store.delete(path.name)
        self.assertFalse(path.exists())

    def _try_delete(self, filename):
        try:
            self.store.delete(filename)
        except ClipOutputBusy:
            return "busy"
        return "deleted"

    def test_retention_deletes_only_old_managed_outputs(self):
        old = write_managed_clip(self.store, "00000000000000000000000011111111.mp4")
        recent = write_managed_clip(self.store, "00000000000000000000000022222222.mp4")
        unmanaged = self.root / "client-deliverable.mp4"
        unmanaged.write_bytes(b"keep")
        partial = self.root / ".33333333.random.partial.mp4"
        partial.write_bytes(b"active temp")
        old_time = time.time() - 10 * 24 * 60 * 60
        set_clip_mtime(self.store, old, old_time)

        self.assertEqual(self.store.cleanup(None), 0)
        self.assertEqual(self.store.cleanup(2), 1)
        self.assertFalse(old.exists())
        self.assertTrue(recent.exists())
        self.assertTrue(unmanaged.exists())
        self.assertTrue(partial.exists())

    def test_retention_configuration_is_bounded_and_invalid_values_disable_it(self):
        for value, expected in (("0", None), ("-1", None), ("bad", None), ("36501", None), ("30", 30)):
            with self.subTest(value=value):
                with patch.dict(os.environ, {RETENTION_ENVIRONMENT_VARIABLE: value}):
                    self.assertEqual(self.store.configured_retention_days(), expected)
        self.assertEqual(self.store.cleanup(10**100), 0)

    def test_inaccessible_output_directory_is_reported_as_storage_unavailable(self):
        self.root.mkdir(parents=True)
        with patch("app.services.clip_storage.os.scandir", side_effect=PermissionError):
            with self.assertRaises(ClipStorageUnavailable):
                self.store.list_clips()

    def test_active_reader_is_skipped_during_cleanup(self):
        path = write_managed_clip(self.store, "000000000000000000000000abcdef12.mp4")
        old_time = time.time() - 10 * 24 * 60 * 60
        set_clip_mtime(self.store, path, old_time)
        handle = self.store.open_for_read(path.name)
        try:
            self.assertEqual(self.store.cleanup(2), 0)
            self.assertTrue(path.exists())
        finally:
            handle.close()

    def test_symlink_escape_is_not_listed_opened_deleted_or_cleaned(self):
        with tempfile.TemporaryDirectory() as outside_dir:
            outside = Path(outside_dir) / "outside.mp4"
            outside.write_bytes(b"outside")
            self.root.mkdir(parents=True)
            link = self.root / "000000000000000000000000facefeed.mp4"
            try:
                link.symlink_to(outside)
            except (OSError, NotImplementedError) as error:
                self.skipTest(f"Symlink creation unavailable: {error}")

            self.assertEqual(self.store.list_clips()["total"], 0)
            with self.assertRaises(ClipOutputNotFound):
                self.store.open_for_read(link.name)
            with self.assertRaises(ClipOutputNotFound):
                self.store.delete(link.name)
            self.assertEqual(self.store.cleanup(1), 0)
            self.assertTrue(outside.exists())

    def test_inaccessible_clip_open_is_sanitized(self):
        path = write_managed_clip(self.store, "0000000000000000000000000123abcd.mp4")
        real_open = os.open

        def fail_clip_open(file, flags, *args, **kwargs):
            if os.fspath(file) == os.fspath(path):
                raise PermissionError
            return real_open(file, flags, *args, **kwargs)

        with patch("app.services.clip_storage.os.open", side_effect=fail_clip_open):
            with self.assertRaises(ClipStorageUnavailable):
                self.store.open_for_read(path.name)
        self.assertTrue(self.store.contains(path.name))


class ClipOutputAPITests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.previous_store = main.clip_output_store
        main.clip_output_store = ClipOutputStore(Path(self.temp_dir.name) / "clips")

    def tearDown(self):
        main.clip_output_store = self.previous_store
        self.temp_dir.cleanup()

    def test_preview_response_streams_video_and_supports_byte_ranges(self):
        content = b"0123456789abcdef"
        write_managed_clip(main.clip_output_store, "000000000000000000000000aabbccdd.mp4", content)

        response = main.preview_generated_clip("000000000000000000000000aabbccdd.mp4", None)
        status, headers, body = collect_asgi_response(response)
        self.assertEqual(status, 200)
        self.assertEqual(headers["content-type"], "video/mp4")
        self.assertEqual(headers["accept-ranges"], "bytes")
        self.assertEqual(headers["content-length"], str(len(content)))
        self.assertIn('inline; filename="000000000000000000000000aabbccdd.mp4"', headers["content-disposition"])
        self.assertEqual(body, content)

        response = main.preview_generated_clip("000000000000000000000000aabbccdd.mp4", "bytes=3-7")
        status, headers, body = collect_asgi_response(response)
        self.assertEqual(status, 206)
        self.assertEqual(headers["content-range"], "bytes 3-7/16")
        self.assertEqual(headers["content-length"], "5")
        self.assertEqual(body, b"34567")

        response = main.preview_generated_clip("000000000000000000000000aabbccdd.mp4", "bytes=-4")
        status, headers, body = collect_asgi_response(response)
        self.assertEqual(status, 206)
        self.assertEqual(headers["content-range"], "bytes 12-15/16")
        self.assertEqual(body, b"cdef")

    def test_download_has_attachment_headers_and_invalid_ranges_return_416(self):
        write_managed_clip(main.clip_output_store, "0000000000000000000000001234abcd.mp4", b"download")

        status, headers, body = collect_asgi_response(
            main.download_generated_clip("0000000000000000000000001234abcd.mp4", None)
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers["content-type"], "video/mp4")
        self.assertIn('attachment; filename="0000000000000000000000001234abcd.mp4"', headers["content-disposition"])
        self.assertEqual(body, b"download")

        response = main.preview_generated_clip("0000000000000000000000001234abcd.mp4", "bytes=100-")
        status, headers, body = collect_asgi_response(response)
        self.assertEqual(status, 416)
        self.assertEqual(headers["content-range"], "bytes */8")
        self.assertEqual(body, b"")

    def test_invalid_and_missing_clip_api_errors_are_sanitized(self):
        for method in (main.preview_generated_clip, main.download_generated_clip, main.delete_generated_clip):
            with self.subTest(method=method.__name__):
                with self.assertRaises(HTTPException) as raised:
                    method("../secret.mp4")
                self.assertEqual(raised.exception.status_code, 400)
                self.assertNotIn("secret", raised.exception.detail)

        with self.assertRaises(HTTPException) as raised:
            main.preview_generated_clip("000000000000000000000000deadbeef.mp4", None)
        self.assertEqual(raised.exception.status_code, 404)
        self.assertNotIn(self.temp_dir.name, raised.exception.detail)

    def test_list_delete_and_cleanup_routes(self):
        path = write_managed_clip(main.clip_output_store, "000000000000000000000000feedface.mp4", b"remove me")
        response = main.list_generated_clips(limit=10, offset=0)
        self.assertEqual(response["total"], 1)
        self.assertEqual(response["clips"][0]["filename"], path.name)
        self.assertNotIn("path", response["clips"][0])

        old_time = time.time() - 5 * 24 * 60 * 60
        set_clip_mtime(main.clip_output_store, path, old_time)
        with patch.dict(os.environ, {"CLIPFORGE_CLIP_RETENTION_DAYS": "2"}):
            self.assertEqual(main.cleanup_generated_clips(), {
                "deleted": 1,
                "retention_days": 2,
                "enabled": True,
            })
        self.assertFalse(path.exists())

        with self.assertRaises(HTTPException) as raised:
            main.delete_generated_clip(path.name)
        self.assertEqual(raised.exception.status_code, 404)

        new_path = write_managed_clip(main.clip_output_store, "000000000000000000000000abcd1234.mp4")
        self.assertEqual(main.delete_generated_clip(new_path.name).status_code, 204)
        self.assertFalse(new_path.exists())
        self.assertFalse((new_path.parent / main.clip_output_store.ownership_filename(new_path.name)).exists())

    def test_delete_is_rejected_while_clip_is_being_streamed(self):
        path = write_managed_clip(main.clip_output_store, "00000000000000000000000099887766.mp4", b"stream me")
        response = main.preview_generated_clip(path.name, None)
        with self.assertRaises(HTTPException) as raised:
            main.delete_generated_clip(path.name)
        self.assertEqual(raised.exception.status_code, 409)

        status, _, body = collect_asgi_response(response)
        self.assertEqual(status, 200)
        self.assertEqual(body, b"stream me")
        self.assertEqual(main.delete_generated_clip(path.name).status_code, 204)

    def test_sync_and_background_outputs_are_listed_and_missing_job_output_is_hidden(self):
        request = main.ClipRequest(input_path="input.mp4", start=0, duration=1)

        def create_mock(_input, output, *_args, **kwargs):
            Path(output).write_bytes(b"mock encoded clip")
            if "on_published" in kwargs:
                kwargs["on_published"](Path(output).stat())

        with patch("app.main._validate_clip_request", return_value=(Path("safe.mp4"), 2.0)):
            with patch("app.main.create_clip", side_effect=create_mock):
                sync_result = main.video_clip(request)
        self.assertEqual(main.list_generated_clips(limit=100, offset=0)["total"], 1)

        manager = InProcessJobManager()
        manager.start()
        previous_manager = getattr(main.app.state, "clip_job_manager", None)
        main.app.state.clip_job_manager = manager
        try:
            with patch("app.main._validate_clip_request", return_value=(Path("safe.mp4"), 2.0)):
                with patch("app.main.create_clip", side_effect=create_mock):
                    submitted = main.submit_clip_job(request)
                    deadline = time.monotonic() + 2
                    status = None
                    while time.monotonic() < deadline:
                        status = manager.get(submitted["job_id"])
                        if status["status"] == "completed":
                            break
                        time.sleep(0.005)
            self.assertEqual(status["status"], "completed")
            self.assertEqual(main.list_generated_clips(limit=100, offset=0)["total"], 2)

            missing_job = {
                "job_id": "missing",
                "status": "completed",
                "output_filename": "000000000000000000000000deadbeef.mp4",
            }
            with patch("app.main._get_job_manager") as get_manager:
                get_manager.return_value.get.return_value = missing_job
                result = main.get_clip_job("missing")
            self.assertNotIn("output_filename", result)
        finally:
            manager.shutdown()
            main.app.state.clip_job_manager = previous_manager
        self.assertIn("output", sync_result)

    def test_failed_render_that_leaves_partial_target_never_registers_ownership(self):
        request = main.ClipRequest(input_path="input.mp4", start=0, duration=1)

        def partial_render(_input, output, *_args, **kwargs):
            Path(output).write_bytes(b"partial")
            raise RuntimeError("mock encoder failure")

        with patch("app.main._validate_clip_request", return_value=(Path("safe.mp4"), 2.0)):
            with patch("app.main.create_clip", side_effect=partial_render):
                with self.assertRaises(HTTPException) as raised:
                    main.video_clip(request)
        self.assertEqual(raised.exception.status_code, 500)
        files = list(Path(self.temp_dir.name, "clips").iterdir())
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].suffix, ".mp4")
        self.assertFalse(main.clip_output_store.contains(files[0].name))
        self.assertEqual(main.list_generated_clips(limit=100, offset=0)["total"], 0)

    def test_route_sanitizes_registration_failure_and_uses_identity_cleanup(self):
        request = main.ClipRequest(input_path="input.mp4", start=0, duration=1)

        def published_render(_input, output, *_args, **kwargs):
            Path(output).write_bytes(b"published output")
            kwargs["on_published"](Path(output).stat())

        with patch("app.main._validate_clip_request", return_value=(Path("safe.mp4"), 2.0)):
            with patch("app.main.create_clip", side_effect=published_render):
                with patch.object(
                    main.clip_output_store,
                    "_publish_record",
                    side_effect=ClipStorageUnavailable("private key path"),
                ):
                    with self.assertRaises(HTTPException) as raised:
                        main.video_clip(request)
        self.assertEqual(raised.exception.status_code, 500)
        self.assertNotIn("private", raised.exception.detail)
        output_dir = Path(self.temp_dir.name, "clips")
        outputs = list(output_dir.glob("*.mp4"))
        if os.unlink in getattr(os, "supports_dir_fd", set()):
            self.assertEqual(outputs, [])
        else:
            self.assertEqual(len(outputs), 1)
            self.assertFalse(main.clip_output_store.contains(outputs[0].name))

    def test_asgi_routes_bind_pagination_preview_ranges_download_delete_and_cleanup(self):
        filename = "66666666666666666666666666666666.mp4"
        write_managed_clip(main.clip_output_store, filename, b"0123456789")
        with patch("app.main.check_media_tools", return_value={"ffmpeg": "test", "ffprobe": "test"}):
            with patch.dict(os.environ, {RETENTION_ENVIRONMENT_VARIABLE: "0"}):
                with TestClient(main.app) as client:
                    listing = client.get("/clips?limit=1&offset=0")
                    self.assertEqual(listing.status_code, 200)
                    self.assertEqual(listing.json()["clips"][0]["filename"], filename)
                    self.assertEqual(client.get("/clips?limit=0").status_code, 422)

                    preview = client.get(f"/clips/{filename}/preview", headers={"Range": "bytes=2-5"})
                    self.assertEqual(preview.status_code, 206)
                    self.assertEqual(preview.content, b"2345")
                    self.assertEqual(preview.headers["content-range"], "bytes 2-5/10")
                    self.assertEqual(preview.headers["content-length"], "4")
                    self.assertEqual(preview.headers["content-type"], "video/mp4")

                    missing_name = f"{'7' * 32}.mp4"
                    missing = client.get(f"/clips/{missing_name}/preview")
                    self.assertEqual(missing.status_code, 404, missing.text)
                    download = client.get(f"/clips/{filename}/download")
                    self.assertEqual(download.status_code, 200)
                    self.assertIn("attachment", download.headers["content-disposition"])

                    bad_delete = client.delete("/clips/not-a-uuid.mp4")
                    self.assertEqual(bad_delete.status_code, 400)
                    self.assertEqual(client.delete(f"/clips/{filename}").status_code, 204)
                    cleanup = client.post("/clips/cleanup")
                    self.assertEqual(cleanup.status_code, 200)
                    self.assertEqual(cleanup.json(), {"deleted": 0, "retention_days": None, "enabled": False})

    def test_asgi_cleanup_returns_sanitized_storage_error(self):
        with patch("app.main.check_media_tools", return_value={"ffmpeg": "test", "ffprobe": "test"}):
            with patch.dict(os.environ, {RETENTION_ENVIRONMENT_VARIABLE: "0"}):
                with TestClient(main.app) as client:
                    with patch.object(main.clip_output_store, "cleanup", side_effect=ClipStorageUnavailable("private path")):
                        response = client.post("/clips/cleanup")
        self.assertEqual(response.status_code, 500)
        self.assertNotIn("private", response.text)
