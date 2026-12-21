#!/usr/bin/env python3
"""Read the text in listing photos with PaddleOCR, so the identifier can use
what a drive's label says ("WD85PURZ", "8TB") when the title doesn't.

Optional: everything here does nothing unless PaddleOCR is installed (see
README, "Text in photos"). Each photo is read once; the text is cached in
~/.mpbridge-photos.json by listing ID, so a listing is never read twice.

    reader = PhotoReader()                  # None-safe: check reader.available
    reader.apply(result, wait=True)         # read now (the client)
    reader.apply(result, wait=False)        # queue, fill in on a later call (the demo)

apply() puts "photo_text" (the lines read, in label order) on each listing it has
text for, then call identify.add_products(result) again to use it.

Only the main photo is available (a 403x403 thumbnail from the connector), and
only listings the identifier is unsure about, or drives, are read.
"""

from __future__ import annotations

import importlib.util
import json
import os
import queue
import re
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from typing import Callable

CACHE_PATH = Path.home() / ".mpbridge-photos.json"
IMAGE_RE = re.compile(r"^https://[a-z0-9.-]+\.fbcdn\.net/")
MIN_SCORE = 0.7          # OCR lines below this confidence are mostly noise
MAX_IMAGE_BYTES = 5_000_000
MAX_LINES = 80
# The faster "mobile" PaddleOCR models: about twice as quick as the default on a
# CPU and as good on these small photos.
MODELS = {"mobile": {"text_detection_model_name": "PP-OCRv5_mobile_det",
                     "text_recognition_model_name": "en_PP-OCRv5_mobile_rec"},
          "default": {}}

Engine = Callable[[bytes], list]  # image bytes -> [(text, score), ...]


def paddle_installed() -> bool:
    return importlib.util.find_spec("paddleocr") is not None


def paddle_engine(models: str = "mobile") -> Engine:
    """PaddleOCR, loaded once (a few seconds; the first run downloads its models)."""
    os.environ.setdefault("PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK", "True")
    import cv2
    import numpy as np
    from paddleocr import PaddleOCR

    # enable_mkldnn=False: Paddle 3.x's oneDNN path fails on Windows CPUs.
    ocr = PaddleOCR(lang="en", use_doc_orientation_classify=False, use_doc_unwarping=False,
                    use_textline_orientation=True, enable_mkldnn=False, **MODELS[models])

    def run(data: bytes) -> list:
        img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
        if img is None:
            return []
        res = ocr.predict(img)[0]
        return [(str(t), float(s)) for t, s in zip(res["rec_texts"], res["rec_scores"])]

    return run


def wants_photo(listing: dict) -> bool:
    """Drives, and listings the identifier couldn't pin down. Not vehicles, computers or parts of them."""
    p = listing.get("product")
    if not isinstance(p, dict) or not isinstance(listing.get("image_url"), str):
        return False
    if p.get("kind") in ("vehicle", "vehicle_part", "accessory") or p.get("category") in ("computer", "component"):
        return False
    return p.get("category") == "storage" or p.get("confidence") in ("none", "low")


def _photo_key(listing: dict) -> str | None:
    """Listing ID plus the photo's file name, so a changed photo is read again."""
    lid = re.sub(r"\D", "", str(listing.get("listing_id") or ""))
    m = re.search(r"/([^/?]+)\?", str(listing.get("image_url") or ""))
    return f"{lid}:{m.group(1)}" if lid and m else None


