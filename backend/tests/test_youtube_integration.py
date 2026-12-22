import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit
from urllib.error import HTTPError, URLError

from fastapi.testclient import TestClient

import app.main as main
from app.services.youtube_service import (
    OAUTH_SCOPE,
    YouTubeAuthorizationError,
    YouTubeIntegrationService,
    YouTubeRemoteError,
    YouTubeTokenStore,
    YouTubeValidationError,
    YouTubeVideoMetadata,
    normalize_youtube_url,
    source_intake,
)


VIDEO_ID = "dQw4w9WgXcQ"


class IdentityProtector:
    @staticmethod
    def protect(data):
        return b"protected:" + data.hex().encode("ascii")

    @staticmethod
    def unprotect(data):
        if not data.startswith(b"protected:"):
            raise ValueError("invalid test token")
        return bytes.fromhex(data[len(b"protected:"):].decode("ascii"))


class FakeResponse:
    def __init__(self, code=200, body=b"", headers=None):
        self.code = code
        self._body = body
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def read(self, size=-1):
        if size < 0:
            size = len(self._body)
        result, self._body = self._body[:size], self._body[size:]
        return result


class FakeHandle:
    def __init__(self, data=b"synthetic managed MP4"):
        self.file = io.BytesIO(data)
        self.size_bytes = len(data)
        self.closed = False

    def close(self):
        self.closed = True
        self.file.close()


class FakeStore:
    @staticmethod
    def is_managed_filename(filename):
        return filename == f"{'a' * 32}.mp4"

    def __init__(self):
        self.handle = FakeHandle()

    def open_for_read(self, filename):
        if not self.is_managed_filename(filename):
            raise FileNotFoundError
        return self.handle

    @staticmethod
    def contains(filename):
        return FakeStore.is_managed_filename(filename)

    @staticmethod
    def configured_retention_days():
        return None


class YouTubeURLTests(unittest.TestCase):
    def test_supported_video_url_forms_normalize_to_canonical_watch_url(self):
        for url in (
            f"https://www.youtube.com/watch?v={VIDEO_ID}",
            f"https://youtu.be/{VIDEO_ID}",
            f"https://www.youtube.com/shorts/{VIDEO_ID}",
            f"https://www.youtube.com/embed/{VIDEO_ID}",
        ):
            with self.subTest(url=url):
                self.assertEqual(normalize_youtube_url(url), (f"https://www.youtube.com/watch?v={VIDEO_ID}", VIDEO_ID))

    def test_rejects_non_youtube_urls_ssrf_shapes_and_malformed_ids(self):
        for url in (
            "http://www.youtube.com/watch?v=" + VIDEO_ID,
            "https://youtube.com.evil.example/watch?v=" + VIDEO_ID,
            "https://127.0.0.1/watch?v=" + VIDEO_ID,
            "https://youtube.com:444/watch?v=" + VIDEO_ID,
            "https://user@youtube.com/watch?v=" + VIDEO_ID,
            "https://youtube.com/watch?v=" + VIDEO_ID + "&v=abcdefghijk",
            "https://youtube.com/watch?v=short",
        ):
            with self.subTest(url=url), self.assertRaises(YouTubeValidationError):
                normalize_youtube_url(url)

    def test_metadata_call_uses_fixed_google_endpoint_and_source_is_never_ready(self):
        service = YouTubeIntegrationService(YouTubeTokenStore(Path(tempfile.gettempdir()) / "unused", IdentityProtector))
        metadata = {
            "items": [{"id": VIDEO_ID, "snippet": {"title": "Test episode", "channelTitle": "Test channel", "publishedAt": "2025-01-01T00:00:00Z", "thumbnails": {}}, "contentDetails": {"duration": "PT2M"}}]
        }
        fake = FakeResponse(body=json.dumps(metadata).encode())
        with patch.dict(os.environ, {"YOUTUBE_API_KEY": "test-key"}), patch("app.services.youtube_service._open_fixed_api", return_value=fake) as opened:
            result = source_intake(service, f"https://youtu.be/{VIDEO_ID}")
        self.assertEqual(result["status"], "metadata_retrieved")
        self.assertEqual(result["acquisition_status"], "unsupported_source")
        self.assertEqual(result["metadata"]["title"], "Test episode")
        self.assertIn("do not provide a source video file", result["message"])
        self.assertTrue(urlsplit(opened.call_args.args[0].full_url).hostname == "youtube.googleapis.com")
        self.assertNotIn("youtu.be", opened.call_args.args[0].full_url)

    def test_metadata_unavailable_when_api_key_is_missing(self):
        service = YouTubeIntegrationService()
        with patch.dict(os.environ, {}, clear=True):
            result = source_intake(service, f"https://youtube.com/watch?v={VIDEO_ID}")
        self.assertEqual(result["status"], "metadata_unavailable")
        self.assertEqual(result["acquisition_status"], "unsupported_source")

    def test_metadata_remote_failure_is_sanitized_and_never_claims_ready_source(self):
        service = YouTubeIntegrationService()
        failure = YouTubeRemoteError("safe error", status="temporarily_unavailable")
        with patch.object(service, "lookup_video", side_effect=failure):
            result = source_intake(service, f"https://youtu.be/{VIDEO_ID}")
        self.assertEqual(result["status"], "metadata_unavailable")
        self.assertEqual(result["acquisition_status"], "unsupported_source")
        self.assertEqual(result["message"], "safe error")


