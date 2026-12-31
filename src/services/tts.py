"""Edge TTS service: speech from Microsoft Edge's online neural voices."""

import asyncio
import hashlib
import logging
from pathlib import Path

import edge_tts

from src.config import settings

logger = logging.getLogger(__name__)

# Edge TTS produces MP3. Earlier versions synthesized WAV with Piper; those files
# may still be in the cache, so they count toward its size and are evicted too.
CACHE_SUFFIXES = frozenset({".mp3", ".wav"})


class TTSService:
    """Service for text-to-speech conversion using Edge TTS."""

    def __init__(self) -> None:
        """Initialize the TTS service."""
        self.voice = settings.tts_voice
        self.rate = settings.tts_rate
        self.volume = settings.tts_volume
        self.timeout = settings.tts_timeout
        self.cache_dir = settings.audio_cache_dir
        self.max_cache_size_bytes = settings.audio_cache_max_size_mb * 1024 * 1024
        settings.ensure_audio_cache_dir()

    def _cache_files(self) -> list[Path]:
        """List the cached audio files."""
        return [f for f in self.cache_dir.iterdir() if f.suffix in CACHE_SUFFIXES and f.is_file()]

    def _get_cache_size(self) -> int:
        """Get the total size of cached audio files in bytes.

        Returns:
            Total size of all audio files in cache directory
        """
        total_size = 0
        for audio_file in self._cache_files():
            try:
                total_size += audio_file.stat().st_size
            except OSError:
                pass  # File may have been deleted
        return total_size

    def _enforce_cache_limit(self) -> int:
        """Enforce cache size limit using LRU eviction.

        Deletes oldest files (by modification time) until cache size
        is below the configured limit.

        Returns:
            Number of files deleted
        """
        if self.max_cache_size_bytes == 0:
            return 0  # Unlimited cache

        deleted_count = 0
        current_size = self._get_cache_size()

        if current_size <= self.max_cache_size_bytes:
            return 0  # Within limit

        # Get all cache files sorted by modification time (oldest first)
        cache_files = sorted(self._cache_files(), key=lambda f: f.stat().st_mtime)

        for audio_file in cache_files:
            if current_size <= self.max_cache_size_bytes:
                break

            try:
                file_size = audio_file.stat().st_size
                audio_file.unlink()
                current_size -= file_size
                deleted_count += 1
                logger.info(f"LRU eviction: deleted {audio_file.name} ({file_size} bytes)")
            except OSError as e:
                logger.warning(f"Failed to delete {audio_file}: {e}")

        if deleted_count > 0:
            logger.info(
                f"Cache cleanup: deleted {deleted_count} files, "
                f"new size: {current_size / 1024 / 1024:.1f} MB"
            )

        return deleted_count

    def _get_cache_filename(self, text: str) -> str:
        """Generate a cache filename based on text hash.

        Args:
            text: The text to convert to speech

        Returns:
            Filename for the cached audio file
        """
        # Create a hash of the text and TTS settings
        content = f"{text}_{self.voice}_{self.rate}_{self.volume}"
        text_hash = hashlib.md5(content.encode()).hexdigest()
        return f"{text_hash}.mp3"

    async def generate_speech(
        self,
        text: str,
        use_cache: bool = True,
    ) -> Path:
        """Generate speech from text using Edge TTS.

        Args:
            text: The text to convert to speech
            use_cache: Whether to use cached audio if available

        Returns:
            Path to the generated audio file (MP3 format)

        Raises:
            Exception: If TTS generation fails or takes longer than the timeout
        """
        cache_file = self.cache_dir / self._get_cache_filename(text)

        # Return cached file if it exists and caching is enabled
        if use_cache and cache_file.exists() and cache_file.stat().st_size > 0:
            logger.info(f"Using cached audio: {cache_file}")
            return cache_file

        # The audio arrives over the network in pieces. It is written under another
        # name and renamed once complete, so a failed or interrupted download is
        # never served to the speaker or found in the cache later.
        partial_file = cache_file.with_suffix(".part")

        try:
            logger.info(f"Generating speech with Edge TTS ({self.voice}): {text[:50]}...")
            communicate = edge_tts.Communicate(
                text,
                self.voice,
                rate=self.rate,
                volume=self.volume,
            )
            async with asyncio.timeout(self.timeout):
                await communicate.save(str(partial_file))

            if partial_file.stat().st_size == 0:
                raise RuntimeError("Edge TTS returned no audio")

            partial_file.replace(cache_file)
            logger.info(
                f"Generated audio saved to: {cache_file} ({cache_file.stat().st_size} bytes)"
            )
        except Exception as e:
            logger.error(f"Failed to generate speech: {e!r}")
            raise
        finally:
            partial_file.unlink(missing_ok=True)

        # Enforce cache size limit (LRU eviction)
        self._enforce_cache_limit()
        return cache_file

    async def clear_cache(self, max_age_days: int | None = None) -> int:
        """Clear old cached audio files.

        Args:
            max_age_days: Only delete files older than this many days.
                         If None, delete all cached files.

        Returns:
            Number of files deleted
        """
        import time

        deleted_count = 0

        for audio_file in self._cache_files():
            should_delete = False

            if max_age_days is None:
                should_delete = True
            else:
                file_age_days = (time.time() - audio_file.stat().st_mtime) / 86400
                if file_age_days > max_age_days:
                    should_delete = True

            if should_delete:
                try:
                    audio_file.unlink()
                    deleted_count += 1
                    logger.info(f"Deleted cached file: {audio_file}")
                except Exception as e:
                    logger.error(f"Failed to delete {audio_file}: {e}")

        logger.info(f"Cleared {deleted_count} cached audio files")
        return deleted_count
