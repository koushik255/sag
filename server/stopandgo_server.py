#!/usr/bin/env python3
"""A tiny, dependency-free media catalog and HTTP range server for mpv."""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import hmac
import json
import math
import mimetypes
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PurePosixPath
from typing import BinaryIO
from urllib.parse import parse_qs, quote, unquote, urlsplit


DEFAULT_EXTENSIONS = {
    ".3gp",
    ".avi",
    ".flv",
    ".m2ts",
    ".m4v",
    ".mkv",
    ".mov",
    ".mp4",
    ".mpeg",
    ".mpg",
    ".mts",
    ".ogm",
    ".ogv",
    ".ts",
    ".vob",
    ".webm",
    ".wmv",
}
RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")
COPY_CHUNK_SIZE = 1024 * 1024
BITMAP_SUBTITLE_CODECS = frozenset(
    {"hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle", "xsub", "dvb_teletext"}
)
SUBTITLE_TEXT_FORMATS = frozenset({"srt", "ass", "ssa", "vtt"})
SUBTITLED_SCREENSHOT_SUFFIX = " (subtitles).png"
ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
PROJECT_ENV_FILE = Path(__file__).resolve().parents[1] / ".env"
WEB_ROOT = Path(__file__).resolve().parent / "web"


def load_env_file(path: Path) -> None:
    """Load a small, dependency-free subset of dotenv syntax.

    Existing process environment values win over values in the file. Supported
    lines are KEY=VALUE or export KEY=VALUE, with optional matching quotes.
    """

    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except OSError as error:
        raise ValueError(f"cannot read environment file {path}: {error}") from error

    for line_number, raw_line in enumerate(lines, start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        if "=" not in line:
            raise ValueError(f"{path}:{line_number}: expected KEY=VALUE")
        name, value = line.split("=", 1)
        name = name.strip()
        value = value.strip()
        if not ENV_NAME_RE.fullmatch(name):
            raise ValueError(f"{path}:{line_number}: invalid variable name {name!r}")
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
            value = value[1:-1]
        os.environ.setdefault(name, value)


def preload_environment(argv: list[str] | None = None) -> Path | None:
    """Load --env-file before constructing defaults for the full parser."""

    pre_parser = argparse.ArgumentParser(add_help=False)
    pre_parser.add_argument("--env-file", type=Path)
    known, _ = pre_parser.parse_known_args(argv)
    configured = os.environ.get("STOPANDGO_ENV_FILE")
    env_file = known.env_file or (Path(configured) if configured else None)
    explicitly_configured = env_file is not None
    if env_file is None and PROJECT_ENV_FILE.is_file():
        env_file = PROJECT_ENV_FILE
    if env_file is None:
        return None
    env_file = env_file.expanduser().resolve()
    if not env_file.is_file():
        if explicitly_configured:
            raise SystemExit(f"environment file does not exist: {env_file}")
        return None
    try:
        load_env_file(env_file)
    except ValueError as error:
        raise SystemExit(str(error)) from error
    return env_file


def env_number(
    name: str,
    default: int | float,
    convert: type[int] | type[float],
) -> int | float:
    value = os.environ.get(name)
    if value is None:
        return default
    try:
        return convert(value)
    except ValueError as error:
        raise SystemExit(f"{name} must be a valid {convert.__name__}: {value!r}") from error


def redact_request_log(message: str) -> str:
    """Hide query-string credentials before writing an HTTP request log."""

    return re.sub(r"([?&]token=)[^&\s]+", r"\1[redacted]", message)


@dataclass(frozen=True)
class Settings:
    root: Path
    token: str | None
    public_base_url: str | None
    extensions: frozenset[str]
    probe: MediaProbe | None = None
    export_root: Path | None = None
    jobs: ExportJobs | None = None
    thumbnailer: ThumbnailCache | None = None


class MediaProbe:
    """Cache ffprobe results until a file's size or modification time changes."""

    def __init__(self, command: str, timeout: float = 15.0) -> None:
        self.command = command
        self.timeout = timeout
        self._cache: dict[Path, tuple[tuple[int, int], dict[str, object] | None]] = {}
        self._lock = threading.Lock()

    def inspect(self, path: Path, size: int, mtime_ns: int) -> dict[str, object] | None:
        signature = (size, mtime_ns)
        with self._lock:
            cached = self._cache.get(path)
            if cached and cached[0] == signature:
                return cached[1]

        result = self._run(path)
        with self._lock:
            self._cache[path] = (signature, result)
        return result

    def _run(self, path: Path) -> dict[str, object] | None:
        try:
            completed = subprocess.run(
                [
                    self.command,
                    "-v",
                    "error",
                    "-show_entries",
                    "stream=index,codec_type,codec_name,width,height,color_transfer:format=duration",
                    "-of",
                    "json",
                    str(path),
                ],
                check=True,
                capture_output=True,
                text=True,
                timeout=self.timeout,
            )
            payload = json.loads(completed.stdout)
        except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
            return None

        streams = payload.get("streams", [])
        video = next(
            (stream for stream in streams if stream.get("codec_type") == "video"),
            None,
        )
        if video is None:
            return None
        audio = next(
            (stream for stream in streams if stream.get("codec_type") == "audio"),
            None,
        )
        try:
            duration = round(float(payload.get("format", {}).get("duration", 0)))
        except (TypeError, ValueError):
            duration = 0
        return {
            "duration": max(0, duration),
            "width": int(video.get("width") or 0),
            "height": int(video.get("height") or 0),
            "video_codec": str(video.get("codec_name") or "").upper(),
            "audio_codec": str((audio or {}).get("codec_name") or "").upper(),
            "color_transfer": str(video.get("color_transfer") or "").lower(),
            "subtitles": [
                {
                    "index": int(stream.get("index", -1)),
                    "codec": str(stream.get("codec_name") or "").lower(),
                    "width": int(stream.get("width") or 0),
                    "height": int(stream.get("height") or 0),
                }
                for stream in streams
                if stream.get("codec_type") == "subtitle"
            ],
        }


class ExportJobs:
    def __init__(
        self,
        ffmpeg: str,
        export_root: Path,
        probe: MediaProbe | None,
    ) -> None:
        self.ffmpeg = ffmpeg
        self.export_root = export_root
        self.probe = probe
        self._executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=2, thread_name_prefix="stopandgo-export"
        )
        self._jobs: dict[str, dict[str, object]] = {}
        self._lock = threading.Lock()

    def submit_clip(
        self,
        path: Path,
        end: float,
        duration: float,
        audio_stream: int | None = 0,
        optional_audio: bool = True,
        subtitle: SubtitleRequest | None = None,
    ) -> dict[str, object]:
        job_id = secrets.token_hex(8)
        title, _ = movie_title(path)
        filename = export_filename(title, "mp4")
        output = self.export_root / "clips" / filename
        job: dict[str, object] = {
            "id": job_id,
            "kind": "clip",
            "status": "queued",
            "filename": filename,
        }
        with self._lock:
            self._jobs[job_id] = job
        self._executor.submit(
            self._create_clip,
            job_id,
            path,
            output,
            end,
            duration,
            audio_stream,
            optional_audio,
            subtitle,
        )
        return dict(job)

    def get(self, job_id: str) -> dict[str, object] | None:
        with self._lock:
            job = self._jobs.get(job_id)
            return dict(job) if job else None

    def _update(self, job_id: str, **values: object) -> None:
        with self._lock:
            self._jobs[job_id].update(values)

    def _create_clip(
        self,
        job_id: str,
        source: Path,
        output: Path,
        end: float,
        duration: float,
        audio_stream: int | None,
        optional_audio: bool,
        subtitle: SubtitleRequest | None = None,
    ) -> None:
        self._update(job_id, status="running")
        start = max(0.0, end - duration)
        actual_duration = max(0.1, end - start)
        video_filter = "format=yuv420p"
        temporary = output.with_name(f".{output.name}.{job_id}.partial")
        work_dir: Path | None = None
        try:
            stat = source.stat()
            metadata = (
                self.probe.inspect(source, stat.st_size, stat.st_mtime_ns)
                if self.probe
                else None
            )
            if metadata and metadata.get("color_transfer") in {
                "smpte2084",
                "arib-std-b67",
            }:
                video_filter = (
                    "zscale=t=linear:npl=100,format=gbrpf32le,"
                    "zscale=p=bt709,tonemap=hable:desat=0,"
                    "zscale=t=bt709:m=bt709:r=tv,format=yuv420p"
                )
            video_args = ["-map", "0:v:0", "-vf", video_filter]
            extra_inputs: list[str] = []
            if subtitle is not None:
                work_dir = Path(tempfile.mkdtemp(prefix="stopandgo-subs-"))
                extra_inputs, video_args = subtitle_video_args(
                    subtitle, source, metadata, video_filter, start, work_dir
                )
            audio_map = (
                ["-map", f"0:a:{audio_stream}{'?' if optional_audio else ''}"]
                if audio_stream is not None
                else []
            )
            completed = subprocess.run(
                [
                    self.ffmpeg,
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-y",
                    "-ss",
                    f"{start:.3f}",
                    "-i",
                    str(source),
                    *extra_inputs,
                    "-t",
                    f"{actual_duration:.3f}",
                    *video_args,
                    *audio_map,
                    "-sn",
                    "-dn",
                    "-c:v",
                    "libx264",
                    "-preset",
                    "veryfast",
                    "-crf",
                    "20",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "160k",
                    "-movflags",
                    "+faststart",
                    "-f",
                    "mp4",
                    str(temporary),
                ],
                capture_output=True,
                text=True,
                timeout=300,
            )
            if (
                completed.returncode != 0
                or not temporary.is_file()
                or temporary.stat().st_size == 0
            ):
                detail = completed.stderr.strip().splitlines()[-1:] or ["ffmpeg failed"]
                raise RuntimeError(detail[0])
            os.replace(temporary, output)
        except Exception as error:  # job errors are reported through the API
            temporary.unlink(missing_ok=True)
            self._update(job_id, status="failed", error=str(error)[:300])
            return
        finally:
            if work_dir is not None:
                shutil.rmtree(work_dir, ignore_errors=True)
        self._update(
            job_id,
            status="complete",
            server_path=str(output),
            size=output.stat().st_size,
        )


