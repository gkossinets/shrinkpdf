"""Tests for shrinkpdf: pure helpers plus end-to-end runs on synthetic PDFs."""

import io
import shutil
import zlib
from pathlib import Path

import pikepdf
import pytest
from PIL import Image, ImageChops, ImageDraw, ImageFont

import shrinkpdf

TOOLS = ["pdfimages", "pdfinfo", "pdftoppm", "jbig2", "jbig2topdf.py", "qpdf", "magick"]
needs_tools = pytest.mark.skipif(
    any(shutil.which(t) is None for t in TOOLS), reason="external tools not installed"
)

LISTING = """\
page   num  type   width height color comp bpc  enc interp  object ID x-ppi y-ppi size ratio
--------------------------------------------------------------------------------------------
   1     0 image    2004  3016  rgb     3   8  jpx    no       750  0   360   360 57.1K 0.3%
   1     1 image    2004  3016  rgb     3   8  jpx    no       752  0   360   360 3607B 0.0%
   1     2 smask    2004  3016  gray    1   1  jbig2  no       752  0   360   360 11.7K 1.6%
   2     3 image     632  1014  rgb     3   8  jpx    no       945  0   120   120  742B 0.0%
   2     4 image    1896  3044  rgb     3   8  jpx    no       947  0   360   360 7724B 0.0%
   2     5 smask    1896  3044  gray    1   1  jbig2  no       947  0   360   360 14.1K 2.0%
   3     6 image    2000  3000  gray    1   1  ccitt  no       950  0   300   300 1.2M 2.0%
"""


# ------------------------------------------------------------------ pure helpers


@pytest.mark.parametrize("text,expected", [
    ("3607B", 3607), ("57.1K", int(57.1 * 1024)), ("1.2M", int(1.2 * 1024**2)),
])
def test_parse_size(text: str, expected: int) -> None:
    assert shrinkpdf.parse_size(text) == expected


def test_parse_size_rejects_garbage() -> None:
    with pytest.raises(ValueError):
        shrinkpdf.parse_size("12X")


def test_parse_image_list_groups_by_page() -> None:
    inv = shrinkpdf.parse_image_list(LISTING)
    assert sorted(inv) == [1, 2, 3]
    assert len(inv[1].images) == 2 and len(inv[1].smasks) == 1
    assert inv[1].smasks[0] == {"type": "smask", "width": 2004, "height": 3016, "bpc": 1,
                                "enc": "jbig2", "xppi": 360, "size": int(11.7 * 1024),
                                "index": 2}
    assert [img["index"] for img in inv[1].images] == [0, 1]
    assert inv[2].images[0]["index"] == 0
    assert inv[3].images[0]["enc"] == "ccitt" and not inv[3].smasks


def test_plan_pages_keeps_colour_and_requested_pages() -> None:
    inv = shrinkpdf.parse_image_list(LISTING)
    # Page 1 has a 57 KB colour layer (> 40 KB), page 3 has no mask.
    convert, original = shrinkpdf.plan_pages(3, inv, 40 * 1024, keep=set())
    assert (convert, original) == ([2], [1, 3])
    convert, original = shrinkpdf.plan_pages(3, inv, 100 * 1024, keep={2})
    assert (convert, original) == ([1], [2, 3])


def test_plan_pages_converts_oversized_page_that_looks_plain() -> None:
    """A big colour layer alone shouldn't keep a page if it is just paper."""
    inv = shrinkpdf.parse_image_list(LISTING)
    calls = []

    def looks_plain(page: int, oversized: list[dict]) -> bool:
        calls.append((page, [img["index"] for img in oversized]))
        return True

    convert, original = shrinkpdf.plan_pages(3, inv, 40 * 1024, set(), looks_plain)
    assert (convert, original) == ([1, 2], [3])
    # Only the page over the size limit is checked, and only its oversized image.
    assert calls == [(1, [0])]
    convert, _ = shrinkpdf.plan_pages(3, inv, 40 * 1024, set(), lambda p, imgs: False)
    assert convert == [2]
    # --keep still wins over the visual check.
    convert, _ = shrinkpdf.plan_pages(3, inv, 40 * 1024, {1}, looks_plain)
    assert convert == [2]


