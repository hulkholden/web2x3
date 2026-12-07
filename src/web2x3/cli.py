"""CLI entrypoint for web2x3: snapshot web pages to Xteink X3 (.xtch) and send to CrossPoint."""

from __future__ import annotations

import argparse
import re
import sys
import urllib.parse
from pathlib import Path

from .render import render_url_to_pages
from .upload import get_status, list_files, normalize_remote_dir, upload_file
from .xtch import verify_xtch, write_xtch


def _slugify(text: str, fallback: str = "article") -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", text).strip("-").lower()
    return (slug[:64].rstrip("-")) or fallback


def _default_filename(url: str, title: str) -> str:
    parsed = urllib.parse.urlparse(url)
    path_parts = [p for p in parsed.path.split("/") if p]
    base = path_parts[-1] if path_parts else title
    return f"{_slugify(base, fallback=_slugify(title))}.xtch"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="web2x3",
        description="Snapshot a web page (preserving math & diagrams) to Xteink X3 .xtch and upload to CrossPoint.",
    )
    parser.add_argument("url", help="Web page URL to snapshot")
    parser.add_argument("-o", "--out", type=Path, help="Output .xtch file path")
    parser.add_argument(
        "--upload",
        action="store_true",
        help="Upload the generated .xtch file directly to CrossPoint",
    )
    parser.add_argument(
        "--host",
        default="crosspoint.local",
        help="CrossPoint hostname or IP (default: crosspoint.local)",
    )
    parser.add_argument(
        "--remote-dir",
        default="/Web",
        help="Destination folder on CrossPoint (default: /Web)",
    )
    parser.add_argument(
        "--remote-name",
        help="Optional filename on CrossPoint (default: output filename)",
    )
    parser.add_argument("--width", type=int, default=528, help="Screen width px (default: 528 for X3)")
    parser.add_argument("--height", type=int, default=792, help="Screen height px (default: 792 for X3)")
    parser.add_argument(
        "--scale",
        type=float,
        default=1.5,
        help="CSS-to-physical scale factor (default: 1.5 -> 352x528 CSS px on 528x792 screen)",
    )
    parser.add_argument(
        "--font-size",
        type=float,
        default=14.5,
        help="Base CSS font size in px (default: 14.5 -> ~22px physical)",
    )
    parser.add_argument(
        "--margin-x",
        type=float,
        default=14.0,
        help="Left/right CSS margin in px (default: 14)",
    )
    parser.add_argument(
        "--margin-y",
        type=float,
        default=14.0,
        help="Top/bottom CSS margin in px (default: 14)",
    )
    parser.add_argument(
        "--dither",
        action="store_true",
        help="Use Floyd-Steinberg 4-level dithering (better for photos; off keeps text razor-sharp)",
    )
    parser.add_argument(
        "--raw",
        action="store_true",
        help="Do not strip site nav/sidebar/footer chrome",
    )
    parser.add_argument(
        "--page-numbers",
        action="store_true",
        help="Render subtle page numbers in the bottom-right margin",
    )
    parser.add_argument(
        "--wait",
        type=float,
        default=2.0,
        help="Extra seconds to wait after load for JS/KaTeX/MathJax (default: 2.0)",
    )
    parser.add_argument("--chrome", help="Explicit path to Chrome/Chromium executable")
    parser.add_argument("--keep-pdf", type=Path, help="Save the intermediate PDF to this path")
    parser.add_argument("--save-pages", type=Path, help="Save decoded XTCH PNG pages to this directory")
    parser.add_argument("--http-upload", action="store_true", help="Force HTTP upload instead of WebSocket")

    args = parser.parse_args(argv)

    print(f"[1/3] Rendering {args.url} for {args.width}x{args.height} (scale={args.scale}, font={args.font_size}px)...")
    res = render_url_to_pages(
        url=args.url,
        width=args.width,
        height=args.height,
        scale=args.scale,
        font_size=args.font_size,
        margin_x=args.margin_x,
        margin_y=args.margin_y,
        raw_mode=args.raw,
        page_numbers=args.page_numbers,
        wait_seconds=args.wait,
        chrome_path=args.chrome,
    )

    if args.keep_pdf:
        args.keep_pdf.parent.mkdir(parents=True, exist_ok=True)
        args.keep_pdf.write_bytes(res.pdf_bytes)
        print(f"      Saved PDF -> {args.keep_pdf}")

    out_path = args.out or Path(_default_filename(args.url, res.metadata.title))
    print(
        f"[2/3] Packing {len(res.pages)} pages into {out_path} "
        f"(title={res.metadata.title!r}, chapters={len(res.chapters)})..."
    )
    write_xtch(
        output_path=out_path,
        pages=res.pages,
        metadata=res.metadata,
        chapters=res.chapters,
        dither=args.dither,
    )

    verified = verify_xtch(out_path, sample_out_dir=args.save_pages)
    size_mb = out_path.stat().st_size / (1024 * 1024)
    print(f"      Verified {verified} pages ({size_mb:.2f} MB).")
    if args.save_pages:
        print(f"      Saved decoded preview PNGs -> {args.save_pages}")

    if args.upload:
        rdir = normalize_remote_dir(args.remote_dir)
        rname = args.remote_name or out_path.name
        print(f"[3/3] Uploading {rname} -> http://{args.host}{rdir}/ ...")
        last_pct = [-1]

        def _prog(sent: int, total: int) -> None:
            pct = int((sent * 100) / max(1, total))
            if pct >= last_pct[0] + 10 or pct == 100:
                last_pct[0] = pct
                print(f"      {pct:3d}% ({sent:,} / {total:,} bytes)", flush=True)

        method = upload_file(
            host=args.host,
            file_path=out_path,
            remote_dir=rdir,
            remote_name=rname,
            prefer_ws=not args.http_upload,
            on_progress=_prog,
        )
        print(f"      Uploaded via {method.upper()}!")
        try:
            files = list_files(args.host, rdir)
            found = any(f.get("name") == rname for f in files)
            if found:
                print(f"      Confirmed on device: {rdir}/{rname}")
        except Exception:
            pass
    else:
        print(f"[3/3] Done! To upload to CrossPoint, re-run with --upload (or drop {out_path} at http://{args.host}).")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