@dataclass(frozen=True)
class SubtitleRequest:
    """The subtitle track the viewer had on screen when requesting a clip."""

    stream_index: int | None = None  # absolute stream index in the source file
    text: str | None = None  # contents of an external subtitle file
    text_format: str = "srt"
    delay: float = 0.0  # mpv sub-delay in seconds


def subtitle_video_args(
    subtitle: SubtitleRequest,
    source: Path,
    metadata: dict[str, object] | None,
    video_filter: str,
    start: float,
    work_dir: Path,
) -> tuple[list[str], list[str]]:
    """Return extra ffmpeg inputs and the mapping/filter arguments that burn
    the chosen subtitles in.

    Text subtitles are rendered by libass, which reads its own copy of the file
    at absolute timestamps, so frames are temporarily shifted back to movie
    time (minus mpv's subtitle delay) while rendering. Bitmap subtitles such as
    PGS are overlaid from the same seeked input and therefore stay aligned.
    Files are referenced through fixed names in a private work directory so no
    filtergraph escaping of user paths is needed.
    """

    if subtitle.text is not None:
        subtitle_file = work_dir / f"subtitles.{subtitle.text_format}"
        subtitle_file.write_text(subtitle.text, encoding="utf-8")
        relative_index = None
    else:
        tracks = (metadata or {}).get("subtitles") or []
        if not isinstance(tracks, list):
            tracks = []
        position = next(
            (
                number
                for number, track in enumerate(tracks)
                if track.get("index") == subtitle.stream_index
            ),
            None,
        )
        if position is None:
            raise RuntimeError("selected subtitle track was not found in the file")
        track = tracks[position]
        if track.get("codec") in BITMAP_SUBTITLE_CODECS:
            width = int((metadata or {}).get("width") or 0)
            height = int((metadata or {}).get("height") or 0)
            scale = ""
            if (
                width
                and height
                and track.get("width")
                and (track.get("width"), track.get("height")) != (width, height)
            ):
                scale = f"scale={width}:{height}"
            # With a subtitle delay, read the subtitles from a second copy of
            # the input seeked to (start - delay) so they shift like in mpv.
            extra_input: list[str] = []
            subtitle_source = f"0:s:{position}"
            if subtitle.delay:
                seek = max(0.0, start - subtitle.delay)
                lead = max(0.0, subtitle.delay - start)
                extra_input = ["-ss", f"{seek:.3f}"]
                if lead:
                    extra_input += ["-itsoffset", f"{lead:.3f}"]
                extra_input += ["-i", str(source)]
                subtitle_source = f"1:s:{position}"
            graph = (
                f"[0:v:0]{video_filter}[base];"
                f"[{subtitle_source}]{scale or 'null'}[subs];"
                "[base][subs]overlay=eof_action=pass:format=auto,"
                "format=yuv420p[video]"
            )
            return extra_input, ["-filter_complex", graph, "-map", "[video]"]
        subtitle_file = work_dir / f"source{source.suffix.lower() or '.mkv'}"
        subtitle_file.symlink_to(source.resolve())
        relative_index = position

    offset = start - subtitle.delay
    subtitle_filter = f"subtitles=filename={subtitle_file}"
    if relative_index is not None:
        subtitle_filter += f":si={relative_index}"
    graph = (
        f"{video_filter},setpts=PTS-STARTPTS+{offset:.3f}/TB,"
        f"{subtitle_filter},setpts=PTS-STARTPTS"
    )
    return [], ["-map", "0:v:0", "-vf", graph]