def noisy(colour: tuple[int, int, int], size: tuple[int, int] = (600, 900),
          spread: int = 12, seed: int = 0) -> Image.Image:
    """A flat colour with per-pixel noise, like scanned paper grain."""
    import random
    rng = random.Random(seed)
    img = Image.new("RGB", size)
    img.putdata([tuple(max(0, min(255, c + rng.randint(-spread, spread))) for c in colour)
                 for _ in range(size[0] * size[1])])
    return img


def test_is_plain_paper_accepts_cream_paper_with_grain() -> None:
    assert shrinkpdf.is_plain_paper(noisy((232, 228, 210)))


def test_is_plain_paper_rejects_page_with_photo() -> None:
    img = noisy((232, 228, 210))
    # A greyscale photo-like gradient over about 10% of the page.
    photo = Image.linear_gradient("L").resize((180, 270)).convert("RGB")
    img.paste(photo, (200, 300))
    assert not shrinkpdf.is_plain_paper(img)


def test_is_plain_paper_rejects_solid_dark_cover() -> None:
    assert not shrinkpdf.is_plain_paper(noisy((20, 60, 110)))


def test_qpdf_page_spec_interleaves_in_order() -> None:
    spec = shrinkpdf.qpdf_page_spec(4, [2, 3], "src.pdf", "body.pdf")
    assert spec == ["src.pdf", "1", "body.pdf", "1", "body.pdf", "2", "src.pdf", "4"]


def test_detect_mode() -> None:
    inv = shrinkpdf.parse_image_list(LISTING)
    # Page 1's 57 KB colour layer doesn't matter here: detection looks at page structure.
    assert shrinkpdf.detect_mode(3, inv) == "mrc"       # 2 of 3 MRC pages
    # MRC minority, 1.2 MB of CCITT: bitonal only if that clears the minimum.
    assert shrinkpdf.detect_mode(5, inv, min_bitonal_bytes=1024**2) == "bitonal"
    assert shrinkpdf.detect_mode(5, inv, min_bitonal_bytes=2 * 1024**2) is None
    only_mrc = {p: inv[p] for p in (1, 2)}
    assert shrinkpdf.detect_mode(5, only_mrc, min_bitonal_bytes=0) is None


def test_detect_mode_default_minimum_is_2_mb() -> None:
    """Born-digital books with a few small 1-bit images (logos, rules) aren't scans."""
    inv = shrinkpdf.parse_image_list(LISTING)
    assert shrinkpdf.detect_mode(5, inv) is None


# ---------------------------------------------------------------- PDF fixtures


def text_bitmap(seed: int, size: tuple[int, int] = (850, 1100)) -> Image.Image:
    """A mode-"1" page of black text on white."""
    img = Image.new("1", size, 1)
    draw = ImageDraw.Draw(img)
    font = ImageFont.load_default(size=22)
    for i in range(30):
        draw.text((60, 60 + 32 * i), f"Line {i + seed}: the quick brown fox jumps over 1968",
                  fill=0, font=font)
    return img


def one_bit_stream(pdf: pikepdf.Pdf, img: Image.Image, stencil: bool) -> pikepdf.Stream:
    """Flate-compressed 1-bit image. PIL packs white as 1, matching DeviceGray (0 = black)
    and stencil masks (0 = painted)."""
    s = pikepdf.Stream(pdf, zlib.compress(img.tobytes()))
    s.Type, s.Subtype = pikepdf.Name.XObject, pikepdf.Name.Image
    s.Width, s.Height, s.BitsPerComponent = img.width, img.height, 1
    s.Filter = pikepdf.Name.FlateDecode
    if stencil:
        s.ImageMask = True
    else:
        s.ColorSpace = pikepdf.Name.DeviceGray
    return s


def jpx_stream(pdf: pikepdf.Pdf, img: Image.Image) -> pikepdf.Stream:
    """JPEG 2000 RGB image stream."""
    buf = io.BytesIO()
    img.save(buf, "JPEG2000")
    s = pikepdf.Stream(pdf, buf.getvalue())
    s.Type, s.Subtype = pikepdf.Name.XObject, pikepdf.Name.Image
    s.Width, s.Height, s.BitsPerComponent = img.width, img.height, 8
    s.ColorSpace, s.Filter = pikepdf.Name.DeviceRGB, pikepdf.Name.JPXDecode
    return s


