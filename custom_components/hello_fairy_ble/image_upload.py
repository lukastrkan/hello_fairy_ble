"""Image and GIF decoding + 20x20 LED quantization for Hello Fairy curtains.

Supports PNG, JPEG, WebP, GIF (static and animated), and BMP via Pillow when
available (standard in Home Assistant), with a zero-dependency stdlib fallback
for PNG, uncompressed 24/32-bit BMP, and GIF87a/89a so core conversion and
animated GIF frame extraction can also be unit-tested without Pillow.
"""

from __future__ import annotations

import base64
import binascii
import colorsys
import io
import math
import struct
import zlib
from collections.abc import Sequence

from .orientation import transform_frame
from .pixel_protocol import (
    MATRIX_HEIGHT,
    MATRIX_WIDTH,
    PIXEL_OFF,
    PIXEL_WHITE,
    split_virtual_frame,
)

MAX_IMAGE_BYTES = 15 * 1024 * 1024
MAX_IMAGE_PIXELS = 32_000_000
MAX_GIF_FRAMES = 300
VALID_FIT_MODES = ("contain", "cover", "stretch")
VALID_RESAMPLE_MODES = ("smooth", "pixel")
VALID_COLOR_MODES = ("photo", "vivid")
VALID_ANIMATED_MODES = ("auto", "static", "animation")

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_GIF_SIGNATURES = (b"GIF87a", b"GIF89a")
_BAYER2 = ((0.0, 0.5), (0.75, 0.25))

try:
    from PIL import Image, ImageOps, UnidentifiedImageError

    HAS_PIL = True
except ImportError:  # pragma: no cover - fallback tested directly
    Image = None  # type: ignore[assignment]
    ImageOps = None  # type: ignore[assignment]
    UnidentifiedImageError = OSError  # type: ignore[assignment,misc]
    HAS_PIL = False


def rgb_to_pixel_byte_with_thresholds(
    r: int,
    g: int,
    b: int,
    a: int = 255,
    *,
    dark_threshold: float = 0.05,
    white_threshold: float = 0.10,
) -> int:
    """Convert an RGBA pixel to the curtain's one-byte DIY color format.

    Transparency is composited onto black (LED off), matching Curtain Studio's
    browser-side rgbToPixel() helper.
    """
    alpha = max(0.0, min(1.0, a / 255.0))
    rf = max(0.0, min(1.0, (r / 255.0) * alpha))
    gf = max(0.0, min(1.0, (g / 255.0) * alpha))
    bf = max(0.0, min(1.0, (b / 255.0) * alpha))

    h, s, v = colorsys.rgb_to_hsv(rf, gf, bf)
    if v <= dark_threshold:
        return PIXEL_OFF
    if s <= white_threshold:
        return PIXEL_WHITE
    return min(0xB4, max(0, round((h * 360.0) / 2.0)))


def quantize_rgba_frame(
    rgba_pixels: Sequence[tuple[int, int, int, int]],
    width: int,
    height: int,
    *,
    mode: str = "vivid",
    dark_threshold: float | None = None,
    highlight_threshold: float = 0.78,
    white_threshold: float | None = None,
    dither: bool = False,
) -> list[int]:
    """Quantize a sampled RGBA canvas to Hello Fairy DIY color bytes.

    - ``vivid`` mode maps each pixel independently (best for pixel art & logos).
    - ``photo`` mode auto-stretches HSV value so shadows in photos/emotes (e.g.
      dark brown eyes/mouths) turn LED OFF and bright highlights turn WHITE,
      preventing monochromatic skin-tone photos from turning solid orange/red.
    """
    if mode not in VALID_COLOR_MODES:
        raise ValueError(f"mode must be one of {', '.join(VALID_COLOR_MODES)}")
    if (
        isinstance(highlight_threshold, bool)
        or not isinstance(highlight_threshold, (int, float))
        or not 0.5 <= highlight_threshold <= 1.0
    ):
        raise ValueError("highlight_threshold must be between 0.5 and 1.0")
    if type(dither) is not bool:
        raise ValueError("dither must be a boolean")

    dark = (0.35 if mode == "photo" else 0.05) if dark_threshold is None else float(dark_threshold)
    white = (
        (0.15 if mode == "photo" else 0.10) if white_threshold is None else float(white_threshold)
    )
    if isinstance(dark_threshold, bool) or not 0.0 <= dark <= 0.85:
        raise ValueError("dark_threshold must be between 0.0 and 0.85")
    if isinstance(white_threshold, bool) or not 0.0 <= white <= 1.0:
        raise ValueError("white_threshold must be between 0.0 and 1.0")

    if mode == "vivid" and not dither:
        return [
            rgb_to_pixel_byte_with_thresholds(
                r, g, b, a, dark_threshold=dark, white_threshold=white
            )
            for r, g, b, a in rgba_pixels
        ]

    hsv_list: list[tuple[float, float, float]] = []
    visible_v: list[float] = []
    for r, g, b, a in rgba_pixels:
        alpha = max(0.0, min(1.0, a / 255.0))
        rf = max(0.0, min(1.0, (r / 255.0) * alpha))
        gf = max(0.0, min(1.0, (g / 255.0) * alpha))
        bf = max(0.0, min(1.0, (b / 255.0) * alpha))
        h, s, v = colorsys.rgb_to_hsv(rf, gf, bf)
        hsv_list.append((h, s, v))
        if alpha > 0.05 and v > 0.05:
            visible_v.append(v)

    lo = min(visible_v) if visible_v else 0.0
    hi = max(visible_v) if visible_v else 1.0
    span = hi - lo
    use_stretch = mode == "photo" and span >= 0.15

    result: list[int] = []
    for idx, (h, s, v) in enumerate(hsv_list):
        if v <= 0.05:
            result.append(PIXEL_OFF)
            continue
        nv = (v - lo) / span if use_stretch else v
        if dither:
            x = idx % width
            y = idx // width
            nv = max(0.0, min(1.0, nv + (_BAYER2[y & 1][x & 1] - 0.375) * 0.25))

        if nv <= dark and (mode == "vivid" or v < 0.85):
            result.append(PIXEL_OFF)
        elif s <= white or (
            mode == "photo"
            and highlight_threshold < 1.0
            and nv >= highlight_threshold
            and s <= 0.62
        ):
            result.append(PIXEL_WHITE)
        else:
            result.append(min(0xB4, max(0, round((h * 360.0) / 2.0))))
    return result


