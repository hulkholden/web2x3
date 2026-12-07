"""Render a web page via headless Chrome CDP to exact-sized grayscale pages for Xteink X3."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pypdfium2 as pdfium
import websockets
from PIL import Image

from .xtch import BookMetadata, Chapter

DEFAULT_CHROME_CANDIDATES = [
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
]


@dataclass
class RenderResult:
    pages: List[Image.Image]
    metadata: BookMetadata
    chapters: List[Chapter]
    pdf_bytes: bytes


def find_chrome(explicit_path: Optional[str] = None) -> str:
    if explicit_path:
        if Path(explicit_path).exists():
            return explicit_path
        raise FileNotFoundError(f"Chrome binary not found at: {explicit_path}")

    env_path = os.environ.get("CHROME_PATH")
    if env_path and Path(env_path).exists():
        return env_path

    for cand in DEFAULT_CHROME_CANDIDATES:
        if Path(cand).exists():
            return cand

    for name in ("google-chrome", "chromium", "chromium-browser"):
        found = shutil.which(name)
        if found:
            return found

    raise FileNotFoundError(
        "Could not find Chrome/Chromium. Pass --chrome /path/to/chrome or set CHROME_PATH."
    )


class CDPClient:
    """Minimal async Chrome DevTools Protocol client over WebSocket."""

    def __init__(self, ws: Any) -> None:
        self.ws = ws
        self._next_id = 0
        self._pending: Dict[int, asyncio.Future] = {}
        self._events: Dict[str, List[asyncio.Future]] = {}
        self._reader_task = asyncio.create_task(self._read_loop())

    async def _read_loop(self) -> None:
        try:
            async for raw in self.ws:
                msg = json.loads(raw)
                if "id" in msg:
                    fut = self._pending.pop(msg["id"], None)
                    if fut and not fut.done():
                        if "error" in msg:
                            fut.set_exception(RuntimeError(f"CDP error: {msg['error']}"))
                        else:
                            fut.set_result(msg.get("result", {}))
                elif "method" in msg:
                    waiters = self._events.pop(msg["method"], [])
                    for fut in waiters:
                        if not fut.done():
                            fut.set_result(msg.get("params", {}))
        except Exception as exc:
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(exc)
            for waiters in self._events.values():
                for fut in waiters:
                    if not fut.done():
                        fut.set_exception(exc)

    async def call(self, method: str, params: Optional[Dict[str, Any]] = None, timeout: float = 60.0) -> Dict[str, Any]:
        self._next_id += 1
        req_id = self._next_id
        fut = asyncio.get_running_loop().create_future()
        self._pending[req_id] = fut
        payload: Dict[str, Any] = {"id": req_id, "method": method}
        if params:
            payload["params"] = params
        await self.ws.send(json.dumps(payload))
        return await asyncio.wait_for(fut, timeout=timeout)

    def wait_for_event(self, method: str) -> asyncio.Future:
        fut = asyncio.get_running_loop().create_future()
        self._events.setdefault(method, []).append(fut)
        return fut

    async def evaluate(self, expression: str, await_promise: bool = True, timeout: float = 30.0) -> Any:
        res = await self.call(
            "Runtime.evaluate",
            {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": await_promise,
            },
            timeout=timeout,
        )
        if "exceptionDetails" in res:
            raise RuntimeError(f"JS exception: {res['exceptionDetails']}")
        return res.get("result", {}).get("value")

    async def close(self) -> None:
        self._reader_task.cancel()
        try:
            await self._reader_task
        except asyncio.CancelledError:
            pass


def _build_prep_js(
    css_width: float,
    css_height: float,
    paper_w_in: float,
    paper_h_in: float,
    font_size: float,
    margin_x: float,
    margin_y: float,
    raw_mode: bool,
    page_numbers: bool,
) -> str:
    content_width = max(120.0, css_width - 2.0 * margin_x)
    footer_css = (
        '@bottom-right { content: counter(page) " / " counter(pages); font-family: -apple-system, sans-serif; font-size: 8.5px; color: #555; }'
        if page_numbers
        else ""
    )
    bottom_margin = margin_y + (10.0 if page_numbers else 0.0)

    eink_css = f"""