def parse_subtitle_request(request: dict[str, object]) -> SubtitleRequest | None:
    """Validate the optional subtitle fields of a clip request.

    ``subtitle_stream`` is the absolute stream index of an embedded track (mpv's
    ``ff-index``); ``subtitle_text`` with ``subtitle_format`` carries an external
    subtitle file. ``subtitle_delay`` mirrors mpv's ``sub-delay``.
    """

    stream = request.get("subtitle_stream")
    text = request.get("subtitle_text")
    if stream is None and text is None:
        return None
    if stream is not None and text is not None:
        raise ValueError("choose one subtitle source")
    delay = request.get("subtitle_delay", 0)
    if type(delay) not in (int, float) or not math.isfinite(delay) or abs(delay) > 3600:
        raise ValueError("invalid subtitle delay")
    if stream is not None:
        if type(stream) is not int or not 0 <= stream <= 1023:
            raise ValueError("invalid subtitle stream")
        return SubtitleRequest(stream_index=stream, delay=float(delay))
    text_format = str(request.get("subtitle_format", "srt")).lower()
    if not isinstance(text, str) or not text.strip():
        raise ValueError("invalid subtitle text")
    if text_format not in SUBTITLE_TEXT_FORMATS:
        raise ValueError("unsupported subtitle format")
    return SubtitleRequest(text=text, text_format=text_format, delay=float(delay))


class ThumbnailCache:
    """Create small, stable JPEG previews without rescanning video on each request."""

    def __init__(
        self,
        ffmpeg: str,
        cache_root: Path,
        probe: MediaProbe | None,
        timeout: float = 60.0,
    ) -> None:
        self.ffmpeg = ffmpeg
        self.cache_root = cache_root
        self.probe = probe
        self.timeout = timeout
        self._locks: dict[str, threading.Lock] = {}
        self._lock = threading.Lock()

    def get(self, source: Path) -> Path | None:
        try:
            stat = source.stat()
        except OSError:
            return None
        signature = f"{source.resolve()}\0{stat.st_size}\0{stat.st_mtime_ns}"
        key = hashlib.sha256(signature.encode("utf-8")).hexdigest()
        output = self.cache_root / f"{key}.jpg"
        if output.is_file() and output.stat().st_size > 0:
            return output

        with self._lock:
            item_lock = self._locks.setdefault(key, threading.Lock())
        with item_lock:
            if output.is_file() and output.stat().st_size > 0:
                return output
            return self._create(source, output, stat.st_size, stat.st_mtime_ns)

    def _create(
        self,
        source: Path,
        output: Path,
        size: int,
        mtime_ns: int,
    ) -> Path | None:
        metadata = self.probe.inspect(source, size, mtime_ns) if self.probe else None
        duration = float((metadata or {}).get("duration") or 0)
        if source.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}:
            timestamp = 0
        elif 0 < duration <= 30:
            timestamp = duration / 2
        else:
            timestamp = min(max(duration * 0.12, 5), 300)
        temporary = output.with_name(f".{output.stem}.{secrets.token_hex(4)}.partial.jpg")
        try:
            completed = subprocess.run(
                [
                    self.ffmpeg,
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-y",
                    "-ss",
                    f"{timestamp:.3f}",
                    "-i",
                    str(source),
                    "-map",
                    "0:v:0",
                    "-an",
                    "-sn",
                    "-frames:v",
                    "1",
                    "-vf",
                    "scale=640:360:force_original_aspect_ratio=decrease,"
                    "pad=640:360:(ow-iw)/2:(oh-ih)/2:color=black",
                    "-q:v",
                    "4",
                    "-f",
                    "image2",
                    str(temporary),
                ],
                capture_output=True,
                text=True,
                timeout=self.timeout,
            )
            if (
                completed.returncode != 0
                or not temporary.is_file()
                or temporary.stat().st_size == 0
            ):
                raise RuntimeError("ffmpeg did not create a thumbnail")
            os.replace(temporary, output)
            return output
        except (OSError, RuntimeError, subprocess.SubprocessError):
            temporary.unlink(missing_ok=True)
            return None


