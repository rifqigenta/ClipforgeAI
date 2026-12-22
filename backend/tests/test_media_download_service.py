import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.services.media_download_service import (
    MediaDownloadError,
    _PinnedHTTPSConnection,
    _open_response,
    _validated_destination,
    download_video,
)


class FakeResponse:
    status = 200

    def __init__(self, body=b"synthetic mp4", headers=None):
        self.body = body
        self.headers = {"Content-Type": "video/mp4", "Content-Length": str(len(body)), **(headers or {})}

    def getheader(self, name, default=None):
        return self.headers.get(name, default)

    def read(self, size):
        body, self.body = self.body[:size], self.body[size:]
        return body

    def close(self):
        pass


class FakeConnection:
    sock = None

    def close(self):
        pass


class RedirectResponse(FakeResponse):
    status = 302

    def __init__(self):
        super().__init__(b"", {"Location": "https://127.0.0.1/private.mp4"})


class TimeoutResponse(FakeResponse):
    def read(self, size):
        raise TimeoutError("synthetic timeout")


class MediaDownloadValidationTests(unittest.TestCase):
    def test_rejects_http_credentials_custom_ports_and_youtube(self):
        for url in (
            "http://example.com/video.mp4",
            "https://user@example.com/video.mp4",
            "https://example.com:8443/video.mp4",
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "https://rr1---sn.googlevideo.com/videoplayback",
        ):
            with self.subTest(url=url), self.assertRaises(MediaDownloadError):
                _validated_destination(url)

    def test_rejects_private_dns_resolution(self):
        with patch("app.services.media_download_service.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("127.0.0.1", 443))]):
            with self.assertRaisesRegex(MediaDownloadError, "restricted network"):
                _validated_destination("https://media.example/video.mp4")

    def test_tls_connection_uses_the_validated_ip_and_original_host_for_certificate_check(self):
        connection = _PinnedHTTPSConnection("media.example", 443, ["8.8.8.8"], 5)
        raw_socket = object()
        tls_socket = object()
        with patch("app.services.media_download_service.socket.create_connection", return_value=raw_socket) as connect:
            with patch.object(connection._context, "wrap_socket", return_value=tls_socket) as wrap:
                connection.connect()
        self.assertEqual(connect.call_args.args[0], ("8.8.8.8", 443))
        self.assertEqual(wrap.call_args.kwargs["server_hostname"], "media.example")
        self.assertIs(connection.sock, tls_socket)

    def test_redirect_destination_is_validated_before_a_second_connection(self):
        first_destination = ("media.example", 443, ["8.8.8.8"], "https://media.example/redirect", "/redirect")
        with patch("app.services.media_download_service._validated_destination", side_effect=[first_destination, MediaDownloadError("restricted network", 422)]):
            with patch("app.services.media_download_service._PinnedHTTPSConnection") as connection:
                connection.return_value.getresponse.return_value = RedirectResponse()
                with self.assertRaisesRegex(MediaDownloadError, "restricted network"):
                    _open_response("https://media.example/redirect", 9e99, 5)
                connection.assert_called_once()

    def test_streams_valid_file_to_unique_workspace_name(self):
        with tempfile.TemporaryDirectory() as directory:
            response = FakeResponse(headers={"Content-Disposition": 'attachment; filename="authorized.mp4"'})
            with patch("app.services.media_download_service._open_response", return_value=(FakeConnection(), response, "/video.mp4")):
                result = download_video(
                    "https://media.example/video.mp4", Path(directory), maximum_bytes=100,
                    get_video_duration=lambda _: 12.5, has_video_stream=lambda _: True,
                )
            output = Path(directory) / result["filename"]
            self.assertTrue(output.is_file())
            self.assertEqual(output.read_bytes(), b"synthetic mp4")
            self.assertEqual(result["title"], "authorized")
            self.assertEqual(result["duration_seconds"], 12.5)
            self.assertEqual(result["size_bytes"], len(b"synthetic mp4"))
            self.assertEqual(result["source_url"], "https://media.example/video.mp4")
            self.assertEqual(list(Path(directory).glob(".clipforge-download-*.partial")), [])

    def test_rejects_oversize_and_cleans_temporary_file(self):
        with tempfile.TemporaryDirectory() as directory:
            response = FakeResponse()
            with patch("app.services.media_download_service._open_response", return_value=(FakeConnection(), response, "/video.mp4")):
                with self.assertRaisesRegex(MediaDownloadError, "size limit"):
                    download_video(
                        "https://media.example/video.mp4", Path(directory), maximum_bytes=4,
                        get_video_duration=lambda _: 1, has_video_stream=lambda _: True,
                    )
            self.assertEqual(list(Path(directory).glob(".clipforge-download-*.partial")), [])
            self.assertEqual(list(Path(directory).glob("*.mp4")), [])

    def test_rejects_incomplete_transfer_and_timeout_without_publishing(self):
        response = FakeResponse(headers={"Content-Length": "100"})
        timeout_response = TimeoutResponse()
        for result in (response, timeout_response):
            with self.subTest(response=type(result).__name__), tempfile.TemporaryDirectory() as directory:
                with patch("app.services.media_download_service._open_response", return_value=(FakeConnection(), result, "/video.mp4")):
                    with self.assertRaises(MediaDownloadError):
                        download_video(
                            "https://media.example/video.mp4", Path(directory), maximum_bytes=1000,
                            get_video_duration=lambda _: 1, has_video_stream=lambda _: True,
                        )
                self.assertEqual(list(Path(directory).glob("*.mp4")), [])
                self.assertEqual(list(Path(directory).glob(".clipforge-download-*.partial")), [])

    def test_rejects_bad_format_and_invalid_video_without_publishing(self):
        for response, probe, video in (
            (FakeResponse(headers={"Content-Type": "text/html"}), lambda _: 1, True),
            (FakeResponse(), lambda _: 1, False),
            (FakeResponse(), lambda _: (_ for _ in ()).throw(RuntimeError("probe error")), True),
        ):
            with self.subTest(video=video):
                with tempfile.TemporaryDirectory() as directory:
                    with patch("app.services.media_download_service._open_response", return_value=(FakeConnection(), response, "/video.mp4")):
                        with self.assertRaises(MediaDownloadError):
                            download_video(
                                "https://media.example/video.mp4", Path(directory), maximum_bytes=100,
                                get_video_duration=probe, has_video_stream=lambda _: video,
                            )
                    self.assertEqual(list(Path(directory).glob("*.mp4")), [])
                    self.assertEqual(list(Path(directory).glob(".clipforge-download-*.partial")), [])


if __name__ == "__main__":
    unittest.main()
