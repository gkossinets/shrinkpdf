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
needs_gs = pytest.mark.skipif(shutil.which("gs") is None, reason="ghostscript not installed")
needs_ocr = pytest.mark.skipif(shutil.which("ocrmypdf") is None, reason="ocrmypdf not installed")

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
    assert len(inv[1].images) == 2 and len(inv[1].masks) == 1
    assert inv[1].masks[0] == {"type": "smask", "width": 2004, "height": 3016, "bpc": 1,
                                "enc": "jbig2", "xppi": 360, "size": int(11.7 * 1024),
                                "index": 2, "object": 752}
    assert [img["index"] for img in inv[1].images] == [0, 1]
    assert inv[2].images[0]["index"] == 0
    assert inv[3].images[0]["enc"] == "ccitt" and not inv[3].masks


def test_parse_image_list_counts_inline_images_in_file_numbering() -> None:
    """pdfimages extracts inline images too, so they must shift later indexes."""
    listing = """\
page   num  type   width height color comp bpc  enc interp  object ID x-ppi y-ppi size ratio
--------------------------------------------------------------------------------------------
   1     0 image      10    10  rgb     3   8  image  no   [inline]      72    72   12B 4.0%
   1     1 image     632  1014  rgb     3   8  jpx    no       945  0   120   120  742B 0.0%
   1     2 image    1896  3044  rgb     3   8  jpx    no       947  0   360   360 7724B 0.0%
   1     3 smask    1896  3044  gray    1   1  jbig2  no       947  0   360   360 14.1K 2.0%
"""
    inv = shrinkpdf.parse_image_list(listing)
    assert [img["index"] for img in inv[1].images] == [1, 2]
    assert inv[1].masks[0]["index"] == 3
    assert [img["index"] for img in shrinkpdf.backgrounds(inv[1])] == [1]


# LuraDocument-recoded IA scans put the text in an explicit stencil /Mask, not an /SMask.
STENCIL_LISTING = """\
page   num  type   width height color comp bpc  enc interp  object ID x-ppi y-ppi size ratio
--------------------------------------------------------------------------------------------
   1     0 image     575  1034  rgb     3   8  jpx    no      2506  0   100   100 2312B 0.1%
   1     1 image    1725  3101  rgb     3   8  jpx    no      2507  0   300   300 17.3K 0.1%
   1     2 mask     1725  3101  -       1   1  jbig2  no      2507  0   300   300 7951B 1.2%
"""


def test_parse_image_list_treats_stencil_mask_as_mrc_mask() -> None:
    inv = shrinkpdf.parse_image_list(STENCIL_LISTING)
    assert [m["index"] for m in inv[1].masks] == [2]
    assert [img["object"] for img in shrinkpdf.backgrounds(inv[1])] == [2506]
    assert shrinkpdf.detect_mode(1, inv) == "mrc"


def test_plan_pages_checks_every_background_whatever_its_size() -> None:
    """Small colour layers can hold illustrations, so size alone decides nothing."""
    inv = shrinkpdf.parse_image_list(LISTING)
    calls = []

    def looks_plain(page: int, backgrounds: list[dict]) -> bool:
        calls.append((page, [img["index"] for img in backgrounds]))
        return page != 2   # page 2's 742-byte background holds an illustration

    convert, original = shrinkpdf.plan_pages(3, inv, set(), looks_plain)
    assert (convert, original) == ([1], [2, 3])
    # Only backgrounds are judged: the foreground (same object as the mask) is ink colour.
    assert calls == [(1, [0]), (2, [0])]


def test_plan_pages_skips_requested_pages_without_looking() -> None:
    inv = shrinkpdf.parse_image_list(LISTING)
    calls = []

    def looks_plain(page: int, backgrounds: list[dict]) -> bool:
        calls.append(page)
        return True

    convert, original = shrinkpdf.plan_pages(3, inv, {1}, looks_plain)
    assert (convert, original) == ([2], [1, 3])
    assert calls == [2]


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


