import argparse
import asyncio
import dataclasses
import os
import shutil
import sys
import time
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urljoin, urlparse

import aiofiles
import aiohttp
import ffmpeg  # type: ignore
import m3u8

from utils.colors import Colors, printc
from utils.download import download_file, download_files
from utils.extractor import BROWSER_HEADERS, extract_m3u8_from_page, is_direct_m3u8_url


@dataclasses.dataclass
class Config:
    """Configuration settings for the downloader"""

    # Directory to save downloaded chunk files
    temp_dir: str = os.getenv("M3U8_TEMP_DIR", "temp")

    # Maximum number of concurrent download tasks
    max_concurrent: int = int(os.getenv("M3U8_MAX_CONCURRENT", "6"))

    # Maximum number of retries for downloading files
    max_retries: int = int(os.getenv("M3U8_MAX_RETRIES", "3"))

    # Chunk byte size for downloading files
    chunk_size: int = int(os.getenv("M3U8_CHUNK_SIZE", "8192"))

    # Timeout settings for aiohttp requests
    timeout_total: int = int(os.getenv("M3U8_TIMEOUT_TOTAL", "30"))
    # Timeout for establishing a connection
    timeout_connect: int = int(os.getenv("M3U8_TIMEOUT_CONNECT", "10"))


@dataclasses.dataclass
class MediaPlaylist:
    """The downloadable parts of a media playlist."""

    # Initialization segment URL; set only for fragmented MP4 (fMP4) streams
    init_url: str | None
    # Media segment URLs in playback order
    segment_urls: list[str]
    # Duration of each media segment in seconds (from #EXTINF)
    segment_durations: list[float]
    # Extra HTTP headers to send with every segment request
    headers: dict[str, str]


class TrimPlan(NamedTuple):
    """The segments to download for a trimmed clip, and where to cut inside them."""

    # Index of the first segment to download
    first: int
    # Index after the last segment to download
    stop: int
    # Seconds from the start of the first downloaded segment to the clip start
    offset: float
    # Length of the clip in seconds
    duration: float


def parse_timestamp(value: str) -> float:
    """Parses a time such as '01:06:19', '06:19', '379' or '379.5' into seconds.

    Args:
        value (str): The time as HH:MM:SS, MM:SS or seconds; seconds can have a fraction.

    Returns:
        float: The time in seconds.

    Raises:
        ValueError: If the value is not a valid time.
    """
    error = f"Invalid time '{value}': use HH:MM:SS, MM:SS or seconds"
    parts = value.strip().split(":")
    if len(parts) > 3:
        raise ValueError(error)
    try:
        numbers = [float(part) for part in parts]
    except ValueError:
        raise ValueError(error) from None
    # Minutes and seconds after the first field must be below 60
    if any(n < 0 for n in numbers) or any(n >= 60 for n in numbers[1:]):
        raise ValueError(error)
    seconds = 0.0
    for number in numbers:
        seconds = seconds * 60 + number
    return seconds


def format_timestamp(seconds: float) -> str:
    """Formats seconds as HH:MM:SS, with milliseconds only when they are not zero.

    Args:
        seconds (float): The time in seconds.

    Returns:
        str: The formatted time, e.g. '01:06:19' or '00:00:12.500'.
    """
    hours, rest = divmod(round(seconds * 1000), 3_600_000)
    minutes, rest = divmod(rest, 60_000)
    secs, millis = divmod(rest, 1000)
    text = f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{text}.{millis:03d}" if millis else text


def plan_trim(durations: list[float], start: float, end: float | None) -> TrimPlan:
    """Selects the segments that cover the time range [start, end].

    Args:
        durations (list[float]): Duration of each segment in seconds, in playback order.
        start (float): Clip start in seconds from the beginning of the video.
        end (float | None): Clip end in seconds, or None for the end of the video. A value
            past the end of the video is clamped to the end.

    Returns:
        TrimPlan: The segment range to download and the cut points inside it.

    Raises:
        ValueError: If start is not before end (after clamping end to the video length).
    """
    total = sum(durations)
    if end is None or end > total:
        end = total
    if start >= end:
        raise ValueError(
            f"Trim start {format_timestamp(start)} is not before trim end "
            f"{format_timestamp(end)} (video length {format_timestamp(total)})"
        )

    first, stop, first_start = 0, 0, 0.0
    segment_start = 0.0
    for index, duration in enumerate(durations):
        segment_end = segment_start + duration
        if segment_end <= start:
            # Segment ends before the clip starts: skip it
            first, first_start = index + 1, segment_end
        if segment_start < end:
            # Segment starts before the clip ends: keep it
            stop = index + 1
        segment_start = segment_end

    return TrimPlan(first, stop, start - first_start, end - start)