def export_filename(title: str, extension: str) -> str:
    safe = re.sub(r"[^\w .()-]+", "-", title, flags=re.UNICODE)
    safe = re.sub(r"\s+", " ", safe).strip(" .-") or "capture"
    timestamp = datetime.now().strftime("%Y-%m-%d %H.%M.%S")
    return f"{safe} - {timestamp}-{secrets.token_hex(2)}.{extension}"


def parse_extensions(value: str) -> frozenset[str]:
    extensions: set[str] = set()
    for raw in value.split(","):
        extension = raw.strip().lower()
        if not extension:
            continue
        extensions.add(extension if extension.startswith(".") else f".{extension}")
    if not extensions:
        raise argparse.ArgumentTypeError("at least one extension is required")
    return frozenset(extensions)


def file_url(
    base_url: str,
    relative_path: str,
    token: str | None,
    route: str = "media",
) -> str:
    encoded = quote(relative_path, safe="/")
    url = f"{base_url.rstrip('/')}/{route.strip('/')}/{encoded}"
    if token:
        url += f"?token={quote(token, safe='')}"
    return url


def movie_title(path: Path) -> tuple[str, str | None]:
    """Turn common release filenames into a readable title and optional year."""
    filename = path.stem
    parent = path.parent.name
    source = parent if not re.search(r"\b(?:19|20)\d{2}\b", filename) and re.search(
        r"\b(?:19|20)\d{2}\b", parent
    ) else filename
    cleaned = re.sub(r"[._]+", " ", source)
    cleaned = re.sub(r"\[[^]]*]", " ", cleaned)
    year_match = re.search(r"\b((?:19|20)\d{2})\b", cleaned)
    year = year_match.group(1) if year_match else None
    if year_match:
        cleaned = cleaned[: year_match.start()]
    else:
        cleaned = re.split(
            r"\b(?:2160p|1080p|720p|UHD|BluRay|WEBRip|WEB-DL|HDR|DV|HEVC|x26[45])\b",
            cleaned,
            maxsplit=1,
            flags=re.IGNORECASE,
        )[0]
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -()") or path.stem
    if cleaned.islower():
        cleaned = cleaned.title()
    return cleaned, year


EPISODE_PATTERNS = (
    # S01E02, S1E2, S01 E02, and multi-episode S01E01-E02 (first one counts).
    re.compile(r"\bS(?P<season>\d{1,2}) ?E(?P<episode>\d{1,3})(?: ?-? ?E\d{1,3})*\b", re.IGNORECASE),
    # 1x02. Four-digit runs such as 1920x1080 cannot match the word boundary.
    re.compile(r"\b(?P<season>\d{1,2})x(?P<episode>\d{2,3})\b"),
    # Absolute numbering: "Show - E001", "Ep 5", "Episode 12".
    re.compile(r"(?:^| )(?:E|Ep|Episode) ?(?P<episode>\d{1,3})\b", re.IGNORECASE),
)
SEASON_FOLDER = re.compile(r"^(?:Season|Series|S) ?\d{1,2}\b", re.IGNORECASE)
QUALITY_TAGS = re.compile(
    r"\b(?:2160p|1080p|720p|480p|UHD|BluRay|WEBRip|WEB-DL|WEB|HDTV|HDR|DV|HEVC|x26[45]|10-?bit)\b",
    re.IGNORECASE,
)


def _clean_episode_text(text: str) -> str:
    text = re.sub(r"\[[^]]*]", " ", text)
    text = QUALITY_TAGS.split(text, maxsplit=1)[0]
    text = re.sub(r"\(?\b(?:19|20)\d{2}\b\)?\s*$", " ", text.strip())
    text = re.sub(r"\s+", " ", text).strip(" -()")
    if text.islower():
        text = text.title()
    return text


def episode_info(relative: PurePosixPath) -> dict[str, object] | None:
    """Detect a TV episode from its library-relative path.

    Returns the show name, season (None for absolute numbering), episode
    number, and episode title when the filename carries an episode marker.
    Clients use this to fold a show's episodes into one entry.
    """
    stem = re.sub(r"[._]+", " ", relative.stem)
    for pattern in EPISODE_PATTERNS:
        match = pattern.search(re.sub(r"\[[^]]*]", lambda m: " " * len(m.group()), stem))
        if match:
            break
    else:
        return None

    show = _clean_episode_text(stem[: match.start()])
    if not show:
        # "S01E01 - Pilot.mkv": take the name from the folder, skipping a
        # "Season 1" folder when there is one.
        folders = [part for part in relative.parent.parts if part not in {"", "."}]
        while folders and SEASON_FOLDER.match(folders[-1]):
            folders.pop()
        if not folders:
            return None
        show, _ = movie_title(PurePosixPath(folders[-1] + ".dir"))
    groups = match.groupdict()
    season = groups.get("season")
    return {
        "show": show,
        "season": int(season) if season is not None else None,
        "episode": int(groups["episode"]),
        "episode_title": _clean_episode_text(stem[match.end():]) or None,
    }


def catalog(settings: Settings, base_url: str) -> tuple[list[dict[str, object]], int]:
    return catalog_directory(settings, settings.root, base_url, "media")


def clip_catalog(
    settings: Settings,
    base_url: str,
) -> tuple[list[dict[str, object]], int]:
    if settings.export_root is None:
        return [], 0
    return catalog_directory(
        settings,
        settings.export_root / "clips",
        base_url,
        "clips",
        clips=True,
    )


