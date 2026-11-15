#!/usr/bin/env python3
# /// script
# requires-python = ">=3.9"
# dependencies = []
# ///
"""Archive one area of the Strava global heatmap into the shared archive.

    curl -fsSO https://strava.iliasamri.com/contribute.py
    python3 contribute.py --area 6/33/22 --name "Your name"

What happens:
  1. The area is reserved on the hub, so nobody downloads it twice.
  2. Tiles are downloaded on THIS computer with YOUR Strava cookie into --out.
     The cookie is only ever sent to Strava, never to the archive. You keep the tiles.
  3. The tiles are uploaded to the archive in tar chunks of about 200 MB.

Running the same command again resumes where it stopped.
Only the Python standard library is needed.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import struct
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
import zlib
from pathlib import Path

DEFAULT_HUB = "https://strava.iliasamri.com"
CHUNK_TARGET = 200 * 2**20
TILE_RE = re.compile(r"^(\d{1,2})/(\d{1,7})/(\d{1,7})\.png$")
STATE_FILE = ".contrib-state.json"
UPLOADED_FILE = ".contrib-uploaded.txt"


# ============================================================================ downloader
#
# This is the only part that talks to Strava. It is a STUB for now: it writes
# small placeholder PNGs so the whole pipeline can be tested end to end.
# Replace it with the real downloader. Contract:
#   * write every tile inside area (z, x, y) as out_dir/<zoom>/<x>/<y>.png
#   * skip tiles that already exist, so re-running resumes
#   * the cookie never leaves this function except towards Strava

def download_area(z: int, x: int, y: int, cookie: str | None, out_dir: Path) -> None:
    for dz in range(3):
        n = 2**dz
        for tx in range(x * n, (x + 1) * n):
            for ty in range(y * n, (y + 1) * n):
                path = out_dir / str(z + dz) / str(tx) / f"{ty}.png"
                if path.exists():
                    continue
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(_placeholder_png((tx * 37 + ty * 91 + dz * 53) % 256))


def _placeholder_png(shade: int) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes([0, 255, shade, 0]))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


# ============================================================================ hub client

class HubError(Exception):
    def __init__(self, status: int, detail: str, retry_after: int | None = None):
        super().__init__(f"{status}: {detail}")
        self.status, self.detail, self.retry_after = status, detail, retry_after


class Hub:
    def __init__(self, base: str):
        self.base = base.rstrip("/")

    def call(self, method: str, path: str, body: dict | None = None, token: str | None = None) -> dict:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        req.add_header("User-Agent", "strava-archive-contrib/1")
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as exc:
            try:
                detail = json.loads(exc.read()).get("detail", "")
            except Exception:
                detail = exc.reason
            retry = exc.headers.get("Retry-After")
            raise HubError(exc.code, str(detail), int(retry) if retry and retry.isdigit() else None) from None

    def call_retrying(self, *args, **kwargs) -> dict:
        """Retry while the inbox is full or the network/hub hiccups."""
        delay = 30
        while True:
            try:
                return self.call(*args, **kwargs)
            except HubError as exc:
                if exc.status not in (429, 502, 503, 504, 507):
                    raise
                wait = exc.retry_after or delay
                print(f"  hub busy ({exc.detail}), retrying in {wait}s")
            except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
                wait = delay
                print(f"  network error ({exc}), retrying in {wait}s")
            time.sleep(wait)
            delay = min(delay * 2, 600)


# ============================================================================ upload

class Progress:
    """File wrapper that prints upload progress while urllib streams it."""

    def __init__(self, f, total: int, label: str):
        self.f, self.total, self.label, self.sent, self.last = f, total, label, 0, 0.0

    def read(self, n: int = -1) -> bytes:
        data = self.f.read(n)
        if not data:
            return data
        self.sent += len(data)
        now = time.time()
        if now - self.last > 0.5 or self.sent == self.total:
            self.last = now
            print(f"\r  {self.label}: {self.sent / 2**20:7.1f} / {self.total / 2**20:.1f} MB", end="", flush=True)
        return data


def tiles_in(out_dir: Path, z: int, x: int, y: int) -> list[tuple[str, int]]:
    """All tiles under out_dir that lie inside the area, as (relative path, size)."""
    found = []
    for path in out_dir.rglob("*.png"):
        rel = path.relative_to(out_dir).as_posix()
        m = TILE_RE.match(rel)
        if not m:
            continue
        tz, tx, ty = map(int, m.groups())
        if tz < z or (tx >> (tz - z)) != x or (ty >> (tz - z)) != y:
            continue
        found.append((rel, path.stat().st_size))
    return sorted(found)


def plan_chunks(files: list[tuple[str, int]]) -> list[list[tuple[str, int]]]:
    chunks, current, size = [], [], 0
    for rel, n in files:
        cost = 512 + ((n + 511) // 512) * 512  # tar header + padded data
        if current and size + cost > CHUNK_TARGET:
            chunks.append(current)
            current, size = [], 0
        current.append((rel, n))
        size += cost
    if current:
        chunks.append(current)
    return chunks


def build_tar(out_dir: Path, files: list[tuple[str, int]], dest: Path) -> int:
    with tarfile.open(dest, "w", format=tarfile.USTAR_FORMAT) as tar:
        for rel, _ in files:
            path = out_dir / rel
            info = tarfile.TarInfo(rel)
            info.size = path.stat().st_size
            info.mtime = 0
            info.mode = 0o644
            with open(path, "rb") as f:
                tar.addfile(info, f)
    return dest.stat().st_size


def put(url: str, headers: dict, path: Path, size: int, label: str) -> None:
    for attempt in range(5):
        try:
            with open(path, "rb") as f:
                req = urllib.request.Request(url, data=Progress(f, size, label), method="PUT")
                for k, v in headers.items():
                    req.add_header(k, v)
                urllib.request.urlopen(req, timeout=900).close()
            print()
            return
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            print(f"\n  upload failed ({exc}), retry {attempt + 1}/5")
            time.sleep(10 * (attempt + 1))
    raise SystemExit("upload kept failing, run the same command again later to resume")


# ============================================================================ main

def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--area", required=True, help="area to archive, e.g. 6/33/22 (click it on the map)")
    p.add_argument("--name", help="name shown on the archive map (optional)")
    p.add_argument("--out", default="strava_tiles", help="where tiles are stored on your computer (default: ./strava_tiles)")
    p.add_argument("--cookie", default=os.environ.get("STRAVA_COOKIE"),
                   help="Strava cookie for the downloader (or set STRAVA_COOKIE). Never sent to the archive.")
    p.add_argument("--skip-download", action="store_true", help="only upload tiles already in --out")
    p.add_argument("--hub", default=os.environ.get("STRAVA_HUB", DEFAULT_HUB), help=argparse.SUPPRESS)
    args = p.parse_args()

    m = re.fullmatch(r"(\d{1,2})/(\d{1,7})/(\d{1,7})", args.area.strip())
    if not m:
        raise SystemExit("--area must look like 6/33/22")
    z, x, y = map(int, m.groups())
    area = f"{z}/{x}/{y}"
    hub = Hub(args.hub)
    out_dir = Path(args.out).expanduser().resolve()
    work_dir = out_dir / ".contrib" / area.replace("/", "_")
    work_dir.mkdir(parents=True, exist_ok=True)
    state_path, uploaded_path = work_dir / STATE_FILE, work_dir / UPLOADED_FILE

    # 1. reserve the area (or resume an existing reservation)
    state = json.loads(state_path.read_text()) if state_path.exists() else {}
    if state.get("hub") == hub.base:
        try:
            status = hub.call("GET", f"/api/jobs/{state['job_id']}", token=state["token"])["status"]
        except HubError:
            status = "unknown"
        if status != "active":
            print(f"Previous reservation is {status}, reserving {area} again.")
            state = {}
    if not state.get("job_id"):
        try:
            job = hub.call("POST", "/api/jobs", {"area": area, "name": args.name})
        except HubError as exc:
            raise SystemExit(f"Could not reserve {area}: {exc.detail}")
        state = {"hub": hub.base, "job_id": job["job_id"], "token": job["token"], "next_idx": 0}
        state_path.write_text(json.dumps(state))
        os.chmod(state_path, 0o600)
        print(f"Reserved {area} for {job['expires_in_hours']}h (renewed while uploading).")
    else:
        print(f"Resuming {area}.")
    job_id, token = state["job_id"], state["token"]

    # 2. download locally
    if not args.skip_download:
        print(f"Downloading tiles into {out_dir} ...")
        download_area(z, x, y, args.cookie, out_dir)

    # 3. upload whatever has not been uploaded yet
    done = set(uploaded_path.read_text().split()) if uploaded_path.exists() else set()
    todo = [f for f in tiles_in(out_dir, z, x, y) if f[0] not in done]
    chunks = plan_chunks(todo)
    print(f"{len(done)} tiles already uploaded, {len(todo)} to upload in {len(chunks)} chunk(s).")
    with tempfile.TemporaryDirectory(prefix="strava-contrib-") as tmp:
        for n, files in enumerate(chunks, 1):
            idx = state["next_idx"]
            tar_path = Path(tmp) / f"{idx:05d}.tar"
            size = build_tar(out_dir, files, tar_path)
            grant = hub.call_retrying("POST", f"/api/jobs/{job_id}/chunks", {"idx": idx, "size": size}, token=token)
            put(grant["url"], grant["headers"], tar_path, size, f"chunk {n}/{len(chunks)}")
            hub.call_retrying("POST", f"/api/jobs/{job_id}/chunks/{idx}/uploaded", {}, token=token)
            with open(uploaded_path, "a") as f:
                f.write("".join(rel + "\n" for rel, _ in files))
            state["next_idx"] = idx + 1
            state_path.write_text(json.dumps(state))
            tar_path.unlink()

    # 4. done
    if state["next_idx"] == 0:
        hub.call("POST", f"/api/jobs/{job_id}/abandon", {}, token=token)
        raise SystemExit("No tiles found for this area, reservation released.")
    result = hub.call("POST", f"/api/jobs/{job_id}/complete", {"chunks": state["next_idx"]}, token=token)
    state_path.unlink()
    uploaded_path.unlink(missing_ok=True)  # a later run of the same area re-uploads fresh tiles
    print(f"Done, thank you! {area} is uploaded. Your copy stays in {out_dir}.")
    print(f"See it on the map: {result['url']}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit("\nInterrupted. Run the same command again to resume.")