@page {{
    size: {paper_w_in:.6f}in {paper_h_in:.6f}in;
    margin: {margin_y:.1f}px {margin_x:.1f}px {bottom_margin:.1f}px {margin_x:.1f}px;
    {footer_css}
}}

html, body {{
    background: #ffffff !important;
    color: #000000 !important;
    color-scheme: light !important;
    margin: 0 !important;
    padding: 0 !important;
    width: 100% !important;
    max-width: 100% !important;
    overflow-x: hidden !important;
    -webkit-print-color-adjust: exact !important;
    print-color-adjust: exact !important;
}}

.web2x3-root, .web2x3-root * {{
    box-sizing: border-box !important;
}}

.web2x3-root {{
    width: 100% !important;
    max-width: 100% !important;
    margin: 0 !important;
    padding: 0 !important;
    background: #ffffff !important;
    color: #000000 !important;
    font-family: "Charter", "Iowan Old Style", "Georgia", serif !important;
    font-size: {font_size:.2f}px !important;
    line-height: 1.44 !important;
    overflow-wrap: break-word !important;
    word-wrap: break-word !important;
}}

.web2x3-root p, .web2x3-root li {{
    color: #000000 !important;
    font-size: {font_size:.2f}px !important;
    line-height: 1.44 !important;
    margin-top: 0 !important;
    margin-bottom: 0.65em !important;
    orphans: 2 !important;
    widows: 2 !important;
}}

.web2x3-root ul, .web2x3-root ol {{
    padding-left: 1.3em !important;
    margin-top: 0.2em !important;
    margin-bottom: 0.7em !important;
}}

.web2x3-root h1, .web2x3-root h2, .web2x3-root h3, .web2x3-root h4 {{
    font-family: -apple-system, "Helvetica Neue", "Arial", sans-serif !important;
    color: #000000 !important;
    break-after: avoid !important;
    page-break-after: avoid !important;
    line-height: 1.22 !important;
}}

.web2x3-root h1 {{
    font-size: {font_size * 1.48:.2f}px !important;
    margin: 0 0 0.45em 0 !important;
    font-weight: 700 !important;
}}

.web2x3-root h2 {{
    font-size: {font_size * 1.22:.2f}px !important;
    margin: 1.15em 0 0.4em 0 !important;
    font-weight: 700 !important;
    border-bottom: 1px solid #999 !important;
    padding-bottom: 0.15em !important;
}}

.web2x3-root h3 {{
    font-size: {font_size * 1.08:.2f}px !important;
    margin: 0.95em 0 0.35em 0 !important;
    font-weight: 700 !important;
}}

.web2x3-root h4 {{
    font-size: {font_size * 1.0:.2f}px !important;
    margin: 0.8em 0 0.3em 0 !important;
    font-weight: 700 !important;
}}

.web2x3-root a {{
    color: #000000 !important;
    border-bottom: none !important;
    text-decoration: underline !important;
    text-decoration-color: #777 !important;
    text-decoration-thickness: 0.75px !important;
    text-underline-offset: 2px !important;
}}

.web2x3-root details {{
    margin: 0.7em 0 !important;
    padding: 0.25em 0 0.25em 0.7em !important;
    border-left: 2px solid #888 !important;
}}

.web2x3-root details > summary {{
    font-family: -apple-system, "Helvetica Neue", sans-serif !important;
    font-size: {font_size * 0.96:.2f}px !important;
    font-weight: 700 !important;
    margin-bottom: 0.35em !important;
    list-style: none !important;
    break-after: avoid !important;
}}

.web2x3-root details > summary::-webkit-details-marker {{
    display: none !important;
}}

.web2x3-root a.footnote-backref,
.web2x3-root a[href^="#fnref"] {{
    display: none !important;
}}

.web2x3-root blockquote {{
    margin: 0.7em 0 !important;
    padding: 0.25em 0 0.25em 0.8em !important;
    border-left: 2.5px solid #444 !important;
    color: #111 !important;
    background: transparent !important;
}}