class YouTubeOAuthTests(unittest.TestCase):
    def test_oauth_state_is_random_single_use_and_upload_scope_is_minimal(self):
        service = YouTubeIntegrationService()
        with patch.dict(os.environ, {
            "YOUTUBE_OAUTH_CLIENT_ID": "client-id",
            "YOUTUBE_OAUTH_CLIENT_SECRET": "secret",
            "YOUTUBE_OAUTH_REDIRECT_URI": "http://127.0.0.1:8000/youtube/oauth/callback",
        }, clear=True):
            authorization = service.create_authorization_url()
            query = parse_qs(urlsplit(authorization).query)
            self.assertEqual(query["scope"], [OAUTH_SCOPE])
            self.assertEqual(query["access_type"], ["offline"])
            self.assertEqual(query["code_challenge_method"], ["S256"])
            verifier = service.consume_oauth_state(query["state"][0])
            self.assertTrue(verifier)
            self.assertIsNone(service.consume_oauth_state(query["state"][0]))

    def test_code_exchange_stores_refresh_token_only_through_token_store(self):
        class MemoryStore:
            value = None
            def load(self): return self.value
            def save(self, value): self.value = value

        store = MemoryStore()
        service = YouTubeIntegrationService(store)
        with patch.dict(os.environ, {
            "YOUTUBE_OAUTH_CLIENT_ID": "client-id",
            "YOUTUBE_OAUTH_CLIENT_SECRET": "secret",
            "YOUTUBE_OAUTH_REDIRECT_URI": "http://localhost:8000/youtube/oauth/callback",
        }, clear=True), patch.object(service, "_token_request", return_value={"access_token": "access", "refresh_token": "refresh", "expires_in": 3600}):
            service.exchange_code("auth-code", "test-code-verifier")
        self.assertEqual(store.value["refresh_token"], "refresh")
        self.assertNotIn("client_secret", store.value)

    def test_token_store_writes_encrypted_payload_and_round_trips(self):
        with tempfile.TemporaryDirectory() as directory:
            store = YouTubeTokenStore(Path(directory) / "token.dat", IdentityProtector)
            store.save({"refresh_token": "never-plain-text"})
            self.assertNotIn(b"never-plain-text", store.path.read_bytes())
            self.assertEqual(store.load(), {"refresh_token": "never-plain-text"})

    def test_missing_account_credentials_and_revoked_refresh_are_handled(self):
        class MemoryStore:
            value = None
            def load(self): return self.value
            def save(self, value): self.value = value
            def delete(self): self.value = None

        store = MemoryStore()
        service = YouTubeIntegrationService(store)
        with patch.dict(os.environ, {
            "YOUTUBE_OAUTH_CLIENT_ID": "client-id", "YOUTUBE_OAUTH_CLIENT_SECRET": "secret",
            "YOUTUBE_OAUTH_REDIRECT_URI": "http://127.0.0.1:8000/youtube/oauth/callback",
        }, clear=True):
            with self.assertRaises(YouTubeAuthorizationError):
                service._access_token()
            store.value = {"refresh_token": "revoked", "access_token": "stale", "expires_at": 0}
            with patch.object(service, "_token_request", side_effect=YouTubeAuthorizationError("revoked")):
                with self.assertRaises(YouTubeAuthorizationError):
                    service._access_token()
        self.assertIsNone(store.value)


