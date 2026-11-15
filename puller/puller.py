#!/usr/bin/env python3
# /// script
# requires-python = ">=3.9"
# dependencies = []
# ///
"""Drain the archive inbox on the VPS into the local archive.

Runs on the archive owner's machine. For every uploaded chunk it downloads the
tar, checks every member (regular file, z/x/y.png path inside the job's area,
real PNG, sane size), moves the tiles into ARCHIVE/<z>/<x>/<y>.png and tells
the hub, which then deletes the chunk from Garage. A chunk with anything
suspicious is rejected as a whole and nothing from it is kept.

    export STRAVA_ADMIN_TOKEN=...        # or ~/.config/strava-hub/admin_token
    python3 puller.py --archive ~/strava_archive            # one pass
    python3 puller.py --archive ~/strava_archive --loop 300 # keep draining
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_HUB = "https://strava.iliasamri.com"
TOKEN_FILE = Path("~/.config/strava-hub/admin_token").expanduser()
TILE_RE = re.compile(r"^(\d{1,2})/(\d{1,7})/(\d{1,7})\.png$")
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
MAX_TILE_BYTES = 4 * 2**20


class Reject(Exception):
    pass


def api(hub: str, token: str, method: str, path: str, body: dict | None = None) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(hub + path, data=data, method=method)
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read() or b"{}")


def download(url: str, dest: Path) -> None:
    with urllib.request.urlopen(url, timeout=900) as resp, open(dest, "wb") as f:
        shutil.copyfileobj(resp, f, 2**20)


def unpack(tar_path: Path, area: str, staging: Path) -> list[str]:
    """Validate every member and extract into staging. Raises Reject on anything odd."""
    az, ax, ay = map(int, area.split("/"))
    names: list[str] = []
    seen: set[str] = set()
    try:
        with tarfile.open(tar_path, "r:") as tar:
            for member in tar:
                if not member.isreg():
                    raise Reject(f"non-file member {member.name!r}")
                m = TILE_RE.match(member.name)
                if not m:
                    raise Reject(f"bad tile path {member.name!r}")
                z, x, y = map(int, m.groups())
                if z < az or z > 22 or (x >> (z - az)) != ax or (y >> (z - az)) != ay:
                    raise Reject(f"tile {member.name} is outside area {area}")
                if member.size > MAX_TILE_BYTES:
                    raise Reject(f"tile {member.name} is {member.size} bytes")
                if member.name in seen:
                    raise Reject(f"duplicate tile {member.name}")
                seen.add(member.name)
                src = tar.extractfile(member)
                data = src.read() if src else b""
                if not data.startswith(PNG_MAGIC):
                    raise Reject(f"tile {member.name} is not a PNG")
                dest = staging / member.name
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(data)
                names.append(member.name)
    except tarfile.TarError as exc:
        raise Reject(f"broken tar: {exc}") from None
    if not names:
        raise Reject("empty chunk")
    return names


def pull_once(hub: str, token: str, archive: Path) -> int:
    chunks = api(hub, token, "GET", "/api/admin/chunks?limit=20")["chunks"]
    for c in chunks:
        label = f"{c['area']} chunk {c['idx']} ({c['size'] / 2**20:.1f} MB, {c['name'] or 'anonymous'})"
        with tempfile.TemporaryDirectory(prefix=".pull-", dir=archive) as tmp:
            tmp = Path(tmp)
            tar_path = tmp / "chunk.tar"
            download(c["url"], tar_path)
            staging = tmp / "tiles"
            try:
                names = unpack(tar_path, c["area"], staging)
            except Reject as exc:
                print(f"REJECT {label}: {exc}")
                api(hub, token, "POST", f"/api/admin/chunks/{c['job_id']}/{c['idx']}/rejected", {"reason": str(exc)})
                continue
            for name in names:
                dest = archive / name
                dest.parent.mkdir(parents=True, exist_ok=True)
                os.replace(staging / name, dest)
        res = api(hub, token, "POST", f"/api/admin/chunks/{c['job_id']}/{c['idx']}/pulled", {"tiles": len(names)})
        print(f"pulled {label}: {len(names)} tiles, job {res['job_status']}")
    return len(chunks)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--archive", required=True, help="local archive root (tiles land in <archive>/z/x/y.png)")
    p.add_argument("--hub", default=os.environ.get("STRAVA_HUB", DEFAULT_HUB))
    p.add_argument("--loop", type=int, metavar="SECONDS", help="keep running, polling every SECONDS")
    args = p.parse_args()

    token = os.environ.get("STRAVA_ADMIN_TOKEN") or (TOKEN_FILE.read_text().strip() if TOKEN_FILE.exists() else "")
    if not token:
        sys.exit(f"set STRAVA_ADMIN_TOKEN or write the token to {TOKEN_FILE}")
    archive = Path(args.archive).expanduser().resolve()
    archive.mkdir(parents=True, exist_ok=True)
    hub = args.hub.rstrip("/")

    while True:
        try:
            n = pull_once(hub, token, archive)
            while n:  # keep going while there is a backlog
                n = pull_once(hub, token, archive)
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            print(f"hub unreachable: {exc}")
            if not args.loop:
                sys.exit(1)
        if not args.loop:
            return
        time.sleep(args.loop)


if __name__ == "__main__":
    main()
