# shrinkpdf

`shrinkpdf` is a command-line tool written in Python, designed primarily to reduce the size of Internet Archive PDF files and make them faster to page through on e-readers. It also handles other black-and-white book scans, such as those from HathiTrust and Google Books.

It works by re-encoding the black-and-white page images as JBIG2 in symbol mode, where each repeated glyph shape is stored once in a dictionary shared across many pages.

General-purpose optimizers often barely help on book scans, because the images are already compressed, just not in the format that suits text. `shrinkpdf` targets the two layouts where the gain is large:

| Mode | Input | What it does | Typical result |
|---|---|---|---|
| `mrc` | Internet Archive scans (colour background + foreground + 1-bit JBIG2 text mask per page), including LuraDocument-recoded ones | Keeps only the text mask on plain text pages, fixes its inverted polarity, re-encodes in symbol mode, keeps pages with anything but paper in the background (covers, plates, illustrations, coloured headings) untouched, re-OCRs with ocrmypdf | 25 MB → 5.3 MB (370 pages) |
| `bitonal` | Black-and-white scans stored as CCITT G4, Flate or uncompressed 1-bit images (HathiTrust, Google Books, older scanners) | Replaces each 1-bit image in place with JBIG2; page structure, text layer, bookmarks and colour images are untouched. Pages with no text get an OCR layer | 68 MB → 11 MB (603 pages)<br>66 MB → 20 MB (633 pages, with plates) |

On a batch of 96 scanned books (70 `bitonal`, 26 `mrc`), the total went from 1.5 GB to 0.54 GB.

The mode is detected automatically. Auto mode skips PDFs with less than 2 MB of 1-bit scan images, which are usually born-digital books with a few logos or rules; `-m bitonal` forces a run.

## Why Internet Archive scans are large

Internet Archive PDFs store the text of each page as a separate 1-bit mask, layered over colour images of the paper and ink. The masks take most of the file: each page is compressed on its own, and the text is stored white on black, which defeats JBIG2's glyph matching. In a typical 370-page book, the masks took 15.6 MB of 25 MB. General-purpose optimizers such as [pdfsizeopt](https://github.com/pts/pdfsizeopt) don't recompress these images, so they barely help. For the full breakdown, see [docs/internet-archive-pdf-anatomy.md](docs/internet-archive-pdf-anatomy.md).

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
shrinkpdf book.pdf --convert-illustrated # convert text pages of an illustrated IA book
shrinkpdf --help
```

Exit codes: `0` success, `1` nothing to do (including a mostly illustrated `mrc` book) or verification failed, `2` bad input or missing tools.

**A large book can take a long time.** On a 10-core Apple M1 Max, a 603-page `bitonal` book took about 10 minutes, and a 574-page `mrc` book took about 32 minutes, most of it OCR. Every page image is extracted and re-encoded, and symbol-mode JBIG2 compares glyph shapes across a whole batch of pages. On top of that, `mrc` mode runs OCR on every converted page, `bitonal` mode runs OCR on every page that has no text yet, and `bitonal` mode renders every page twice to verify the output. The 10-minute `bitonal` figure is for a scan that already had a text layer; one without can take as long as the `mrc` case. These steps already run in parallel on all cores (`-j` sets the number). If you don't need a text layer, `--no-ocr` skips the OCR pass. To check the result before running on a whole book, try a short excerpt first:

```zsh
qpdf book.pdf --pages . 100-109 -- sample.pdf
shrinkpdf sample.pdf
```

## Safety

- **The input is never modified.** The script refuses to write over it.
- **Bitonal mode verifies its output.** Every page is rendered before and after (50 dpi, greyscale). The output is written only if no page differs by more than 2% (`--max-diff`). A flipped image would differ by around 85%; lossy glyph matching typically stays under about 1%. If a book fails the check, try again with `-t 0.9`. In the batch above, this fixed both books that failed.
- **Symbol matching is lossy.** At the default threshold of 0.85, near-identical glyph shapes are merged. In principle this can substitute one character for a similar one (the Xerox 6/8 problem). Use `-t 0.9` or higher for tables of numbers.
- **MRC mode keeps anything that isn't plain paper.** Every page's background layer is checked, whatever its size: the page is converted only if the background is light and nearly uniform in both tone and hue. Yellowed paper, shading near the gutter and show-through pass as paper. Illustrations, photos, covers and coloured headings don't, even when the layer is only a few KB. `-k` keeps any pages you name. If more than half of a book's pages are illustrated, the whole book is left untouched and nothing is written. `--convert-illustrated` converts the plain pages anyway, and every illustrated page still stays as it was.
- **MRC mode drops paper tone and ink colour** on converted pages, and replaces the Internet Archive's OCR text with a fresh ocrmypdf/Tesseract pass. Coloured text drawn through the mask (as opposed to colour in the background) is not detected and comes out black.
- **Bitonal mode adds OCR only where text is missing** (`ocrmypdf --skip-text`). The render check runs on the OCR'd file.

## Not handled

- Images already in JBIG2 or JPEG/JPEG 2000 (except the MRC masks in `mrc` mode).
- 1-bit images with an unusual `/Decode` array (anything other than `[0 1]` or `[1 0]`). These are left as they are.
- Greyscale or colour JPEG scans of text. Converting them to black and white would help, but it needs a binarization step and a visual review.

## Tests

Run `pytest`. The tests build small synthetic PDFs (Flate 1-bit images, stencil masks, IA-style MRC pages), so no book scans are needed. End-to-end tests are skipped if the system tools are missing. The CCITT tests also need Ghostscript (`brew install ghostscript`), which builds their fixtures, and the OCR tests need ocrmypdf.

## License

Apache-2.0. See [LICENSE](LICENSE).
