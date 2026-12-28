"""Image inspection and multi-stage deduplication fingerprinting (SHA-256 + dHash + pHash)."""

from __future__ import annotations

import hashlib
import io
import math
from dataclasses import dataclass

from PIL import Image, ImageOps

try:
    _RESAMPLE_LANCZOS = Image.Resampling.LANCZOS
except AttributeError:  # pragma: no cover - Pillow < 9.1 fallback
    _RESAMPLE_LANCZOS = Image.LANCZOS  # type: ignore[attr-defined]


_DCT_SIZE = 32
_DCT_LOW_FREQ = 8
# Precompute cosine basis table for separable 2D Type-II DCT (8x32)
_DCT_COS: tuple[tuple[float, ...], ...] = tuple(
    tuple(
        math.cos(math.pi * (2 * x + 1) * u / (2 * _DCT_SIZE))
        for x in range(_DCT_SIZE)
    )
    for u in range(_DCT_LOW_FREQ)
)

_FORMAT_TO_EXT: dict[str, str] = {
    "JPEG": ".jpg",
    "JPG": ".jpg",
    "PNG": ".png",
    "GIF": ".gif",
    "WEBP": ".webp",
    "BMP": ".bmp",
    "TIFF": ".tif",
    "ICO": ".ico",
    "AVIF": ".avif",
    "HEIF": ".heif",
    "HEIC": ".heic",
}


@dataclass(frozen=True)
class ImageFingerprint:
    """Content and perceptual fingerprint extracted from raw image bytes."""

    sha256: str
    file_size: int
    ext: str
    width: int
    height: int
    is_animated: bool
    frame_count: int
    dhash: int | None
    phash: int | None
    is_flat: bool = False

    @property
    def dhash_hex(self) -> str | None:
        return f"{self.dhash:016x}" if self.dhash is not None else None

    @property
    def phash_hex(self) -> str | None:
        return f"{self.phash:016x}" if self.phash is not None else None

    @property
    def aspect_ratio(self) -> float:
        if self.width <= 0 or self.height <= 0:
            return 0.0
        return self.width / self.height


def detect_extension_from_bytes(data: bytes) -> str | None:
    """Detect image file extension from magic bytes."""
    if len(data) < 12:
        return None
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if data[:2] == b"BM":
        return ".bmp"
    if data[:4] in (b"II*\x00", b"MM\x00*"):
        return ".tif"
    if data[:4] == b"\x00\x00\x01\x00":
        return ".ico"
    if data[4:8] == b"ftyp":
        brand = data[8:12]
        if brand in (b"avif", b"avis"):
            return ".avif"
        if brand in (b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"msf1"):
            return ".heic"
    return None


def _to_opaque_grayscale(img: Image.Image) -> Image.Image:
    """Normalize EXIF orientation and flatten alpha onto white before grayscale conversion."""
    img = ImageOps.exif_transpose(img)
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        background = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        background.paste(rgba, mask=rgba.getchannel("A"))
        return background.convert("L")
    return img.convert("L")


def _flat_pixels(img: Image.Image) -> list[int]:
    """Return flattened grayscale pixel values without Pillow 14 deprecation warnings."""
    getter = getattr(img, "get_flattened_data", None)
    if callable(getter):
        return list(getter())
    return list(img.getdata())  # pragma: no cover - Pillow < 12 fallback


def compute_dhash(gray: Image.Image) -> int:
    """Compute a 64-bit horizontal difference hash (dHash) from a grayscale image."""
    resized = gray.resize((9, 8), _RESAMPLE_LANCZOS)
    pixels = _flat_pixels(resized)
    bits = 0
    for row in range(8):
        offset = row * 9
        for col in range(8):
            bits = (bits << 1) | (1 if pixels[offset + col] > pixels[offset + col + 1] else 0)
    return bits