class PhotoReader:
    def __init__(self, cache_path: Path | None = CACHE_PATH, engine: Engine | None = None,
                 models: str = "mobile", log: Callable[[str], None] | None = None):
        self.cache_path = cache_path
        self._engine = engine
        self._models = models
        self._log = log or (lambda msg: None)
        self.available = engine is not None or paddle_installed()
        self._lock = threading.Lock()          # the cache
        self._ocr_lock = threading.Lock()      # PaddleOCR isn't thread-safe
        self._queue: queue.Queue = queue.Queue()
        self._pending: set[str] = set()
        self._worker: threading.Thread | None = None
        self._cache: dict = {}
        if cache_path and cache_path.exists():
            try:
                loaded = json.loads(cache_path.read_text(encoding="utf-8"))
                self._cache = loaded if isinstance(loaded, dict) else {}
            except (OSError, ValueError):
                self._cache = {}

    # ---------------------------------------------------------------- reading

    def _ocr(self, data: bytes) -> list:
        with self._ocr_lock:
            if self._engine is None:
                self._log("loading PaddleOCR…")
                self._engine = paddle_engine(self._models)
            return self._engine(data)

    def read(self, listing: dict) -> list[str]:
        """Download the photo and read it now. Errors are cached as no text."""
        key = _photo_key(listing)
        url = listing.get("image_url")
        lines, error = [], None
        try:
            if not (key and isinstance(url, str) and IMAGE_RE.match(url)):
                raise ValueError("no usable photo link")
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = resp.read(MAX_IMAGE_BYTES + 1)
            if len(data) > MAX_IMAGE_BYTES:
                raise ValueError("photo too large")
            started = time.time()
            found = self._ocr(data)
            lines = [t.strip() for t, s in found if s >= MIN_SCORE and t.strip()][:MAX_LINES]
            self._log(f"read photo of {str(listing.get('title'))[:40]!r}: {len(lines)} lines, "
                      f"{time.time() - started:.1f}s")
        except Exception as err:  # a bad photo must never break a search
            error = f"{type(err).__name__}: {err}"[:200]
        if key:
            entry = {"lines": lines, "at": int(time.time())}
            if error:
                entry["error"] = error
            with self._lock:
                self._cache[key] = entry
                self._save()
        return lines

    def _save(self) -> None:
        if not self.cache_path:
            return
        try:
            fd, tmp = tempfile.mkstemp(dir=self.cache_path.parent, prefix=".mpbridge-photos-")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self._cache, f, ensure_ascii=False)
            os.replace(tmp, self.cache_path)
        except OSError:
            pass

    def _work(self) -> None:
        while True:
            listing = self._queue.get()
            try:
                self.read(listing)
            finally:
                with self._lock:
                    self._pending.discard(_photo_key(listing) or "")
                self._queue.task_done()

    def _enqueue(self, listing: dict, key: str) -> None:
        with self._lock:
            if key in self._pending:
                return
            self._pending.add(key)
            if self._worker is None:
                self._worker = threading.Thread(target=self._work, name="photo-reader", daemon=True)
                self._worker.start()
        self._queue.put(dict(listing))

    # ---------------------------------------------------------------- results

    def apply(self, result: object, wait: bool = False) -> dict:
        """Put cached photo text on the listings that want it; read the rest now
        (wait=True) or in the background. Returns {"read": n, "pending": n}."""
        listings = result.get("data") or result.get("listings") if isinstance(result, dict) else None
        counts = {"read": 0, "pending": 0}
        if not self.available:
            return counts
        for listing in listings if isinstance(listings, list) else []:
            if not isinstance(listing, dict) or not wants_photo(listing):
                continue
            key = _photo_key(listing)
            if not key:
                continue
            with self._lock:
                entry = self._cache.get(key)
            if entry is None and wait:
                self.read(listing)
                with self._lock:
                    entry = self._cache.get(key)
            if entry is None:
                self._enqueue(listing, key)
                counts["pending"] += 1
                continue
            counts["read"] += 1
            if entry.get("lines"):
                listing["photo_text"] = list(entry["lines"])
        return counts


def main(argv: list[str] | None = None) -> int:
    """Read the photos of a saved result and print what the identifier makes of them."""
    import argparse
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from identify import add_products

    p = argparse.ArgumentParser(description="Read the text in the photos of a saved mp-bridge result.")
    p.add_argument("file", help="JSON from mpbridge.py, or - for stdin")
    p.add_argument("--models", choices=sorted(MODELS), default="mobile")
    args = p.parse_args(argv)
    text = sys.stdin.read() if args.file == "-" else Path(args.file).read_text(encoding="utf-8-sig")
    result = json.loads(text)
    result = result.get("result", result) if isinstance(result, dict) and "status" in result else result
    reader = PhotoReader(models=args.models, log=lambda m: print(m, file=sys.stderr))
    if not reader.available:
        print("PaddleOCR isn't installed for this Python (see README, Text in photos).", file=sys.stderr)
        return 1
    add_products(result)
    reader.apply(result, wait=True)
    add_products(result)
    sys.stdout.reconfigure(encoding="utf-8")
    for listing in result.get("data") or []:
        prod = listing.get("product") or {}
        if listing.get("photo_text"):
            print(f"{str(listing.get('title'))[:50]:50} -> {prod.get('name')}  "
                  f"{prod.get('from_photo') or ''} {prod.get('mismatch') or ''}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