.web2x3-root code {{
    font-family: "SF Mono", "Menlo", "Consolas", monospace !important;
    font-size: {font_size * 0.82:.2f}px !important;
    background: #eeeeee !important;
    color: #000000 !important;
    padding: 0.08em 0.25em !important;
    border-radius: 2px !important;
}}

.web2x3-root pre {{
    font-family: "SF Mono", "Menlo", "Consolas", monospace !important;
    font-size: {font_size * 0.74:.2f}px !important;
    line-height: 1.34 !important;
    background: #f2f2f2 !important;
    color: #000000 !important;
    border: 1px solid #999 !important;
    padding: 0.55em 0.65em !important;
    margin: 0.65em 0 !important;
    white-space: pre-wrap !important;
    overflow-wrap: anywhere !important;
    word-break: break-word !important;
    overflow-x: visible !important;
}}

.web2x3-root pre code {{
    background: transparent !important;
    padding: 0 !important;
    font-size: inherit !important;
}}

.web2x3-root img, .web2x3-root svg, .web2x3-root canvas {{
    max-width: 100% !important;
    height: auto !important;
    break-inside: avoid !important;
    page-break-inside: avoid !important;
}}

.web2x3-root figure {{
    margin: 0.75em 0 !important;
    padding: 0 !important;
    break-inside: avoid !important;
    page-break-inside: avoid !important;
}}

.web2x3-root figcaption {{
    font-family: -apple-system, "Helvetica Neue", sans-serif !important;
    font-size: {font_size * 0.82:.2f}px !important;
    color: #333 !important;
    line-height: 1.32 !important;
    margin-top: 0.3em !important;
}}

.web2x3-root .katex-display,
.web2x3-root mjx-container[display="true"],
.web2x3-root .MathJax_Display {{
    margin: 0.65em 0 !important;
    padding: 0.1em 0 !important;
    overflow: visible !important;
    break-inside: avoid !important;
    page-break-inside: avoid !important;
    color: #000000 !important;
}}

.web2x3-root .katex, .web2x3-root mjx-container {{
    color: #000000 !important;
}}

.web2x3-root table {{
    border-collapse: collapse !important;
    width: auto !important;
    max-width: 100% !important;
    margin: 0.7em 0 !important;
    font-size: {font_size * 0.82:.2f}px !important;
    break-inside: avoid !important;
}}

.web2x3-root th, .web2x3-root td {{
    border: 1px solid #666 !important;
    padding: 0.25em 0.4em !important;
    color: #000000 !important;
    background: #ffffff !important;
}}

.web2x3-root th {{
    background: #e8e8e8 !important;
    font-weight: 700 !important;
}}

.web2x3-root hr {{
    border: none !important;
    border-top: 1px solid #888 !important;
    margin: 0.9em 0 !important;
}}

.web2x3-hide {{
    display: none !important;
}}

.web2x3-ancestor {{
    display: block !important;
    width: 100% !important;
    max-width: 100% !important;
    margin: 0 !important;
    padding: 0 !important;
    border: 0 !important;
    background: #ffffff !important;
    position: static !important;
    overflow: visible !important;
    grid-template-columns: 1fr !important;
}}
"""

    return f"""