def compute_phash(gray: Image.Image) -> int:
    """Compute a 64-bit perceptual hash (pHash) via 32x32 -> 8x8 2D DCT."""
    resized = gray.resize((_DCT_SIZE, _DCT_SIZE), _RESAMPLE_LANCZOS)
    pixels = _flat_pixels(resized)

    # 1D DCT along rows for low frequencies u in 0..7
    row_dct = [[0.0] * _DCT_SIZE for _ in range(_DCT_LOW_FREQ)]
    for y in range(_DCT_SIZE):
        row_offset = y * _DCT_SIZE
        for u in range(_DCT_LOW_FREQ):
            cos_u = _DCT_COS[u]
            total = 0.0
            for x in range(_DCT_SIZE):
                total += pixels[row_offset + x] * cos_u[x]
            row_dct[u][y] = total

    # 1D DCT along columns for low frequencies v in 0..7
    coeffs: list[float] = []
    for v in range(_DCT_LOW_FREQ):
        cos_v = _DCT_COS[v]
        for u in range(_DCT_LOW_FREQ):
            series = row_dct[u]
            total = 0.0
            for y in range(_DCT_SIZE):
                total += series[y] * cos_v[y]
            coeffs.append(total)

    # Use median of the 63 AC coefficients (exclude DC component at index 0)
    ac_sorted = sorted(coeffs[1:])
    median = ac_sorted[len(ac_sorted) // 2]

    bits = 0
    for idx, value in enumerate(coeffs):
        # Set DC bit deterministically to 0 so uniform brightness shifts never flip it
        bit = 0 if idx == 0 else (1 if value > median else 0)
        bits = (bits << 1) | bit
    return bits


def hamming_distance(hash_a: int, hash_b: int) -> int:
    """Return Hamming distance between two 64-bit integer hashes."""
    return (hash_a ^ hash_b).bit_count()


def compute_fingerprint(data: bytes, *, fallback_ext: str = ".jpg") -> ImageFingerprint:
    """Inspect raw image bytes and compute SHA-256, dHash, and pHash."""
    sha256 = hashlib.sha256(data).hexdigest()
    magic_ext = detect_extension_from_bytes(data)

    width = 0
    height = 0
    is_animated = False
    frame_count = 1
    dhash: int | None = None
    phash: int | None = None
    is_flat = False
    ext = magic_ext

    try:
        with Image.open(io.BytesIO(data)) as img:
            width, height = img.size
            fmt = (img.format or "").upper()
            if not ext and fmt in _FORMAT_TO_EXT:
                ext = _FORMAT_TO_EXT[fmt]
            frame_count = max(1, int(getattr(img, "n_frames", 1) or 1))
            is_animated = bool(getattr(img, "is_animated", False)) or frame_count > 1

            # Hash the first frame (already positioned at frame 0)
            gray = _to_opaque_grayscale(img)
            extrema = gray.getextrema()
            if isinstance(extrema, tuple) and len(extrema) == 2 and extrema[0] == extrema[1]:
                is_flat = True
            dhash = compute_dhash(gray)
            phash = compute_phash(gray)
    except Exception:
        # Unparseable/exotic image format: keep exact SHA-256 dedup only
        pass

    final_ext = ext or (fallback_ext if fallback_ext.startswith(".") else f".{fallback_ext}")
    return ImageFingerprint(
        sha256=sha256,
        file_size=len(data),
        ext=final_ext.lower(),
        width=width,
        height=height,
        is_animated=is_animated,
        frame_count=frame_count,
        dhash=dhash,
        phash=phash,
        is_flat=is_flat,
    )


def is_perceptual_match(
    fp_a: ImageFingerprint,
    *,
    other_dhash: int | None,
    other_phash: int | None,
    other_width: int,
    other_height: int,
    other_is_animated: bool,
    other_frame_count: int,
    dhash_threshold: int,
    phash_threshold: int,
    max_aspect_ratio_diff: float,
) -> tuple[bool, int, int]:
    """Check whether ``fp_a`` perceptually matches another indexed image.

    Returns:
        Tuple of ``(matched, dhash_distance, phash_distance)``.
    """
    if (
        fp_a.is_flat
        or fp_a.dhash is None
        or fp_a.phash is None
        or other_dhash is None
        or other_phash is None
    ):
        return False, 64, 64

    if fp_a.is_animated != other_is_animated:
        return False, 64, 64

    if fp_a.is_animated:
        max_frames = max(fp_a.frame_count, other_frame_count, 1)
        if abs(fp_a.frame_count - other_frame_count) > max(2, int(0.15 * max_frames)):
            return False, 64, 64

    if fp_a.width > 0 and fp_a.height > 0 and other_width > 0 and other_height > 0:
        ratio_a = fp_a.width / fp_a.height
        ratio_b = other_width / other_height
        rel_diff = abs(ratio_a - ratio_b) / max(ratio_a, ratio_b)
        if rel_diff > max_aspect_ratio_diff:
            return False, 64, 64

    d_dist = hamming_distance(fp_a.dhash, other_dhash)
    if d_dist > dhash_threshold:
        return False, d_dist, 64

    p_dist = hamming_distance(fp_a.phash, other_phash)
    if p_dist > phash_threshold:
        return False, d_dist, p_dist

    return True, d_dist, p_dist
