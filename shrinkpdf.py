#!/usr/bin/env python3
"""Shrink scanned-book PDFs by re-encoding their 1-bit images as JBIG2 symbol mode.

Two modes, picked automatically (override with --mode):

mrc      Internet Archive scans use mixed raster content: each page has a JPEG2000
         colour background, a JPEG2000 foreground, and a 1-bit JBIG2 soft mask
         holding the text. IA encodes the mask in generic JBIG2 mode with inverted
         polarity, which defeats symbol matching. This mode keeps only the mask on
         plain text pages, normalises polarity, re-encodes everything in symbol mode,
         keeps colour pages (covers, plates) untouched, and re-OCRs with ocrmypdf.
         Lossy: paper tone and ink colour are dropped on converted pages.

bitonal  Black-and-white scans stored as CCITT G4, Flate or uncompressed 1-bit
         images. Each such image is replaced in place by JBIG2 symbol-mode data with
         a shared glyph dictionary. Page structure, text layer, bookmarks and any
         greyscale/colour images are untouched. Every page is then rendered before
         and after and compared; the output is not written if any page differs.

Requires: pdfimages, pdfinfo, pdftoppm (poppler), magick (ImageMagick),
jbig2 + jbig2topdf.py (jbig2enc), qpdf, ocrmypdf (mrc mode), pikepdf + Pillow
(bitonal mode).
"""

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from PIL import Image

__version__ = "0.1.0"

COMMON_TOOLS = ["pdfimages", "pdfinfo", "jbig2", "qpdf"]
MRC_TOOLS = ["magick", "jbig2topdf.py"]
BITONAL_TOOLS = ["pdftoppm"]

PDFSIZEOPT_HINT = (
    "this PDF is outside what shrinkpdf handles (scanned 1-bit pages); for general "
    "PDF optimization (fonts, duplicate objects, lossless image recompression) try "
    "pdfsizeopt: https://github.com/pts/pdfsizeopt"
)

# Filters that already hold lossy or JBIG2 data; re-encoding them is out of scope.
SKIP_FILTERS = {"/JBIG2Decode", "/DCTDecode", "/JPXDecode"}

# Auto mode needs at least this much 1-bit non-JBIG2 image data to pick bitonal.
# Below it the PDF is usually born-digital with a few logos or rules: a full
# re-encode and render check would save almost nothing. -m bitonal overrides it.
MIN_BITONAL_BYTES = 2 * 1024**2

# Plain-paper test for mrc colour layers that exceed --color-threshold. IA stores
# some pages (often front matter) with a full-resolution background, which is large
# even when it holds only paper grain. Calibrated on an IA scan: paper backgrounds had
# 0.0% of thumbnail pixels off the median colour by more than 32 levels; covers had
# 14-45%, with dark median colours.
PAPER_THUMBNAIL = 200        # px, longest side; downscaling averages out grain
PAPER_DEVIATION = 32         # levels a pixel may differ from the paper colour
PAPER_MAX_FRACTION = 0.005   # share of pixels allowed to differ
PAPER_MIN_LEVEL = 160        # darkest channel of the paper colour; darker is not paper


@dataclass
class PageImages:
    """Image inventory for one page, from `pdfimages -list`."""

    smasks: list[dict] = field(default_factory=list)
    images: list[dict] = field(default_factory=list)


def log(msg: str) -> None:
    """Print a progress message to stderr."""
    print(f"shrinkpdf: {msg}", file=sys.stderr, flush=True)


def suggest_pdfsizeopt() -> None:
    """Point the user to a general-purpose optimizer for PDFs we don't handle."""
    log(f"info: {PDFSIZEOPT_HINT}")


def run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
    """Run a command, raising with its stderr on failure."""
    result = subprocess.run(cmd, capture_output=True, text=True, **kwargs)
    if result.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd)} failed:\n{result.stderr.strip()}")
    return result


def parse_size(text: str) -> int:
    """Convert a pdfimages size string ('3607B', '57.1K', '1.2M') to bytes."""
    m = re.fullmatch(r"([\d.]+)([BKMG])", text)
    if not m:
        raise ValueError(f"unrecognised size: {text!r}")
    mult = {"B": 1, "K": 1024, "M": 1024**2, "G": 1024**3}[m.group(2)]
    return int(float(m.group(1)) * mult)


