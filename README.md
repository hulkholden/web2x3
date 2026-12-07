# web2x3

Snapshot web pages — articles, documentation, Wikipedia entries, or technical posts with **equations, diagrams, plots, and tables** — into pre-rendered 4-level grayscale **`.xtch`** files for **Xteink** e-readers (defaulting to the **X3** at **528 × 792**, with support for the X4 and custom sizes) running [CrossPoint](https://crosspointreader.com/), and optionally upload them directly over Wi-Fi.

Standard web-to-EPUB clippers work well for plain text, but lightweight e-reader EPUB engines often struggle with complex layouts, KaTeX/MathJax math, SVGs, and tables. `web2x3` uses your local Chrome/Chromium in headless mode to typeset and paginate any webpage for a pocket e-ink screen, rasterizes each page to 4-shade grayscale `.xtch` bitplanes with an auto-extracted chapter TOC, and pushes the file straight to your reader.

## Requirements

- Python 3.9+ and [`uv`](https://docs.astral.sh/uv/) (or `pip`)
- Google Chrome, Chromium, Brave, or Edge installed locally (auto-detected on macOS/Linux, or pass `--chrome` / `CHROME_PATH`)
- An Xteink X3 (or X4 via `--width 480 --height 800`) running CrossPoint firmware in File Transfer mode (optional — you can also just generate `.xtch` files locally)

## Installation

```bash
git clone https://github.com/hulkholden/web2x3.git
cd web2x3
uv sync
```

## Usage

Snapshot a webpage and upload it straight to `/Web/` on `http://crosspoint.local`:

```bash
uv run web2x3 'https://en.wikipedia.org/wiki/Transformer_(deep_learning)' --upload
```

Or save locally without uploading:

```bash
uv run web2x3 'https://en.wikipedia.org/wiki/Transformer_(deep_learning)' -o transformer.xtch
```

### Common options

```bash
# Larger body text + subtle page numbers in the bottom-right margin
uv run web2x3 https://example.com/post --font-size 16.5 --page-numbers --upload

# Photo-heavy article with 4-level Floyd-Steinberg dithering
uv run web2x3 https://example.com/photo-essay --dither --upload

# Target CrossPoint by IP (handy if mDNS is flaky) and a custom folder
uv run web2x3 https://example.com/post --host 192.168.1.50 --remote-dir /Web --upload

# Target Xteink X4 (480x800) instead of X3 (528x792)
uv run web2x3 https://example.com/post --width 480 --height 800 --upload

# Save decoded XTCH pages as PNGs to preview how they will look on e-ink
uv run web2x3 https://example.com/post -o out/post.xtch --save-pages out/preview

# Keep full page layout without stripping navbars/sidebars
uv run web2x3 https://example.com/post --raw --upload
```

| Flag | Default | Description |
| :--- | :--- | :--- |
| `-o`, `--out` | `<slug>.xtch` | Output `.xtch` file path |
| `--upload` | off | Upload directly to CrossPoint after generating |
| `--host` | `crosspoint.local` | CrossPoint hostname or IP |
| `--remote-dir` | `/Web` | Destination folder on the reader |
| `--remote-name` | output filename | Override filename on the reader |
| `--width` / `--height` | `528` / `792` | Target e-ink resolution in pixels (X3 default) |
| `--scale` | `1.5` | CSS-to-physical scale factor (`352×528` CSS px → `528×792` px) |
| `--font-size` | `14.5` | Base CSS body font size in px (~22 px physical at 1.5×) |
| `--margin-x` / `--margin-y` | `14` / `14` | Horizontal / vertical CSS page margins in px |
| `--dither` | off | Use Floyd-Steinberg 4-level dithering (off keeps text crisp) |
| `--page-numbers` | off | Add `page / total` footer in the bottom-right margin |
| `--raw` | off | Skip reader-mode DOM cleanup |
| `--wait` | `2.0` | Extra seconds after load for JS/KaTeX/MathJax to settle |
| `--save-pages` | — | Export round-trip decoded XTCH pages as PNGs |
| `--keep-pdf` | — | Save the intermediate paginated PDF |
| `--http-upload` | off | Force HTTP `POST /upload` instead of WebSocket port 81 |
| `--chrome` | auto | Explicit path to Chrome/Chromium executable |

## How it works

1. **Render & paginate (`render.py`)**: Launches local headless Chrome over CDP at an exact 2:3 CSS viewport (`width/scale × height/scale`), forces light mode, waits for fonts/images/MathJax/KaTeX, isolates the main article while keeping CSS cascade intact, expands collapsed `<details>` asides, converts `<canvas>` plots to images, scales wide equations/SVGs/tables to fit the column width, and exports a paginated PDF via `Page.printToPDF`.
2. **Pack `.xtch` (`xtch.py`)**: Supersamples each PDF page 2× via `pypdfium2`, downsamples with Lanczos to exact `528 × 792` grayscale, quantizes to the 4-level Xteink LUT (`00` white, `01` dark grey, `10` light grey, `11` black), packs column-major right-to-left dual bitplanes (`XTH\0`), writes the 56-byte `XTCH` header, 256-byte metadata, 96-byte chapter TOC entries matched from headings, and 16-byte page table, then round-trip decodes every page to verify integrity.
3. **Upload (`upload.py`)**: Streams the `.xtch` file over CrossPoint's port-81 WebSocket protocol (`START:<name>:<size>:<dir>` → `READY` → binary chunks → `DONE`), falling back to `POST /upload?path=<dir>` if WebSocket fails.

## License

[MIT](LICENSE)
