"""Decode the primary HEIF image, including its grid, in an isolated worker."""
from __future__ import annotations

import json
import sys
from io import BytesIO
from pathlib import Path

import pillow_heif
from PIL import Image, ImageCms, ImageOps


def convert_to_jpeg(source: Path, destination: Path) -> dict:
    mime = pillow_heif.get_file_mimetype(source)
    primary_index = None
    if mime in ("image/heic", "image/heif", "image/heic-sequence", "image/heif-sequence"):
        container = pillow_heif.open_heif(source, convert_hdr_to_8bit=True)
        primary_index = container.primary_index
        # libheif assembles grid tiles and applies HEIF rotation/mirror itself.
        # Do not seek image 0 or apply the informational HEIF EXIF orientation.
        image = container.to_pillow()
        decoder = "libheif-primary"
        if image.size != container.size:
            image.close()
            raise ValueError("Decoded image size differs from the primary HEIF image")
    else:
        # Pillow has a native AVIF decoder. It also tolerates a JPEG/PNG that
        # a Matrix client incorrectly named .heic, without selecting a video tile.
        with Image.open(source) as opened:
            opened.load()
            image = ImageOps.exif_transpose(opened)
        decoder = "pillow"

    try:
        width, height = image.size
        if width <= 0 or height <= 0:
            raise ValueError("Image has invalid dimensions")
        profile = image.info.get("icc_profile")
        if "A" in image.getbands():
            rgba = image.convert("RGBA")
            try:
                rgb = Image.new("RGB", image.size, "white")
                rgb.paste(rgba, mask=rgba.getchannel("A"))
            finally:
                rgba.close()
        else:
            rgb = image.convert("RGB")
        try:
            # Convert tagged wide-gamut RGB photos to sRGB for MAX clients.
            # GPS/EXIF thumbnails and stale orientation tags are not copied.
            if profile:
                srgb = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB"))
                converted = ImageCms.profileToProfile(
                    rgb, BytesIO(profile), srgb, outputMode="RGB"
                )
                rgb.close()
                rgb = converted
                profile = srgb.tobytes()
            options = {"icc_profile": profile} if profile else {}
            rgb.save(destination, "JPEG", quality=95, subsampling=0,
                     optimize=True, progressive=False, **options)
        finally:
            rgb.close()
    finally:
        image.close()

    # Verify a complete, decodable JPEG at the original primary image size.
    with Image.open(destination) as check:
        check.load()
        if check.format != "JPEG" or check.size != (width, height):
            raise ValueError("JPEG verification failed")
    return {"width": width, "height": height, "decoder": decoder,
            "primary_index": primary_index}


def main() -> None:
    if len(sys.argv) != 3:
        raise SystemExit("Usage: python -m mautrix_max.media_convert INPUT OUTPUT.jpg")
    try:
        result = convert_to_jpeg(Path(sys.argv[1]), Path(sys.argv[2]))
    except Exception as error:
        print(f"{type(error).__name__}: {error}", file=sys.stderr)
        raise SystemExit(1) from None
    print(json.dumps(result))


if __name__ == "__main__":
    main()
