# Anatomy of an Internet Archive book scan, and how to shrink one

I had a 25 MB, 370-page PDF of a book scanned by the Internet Archive, which rendered very sluggish on my e-reader. A general-purpose optimizer (pdfsizeopt) shrank it by 2%. To find out why, I asked Claude to look at how the scanned pages are built.

## What's inside a page

`pdfimages -list` shows that every page is made of three images stacked on top of each other:

```
page num  type   width height color bpc enc    x-ppi  size
  40   0  image    632  1014  rgb     8  jpx      120   742B
  40   1  image   1896  3044  rgb     8  jpx      360  7724B
  40   2  smask   1896  3044  gray    1  jbig2    360  14.1K
```

1. **Background** (image 0): a colour JPEG 2000 image at a third of the scan resolution (120 ppi). It holds the paper: its tint, shading, stains, and any photos.
2. **Foreground** (image 1): a colour JPEG 2000 image at full resolution. It holds the colour of the ink. On a plain text page it is nearly a flat colour, so it compresses to a few kilobytes.
3. **Soft mask** (the `smask` on image 1): a 1-bit JBIG2 image at full resolution (360 ppi). It decides, pixel by pixel, where the foreground shows through. In practice, it is the text.

There is also an invisible OCR text layer, which makes the PDF searchable.

This layout is called **mixed raster content (MRC)**. It is standardized as ITU-T T.44 and is the same idea behind DjVu, a format the Internet Archive has long offered. The Archive builds its PDFs with an open-source tool, [archive-pdf-tools](https://github.com/internetarchive/archive-pdf-tools).

## Why split a page this way?

A scanned page mixes two kinds of content, and no single compression method handles both well.

- **Text needs sharp edges.** Letterforms are high-contrast and full of fine detail. JPEG-style compression blurs them and adds ringing around the strokes unless the quality is set very high. A 1-bit image at high resolution keeps the edges crisp. JBIG2 is built for this kind of image and compresses it very well.
- **Paper and pictures need smooth tone.** Shading, paper colour and photographs would be destroyed by turning them into black and white. They also don't need high resolution, so JPEG 2000 at low resolution stores them cheaply.
- **Coloured ink survives.** Because the foreground is a colour image, red chapter headings or blue annotations keep their colour while still getting the sharp outlines from the 1-bit mask.
- **Faithfulness to the original.** An archive wants the scan to look like the physical book: off-white paper, foxing, pencil notes in the margins. A pure black-and-white conversion would be smaller, but it would throw that away.
- **One pipeline for every book.** MRC works the same way for a plain novel, an illustrated atlas or a hand-annotated manuscript. Nobody has to decide book by book whether colour matters.

## Where the bytes go

For this book, the 25 MB broke down roughly as:

| Layer              | Size    |
|--------------------|---------|
| JBIG2 text masks   | 15.6 MB |
| Foreground (JPX)   |  5.3 MB |
| Background (JPX)   |  0.4 MB |
| Text layer, other  | ~3.7 MB |

So the text mask is most of the file, even though JBIG2 is supposed to be very efficient. There are two reasons:

- **Each page is encoded on its own.** JBIG2 has a *symbol mode* that finds repeated letter shapes and stores each one once in a shared dictionary, which can be shared across the whole book. These masks don't use it; every page stores all of its pixels.
- **The polarity is reversed.** In a soft mask, white means "show the foreground here", so the text is white and the paper is black. About 89% of each mask is black. Symbol matching looks for small black shapes on a white field. Here it sees one large black shape full of letter-shaped holes, so there is nothing to match.

The images are already compressed in formats a generic optimizer can't improve much, which is why pdfsizeopt barely helped.

## Shrinking it

For a book that is just black text on paper, the mask alone is enough:

1. Extract each page's mask (`pdfimages`) and invert it, so the text is black on white.
2. Re-encode all pages together in JBIG2 symbol mode with one shared dictionary (`jbig2 -s -p -t 0.85`, from jbig2enc).
3. Copy pages with real colour content, such as the covers, over unchanged.
4. Add the searchable text back with OCR, without re-compressing the images (`ocrmypdf --skip-text --optimize 0 --output-type pdf`).

The result was **5.3 MB instead of 25 MB** (79% smaller), and the text looks the same at reading sizes. Without the OCR layer it is about 3.5 MB.

Two trade-offs to keep in mind:

- **Paper tone and ink colour are lost** on converted pages. For an ordinary text book that is usually fine. For annotated or illustrated books, it isn't.
- **Symbol matching is slightly lossy.** At looser thresholds, two similar glyphs can be merged into one, and one character can quietly replace another. This is the failure behind the [Xerox scanner bug](https://www.dkriesel.com/en/blog/2013/0802_xerox-workcentres_are_switching_written_numbers_when_scanning) that swapped 6s and 8s. A threshold of 0.85 looked clean on this book. Raise it toward 0.9 or higher for tables of figures, or anywhere a wrong digit matters.

The steps above are automated in [shrinkpdf](../README.md), which also handles black-and-white scans stored as CCITT or uncompressed 1-bit images.
