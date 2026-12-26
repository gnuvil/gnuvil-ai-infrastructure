#!/usr/bin/env python3
"""Temporarily browse Studio output images over a loopback HTTP connection."""

import argparse
import html
import os
import shutil
import stat
from datetime import datetime, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo


SEOUL = ZoneInfo("Asia/Seoul")
IMAGE_TYPES = {
    ".avif": "image/avif",
    ".bmp": "image/bmp",
    ".gif": "image/gif",
    ".jpeg": "image/jpeg",
    ".jpg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}


def raise_scan_error(error):
    raise error


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directories", nargs="*", type=Path, help="image directories to scan recursively")
    parser.add_argument("--all-dates", action="store_true", help="include images modified today")
    parser.add_argument("--port", type=int, default=8191)
    args = parser.parse_args()

    requested = args.directories or [Path("/srv/ai-data/outputs/studio")]
    directories = list(dict.fromkeys(path.resolve() for path in requested))
    today = datetime.now(SEOUL).date()
    cutoff = float("inf") if args.all_dates else datetime.combine(today, time.min, SEOUL).timestamp()
    images = []
    try:
        for directory in directories:
            for folder, _, names in os.walk(directory, onerror=raise_scan_error):
                for name in names:
                    path = Path(folder) / name
                    if path.suffix.lower() not in IMAGE_TYPES:
                        continue
                    try:
                        info = path.lstat()
                    except FileNotFoundError:
                        continue
                    if stat.S_ISREG(info.st_mode) and info.st_mtime < cutoff:
                        images.append((info.st_mtime, directory, path))
    except OSError as exc:
        parser.error(str(exc))
    images.sort(reverse=True)

    cards = []
    for index, (modified, directory, path) in enumerate(images):
        caption = html.escape(f"{directory.name}/{path.relative_to(directory)}")
        timestamp = datetime.fromtimestamp(modified, SEOUL).strftime("%Y-%m-%d %H:%M")
        cards.append(
            f'<figure><a href="/image/{index}"><img src="/image/{index}" loading="lazy" alt="{caption}"></a>'
            f'<figcaption>{caption}<br>{timestamp}</figcaption></figure>'
        )
    listing = "\n".join(cards) or "<p>해당하는 이미지가 없습니다.</p>"
    date_filter = "모든 날짜" if args.all_dates else f"{today} 이전 · 파일 수정 시각 기준 (한국 시간)"
    page = f"""<!doctype html>
<html lang="ko"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Studio 이전 이미지</title>
<style>
body {{ background:#15171c;color:#f5f5f5;font:16px system-ui,sans-serif;margin:24px }}
main {{ display:grid;grid-template-columns:repeat(auto-fill,minmax(min(100%,180px),1fr));gap:16px }}
figure {{ margin:0;min-width:0 }}
img {{ width:100%;aspect-ratio:1;object-fit:contain;background:#22252d;display:block }}
figcaption {{ font-size:0.85rem;overflow-wrap:anywhere;margin-top:5px }}
</style>
<h1>Studio 이전 이미지</h1>
<p>{date_filter} · {len(images)}개</p>
<main>{listing}</main></html>""".encode("utf-8")

    class Handler(BaseHTTPRequestHandler):
        def send_content(self, content_type, size):
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(size))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()

        def do_GET(self):
            if self.path == "/":
                self.send_content("text/html; charset=utf-8", len(page))
                self.wfile.write(page)
                return

            prefix, _, index = self.path.rpartition("/")
            if prefix != "/image" or not index.isascii() or not index.isdecimal() or len(index) > 10:
                self.send_error(404)
                return
            if int(index) >= len(images):
                self.send_error(404)
                return

            _, directory, path = images[int(index)]
            try:
                if not path.parent.resolve().is_relative_to(directory):
                    self.send_error(404)
                    return
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            except OSError:
                self.send_error(404)
                return
            with os.fdopen(fd, "rb") as image:
                info = os.fstat(image.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_mtime >= cutoff:
                    self.send_error(404)
                    return
                self.send_content(IMAGE_TYPES[path.suffix.lower()], info.st_size)
                shutil.copyfileobj(image, self.wfile)

    with ThreadingHTTPServer(("127.0.0.1", args.port), Handler) as server:
        print(f"http://127.0.0.1:{server.server_port} · {len(images)}개 · 종료 Ctrl+C", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
