"""Upload files to an Xteink reader running CrossPoint firmware."""

from __future__ import annotations

import asyncio
import json
import mimetypes
import socket
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import websockets

DEFAULT_WS_PORT = 81
DEFAULT_CHUNK_SIZE = 8192


def normalize_remote_dir(remote_dir: str) -> str:
    d = "/" + remote_dir.strip("/")
    return d


def resolve_host(host: str, timeout: float = 6.0) -> str:
    """Resolve host (including .local mDNS) to IPv4 address for reliable multi-request use."""
    prev_timeout = socket.getdefaulttimeout()
    socket.setdefaulttimeout(timeout)
    try:
        infos = socket.getaddrinfo(host, 80, socket.AF_INET, socket.SOCK_STREAM)
        if infos:
            return infos[0][4][0]
    except OSError:
        return host
    finally:
        socket.setdefaulttimeout(prev_timeout)
    return host


def get_status(host: str, timeout: float = 6.0) -> Dict[str, Any]:
    ip = resolve_host(host, timeout=timeout)
    url = f"http://{ip}/api/status"
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def list_files(host: str, remote_dir: str = "/", timeout: float = 6.0) -> List[Dict[str, Any]]:
    ip = resolve_host(host, timeout=timeout)
    q = urllib.parse.quote(normalize_remote_dir(remote_dir))
    url = f"http://{ip}/api/files?path={q}"
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


async def _upload_ws(
    ip: str,
    file_path: Path,
    remote_dir: str,
    remote_name: str,
    ws_port: int = DEFAULT_WS_PORT,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    on_progress: Optional[Callable[[int, int], None]] = None,
) -> None:
    data = file_path.read_bytes()
    total = len(data)
    rdir = normalize_remote_dir(remote_dir)
    ws_url = f"ws://{ip}:{ws_port}/"

    async with websockets.connect(
        ws_url,
        open_timeout=8.0,
        close_timeout=5.0,
        ping_interval=None,
        max_size=1024 * 1024,
    ) as ws:
        await ws.send(f"START:{remote_name}:{total}:{rdir}")

        # Wait for READY
        while True:
            msg = await asyncio.wait_for(ws.recv(), timeout=15.0)
            if isinstance(msg, bytes):
                msg = msg.decode("utf-8", errors="replace")
            if msg == "READY":
                break
            if msg.startswith("ERROR:"):
                raise RuntimeError(f"CrossPoint rejected upload: {msg[6:]}")

        await asyncio.sleep(0.05)

        done_event = asyncio.Event()
        err_holder: List[str] = []

        async def _reader() -> None:
            try:
                async for msg in ws:
                    if isinstance(msg, bytes):
                        msg = msg.decode("utf-8", errors="replace")
                    if msg == "DONE":
                        done_event.set()
                        return
                    if msg.startswith("ERROR:"):
                        err_holder.append(msg[6:])
                        done_event.set()
                        return
                    if msg.startswith("PROGRESS:") and on_progress:
                        parts = msg.split(":")
                        if len(parts) >= 3:
                            try:
                                on_progress(int(parts[1]), int(parts[2]))
                            except ValueError:
                                pass
            except Exception as exc:
                if not done_event.is_set():
                    err_holder.append(str(exc))
                    done_event.set()

        reader_task = asyncio.create_task(_reader())
        try:
            offset = 0
            while offset < total:
                if done_event.is_set():
                    break
                end = min(offset + chunk_size, total)
                await ws.send(data[offset:end])
                offset = end
                if on_progress:
                    on_progress(offset, total)
                # Tiny yield so ESP32 can flush to SD card without exhausting heap
                await asyncio.sleep(0.002)

            await asyncio.wait_for(done_event.wait(), timeout=30.0)
            if err_holder:
                raise RuntimeError(f"CrossPoint upload error: {err_holder[0]}")
        finally:
            reader_task.cancel()
            try:
                await reader_task
            except asyncio.CancelledError:
                pass


def _upload_http(
    ip: str,
    file_path: Path,
    remote_dir: str,
    remote_name: str,
    timeout: float = 60.0,
) -> None:
    rdir = normalize_remote_dir(remote_dir)
    boundary = f"----web2x3{uuid.uuid4().hex}"
    ctype = mimetypes.guess_type(remote_name)[0] or "application/octet-stream"
    file_bytes = file_path.read_bytes()

    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{remote_name}"\r\n'
        f"Content-Type: {ctype}\r\n\r\n"
    ).encode("utf-8") + file_bytes + f"\r\n--{boundary}--\r\n".encode("utf-8")

    url = f"http://{ip}/upload?path={urllib.parse.quote(rdir)}"
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Content-Length": str(len(body)),
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        if resp.status != 200:
            raise RuntimeError(f"HTTP upload failed: {resp.status} {resp.read().decode('utf-8', 'replace')}")


def upload_file(
    host: str,
    file_path: Path,
    remote_dir: str = "/Web",
    remote_name: Optional[str] = None,
    prefer_ws: bool = True,
    on_progress: Optional[Callable[[int, int], None]] = None,
) -> str:
    """Upload file_path to CrossPoint under remote_dir. Returns method used ('ws' or 'http')."""
    ip = resolve_host(host)
    name = remote_name or file_path.name
    if prefer_ws:
        try:
            asyncio.run(
                _upload_ws(
                    ip=ip,
                    file_path=file_path,
                    remote_dir=remote_dir,
                    remote_name=name,
                    on_progress=on_progress,
                )
            )
            return "ws"
        except Exception:
            # Fall back to HTTP POST /upload
            _upload_http(ip=ip, file_path=file_path, remote_dir=remote_dir, remote_name=name)
            return "http"
    else:
        _upload_http(ip=ip, file_path=file_path, remote_dir=remote_dir, remote_name=name)
        return "http"
