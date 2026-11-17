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
import json
import os
import re
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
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
    print("Log in on https://www.strava.com/maps/global-heatmap, open the developer tools,")
    print("Storage (Firefox) or Application (Chrome) > Cookies > strava.com, select all rows and copy.")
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
    """Zoom-15 tiles of the area that are neither on disk nor known to be empty."""
    s = 2 ** (ZOOM - z)
    want = dict.fromkeys((tx, ty) for tx in range(x * s, (x + 1) * s) for ty in range(y * s, (y + 1) * s))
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


def download_area(z: int, x: int, y: int, cookie: str, out_dir: Path) -> tuple[bool, str]:
    """Fetch every missing tile of the area. Returns (complete, cookie in use, which may have been renewed)."""
    level = 0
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

    if args.skip_download:  # don't reserve an area just to upload nothing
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
            status = hub.call("GET", f"/api/jobs/{state['job_id']}", token=state["token"])["status"]
        except HubError:
            status = "unknown"
        if status != "active":
            print(f"Previous reservation is {status}, reserving {area} again.")
            state = {}
    if not state.get("job_id"):
        try:
            job = hub.call_retrying("POST", "/api/jobs", {"area": area, "name": args.name})
        except HubError as exc:
            if exc.status == 409:  # someone else is on it
                print(f"Skipping {area}: {exc.detail}")
                return cookie
            raise SystemExit(f"Could not reserve {area}: {exc.detail}")
        state = {"hub": hub.base, "job_id": job["job_id"], "token": job["token"], "next_idx": 0}
        state_path.write_text(json.dumps(state))
        os.chmod(state_path, 0o600)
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