class YouTubeUploadTests(unittest.TestCase):
    def test_resumable_upload_uses_private_default_and_reports_accepted_not_published(self):
        service = YouTubeIntegrationService()
        store = FakeStore()
        control = Mock()
        final = FakeResponse(201, json.dumps({"id": VIDEO_ID}).encode())
        with patch.object(service, "_access_token", return_value="access-token"), patch.object(service, "_api_request", side_effect=[FakeResponse(headers={"Location": "https://www.googleapis.com/upload/youtube/v3/videos?upload_id=session"}), final]) as call:
            result = service.upload_managed_output(store, f"{'a' * 32}.mp4", {
                "title": "My clip", "description": "", "tags": [], "category_id": "22", "visibility": "private",
            }, control)
        self.assertEqual(result, f"{'a' * 32}.mp4")
        initial = json.loads(call.call_args_list[0].args[0].data)
        self.assertEqual(initial["status"]["privacyStatus"], "private")
        self.assertEqual(initial["status"].get("privacyStatus"), "private")
        self.assertEqual(control.update_result_metadata.call_args.args[0]["upload_status"], "accepted_by_youtube_processing_unconfirmed")
        self.assertEqual(control.update_result_metadata.call_args.args[0]["youtube_url"], f"https://www.youtube.com/watch?v={VIDEO_ID}")
        control.begin_commit.assert_called_once_with("finalizing_youtube_upload")
        self.assertTrue(store.handle.closed)

    def test_resumable_upload_advances_from_308_acknowledgement(self):
        service = YouTubeIntegrationService()
        store = FakeStore()
        data = b"a" * (8 * 1024 * 1024 + 7)
        store.handle.close()
        store.handle = FakeHandle(data)
        control = Mock()
        session = FakeResponse(headers={"Location": "https://www.googleapis.com/upload/youtube/v3/videos?upload_id=session"})
        partial = FakeResponse(308, headers={"Range": "bytes=0-8388607"})
        completed = FakeResponse(201, json.dumps({"id": VIDEO_ID}).encode())
        with patch.object(service, "_access_token", return_value="token"), patch.object(service, "_api_request", side_effect=[session, partial, completed]) as send:
            service.upload_managed_output(store, f"{'a' * 32}.mp4", {"title": "Clip", "description": "", "tags": [], "category_id": "22", "visibility": "private"}, control)
        self.assertEqual(send.call_count, 3)
        self.assertEqual(send.call_args_list[1].args[0].headers["Content-range"], "bytes 0-8388607/8388615")
        self.assertEqual(send.call_args_list[2].args[0].headers["Content-range"], "bytes 8388608-8388614/8388615")
        control.report_progress.assert_any_call(99, "uploading")
        control.begin_commit.assert_called_once_with("finalizing_youtube_upload")
        self.assertTrue(store.handle.closed)

    def test_quota_and_network_failures_are_sanitized(self):
        service = YouTubeIntegrationService()
        response = io.BytesIO(b'{"error":{"message":"private details"}}')
        quota = HTTPError("https://www.googleapis.com/upload/youtube/v3/videos", 403, "Forbidden", {}, response)
        with patch("app.services.youtube_service._open_fixed_api", side_effect=quota):
            with self.assertRaises(YouTubeRemoteError) as caught:
                service._api_request(Mock())
        self.assertEqual(caught.exception.status, "quota_or_permission_error")
        self.assertNotIn("private details", caught.exception.public_message)
        with patch("app.services.youtube_service._open_fixed_api", side_effect=URLError("socket detail")):
            with self.assertRaises(YouTubeRemoteError) as caught:
                service._api_request(Mock())
        self.assertEqual(caught.exception.status, "network_interrupted")
        self.assertNotIn("socket detail", caught.exception.public_message)

    def test_resumable_destination_must_remain_on_the_fixed_google_upload_host(self):
        service = YouTubeIntegrationService()
        with self.assertRaises(YouTubeRemoteError):
            service._validate_session_url("https://attacker.example/upload/youtube/v3/videos?upload_id=x")

    def test_invalid_managed_reference_is_rejected_without_network_access(self):
        service = YouTubeIntegrationService()
        with patch.object(service, "_access_token") as token, self.assertRaises(YouTubeValidationError):
            service.upload_managed_output(FakeStore(), "../../outside.mp4", {}, Mock())
        token.assert_not_called()