def add_page(pdf: pikepdf.Pdf, xobjects: dict[str, pikepdf.Stream], ops: bytes) -> None:
    """Append a 612x792 pt page drawing the given XObjects."""
    page = pikepdf.Dictionary(
        Type=pikepdf.Name.Page, MediaBox=[0, 0, 612, 792],
        Resources=pikepdf.Dictionary(XObject=pikepdf.Dictionary(
            {f"/{k}": pdf.make_indirect(v) for k, v in xobjects.items()})),
        Contents=pdf.make_indirect(pikepdf.Stream(pdf, ops)),
    )
    pdf.pages.append(pikepdf.Page(page))


def make_bitonal_pdf(path: Path) -> None:
    """Three pages: two DeviceGray 1-bit images and one stencil mask."""
    pdf = pikepdf.new()
    for i in range(3):
        stencil = i == 2
        img = one_bit_stream(pdf, text_bitmap(i), stencil)
        ops = b"q 0 g 612 0 0 792 0 0 cm /Im0 Do Q" if stencil else b"q 612 0 0 792 0 0 cm /Im0 Do Q"
        add_page(pdf, {"Im0": img}, ops)
    pdf.save(path)


def make_mrc_pdf(path: Path, grain: bool = False, plate_page: int | None = None) -> None:
    """Three IA-style pages: low-res background, foreground with an inverted 1-bit SMask.

    With `grain`, backgrounds carry scan noise, which makes them large like IA's
    full-resolution front-matter backgrounds. `plate_page` (0-based) gets a dark blue
    cover instead of paper.
    """
    pdf = pikepdf.new()
    for i in range(3):
        text = text_bitmap(i)
        bg_size = (text.width // 3, text.height // 3)
        if i == plate_page:
            bg_img = noisy((20, 60, 110), bg_size, seed=i)
        elif grain:
            bg_img = noisy((245, 240, 230), bg_size, seed=i)
        else:
            bg_img = Image.new("RGB", bg_size, (245, 240, 230))
        bg = jpx_stream(pdf, bg_img)
        fg = jpx_stream(pdf, Image.new("RGB", text.size, (20, 20, 20)))
        # Soft mask: 1 = opaque, so text pixels are 1 and paper is 0 (mostly black), like IA.
        fg.SMask = pdf.make_indirect(one_bit_stream(pdf, ImageChops.invert(text.convert("L")).convert("1"),
                                                    stencil=False))
        add_page(pdf, {"Bg": bg, "Fg": fg},
                 b"q 612 0 0 792 0 0 cm /Bg Do Q q 612 0 0 792 0 0 cm /Fg Do Q")
    pdf.save(path)


def filters_in(path: Path) -> set[str]:
    """All image filters used in a PDF."""
    with pikepdf.open(path) as pdf:
        return {str(o.get("/Filter")) for o in pdf.objects
                if isinstance(o, pikepdf.Stream) and o.get("/Subtype") == pikepdf.Name.Image}


# ------------------------------------------------------------------- end to end


@needs_tools
def test_bitonal_reencodes_as_jbig2(tmp_path: Path) -> None:
    src, out = tmp_path / "in.pdf", tmp_path / "out.pdf"
    make_bitonal_pdf(src)
    assert shrinkpdf.main([str(src), "-o", str(out), "-j", "2", "-m", "bitonal"]) == 0
    assert shrinkpdf.page_count(out) == 3
    assert filters_in(out) == {"/JBIG2Decode"}


@needs_tools
def test_bitonal_refuses_output_when_render_differs(tmp_path: Path, monkeypatch) -> None:
    """The before/after check must catch an image whose polarity got flipped."""
    src, out = tmp_path / "in.pdf", tmp_path / "out.pdf"
    make_bitonal_pdf(src)
    real = shrinkpdf.decode_1bit
    monkeypatch.setattr(shrinkpdf, "decode_1bit",
                        lambda obj, scratch: ImageChops.invert(real(obj, scratch).convert("L")).convert("1"))
    assert shrinkpdf.main([str(src), "-o", str(out), "-j", "2", "-m", "bitonal"]) == 1
    assert not out.exists()


@needs_tools
def test_mrc_rebuilds_pages_from_mask(tmp_path: Path) -> None:
    src, out = tmp_path / "in.pdf", tmp_path / "out.pdf"
    make_mrc_pdf(src)
    assert shrinkpdf.main([str(src), "-o", str(out), "--no-ocr", "-j", "2"]) == 0
    assert shrinkpdf.page_count(out) == 3
    assert filters_in(out) == {"/JBIG2Decode"}
    # Text must come out dark on light: an un-normalised mask would render mostly black.
    shrinkpdf.run(["pdftoppm", "-r", "30", "-gray", "-f", "1", "-l", "1", str(out), str(tmp_path / "r")])
    with Image.open(next(tmp_path.glob("r*.pgm"))) as page:
        assert sum(page.getdata()) / (page.width * page.height) > 200


@needs_tools
def test_mrc_converts_paper_pages_over_size_limit_but_keeps_plate(tmp_path: Path) -> None:
    """Grainy paper backgrounds exceed the size limit; only the cover should survive."""
    src, out = tmp_path / "in.pdf", tmp_path / "out.pdf"
    make_mrc_pdf(src, grain=True, plate_page=1)
    inv = shrinkpdf.parse_image_list(shrinkpdf.run(["pdfimages", "-list", str(src)]).stdout)
    assert all(inv[p].images[0]["size"] > 40 * 1024 for p in (1, 2, 3)), "fixture too small"
    assert shrinkpdf.main([str(src), "-o", str(out), "--no-ocr", "-j", "2", "-m", "mrc"]) == 0
    with pikepdf.open(out) as pdf:
        page_filters = [
            {str(x.get("/Filter")) for x in page.images.values()} for page in pdf.pages
        ]
    assert page_filters[0] == {"/JBIG2Decode"}
    assert "/JPXDecode" in page_filters[1]
    assert page_filters[2] == {"/JBIG2Decode"}


@needs_tools
def test_auto_mode_detects_mrc_when_most_backgrounds_are_large(tmp_path: Path) -> None:
    """Large paper backgrounds on most pages must not hide an IA scan from auto mode."""
    src, out = tmp_path / "in.pdf", tmp_path / "out.pdf"
    make_mrc_pdf(src, grain=True)
    assert shrinkpdf.main([str(src), "-o", str(out), "--no-ocr", "-j", "2"]) == 0
    assert filters_in(out) == {"/JBIG2Decode"}


def make_blank_pdf(path: Path) -> None:
    """A one-page PDF with no images."""
    pdf = pikepdf.new()
    pdf.add_blank_page()
    pdf.save(path)


@pytest.mark.parametrize("mode", ["auto", "bitonal"])
def test_unsupported_pdf_suggests_pdfsizeopt(tmp_path: Path, capsys, mode: str) -> None:
    src = tmp_path / "in.pdf"
    make_blank_pdf(src)
    assert shrinkpdf.main([str(src), "-o", str(tmp_path / "out.pdf"), "-m", mode]) == 1
    assert "pdfsizeopt" in capsys.readouterr().err


@needs_tools
def test_forced_mrc_without_mrc_pages_suggests_pdfsizeopt(tmp_path: Path, capsys) -> None:
    src = tmp_path / "in.pdf"
    make_bitonal_pdf(src)
    assert shrinkpdf.main([str(src), "-o", str(tmp_path / "out.pdf"), "-m", "mrc"]) == 1
    assert "pdfsizeopt" in capsys.readouterr().err
    assert not (tmp_path / "out.pdf").exists()


def test_auto_mode_skips_pdf_with_few_bitonal_images(tmp_path: Path, capsys) -> None:
    """A few KB of 1-bit images isn't worth a full re-encode and render check."""
    src, out = tmp_path / "in.pdf", tmp_path / "out.pdf"
    make_bitonal_pdf(src)
    assert shrinkpdf.main([str(src), "-o", str(out)]) == 1
    assert "-m bitonal" in capsys.readouterr().err
    assert not out.exists()


def test_refuses_to_overwrite_input(tmp_path: Path) -> None:
    src = tmp_path / "in.pdf"
    make_bitonal_pdf(src)
    assert shrinkpdf.main([str(src), "-o", str(src)]) == 2