# Create global config instance
config = Config()

# Create a temporary directory (if not exist)
os.makedirs(config.temp_dir, exist_ok=True)


async def main(
    m3u8_url: str,
    output_file: str | None = None,
    output_dir: str | None = None,
    referer: str | None = None,
    trim_start: float | None = None,
    trim_end: float | None = None,
) -> None:
    """
    Downloads and converts a video from an m3u8 URL to an mp4 file.

    This function downloads an m3u8 file from the given URL, parses it to extract the URLs of the
    chunk files, downloads the chunk files, and then uses ffmpeg to convert the chunk files to a
    mp4 file. If the output file name is not provided, it generates a timestamped name. If the
    output directory is not provided, it uses the 'output' directory. It creates the output
    directory if it does not exist.

    Args:
        m3u8_url (str): The URL of the m3u8 file.
        output_file (str, optional): The name of the output mp4 file. If not provided, a timestamped
        name will be used. Defaults to None.
        output_dir (str, optional): The directory where the output file will be saved. If not
        provided, the 'output' directory will be used. Defaults to None.
        referer (str, optional): Referer URL to send with CDN requests. Defaults to None.
        trim_start (float, optional): Clip start in seconds. Only the segments inside the
        trim range are downloaded. Defaults to None (start of the video).
        trim_end (float, optional): Clip end in seconds. Defaults to None (end of the video).

    Returns:
        None
    """
    # Generate a timestamp for the output file if not provided
    epoch_ms = str(int(time.time() * 1000))

    # If output_file is not provided, use a timestamped name
    output_file = f"{epoch_ms}-output.mp4" if output_file is None else output_file
    # Ensure the output file has the .mp4 extension
    if not output_file.endswith(".mp4"):
        output_file = f"{output_file}.mp4"

    # If output_dir is not provided, use the 'output' directory
    output_dir = "output" if output_dir is None else output_dir
    # Create the output directory if it does not exist
    os.makedirs(output_dir, exist_ok=True)

    # Configure optimized TCP connector for better performance.
    # ssl=False: some video CDNs (e.g. phncdn) use certificate chains where the
    # intermediate CA's Basic Constraints extension is not marked critical, which
    # Python 3.12+ rejects but browsers accept.  We download public content only,
    # so skipping verification is an acceptable trade-off here.
    connector = aiohttp.TCPConnector(
        limit=100,  # Total connection pool size
        limit_per_host=30,  # Per-host connection limit
        ttl_dns_cache=300,  # DNS cache TTL in seconds (5 minutes)
        enable_cleanup_closed=True,  # Clean up closed connections
        ssl=False,
    )

    # Create a session with optimized connector
    async with aiohttp.ClientSession(connector=connector) as session:
        # Download the m3u8 file and parse it to extract the URLs of the chunk files
        playlist = await download_parse_m3u8(session, m3u8_url, referer=referer)

        # When trimming, download only the segments that cover the trim range
        segment_urls = playlist.segment_urls
        trim: TrimPlan | None = None
        if trim_start is not None or trim_end is not None:
            trim = plan_trim(playlist.segment_durations, trim_start or 0.0, trim_end)
            segment_urls = segment_urls[trim.first : trim.stop]
            clip_start = trim_start or 0.0
            printc(
                f"Trim {format_timestamp(clip_start)} → "
                f"{format_timestamp(clip_start + trim.duration)}: downloading segments "
                f"{trim.first + 1}-{trim.stop} of {len(playlist.segment_urls)}",
                Colors.BLUE,
            )

        # The fMP4 init segment always comes first
        is_fmp4 = playlist.init_url is not None
        chunk_urls = (
            [playlist.init_url, *segment_urls] if playlist.init_url else segment_urls
        )

        # Download the chunk files
        await download_files(
            session,
            urls=chunk_urls,
            output_dir=config.temp_dir,
            prefix=epoch_ms,
            max_concurrent_tasks=config.max_concurrent,
            max_retries=config.max_retries,
            timeout_total=config.timeout_total,
            timeout_connect=config.timeout_connect,
            chunk_size=config.chunk_size,
            extra_headers=playlist.headers,
        )

    # Create a list of the chunk file names
    chunk_files = [f"{epoch_ms}-file{i + 1}.ts" for i in range(len(chunk_urls))]
    output_path = os.path.join(output_dir, output_file)
    chunk_paths = [
        os.path.join(config.temp_dir, chunk_file) for chunk_file in chunk_files
    ]
    # Files to delete after a successful conversion
    temp_files = list(chunk_paths)

    # A single MP4 file holding all the downloaded chunks. ffmpeg trims it, or (fMP4
    # without trim) remuxes it into the output.
    joined_file = os.path.join(config.temp_dir, f"{epoch_ms}-joined.mp4")

    if is_fmp4:
        # fMP4 fragments have no header of their own: only the init segment does.
        # The concat demuxer opens each file alone and fails on every fragment, so
        # join init + fragments byte-for-byte into one file and remux that instead.
        temp_files.append(joined_file)
        await join_chunk_files([Path(file) for file in chunk_paths], Path(joined_file))
        success = True
    else:
        # Create a text file listing all the chunk files for ffmpeg
        chunk_list_file = os.path.join(config.temp_dir, f"{epoch_ms}-chunk_list.txt")
        temp_files.append(chunk_list_file)

        # Give each file its #EXTINF duration. Without it the concat demuxer places each
        # file by its probed duration, which is often longer (audio runs past the video),
        # so the timeline drifts and trim points land on the wrong content.
        durations = playlist.segment_durations
        if trim:
            durations = durations[trim.first : trim.stop]

        # Use async file I/O for better performance
        async with aiofiles.open(chunk_list_file, "w", encoding="utf-8") as f:
            await f.writelines(
                f"file '{chunk_file}'\n"
                + (f"duration {duration:.6f}\n" if duration > 0 else "")
                for chunk_file, duration in zip(chunk_files, durations, strict=True)
            )

        if trim:
            # A seek in the concat demuxer (or in MPEG-TS) with stream copy starts at the
            # keyframe after the trim start and loses content. A seek in an MP4 starts at
            # the keyframe before it. So remux to an MP4 first and trim that.
            temp_files.append(joined_file)
            success = await convert_chunk_files_to_mp4(chunk_list_file, joined_file)
        else:
            success = await convert_chunk_files_to_mp4(chunk_list_file, output_path)

    # Convert (and trim) the joined MP4 file
    if success and (is_fmp4 or trim):
        success = await convert_chunk_files_to_mp4(
            joined_file,
            output_path,
            is_concat_list=False,
            start_offset=trim.offset if trim else None,
            duration=trim.duration if trim else None,
        )

    # ffmpeg can exit 0 yet write an empty file when demuxing fails part-way.
    # A stream copy keeps roughly the input size (scaled to the part kept when trimming),
    # so a much smaller output means failure.
    if success:
        input_bytes = sum(Path(file).stat().st_size for file in chunk_paths)
        expected_bytes = float(input_bytes)
        if trim:
            downloaded = sum(playlist.segment_durations[trim.first : trim.stop])
            if downloaded > 0:
                expected_bytes *= trim.duration / downloaded
        output_bytes = Path(output_path).stat().st_size
        if output_bytes < expected_bytes / 2:
            printc(
                f"✗ Output is {output_bytes} bytes but about {int(expected_bytes)} bytes "
                f"were expected; conversion failed. Temp files kept in '{config.temp_dir}'",
                Colors.RED,
            )
            success = False

    # If the conversion was successful, delete the temporary files
    if success:
        print("Deleting temp files")

        async def cleanup_file(filepath: str) -> None:
            """Delete a file asynchronously."""
            try:
                await asyncio.to_thread(os.remove, filepath)
            except OSError as e:
                printc(f"Warning: Could not delete {filepath}: {e}", Colors.RED)

        # Cleanup all files in parallel for better performance
        await asyncio.gather(
            *(cleanup_file(file) for file in temp_files), return_exceptions=True
        )