def screenshot_catalog(
    settings: Settings,
    base_url: str,
) -> tuple[list[dict[str, object]], int]:
    if settings.export_root is None:
        return [], 0
    root = settings.export_root / "screenshots"
    items: list[dict[str, object]] = []
    for path in root.rglob("*"):
        try:
            if path.is_symlink() or not path.is_file() or path.suffix.lower() != ".png":
                continue
            stat = path.stat()
        except OSError:
            continue
        relative = path.relative_to(root).as_posix()
        subtitled = path.name.endswith(SUBTITLED_SCREENSHOT_SUFFIX)
        title = re.sub(
            r" - \d{4}-\d{2}-\d{2} \d{2}\.\d{2}\.\d{2}-[0-9a-f]{4}( \(subtitles\))?$",
            "",
            path.stem,
        )
        items.append(
            {
                "name": path.name,
                "title": title,
                "subtitles": subtitled,
                "year": None,
                "path": relative,
                "size": stat.st_size,
                "modified": datetime.fromtimestamp(
                    stat.st_mtime, tz=timezone.utc
                ).isoformat(),
                "created": datetime.fromtimestamp(
                    stat.st_mtime, tz=timezone.utc
                ).strftime("%b %d %H:%M UTC"),
                "url": file_url(
                    base_url, relative, settings.token, "screenshots"
                ),
                "thumbnail_url": (
                    file_url(
                        base_url,
                        relative,
                        settings.token,
                        "thumbnail/screenshots",
                    )
                    if settings.thumbnailer
                    else None
                ),
            }
        )
    items.sort(key=lambda item: str(item["modified"]), reverse=True)
    return items, 0


def catalog_directory(
    settings: Settings,
    root: Path,
    base_url: str,
    route: str,
    clips: bool = False,
) -> tuple[list[dict[str, object]], int]:
    items: list[dict[str, object]] = []
    hidden = 0
    allowed_extensions = frozenset({".mp4"}) if clips else settings.extensions
    for path in root.rglob("*"):
        try:
            if path.is_symlink() or not path.is_file():
                continue
            if path.suffix.lower() not in allowed_extensions:
                continue
            stat = path.stat()
        except OSError:
            continue

        media = (
            settings.probe.inspect(path, stat.st_size, stat.st_mtime_ns)
            if settings.probe
            else {}
        )
        if media is None:
            hidden += 1
            continue

        relative = path.relative_to(root).as_posix()
        if clips:
            title = re.sub(
                r" - \d{4}-\d{2}-\d{2} \d{2}\.\d{2}\.\d{2}-[0-9a-f]{4}$",
                "",
                path.stem,
            )
            year = None
        else:
            title, year = movie_title(path)
        episode = None if clips else episode_info(PurePosixPath(relative))
        items.append(
            {
                "name": path.name,
                "title": title,
                "year": year,
                "path": relative,
                **(episode or {}),
                "size": stat.st_size,
                "modified": datetime.fromtimestamp(
                    stat.st_mtime, tz=timezone.utc
                ).isoformat(),
                "url": file_url(base_url, relative, settings.token, route),
                "thumbnail_url": (
                    file_url(
                        base_url,
                        relative,
                        settings.token,
                        f"thumbnail/{route}",
                    )
                    if settings.thumbnailer
                    else None
                ),
                "created": (
                    datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).strftime(
                        "%b %d %H:%M UTC"
                    )
                    if clips
                    else None
                ),
                **media,
            }
        )
    if clips:
        items.sort(key=lambda item: str(item["modified"]), reverse=True)
    else:
        items.sort(key=lambda item: (str(item["title"]).casefold(), str(item["path"])))
    return items, hidden


def resolve_media_path(root: Path, encoded_path: str) -> Path | None:
    return resolve_relative_path(root, unquote(encoded_path))


def resolve_relative_path(root: Path, relative_path: str) -> Path | None:
    pure = PurePosixPath(relative_path)
    if pure.is_absolute() or ".." in pure.parts:
        return None
    try:
        candidate = (root / Path(*pure.parts)).resolve()
        candidate.relative_to(root)
    except (OSError, RuntimeError, ValueError):
        return None
    if candidate.is_symlink() or not candidate.is_file():
        return None
    return candidate


def parse_range(header: str | None, size: int) -> tuple[int, int] | None:
    """Return an inclusive byte range; raise ValueError for an invalid range."""
    if header is None:
        return None
    if size <= 0:
        raise ValueError("empty resource has no satisfiable ranges")
    match = RANGE_RE.fullmatch(header.strip())
    if not match or "," in header:
        raise ValueError("only a single byte range is supported")

    first, last = match.groups()
    if not first and not last:
        raise ValueError("empty range")
    if not first:
        suffix_length = int(last)
        if suffix_length <= 0:
            raise ValueError("invalid suffix range")
        return max(0, size - suffix_length), size - 1

    start = int(first)
    end = int(last) if last else size - 1
    if start >= size or start > end:
        raise ValueError("unsatisfiable range")
    return start, min(end, size - 1)


