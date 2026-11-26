from __future__ import annotations

import json
import os
import sys
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).parents[1] / "server"))

from stopandgo_server import (  # noqa: E402
    MediaHandler,
    Settings,
    ThreadingHTTPServer,
    load_env_file,
    make_handler,
    movie_title,
    parse_range,
    redact_request_log,
    resolve_media_path,
)


class EnvironmentTests(unittest.TestCase):
    def test_loads_dotenv_without_overwriting_process_environment(self) -> None:
        first = "STOPANDGO_TEST_FROM_FILE"
        existing = "STOPANDGO_TEST_EXISTING"
        old_first = os.environ.pop(first, None)
        old_existing = os.environ.get(existing)
        os.environ[existing] = "from-process"
        try:
            with TemporaryDirectory() as directory:
                path = Path(directory) / ".env"
                path.write_text(
                    f'{first}="from file"\nexport {existing}=from-file\n',
                    encoding="utf-8",
                )
                load_env_file(path)
            self.assertEqual(os.environ[first], "from file")
            self.assertEqual(os.environ[existing], "from-process")
        finally:
            os.environ.pop(first, None)
            if old_first is not None:
                os.environ[first] = old_first
            if old_existing is None:
                os.environ.pop(existing, None)
            else:
                os.environ[existing] = old_existing

    def test_rejects_invalid_dotenv_line(self) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / ".env"
            path.write_text("not-an-assignment\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "expected KEY=VALUE"):
                load_env_file(path)


class LoggingTests(unittest.TestCase):
    def test_redacts_media_token_from_request_log(self) -> None:
        message = '"GET /media/Movie.mkv?token=secret-value HTTP/1.1" 206 -'
        self.assertEqual(
            redact_request_log(message),
            '"GET /media/Movie.mkv?token=[redacted] HTTP/1.1" 206 -',
        )


class RangeTests(unittest.TestCase):
    def test_standard_range(self) -> None:
        self.assertEqual(parse_range("bytes=2-5", 10), (2, 5))

    def test_open_ended_range(self) -> None:
        self.assertEqual(parse_range("bytes=7-", 10), (7, 9))

    def test_suffix_range(self) -> None:
        self.assertEqual(parse_range("bytes=-3", 10), (7, 9))

    def test_rejects_unsatisfiable_range(self) -> None:
        with self.assertRaises(ValueError):
            parse_range("bytes=10-", 10)

    def test_rejects_range_for_empty_file(self) -> None:
        with self.assertRaises(ValueError):
            parse_range("bytes=0-", 0)


class PathTests(unittest.TestCase):
    def test_rejects_traversal(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            self.assertIsNone(resolve_media_path(root, "../secret.mkv"))


class TitleTests(unittest.TestCase):
    def test_cleans_release_name(self) -> None:
        title, year = movie_title(
            Path("The.Dark.Knight.2008.IMAX.2160p.HEVC-Group.mkv")
        )
        self.assertEqual(title, "The Dark Knight")
        self.assertEqual(year, "2008")

    def test_uses_descriptive_parent_for_generic_filename(self) -> None:
        title, year = movie_title(
            Path("Thank You For Smoking (2005) [1080p]") / "video.mp4"
        )
        self.assertEqual(title, "Thank You For Smoking")
        self.assertEqual(year, "2005")


class ServerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = TemporaryDirectory()
        self.export_tempdir = TemporaryDirectory()
        self.root = Path(self.tempdir.name).resolve()
        (self.root / "Movie.mkv").write_bytes(b"0123456789")
        (self.root / "ignore.txt").write_text("nope")
        self.exports = Path(self.export_tempdir.name).resolve()
        (self.exports / "screenshots").mkdir(parents=True)
        (self.exports / "screenshots" / "Saved Screenshot.png").write_bytes(
            b"\x89PNG\r\n\x1a\n" + b"saved-image"
        )
        (self.exports / "clips").mkdir(parents=True)
        (self.exports / "clips" / "Saved Clip.mp4").write_bytes(b"abcdefghij")
        thumbnail = self.exports / "thumbnail.jpg"
        thumbnail.write_bytes(b"\xff\xd8test-thumbnail\xff\xd9")

        class StaticThumbnailer:
            def get(self, _source: Path) -> Path:
                return thumbnail

        class StaticJobs:
            submitted: tuple[Path, float, float] | None = None
            submitted_audio: tuple[int | None, bool] | None = None

            def submit_clip(
                self, path: Path, end: float, duration: float,
                audio_stream: int | None = 0, optional_audio: bool = True,
                subtitle: object = None,
            ) -> dict[str, object]:
                self.submitted = (path, end, duration)
                self.submitted_audio = (audio_stream, optional_audio)
                return {
                    "id": "test-job",
                    "kind": "clip",
                    "status": "queued",
                    "filename": "Generated Clip.mp4",
                }

            def get(self, job_id: str) -> dict[str, object] | None:
                if job_id != "test-job":
                    return None
                return {
                    "id": job_id,
                    "kind": "clip",
                    "status": "complete",
                    "filename": "Generated Clip.mp4",
                    "server_path": str(self_exports / "clips" / "Generated Clip.mp4"),
                    "size": 1234,
                }

        self_exports = self.exports
        self.jobs = StaticJobs()

        settings = Settings(
            root=self.root,
            token="test-token",
            public_base_url=None,
            extensions=frozenset({".mkv"}),
            export_root=self.exports,
            jobs=self.jobs,
            thumbnailer=StaticThumbnailer(),
        )
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(settings))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.tempdir.cleanup()
        self.export_tempdir.cleanup()

    def test_catalog_and_range_request(self) -> None:
        request = Request(
            f"{self.base_url}/api/files", headers={"Authorization": "Bearer test-token"}
        )
        with urlopen(request) as response:
            body = json.load(response)
        self.assertEqual([item["path"] for item in body["files"]], ["Movie.mkv"])
        self.assertTrue(body["files"][0]["url"].endswith("Movie.mkv?token=test-token"))
        self.assertTrue(
            body["files"][0]["thumbnail_url"].endswith(
                "/thumbnail/media/Movie.mkv?token=test-token"
            )
        )

        media_request = Request(
            body["files"][0]["url"], headers={"Range": "bytes=2-5"}
        )
        with urlopen(media_request) as response:
            self.assertEqual(response.status, 206)
            self.assertEqual(response.headers["Content-Range"], "bytes 2-5/10")
            self.assertEqual(response.read(), b"2345")

        thumbnail_request = Request(body["files"][0]["thumbnail_url"])
        with urlopen(thumbnail_request) as response:
            self.assertEqual(response.headers["Content-Type"], "image/jpeg")
            self.assertEqual(response.read(), b"\xff\xd8test-thumbnail\xff\xd9")

    def test_requires_token(self) -> None:
        with self.assertRaises(HTTPError) as raised:
            urlopen(f"{self.base_url}/api/files")
        self.assertEqual(raised.exception.code, 401)
        raised.exception.close()

    def test_serves_web_gallery_without_exposing_media(self) -> None:
        with urlopen(f"{self.base_url}/") as response:
            page = response.read().decode("utf-8")
            self.assertEqual(
                response.headers["Content-Type"], "text/html; charset=utf-8"
            )
            self.assertIn(
                "frame-ancestors 'none'",
                response.headers["Content-Security-Policy"],
            )
        self.assertIn('data-library="clips"', page)
        self.assertIn('data-library="screenshots"', page)
        self.assertNotIn('data-library="movies"', page)
        self.assertNotIn("stylesheet", page)

        with urlopen(f"{self.base_url}/static/app.js") as response:
            script = response.read().decode("utf-8")
            self.assertEqual(
                response.headers["Content-Type"], "text/javascript; charset=utf-8"
            )
        self.assertIn("/api/clips", script)
        self.assertIn("/api/screenshots", script)
        self.assertNotIn("/api/files", script)

    def test_catalogs_and_streams_completed_clips(self) -> None:
        request = Request(
            f"{self.base_url}/api/clips",
            headers={"Authorization": "Bearer test-token"},
        )
        with urlopen(request) as response:
            body = json.load(response)
        self.assertEqual([item["path"] for item in body["files"]], ["Saved Clip.mp4"])
        self.assertEqual(body["files"][0]["title"], "Saved Clip")
        self.assertIn("created", body["files"][0])
        self.assertTrue(
            body["files"][0]["url"].endswith(
                "/clips/Saved%20Clip.mp4?token=test-token"
            )
        )

        clip_request = Request(
            body["files"][0]["url"], headers={"Range": "bytes=2-5"}
        )
        with urlopen(clip_request) as response:
            self.assertEqual(response.status, 206)
            self.assertEqual(response.read(), b"cdef")

    def test_reusable_clip_api_returns_status_and_result_urls(self) -> None:
        request = Request(
            f"{self.base_url}/api/clips",
            data=json.dumps(
                {"path": "Movie.mkv", "end": 125.5, "duration": 15}
            ).encode(),
            method="POST",
            headers={
                "Authorization": "Bearer test-token",
                "Content-Type": "application/json",
            },
        )
        with urlopen(request) as response:
            body = json.load(response)
            self.assertEqual(response.status, 202)
            self.assertEqual(response.headers["Location"], body["status_url"])

        self.assertEqual(body["status"], "queued")
        self.assertEqual(body["status_url"], f"{self.base_url}/api/clips/jobs/test-job")
        self.assertEqual(self.jobs.submitted, (self.root / "Movie.mkv", 125.5, 15.0))

        status_request = Request(
            body["status_url"],
            headers={"Authorization": "Bearer test-token"},
        )
        with urlopen(status_request) as response:
            completed = json.load(response)
        self.assertEqual(completed["status"], "complete")
        self.assertTrue(
            completed["clip_url"].endswith(
                "/clips/Generated%20Clip.mp4?token=test-token"
            )
        )

    def test_legacy_clip_creation_route_remains_available(self) -> None:
        request = Request(
            f"{self.base_url}/api/export/clip",
            data=b'{"path":"Movie.mkv","end":20,"duration":10}',
            method="POST",
            headers={
                "Authorization": "Bearer test-token",
                "Content-Type": "application/json",
            },
        )
        with urlopen(request) as response:
            self.assertEqual(response.status, 202)
        self.assertEqual(self.jobs.submitted_audio, (0, True))

    def test_clip_api_passes_selected_audio_stream(self) -> None:
        request = Request(
            f"{self.base_url}/api/clips",
            data=b'{"path":"Movie.mkv","end":20,"audio_stream":1}',
            method="POST",
            headers={
                "Authorization": "Bearer test-token",
                "Content-Type": "application/json",
            },
        )
        with urlopen(request) as response:
            self.assertEqual(response.status, 202)
        self.assertEqual(self.jobs.submitted_audio, (1, False))

    def test_clip_api_rejects_non_finite_timestamps(self) -> None:
        request = Request(
            f"{self.base_url}/api/clips",
            data=b'{"path":"Movie.mkv","end":NaN,"duration":15}',
            method="POST",
            headers={
                "Authorization": "Bearer test-token",
                "Content-Type": "application/json",
            },
        )
        with self.assertRaises(HTTPError) as raised:
            urlopen(request)
        self.assertEqual(raised.exception.code, 400)
        raised.exception.close()

    def test_saves_authenticated_png_screenshot(self) -> None:
        png = b"\x89PNG\r\n\x1a\n" + b"test-image-data"
        request = Request(
            f"{self.base_url}/api/export/screenshot?path={quote('Movie.mkv')}",
            data=png,
            method="POST",
            headers={
                "Authorization": "Bearer test-token",
                "Content-Type": "image/png",
            },
        )
        with urlopen(request) as response:
            body = json.load(response)
        self.assertEqual(response.status, 201)
        output = Path(body["server_path"])
        self.assertEqual(output.parent, self.exports / "screenshots")
        self.assertEqual(output.read_bytes(), png)

    def test_catalogs_and_serves_screenshots(self) -> None:
        request = Request(
            f"{self.base_url}/api/screenshots",
            headers={"Authorization": "Bearer test-token"},
        )
        with urlopen(request) as response:
            body = json.load(response)
        self.assertEqual(body["files"][0]["title"], "Saved Screenshot")
        self.assertTrue(
            body["files"][0]["url"].endswith(
                "/screenshots/Saved%20Screenshot.png?token=test-token"
            )
        )
        with urlopen(body["files"][0]["url"]) as response:
            self.assertEqual(response.headers["Content-Type"], "image/png")
            self.assertEqual(response.read(), b"\x89PNG\r\n\x1a\n" + b"saved-image")


if __name__ == "__main__":
    unittest.main()