async def download_parse_m3u8(
    session: aiohttp.ClientSession,
    m3u8_url: str,
    referer: str | None = None,
) -> MediaPlaylist:
    """
    Downloads and parses an m3u8 file from the given URL.

    This function downloads an m3u8 file from the given URL, checks if it is a master m3u8 file,
    and if so, downloads the child m3u8 file. It then parses the m3u8 file to extract the URLs
    of the chunk files.

    Args:
        session (aiohttp.ClientSession): The aiohttp client session to use for the request.
        m3u8_url (str): The URL of the m3u8 file or a video page URL.
        referer (str, optional): Referer URL to send with CDN requests. Auto-derived from
            the page URL when input is a video page; required for some direct CDN URLs.

    Returns:
        MediaPlaylist: The init segment URL (fMP4 only), the segment URLs and durations,
            and the extra HTTP headers to use when downloading them.
    """
    original_url = m3u8_url  # remember before any extraction

    # If URL is a video page (not a direct M3U8), extract the stream URL first
    if not is_direct_m3u8_url(m3u8_url):
        extracted = await extract_m3u8_from_page(session, m3u8_url)
        if not extracted:
            raise RuntimeError(
                f"Could not extract M3U8 stream URL from page: {m3u8_url}"
            )
        m3u8_url = extracted

    # Build browser-like headers for all requests (M3U8 playlist and segments).
    # CDNs that use IP-locked or session-locked tokens (e.g. phncdn f=1) validate
    # headers on the very first request, so these must be consistent throughout.
    request_headers: dict = {
        "User-Agent": BROWSER_HEADERS["User-Agent"],
        "Accept": "*/*",
        "Accept-Language": BROWSER_HEADERS["Accept-Language"],
    }
    # Derive Referer: use explicit override > page URL origin > nothing
    effective_referer = referer
    if not effective_referer and not is_direct_m3u8_url(original_url):
        parsed_origin = urlparse(original_url)
        effective_referer = f"{parsed_origin.scheme}://{parsed_origin.netloc}/"
    if effective_referer:
        request_headers["Referer"] = effective_referer
        request_headers["Origin"] = effective_referer.rstrip("/")

    # Get the base URL from the m3u8 URL
    base_url = get_base_url(m3u8_url)  # e.g: 'https://www.example.com/path/to'
    printc(f"Base URL: '{base_url}'", Colors.BLUE)

    # Define the path to the m3u8 file in the temporary directory
    m3u8_file = os.path.join(config.temp_dir, get_filename_from_url(m3u8_url))

    # Download the m3u8 file with error handling
    if not await download_file(
        session,
        m3u8_url,
        m3u8_file,
        max_retries=config.max_retries,
        timeout_total=config.timeout_total,
        timeout_connect=config.timeout_connect,
        chunk_size=config.chunk_size,
        extra_headers=request_headers,
    ):
        raise RuntimeError(f"Failed to download M3U8 file from {m3u8_url}")

    # Check if the m3u8 file is a master m3u8 file and get the best quality url stream
    is_m3u8_master, best_stream_url = await check_parse_m3u8_master(m3u8_file)

    # If the m3u8 file is a master m3u8 file
    if is_m3u8_master:
        # Remove the original m3u8 file
        os.remove(m3u8_file)

        # Resolve the best stream URL against the base URL
        m3u8_url = resolve_url(base_url, best_stream_url)
        printc(f"Resolved child m3u8 URL: '{m3u8_url}'", Colors.BLUE)

        # download the child m3u8 file
        m3u8_file = os.path.join(config.temp_dir, get_filename_from_url(m3u8_url))
        if not await download_file(
            session,
            m3u8_url,
            m3u8_file,
            max_retries=config.max_retries,
            timeout_total=config.timeout_total,
            timeout_connect=config.timeout_connect,
            chunk_size=config.chunk_size,
            extra_headers=request_headers,
        ):
            raise RuntimeError(f"Failed to download child M3U8 file from {m3u8_url}")

        # if best_stream_url contains sub-path, e.g. '1080p/video.m3u8'
        # extract path from best_stream_url and append to base_url, e.g: 'http://example.com/1080p'
        # Extract directory path from best_stream_url
        stream_path = (
            best_stream_url.rsplit("/", 1)[0] if "/" in best_stream_url else ""
        )

        # If we found a path component, update the base_url
        if stream_path:
            base_url = f"{base_url}/{stream_path}"
            printc(f"Updated base URL: '{base_url}'", Colors.BLUE)

    # Parse the m3u8 file using the m3u8 library for robust parsing
    playlist = m3u8.load(m3u8_file)

    # Add segment map (initialization segment) if present
    # Common in fragmented MP4 (fMP4) streams
    init_url = None
    if playlist.segment_map:
        init_uri = playlist.segment_map[0].uri
        init_url = resolve_url(base_url, init_uri)
        printc(f"Found initialization segment: {init_uri}", Colors.BLUE)

    # Extract all segment URLs and durations from the playlist
    segment_urls = [resolve_url(base_url, segment.uri) for segment in playlist.segments]
    segment_durations = [float(segment.duration or 0) for segment in playlist.segments]

    printc(
        f"Extracted {len(segment_urls)} segment URLs from playlist "
        f"({format_timestamp(sum(segment_durations))})",
        Colors.GREEN,
    )

    # Propagate CDN auth query params from the child M3U8 URL to segment URLs that lack them.
    # Required for ev-h.phncdn.com where auth is in the query string, not the path segment.
    m3u8_query = urlparse(m3u8_url).query
    if m3u8_query:

        def add_query(url: str) -> str:
            return url if "?" in url else f"{url}?{m3u8_query}"

        segment_urls = [add_query(url) for url in segment_urls]
        init_url = add_query(init_url) if init_url else None

    # Remove the m3u8 file
    os.remove(m3u8_file)

    return MediaPlaylist(init_url, segment_urls, segment_durations, request_headers)