def parse_image_list(listing: str) -> dict[int, PageImages]:
    """Parse `pdfimages -list` output into a per-page inventory."""
    pages: dict[int, PageImages] = {}
    for line in listing.splitlines()[2:]:
        cols = line.split()
        if len(cols) < 16:
            continue
        page = pages.setdefault(int(cols[0]), PageImages())
        entry = {
            "type": cols[2],
            "width": int(cols[3]),
            "height": int(cols[4]),
            "bpc": int(cols[7]),
            "enc": cols[8],
            "xppi": int(cols[12]),
            "size": parse_size(cols[14]),
            # Position on the page, which is the file number `pdfimages -f p -l p` assigns.
            "index": len(page.smasks) + len(page.images),
        }
        (page.smasks if entry["type"] == "smask" else page.images).append(entry)
    return pages


def page_count(pdf: Path) -> int:
    """Return the number of pages in a PDF."""
    out = run(["pdfinfo", str(pdf)]).stdout
    return int(re.search(r"^Pages:\s+(\d+)", out, re.M).group(1))


def human(n: int) -> str:
    """Format a byte count as MB."""
    return f"{n / 1024**2:.1f} MB"


# ---------------------------------------------------------------- mode detection


def is_mrc_layout(info: PageImages) -> bool:
    """True if a page has the IA MRC structure: exactly one 1-bit soft mask."""
    return len(info.smasks) == 1 and info.smasks[0]["bpc"] == 1


def plan_pages(
    n_pages: int,
    inventory: dict[int, PageImages],
    color_threshold: int,
    keep: set[int],
    looks_plain: Callable[[int, list[dict]], bool] | None = None,
) -> tuple[list[int], list[int]]:
    """Split pages into (convert, keep_original) for mrc mode.

    A page is converted only if it has exactly one 1-bit mask and none of its
    other images exceed `color_threshold` bytes (which would indicate a photo,
    colour figure, or cover worth preserving), unless `looks_plain` clears the
    oversized images as blank paper.

    Args:
        n_pages: Number of pages in the document.
        inventory: Per-page images from `parse_image_list`.
        color_threshold: Largest colour layer, in bytes, accepted without a closer look.
        keep: Pages to leave untouched regardless.
        looks_plain: Optional second opinion for pages that fail only the size test,
            called with the page number and its oversized images. If it returns True
            the page is converted after all.
    """
    convert, original = [], []
    for p in range(1, n_pages + 1):
        info = inventory.get(p, PageImages())
        oversized = [img for img in info.images if img["size"] > color_threshold]
        is_mrc_text = is_mrc_layout(info) and p not in keep and (
            not oversized or (looks_plain is not None and looks_plain(p, oversized))
        )
        (convert if is_mrc_text else original).append(p)
    return convert, original


