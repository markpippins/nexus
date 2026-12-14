"""
Audio metadata handler using Mutagen
Enhanced for duplicate detection and quality assessment
"""

import asyncio
import hashlib
from typing import Dict, Any, Optional
import structlog

from .base import BaseMetadataHandler

logger = structlog.get_logger()


class MutagenHandler(BaseMetadataHandler):
    """Audio metadata extraction using Mutagen library"""
    
    def __init__(self):
        super().__init__()
        self.supported_extensions = [
            'mp3', 'flac', 'ogg', 'mp4', 'm4a', 'wma', 'wav', 'aac', 'opus'
        ]
    
    async def extract_metadata(self, file_path: str) -> Optional[Dict[str, Any]]:
        """Extract audio metadata using Mutagen"""
        try:
            # Import mutagen here to avoid import errors if not installed
            from mutagen import File as MutagenFile

            # Run mutagen in thread pool since it's blocking I/O
            loop = asyncio.get_event_loop()
            audio_file = await loop.run_in_executor(None, MutagenFile, file_path)

            if audio_file is None:
                return None

            metadata = self._read_common_tags(audio_file)
            self._add_technical_info(metadata, audio_file, file_path)

            return {k: v for k, v in self._clean_metadata(metadata).items() if v is not None}

        except ImportError:
            logger.error("Mutagen not installed - audio metadata extraction disabled")
            return None
        except Exception as e:
            logger.warning("Failed to extract audio metadata", file=file_path, error=str(e))
            return None

    def _read_common_tags(self, audio_file) -> Dict[str, Any]:
        """Read the standard text tags into the metadata dict."""
        return {
            'title': self._get_tag_value(audio_file, ['TIT2', 'TITLE', '\xa9nam']),
            'artist': self._get_tag_value(audio_file, ['TPE1', 'ARTIST', '\xa9ART']),
            'album': self._get_tag_value(audio_file, ['TALB', 'ALBUM', '\xa9alb']),
            'albumartist': self._get_tag_value(audio_file, ['TPE2', 'ALBUMARTIST', 'aART']),
            'date': self._get_tag_value(audio_file, ['TDRC', 'DATE', '\xa9day']),
            'year': self._get_year_from_date(audio_file),
            'genre': self._get_tag_value(audio_file, ['TCON', 'GENRE', '\xa9gen']),
            'track_number': self._get_track_number(audio_file),
            'disc_number': self._get_disc_number(audio_file),
            'total_tracks': self._get_total_tracks(audio_file),
            'total_discs': self._get_total_discs(audio_file),
        }

    def _add_technical_info(self, metadata: Dict[str, Any], audio_file, file_path: str) -> None:
        """Add codec, bitrate, duration, quality score and fingerprint."""
        info = getattr(audio_file, 'info', None)
        if not info:
            return

        duration = getattr(info, 'length', None)
        bitrate = getattr(info, 'bitrate', None)
        sample_rate = getattr(info, 'sample_rate', None)

        metadata.update({
            'duration': duration,
            'bitrate': bitrate,
            'sample_rate': sample_rate,
            'channels': getattr(info, 'channels', None),
            'bits_per_sample': getattr(info, 'bits_per_sample', None),
        })

        codec = self._detect_codec(info, file_path)
        if codec:
            metadata['codec'] = codec

        # Quality scoring for duplicate detection
        metadata['quality_score'] = self._calculate_quality_score(codec, bitrate, sample_rate)

        # Audio fingerprint for duplicate detection
        if duration and bitrate and sample_rate:
            metadata['audio_fingerprint'] = self._generate_audio_fingerprint(
                duration, bitrate, sample_rate,
                metadata.get('title', ''),
                metadata.get('artist', ''),
                metadata.get('album', ''),
            )

    def _detect_codec(self, info, file_path: str) -> Optional[str]:
        """Return the codec name from the file info, else from the extension."""
        if hasattr(info, 'codec'):
            return info.codec

        lower_path = file_path.lower()
        for suffix, codec in self.EXTENSION_CODECS:
            if suffix in lower_path:
                return codec
        return None

    def _clean_metadata(self, metadata: Dict[str, Any]) -> Dict[str, Any]:
        """Drop None values and convert scalars to strings."""
        cleaned_metadata = {}
        for key, value in metadata.items():
            if value is None:
                continue
            if isinstance(value, (list, tuple)) and len(value) > 0:
                cleaned_metadata[key] = str(value[0])
            elif not isinstance(value, (dict, list, tuple)):
                cleaned_metadata[key] = str(value) if value != '' else None
            else:
                cleaned_metadata[key] = value
        return cleaned_metadata
    
    def _get_tag_value(self, audio_file, tag_keys):
        """Get tag value trying multiple possible keys"""
        for key in tag_keys:
            if key in audio_file:
                value = audio_file[key]
                if isinstance(value, list) and len(value) > 0:
                    return value[0]
                elif value:
                    return value
        return None
    
    def _get_year_from_date(self, audio_file):
        """Extract year from various date fields"""
        date_value = self._get_tag_value(audio_file, ['TDRC', 'DATE', '\xa9day', 'YEAR'])
        if date_value:
            date_str = str(date_value)
            # Extract first 4 digits as year
            for i in range(len(date_str) - 3):
                if date_str[i:i+4].isdigit():
                    return int(date_str[i:i+4])
        return None
    
    def _get_track_number(self, audio_file):
        """Extract track number from various fields"""
        track = self._get_tag_value(audio_file, ['TRCK', 'TRACKNUMBER', 'trkn'])
        if track:
            track_str = str(track)
            # Handle "track/total" format
            if '/' in track_str:
                return int(track_str.split('/')[0])
            else:
                try:
                    return int(track_str)
                except ValueError:
                    pass
        return None
    
    def _get_disc_number(self, audio_file):
        """Extract disc number from various fields"""
        disc = self._get_tag_value(audio_file, ['TPOS', 'DISCNUMBER', 'disk'])
        if disc:
            disc_str = str(disc)
            if '/' in disc_str:
                return int(disc_str.split('/')[0])
            else:
                try:
                    return int(disc_str)
                except ValueError:
                    pass
        return None
    
    def _get_total_tracks(self, audio_file):
        """Extract total tracks from track field"""
        track = self._get_tag_value(audio_file, ['TRCK', 'TRACKNUMBER', 'trkn'])
        if track:
            track_str = str(track)
            if '/' in track_str:
                try:
                    return int(track_str.split('/')[1])
                except (ValueError, IndexError):
                    pass
        return None
    
    def _get_total_discs(self, audio_file):
        """Extract total discs from disc field"""
        disc = self._get_tag_value(audio_file, ['TPOS', 'DISCNUMBER', 'disk'])
        if disc:
            disc_str = str(disc)
            if '/' in disc_str:
                try:
                    return int(disc_str.split('/')[1])
                except (ValueError, IndexError):
                    pass
        return None  
  
    #: Format preference for duplicate comparison (higher = better).
    CODEC_SCORES = {
        'FLAC': 1000,      # Lossless - highest priority
        'ALAC': 950,       # Apple Lossless
        'APE': 900,        # Monkey's Audio
        'WV': 850,         # WavPack
        'AAC': 600,        # Modern lossy
        'OGG': 550,        # Ogg Vorbis
        'MP3': 500,        # Standard lossy
        'WMA': 400,        # Windows Media
        'MP2': 300,        # Older MPEG
    }
    LOSSLESS_CODECS = frozenset({'FLAC', 'ALAC', 'APE', 'WV'})
    BITRATE_SCORES = ((320, 100), (256, 80), (192, 60), (128, 40))
    SAMPLE_RATE_SCORES = ((96000, 30), (48000, 20), (44100, 10))
    EXTENSION_CODECS = (('mp3', 'MP3'), ('flac', 'FLAC'), ('ogg', 'OGG'), ('m4a', 'AAC'))

    def _calculate_quality_score(self, codec: Optional[str], bitrate: Optional[int], sample_rate: Optional[int]) -> int:
        """
        Calculate a quality score for duplicate comparison
        Higher score = better quality
        """
        codec_upper = codec.upper() if codec else None
        score = 0

        # Codec scoring (format preference)
        if codec_upper:
            score += self.CODEC_SCORES.get(codec_upper, 200)

        # Bitrate and sample-rate scoring
        score += self._bitrate_score(codec_upper, bitrate)
        score += self._sample_rate_score(sample_rate)

        return score

    def _bitrate_score(self, codec_upper: Optional[str], bitrate: Optional[int]) -> int:
        """Score the bitrate; lossless formats get a capped bonus instead."""
        if not bitrate:
            return 0
        if codec_upper in self.LOSSLESS_CODECS:
            # Lossless formats - bitrate doesn't matter as much
            return min(bitrate // 100, 50)  # Cap at 50 points
        for threshold, points in self.BITRATE_SCORES:
            if bitrate >= threshold:
                return points
        return 20

    def _sample_rate_score(self, sample_rate: Optional[int]) -> int:
        """Score the sample rate."""
        if not sample_rate:
            return 0
        for threshold, points in self.SAMPLE_RATE_SCORES:
            if sample_rate >= threshold:
                return points
        return 5
    
    def _generate_audio_fingerprint(self, duration: float, bitrate: int, sample_rate: int, 
                                  title: str, artist: str, album: str) -> str:
        """
        Generate a fingerprint for duplicate detection
        Combines metadata to identify likely duplicates
        """
        # Normalize metadata for comparison
        title_norm = self._normalize_for_comparison(title or '')
        artist_norm = self._normalize_for_comparison(artist or '')
        album_norm = self._normalize_for_comparison(album or '')
        
        # Round duration to nearest second for fuzzy matching
        duration_rounded = round(duration) if duration else 0
        
        # Create fingerprint string
        fingerprint_data = f"{title_norm}|{artist_norm}|{album_norm}|{duration_rounded}"
        
        # Hash for consistent length
        return hashlib.md5(fingerprint_data.encode('utf-8')).hexdigest()
    
    def _normalize_for_comparison(self, text: str) -> str:
        """
        Normalize text for duplicate comparison
        Removes common variations that shouldn't affect matching
        """
        import re
        
        # Convert to lowercase
        text = text.lower()
        
        # Remove common punctuation and extra spaces
        text = re.sub(r'[^\w\s]', '', text)
        text = re.sub(r'\s+', ' ', text).strip()
        
        # Remove common words that cause false differences
        remove_words = ['the', 'a', 'an', 'and', 'or', 'but', 'feat', 'ft', 'featuring']
        words = text.split()
        words = [w for w in words if w not in remove_words]
        
        return ' '.join(words)