async def check_parse_m3u8_master(m3u8_file: str) -> tuple[bool, str]:
    """
    Checks if the given m3u8 file is a master playlist and extracts the URL of the highest bandwidth
    stream.

    Args:
        m3u8_file (str): _description_

    Returns:
    Args:
        m3u8_file (str): The path to the m3u8 file.

    Returns:
        Tuple[bool, str]: A tuple where the first element is a boolean indicating whether the
                          file is a master playlist and the second element is the URL of the
                          highest bandwidth stream if the file is a master playlist, or an empty
                          string otherwise.
    """
    # Example content of a master m3u8 file
    # #EXTM3U
    # #EXT-X-STREAM-INF:PROGRAM-ID=1,BANDWIDTH=111070,RESOLUTION=256x144
    # 144p.av1.mp4.m3u8
    # #EXT-X-STREAM-INF:PROGRAM-ID=1,BANDWIDTH=174190,RESOLUTION=426x240
    # 240p.av1.mp4.m3u8
    # #EXT-X-STREAM-INF:PROGRAM-ID=1,BANDWIDTH=423790,RESOLUTION=854x480
    # 480p.av1.mp4.m3u8
    # #EXT-X-STREAM-INF:PROGRAM-ID=1,BANDWIDTH=720182,RESOLUTION=1280x720
    # 720p.av1.mp4.m3u8

    # Open the m3u8 file and read it line by line
    async with aiofiles.open(m3u8_file, "r", encoding="utf-8") as f:
        get_next_line = False
        child_streams = {}
        bandwidth = 0
        async for line in f:
            # If the line starts with '#EXT-X-STREAM-INF', the file is a master playlist
            if line.startswith("#EXT-X-STREAM-INF"):
                # extract the bandwidth
                bandwidth = int(line.split("BANDWIDTH=")[1].split(",")[0])
                res_parts = line.split("RESOLUTION=")
                resolution = (
                    res_parts[1].split(",")[0].strip()
                    if len(res_parts) > 1
                    else "unknown"
                )
                get_next_line = True
            # If the previous line started with '#EXT-X-STREAM-INF',
            # this line contains URL of the stream
            elif get_next_line:
                url = line.strip()
                print(
                    f"Found stream '{url}' with bandwidth {bandwidth}, resolution {resolution}"
                )
                child_streams[bandwidth] = url
                bandwidth = 0
                get_next_line = False

        # If no line started with '#EXT-X-STREAM-INF', the file is not a master playlist
        if len(child_streams) == 0:
            return False, ""

        print(f"Found {len(child_streams)} child streams")

        # sort the childs by bandwidth
        sorted_child = dict(sorted(child_streams.items(), reverse=True))

        # Get the first item in the sorted dictionary, which is the highest bandwidth stream
        best_child = next(iter(sorted_child.items()))

        printc(
            f"Best stream is '{best_child[1]}' with bandwidth {best_child[0]}\r\n",
            Colors.BLUE,
        )
        return True, best_child[1]