class MediaHandler(BaseHTTPRequestHandler):
    server_version = "StopAndGo/0.1"
    settings: Settings

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        self._handle(send_body=True)

    def do_HEAD(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        self._handle(send_body=False)

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        parsed = urlsplit(self.path)
        if not self._authorized(parsed.query):
            self._send_json(
                {"error": "unauthorized"}, status=HTTPStatus.UNAUTHORIZED
            )
            return
        if parsed.path in {"/api/clips", "/api/export/clip"}:
            self._create_clip()
            return
        if parsed.path == "/api/export/screenshot":
            self._save_screenshot(parsed.query)
            return
        self._send_json({"error": "not found"}, status=HTTPStatus.NOT_FOUND)

    def _handle(self, send_body: bool) -> None:
        parsed = urlsplit(self.path)
        if parsed.path == "/healthz":
            self._send_json({"ok": True}, send_body=send_body)
            return
        if parsed.path in {"/", "/index.html"}:
            self._send_web_asset("index.html", send_body)
            return
        if parsed.path == "/static/app.js":
            self._send_web_asset("app.js", send_body)
            return
        if not self._authorized(parsed.query):
            self._send_json(
                {"error": "unauthorized"},
                status=HTTPStatus.UNAUTHORIZED,
                send_body=send_body,
            )
            return
        if parsed.path == "/api/files":
            base_url = self.settings.public_base_url or self._request_base_url()
            files, hidden = catalog(self.settings, base_url)
            self._send_json(
                {"files": files, "hidden": hidden}, send_body=send_body
            )
            return
        if parsed.path == "/api/clips":
            base_url = self.settings.public_base_url or self._request_base_url()
            files, hidden = clip_catalog(self.settings, base_url)
            self._send_json(
                {"files": files, "hidden": hidden}, send_body=send_body
            )
            return
        if parsed.path == "/api/screenshots":
            base_url = self.settings.public_base_url or self._request_base_url()
            files, hidden = screenshot_catalog(self.settings, base_url)
            self._send_json(
                {"files": files, "hidden": hidden}, send_body=send_body
            )
            return
        if parsed.path.startswith("/thumbnail/media/"):
            self._send_thumbnail(
                parsed.path.removeprefix("/thumbnail/media/"),
                send_body,
                self.settings.root,
                self.settings.extensions,
            )
            return
        if parsed.path.startswith("/thumbnail/clips/") and self.settings.export_root:
            self._send_thumbnail(
                parsed.path.removeprefix("/thumbnail/clips/"),
                send_body,
                self.settings.export_root / "clips",
                frozenset({".mp4"}),
            )
            return
        if parsed.path.startswith("/thumbnail/screenshots/") and self.settings.export_root:
            self._send_thumbnail(
                parsed.path.removeprefix("/thumbnail/screenshots/"),
                send_body,
                self.settings.export_root / "screenshots",
                frozenset({".png"}),
            )
            return
        if parsed.path.startswith("/api/export/jobs/"):
            self._send_job(parsed.path.removeprefix("/api/export/jobs/"), send_body)
            return
        if parsed.path.startswith("/api/clips/jobs/"):
            self._send_job(parsed.path.removeprefix("/api/clips/jobs/"), send_body)
            return
        if parsed.path.startswith("/media/"):
            self._send_media(parsed.path.removeprefix("/media/"), send_body)
            return
        if parsed.path.startswith("/clips/") and self.settings.export_root:
            self._send_media(
                parsed.path.removeprefix("/clips/"),
                send_body,
                self.settings.export_root / "clips",
                frozenset({".mp4"}),
            )
            return
        if parsed.path.startswith("/screenshots/") and self.settings.export_root:
            self._send_image(
                parsed.path.removeprefix("/screenshots/"),
                send_body,
                self.settings.export_root / "screenshots",
            )
            return
        self._send_json(
            {"error": "not found"},
            status=HTTPStatus.NOT_FOUND,
            send_body=send_body,
        )

    def _authorized(self, query: str) -> bool:
        expected = self.settings.token
        if not expected:
            return True
        authorization = self.headers.get("Authorization", "")
        supplied = authorization.removeprefix("Bearer ") if authorization.startswith("Bearer ") else ""
        if not supplied:
            supplied = parse_qs(query).get("token", [""])[0]
        return hmac.compare_digest(supplied, expected)

    def _request_base_url(self) -> str:
        forwarded_proto = self.headers.get("X-Forwarded-Proto", "").split(",", 1)[0]
        scheme = forwarded_proto.strip() or "http"
        host = self.headers.get("Host", "127.0.0.1")
        return f"{scheme}://{host}"

    def _read_body(self, maximum: int) -> bytes | None:
        try:
            length = int(self.headers.get("Content-Length", "-1"))
        except ValueError:
            length = -1
        if length < 0 or length > maximum:
            self._send_json(
                {"error": "invalid content length"},
                status=HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
            )
            return None
        return self.rfile.read(length)

    def _create_clip(self) -> None:
        if not self.settings.jobs:
            self._send_json(
                {"error": "exports are disabled"},
                status=HTTPStatus.SERVICE_UNAVAILABLE,
            )
            return
        body = self._read_body(8 * 1024 * 1024)
        if body is None:
            return
        try:
            request = json.loads(body)
            subtitle = parse_subtitle_request(request)
            relative = request["path"]
            end = float(request["end"])
            duration = float(request.get("duration", 15))
            audio_stream = request.get("audio_stream", 0)
            if audio_stream is not None and (
                type(audio_stream) is not int or not 0 <= audio_stream <= 127
            ):
                raise ValueError
            if (
                not isinstance(relative, str)
                or not math.isfinite(end)
                or not math.isfinite(duration)
                or not (1 <= duration <= 60)
                or end < 0
            ):
                raise ValueError
        except (AttributeError, KeyError, TypeError, ValueError, json.JSONDecodeError):
            self._send_json(
                {"error": "invalid clip request"}, status=HTTPStatus.BAD_REQUEST
            )
            return
        path = resolve_relative_path(self.settings.root, relative)
        if path is None or path.suffix.lower() not in self.settings.extensions:
            self._send_json(
                {"error": "media file not found"}, status=HTTPStatus.NOT_FOUND
            )
            return
        job = self.settings.jobs.submit_clip(
            path,
            end=end,
            duration=duration,
            audio_stream=audio_stream,
            optional_audio="audio_stream" not in request,
            subtitle=subtitle,
        )
        response = self._clip_job_response(job)
        self._send_json(
            response,
            status=HTTPStatus.ACCEPTED,
            headers={"Location": str(response["status_url"])},
        )

    def _save_screenshot(self, query: str) -> None:
        if not self.settings.export_root:
            self._send_json(
                {"error": "exports are disabled"},
                status=HTTPStatus.SERVICE_UNAVAILABLE,
            )
            return
        params = parse_qs(query)
        relative = params.get("path", [""])[0]
        source = resolve_relative_path(self.settings.root, relative)
        if source is None:
            self._send_json(
                {"error": "media file not found"}, status=HTTPStatus.NOT_FOUND
            )
            return
        if self.headers.get_content_type() != "image/png":
            self._send_json(
                {"error": "screenshot must be a PNG"},
                status=HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
            )
            return
        body = self._read_body(50 * 1024 * 1024)
        if body is None:
            return
        if len(body) < 8 or body[:8] != b"\x89PNG\r\n\x1a\n":
            self._send_json(
                {"error": "invalid PNG"}, status=HTTPStatus.BAD_REQUEST
            )
            return
        pair = params.get("pair", [""])[0]
        if pair:
            # A second capture of the same frame (e.g. with subtitles) is saved
            # beside the first one so the two sort and read as a pair.
            screenshots = self.settings.export_root / "screenshots"
            if (
                "/" in pair
                or "\\" in pair
                or not pair.endswith(".png")
                or pair.endswith(SUBTITLED_SCREENSHOT_SUFFIX)
                or pair.startswith(".")
                or not (screenshots / pair).is_file()
            ):
                self._send_json(
                    {"error": "invalid screenshot pair"},
                    status=HTTPStatus.BAD_REQUEST,
                )
                return
            filename = pair.removesuffix(".png") + SUBTITLED_SCREENSHOT_SUFFIX
        else:
            title, _ = movie_title(source)
            filename = export_filename(title, "png")
        output = self.settings.export_root / "screenshots" / filename
        try:
            with output.open("xb") as destination:
                destination.write(body)
        except OSError:
            self._send_json(
                {"error": "could not save screenshot"},
                status=HTTPStatus.INTERNAL_SERVER_ERROR,
            )
            return
        self._send_json(
            {
                "status": "complete",
                "filename": filename,
                "server_path": str(output),
                "size": len(body),
            },
            status=HTTPStatus.CREATED,
        )

    def _send_job(self, job_id: str, send_body: bool) -> None:
        job = self.settings.jobs.get(job_id) if self.settings.jobs else None
        if not job:
            self._send_json(
                {"error": "job not found"},
                status=HTTPStatus.NOT_FOUND,
                send_body=send_body,
            )
            return
        self._send_json(self._clip_job_response(job), send_body=send_body)

    def _clip_job_response(self, job: dict[str, object]) -> dict[str, object]:
        """Add client-facing links to the internal export job state."""

        response = dict(job)
        job_id = str(job["id"])
        base_url = self.settings.public_base_url or self._request_base_url()
        response["status_url"] = (
            f"{base_url.rstrip('/')}/api/clips/jobs/{quote(job_id, safe='')}"
        )
        filename = job.get("filename")
        if job.get("status") == "complete" and isinstance(filename, str):
            response["clip_url"] = file_url(
                base_url,
                filename,
                self.settings.token,
                "clips",
            )
        return response

    def _send_json(
        self,
        value: object,
        status: HTTPStatus = HTTPStatus.OK,
        send_body: bool = True,
        headers: dict[str, str] | None = None,
    ) -> None:
        body = json.dumps(value, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for name, header_value in (headers or {}).items():
            self.send_header(name, header_value)
        self.end_headers()
        if send_body:
            self.wfile.write(body)

    def _send_web_asset(self, name: str, send_body: bool) -> None:
        content_types = {
            "index.html": "text/html; charset=utf-8",
            "app.js": "text/javascript; charset=utf-8",
        }
        if name not in content_types:
            self._send_json(
                {"error": "not found"},
                status=HTTPStatus.NOT_FOUND,
                send_body=send_body,
            )
            return
        try:
            body = (WEB_ROOT / name).read_bytes()
        except OSError:
            self._send_json(
                {"error": "web gallery unavailable"},
                status=HTTPStatus.INTERNAL_SERVER_ERROR,
                send_body=send_body,
            )
            return
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_types[name])
        self.send_header("Content-Length", str(len(body)))
        cache_control = (
            "no-store" if name == "index.html" else "private, max-age=3600"
        )
        self.send_header("Cache-Control", cache_control)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'none'; "
            "img-src 'self' data: http: https:; media-src 'self' http: https:; "
            "connect-src 'self'; object-src 'none'; base-uri 'none'; "
            "frame-ancestors 'none'",
        )
        self.end_headers()
        if send_body:
            self.wfile.write(body)

    def _send_media(
        self,
        encoded_path: str,
        send_body: bool,
        root: Path | None = None,
        extensions: frozenset[str] | None = None,
    ) -> None:
        path = resolve_media_path(root or self.settings.root, encoded_path)
        allowed_extensions = extensions or self.settings.extensions
        if path is None or path.suffix.lower() not in allowed_extensions:
            self._send_json(
                {"error": "file not found"},
                status=HTTPStatus.NOT_FOUND,
                send_body=send_body,
            )
            return

        try:
            size = path.stat().st_size
            selected_range = parse_range(self.headers.get("Range"), size)
        except ValueError:
            self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
            self.send_header("Content-Range", f"bytes */{size}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        except OSError:
            self._send_json(
                {"error": "file unavailable"},
                status=HTTPStatus.NOT_FOUND,
                send_body=send_body,
            )
            return

        start, end = selected_range or (0, size - 1)
        length = max(0, end - start + 1)
        self.send_response(
            HTTPStatus.PARTIAL_CONTENT if selected_range else HTTPStatus.OK
        )
        content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        self.send_header("Content-Type", content_type)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        self.send_header("Content-Disposition", f"inline; filename*=UTF-8''{quote(path.name)}")
        if selected_range:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()

        if not send_body or length == 0:
            return
        try:
            with path.open("rb") as source:
                self._copy_range(source, start, length)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send_thumbnail(
        self,
        encoded_path: str,
        send_body: bool,
        root: Path,
        extensions: frozenset[str],
    ) -> None:
        source = resolve_media_path(root, encoded_path)
        if source is None or source.suffix.lower() not in extensions:
            self._send_json(
                {"error": "file not found"},
                status=HTTPStatus.NOT_FOUND,
                send_body=send_body,
            )
            return
        if not self.settings.thumbnailer:
            self._send_json(
                {"error": "thumbnails are disabled"},
                status=HTTPStatus.SERVICE_UNAVAILABLE,
                send_body=send_body,
            )
            return
        thumbnail = self.settings.thumbnailer.get(source)
        if thumbnail is None:
            self._send_json(
                {"error": "could not create thumbnail"},
                status=HTTPStatus.INTERNAL_SERVER_ERROR,
                send_body=send_body,
            )
            return
        try:
            size = thumbnail.stat().st_size
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(size))
            self.send_header("Cache-Control", "private, max-age=86400")
            self.end_headers()
            if send_body:
                with thumbnail.open("rb") as source_file:
                    shutil.copyfileobj(source_file, self.wfile, COPY_CHUNK_SIZE)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except OSError:
            pass

    def _send_image(
        self,
        encoded_path: str,
        send_body: bool,
        root: Path,
    ) -> None:
        image = resolve_media_path(root, encoded_path)
        if image is None or image.suffix.lower() != ".png":
            self._send_json(
                {"error": "image not found"},
                status=HTTPStatus.NOT_FOUND,
                send_body=send_body,
            )
            return
        try:
            size = image.stat().st_size
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(size))
            self.send_header("Cache-Control", "private, max-age=3600")
            self.end_headers()
            if send_body:
                with image.open("rb") as source_file:
                    shutil.copyfileobj(source_file, self.wfile, COPY_CHUNK_SIZE)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _copy_range(self, source: BinaryIO, start: int, length: int) -> None:
        source.seek(start)
        remaining = length
        while remaining:
            chunk = source.read(min(COPY_CHUNK_SIZE, remaining))
            if not chunk:
                break
            self.wfile.write(chunk)
            remaining -= len(chunk)

    def log_message(self, fmt: str, *args: object) -> None:
        message = redact_request_log(fmt % args)
        sys.stderr.write(
            f"{self.log_date_time_string()} {self.client_address[0]} {message}\n"
        )