def decode_base64_image(image_data: str) -> bytes:
    """Decode a raw base64 string or data:image/...;base64,... URI."""
    if not isinstance(image_data, str) or not image_data.strip():
        raise ValueError("image_data must be a non-empty base64 string")
    payload = image_data.strip()
    if payload.startswith("data:"):
        header, sep, body = payload.partition(",")
        if not sep or ";base64" not in header.lower():
            raise ValueError("data URI must use base64 encoding (data:image/...;base64,...)")
        payload = body.strip()
    if not payload:
        raise ValueError("image_data contains no image payload")
    max_b64_chars = ((MAX_IMAGE_BYTES + 2) // 3) * 4 + 4096
    if len(payload) > max_b64_chars:
        raise ValueError("Image exceeds the 15 MB size limit")
    try:
        raw = base64.b64decode(payload, validate=True)
    except (binascii.Error, ValueError) as err:
        raise ValueError(f"Invalid base64 image data: {err}") from err
    if not raw:
        raise ValueError("Decoded image data is empty")
    if len(raw) > MAX_IMAGE_BYTES:
        raise ValueError("Image exceeds the 15 MB size limit")
    return raw


def _paeth_predictor(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa = abs(p - a)
    pb = abs(p - b)
    pc = abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def _decode_png_stdlib(data: bytes) -> tuple[int, int, bytearray]:
    """Decode a non-interlaced PNG image into (width, height, rgba_bytes)."""
    if not data.startswith(_PNG_SIGNATURE):
        raise ValueError("Unsupported image format")
    pos = 8
    width = height = bit_depth = color_type = interlace = 0
    saw_ihdr = False
    palette: bytes | None = None
    trns: bytes | None = None
    idat_parts: list[bytes] = []

    while pos + 8 <= len(data):
        length, chunk_type = struct.unpack(">I4s", data[pos : pos + 8])
        pos += 8
        if pos + length + 4 > len(data):
            raise ValueError("Truncated PNG chunk")
        chunk_data = data[pos : pos + length]
        pos += length + 4

        if chunk_type == b"IHDR":
            if length != 13:
                raise ValueError("Invalid PNG IHDR chunk")
            width, height, bit_depth, color_type, comp, flt, interlace = struct.unpack(
                ">IIBBBBB", chunk_data
            )
            if width <= 0 or height <= 0:
                raise ValueError("PNG image has invalid dimensions")
            if width * height > MAX_IMAGE_PIXELS:
                raise ValueError("Choose an image below 32 megapixels")
            if comp != 0 or flt != 0:
                raise ValueError("Unsupported PNG compression or filter method")
            if interlace != 0:
                raise ValueError("Interlaced PNG requires Pillow")
            saw_ihdr = True
        elif chunk_type == b"PLTE":
            palette = chunk_data
        elif chunk_type == b"tRNS":
            trns = chunk_data
        elif chunk_type == b"IDAT":
            idat_parts.append(chunk_data)
        elif chunk_type == b"IEND":
            break

    if not saw_ihdr or not idat_parts:
        raise ValueError("Invalid PNG image")

    channels_map = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}
    if color_type not in channels_map:
        raise ValueError(f"Unsupported PNG color type: {color_type}")
    if bit_depth not in (1, 2, 4, 8, 16):
        raise ValueError(f"Unsupported PNG bit depth: {bit_depth}")
    channels = channels_map[color_type]
    bits_per_pixel = channels * bit_depth
    bpp = max(1, (bits_per_pixel + 7) // 8)
    stride = (width * bits_per_pixel + 7) // 8

    expected_raw = height * (stride + 1)
    decomp = zlib.decompressobj()
    try:
        raw = decomp.decompress(b"".join(idat_parts), expected_raw + 1)
    except zlib.error as err:
        raise ValueError(f"Corrupt PNG image data: {err}") from err
    if len(raw) < expected_raw:
        raise ValueError("Incomplete PNG image data")

    recon = bytearray(height * stride)
    src = 0
    for y in range(height):
        flt_type = raw[src]
        src += 1
        row_start = y * stride
        prev_start = (y - 1) * stride
        for i in range(stride):
            x = raw[src + i]
            a = recon[row_start + i - bpp] if i >= bpp else 0
            b = recon[prev_start + i] if y > 0 else 0
            c = recon[prev_start + i - bpp] if (y > 0 and i >= bpp) else 0
            if flt_type == 0:
                val = x
            elif flt_type == 1:
                val = (x + a) & 0xFF
            elif flt_type == 2:
                val = (x + b) & 0xFF
            elif flt_type == 3:
                val = (x + ((a + b) >> 1)) & 0xFF
            elif flt_type == 4:
                val = (x + _paeth_predictor(a, b, c)) & 0xFF
            else:
                raise ValueError(f"Unsupported PNG filter type: {flt_type}")
            recon[row_start + i] = val
        src += stride

    rgba = bytearray(width * height * 4)

    def _scale_sample(sample: int, depth: int) -> int:
        if depth == 8:
            return sample
        if depth == 16:
            return sample >> 8
        max_val = (1 << depth) - 1
        return round(sample * 255 / max_val)

    out = 0
    for y in range(height):
        row = recon[y * stride : (y + 1) * stride]
        if color_type == 3:
            if palette is None:
                raise ValueError("Indexed PNG is missing PLTE palette")
            palette_len = len(palette) // 3
            for x in range(width):
                if bit_depth == 8:
                    idx = row[x]
                else:
                    per_byte = 8 // bit_depth
                    byte_val = row[x // per_byte]
                    shift = 8 - bit_depth * ((x % per_byte) + 1)
                    idx = (byte_val >> shift) & ((1 << bit_depth) - 1)
                if idx >= palette_len:
                    raise ValueError("PNG palette index out of range")
                rgba[out] = palette[idx * 3]
                rgba[out + 1] = palette[idx * 3 + 1]
                rgba[out + 2] = palette[idx * 3 + 2]
                rgba[out + 3] = trns[idx] if (trns is not None and idx < len(trns)) else 255
                out += 4
        elif bit_depth in (8, 16):
            step = 2 if bit_depth == 16 else 1
            for x in range(width):
                base = x * channels * step
                samples = [
                    (row[base + c * 2] << 8) | row[base + c * 2 + 1]
                    if bit_depth == 16
                    else row[base + c]
                    for c in range(channels)
                ]
                if color_type == 0:
                    gray = _scale_sample(samples[0], bit_depth)
                    alpha = 255
                    if trns is not None and len(trns) >= 2:
                        if samples[0] == struct.unpack(">H", trns[:2])[0]:
                            alpha = 0
                    rgba[out : out + 4] = bytes((gray, gray, gray, alpha))
                elif color_type == 2:
                    r = _scale_sample(samples[0], bit_depth)
                    g = _scale_sample(samples[1], bit_depth)
                    b = _scale_sample(samples[2], bit_depth)
                    alpha = 255
                    if trns is not None and len(trns) >= 6:
                        if tuple(samples) == struct.unpack(">HHH", trns[:6]):
                            alpha = 0
                    rgba[out : out + 4] = bytes((r, g, b, alpha))
                elif color_type == 4:
                    gray = _scale_sample(samples[0], bit_depth)
                    alpha = _scale_sample(samples[1], bit_depth)
                    rgba[out : out + 4] = bytes((gray, gray, gray, alpha))
                else:
                    rgba[out] = _scale_sample(samples[0], bit_depth)
                    rgba[out + 1] = _scale_sample(samples[1], bit_depth)
                    rgba[out + 2] = _scale_sample(samples[2], bit_depth)
                    rgba[out + 3] = _scale_sample(samples[3], bit_depth)
                out += 4
        else:
            per_byte = 8 // bit_depth
            mask = (1 << bit_depth) - 1
            for x in range(width):
                byte_val = row[x // per_byte]
                shift = 8 - bit_depth * ((x % per_byte) + 1)
                sample = (byte_val >> shift) & mask
                gray = _scale_sample(sample, bit_depth)
                alpha = 255
                if trns is not None and len(trns) >= 2:
                    if sample == struct.unpack(">H", trns[:2])[0]:
                        alpha = 0
                rgba[out : out + 4] = bytes((gray, gray, gray, alpha))
                out += 4

    return width, height, rgba


def _decode_bmp_stdlib(data: bytes) -> tuple[int, int, bytearray]:
    """Decode an uncompressed 24-bit or 32-bit BMP into (width, height, rgba_bytes)."""
    if len(data) < 54 or data[:2] != b"BM":
        raise ValueError("Unsupported image format")
    pixel_offset = struct.unpack_from("<I", data, 10)[0]
    dib_size = struct.unpack_from("<I", data, 14)[0]
    if dib_size < 40:
        raise ValueError("Unsupported BMP header")
    width, raw_height = struct.unpack_from("<ii", data, 18)
    planes, bpp, compression = struct.unpack_from("<HHI", data, 26)
    top_down = raw_height < 0
    height = abs(raw_height)
    if width <= 0 or height <= 0 or planes != 1:
        raise ValueError("Invalid BMP dimensions")
    if width * height > MAX_IMAGE_PIXELS:
        raise ValueError("Choose an image below 32 megapixels")
    if compression != 0 or bpp not in (24, 32):
        raise ValueError("Compressed or non-24/32-bit BMP requires Pillow")

    bytes_per_pixel = bpp // 8
    row_stride = ((width * bytes_per_pixel) + 3) & ~3
    if pixel_offset + row_stride * height > len(data):
        raise ValueError("Truncated BMP pixel data")

    rgba = bytearray(width * height * 4)
    for y in range(height):
        src_y = y if top_down else (height - 1 - y)
        row_start = pixel_offset + src_y * row_stride
        dst_start = y * width * 4
        for x in range(width):
            p = row_start + x * bytes_per_pixel
            b, g, r = data[p], data[p + 1], data[p + 2]
            a = data[p + 3] if bytes_per_pixel == 4 else 255
            o = dst_start + x * 4
            rgba[o] = r
            rgba[o + 1] = g
            rgba[o + 2] = b
            rgba[o + 3] = a
    return width, height, rgba


def _lzw_decode_gif(min_code_size: int, compressed: bytes, expected_pixels: int) -> bytearray:
    """Decode GIF LZW-compressed index stream."""
    if not 2 <= min_code_size <= 8:
        raise ValueError("Invalid GIF LZW minimum code size")
    clear_code = 1 << min_code_size
    eoi_code = clear_code + 1
    code_size = min_code_size + 1
    next_code = eoi_code + 1
    max_code = 1 << code_size

    prefix = [-1] * 4096
    suffix = [0] * 4096
    for i in range(clear_code):
        suffix[i] = i

    output = bytearray()
    bit_buf = 0
    bit_count = 0
    pos = 0
    prev_code = -1
    first_char = 0
    stack: list[int] = []

    while len(output) < expected_pixels:
        while bit_count < code_size:
            if pos >= len(compressed):
                return output
            bit_buf |= compressed[pos] << bit_count
            bit_count += 8
            pos += 1
        code = bit_buf & ((1 << code_size) - 1)
        bit_buf >>= code_size
        bit_count -= code_size

        if code == clear_code:
            code_size = min_code_size + 1
            next_code = eoi_code + 1
            max_code = 1 << code_size
            prev_code = -1
            continue
        if code == eoi_code:
            break

        if prev_code == -1:
            if code >= clear_code:
                raise ValueError("Corrupt GIF LZW stream")
            output.append(suffix[code])
            prev_code = code
            first_char = code
            continue

        in_code = code
        stack.clear()
        if code >= next_code:
            if code > next_code:
                raise ValueError("Corrupt GIF LZW code")
            stack.append(first_char)
            code = prev_code
        while code >= clear_code:
            stack.append(suffix[code])
            code = prefix[code]
            if len(stack) > 4096:
                raise ValueError("Corrupt GIF LZW table")
        first_char = suffix[code]
        stack.append(first_char)
        for val in reversed(stack):
            if len(output) < expected_pixels:
                output.append(val)

        if next_code < 4096:
            prefix[next_code] = prev_code
            suffix[next_code] = first_char
            next_code += 1
            if next_code >= max_code and code_size < 12:
                code_size += 1
                max_code = 1 << code_size
        prev_code = in_code

    return output


def _decode_gif_frames_stdlib(data: bytes) -> tuple[int, int, list[bytearray]]:
    """Decode all composited frames of a GIF87a/89a file into RGBA buffers."""
    if len(data) < 13 or data[:6] not in _GIF_SIGNATURES:
        raise ValueError("Unsupported image format")
    width, height, packed = struct.unpack_from("<HHB", data, 6)
    if width <= 0 or height <= 0:
        raise ValueError("GIF image has invalid dimensions")
    if width * height > MAX_IMAGE_PIXELS:
        raise ValueError("Choose an image below 32 megapixels")

    pos = 13
    gct: bytes | None = None
    if packed & 0x80:
        gct_size = 3 * (1 << ((packed & 0x07) + 1))
        if pos + gct_size > len(data):
            raise ValueError("Truncated GIF global color table")
        gct = data[pos : pos + gct_size]
        pos += gct_size

    canvas = bytearray(width * height * 4)
    frames: list[bytearray] = []
    disposal = 0
    transparent_idx: int | None = None

    def _skip_subblocks(cursor: int) -> int:
        while cursor < len(data):
            block_len = data[cursor]
            cursor += 1
            if block_len == 0:
                return cursor
            cursor += block_len
        return cursor

    while pos < len(data):
        introducer = data[pos]
        pos += 1
        if introducer == 0x3B:  # Trailer
            break
        if introducer == 0x21:  # Extension
            if pos >= len(data):
                break
            label = data[pos]
            pos += 1
            if label == 0xF9 and pos + 5 <= len(data) and data[pos] == 4:
                gce_packed = data[pos + 1]
                disposal = (gce_packed >> 2) & 0x07
                transparent_idx = data[pos + 4] if (gce_packed & 0x01) else None
                pos += 5
                if pos < len(data) and data[pos] == 0:
                    pos += 1
            else:
                pos = _skip_subblocks(pos)
            continue
        if introducer != 0x2C:  # Image Descriptor
            continue
        if pos + 9 > len(data):
            raise ValueError("Truncated GIF image descriptor")
        left, top, fw, fh, img_packed = struct.unpack_from("<HHHHB", data, pos)
        pos += 9
        interlaced = bool(img_packed & 0x40)
        color_table = gct
        if img_packed & 0x80:
            lct_size = 3 * (1 << ((img_packed & 0x07) + 1))
            if pos + lct_size > len(data):
                raise ValueError("Truncated GIF local color table")
            color_table = data[pos : pos + lct_size]
            pos += lct_size
        if color_table is None:
            raise ValueError("GIF frame has no color table")
        if pos >= len(data):
            raise ValueError("Truncated GIF image data")
        min_code_size = data[pos]
        pos += 1
        chunks = bytearray()
        while pos < len(data):
            block_len = data[pos]
            pos += 1
            if block_len == 0:
                break
            if pos + block_len > len(data):
                raise ValueError("Truncated GIF LZW sub-block")
            chunks.extend(data[pos : pos + block_len])
            pos += block_len

        indices = _lzw_decode_gif(min_code_size, bytes(chunks), fw * fh)
        previous = bytearray(canvas) if disposal == 3 else None

        if interlaced:
            row_order: list[int] = []
            for start, step in ((0, 8), (4, 8), (2, 4), (1, 2)):
                row_order.extend(range(start, fh, step))
        else:
            row_order = list(range(fh))

        palette_count = len(color_table) // 3
        for src_row, dst_row in enumerate(row_order):
            cy = top + dst_row
            if not 0 <= cy < height:
                continue
            row_base = src_row * fw
            for fx in range(fw):
                cx = left + fx
                if not 0 <= cx < width:
                    continue
                idx_pos = row_base + fx
                if idx_pos >= len(indices):
                    continue
                color_idx = indices[idx_pos]
                if transparent_idx is not None and color_idx == transparent_idx:
                    continue
                if color_idx >= palette_count:
                    continue
                off = (cy * width + cx) * 4
                canvas[off] = color_table[color_idx * 3]
                canvas[off + 1] = color_table[color_idx * 3 + 1]
                canvas[off + 2] = color_table[color_idx * 3 + 2]
                canvas[off + 3] = 255

        frames.append(bytearray(canvas))
        if len(frames) >= MAX_GIF_FRAMES:
            break

        if disposal == 2:
            for fy in range(fh):
                cy = top + fy
                if not 0 <= cy < height:
                    continue
                for fx in range(fw):
                    cx = left + fx
                    if 0 <= cx < width:
                        off = (cy * width + cx) * 4
                        canvas[off : off + 4] = b"\x00\x00\x00\x00"
        elif disposal == 3 and previous is not None:
            canvas = previous

        disposal = 0
        transparent_idx = None

    if not frames:
        raise ValueError("GIF contains no image frames")
    return width, height, frames


def _decode_frames_stdlib(data: bytes) -> tuple[int, int, list[bytearray]]:
    if data.startswith(_PNG_SIGNATURE):
        w, h, rgba = _decode_png_stdlib(data)
        return w, h, [rgba]
    if data.startswith(b"BM"):
        w, h, rgba = _decode_bmp_stdlib(data)
        return w, h, [rgba]
    if data[:6] in _GIF_SIGNATURES:
        return _decode_gif_frames_stdlib(data)
    raise ValueError(
        "Decoding this image format requires Pillow (PNG, BMP, and GIF are supported built-in)"
    )


def _compute_placement(
    src_w: int,
    src_h: int,
    dst_w: int,
    dst_h: int,
    fit: str,
    zoom: float,
    offset_x: float,
    offset_y: float,
) -> tuple[float, float, float, float]:
    """Return destination rectangle (dx, dy, draw_w, draw_h) in target coordinates."""
    if fit == "stretch":
        base_w = float(dst_w)
        base_h = float(dst_h)
    elif fit == "cover":
        scale = max(dst_w / src_w, dst_h / src_h)
        base_w = src_w * scale
        base_h = src_h * scale
    else:
        scale = min(dst_w / src_w, dst_h / src_h)
        base_w = src_w * scale
        base_h = src_h * scale

    draw_w = base_w * zoom
    draw_h = base_h * zoom
    pan_x = offset_x * (max(draw_w, dst_w) / 2.0)
    pan_y = offset_y * (max(draw_h, dst_h) / 2.0)
    dx = (dst_w - draw_w) / 2.0 + pan_x
    dy = (dst_h - draw_h) / 2.0 + pan_y
    return dx, dy, draw_w, draw_h


def _sample_rgba_stdlib(
    src_w: int,
    src_h: int,
    src_rgba: bytearray,
    dst_w: int,
    dst_h: int,
    *,
    fit: str,
    resample: str,
    zoom: float,
    offset_x: float,
    offset_y: float,
) -> list[tuple[int, int, int, int]]:
    """Resample an RGBA buffer to dst_w x dst_h with area averaging or nearest neighbor."""
    dx, dy, draw_w, draw_h = _compute_placement(
        src_w, src_h, dst_w, dst_h, fit, zoom, offset_x, offset_y
    )
    out: list[tuple[int, int, int, int]] = []
    for ty in range(dst_h):
        for tx in range(dst_w):
            if resample == "pixel":
                sx = (tx + 0.5 - dx) * src_w / draw_w
                sy = (ty + 0.5 - dy) * src_h / draw_h
                ix = math.floor(sx)
                iy = math.floor(sy)
                if 0 <= ix < src_w and 0 <= iy < src_h:
                    off = (iy * src_w + ix) * 4
                    out.append(
                        (
                            src_rgba[off],
                            src_rgba[off + 1],
                            src_rgba[off + 2],
                            src_rgba[off + 3],
                        )
                    )
                else:
                    out.append((0, 0, 0, 255))
            else:
                x0 = (tx - dx) * src_w / draw_w
                x1 = (tx + 1.0 - dx) * src_w / draw_w
                y0 = (ty - dy) * src_h / draw_h
                y1 = (ty + 1.0 - dy) * src_h / draw_h
                if x1 <= 0.0 or x0 >= src_w or y1 <= 0.0 or y0 >= src_h:
                    out.append((0, 0, 0, 255))
                    continue
                total_area = (x1 - x0) * (y1 - y0)
                ix0 = max(0, math.floor(x0))
                ix1 = min(src_w, math.ceil(x1))
                iy0 = max(0, math.floor(y0))
                iy1 = min(src_h, math.ceil(y1))
                r_acc = g_acc = b_acc = 0.0
                for sy in range(iy0, iy1):
                    wy = min(sy + 1.0, y1) - max(float(sy), y0)
                    if wy <= 0.0:
                        continue
                    row_off = sy * src_w * 4
                    for sx in range(ix0, ix1):
                        wx = min(sx + 1.0, x1) - max(float(sx), x0)
                        if wx <= 0.0:
                            continue
                        w = wx * wy
                        off = row_off + sx * 4
                        alpha = src_rgba[off + 3] / 255.0
                        r_acc += src_rgba[off] * alpha * w
                        g_acc += src_rgba[off + 1] * alpha * w
                        b_acc += src_rgba[off + 2] * alpha * w
                if total_area <= 0.0:
                    out.append((0, 0, 0, 255))
                else:
                    out.append(
                        (
                            round(r_acc / total_area),
                            round(g_acc / total_area),
                            round(b_acc / total_area),
                            255,
                        )
                    )
    return out


def _resample_pil_rgba(
    rgba_im: Image.Image,
    dst_w: int,
    dst_h: int,
    *,
    fit: str,
    resample: str,
    zoom: float,
    offset_x: float,
    offset_y: float,
) -> list[tuple[int, int, int, int]]:
    """Resample one Pillow RGBA image to dst_w x dst_h composited onto black."""
    assert Image is not None
    src_w, src_h = rgba_im.size
    dx, dy, draw_w, draw_h = _compute_placement(
        src_w, src_h, dst_w, dst_h, fit, zoom, offset_x, offset_y
    )
    black_src = Image.new("RGBA", (src_w, src_h), (0, 0, 0, 255))
    composited = Image.alpha_composite(black_src, rgba_im).convert("RGB")
    scale_x = src_w / draw_w
    scale_y = src_h / draw_h

    if resample == "smooth":
        canvas = Image.new("RGB", (dst_w, dst_h), (0, 0, 0))
        dest_x0 = max(0, math.floor(dx))
        dest_y0 = max(0, math.floor(dy))
        dest_x1 = min(dst_w, math.ceil(dx + draw_w))
        dest_y1 = min(dst_h, math.ceil(dy + draw_h))
        if dest_x1 > dest_x0 and dest_y1 > dest_y0:
            crop_x0 = (dest_x0 - dx) * scale_x
            crop_y0 = (dest_y0 - dy) * scale_y
            crop_x1 = (dest_x1 - dx) * scale_x
            crop_y1 = (dest_y1 - dy) * scale_y
            resized = composited.resize(
                (dest_x1 - dest_x0, dest_y1 - dest_y0),
                resample=Image.Resampling.LANCZOS,
                box=(crop_x0, crop_y0, crop_x1, crop_y1),
            )
            canvas.paste(resized, (dest_x0, dest_y0))
    else:
        canvas = composited.transform(
            (dst_w, dst_h),
            Image.Transform.AFFINE,
            (scale_x, 0.0, -dx * scale_x, 0.0, scale_y, -dy * scale_y),
            resample=Image.Resampling.NEAREST,
            fillcolor=(0, 0, 0),
        )

    rgb_bytes = canvas.tobytes()
    return [
        (rgb_bytes[i], rgb_bytes[i + 1], rgb_bytes[i + 2], 255)
        for i in range(0, len(rgb_bytes), 3)
    ]


def _select_frame_indices(
    total_frames: int,
    animated: str,
    frame_a: int | None,
    frame_b: int | None,
) -> tuple[str, list[int]]:
    """Choose 1 or 2 frame indices from a single- or multi-frame source."""
    if animated not in VALID_ANIMATED_MODES:
        raise ValueError(f"animated must be one of {', '.join(VALID_ANIMATED_MODES)}")
    for label, idx in (("frame_a", frame_a), ("frame_b", frame_b)):
        if idx is not None and (type(idx) is not int or not 0 <= idx < total_frames):
            raise ValueError(f"{label} must be an integer between 0 and {total_frames - 1}")

    want_animation = animated == "animation" or (animated == "auto" and total_frames >= 2)
    idx_a = 0 if frame_a is None else frame_a
    if not want_animation:
        return "picture", [idx_a]
    if frame_b is not None:
        idx_b = frame_b
    elif total_frames >= 2:
        idx_b = total_frames // 2
        if idx_b == idx_a:
            idx_b = (idx_a + 1) % total_frames
    else:
        idx_b = idx_a
    return "animation", [idx_a, idx_b]


def _decode_and_sample_pil(
    data: bytes,
    dst_w: int,
    dst_h: int,
    *,
    fit: str,
    resample: str,
    zoom: float,
    offset_x: float,
    offset_y: float,
    animated: str,
    frame_a: int | None,
    frame_b: int | None,
) -> tuple[str, list[list[tuple[int, int, int, int]]]]:
    """Decode single or animated image with Pillow and return sampled RGBA frame(s)."""
    assert Image is not None and ImageOps is not None
    try:
        with Image.open(io.BytesIO(data)) as raw_im:
            if raw_im.width <= 0 or raw_im.height <= 0:
                raise ValueError("Image has invalid dimensions")
            if raw_im.width * raw_im.height > MAX_IMAGE_PIXELS:
                raise ValueError("Choose an image below 32 megapixels")
            total_frames = min(getattr(raw_im, "n_frames", 1), MAX_GIF_FRAMES)
            kind, indices = _select_frame_indices(total_frames, animated, frame_a, frame_b)
            needed = set(indices)
            extracted: dict[int, Image.Image] = {}
            if total_frames == 1:
                im = ImageOps.exif_transpose(raw_im)
                if im.width * im.height > MAX_IMAGE_PIXELS:
                    raise ValueError("Choose an image below 32 megapixels")
                extracted[0] = im.convert("RGBA")
            else:
                max_needed = max(needed)
                for idx in range(max_needed + 1):
                    raw_im.seek(idx)
                    if idx in needed:
                        extracted[idx] = raw_im.convert("RGBA").copy()
    except (UnidentifiedImageError, OSError, ValueError) as err:
        if isinstance(err, ValueError) and (
            "32 megapixels" in str(err)
            or "animated must be" in str(err)
            or "frame_a" in str(err)
            or "frame_b" in str(err)
        ):
            raise
        raise ValueError(f"Image could not be opened: {err}") from err

    sampled_cache: dict[int, list[tuple[int, int, int, int]]] = {}
    for idx in needed:
        sampled_cache[idx] = _resample_pil_rgba(
            extracted[idx],
            dst_w,
            dst_h,
            fit=fit,
            resample=resample,
            zoom=zoom,
            offset_x=offset_x,
            offset_y=offset_y,
        )
    return kind, [sampled_cache[idx] for idx in indices]


def _apply_canvas_transform(
    pixels: list[int],
    width: int,
    height: int,
    *,
    rotation: int = 0,
    flip_h: bool = False,
    flip_v: bool = False,
) -> list[int]:
    """Apply optional rotation/flip to the rendered canvas before splitting."""
    if rotation == 0 and not flip_h and not flip_v:
        return pixels
    if width == MATRIX_WIDTH and height == MATRIX_HEIGHT:
        return transform_frame(
            pixels, {"rotation": rotation, "flip_h": flip_h, "flip_v": flip_v}
        )

    result = list(pixels)
    turns = rotation // 90
    if turns == 2:
        result = [
            result[(height - 1 - y) * width + (width - 1 - x)]
            for y in range(height)
            for x in range(width)
        ]
    elif turns in (1, 3):
        rotated = [PIXEL_OFF] * (width * height)
        left = (width - height) // 2
        top = (height - width) // 2
        for y in range(height):
            for x in range(width):
                if turns == 1:
                    sx = y - top
                    sy = height - 1 - (x - left)
                else:
                    sx = width - 1 - (y - top)
                    sy = x - left
                if 0 <= sx < width and 0 <= sy < height:
                    rotated[y * width + x] = result[sy * width + sx]
        result = rotated
    if flip_h:
        result = [
            result[y * width + (width - 1 - x)] for y in range(height) for x in range(width)
        ]
    if flip_v:
        result = [
            result[(height - 1 - y) * width + x] for y in range(height) for x in range(width)
        ]
    return result


def image_bytes_to_frames(
    data: bytes,
    *,
    width: int = MATRIX_WIDTH,
    height: int = MATRIX_HEIGHT,
    fit: str = "contain",
    resample: str = "smooth",
    mode: str = "photo",
    zoom: float = 1.0,
    offset_x: float = 0.0,
    offset_y: float = 0.0,
    dark_threshold: float | None = None,
    highlight_threshold: float = 0.78,
    white_threshold: float | None = None,
    dither: bool = False,
    rotation: int = 0,
    flip_h: bool = False,
    flip_v: bool = False,
    animated: str = "auto",
    frame_a: int | None = None,
    frame_b: int | None = None,
) -> tuple[str, list[list[int]]]:
    """Convert raw image/GIF bytes into ``(kind, frames)`` for Hello Fairy curtains.

    Returns ``("picture", [frame0])`` for static images or ``("animation", [f0, f1])``
    for animated GIFs/WebPs when ``animated`` allows animation.
    """
    if not isinstance(data, (bytes, bytearray)) or not data:
        raise ValueError("Image data must be non-empty bytes")
    if len(data) > MAX_IMAGE_BYTES:
        raise ValueError("Image exceeds the 15 MB size limit")
    if type(width) is not int or width not in range(
        MATRIX_WIDTH, MATRIX_WIDTH * 8 + 1, MATRIX_WIDTH
    ):
        raise ValueError("Width must be a multiple of 20 between 20 and 160 (1 to 8 curtains)")
    if type(height) is not int or height != MATRIX_HEIGHT:
        raise ValueError(f"Height must be {MATRIX_HEIGHT}")
    if fit not in VALID_FIT_MODES:
        raise ValueError(f"fit must be one of {', '.join(VALID_FIT_MODES)}")
    if resample not in VALID_RESAMPLE_MODES:
        raise ValueError(f"resample must be one of {', '.join(VALID_RESAMPLE_MODES)}")
    if mode not in VALID_COLOR_MODES:
        raise ValueError(f"mode must be one of {', '.join(VALID_COLOR_MODES)}")
    if isinstance(zoom, bool) or not isinstance(zoom, (int, float)) or not 1.0 <= zoom <= 5.0:
        raise ValueError("zoom must be between 1.0 and 5.0")
    if (
        isinstance(offset_x, bool)
        or not isinstance(offset_x, (int, float))
        or not -1.0 <= offset_x <= 1.0
    ):
        raise ValueError("offset_x must be between -1.0 and 1.0")
    if (
        isinstance(offset_y, bool)
        or not isinstance(offset_y, (int, float))
        or not -1.0 <= offset_y <= 1.0
    ):
        raise ValueError("offset_y must be between -1.0 and 1.0")
    if type(rotation) is not int or rotation not in (0, 90, 180, 270):
        raise ValueError("rotation must be 0, 90, 180, or 270 degrees")
    if type(flip_h) is not bool or type(flip_v) is not bool:
        raise ValueError("flip_h and flip_v must be booleans")

    raw = bytes(data)
    if HAS_PIL:
        kind, rgba_frames = _decode_and_sample_pil(
            raw,
            width,
            height,
            fit=fit,
            resample=resample,
            zoom=float(zoom),
            offset_x=float(offset_x),
            offset_y=float(offset_y),
            animated=animated,
            frame_a=frame_a,
            frame_b=frame_b,
        )
    else:
        src_w, src_h, raw_frames = _decode_frames_stdlib(raw)
        kind, indices = _select_frame_indices(len(raw_frames), animated, frame_a, frame_b)
        sampled_cache: dict[int, list[tuple[int, int, int, int]]] = {}
        for idx in set(indices):
            sampled_cache[idx] = _sample_rgba_stdlib(
                src_w,
                src_h,
                raw_frames[idx],
                width,
                height,
                fit=fit,
                resample=resample,
                zoom=float(zoom),
                offset_x=float(offset_x),
                offset_y=float(offset_y),
            )
        rgba_frames = [sampled_cache[idx] for idx in indices]

    frames = [
        _apply_canvas_transform(
            quantize_rgba_frame(
                rgba_pixels,
                width,
                height,
                mode=mode,
                dark_threshold=dark_threshold,
                highlight_threshold=highlight_threshold,
                white_threshold=white_threshold,
                dither=dither,
            ),
            width,
            height,
            rotation=rotation,
            flip_h=flip_h,
            flip_v=flip_v,
        )
        for rgba_pixels in rgba_frames
    ]
    return kind, frames


def image_bytes_to_pixels(
    data: bytes,
    *,
    width: int = MATRIX_WIDTH,
    height: int = MATRIX_HEIGHT,
    fit: str = "contain",
    resample: str = "smooth",
    mode: str = "vivid",
    zoom: float = 1.0,
    offset_x: float = 0.0,
    offset_y: float = 0.0,
    dark_threshold: float | None = None,
    highlight_threshold: float = 0.78,
    white_threshold: float | None = None,
    dither: bool = False,
    rotation: int = 0,
    flip_h: bool = False,
    flip_v: bool = False,
) -> list[int]:
    """Convert raw image bytes into one row-major Hello Fairy DIY frame."""
    _, frames = image_bytes_to_frames(
        data,
        width=width,
        height=height,
        fit=fit,
        resample=resample,
        mode=mode,
        zoom=zoom,
        offset_x=offset_x,
        offset_y=offset_y,
        dark_threshold=dark_threshold,
        highlight_threshold=highlight_threshold,
        white_threshold=white_threshold,
        dither=dither,
        rotation=rotation,
        flip_h=flip_h,
        flip_v=flip_v,
        animated="static",
    )
    return frames[0]


def prepare_curtain_frames(
    pixels: Sequence[int],
    addresses: Sequence[str],
    *,
    orientations: dict[str, dict] | None = None,
    apply_orientation: bool = True,
) -> list[list[int]]:
    """Split a virtual canvas across curtains and apply saved installation corrections."""
    frames = split_virtual_frame(pixels, len(addresses))
    if not apply_orientation or not orientations:
        return frames
    return [
        transform_frame(frame, orientations.get(address.strip().upper()))
        for frame, address in zip(frames, addresses, strict=True)
    ]
