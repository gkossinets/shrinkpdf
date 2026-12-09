# shrinkpdf

Shrink scanned-book PDFs by re-encoding their black-and-white images as JBIG2 in symbol mode, where each repeated glyph shape is stored once in a dictionary shared across many pages.

General-purpose optimizers often barely help on book scans, because the images are already compressed, just not in the format that suits text. `shrinkpdf` targets the two layouts where the gain is large:

| Mode | Input | What it does | Typical result |
|---|---|---|---|
| `mrc` | Internet Archive scans (colour background + foreground + 1-bit JBIG2 soft mask per page) | Keeps only the text mask on plain text pages, fixes its inverted polarity, re-encodes in symbol mode, keeps colour pages (covers, plates) untouched, re-OCRs with ocrmypdf | 25 MB → 5.3 MB (370 pages) |
| `bitonal` | Black-and-white scans stored as CCITT G4, Flate or uncompressed 1-bit images (HathiTrust, Google Books, older scanners) | Replaces each 1-bit image in place with JBIG2; page structure, text layer, bookmarks and colour images are untouched | 68 MB → 11 MB (603 pages)<br>66 MB → 20 MB (633 pages, with plates) |

The mode is detected automatically.

## Why Internet Archive scans are large

Every page of an Internet Archive PDF is built from three stacked images. This layout is called mixed raster content (MRC), the same idea as DjVu:

1. **Background:** a colour JPEG 2000 image at a third of the scan resolution. It holds the paper tone, stains and photos.
2. **Foreground:** a colour JPEG 2000 image holding the ink colour. On text pages it is nearly flat and tiny.
3. **Soft mask:** a 1-bit JBIG2 image at full resolution (often 360 ppi). It decides where the foreground shows through; in practice, it is the text.

The split makes sense for an archive. Text needs sharp edges, which a 1-bit image keeps. Paper and pictures need smooth tone, which JPEG 2000 stores cheaply at low resolution. Coloured ink and marginalia survive, and one pipeline works for every book.

But the text mask ends up being most of the file. In a typical 370-page book, the masks took 15.6 MB of 25 MB. There are two reasons:

- **Each page is encoded on its own.** JBIG2's symbol mode stores each repeated letter shape once, in a dictionary shared across pages. These masks use generic mode, so every page stores all its pixels.
- **The polarity is reversed.** In a soft mask, white means "show the foreground", so the text is white and the paper black: about 89% of each mask is black. Symbol matching looks for small black shapes on white. Here it sees one large black shape full of letter-shaped holes, so there is nothing to match.

Everything is already compressed in formats that general-purpose optimizers (such as [pdfsizeopt](https://github.com/pts/pdfsizeopt)) don't recompress, which is why they barely help. `shrinkpdf` inverts the masks and re-encodes them in symbol mode across the whole book. For details and the measurements, see [docs/internet-archive-pdf-anatomy.md](docs/internet-archive-pdf-anatomy.md).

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

**A large book can take a long time.** On a 10-core Apple M1 Max, a 603-page `bitonal` book took about 10 minutes, and a 574-page `mrc` book took about 32 minutes, most of it OCR. Every page image is extracted and re-encoded, and symbol-mode JBIG2 compares glyph shapes across a whole batch of pages. On top of that, `mrc` mode runs OCR on every converted page, and `bitonal` mode renders every page twice to verify the output. These steps already run in parallel on all cores (`-j` sets the number). If you don't need a text layer, `--no-ocr` skips the OCR pass in `mrc` mode. To check the result before running on a whole book, try a short excerpt first:

```zsh
qpdf book.pdf --pages . 100-109 -- sample.pdf
shrinkpdf sample.pdf
```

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
