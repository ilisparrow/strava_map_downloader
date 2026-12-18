#!/usr/bin/env python3
# /// script
# requires-python = ">=3.9"
# dependencies = []
# ///
"""Archive areas of the Strava global heatmap into the shared archive.

    curl -fsSO https://strava.iliasamri.com/contribute.py
    python3 contribute.py --area 6/33/22 --name "Your name"
    python3 contribute.py --area 6/31/25 6/32/25 --name "Your name"   # several areas, one after the other

What happens, for each area:
  1. The area is reserved on the hub, so nobody downloads it twice.
  2. Its zoom-15 tiles are downloaded on THIS computer with YOUR Strava cookie into --out.
     The cookie is only ever sent to Strava, never to the archive. You keep the tiles.
     It asks for the cookie the first time (and again when it expires, about once a day).
  3. The tiles are uploaded to the archive in tar chunks of about 200 MB.

An area takes a few hours. Running the same command again resumes where it stopped.
Only the Python standard library is needed.
"""
from __future__ import annotations

import argparse
import base64
import json
import math
import os
import re
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
import zlib
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

DEFAULT_HUB = "https://strava.iliasamri.com"
CHUNK_TARGET = 200 * 2**20
TILE_RE = re.compile(r"^(\d{1,2})/(\d{1,7})/(\d{1,7})\.png$")
STATE_FILE = ".contrib-state.json"
UPLOADED_FILE = ".contrib-uploaded.txt"
DONE_FILE = ".contrib-done"


# ============================================================================ downloader
#
# The only part that talks to Strava, and the only place the cookie is used.
# Downloads the "hot" heatmap at zoom 15: every tile of the area lands in
# out_dir/15/<x>/<y>.png, and tiles Strava has no activity for (404) are listed
# in out_dir/empty.txt so they are not asked for again. Re-running resumes.

ZOOM = 15
STRAVA = "https://content-a.strava.com/identified/globalheat/all/hot"
STRAVA_V = os.environ.get("STRAVA_V", "19")
COOKIE_FILE = Path("~/.strava_cookie").expanduser()
BATCH = 300
LEVELS = [(1, 1.0), (1, 0.5), (2, 0.25), (4, 0.1), (8, 0.0)]  # (workers, delay before each tile), one step up per clean batch
PASSES = 5  # passes over the area before giving up on tiles that keep failing

# 1x1 degree squares that touch land (Natural Earth 10m land, small islands included), as a zlib'd
# bitmap: bit (lat + 90) * 360 + (lon + 180) for the square lat..lat+1, lon..lon+1. Open sea is
# never downloaded: Strava has no activity there, and it is ~70% of the world.
LAND = zlib.decompress(base64.b64decode(
    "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"
    "kV2sHY6Dxz9w7hzo"
))


