"""Self-check for the downloader, with Strava faked out. Run: python3 contrib/test_contribute.py"""
import tempfile
from pathlib import Path

import contribute as c

c.time.sleep = lambda s: None  # no real waiting
AREA = (12, 2000, 1500)  # a zoom-12 area is 8x8 = 64 zoom-15 tiles


def run(rule):
    """Download AREA into a fresh dir, with fetch answers decided by rule(call_number, tile)."""
    out, calls = Path(tempfile.mkdtemp()), []

    def fake_fetch(tile, delay, cookie, out_dir):
        calls.append(tile)
        code = rule(len(calls), tile)
        if code == 200:
            p = c.tile_path(out_dir, *tile)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"\x89PNG\r\n\x1a\n")
        return code

    c.fetch = fake_fetch
    complete, _ = c.download_area(*AREA, "cookie", out)
    return complete, out, calls


# half the tiles have activity, half are empty: everything ends up on disk or in empty.txt
complete, out, calls = run(lambda n, t: 200 if t[0] % 2 else 404)
assert complete and len(calls) == 64 and not c.missing_tiles(out, *AREA)
assert len((out / "empty.txt").read_text().split("\n")) - 1 == 32
assert len(c.missing_tiles(out, *AREA)) == 0  # resume: nothing left to fetch

# network down for the first 128 requests: waits and retries without giving up on any tile
complete, _, calls = run(lambda n, t: -1 if n <= 128 else 404)
assert complete and len(calls) == 64 + 128

# every 5th request times out (including in the last, short batch): retried, nothing lost
complete, _, _ = run(lambda n, t: -1 if n % 5 == 0 and n <= 64 else 404)
assert complete

# one tile that always fails: area reported incomplete instead of done with a hole
complete, out, _ = run(lambda n, t: 500 if t == (16000, 12000) else 404)
assert not complete and c.missing_tiles(out, *AREA) == [(16000, 12000)]

# open sea: nothing to fetch, the area is complete straight away
AREA = (12, 1593, 1700)  # mid-Atlantic, ~30N 40W
complete, _, calls = run(lambda n, t: 200)
assert complete and calls == []
AREA = (12, 2000, 1500)

# land mask spot checks (z15 tile of a lat/lon point)
def z15(lat, lon):
    n = 2**15
    return int((lon + 180) / 360 * n), int((1 - c.math.asinh(c.math.tan(c.math.radians(lat))) / c.math.pi) / 2 * n)
for name, lat, lon, land in [("Sahara", 23.5, 10.5, True), ("Moscow", 55.7, 37.6, True), ("Malta", 35.9, 14.4, True),
                             ("Chukotka, east of 180", 66.5, -175.5, True), ("mid-Atlantic", 30.5, -40.5, False),
                             ("Pacific", 0.5, -140.5, False), ("Antarctica (skipped)", -75, 0, False)]:
    assert c.on_land(*z15(lat, lon)) == land, name

# cookie parsing: header string, Firefox rows, Firefox JSON
want = "a=1; b=x.y~z_-"
assert c.parse_cookie(want) == want
assert c.parse_cookie('a\t"1"\nb    "x.y~z_-"\n') == want
assert c.parse_cookie('{"Request Cookies": {"a": "1", "b": "x.y~z_-"}}') == want
assert not c.cookie_ok("_strava_CloudFront-Expires=1000; CloudFront-Signature=x")  # expired in 1970
print("ok")
