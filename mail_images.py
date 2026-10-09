"""The /mail routes' image handling: a message part's bytes are sniffed
(the declared Content-Type is not to be trusted) and either served inline
in their real format (a format a browser shows), decoded to a JPEG a
browser can show (a .dng camera raw, a .tif scan) and cached on disk, or
offered as a download of their original bytes."""
import asyncio
import hashlib
import io
import logging
import os

from PIL import Image, ImageFilter
import numpy as np

# The camera-raw decoder (optional): the .dng RAW parts a browser cannot
# display are decoded to JPEGs for the thread view (see
# _image_part_to_jpeg); without rawpy they are offered as downloads of
# their original bytes instead.
try:
    import rawpy
except ImportError:
    rawpy = None

from quart import Response
from werkzeug.http import dump_options_header
from urllib.parse import quote


# Content types a browser displays in a page (a PDF, an image, plain
# text, a few common audio/video formats): the /mail/<key>/attach/<idx>
# and /mail/<key>/cid/<idx> routes serve those inline, and everything
# else as a download - a blank inline page is no use for a .dng camera
# raw, a .zip or a .docx, whose bytes the browser cannot show. A part's
# declared image type is sniffed against its bytes before trusting it
# (see _sniff_image_kind: this mailbox's iPhone mail app labelled one
# message's .dng camera raw image/x-adobe-dng and a sibling message's
# identical bytes image/jpeg).
INLINE_DISPLAYABLE = {
    "application/pdf",
    "image/jpeg", "image/png", "image/gif", "image/webp",
    "image/bmp", "image/avif", "image/svg+xml",
    "text/plain",
    "audio/mpeg", "audio/wav",
    "video/mp4", "video/webm",
}


def _sniff_image_kind(data: bytes) -> str:
    """The image format a part's bytes actually are, by their magic
    numbers: 'jpeg', 'png', 'gif', 'webp', 'bmp', 'avif' or 'svg' (a
    format a browser shows, see IMAGE_KIND_INLINE), 'tiff' (a TIFF
    container - a .dng camera raw is one, as is a .tif scan) or
    'unknown'. The part's declared Content-Type is not consulted: it is
    not to be trusted (see INLINE_DISPLAYABLE's note)."""
    if data.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data[:4].startswith(b"GIF8"):
        return "gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data[:2] == b"BM":
        return "bmp"
    if data[4:8] == b"ftyp" and data[8:12] in (b"avif", b"avis", b"mif1"):
        return "avif"
    if b"<svg" in data[:4096]:
        return "svg"
    if data[:4] in (b"II*\x00", b"MM\x00*"):
        return "tiff"
    return "unknown"


# A _sniff_image_kind result a browser shows as-is, and the Content-
# Type the /attach/ and /cid/ routes serve those bytes with (the part's
# declared type may be a lie).
IMAGE_KIND_INLINE = {
    "jpeg": "image/jpeg", "png": "image/png", "gif": "image/gif",
    "webp": "image/webp", "bmp": "image/bmp", "avif": "image/avif",
    "svg": "image/svg+xml",
}

# On-disk cache of the JPEGs _image_part_to_jpeg decodes from the
# non-displayable image parts (the camera raws a browser cannot show):
# one file per part, named by a sha-1 of the part's bytes - the maildir
# files are immutable, so the same part decodes to the same JPEG, and
# only the first view of a part pays the decode.
MAIL_JPEG_CACHE = "/srv/code/bill/.mail_jpegs"

# The unsharp mask the decoded RAWs get (radius in pixels, the detail
# added as a percentage): the camera's pipeline edge-emphasizes its
# JPEGs and rawpy's demosaic does not, so without it the decode reads
# ~40% softer (its high-frequency energy measured ~0.9 vs the camera's
# 1.6, target.jpg) even after the brightness match. 2/170 reproduces
# the camera's local contrast after the q85 JPEG re-encode almost
# exactly (1.61 vs 1.61); the 2-level threshold keeps amplification out
# of the flat areas, the way the camera's masked sharpening does. A
# radius of 0 switches it off.
JPEG_SHARPEN = (2, 170)

# The luma (Rec.709 brightness) CDF of target.jpg - the iPhone's own
# rendering of this mailbox's IMG_0995 (the same RAW travels in the
# thread's other message): the distribution a decoded camera raw's
# brightness is matched to (see _match_to_reference). Precomputed as a
# 256-entry table, so the app needs no image file at runtime; when it
# is missing, matching is skipped and the decode is served as-is.
PHOTO_MATCH_CDF = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               "photo_match_cdf.npz")

_ref_luma_cdf = None  # not loaded yet