def get_filename_from_url(url: str) -> str:
    """
    Extracts the filename from a given URL.

    Args:
        url (str): The URL from which to extract the filename.

    Returns:
        str: The extracted filename.

    """
    return url.split("/")[-1].split("?")[0]


def get_base_url(url: str) -> str:
    """
    Extracts the base URL from the given URL.

    Args:
        url (str): The URL from which to extract the base URL.

    Returns:
        str: The base URL.

    Example:
        >>> get_base_url('https://www.example.com/path/to/file.html')
        'https://www.example.com/path/to'
    """
    return "/".join(url.split("/")[:-1])


@lru_cache(maxsize=1024)
def resolve_url(base_url: str, target_url: str) -> str:
    """
    Resolves a target URL against a base URL, handling both relative and absolute URLs properly.

    Uses LRU cache to avoid redundant URL resolution for repeated base_url/target_url pairs,
    improving performance for playlists with hundreds of chunks.

    Args:
        base_url (str): The base URL to resolve against
        target_url (str): The target URL (can be relative or absolute)

    Returns:
        str: The resolved absolute URL

    Examples:
        >>> resolve_url('https://example.com/videos/', 'playlist.m3u8')
        'https://example.com/videos/playlist.m3u8'

        >>> resolve_url('https://example.com/videos/', 'hd/playlist.m3u8')
        'https://example.com/videos/hd/playlist.m3u8'

        >>> resolve_url('https://example.com/videos/', '/hd/playlist.m3u8')
        'https://example.com/hd/playlist.m3u8'

        >>> resolve_url('https://example.com/videos/', 'https://cdn.example.com/playlist.m3u8')
        'https://cdn.example.com/playlist.m3u8'
    """
    # Strip whitespace from both URLs
    base_url = base_url.strip()
    target_url = target_url.strip()

    if target_url.startswith(("http://", "https://")):
        # If the target URL is absolute, return it as is
        return target_url

    # add trailing slash to base_url if not present
    if not base_url.endswith("/"):
        base_url += "/"

    # Use urllib.parse.urljoin for proper URL resolution
    # This handles relative paths, absolute paths, and complex relative URLs correctly
    resolved_url = urljoin(base_url, target_url)

    return resolved_url