def on_land(tx: int, ty: int) -> bool:
    n = 2**ZOOM
    lon = (tx + 0.5) / n * 360 - 180
    lat = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * (ty + 0.5) / n))))
    if not -60 <= lat < 85:
        return False
    i = (math.floor(lat) + 90) * 360 + math.floor(lon) + 180
    return bool(LAND[i // 8] >> (i % 8) & 1)


def parse_cookie(text: str) -> str:
    """Cookie header from any paste: 'a=1; b=2', Firefox's name "value" rows, or its Copy All JSON."""
    try:
        d = json.loads(text)
        while any(isinstance(v, dict) for v in d.values()):  # {"Request Cookies": {...}}
            d = next(v for v in d.values() if isinstance(v, dict))
        pairs = d.items()
    except (ValueError, AttributeError):
        pairs = re.findall(r'([\w.-]+)[\s=]+"?([^\s";]+)', text)
    return "; ".join(f"{k}={v}" for k, v in pairs)


def cookie_ok(cookie: str) -> bool:
    expires = re.search(r"_strava_CloudFront-Expires=(\d+)", cookie)
    return "CloudFront-Signature=" in cookie and not (expires and int(expires[1]) / 1000 < time.time() + 60)


def ask_cookie(why: str) -> str:
    if not sys.stdin.isatty():
        raise SystemExit(f"{why} Put fresh cookies in {COOKIE_FILE} (or pass --cookie) and run the same command again.")
    print(f"\n{why}")
    print("1. Log in and open https://www.strava.com/maps/global-heatmap")
    print("2. Open the developer tools (F12), Network tab, and move the map a little.")
    print("3. Click a request to content-a.strava.com (a .png tile).")
    print("   Firefox: open its Cookies tab, select all rows, copy.")
    print("   Chrome/Edge: Headers > Request Headers, right-click 'cookie', copy value.")
    cookie = ""
    while not cookie_ok(cookie):
        print("Paste the cookies (any format), then press Enter on an empty line:")
        cookie = parse_cookie("\n".join(iter(input, "")))
    COOKIE_FILE.write_text(cookie + "\n")
    os.chmod(COOKIE_FILE, 0o600)
    print(f"Cookies saved to {COOKIE_FILE}, resuming.")
    return cookie


def load_cookie(arg: str | None) -> str:
    """--cookie / STRAVA_COOKIE, else ~/.strava_cookie, else ask in the terminal."""
    for text in (arg, COOKIE_FILE.read_text() if COOKIE_FILE.exists() else None):
        if text and cookie_ok(parse_cookie(text)):
            return parse_cookie(text)
    return ask_cookie("No valid Strava cookie found.")


def tile_path(out_dir: Path, tx: int, ty: int) -> Path:
    return out_dir / str(ZOOM) / str(tx) / f"{ty}.png"


def missing_tiles(out_dir: Path, z: int, x: int, y: int) -> list[tuple[int, int]]:
    """Zoom-15 land tiles of the area that are neither on disk nor known to be empty."""
    s = 2 ** (ZOOM - z)
    want = dict.fromkeys((tx, ty) for tx in range(x * s, (x + 1) * s) for ty in range(y * s, (y + 1) * s)
                         if on_land(tx, ty))
    empty = out_dir / "empty.txt"
    if empty.exists():
        # ponytail: reads the whole list per area (~1s per million lines), split it per area if it gets slow
        with open(empty) as f:
            for line in f:
                want.pop(tuple(map(int, line.split())), None)
    return [t for t in want if not tile_path(out_dir, *t).exists()]


def fetch(tile: tuple[int, int], delay: float, cookie: str, out_dir: Path) -> int:
    time.sleep(delay)  # before the request, so empty (404) tiles are paced too
    tx, ty = tile
    url = f"{STRAVA}/{ZOOM}/{tx}/{ty}.png?v={STRAVA_V}&t={int(time.time() * 1000)}&missing="
    req = urllib.request.Request(url, headers={"Cookie": cookie, "User-Agent": "Mozilla/5.0"})
    try:
        data = urllib.request.urlopen(req, timeout=30).read()
    except urllib.error.HTTPError as exc:
        return exc.code
    except OSError:  # timeout, connection reset, network down
        return -1
    path = tile_path(out_dir, tx, ty)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".part")
    tmp.write_bytes(data)  # write then rename, so a kill never leaves half a tile
    os.replace(tmp, path)
    return 200


def bar(done: int, total: int, rate: float) -> str:
    frac = done / max(1, total)
    eta = f"~{(total - done) / rate / 60:.0f} min left" if rate else ""
    return f"\r  [{'#' * int(frac * 30):<30}] {frac:4.0%}  {done:,}/{total:,} tiles  {rate:.0f}/s  {eta}   "


level = 0  # index into LEVELS, kept from one area to the next so each area doesn't start slow again


def download_area(z: int, x: int, y: int, cookie: str, out_dir: Path) -> tuple[bool, str]:
    """Fetch every missing tile of the area. Returns (complete, cookie in use, which may have been renewed)."""
    global level
    for _ in range(PASSES):
        queue = missing_tiles(out_dir, z, x, y)
        if not queue:
            return True, cookie
        total, done, i, t0, tries = len(queue), 0, 0, time.time(), Counter()
        while i < len(queue):
            batch = queue[i:i + BATCH]
            i += len(batch)  # not BATCH: a short last batch would skip the retries appended after it
            workers, delay = LEVELS[level]
            with ThreadPoolExecutor(workers) as ex:
                codes = list(ex.map(lambda t: fetch(t, delay, cookie, out_dir), batch))
            c = Counter(codes)
            if c[404]:
                with open(out_dir / "empty.txt", "a") as f:
                    f.writelines(f"{tx} {ty}\n" for (tx, ty), code in zip(batch, codes) if code == 404)
            done += c[200] + c[404]
            print(bar(done, total, done / (time.time() - t0)), end="", flush=True)
            if c[401] or c[403]:
                cookie = ask_cookie("Strava refused the cookie: it expired, or the account is blocked.")
                queue.extend(t for t, code in zip(batch, codes) if code not in (200, 404))
                continue
            if c[-1] == len(batch):  # network down: wait and retry without using up the tries
                print("\n  network down, retrying in 30s")
                time.sleep(30)
                queue.extend(batch)
                continue
            for t, code in zip(batch, codes):
                if code in (429, -1) or code >= 500:
                    tries[t] += 1
                    if tries[t] <= 5:
                        queue.append(t)
            if c[429]:
                level = max(0, level - 1)
                print("\n  Strava says slow down (429), pausing 60s")
                time.sleep(60)
            elif level < len(LEVELS) - 1:
                level += 1
        print()
    return not missing_tiles(out_dir, z, x, y), cookie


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

def save_progress(path: Path, text: str) -> None:
    """Replace progress atomically, so an interruption cannot leave half a file."""
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as f:
            tmp = Path(f.name)
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def record_upload(state: dict, state_path: Path, uploaded_path: Path) -> None:
    """Keep the pending manifest until both local progress files are updated."""
    done = set(uploaded_path.read_text().split()) if uploaded_path.exists() else set()
    done.update(state["pending"])
    save_progress(uploaded_path, "".join(rel + "\n" for rel in sorted(done)))
    state["next_idx"] += 1
    del state["pending"]
    save_progress(state_path, json.dumps(state))


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--area", required=True, nargs="+", help="area(s) to archive, e.g. 6/33/22 (click it on the map)")
    p.add_argument("--name", help="name shown on the archive map (optional)")
    p.add_argument("--out", default="strava_tiles", help="where tiles are stored on your computer (default: ./strava_tiles)")
    p.add_argument("--cookie", default=os.environ.get("STRAVA_COOKIE"),
                   help=f"Strava cookie (or set STRAVA_COOKIE, or put it in {COOKIE_FILE}). Never sent to the archive.")
    p.add_argument("--skip-download", action="store_true", help="only upload tiles already in --out")
    p.add_argument("--hub", default=os.environ.get("STRAVA_HUB", DEFAULT_HUB), help=argparse.SUPPRESS)
    args = p.parse_args()

    areas = []
    for a in args.area:
        m = re.fullmatch(r"(\d{1,2})/(\d{1,7})/(\d{1,7})", a.strip())
        if not m or int(m[1]) > ZOOM:
            raise SystemExit(f"--area must look like 6/33/22, got {a!r}")
        areas.append(tuple(map(int, m.groups())))
    hub = Hub(args.hub)
    out_dir = Path(args.out).expanduser().resolve()
    cookie = None if args.skip_download else load_cookie(args.cookie)
    for n, (z, x, y) in enumerate(areas, 1):
        if len(areas) > 1:
            print(f"\n=== Area {n}/{len(areas)}: {z}/{x}/{y}")
        cookie = archive_area(z, x, y, args, hub, out_dir, cookie)


def archive_area(z: int, x: int, y: int, args, hub: Hub, out_dir: Path, cookie: str | None) -> str | None:
    area = f"{z}/{x}/{y}"
    work_dir = out_dir / ".contrib" / area.replace("/", "_")
    work_dir.mkdir(parents=True, exist_ok=True)
    state_path, uploaded_path, done_path = work_dir / STATE_FILE, work_dir / UPLOADED_FILE, work_dir / DONE_FILE
    if done_path.exists():
        print(f"{area}: already archived from this computer, skipped (delete {done_path} to redo it).")
        return cookie

    if args.skip_download and not state_path.exists():  # don't reserve an area just to upload nothing
        done = set(uploaded_path.read_text().split()) if uploaded_path.exists() else set()
        if all(rel in done for rel, _ in tiles_in(out_dir, z, x, y)) and missing_tiles(out_dir, z, x, y):
            print(f"{area}: nothing new to upload and not finished yet, skipped.")
            return cookie

    # 1. reserve the area (or resume an existing reservation)
    state = json.loads(state_path.read_text()) if state_path.exists() else {}
    if state.get("hub") != hub.base:
        state = {}  # reservation from another hub (e.g. a dev one)
    if state:
        try:
            job = hub.call_retrying("GET", f"/api/jobs/{state['job_id']}", token=state["token"])
            status = job["status"]
        except HubError as exc:
            if exc.status != 404:
                raise
            status = "unknown"
        if status != "active":
            print(f"Previous reservation is {status}, reserving {area} again.")
            state = {}
        else:
            accepted = {chunk["idx"] for chunk in job["chunks"] if chunk["status"] in ("uploaded", "pulled")}
            if state.get("pending") and state["next_idx"] in accepted:
                record_upload(state, state_path, uploaded_path)
                print("Recovered the last confirmed upload.")
            # Older scripts did not save chunk manifests. Never guess which files
            # an accepted chunk contained: re-upload unrecorded files at a new index.
            next_idx = max(accepted, default=-1) + 1
            if not state.get("pending") and next_idx > state["next_idx"]:
                state["next_idx"] = next_idx
                save_progress(state_path, json.dumps(state))
    if not state.get("job_id"):
        try:
            job = hub.call_retrying("POST", "/api/jobs", {"area": area, "name": args.name})
        except HubError as exc:
            if exc.status == 409:  # someone else is on it
                print(f"Skipping {area}: {exc.detail}")
                return cookie
            raise SystemExit(f"Could not reserve {area}: {exc.detail}")
        state = {"hub": hub.base, "job_id": job["job_id"], "token": job["token"], "next_idx": 0}
        save_progress(state_path, json.dumps(state))
        print(f"Reserved {area} for {job['expires_in_hours']}h (renewed while uploading).")
    else:
        print(f"Resuming {area}.")
    job_id, token = state["job_id"], state["token"]

    # 2. download locally
    if args.skip_download:
        complete = not missing_tiles(out_dir, z, x, y)
    else:
        print(f"Downloading {area} into {out_dir} ...")
        complete, cookie = download_area(z, x, y, cookie, out_dir)

    # 3. upload whatever has not been uploaded yet
    done = set(uploaded_path.read_text().split()) if uploaded_path.exists() else set()
    pending = state.get("pending", [])
    recorded = done | set(pending)
    todo = [f for f in tiles_in(out_dir, z, x, y) if f[0] not in recorded]
    chunks = plan_chunks(todo)
    if pending:
        chunks.insert(0, [(rel, (out_dir / rel).stat().st_size) for rel in pending])
    print(f"{len(done)} tiles already uploaded, {len(todo) + len(pending)} to upload in {len(chunks)} chunk(s).")
    with tempfile.TemporaryDirectory(prefix="strava-contrib-") as tmp:
        for n, files in enumerate(chunks, 1):
            idx = state["next_idx"]
            tar_path = Path(tmp) / f"{idx:05d}.tar"
            size = build_tar(out_dir, files, tar_path)
            state["pending"] = [rel for rel, _ in files]
            save_progress(state_path, json.dumps(state))
            grant = hub.call_retrying("POST", f"/api/jobs/{job_id}/chunks", {"idx": idx, "size": size}, token=token)
            put(grant["url"], grant["headers"], tar_path, size, f"chunk {n}/{len(chunks)}")
            hub.call_retrying("POST", f"/api/jobs/{job_id}/chunks/{idx}/uploaded", {}, token=token)
            record_upload(state, state_path, uploaded_path)
            tar_path.unlink()

    # 4. done. A complete area is reported even with 0 chunks: "no activity anywhere" is worth archiving too.
    if not complete:
        hub.call("POST", f"/api/jobs/{job_id}/abandon", {}, token=token)
        print(f"{area} is not finished ({len(missing_tiles(out_dir, z, x, y)):,} tiles still missing). "
              "What was downloaded is uploaded and shows as partial. Run the same command again to finish it.")
        return cookie
    result = hub.call("POST", f"/api/jobs/{job_id}/complete", {"chunks": state["next_idx"]}, token=token)
    state_path.unlink()
    uploaded_path.unlink(missing_ok=True)
    done_path.write_text(f"{time.strftime('%Y-%m-%d %H:%M')} {result['status']}\n")
    print(f"Done, thank you! {area} is uploaded. Your copy stays in {out_dir}.")
    print(f"See it on the map: {result['url']}")
    return cookie


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit("\nInterrupted. Run the same command again to resume.")