def _reference_luma_cdf():
    """The reference luma CDF (256 entries) - None when PHOTO_MATCH_CDF
    is missing (matching is skipped). Cached for the process lifetime."""
    global _ref_luma_cdf
    if _ref_luma_cdf is None:
        try:
            with np.load(PHOTO_MATCH_CDF) as z:
                _ref_luma_cdf = z["luma_cdf"]
        except (OSError, ValueError, KeyError):
            logging.warning("no photo reference at %s; decoded RAWs will "
                            "not be matched to it", PHOTO_MATCH_CDF)
            _ref_luma_cdf = False
    return None if _ref_luma_cdf is False else _ref_luma_cdf


def _match_to_reference(arr_u8, ref_cdf, max_shift: int = 40):
    """Match a decoded photo's luma (brightness) distribution to the
    reference's (see PHOTO_MATCH_CDF): each pixel's luma keeps its
    percentile rank within the decode and takes that same rank in the
    reference, so a RAW that libraw decodes dark follows the exposure
    and tone of the camera's own rendering - target.jpg, whatever the
    scene. Luma-only on purpose: the decode's own color balance is kept
    (this mailbox's RAWs decode with about the camera's balance; a
    per-channel match would impose the reference scene's white balance
    on photos of other scenes), and every pixel is scaled uniformly,
    so hues and edges are untouched. max_shift caps how far any pixel's
    luma may move: on the photos the reference fits the cap is never
    reached (its decode remaps by at most ~40 levels), but a far-off
    photo (a night shot stretched to a bright reference) is limited to
    a gentle nudge instead of a noise-amplifying re-illumination."""
    x = arr_u8.astype(np.float32) / 255.0
    luma = (0.2126 * x[..., 0] + 0.7152 * x[..., 1]
            + 0.0722 * x[..., 2])
    hist, _ = np.histogram(luma.ravel(), bins=256, range=(0, 1))
    cdf = np.cumsum(hist).astype(np.float64)
    if cdf[-1] == 0:
        return arr_u8
    cdf /= cdf[-1]
    lut = np.clip(np.searchsorted(ref_cdf, cdf), 0, 255)
    levels = np.arange(256)
    lut = np.clip(lut, levels - max_shift, levels + max_shift)
    new_luma = lut[np.clip((luma * 255).astype(np.intp), 0, 255)] / 255.0
    scale = np.where(luma > 1e-4, new_luma / luma, 1.0)
    out = x * scale[..., None]
    return np.clip(np.round(out * 255.0), 0, 255).astype(np.uint8)


def _looks_like_dng(data: bytes) -> bool:
    """A TIFF container's DNG signature in its header region (a plain
    .tif scan has none): whether the part is a camera raw, which only
    rawpy can decode - PIL's open of a raw is undemosaiced garbage, so
    the raw parts must not fall back to it."""
    return data.find(b"DNG", 0, 65536) != -1


def _decodable_image(ctype: str) -> bool:
    """A non-displayable image type _image_part_to_jpeg can still show:
    the camera raws (a .dng) rawpy demosaics (when installed), a .tif
    scan PIL opens."""
    return (ctype.startswith("image/")
            and ctype not in INLINE_DISPLAYABLE
            and (rawpy is not None or ctype == "image/tiff"))


def _auto_exp_shift(rgb, target_luma: float = 0.35,
                    max_shift: float = 3.0) -> float:
    """The extra exposure, in EV (1.0 = none), a decoded RAW needs to
    reach a median Rec.709 luma of ~0.35: the auto-brighted decodes of
    this mailbox's iPhone RAWs sit a touch under it, a few bright
    highlights would skew a mean, so the median is what is lifted. The
    lift is capped at max_shift so a black frame cannot be boosted into
    pure noise."""
    img = rgb.astype(np.float32) / 255.0
    luma = (0.2126 * img[..., 0] + 0.7152 * img[..., 1]
            + 0.0722 * img[..., 2])
    # np.median, not luma.median: this numpy (2.5) dropped the ndarray
    # method, the ufunc remains.
    current = float(np.median(luma))
    if current <= 1e-4:
        return max_shift
    return float(np.clip(target_luma / current, 1.0, max_shift))