def test_is_plain_paper_accepts_yellowed_paper_with_show_through_and_shading() -> None:
    """Old paper: darker towards the gutter, with faint text from the other side."""
    img = noisy((236, 222, 170))
    draw = ImageDraw.Draw(img)
    for x in range(60):   # gutter shadow, 10% of the width, fading out
        shade = 30 - x // 2
        draw.line([(x, 0), (x, img.height)], fill=(236 - shade, 222 - shade, 170 - shade))
    for y in range(60, 840, 14):   # ghost lines of text, slightly darker paper colour
        draw.line([(80, y), (540, y)], fill=(214, 200, 150), width=3)
    assert shrinkpdf.is_plain_paper(img)


def test_is_plain_paper_rejects_small_colour_illustration() -> None:
    """A watercolour vignette on about 2% of the page, as in illustrated IA books."""
    img = noisy((235, 228, 210))
    ImageDraw.Draw(img).ellipse([400, 120, 520, 220], fill=(90, 140, 210))
    assert not shrinkpdf.is_plain_paper(img)


def test_is_plain_paper_accepts_tan_paper() -> None:
    """Old tan paper is low in blue but still bright overall; it is not a cover."""
    assert shrinkpdf.is_plain_paper(noisy((152, 141, 115)))


def test_is_plain_paper_ignores_stain_at_page_edge() -> None:
    """Brown foxing along the top edge of a scan is not an illustration."""
    img = noisy((172, 174, 148))
    ImageDraw.Draw(img).rectangle([250, 0, 560, 25], fill=(162, 151, 105))
    assert shrinkpdf.is_plain_paper(img)


def test_is_plain_paper_sees_content_in_16_bit_background() -> None:
    """Pillow clips 16-bit greys to white on convert("RGB"); scale them first."""
    img = Image.new("I;16", (300, 450), 60000)
    ImageDraw.Draw(img).rectangle([100, 100, 200, 250], fill=8000)
    assert not shrinkpdf.is_plain_paper(img)


def test_is_plain_paper_accepts_greyish_paper() -> None:
    """Some IA backgrounds are a dull mid grey; that is still paper."""
    assert shrinkpdf.is_plain_paper(noisy((150, 145, 141)))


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


def ccitt_g4(img: Image.Image, byte_align: bool, workdir: Path, k: int = -1) -> bytes:
    """CCITT data for a mode-"1" image (G4 by default, G3 with k >= 0), encoded by
    Ghostscript, which unlike libtiff can write the /EncodedByteAlign variant some
    scanners produce."""
    raw, out = workdir / "ccitt.raw", workdir / "ccitt.g4"
    raw.write_bytes(img.tobytes())
    align = "true" if byte_align else "false"
    # BlackIs1 false: 0 bits are black, as PIL packs mode "1".
    ps = (f"({out}) (w) file << /K {k} /Columns {img.width} /Rows {img.height} "
          f"/EncodedByteAlign {align} /BlackIs1 false >> /CCITTFaxEncode filter "
          # Row by row: PostScript strings max out at 64 KB.
          f"({raw}) (r) file {img.height} {{ 2 copy {(img.width + 7) // 8} string "
          f"readstring pop writestring }} repeat closefile closefile")
    shrinkpdf.run(["gs", "-q", "-dNOSAFER", "-dNOPAUSE", "-dBATCH", "-c", ps])
    return out.read_bytes()


def ccitt_stream(pdf: pikepdf.Pdf, img: Image.Image, workdir: Path, stencil: bool,
                 byte_align: bool = False, ascii85: bool = False, k: int = -1) -> pikepdf.Stream:
    """CCITT G4 1-bit image or stencil mask, optionally in the forms pikepdf can't decode."""
    data = ccitt_g4(img, byte_align, workdir, k)
    parms = pikepdf.Dictionary(K=k, Columns=img.width, Rows=img.height)
    if byte_align:
        parms.EncodedByteAlign = True
    if ascii85:
        import base64
        s = pikepdf.Stream(pdf, base64.a85encode(data) + b"~>")
        s.Filter = pikepdf.Array([pikepdf.Name.ASCII85Decode, pikepdf.Name.CCITTFaxDecode])
        s.DecodeParms = pikepdf.Array([None, parms])
    else:
        s = pikepdf.Stream(pdf, data)
        s.Filter, s.DecodeParms = pikepdf.Name.CCITTFaxDecode, parms
    s.Type, s.Subtype = pikepdf.Name.XObject, pikepdf.Name.Image
    s.Width, s.Height, s.BitsPerComponent = img.width, img.height, 1
    if stencil:
        s.ImageMask = True
    else:
        s.ColorSpace = pikepdf.Name.DeviceGray
    return s