async def join_chunk_files(chunk_paths: list[Path], joined_file: Path) -> None:
    """Joins chunk files byte-for-byte into one file.

    HLS fMP4 segments are designed to be appended to their initialization segment,
    which gives one valid fragmented MP4 file.

    Args:
        chunk_paths (list[Path]): The chunk files in playback order, init segment first.
        joined_file (Path): The file to write.
    """

    def _join() -> None:
        with joined_file.open("wb") as out:
            for chunk_path in chunk_paths:
                with chunk_path.open("rb") as src:
                    shutil.copyfileobj(src, out)

    printc(
        f"Joining {len(chunk_paths)} fMP4 segments into '{joined_file}'", Colors.YELLOW
    )
    await asyncio.to_thread(_join)


async def convert_chunk_files_to_mp4(
    file: str,
    output: str,
    is_concat_list: bool = True,
    start_offset: float | None = None,
    duration: float | None = None,
) -> bool:
    """
    Converts a series of chunk files to a single .mp4 file using ffmpeg.

    Args:
        file (str): A text file listing the chunk files, or a single media file.
        output (str): The path to save the output .mp4 file.
        is_concat_list (bool): True if `file` is a concat demuxer list, False if it is a
            single media file to remux. Defaults to True.
        start_offset (float | None): Seconds to skip from the start of the input.
            Defaults to None (no skip).
        duration (float | None): Seconds to keep after the start. Defaults to None (all).

    Returns:
        bool: True if successful, False otherwise
    """
    input_args: dict[str, str | int] = (
        {"format": "concat", "safe": 0} if is_concat_list else {}
    )
    output_args: dict[str, str] = {"c": "copy"}
    # With stream copy, ffmpeg starts at the keyframe at or before start_offset
    if start_offset:
        input_args["ss"] = f"{start_offset:.3f}"
    if duration is not None:
        output_args["t"] = f"{duration:.3f}"
    try:
        printc(f"Converting files in '{file}' to '{output}'", Colors.YELLOW)
        # Use ffmpeg to concatenate the chunk files and save as .mp4
        (
            ffmpeg.input(file, **input_args)
            .output(output, **output_args)
            # .run_async(overwrite_output=True, pipe_stdout=True, pipe_stderr=True)
            .run(overwrite_output=True)
        )

        printc(f"✓ Finished conversion, '{output}'", Colors.GREEN)
        return True

    except ffmpeg.Error as e:
        printc(f"✗ Error converting files: {e.stderr}", Colors.RED)
        return False