def make_handler(settings: Settings) -> type[MediaHandler]:
    class ConfiguredMediaHandler(MediaHandler):
        pass

    ConfiguredMediaHandler.settings = settings
    return ConfiguredMediaHandler


def build_parser(env_file: Path | None = None) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--env-file",
        type=Path,
        default=env_file,
        help="dotenv file (defaults to the project .env when present)",
    )
    root_default = os.environ.get("STOPANDGO_ROOT")
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(root_default) if root_default else None,
        help="media directory (or STOPANDGO_ROOT)",
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("STOPANDGO_HOST", "127.0.0.1"),
        help="listen address (or STOPANDGO_HOST)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=env_number("STOPANDGO_PORT", 8765, int),
        help="listen port (or STOPANDGO_PORT)",
    )
    parser.add_argument(
        "--token",
        default=os.environ.get("STOPANDGO_TOKEN"),
        help="optional bearer token (or set STOPANDGO_TOKEN)",
    )
    parser.add_argument(
        "--public-base-url",
        default=os.environ.get("STOPANDGO_PUBLIC_BASE_URL"),
        help="URL clients use, e.g. https://media.example.ts.net",
    )
    extension_default = os.environ.get("STOPANDGO_EXTENSIONS")
    parser.add_argument(
        "--extensions",
        type=parse_extensions,
        default=(
            parse_extensions(extension_default)
            if extension_default
            else frozenset(DEFAULT_EXTENSIONS)
        ),
        help="comma-separated allowed extensions",
    )
    parser.add_argument(
        "--ffprobe",
        default=os.environ.get("STOPANDGO_FFPROBE") or shutil.which("ffprobe"),
        help="ffprobe executable used to hide invalid media",
    )
    parser.add_argument(
        "--no-validate",
        action="store_true",
        help="show files without validating them with ffprobe",
    )
    parser.add_argument(
        "--probe-timeout",
        type=float,
        default=env_number("STOPANDGO_PROBE_TIMEOUT", 15.0, float),
        help="seconds allowed to inspect each changed file",
    )
    export_default = os.environ.get("STOPANDGO_EXPORT_ROOT")
    parser.add_argument(
        "--export-root",
        type=Path,
        default=Path(export_default) if export_default else None,
        help="directory for server-side clips and screenshots",
    )
    parser.add_argument(
        "--ffmpeg",
        default=os.environ.get("STOPANDGO_FFMPEG") or shutil.which("ffmpeg"),
        help="ffmpeg executable used for server-side clips",
    )
    return parser