def make_bitonal_pdf(path: Path) -> None:
    """Three pages: two DeviceGray 1-bit images and one stencil mask."""
    pdf = pikepdf.new()
    for i in range(3):
        stencil = i == 2
        img = one_bit_stream(pdf, text_bitmap(i), stencil)
        ops = b"q 0 g 612 0 0 792 0 0 cm /Im0 Do Q" if stencil else b"q 612 0 0 792 0 0 cm /Im0 Do Q"
        add_page(pdf, {"Im0": img}, ops)
    pdf.save(path)


def make_mrc_pdf(path: Path, grain: bool = False, plate_page: int | None = None,
                 vignette_pages: tuple[int, ...] = (), stencil_mask: bool = False) -> None:
    """Three IA-style pages: low-res background, foreground with an inverted 1-bit SMask.

    With `grain`, backgrounds carry scan noise, which makes them large like IA's
    full-resolution front-matter backgrounds. `plate_page` (0-based) gets a dark blue
    cover instead of paper. `vignette_pages` get a small blue illustration in an
    otherwise plain, small background. With `stencil_mask`, the text is an explicit
    stencil /Mask, as in LuraDocument-recoded IA scans.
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
        if i in vignette_pages:
            ImageDraw.Draw(bg_img).ellipse([180, 30, 230, 75], fill=(90, 140, 210))
        bg = jpx_stream(pdf, bg_img)
        fg = jpx_stream(pdf, Image.new("RGB", text.size, (20, 20, 20)))
        if stencil_mask:
            # Stencil: 0 = painted, so text pixels are 0 and paper is 1.
            fg.Mask = pdf.make_indirect(one_bit_stream(pdf, text, stencil=True))
        else:
            # Soft mask: 1 = opaque, so text pixels are 1 and paper is 0 (mostly black), like IA.
            fg.SMask = pdf.make_indirect(one_bit_stream(
                pdf, ImageChops.invert(text.convert("L")).convert("1"), stencil=False))
        add_page(pdf, {"Bg": bg, "Fg": fg},
                 b"q 612 0 0 792 0 0 cm /Bg Do Q q 612 0 0 792 0 0 cm /Fg Do Q")
    pdf.save(path)


def make_awkward_ccitt_pdf(path: Path) -> None:
    """Two CCITT pages in forms pikepdf refuses: an ASCII85+CCITT filter chain whose
    /DecodeParms starts with null, and a byte-aligned stencil mask."""
    pdf = pikepdf.new()
    work = path.parent
    a = ccitt_stream(pdf, text_bitmap(0), work, stencil=False, ascii85=True)
    add_page(pdf, {"Im0": a}, b"q 612 0 0 792 0 0 cm /Im0 Do Q")
    b = ccitt_stream(pdf, text_bitmap(1), work, stencil=True, byte_align=True)
    add_page(pdf, {"Im0": b}, b"q 0 g 612 0 0 792 0 0 cm /Im0 Do Q")
    pdf.save(path)


def make_inverted_decode_pdf(path: Path) -> None:
    """Two pages whose 1-bit images store inverted samples with /Decode [1 0]:
    a DeviceGray image (sample 1 = black) and a stencil mask (sample 1 = painted)."""
    pdf = pikepdf.new()
    for i, stencil in enumerate((False, True)):
        inverted = ImageChops.invert(text_bitmap(i).convert("L")).convert("1")
        img = one_bit_stream(pdf, inverted, stencil)
        img.Decode = pikepdf.Array([1, 0])
        ops = b"q 0 g 612 0 0 792 0 0 cm /Im0 Do Q" if stencil else b"q 612 0 0 792 0 0 cm /Im0 Do Q"
        add_page(pdf, {"Im0": img}, ops)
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
    assert shrinkpdf.main([str(src), "-o", str(out), "-j", "2", "-m", "bitonal", "--no-ocr"]) == 0
    assert shrinkpdf.page_count(out) == 3
    assert filters_in(out) == {"/JBIG2Decode"}


@needs_tools
@needs_gs
def test_decode_1bit_falls_back_for_ccitt_pikepdf_cannot_read(tmp_path: Path) -> None:
    pdf = pikepdf.new()
    expected = text_bitmap(3)
    for kwargs in ({"ascii85": True}, {"byte_align": True}):
        for stencil in (False, True):
            obj = ccitt_stream(pdf, expected, tmp_path, stencil=stencil, **kwargs)
            got = shrinkpdf.decode_1bit(obj, pikepdf.new(), tmp_path)
            assert got.tobytes() == expected.tobytes(), (kwargs, stencil)


@needs_tools
@needs_gs
def test_bitonal_reencodes_ccitt_pikepdf_cannot_read(tmp_path: Path) -> None:
    src, out = tmp_path / "in.pdf", tmp_path / "out.pdf"
    make_awkward_ccitt_pdf(src)
    assert shrinkpdf.main([str(src), "-o", str(out), "-j", "2", "-m", "bitonal", "--no-ocr"]) == 0
    assert filters_in(out) == {"/JBIG2Decode"}


@needs_tools
@needs_gs
def test_decode_1bit_falls_back_when_libtiff_fails_late(tmp_path: Path) -> None:
    """pikepdf hands CCITT to libtiff lazily; Ghostscript-made G3 data only fails on
    first pixel access, which must still happen inside the fallback."""
    expected = text_bitmap(5)
    pdf = pikepdf.new()   # must outlive the streams made in it
    # K=0 (1-D G3) is the reviewed case; Ghostscript's K>0 output is rejected by
    # poppler's renderer as well, so it can't serve as a fixture.
    for k in (0,):
        obj = ccitt_stream(pdf, expected, tmp_path, stencil=False, k=k)
        got = shrinkpdf.decode_1bit(obj, pikepdf.new(), tmp_path)
        assert got.tobytes() == expected.tobytes(), k


def test_decode_1bit_returns_raw_samples_despite_decode_array(tmp_path: Path) -> None:
    pdf = pikepdf.new()
    samples = text_bitmap(4)
    for stencil in (False, True):
        obj = one_bit_stream(pdf, samples, stencil)
        obj.Decode = pikepdf.Array([1, 0])
        assert shrinkpdf.decode_1bit(obj, pikepdf.new(), tmp_path).tobytes() == samples.tobytes()


@needs_tools
def test_bitonal_reencodes_images_with_inverted_decode(tmp_path: Path) -> None:
    """/Decode [1 0] images are flipped to black-on-white and lose their /Decode."""
    src, out = tmp_path / "in.pdf", tmp_path / "out.pdf"
    make_inverted_decode_pdf(src)
    assert shrinkpdf.main([str(src), "-o", str(out), "-j", "2", "-m", "bitonal", "--no-ocr"]) == 0
    assert filters_in(out) == {"/JBIG2Decode"}
    with pikepdf.open(out) as pdf:
        for page in pdf.pages:
            # page.images omits stencil masks; read the XObjects directly.
            [img] = [v for _, v in page.Resources.XObject.items()]
            assert "/Decode" not in img


def test_jbig2_input_is_black_on_white_for_inverted_decode(tmp_path: Path) -> None:
    """Symbol mode on white-on-black input matches letter counters and page-sized
    blobs across pages (seen on real /Decode [1 0] scans: filled-in o's, a page's
    text swapped for another's). The encoder must get ink as sample 0, on white."""
    pdf = pikepdf.new()
    page = text_bitmap(6)
    for stencil in (False, True):
        inverted = ImageChops.invert(page.convert("L")).convert("1")
        obj = one_bit_stream(pdf, inverted, stencil)
        obj.Decode = pikepdf.Array([1, 0])
        img, flipped = shrinkpdf.bitmap_for_jbig2(obj, pikepdf.new(), tmp_path)
        assert flipped
        assert img.tobytes() == page.tobytes()
    plain = one_bit_stream(pdf, page, stencil=False)
    img, flipped = shrinkpdf.bitmap_for_jbig2(plain, pikepdf.new(), tmp_path)
    assert not flipped and img.tobytes() == page.tobytes()


def test_bitonal_candidates_skip_unusual_decode_arrays() -> None:
    """Only [0 1] and [1 0] are plain polarity; anything else is left alone."""
    pdf = pikepdf.new()
    obj = one_bit_stream(pdf, text_bitmap(0), stencil=False)
    obj.Decode = pikepdf.Array([0, 0.5])
    assert not shrinkpdf.is_bitonal_candidate(obj)
    obj.Decode = pikepdf.Array([1, 0])
    assert shrinkpdf.is_bitonal_candidate(obj)


@needs_tools
@needs_ocr
def test_bitonal_adds_text_layer_when_source_has_none(tmp_path: Path) -> None:
    src, out = tmp_path / "in.pdf", tmp_path / "out.pdf"
    make_bitonal_pdf(src)
    assert shrinkpdf.main([str(src), "-o", str(out), "-j", "2", "-m", "bitonal"]) == 0
    assert filters_in(out) == {"/JBIG2Decode"}
    text = shrinkpdf.run(["pdftotext", str(out), "-"]).stdout
    assert "brown" in text


@needs_tools
def test_bitonal_writes_output_without_text_when_ocr_fails(tmp_path: Path, monkeypatch,
                                                           capsys) -> None:
    """ocrmypdf refuses some inputs (signed PDFs, XFA forms); the JBIG2 saving stands."""
    src, out = tmp_path / "in.pdf", tmp_path / "out.pdf"
    make_bitonal_pdf(src)
    real_run = shrinkpdf.run

    def fake_run(cmd, **kwargs):
        if cmd[0] == "ocrmypdf":
            raise RuntimeError("ocrmypdf failed: DigitalSignatureError")
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(shrinkpdf, "run", fake_run)
    monkeypatch.setattr(shrinkpdf.shutil, "which", lambda t: "/bin/" + t)
    assert shrinkpdf.main([str(src), "-o", str(out), "-j", "2", "-m", "bitonal"]) == 0
    assert filters_in(out) == {"/JBIG2Decode"}
    assert "OCR failed" in capsys.readouterr().err


@needs_tools
@needs_ocr
def test_bitonal_refuses_output_when_render_differs_with_ocr(tmp_path: Path,
                                                             monkeypatch) -> None:
    """The render check must run on the OCR'd file that gets written."""
    src, out = tmp_path / "in.pdf", tmp_path / "out.pdf"
    make_bitonal_pdf(src)
    real = shrinkpdf.decode_1bit
    monkeypatch.setattr(shrinkpdf, "decode_1bit",
                        lambda obj, scratch, workdir: ImageChops.invert(
                            real(obj, scratch, workdir).convert("L")).convert("1"))
    assert shrinkpdf.main([str(src), "-o", str(out), "-j", "2", "-m", "bitonal"]) == 1
    assert not out.exists()


@needs_tools
def test_bitonal_no_ocr_leaves_text_layer_alone(tmp_path: Path) -> None:
    src, out = tmp_path / "in.pdf", tmp_path / "out.pdf"
    make_bitonal_pdf(src)
    assert shrinkpdf.main([str(src), "-o", str(out), "-j", "2", "-m", "bitonal", "--no-ocr"]) == 0
    assert shrinkpdf.run(["pdftotext", str(out), "-"]).stdout.strip() == ""


@needs_tools
def test_bitonal_refuses_output_when_render_differs(tmp_path: Path, monkeypatch) -> None:
    """The before/after check must catch an image whose polarity got flipped."""
    src, out = tmp_path / "in.pdf", tmp_path / "out.pdf"
    make_bitonal_pdf(src)
    real = shrinkpdf.decode_1bit
    monkeypatch.setattr(shrinkpdf, "decode_1bit",
                        lambda obj, scratch, workdir: ImageChops.invert(
                            real(obj, scratch, workdir).convert("L")).convert("1"))
    assert shrinkpdf.main([str(src), "-o", str(out), "-j", "2", "-m", "bitonal", "--no-ocr"]) == 1
    assert not out.exists()


@needs_tools
@pytest.mark.parametrize("stencil_mask", [False, True])
def test_mrc_rebuilds_pages_from_mask(tmp_path: Path, stencil_mask: bool) -> None:
    src, out = tmp_path / "in.pdf", tmp_path / "out.pdf"
    make_mrc_pdf(src, stencil_mask=stencil_mask)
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
def test_mrc_keeps_page_with_small_colour_illustration(tmp_path: Path) -> None:
    """A vignette in a tiny background layer must not be thrown away."""
    src, out = tmp_path / "in.pdf", tmp_path / "out.pdf"
    make_mrc_pdf(src, vignette_pages=(2,))
    inv = shrinkpdf.parse_image_list(shrinkpdf.run(["pdfimages", "-list", str(src)]).stdout)
    assert inv[3].images[0]["size"] < 40 * 1024, "fixture should be small"
    assert shrinkpdf.main([str(src), "-o", str(out), "--no-ocr", "-j", "2", "-m", "mrc"]) == 0
    with pikepdf.open(out) as pdf:
        page_filters = [
            {str(x.get("/Filter")) for x in page.images.values()} for page in pdf.pages
        ]
    assert page_filters[:2] == [{"/JBIG2Decode"}, {"/JBIG2Decode"}]
    assert "/JPXDecode" in page_filters[2]


@needs_tools
def test_mrc_leaves_mostly_illustrated_book_alone(tmp_path: Path, capsys) -> None:
    """When most pages are illustrated, converting the rest saves little and splits
    the book's look; write nothing."""
    src, out = tmp_path / "in.pdf", tmp_path / "out.pdf"
    make_mrc_pdf(src, vignette_pages=(0, 2))
    assert shrinkpdf.main([str(src), "-o", str(out), "--no-ocr", "-j", "2", "-m", "mrc"]) == 1
    assert not out.exists()
    assert "2 of 3 pages" in capsys.readouterr().err


@needs_tools
def test_mrc_convert_illustrated_overrides_book_rule(tmp_path: Path) -> None:
    """--convert-illustrated converts the plain pages of an illustrated book and
    still keeps every illustrated page untouched."""
    src, out = tmp_path / "in.pdf", tmp_path / "out.pdf"
    make_mrc_pdf(src, vignette_pages=(0, 2))
    assert shrinkpdf.main([str(src), "-o", str(out), "--no-ocr", "-j", "2", "-m", "mrc",
                           "--convert-illustrated"]) == 0
    with pikepdf.open(out) as pdf:
        page_filters = [
            {str(x.get("/Filter")) for x in page.images.values()} for page in pdf.pages
        ]
    assert "/JPXDecode" in page_filters[0]
    assert page_filters[1] == {"/JBIG2Decode"}
    assert "/JPXDecode" in page_filters[2]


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
    assert shrinkpdf.main([str(src), "-o", str(tmp_path / "out.pdf"), "-m", mode,
                           "--no-ocr"]) == 1
    assert "pdfsizeopt" in capsys.readouterr().err


@needs_tools
def test_forced_mrc_without_mrc_pages_suggests_pdfsizeopt(tmp_path: Path, capsys) -> None:
    src = tmp_path / "in.pdf"
    make_bitonal_pdf(src)
    assert shrinkpdf.main([str(src), "-o", str(tmp_path / "out.pdf"), "-m", "mrc", "--no-ocr"]) == 1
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