def timestamp_arg(value: str) -> float:
    """Parses a time command-line argument into seconds.

    Args:
        value (str): The time as HH:MM:SS, MM:SS or seconds.

    Returns:
        float: The time in seconds.

    Raises:
        argparse.ArgumentTypeError: If the value is not a valid time.
    """
    try:
        return parse_timestamp(value)
    except ValueError as e:
        raise argparse.ArgumentTypeError(str(e)) from None


def prompt_timestamp(prompt: str) -> float | None:
    """Asks the user for an optional time. Exits the program on invalid input.

    Args:
        prompt (str): The text to show.

    Returns:
        float | None: The time in seconds, or None if the user entered nothing.
    """
    try:
        value = input(prompt).strip()
    except KeyboardInterrupt:
        printc("\n⚠ Operation cancelled by user", Colors.YELLOW)
        sys.exit(0)
    except EOFError:
        return None
    if not value:
        return None
    try:
        seconds = parse_timestamp(value)
    except ValueError as e:
        printc(f"✗ {e}", Colors.RED)
        sys.exit(1)
    printc(f"✓ Using {format_timestamp(seconds)}", Colors.GREEN)
    return seconds


if __name__ == "__main__":
    # Force UTF-8 output on Windows so Unicode symbols (✓, ✗, progress bar blocks)
    # don't crash when the console codepage is cp1252 or similar.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]

    # Create an argument parser
    parser = argparse.ArgumentParser(description="M3U8 Video Downloader")

    # Add the url argument. This argument is required.
    parser.add_argument(
        "-u", "--url", type=str, required=False, help="The M3U8 url to process"
    )

    # Add the output argument. This argument is optional.
    parser.add_argument(
        "-o", "--output", type=str, required=False, help="The output file name"
    )

    # Add the path argument. This argument is optional.
    parser.add_argument(
        "-p",
        "--path",
        type=str,
        required=False,
        help="The output directory. Defaults to 'output'",
    )

    # Add the referer argument. Required by some CDNs that validate the HTTP Referer header.
    parser.add_argument(
        "-r",
        "--referer",
        type=str,
        required=False,
        help="Referer URL sent with CDN requests (e.g. 'https://example.com/'). "
        "Auto-derived when the input URL is a video page.",
    )

    # Add the trim arguments. Only the segments inside the trim range are downloaded.
    parser.add_argument(
        "-ts",
        "--trim-start",
        type=timestamp_arg,
        required=False,
        help="Clip start as HH:MM:SS, MM:SS or seconds. Defaults to the start of the video.",
    )
    parser.add_argument(
        "-te",
        "--trim-end",
        type=timestamp_arg,
        required=False,
        help="Clip end as HH:MM:SS, MM:SS or seconds. Defaults to the end of the video.",
    )

    # Add the debug argument. This argument is optional.
    parser.add_argument("-d", "--debug", action="store_true", help="Enable debug mode")

    # Parse the arguments
    args = parser.parse_args()  # Check if we need to run in interactive mode
    interactive_mode = args.url is None or args.output is None
    debug = args.debug

    if interactive_mode and args.url is None:
        # Display interactive header
        print("=" * 62)
        printc("M3U8 Video Downloader", Colors.CYAN)
        print("=" * 62)
        printc("⚠ m3u8 URL not specified via command line", Colors.YELLOW)
        print()
        print("Please enter the m3u8 URL you want to download:")
        printc("Example: https://example.com/playlist.m3u8", Colors.BLUE)
        print("-" * 62)

    # If URL is not provided, prompt the user
    url = args.url
    if url is None:
        try:
            url = input("Enter m3u8 URL: ").strip()

            if not url:
                printc("✗ URL cannot be empty", Colors.RED)
                sys.exit(1)

            # Basic URL validation
            if not url.startswith(("http://", "https://")):
                printc("✗ URL must start with http:// or https://", Colors.RED)
                sys.exit(1)

            # Strip query parameters for validation
            query_stripped_url = url.split("?")[0]  # Simple approach
            if not query_stripped_url.endswith(".m3u8"):
                printc("⚠ URL doesn't end with .m3u8, but continuing...", Colors.YELLOW)

            printc(f"✓ Using URL: '{url}'", Colors.GREEN)

        except KeyboardInterrupt:
            printc("\n⚠ Operation cancelled by user", Colors.YELLOW)
            sys.exit(0)
        except EOFError:
            printc("✗ No input provided", Colors.RED)
            sys.exit(1)

    # If output file is not provided, prompt the user
    output_file = args.output
    if output_file is None:
        try:
            if interactive_mode:
                print()
                print("-" * 62)
            output_file = input(
                "Enter output filename (press Enter for auto-generated name): "
            ).strip()
            # If user just pressed Enter without typing anything, keep it as None
            if not output_file:
                output_file = None
                if interactive_mode:
                    printc("✓ Using auto-generated filename", Colors.GREEN)
                else:
                    printc("Using auto-generated filename", Colors.YELLOW)
            else:
                if interactive_mode:
                    # Ensure .mp4 extension for display
                    display_name = (
                        output_file
                        if output_file.endswith(".mp4")
                        else f"{output_file}.mp4"
                    )
                    printc(f"✓ Using filename: {display_name}", Colors.GREEN)
                else:
                    printc(f"Using filename: {output_file}", Colors.GREEN)
        except KeyboardInterrupt:
            printc("\n⚠ Operation cancelled by user", Colors.YELLOW)
            sys.exit(0)
        except EOFError:
            if interactive_mode:
                printc("✓ Using auto-generated filename", Colors.GREEN)
            else:
                printc(
                    "No input provided, using auto-generated filename", Colors.YELLOW
                )
            output_file = None

    # If no trim range is given, ask for one in interactive mode
    trim_start: float | None = args.trim_start
    trim_end: float | None = args.trim_end
    if interactive_mode and trim_start is None and trim_end is None:
        print()
        print("-" * 62)
        trim_start = prompt_timestamp(
            "Enter trim start (HH:MM:SS, press Enter to start at the beginning): "
        )
        trim_end = prompt_timestamp(
            "Enter trim end (HH:MM:SS, press Enter to keep until the end): "
        )
    if trim_start is not None and trim_end is not None and trim_end <= trim_start:
        printc("✗ Trim end must be after trim start", Colors.RED)
        sys.exit(1)

    # Display configuration summary in interactive mode
    if interactive_mode:
        print()
        print("=" * 62)
        printc("Final Download Configuration:", Colors.CYAN)

        # Determine output directory for display
        display_dir = args.path if args.path else "output"

        # Determine output filename for display
        if output_file:
            display_filename = (
                output_file if output_file.endswith(".mp4") else f"{output_file}.mp4"
            )
        else:
            display_filename = "auto-generated (timestamp-output.mp4)"

        print(f"  📽️  URL: '{url}'")
        print(f"  📁 Output: '{display_filename}'")
        print(f"  📂 Directory: '{display_dir}'")
        if trim_start is not None or trim_end is not None:
            display_start = format_timestamp(trim_start or 0.0)
            display_end = "end" if trim_end is None else format_timestamp(trim_end)
            print(f"  ✂️  Trim: {display_start} → {display_end}")
        print("=" * 62)
        print()

        try:
            input("Press Enter to start download or Ctrl+C to cancel...")
            print()
        except KeyboardInterrupt:
            printc("\n⚠ Operation cancelled by user", Colors.YELLOW)
            sys.exit(0)

    # Run the main function with the parsed arguments
    try:
        asyncio.run(
            main(
                m3u8_url=url,
                output_file=output_file,
                output_dir=args.path,
                referer=args.referer,
                trim_start=trim_start,
                trim_end=trim_end,
            )
        )
    except KeyboardInterrupt:
        printc("\n⚠ Download interrupted by user", Colors.YELLOW)
        sys.exit(1)
    except Exception as e:  # noqa: BLE001 - top-level CLI handler: print any error and exit
        printc(f"✗ Error: {e}", Colors.RED)
        sys.exit(1)