def is_plain_paper(img: "Image.Image") -> bool:
    """True if an image is a light, near-uniform colour, i.e. blank paper.

    Args:
        img: A background layer, any mode and size.

    Returns:
        False for anything with visible content (photos, covers, dark or saturated fills).
    """
    thumb = img.convert("RGB")
    thumb.thumbnail((PAPER_THUMBNAIL, PAPER_THUMBNAIL))
    pixels = list(thumb.getdata())
    paper = [sorted(channel)[len(channel) // 2] for channel in zip(*pixels)]
    if min(paper) < PAPER_MIN_LEVEL:
        return False
    off = sum(
        1 for px in pixels
        if max(abs(c - ref) for c, ref in zip(px, paper)) > PAPER_DEVIATION
    )
    return off / len(pixels) <= PAPER_MAX_FRACTION


def images_look_plain(pdf: Path, page: int, images: list[dict], workdir: Path) -> bool:
    """Extract a page's images and check that each of `images` is plain paper."""
    from PIL import Image

    prefix = workdir / f"bg{page:05d}"
    # Raw JPEG/JPEG 2000 streams: poppler's own JPX decode to PNG takes ~20 s per IA
    # page, Pillow's takes ~0.5 s. Other encodings come out as PPM/PBM.
    run(["pdfimages", "-f", str(page), "-l", str(page), "-j", "-jp2", str(pdf), str(prefix)])
    try:
        for img in images:
            [path] = workdir.glob(f"{prefix.name}-{img['index']:03d}.*")
            with Image.open(path) as im:
                if not is_plain_paper(im):
                    return False
        return True
    finally:
        for f in workdir.glob(f"bg{page:05d}-*"):
            f.unlink()


def bitonal_bytes(inventory: dict[int, PageImages]) -> int:
    """Total bytes of 1-bit, non-JBIG2 images (bitonal-mode candidates)."""
    return sum(
        img["size"]
        for page in inventory.values()
        for img in page.images
        if img["bpc"] == 1 and img["enc"] != "jbig2"
    )


def detect_mode(n_pages: int, inventory: dict[int, PageImages],
                min_bitonal_bytes: int = MIN_BITONAL_BYTES) -> str | None:
    """Pick 'mrc' if most pages are IA-style MRC, else 'bitonal' if there are enough 1-bit images.

    MRC is recognised by page structure alone. Colour-layer size decides which pages
    get converted, not what kind of book this is: IA books can have large backgrounds
    on many pages that are still plain paper.

    Args:
        n_pages: Number of pages in the document.
        inventory: Per-page images from `parse_image_list`.
        min_bitonal_bytes: Least 1-bit non-JBIG2 image data that makes bitonal worthwhile.
    """
    mrc_pages = sum(is_mrc_layout(inventory.get(p, PageImages())) for p in range(1, n_pages + 1))
    if mrc_pages >= n_pages / 2:
        return "mrc"
    # max(..., 1): even with no minimum, a PDF needs some 1-bit images to qualify.
    if bitonal_bytes(inventory) >= max(min_bitonal_bytes, 1):
        return "bitonal"
    return None


# ---------------------------------------------------------------------- mrc mode


def extract_mask(pdf: Path, page: int, xppi: int, workdir: Path) -> Path:
    """Extract a page's mask as a black-text-on-white PNG at its native dpi."""
    prefix = workdir / f"raw{page:05d}"
    run(["pdfimages", "-f", str(page), "-l", str(page), str(pdf), str(prefix)])
    raw = list(workdir.glob(f"raw{page:05d}-*.pbm"))
    if len(raw) != 1:
        raise RuntimeError(f"page {page}: expected one 1-bit mask, found {len(raw)}")
    # Text pages are mostly white; a mostly-black mask is stored inverted.
    mean = float(run(["magick", str(raw[0]), "-format", "%[fx:mean]", "info:"]).stdout)
    out = workdir / f"page{page:05d}.png"
    cmd = ["magick", str(raw[0])]
    if mean < 0.5:
        cmd.append("-negate")
    cmd += ["-units", "PixelsPerInch", "-density", str(xppi), str(out)]
    run(cmd)
    for f in workdir.glob(f"raw{page:05d}-*"):
        f.unlink()
    return out


def qpdf_page_spec(n_pages: int, convert: list[int], src: str, body: str) -> list[str]:
    """Build qpdf --pages arguments interleaving original and re-encoded pages in order."""
    body_index = {p: i + 1 for i, p in enumerate(convert)}
    spec: list[str] = []
    for p in range(1, n_pages + 1):
        spec += [body, str(body_index[p])] if p in body_index else [src, str(p)]
    return spec


def shrink_mrc(src: Path, out: Path, args: argparse.Namespace, n_pages: int,
               inventory: dict[int, PageImages], work: Path) -> bool:
    """Rebuild text pages from their masks, keep colour pages, re-OCR.

    Returns True if the output was written.
    """
    keep = {int(x) for x in args.keep.split(",") if x.strip()}
    rescued: list[int] = []

    def looks_plain(page: int, images: list[dict]) -> bool:
        plain = images_look_plain(src, page, images, work)
        if plain:
            rescued.append(page)
        return plain

    convert, original = plan_pages(n_pages, inventory, args.color_threshold * 1024, keep,
                                   looks_plain)
    if not convert:
        log("no Internet Archive MRC text pages found")
        suggest_pdfsizeopt()
        return False
    log(f"{n_pages} pages: re-encoding {len(convert)}, keeping {len(original)} untouched"
        + (f" ({', '.join(map(str, original))})" if len(original) <= 20 else ""))
    if rescued:
        log(f"{len(rescued)} pages have a colour layer over {args.color_threshold} KB but "
            f"look like plain paper; re-encoding them"
            + (f" ({', '.join(map(str, rescued))})" if len(rescued) <= 20 else ""))

    log("extracting masks")
    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        pngs = list(pool.map(
            lambda p: extract_mask(src, p, inventory[p].smasks[0]["xppi"], work), convert
        ))

    log("encoding JBIG2 (symbol mode)")
    # jbig2 writes into the cwd; run it inside the work dir.
    run(["jbig2", "-s", "-p", "-t", str(args.threshold), "-b", "book", *map(str, pngs)], cwd=work)
    body = work / "body.pdf"
    with open(body, "wb") as fh:
        subprocess.run(["jbig2topdf.py", "book"], cwd=work, stdout=fh, check=True)

    # Using the source as the primary input preserves its document metadata.
    merged = work / "merged.pdf"
    run(["qpdf", str(src), "--pages", *qpdf_page_spec(n_pages, convert, str(src), str(body)),
         "--", str(merged)])

    final_in = merged
    if not args.no_ocr:
        log("adding OCR text layer")
        ocred = work / "ocr.pdf"
        # --optimize 0 and plain pdf output so the JBIG2 images are not re-encoded.
        run(["ocrmypdf", "--skip-text", "--optimize", "0", "--output-type", "pdf",
             "-l", args.lang, "-j", str(args.jobs), str(merged), str(ocred)])
        final_in = ocred

    run(["qpdf", "--object-streams=generate", "--recompress-flate",
         "--compression-level=9", str(final_in), str(out)])
    return True


# ------------------------------------------------------------------ bitonal mode


def filters_of(obj) -> list[str]:
    """Return an image stream's filter names as a list."""
    import pikepdf

    f = obj.get("/Filter")
    if f is None:
        return []
    return [str(x) for x in f] if isinstance(f, pikepdf.Array) else [str(f)]


def is_bitonal_candidate(obj) -> bool:
    """True for 1-bit DeviceGray images and stencil masks not already JBIG2/JPEG."""
    import pikepdf

    if not isinstance(obj, pikepdf.Stream) or obj.get("/Subtype") != pikepdf.Name.Image:
        return False
    if set(filters_of(obj)) & SKIP_FILTERS:
        return False
    if obj.get("/ImageMask", False):
        return True
    return (obj.get("/BitsPerComponent") == 1
            and str(obj.get("/ColorSpace", "")) in ("/DeviceGray", "/CalGray"))


def has_custom_decode(obj) -> bool:
    """True if the image has a non-default /Decode array (we skip those to stay exact)."""
    d = obj.get("/Decode")
    return d is not None and [float(x) for x in d] != [0.0, 1.0]


def decode_1bit(obj, scratch):
    """Decode a 1-bit image or stencil mask to a PIL mode-"1" image of its raw samples.

    pikepdf cannot decode stencil masks (no colour space), so those are copied into
    `scratch` (a throwaway pikepdf.Pdf) as an equivalent DeviceGray image. Sample
    values are identical: stencil 0 = painted, DeviceGray 0 = black.
    """
    import pikepdf
    from pikepdf import PdfImage

    if obj.get("/ImageMask", False):
        tmp = pikepdf.Stream(scratch, obj.read_raw_bytes())
        for key in ("/Filter", "/DecodeParms", "/Width", "/Height"):
            if key in obj:
                # Re-parse from PDF syntax: a fresh direct object, not tied to the source file.
                val = obj[key]
                if isinstance(val, pikepdf.Object):
                    val = pikepdf.Object.parse(val.unparse(resolved=True))
                tmp[key] = val
        tmp["/Type"] = pikepdf.Name.XObject
        tmp["/Subtype"] = pikepdf.Name.Image
        tmp["/ColorSpace"] = pikepdf.Name.DeviceGray
        tmp["/BitsPerComponent"] = 1
        obj = tmp
    img = PdfImage(obj).as_pil_image()
    return img if img.mode == "1" else img.convert("1")


def render_pages(pdf: Path, outdir: Path, n_pages: int, jobs: int, dpi: int) -> None:
    """Render all pages to greyscale PGMs, splitting page ranges across processes."""
    outdir.mkdir()
    step = max(1, -(-n_pages // jobs))
    ranges = [(a, min(a + step - 1, n_pages)) for a in range(1, n_pages + 1, step)]
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        list(pool.map(lambda r: run(["pdftoppm", "-r", str(dpi), "-gray", "-f", str(r[0]),
                                     "-l", str(r[1]), str(pdf), str(outdir / "p")]), ranges))


def compare_renders(a: Path, b: Path) -> list[tuple[str, float]]:
    """Mean absolute pixel difference (0..1) per page between two render dirs."""
    from PIL import Image, ImageChops, ImageStat

    results = []
    for fa in sorted(a.glob("*.pgm")):
        fb = b / fa.name
        with Image.open(fa) as ia, Image.open(fb) as ib:
            if ia.size != ib.size:
                results.append((fa.stem, 1.0))
                continue
            diff = ImageStat.Stat(ImageChops.difference(ia, ib)).mean[0] / 255
            results.append((fa.stem, diff))
    return results


def shrink_bitonal(src: Path, out: Path, args: argparse.Namespace, n_pages: int,
                   work: Path) -> bool:
    """Re-encode 1-bit images in place as JBIG2 symbol mode; verify by rendering.

    Returns True if the output was verified and written.
    """
    import pikepdf

    pdf = pikepdf.open(src)
    candidates, skipped = [], 0
    for obj in pdf.objects:
        if is_bitonal_candidate(obj):
            if has_custom_decode(obj):
                skipped += 1
            else:
                candidates.append(obj)
    if skipped:
        log(f"skipping {skipped} images with a custom /Decode array")
    if not candidates:
        log("no 1-bit images to re-encode")
        suggest_pdfsizeopt()
        return False
    log(f"{n_pages} pages: re-encoding {len(candidates)} 1-bit images")

    # Decode each image to PBM. PIL mode "1" keeps the sample values (0 = black for
    # DeviceGray, 0 = painted for stencil masks); JBIG2Decode maps JBIG2 black back to
    # sample 0, so the round trip preserves what is drawn.
    log("decoding images")
    pbms = []
    scratch = pikepdf.new()
    for i, obj in enumerate(candidates):
        path = work / f"img{i:05d}.pbm"
        decode_1bit(obj, scratch).save(path)
        pbms.append(path)

    log(f"encoding JBIG2 (symbol mode, batches of {args.batch})")
    batches = [range(s, min(s + args.batch, len(pbms))) for s in range(0, len(pbms), args.batch)]

    def encode(b: int) -> None:
        run(["jbig2", "-s", "-p", "-t", str(args.threshold), "-b", f"b{b:03d}",
             *[str(pbms[i]) for i in batches[b]]], cwd=work)

    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        list(pool.map(encode, range(len(batches))))

    for b, idx in enumerate(batches):
        globals_stream = pikepdf.Stream(pdf, (work / f"b{b:03d}.sym").read_bytes())
        globals_ref = pdf.make_indirect(globals_stream)
        for k, i in enumerate(idx):
            obj = candidates[i]
            data = (work / f"b{b:03d}.{k:04d}").read_bytes()
            obj.write(data, filter=pikepdf.Name.JBIG2Decode,
                      decode_parms=pikepdf.Dictionary(JBIG2Globals=globals_ref))
            if "/Decode" in obj:
                del obj["/Decode"]

    staged = work / "staged.pdf"
    pdf.save(staged, object_stream_mode=pikepdf.ObjectStreamMode.generate,
             compress_streams=True, recompress_flate=True)
    pdf.close()

    log(f"verifying: rendering all pages at {args.verify_dpi} dpi before and after")
    render_pages(src, work / "before", n_pages, args.jobs, args.verify_dpi)
    render_pages(staged, work / "after", n_pages, args.jobs, args.verify_dpi)
    diffs = compare_renders(work / "before", work / "after")
    if len(diffs) != n_pages:
        log(f"verification failed: rendered {len(diffs)} of {n_pages} pages")
        return False
    worst = max(diffs, key=lambda d: d[1])
    bad = [(p, d) for p, d in diffs if d > args.max_diff]
    log(f"largest page difference: {100 * worst[1]:.2f}% ({worst[0]})")
    if bad:
        log(f"verification failed on {len(bad)} pages (> {100 * args.max_diff:.1f}%): "
            + ", ".join(f"{p} {100 * d:.1f}%" for p, d in bad[:10]))
        return False
    shutil.copyfile(staged, out)
    return True


# --------------------------------------------------------------------------- CLI


def parse_args(argv: list[str]) -> argparse.Namespace:
    """Parse command-line arguments."""
    ap = argparse.ArgumentParser(
        prog="shrinkpdf",
        description="Shrink scanned-book PDFs (Internet Archive MRC or black-and-white "
                    "scans) via JBIG2 symbol coding.",
    )
    ap.add_argument("input", type=Path, help="input PDF")
    ap.add_argument("-o", "--output", type=Path, help="output PDF (default: '<input> (small).pdf')")
    ap.add_argument("-m", "--mode", choices=["auto", "mrc", "bitonal"], default="auto",
                    help="auto (default), mrc (Internet Archive), bitonal (B&W scans)")
    ap.add_argument(
        "-t", "--threshold", type=float, default=0.85,
        help="jbig2 symbol-match threshold; higher is safer and larger (default: 0.85)",
    )
    ap.add_argument("-j", "--jobs", type=int, default=os.cpu_count() or 4, help="parallel jobs")
    ap.add_argument("--keep-temp", action="store_true", help="keep the working directory")
    ap.add_argument("-V", "--version", action="version", version=f"%(prog)s {__version__}")

    mrc = ap.add_argument_group("mrc mode")
    mrc.add_argument(
        "-c", "--color-threshold", type=int, default=40,
        help="look closer at pages whose colour layer exceeds this many KB, and keep them "
             "untouched unless it is plain paper (default: 40)",
    )
    mrc.add_argument("-k", "--keep", default="", help="comma-separated pages to keep untouched")
    mrc.add_argument("-l", "--lang", default="eng", help="OCR language(s) for tesseract (default: eng)")
    mrc.add_argument("--no-ocr", action="store_true", help="skip adding a text layer")

    bit = ap.add_argument_group("bitonal mode")
    bit.add_argument("--batch", type=int, default=200,
                     help="images per shared JBIG2 dictionary (default: 200)")
    bit.add_argument("--verify-dpi", type=int, default=50,
                     help="resolution for before/after comparison (default: 50)")
    bit.add_argument("--max-diff", type=float, default=0.02,
                     help="max mean pixel difference per page, 0..1 (default: 0.02)")
    return ap.parse_args(argv)


def main(argv: list[str]) -> int:
    """Entry point."""
    args = parse_args(argv)
    src: Path = args.input
    if not src.is_file():
        log(f"no such file: {src}")
        return 2
    out: Path = args.output or src.with_name(f"{src.stem} (small).pdf")
    if out.resolve() == src.resolve():
        log("output would overwrite input")
        return 2

    n_pages = page_count(src)
    inventory = parse_image_list(run(["pdfimages", "-list", str(src)]).stdout)
    mode = args.mode
    if mode == "auto":
        mode = detect_mode(n_pages, inventory)
        if mode is None:
            found = bitonal_bytes(inventory)
            if found:
                amount = (f"{found / 1024:.0f} KB" if found < 1024**2
                          else f"{found / 1024**2:.1f} MB")
                log(f"only {amount} of 1-bit scan images, too little to be "
                    f"worth re-encoding; nothing to do (use -m bitonal to force)")
            else:
                log("no Internet Archive MRC pages or 1-bit scan images found; nothing to do")
            suggest_pdfsizeopt()
            return 1
        log(f"mode: {mode}")

    tools = COMMON_TOOLS + (MRC_TOOLS + ([] if args.no_ocr else ["ocrmypdf"])
                            if mode == "mrc" else BITONAL_TOOLS)
    missing = [t for t in tools if not shutil.which(t)]
    if missing:
        log(f"missing tools: {', '.join(missing)}")
        return 2

    work = Path(tempfile.mkdtemp(prefix="shrinkpdf-"))
    try:
        if mode == "mrc":
            written = shrink_mrc(src, out, args, n_pages, inventory, work)
        else:
            written = shrink_bitonal(src, out, args, n_pages, work)
        if not written:
            return 1
    finally:
        if args.keep_temp:
            log(f"working files kept in {work}")
        else:
            shutil.rmtree(work, ignore_errors=True)

    before, after = src.stat().st_size, out.stat().st_size
    if page_count(out) != n_pages:
        log(f"page count mismatch in {out}")
        return 1
    log(f"{human(before)} -> {human(after)} ({100 * (1 - after / before):.0f}% smaller): {out}")
    return 0


def cli() -> None:
    """Console-script entry point."""
    sys.exit(main(sys.argv[1:]))


if __name__ == "__main__":
    cli()
