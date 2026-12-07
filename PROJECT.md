# PROJECT.md

## Status (2026-12-07)

v0.1.0. Both modes work and have been tested on real books. There are 15 tests: unit tests for the parsers and planners, plus end-to-end runs on synthetic PDFs.

Real-book results:

| Source | Mode | Before → after | Largest page diff |
|---|---|---|---|
| IA scan, 370 p | mrc | 25.1 → 5.3 MB | n/a (visual check) |
| HathiTrust CCITT scan, 603 p | bitonal | 67.7 → 10.7 MB | 1.0% |
| Flate 1-bit scan + 11 MB of plates, 633 p | bitonal | 66.0 → 20.0 MB | 0.5% |
| CCITT scan, 537 p | bitonal | 60.7 → 18.8 MB | 0.7% |
| CCITT stencil masks, 600 ppi (10-p sample) | bitonal | 2.4 → 1.7 MB | 0.06% |

## Architecture

One module, `shrinkpdf.py`:

- **Inventory.** `pdfimages -list` is parsed into a per-page list of images (`parse_image_list`).
- **Mode detection.** `mrc` is chosen if at least half the pages have exactly one 1-bit soft mask and no colour layer above `--color-threshold`. Otherwise `bitonal` is chosen if there are any 1-bit non-JBIG2 images.
- **mrc.** Each mask is extracted with `pdfimages` and inverted with `magick` if it is mostly black. The masks are encoded with `jbig2 -s -p` and turned into pages with `jbig2topdf.py`. `qpdf --pages` interleaves these with the untouched colour pages, using the source as the primary input so document metadata carries over. Then `ocrmypdf --skip-text --optimize 0 --output-type pdf` adds text, and `qpdf` recompresses.
- **bitonal.** pikepdf finds the 1-bit DeviceGray/CalGray images and stencil masks, which are decoded to PBM with `decode_1bit`. They are encoded with `jbig2 -s -p` in batches of `--batch` images, each batch sharing one `/JBIG2Globals` dictionary. Each image stream is then rewritten in place. Finally, every page is rendered with `pdftoppm` before and after, and per-page mean absolute differences are compared.

## Decisions

- **In-place stream replacement for bitonal**, rather than rebuilding pages. It keeps the text layer, annotations, bookmarks and page geometry exactly as they were.
- **Sample-preserving round trip.** A PIL mode-"1" image keeps the raw sample values. JBIG2Decode maps JBIG2 black to sample 0, which is black for DeviceGray and painted for stencils. So nothing needs per-type polarity logic. Images with a custom `/Decode` are skipped rather than reasoned about.
- **Stencil masks are decoded via a DeviceGray copy**, because pikepdf cannot decode images without a colour space.
- **Rendering verification is the safety net**, not trust in the reasoning above. A test checks that a deliberately flipped image makes the run fail.
- **Batches of 200 images per symbol dictionary** keep jbig2enc's memory and dictionary size bounded on long books.

## Next steps

- Choose a license and create a GitHub remote.
- Possible mode: re-encode IA generic-JBIG2 masks in symbol mode while keeping the colour layers. This is lossless apart from glyph matching, and would bring roughly 25 → 13 MB instead of 5 MB.
- Possible mode: binarize greyscale/colour JPEG text scans. These are the largest files in practice (600–900 KB per page), but this mode needs per-page detection of photos and a visual review.
- `A Pattern Language`-style IA files (LuraDocument, `/Mask` instead of `/SMask`, already JBIG2) gain almost nothing. Leave them alone.