class YouTubeAPITests(unittest.TestCase):
    def setUp(self):
        with main._youtube_submission_lock:
            main._youtube_upload_submissions.clear()

    def test_url_endpoint_rejects_unsafe_input_before_lookup(self):
        with patch.object(main.youtube_service, "lookup_video") as lookup, TestClient(main.app) as client:
            response = client.post("/youtube/source", json={"url": "https://evil.example/watch?v=" + VIDEO_ID})
        self.assertEqual(response.status_code, 422)
        lookup.assert_not_called()

    def test_source_endpoint_returns_metadata_but_marks_media_unsupported(self):
        metadata = YouTubeVideoMetadata(VIDEO_ID, "Episode", "Channel", "PT3M", None, None)
        with patch.object(main.youtube_service, "lookup_video", return_value=metadata), TestClient(main.app) as client:
            response = client.post("/youtube/source", json={"url": f"https://youtu.be/{VIDEO_ID}"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["acquisition_status"], "unsupported_source")
        self.assertEqual(response.json()["metadata"]["title"], "Episode")

    def test_acquisition_requires_rights_confirmation_and_valid_youtube_url(self):
        with patch.object(main, "acquire_youtube_video") as acquire, TestClient(main.app) as client:
            no_confirmation = client.post("/youtube/acquire", json={"url": f"https://youtu.be/{VIDEO_ID}", "confirm_rights": False})
            invalid_url = client.post("/youtube/acquire", json={"url": "https://evil.example/video", "confirm_rights": True})
        self.assertEqual(no_confirmation.status_code, 422)
        self.assertEqual(invalid_url.status_code, 422)
        acquire.assert_not_called()

    def test_acquisition_registers_download_as_managed_source(self):
        record = {"filename": f"{'b' * 32}.mp4", "title": "Authorized", "size_bytes": 50, "source_type": "youtube_download"}
        imported = {"filename": record["filename"], "title": "Authorized", "size_bytes": 50, "duration_seconds": 4, "source_url": f"https://www.youtube.com/watch?v={VIDEO_ID}"}
        with patch.object(main, "acquire_youtube_video", return_value=imported) as acquire, patch.object(main.managed_media_catalog, "register", return_value=record) as register, TestClient(main.app) as client:
            response = client.post("/youtube/acquire", json={"url": f"https://youtu.be/{VIDEO_ID}", "confirm_rights": True})
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json(), record)
        acquire.assert_called_once()
        self.assertEqual(register.call_args.kwargs["source_type"], "youtube_download")
        with main.media_resource_limiter.try_acquire("transcription") as available:
            self.assertTrue(available, "YouTube source acquisition must not leave the media permit occupied.")

    def test_upload_requires_confirmation_and_rejects_arbitrary_output_path(self):
        body = {
            "output_filename": "../outside.mp4", "title": "Clip", "confirm_upload": True,
            "request_id": "5af7ec15-824b-4eab-af0b-93fc592ddb83",
        }
        with patch.object(main.youtube_service, "account_status", return_value={"configured": True, "connected": True}), TestClient(main.app) as client:
            response = client.post("/youtube/uploads", json=body)
        self.assertEqual(response.status_code, 422)

    def test_upload_metadata_requires_explicit_confirmation_and_private_is_default(self):
        common = {
            "output_filename": f"{'a' * 32}.mp4", "title": "My clip",
            "request_id": "5af7ec15-824b-4eab-af0b-93fc592ddb83",
        }
        with TestClient(main.app) as client:
            rejected = client.post("/youtube/uploads", json=common)
        self.assertEqual(rejected.status_code, 422)
        with patch.object(main.youtube_service, "account_status", return_value={"configured": True, "connected": True}):
            from app.main import YouTubeUploadRequest
            request = YouTubeUploadRequest(**{**common, "confirm_upload": True})
        self.assertEqual(request.visibility, "private")

    def test_upload_job_uses_managed_storage_and_idempotency_key_prevents_duplicates(self):
        filename = f"{'a' * 32}.mp4"
        body = {
            "output_filename": filename,
            "title": "Clip to upload",
            "confirm_upload": True,
            "request_id": "771bf6c6-9011-4799-9351-1117106de559",
        }
        store = FakeStore()

        def upload(_store, _filename, _details, control):
            control.report_progress(64, "uploading")
            control.update_result_metadata({"upload_status": "accepted_by_youtube_processing_unconfirmed", "youtube_video_id": VIDEO_ID, "youtube_url": f"https://www.youtube.com/watch?v={VIDEO_ID}"})
            return filename

        with patch.object(main, "clip_output_store", store), \
                patch.object(main, "get_video_duration", return_value=30), \
                patch.object(main.youtube_service, "account_status", return_value={"configured": True, "connected": True}), \
                patch.object(main.youtube_service, "upload_managed_output", side_effect=upload) as upload_call, \
                TestClient(main.app) as client:
            first = client.post("/youtube/uploads", json=body)
            self.assertEqual(first.status_code, 202, first.text)
            job_id = first.json()["job_id"]
            duplicate = client.post("/youtube/uploads", json=body)
            self.assertEqual(duplicate.status_code, 202, duplicate.text)
            self.assertEqual(duplicate.json()["job_id"], job_id)
            for _ in range(100):
                job = client.get(f"/jobs/{job_id}").json()
                if job["status"] in {"completed", "failed", "cancelled"}:
                    break
                import time
                time.sleep(0.02)
            self.assertEqual(job["status"], "completed", job)
            self.assertEqual(job["progress"], 64)
            self.assertEqual(job["metadata"]["youtube_url"], f"https://www.youtube.com/watch?v={VIDEO_ID}")
            upload_call.assert_called_once()
            self.assertTrue(store.handle.closed)


if __name__ == "__main__":
    unittest.main()