def _image_part_to_jpeg(data: bytes, ctype: str) -> bytes | None:
    """The bytes of an image part a browser cannot display (a .dng
    camera raw - the photo an iPhone's mail app sends as a message's
    inline part - or a .tif scan) decoded to a JPEG a browser can show:
    rawpy demosaics the raw to sRGB (libraw's auto-bright recovers most
    shots, a second exposure lift the shots it still leaves too dark,
    see _auto_exp_shift), the decode's brightness is matched to the
    reference in PHOTO_MATCH_CDF (the camera's own rendering of this
    mailbox's photos, see _match_to_reference), the camera's edge
    emphasis is restored (JPEG_SHARPEN), PIL opens a .tif (its first
    page), PIL stores the JPEG. None when neither can decode it (or rawpy is not installed
    and the part is a raw), and the part is then offered as a download
    of its original bytes. The JPEG is cached on disk (see
    MAIL_JPEG_CACHE), so the decode happens only once per part."""
    # The b"v" tag bumps the key whenever the decode recipe changes, so
    # the JPEGs an older recipe cached are re-decoded.
    path = os.path.join(MAIL_JPEG_CACHE,
                        hashlib.sha1(b"v8" + data).hexdigest() + ".jpg")
    try:
        with open(path, "rb") as f:
            return f.read()
    except FileNotFoundError:
        pass
    img = None
    if rawpy is not None:
        try:
            with rawpy.imread(io.BytesIO(data)) as r:
                # The baseline decode: libraw's auto-bright recovers most
                # shots, the (2.222, 4.5) sRGB gamma curve is what a
                # browser expects (a linear decode looks dark and
                # washed-out).
                arr = r.postprocess(
                    use_camera_wb=True, output_color=rawpy.ColorSpace.sRGB,
                    output_bps=8, no_auto_bright=False, auto_bright_thr=0.02,
                    gamma=(2.222, 4.5))
                # A second, stronger exposure lift for the shots
                # auto-bright still leaves too dark (a night shot):
                # highlights preserved, capped at 3 EV.
                if (shift := _auto_exp_shift(arr)) > 1.05:
                    arr = r.postprocess(
                        use_camera_wb=True, output_color=rawpy.ColorSpace.sRGB,
                        output_bps=8, no_auto_bright=False,
                        auto_bright_thr=0.02, gamma=(2.222, 4.5),
                        exp_shift=shift, exp_preserve_highlights=0.45)
                # The finish: matching the decode's brightness to the
                # reference (target.jpg, the camera's own rendering of
                # this mailbox's RAWs) picks up the exposure and tone
                # the camera's pipeline applies - the photo ends up
                # looking the way the camera sent it.
                if (ref := _reference_luma_cdf()) is not None:
                    arr = _match_to_reference(arr, ref)
                img = Image.fromarray(arr)
                # The camera's edge emphasis, see JPEG_SHARPEN.
                if (radius := JPEG_SHARPEN[0]) > 0:
                    img = img.filter(ImageFilter.UnsharpMask(
                        radius=radius, percent=JPEG_SHARPEN[1], threshold=2))
        except Exception:
            img = None
    # A plain .tif scan PIL decodes; a raw the part is not (a .dng
    # rawpy cannot open): PIL's open of it would be undemosaiced
    # garbage, the part is instead offered as a download.
    if (img is None and ctype == "image/tiff" and not _looks_like_dng(data)):
        try:
            img = Image.open(io.BytesIO(data)).convert("RGB")
        except Exception:
            pass
    if img is None:
        logging.debug("could not decode a %s image part to a JPEG", ctype)
        return None
    try:
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=85)
        jpeg = buf.getvalue()
        os.makedirs(MAIL_JPEG_CACHE, exist_ok=True)
        # The .tmp + rename keeps a concurrent first request from
        # serving a half-written JPEG.
        with open(path + ".tmp", "wb") as f:
            f.write(jpeg)
        os.replace(path + ".tmp", path)
        return jpeg
    except Exception:
        logging.exception("JPEG encode failed (%s)", path)
        return None


async def _mail_part_response(data: bytes, filename: str, ctype: str,
                              raw: bool) -> Response:
    """The /mail/<key>/attach/<idx> and /mail/<key>/cid/<idx> routes'
    response for one part's bytes. A part's bytes are sniffed (the
    declared Content-Type is not to be trusted): bytes a browser shows
    (a JPEG, a PNG, ...) go inline as their real format, a TIFF
    container - a .dng camera raw, a .tif scan - is decoded to a JPEG
    and goes inline the same way, and anything the browser cannot show
    goes as a download, so the browser offers the download instead of a
    blank inline page. ?raw=1 always serves the part's original bytes
    as a download, whatever they are."""
    if raw:
        disposition, disp_ctype = "attachment", ctype
    elif ctype.startswith("image/"):
        kind = _sniff_image_kind(data)
        if disp_ctype := IMAGE_KIND_INLINE.get(kind):
            disposition = "inline"
        elif kind == "tiff":
            disp_ctype, disposition = ctype, "attachment"
            if jpeg := await asyncio.to_thread(
                    _image_part_to_jpeg, data, "image/tiff"):
                data, disp_ctype, disposition = jpeg, "image/jpeg", "inline"
        else:
            disposition = "attachment"
    else:
        disposition = "inline" if ctype in INLINE_DISPLAYABLE else "attachment"
        disp_ctype = ctype

    resp = Response(data, content_type=disp_ctype)
    resp.headers["Content-Disposition"] = dump_options_header(
        disposition,
        {"filename": filename, "filename*": f"UTF-8''{quote(filename, safe='')}"})
    return resp
