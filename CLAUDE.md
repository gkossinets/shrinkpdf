# CLAUDE.md

## Commands

```zsh
pip install -e ".[test]"     # install with test deps
pytest                       # run tests (end-to-end tests skip if system tools are missing)
ruff check .                 # lint
./shrinkpdf.py --help
```

System tools: `brew install poppler jbig2enc qpdf imagemagick ocrmypdf`.

## Rules

- Never write over an input PDF, and never replace files in a user's library. Write outputs to a separate path.
- Keep the before/after render verification in bitonal mode. Any new lossy path needs an equivalent check, plus a test showing the check catches a broken output (see `test_bitonal_refuses_output_when_render_differs`).
- Test fixtures are synthetic PDFs built in the test file. Never commit book scans: `*.pdf` is gitignored, and many scans are copyrighted.
- Don't name specific books from the user's library in committed docs. Describe sources generically (e.g. "HathiTrust CCITT scan, 603 p").
- For real-book checks, extract a few pages with `qpdf in.pdf --pages . 100-109 -- sample.pdf` rather than running on the whole file.
