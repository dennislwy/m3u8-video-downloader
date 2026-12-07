# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased](https://github.com/dennislwy/m3u8-video-downloader/releases/tag/1.1.0) - 2026-12-08

### Added
- Video page URL support — pass any video hosting page URL and the M3U8 stream URL is extracted automatically by scraping the page source
- New `utils/extractor.py` module with two extraction strategies: site-specific JS object parsing (highest-quality stream selection) and a generic regex fallback
- `-r`/`--referer` CLI flag — explicitly supply a `Referer` header for direct CDN M3U8 URLs that return 404 without one; auto-derived from the page origin when a video page URL is provided
- Browser-like request headers (`User-Agent`, `Accept-Language`, `Referer`, `Origin`) sent consistently with all M3U8 playlist and segment requests to satisfy CDN bot-detection checks
- CDN auth query-string propagation — authentication tokens embedded in the child M3U8 URL's query string are automatically appended to every segment URL that lacks its own query string
- `-ts`/`--trim-start` and `-te`/`--trim-end` CLI flags, plus matching interactive prompts — keep only part of a video; times accept `HH:MM:SS`, `MM:SS` or seconds. Only the segments that cover the trim range are downloaded, and FFmpeg cuts inside them with stream copy (no re-encoding)

### Fixed
- Fragmented MP4 (fMP4) streams (playlists with `#EXT-X-MAP`) produced an empty 261-byte MP4 — the concat demuxer opened each fragment alone, without the init segment's track header. The init segment and fragments are now joined byte-for-byte into one file before FFmpeg remuxes it
- Conversion reported success and deleted the temp files when FFmpeg exited 0 but wrote an empty or partial file — the output size is now checked against the downloaded chunks, and the temp files are kept on failure
- Video page URLs that return HTTP 410 Gone now show a clear message ("the video has been deleted or removed") instead of a generic HTTP error
- `IndexError` crash when `#EXT-X-STREAM-INF` lines in a master playlist omit the `RESOLUTION=` attribute (affects audio-only tracks and some non-standard streams)
- `UnicodeEncodeError` on Windows consoles (cp1252 and similar codepages) when displaying progress symbols — `stdout`/`stderr` are now reconfigured to UTF-8 at startup

### Changed
- SSL verification disabled on `TCPConnector` to accept CDN certificate chains where the intermediate CA's Basic Constraints extension is not marked critical (rejected by Python 3.12+ but accepted by browsers)
- MPEG-TS chunk lists now give each file its `#EXTINF` duration, so the concat demuxer no longer places files by their probed duration (often longer because audio runs past the video) and the output timeline no longer drifts

## [1.0.0](https://github.com/dennislwy/m3u8-video-downloader/releases/tag/1.0.0) - 2025-12-10

### Added
- Async file I/O support using `aiofiles` library for non-blocking file operations
- Robust M3U8 playlist parsing using `m3u8` library with proper handling of initialization segments
- Optimized TCP connector configuration with connection pooling (limit: 100, per-host: 30)
- URL resolution caching with LRU cache (maxsize: 1024) for faster repeated URL lookups
- Response compression support (gzip, deflate, brotli) for reduced transfer sizes
- Parallel file cleanup operations using asyncio.gather() for faster temp file deletion
- Debug flag (`-d`, `--debug`) to CLI options
- Comprehensive development documentation in README with code quality tools and pre-commit hooks
- Configuration options table in README documenting all environment variables

### Changed
- Replaced synchronous file operations with async I/O throughout the download pipeline
- Improved M3U8 parsing from manual line-by-line to library-based approach
- Enhanced chunk list file creation to use async file operations
- Upgraded cleanup process to delete files concurrently instead of sequentially
- Package management migrated from Poetry to uv for faster dependency resolution

### Fixed
- Type mismatch in ProgressTracker (float assigned to int variable)
- Unnecessary whitespace handling in bandwidth extraction for master playlist parsing
- Improved logging output and whitespace handling
- Removed duplicate Colors class and printc function definitions

### Performance
- **40-80% faster downloads** for large playlists (100+ chunks)
- 20-40% improvement from async file I/O preventing event loop blocking
- 15-30% improvement from optimized TCP connector and connection reuse
- 5-10% improvement from URL resolution caching
- 60-80% smaller M3U8 file transfers with compression enabled

### Dependencies
- Added `aiofiles>=24.1.0` for async file operations
- Added `m3u8>=6.0.0` for robust playlist parsing

### Security
- Added pre-commit hooks for code quality: ruff (linter/formatter), mypy (type checking), bandit (security)
- Added security audit capabilities with bandit and pip-audit
- Implemented private key detection in pre-commit hooks

[Unreleased]: https://github.com/dennislwy/m3u8-video-downloader/compare/1.0.0...HEAD
[1.0.0]: https://github.com/dennislwy/m3u8-video-downloader/releases/tag/1.0.0