(async () => {{
    const RAW_MODE = {json.dumps(raw_mode)};
    const CONTENT_WIDTH = {content_width:.2f};
    const EINK_CSS = {json.dumps(eink_css)};

    // Wait for MathJax if present
    if (window.MathJax && window.MathJax.startup && window.MathJax.startup.promise) {{
        try {{ await window.MathJax.startup.promise; }} catch (e) {{}}
    }}
    if (document.fonts && document.fonts.ready) {{
        try {{ await document.fonts.ready; }} catch (e) {{}}
    }}

    // Wait for visible images
    const imgs = Array.from(document.images || []);
    await Promise.all(imgs.map(img => {{
        if (img.complete) return Promise.resolve();
        return new Promise(resolve => {{
            const t = setTimeout(resolve, 4000);
            img.addEventListener('load', () => {{ clearTimeout(t); resolve(); }}, {{ once: true }});
            img.addEventListener('error', () => {{ clearTimeout(t); resolve(); }}, {{ once: true }});
        }});
    }}));

    // Extract metadata before DOM edits
    const pickMeta = (sel) => {{
        const el = document.querySelector(sel);
        return el ? (el.getAttribute('content') || el.textContent || '').trim() : '';
    }};
    const h1Text = (document.querySelector('article h1, main h1, h1')?.textContent || '').trim();
    const title = h1Text || pickMeta('meta[property="og:title"]') || (document.title || '').trim() || location.hostname;
    const author = pickMeta('meta[name="author"]')
        || pickMeta('meta[property="article:author"]')
        || (document.querySelector('[rel="author"], .author, .byline')?.textContent || '').trim()
        || location.hostname;

    // Convert <canvas> elements to <img> so charts/plots always print reliably
    for (const canvas of Array.from(document.querySelectorAll('canvas'))) {{
        try {{
            if (canvas.width > 0 && canvas.height > 0) {{
                const img = document.createElement('img');
                img.src = canvas.toDataURL('image/png');
                img.style.maxWidth = '100%';
                img.style.height = 'auto';
                img.className = canvas.className;
                canvas.replaceWith(img);
            }}
        }} catch (e) {{}}
    }}

    // Pick main content root
    let root = document.body;
    if (!RAW_MODE) {{
        const candidates = [
            'article',
            'main article',
            'main',
            '[role="main"]',
            '.post-content',
            '.entry-content',
            '.article-content',
            '.post',
            '.prose',
        ];
        for (const sel of candidates) {{
            const els = Array.from(document.querySelectorAll(sel));
            const best = els.find(el => (el.innerText || '').trim().length > 400);
            if (best) {{
                root = best;
                break;
            }}
        }}

        // If <article> does not contain an <h1>, check if its parent/main has the post header right above it
        if (root !== document.body && !root.querySelector('h1')) {{
            let parent = root.parentElement;
            while (parent && parent !== document.body) {{
                if (parent.querySelector('h1') && (parent.innerText || '').length < (root.innerText || '').length * 1.45) {{
                    root = parent;
                    break;
                }}
                parent = parent.parentElement;
            }}
        }}

        // Hide everything outside root by hiding ancestor siblings (preserves CSS cascade!)
        let cur = root;
        while (cur && cur !== document.body) {{
            const parent = cur.parentElement;
            if (!parent) break;
            parent.classList.add('web2x3-ancestor');
            for (const sib of Array.from(parent.children)) {{
                if (sib !== cur && sib.tagName !== 'STYLE' && sib.tagName !== 'LINK') {{
                    sib.classList.add('web2x3-hide');
                }}
            }}
            cur = parent;
        }}

        // Hide common non-content widgets inside root (but keep interactive diagram controls if inside figure? Hide nav/toc/comments/share)
        const junkSelectors = [
            'nav',
            'aside',
            '.toc', '#toc', '.table-of-contents', '[class*="toc-"]',
            '.comments', '#comments', '.disqus',
            '.share', '.share-buttons', '.social-links',
            '.newsletter', '.subscribe',
            '.cookie-banner', '.back-to-top',
            'button.copy', '.copy-code', '.copy-button', '[aria-label*="Copy"]',
            'header nav', 'footer nav',
        ];
        for (const sel of junkSelectors) {{
            for (const el of Array.from(root.querySelectorAll(sel))) {{
                el.classList.add('web2x3-hide');
            }}
        }}

        // Hide site-level <footer> inside main/body unless it looks like footnotes
        for (const ft of Array.from(root.querySelectorAll('footer'))) {{
            const txt = (ft.innerText || '').toLowerCase();
            if (!txt.includes('footnote') && txt.length < 400) {{
                ft.classList.add('web2x3-hide');
            }}
        }}

        // Expand <details> asides so collapsed proofs/notes are readable offline,
        // while hiding pure Table-of-Contents <details> (covered by native XTCH chapters)
        for (const det of Array.from(root.querySelectorAll('details'))) {{
            const sum = det.querySelector(':scope > summary');
            const sumTxt = (sum ? sum.textContent : '').replace(/\\s+/g, ' ').trim().toLowerCase();
            if (sumTxt === 'contents' || sumTxt === 'table of contents' || sumTxt === 'toc') {{
                det.classList.add('web2x3-hide');
            }} else {{
                det.open = true;
            }}
        }}
    }}

    root.classList.add('web2x3-root');

    // Inject e-ink stylesheet
    const styleEl = document.createElement('style');
    styleEl.textContent = EINK_CSS;
    document.head.appendChild(styleEl);

    // Strip inline fixed widths / dark backgrounds on descendants inside root (skipping SVG internals & KaTeX)
    for (const el of Array.from(root.querySelectorAll('*'))) {{
        if (el.closest('svg') || el.tagName === 'svg' || el.closest('.katex') || el.closest('mjx-container')) continue;
        const st = el.style;
        if (st) {{
            if (st.maxWidth && st.maxWidth !== '100%') st.maxWidth = '100%';
            if (st.position === 'fixed' || st.position === 'sticky') st.position = 'static';
        }}
    }}

    // Force layout reflow
    void document.body.offsetHeight;

    // Fit overflowing math, SVGs, tables, and wide blocks cleanly to CONTENT_WIDTH using CSS zoom
    const fitSelectors = [
        '.katex-display',
        'mjx-container[display="true"]',
        '.MathJax_Display',
        'table',
        'svg',
    ];
    for (const sel of fitSelectors) {{
        for (const el of Array.from(root.querySelectorAll(sel))) {{
            if (el.closest('.web2x3-hide')) continue;
            if (el.tagName.toLowerCase() === 'svg' && el.closest('.katex, mjx-container')) continue;
            // For katex-display, measure inner .katex element if present
            const inner = el.classList?.contains('katex-display') ? (el.querySelector('.katex') || el) : el;
            const rect = inner.getBoundingClientRect();
            const measured = Math.max(rect.width, inner.scrollWidth || 0);
            if (measured > CONTENT_WIDTH + 2) {{
                const ratio = Math.max(0.42, (CONTENT_WIDTH - 4) / measured);
                el.style.zoom = ratio.toFixed(4);
            }}
        }}
    }}

    // Also keep SVG stroke/text readable on white if an SVG used white/light colors for dark mode
    for (const svg of Array.from(root.querySelectorAll('svg'))) {{
        if (svg.closest('.katex, mjx-container')) continue;
        const viewBox = svg.getAttribute('viewBox');
        if (!viewBox && svg.getAttribute('width') && svg.getAttribute('height')) {{
            const w = parseFloat(svg.getAttribute('width'));
            const h = parseFloat(svg.getAttribute('height'));
            if (w > 0 && h > 0) {{
                svg.setAttribute('viewBox', `0 0 ${{w}} ${{h}}`);
            }}
        }}
    }}

    // Collect headings for XTCH chapter table of contents
    const headings = [];
    for (const h of Array.from(root.querySelectorAll('h1, h2'))) {{
        if (h.closest('.web2x3-hide')) continue;
        const text = (h.innerText || h.textContent || '').replace(/\\s+/g, ' ').trim();
        if (text && text.length >= 2) {{
            headings.push(text);
        }}
    }}

    // Give browser one frame to settle
    await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));

    return {{
        title,
        author,
        publisher: location.hostname,
        headings,
    }};
}})()
"""


def _normalize_text(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip().lower()


def _match_chapters(headings: List[str], page_texts: List[str]) -> List[Chapter]:
    """Match extracted headings to 0-based page numbers in the rendered PDF."""
    if not headings or not page_texts:
        return []

    norm_pages = [_normalize_text(t) for t in page_texts]
    matched: List[Tuple[str, int]] = []
    search_from = 0

    for h in headings:
        nh = _normalize_text(h)
        if not nh:
            continue
        # Strip leading section numbers or trailing anchor symbols (#, ¶)
        clean_h = re.sub(r"[¶#§]+$", "", nh).strip()
        if len(clean_h) < 2:
            continue
        needle = clean_h[:48]
        found_idx = None
        for idx in range(search_from, len(norm_pages)):
            if needle in norm_pages[idx]:
                found_idx = idx
                break
        if found_idx is not None:
            # Avoid duplicate entries on the same page with identical title
            if not matched or matched[-1][0] != h:
                matched.append((re.sub(r"[¶#]+$", "", h).strip(), found_idx))
                search_from = found_idx

    if not matched:
        return []

    total_pages = len(page_texts)
    chapters: List[Chapter] = []
    for i, (name, start_p) in enumerate(matched):
        if i + 1 < len(matched):
            next_start = matched[i + 1][1]
            end_p = max(start_p, next_start - 1)
        else:
            end_p = total_pages - 1
        chapters.append(Chapter(name=name, start_page=start_p, end_page=end_p))
    return chapters


async def _render_pdf_via_chrome(
    url: str,
    width: int,
    height: int,
    scale: float,
    font_size: float,
    margin_x: float,
    margin_y: float,
    raw_mode: bool,
    page_numbers: bool,
    wait_seconds: float,
    chrome_path: Optional[str],
) -> Tuple[bytes, Dict[str, Any]]:
    chrome_bin = find_chrome(chrome_path)
    css_width = width / scale
    css_height = height / scale
    paper_w_in = css_width / 96.0
    paper_h_in = css_height / 96.0

    with tempfile.TemporaryDirectory(prefix="web2x3-chrome-") as tmp_profile:
        cmd = [
            chrome_bin,
            "--headless=new",
            "--disable-gpu",
            "--no-sandbox",
            "--disable-extensions",
            "--disable-background-networking",
            "--hide-scrollbars",
            "--force-color-profile=srgb",
            "--remote-debugging-port=0",
            f"--user-data-dir={tmp_profile}",
            f"--window-size={int(round(css_width))},{int(round(css_height))}",
            "about:blank",
        ]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            # Wait for DevTools listening URL on stderr
            ws_browser_url = None
            assert proc.stderr is not None
            deadline = asyncio.get_running_loop().time() + 15.0
            stderr_lines: List[str] = []
            while asyncio.get_running_loop().time() < deadline:
                line_bytes = await asyncio.wait_for(proc.stderr.readline(), timeout=15.0)
                if not line_bytes:
                    break
                line = line_bytes.decode("utf-8", errors="replace").strip()
                stderr_lines.append(line)
                m = re.search(r"DevTools listening on (ws://\S+)", line)
                if m:
                    ws_browser_url = m.group(1)
                    break

            if not ws_browser_url:
                raise RuntimeError(
                    "Chrome failed to start DevTools server:\n" + "\n".join(stderr_lines[-10:])
                )

            # Query /json/list to get the page target WebSocket URL
            parsed = urllib.parse.urlparse(ws_browser_url)
            list_url = f"http://{parsed.hostname}:{parsed.port}/json/list"
            with urllib.request.urlopen(list_url, timeout=5) as resp:
                targets = json.loads(resp.read().decode("utf-8"))
            page_target = next((t for t in targets if t.get("type") == "page"), None)
            if not page_target or "webSocketDebuggerUrl" not in page_target:
                raise RuntimeError(f"No Chrome page target found: {targets}")

            page_ws_url = page_target["webSocketDebuggerUrl"]
            async with websockets.connect(page_ws_url, max_size=128 * 1024 * 1024) as ws:
                cdp = CDPClient(ws)
                try:
                    await cdp.call("Page.enable")
                    await cdp.call("Runtime.enable")
                    await cdp.call(
                        "Emulation.setDeviceMetricsOverride",
                        {
                            "width": int(round(css_width)),
                            "height": int(round(css_height)),
                            "deviceScaleFactor": 2,
                            "mobile": True,
                        },
                    )
                    # Force light color scheme (important for blogs with dark-mode media queries!)
                    await cdp.call(
                        "Emulation.setEmulatedMedia",
                        {
                            "media": "screen",
                            "features": [
                                {"name": "prefers-color-scheme", "value": "light"},
                                {"name": "prefers-reduced-motion", "value": "reduce"},
                            ],
                        },
                    )

                    load_fut = cdp.wait_for_event("Page.loadEventFired")
                    nav_res = await cdp.call("Page.navigate", {"url": url}, timeout=45.0)
                    if "errorText" in nav_res:
                        raise RuntimeError(f"Navigation failed for {url}: {nav_res['errorText']}")

                    await asyncio.wait_for(load_fut, timeout=45.0)
                    if wait_seconds > 0:
                        await asyncio.sleep(wait_seconds)

                    prep_js = _build_prep_js(
                        css_width=css_width,
                        css_height=css_height,
                        paper_w_in=paper_w_in,
                        paper_h_in=paper_h_in,
                        font_size=font_size,
                        margin_x=margin_x,
                        margin_y=margin_y,
                        raw_mode=raw_mode,
                        page_numbers=page_numbers,
                    )
                    meta = await cdp.evaluate(prep_js, await_promise=True, timeout=30.0)

                    # Switch to print media emulation briefly? No, Page.printToPDF uses print media automatically.
                    pdf_res = await cdp.call(
                        "Page.printToPDF",
                        {
                            "landscape": False,
                            "displayHeaderFooter": False,
                            "printBackground": True,
                            "scale": 1.0,
                            "paperWidth": paper_w_in,
                            "paperHeight": paper_h_in,
                            "marginTop": 0,
                            "marginBottom": 0,
                            "marginLeft": 0,
                            "marginRight": 0,
                            "preferCSSPageSize": True,
                        },
                        timeout=60.0,
                    )
                    pdf_bytes = base64.b64decode(pdf_res["data"])
                    return pdf_bytes, meta or {}
                finally:
                    await cdp.close()
        finally:
            if proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=3.0)
                except asyncio.TimeoutError:
                    proc.kill()


def rasterize_pdf(
    pdf_bytes: bytes,
    width: int,
    height: int,
    supersample: int = 2,
) -> Tuple[List[Image.Image], List[str]]:
    """Rasterize PDF pages to exact (width, height) grayscale PIL Images + extract page texts."""
    doc = pdfium.PdfDocument(pdf_bytes)
    pages: List[Image.Image] = []
    texts: List[str] = []

    try:
        for i in range(len(doc)):
            page = doc[i]
            pw, ph = page.get_size()  # in PDF points (72 pt/in)
            # Compute render scale so rendered image is supersample * (width, height)
            target_w = width * supersample
            scale_factor = target_w / pw
            bitmap = page.render(scale=scale_factor, may_draw_forms=True)
            pil_img = bitmap.to_pil().convert("L")
            if pil_img.size != (width, height):
                pil_img = pil_img.resize((width, height), Image.Resampling.LANCZOS)
            pages.append(pil_img)

            textpage = page.get_textpage()
            texts.append(textpage.get_text_range() or "")
            textpage.close()
            page.close()
    finally:
        doc.close()

    return pages, texts


def render_url_to_pages(
    url: str,
    width: int = 528,
    height: int = 792,
    scale: float = 1.5,
    font_size: float = 14.5,
    margin_x: float = 14.0,
    margin_y: float = 14.0,
    raw_mode: bool = False,
    page_numbers: bool = False,
    wait_seconds: float = 2.0,
    chrome_path: Optional[str] = None,
) -> RenderResult:
    """Snapshot a URL into exact-sized grayscale PIL pages, metadata, and chapter TOC."""
    pdf_bytes, meta_dict = asyncio.run(
        _render_pdf_via_chrome(
            url=url,
            width=width,
            height=height,
            scale=scale,
            font_size=font_size,
            margin_x=margin_x,
            margin_y=margin_y,
            raw_mode=raw_mode,
            page_numbers=page_numbers,
            wait_seconds=wait_seconds,
            chrome_path=chrome_path,
        )
    )
    pages, page_texts = rasterize_pdf(pdf_bytes, width=width, height=height, supersample=2)

    parsed_url = urllib.parse.urlparse(url)
    title = str(meta_dict.get("title") or parsed_url.path.strip("/") or parsed_url.netloc).strip()
    author = str(meta_dict.get("author") or parsed_url.netloc).strip()
    publisher = str(meta_dict.get("publisher") or parsed_url.netloc).strip()
    headings = list(meta_dict.get("headings") or [])

    metadata = BookMetadata(
        title=title,
        author=author,
        publisher=publisher,
        language="en-US",
        cover_page=0,
    )
    chapters = _match_chapters(headings, page_texts)

    return RenderResult(
        pages=pages,
        metadata=metadata,
        chapters=chapters,
        pdf_bytes=pdf_bytes,
    )
