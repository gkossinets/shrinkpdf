# shrinkpdf

Shrink scanned-book PDFs by re-encoding their black-and-white images as JBIG2 in symbol mode, where each repeated glyph shape is stored once in a dictionary shared across many pages.

General-purpose optimizers often barely help on book scans, because the images are already compressed, just not in the format that suits text. `shrinkpdf` targets the two layouts where the gain is large:

| Mode | Input | What it does | Typical result |
|---|---|---|---|
| `mrc` | Internet Archive scans (colour background + foreground + 1-bit JBIG2 soft mask per page) | Keeps only the text mask on plain text pages, fixes its inverted polarity, re-encodes in symbol mode, keeps colour pages (covers, plates) untouched, re-OCRs with ocrmypdf | 25 MB → 5.3 MB (370 pages) |
| `bitonal` | Black-and-white scans stored as CCITT G4, Flate or uncompressed 1-bit images (HathiTrust, Google Books, older scanners) | Replaces each 1-bit image in place with JBIG2; page structure, text layer, bookmarks and colour images are untouched | 68 MB → 11 MB (603 pages)<br>66 MB → 20 MB (633 pages, with plates) |

The mode is detected automatically. See [docs/internet-archive-pdf-anatomy.md](docs/internet-archive-pdf-anatomy.md) for why Internet Archive PDFs are built the way they are, and why their masks compress poorly.

## Install

System tools (Homebrew):

```zsh
brew install poppler jbig2enc qpdf imagemagick ocrmypdf
```

Then:

```zsh
pip install -e ".[test]"
```

This installs the `shrinkpdf` command. The script also runs directly as `./shrinkpdf.py`.

## Usage

```zsh
shrinkpdf book.pdf                       # writes "book (small).pdf"
shrinkpdf book.pdf -o out.pdf            # explicit output
shrinkpdf book.pdf -t 0.9                # safer symbol matching, larger file
shrinkpdf book.pdf -m mrc -k 1,370 --no-ocr -l eng+fra
shrinkpdf --help
```

Exit codes: `0` success, `1` nothing to do or verification failed, `2` bad input or missing tools.

## Safety

- **The input is never modified.** The script refuses to write over it.
- **Bitonal mode verifies its output.** Every page is rendered before and after (50 dpi, greyscale). The output is written only if no page differs by more than 2% (`--max-diff`). A flipped image would differ by around 85%; lossy glyph matching typically stays under about 1%.
- **Symbol matching is lossy.** At the default threshold of 0.85, near-identical glyph shapes are merged. In principle this can substitute one character for a similar one (the Xerox 6/8 problem). Use `-t 0.9` or higher for tables of numbers.
- **MRC mode drops paper tone and ink colour** on converted pages, and replaces the Internet Archive's OCR text with a fresh ocrmypdf/Tesseract pass.

## Not handled

- Images already in JBIG2 or JPEG/JPEG 2000 (except the MRC masks in `mrc` mode).
- 1-bit images with a non-default `/Decode` array. These are skipped and counted.
- Greyscale or colour JPEG scans of text. Converting them to black and white would help, but it needs a binarization step and a visual review.

## Tests

```zsh
pytest
```

The tests build small synthetic PDFs (Flate 1-bit images, stencil masks, IA-style MRC pages), so no book scans are needed. End-to-end tests are skipped if the system tools are missing.

## License

Apache-2.0. See [LICENSE](LICENSE).
