"""Tests for 20x20 image/GIF conversion and HA upload_image / save_image_preset actions."""

from __future__ import annotations

import asyncio
import base64
import struct
import zlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from custom_components import hello_fairy_ble as integration
from custom_components.hello_fairy_ble.const import DOMAIN
from custom_components.hello_fairy_ble.image_upload import (
    MAX_IMAGE_BYTES,
    decode_base64_image,
    image_bytes_to_frames,
    image_bytes_to_pixels,
    prepare_curtain_frames,
    quantize_rgba_frame,
    rgb_to_pixel_byte_with_thresholds,
)
from custom_components.hello_fairy_ble.pixel_protocol import PIXEL_OFF, PIXEL_WHITE

from .conftest import ADDRESS


def _make_png(width: int, height: int, rgba_rows: list[bytes]) -> bytes:
    """Build a valid uncompressed-filter RGBA PNG using stdlib only."""

    def chunk(kind: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(kind + payload) & 0xFFFFFFFF
        return struct.pack(">I4s", len(payload), kind) + payload + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    raw = b"".join(b"\x00" + row for row in rgba_rows)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


def _make_solid_png(width: int, height: int, r: int, g: int, b: int, a: int = 255) -> bytes:
    row = bytes([r, g, b, a]) * width
    return _make_png(width, height, [row] * height)


def _make_bmp_24(width: int, height: int, bgr_pixel: tuple[int, int, int]) -> bytes:
    """Build a valid 24-bit bottom-up uncompressed BMP."""
    stride = ((width * 3) + 3) & ~3
    pad = b"\x00" * (stride - width * 3)
    row = bytes(bgr_pixel) * width + pad
    pixels = row * height
    file_size = 54 + len(pixels)
    header = struct.pack("<2sIHHI", b"BM", file_size, 0, 0, 54)
    dib = struct.pack("<IiiHHIIiiII", 40, width, height, 1, 24, 0, len(pixels), 2835, 2835, 0, 0)
    return header + dib + pixels


def _lzw_encode_uncompressed(indices: list[int], min_code_size: int = 2) -> bytes:
    """Emit a simple valid GIF LZW stream (clear code + literal codes + EOI)."""
    clear = 1 << min_code_size
    eoi = clear + 1
    code_size = min_code_size + 1
    codes = [clear]
    max_chunk = (1 << code_size) - eoi - 2
    for idx, val in enumerate(indices):
        if idx > 0 and idx % max_chunk == 0:
            codes.append(clear)
        codes.append(val)
    codes.append(eoi)
    out = bytearray()
    bit_buf = 0
    bit_count = 0
    for code in codes:
        bit_buf |= code << bit_count
        bit_count += code_size
        while bit_count >= 8:
            out.append(bit_buf & 0xFF)
            bit_buf >>= 8
            bit_count -= 8
    if bit_count > 0:
        out.append(bit_buf & 0xFF)
    return bytes(out)


def _make_animated_gif(width: int, height: int, frame_color_indices: list[int]) -> bytes:
    """Build a valid multi-frame GIF89a with a 4-color global palette (R, G, B, W)."""
    palette = bytes([255, 0, 0, 0, 255, 0, 0, 0, 255, 255, 255, 255])
    # packed: GCT flag=1, color res=7, sort=0, size=1 (4 colors) -> 0xF1
    out = bytearray(b"GIF89a" + struct.pack("<HHBBB", width, height, 0xF1, 0, 0) + palette)
    for color_idx in frame_color_indices:
        # Graphic Control Extension (100ms delay, no transparency)
        out.extend(b"\x21\xf9\x04\x00\x0a\x00\x00\x00")
        # Image Descriptor
        out.extend(b"\x2c" + struct.pack("<HHHHB", 0, 0, width, height, 0))
        lzw = _lzw_encode_uncompressed([color_idx] * (width * height), min_code_size=2)
        out.append(2)  # min_code_size
        for pos in range(0, len(lzw), 255):
            chunk = lzw[pos : pos + 255]
            out.append(len(chunk))
            out.extend(chunk)
        out.append(0)  # block terminator
    out.append(0x3B)  # trailer
    return bytes(out)


def test_photo_mode_separates_skin_tone_shadows_and_highlights():
    """Monochromatic warm-brown photos (like KEKW) carve shadows to OFF and highlights to WHITE."""
    rgba: list[tuple[int, int, int, int]] = []
    for y in range(20):
        for x in range(20):
            if 10 <= y <= 15 and 5 <= x <= 14:
                rgba.append((45, 22, 15, 255))  # dark brown mouth (V ~ 0.18)
            elif y <= 3 and 5 <= x <= 14:
                rgba.append((245, 195, 170, 255))  # bright forehead highlight (V ~ 0.96, S ~ 0.31)
            else:
                rgba.append((175, 95, 65, 255))  # midtone orange-brown skin (V ~ 0.69)

    vivid = quantize_rgba_frame(rgba, 20, 20, mode="vivid")
    assert PIXEL_OFF not in vivid  # classic vivid turns everything orange-red!

    photo = quantize_rgba_frame(rgba, 20, 20, mode="photo")
    assert photo[12 * 20 + 10] == PIXEL_OFF  # dark brown mouth is OFF
    assert photo[1 * 20 + 10] == PIXEL_WHITE  # forehead highlight is WHITE
    assert 0 <= photo[7 * 20 + 10] <= 20  # midtone skin stays warm orange-red hue


def test_photo_mode_preserves_solid_primary_colors():
    """Uniform primary images (low dynamic range) must keep their exact vivid colors."""
    for rgb, expected in (
        ((255, 0, 0), 0),
        ((0, 255, 0), 60),
        ((0, 0, 255), 120),
        ((255, 255, 255), PIXEL_WHITE),
        ((0, 0, 0), PIXEL_OFF),
    ):
        png = _make_solid_png(20, 20, *rgb)
        pixels = image_bytes_to_pixels(png, mode="photo")
        assert len(pixels) == 400
        assert all(p == expected for p in pixels)


def test_png_bmp_and_animated_gif_decoding():
    """PNG, BMP, and multi-frame GIF decode cleanly into 20x20 frames."""
    bmp = _make_bmp_24(10, 10, (255, 0, 0))  # BGR blue
    bmp_pixels = image_bytes_to_pixels(bmp, mode="vivid", resample="pixel")
    assert len(bmp_pixels) == 400
    assert all(p == 120 for p in bmp_pixels)

    gif = _make_animated_gif(10, 10, [0, 1, 2])  # red, green, blue
    kind, frames = image_bytes_to_frames(gif, mode="vivid", animated="auto")
    assert kind == "animation"
    assert len(frames) == 2
    assert all(p == 0 for p in frames[0])  # frame 0 = red
    assert all(p == 60 for p in frames[1])  # frame 1 (3 // 2) = green

    kind_static, static_frames = image_bytes_to_frames(
        gif, mode="vivid", animated="static", frame_a=2
    )
    assert kind_static == "picture"
    assert len(static_frames) == 1
    assert all(p == 120 for p in static_frames[0])


def test_fit_modes_and_base64_decoding():
    """Contain leaves black bars; cover/stretch fill all 400 LEDs; data URIs decode."""
    wide_png = _make_solid_png(40, 10, 0, 255, 0)
    contain = image_bytes_to_pixels(wide_png, fit="contain", resample="pixel", mode="vivid")
    cover = image_bytes_to_pixels(wide_png, fit="cover", resample="pixel", mode="vivid")
    stretch = image_bytes_to_pixels(wide_png, fit="stretch", resample="pixel", mode="vivid")
    assert contain[0] == PIXEL_OFF  # top letterbox bar
    assert contain[10 * 20 + 10] == 60  # center green
    assert all(p == 60 for p in cover)
    assert all(p == 60 for p in stretch)

    uri = "data:image/png;base64," + base64.b64encode(wide_png).decode("ascii")
    assert decode_base64_image(uri) == wide_png

    with pytest.raises(ValueError, match="base64"):
        decode_base64_image("data:image/png,raw-not-base64")
    with pytest.raises(ValueError, match="15 MB"):
        image_bytes_to_pixels(b"\x00" * (MAX_IMAGE_BYTES + 1))


def test_rgb_threshold_and_orientation_helpers():
    assert rgb_to_pixel_byte_with_thresholds(30, 0, 0, dark_threshold=0.2) == PIXEL_OFF
    assert rgb_to_pixel_byte_with_thresholds(255, 0, 0, a=0) == PIXEL_OFF

    frame = [PIXEL_OFF] * 400
    frame[0] = 0  # top-left red
    oriented = prepare_curtain_frames(
        frame,
        [ADDRESS],
        orientations={ADDRESS: {"rotation": 90, "flip_h": False, "flip_v": False}},
        apply_orientation=True,
    )
    assert oriented[0][19] == 0  # rotated 90 deg CW -> top-right


async def _setup_services_with_library(hass):
    from custom_components.hello_fairy_ble.library import async_setup_library

    with patch.object(integration, "async_setup_studio", AsyncMock()):
        assert await integration.async_setup(hass, {})
    return await async_setup_library(hass)


async def test_upload_image_service_single_and_animated_and_save_as(hass, hass_storage, tmp_path):
    """upload_image handles local path, animated GIF, saved orientation, and save_as."""
    from .test_library import curtain

    library = await _setup_services_with_library(hass)
    target = curtain(hass)
    await library.command(
        "save_orientation",
        {"address": ADDRESS, "rotation": 90, "flip_h": False, "flip_v": False},
    )

    # 20x20 PNG with top-left red pixel only
    rows = [b"\xff\x00\x00\xff" + b"\x00\x00\x00\xff" * 19] + [b"\x00\x00\x00\xff" * 20] * 19
    img_path = tmp_path / "dot.png"
    img_path.write_bytes(_make_png(20, 20, rows))

    with patch.object(hass.config, "is_allowed_path", return_value=True):
        await hass.services.async_call(
            DOMAIN,
            "upload_image",
            {
                "address": ADDRESS,
                "image_path": str(img_path),
                "mode": "vivid",
                "resample": "pixel",
                "movement": "left",
                "speed": 40,
                "save_as": "Red Dot",
            },
            blocking=True,
        )

    target.set_frame.assert_awaited_once()
    sent_frame = target.set_frame.await_args.args[0]
    assert sent_frame[19] == 0  # top-left rotated 90 deg CW by saved orientation
    target.set_diy_playback.assert_awaited_once_with("picture", "left", 40, 100)
    assert [d["name"] for d in library.data["designs"]] == ["Red Dot"]
    # Stored design remains in logical coordinates (unrotated)
    assert library.data["designs"][0]["design"]["frames"][0][0] == 0

    # Animated GIF uploaded via base64 uses set_two_picture_animation
    target.set_frame.reset_mock()
    target.set_two_picture_animation.reset_mock()
    target.set_diy_playback.reset_mock()
    gif_b64 = base64.b64encode(_make_animated_gif(10, 10, [0, 1])).decode("ascii")
    await hass.services.async_call(
        DOMAIN,
        "upload_image",
        {
            "address": ADDRESS,
            "image_data": gif_b64,
            "mode": "vivid",
            "apply_orientation": False,
        },
        blocking=True,
    )
    target.set_two_picture_animation.assert_awaited_once()
    anim_frames = target.set_two_picture_animation.await_args.args[0]
    assert all(p == 0 for p in anim_frames[0])
    assert all(p == 60 for p in anim_frames[1])
    target.set_diy_playback.assert_not_awaited()


async def test_save_image_preset_stores_without_ble_writes(hass, hass_storage):
    """save_image_preset converts and saves a 20x20 preset without sending over BLE."""
    from .test_library import curtain

    library = await _setup_services_with_library(hass)
    target = curtain(hass)
    png_b64 = base64.b64encode(_make_solid_png(20, 20, 0, 255, 0)).decode("ascii")

    await hass.services.async_call(
        DOMAIN,
        "save_image_preset",
        {"name": "KEKW", "image_data": png_b64, "mode": "photo"},
        blocking=True,
    )
    assert len(library.data["designs"]) == 1
    assert library.data["designs"][0]["name"] == "KEKW"
    assert all(p == 60 for p in library.data["designs"][0]["design"]["frames"][0])
    target.set_frame.assert_not_awaited()

    # Overwrite=False rejects duplicate preset name
    with pytest.raises(ServiceValidationError, match="already exists"):
        await hass.services.async_call(
            DOMAIN,
            "save_image_preset",
            {"name": "KEKW", "image_data": png_b64, "overwrite": False},
            blocking=True,
        )


async def test_upload_image_rejects_disallowed_path_and_preserves_playlist(
    hass, hass_storage, tmp_path
):
    """Invalid upload_image requests must not stop a running Studio playlist."""
    from .test_library import curtain, saved

    library = await _setup_services_with_library(hass)
    target = curtain(hass)
    await saved(library)
    entered = asyncio.Event()
    original_hold = library._hold

    async def hold(_seconds):
        entered.set()
        await original_hold(86400)

    img_path = tmp_path / "secret.png"
    img_path.write_bytes(_make_solid_png(20, 20, 255, 0, 0))

    with (
        patch.object(library, "_hold", hold),
        patch.object(hass.config, "is_allowed_path", return_value=False),
    ):
        await library.command("start", {"addresses": [ADDRESS]})
        await asyncio.wait_for(entered.wait(), 1)
        target.set_frame.reset_mock()
        try:
            with pytest.raises(ServiceValidationError, match="not allowed"):
                await hass.services.async_call(
                    DOMAIN,
                    "upload_image",
                    {"address": ADDRESS, "image_path": str(img_path)},
                    blocking=True,
                )
            with pytest.raises(ServiceValidationError, match="image_path or image_data"):
                await hass.services.async_call(
                    DOMAIN,
                    "upload_image",
                    {"address": ADDRESS},
                    blocking=True,
                )
            with pytest.raises(ServiceValidationError, match="base64"):
                await hass.services.async_call(
                    DOMAIN,
                    "upload_image",
                    {"address": ADDRESS, "image_data": "!!!not-base64!!!"},
                    blocking=True,
                )
            assert library.active
            assert library.status["state"] == "holding"
            target.set_frame.assert_not_awaited()
        finally:
            await library.stop()


async def test_upload_image_transport_error_surfaces_as_ha_error(hass, hass_storage):
    """BLE write errors surface as HomeAssistantError."""
    await _setup_services_with_library(hass)
    target = SimpleNamespace(set_frame=AsyncMock(side_effect=ConnectionError("ble down")))
    png_b64 = base64.b64encode(_make_solid_png(20, 20, 255, 0, 0)).decode("ascii")
    with patch.object(integration, "_coordinator_for_address", return_value=target):
        with pytest.raises(HomeAssistantError, match="ble down"):
            await hass.services.async_call(
                DOMAIN,
                "upload_image",
                {"address": ADDRESS, "image_data": png_b64},
                blocking=True,
            )