def main() -> None:
    env_file = preload_environment()
    args = build_parser(env_file).parse_args()
    if args.root is None:
        raise SystemExit(
            "media root is required: set STOPANDGO_ROOT in .env or pass --root"
        )
    root = args.root.expanduser().resolve()
    if not root.is_dir():
        raise SystemExit(f"media root is not a directory: {root}")
    if not args.no_validate and not args.ffprobe:
        raise SystemExit("ffprobe is required for validation (or use --no-validate)")
    export_root = args.export_root.expanduser().resolve() if args.export_root else None
    if export_root and not args.ffmpeg:
        raise SystemExit("ffmpeg is required when --export-root is configured")
    if export_root:
        (export_root / "clips").mkdir(parents=True, exist_ok=True)
        (export_root / "screenshots").mkdir(parents=True, exist_ok=True)
        (export_root / "thumbnails").mkdir(parents=True, exist_ok=True)
    probe = (
        None
        if args.no_validate
        else MediaProbe(args.ffprobe, timeout=args.probe_timeout)
    )
    settings = Settings(
        root=root,
        token=args.token or None,
        public_base_url=args.public_base_url,
        extensions=args.extensions,
        probe=probe,
        export_root=export_root,
        jobs=ExportJobs(args.ffmpeg, export_root, probe) if export_root else None,
        thumbnailer=(
            ThumbnailCache(args.ffmpeg, export_root / "thumbnails", probe)
            if export_root
            else None
        ),
    )
    server = ThreadingHTTPServer((args.host, args.port), make_handler(settings))
    server.daemon_threads = True
    host, port = server.server_address[:2]
    print(f"StopAndGo serving {root} on http://{host}:{port}", flush=True)
    if not settings.token:
        print("Warning: no application token configured", file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
