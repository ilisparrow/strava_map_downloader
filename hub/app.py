"""Strava heatmap archive hub.

Contributors reserve a map area, download its tiles on their own machine with
their own Strava cookie, then upload them here in tar chunks. The hub never
sees a cookie: it only hands out short-lived presigned URLs to the Garage
bucket. The archive owner's puller drains that bucket into the real archive,
so the VPS only ever holds a bounded buffer (INBOX_MAX_BYTES).

Areas are cells of a fixed slippy-map grid at GRID_ZOOM, named "z/x/y".
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
import urllib.request
import uuid
from collections import defaultdict, deque
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("hub")


def _env(name: str, default: str | None = None) -> str:
    value = os.environ.get(name, default)
    if value is None or value == "":
        raise RuntimeError(f"environment variable {name} is required")
    return value


DB_PATH = _env("DB_PATH", "/data/hub.sqlite")
BUCKET = _env("S3_BUCKET", "strava-inbox")
GRID_Z = int(_env("GRID_ZOOM", "6"))
CHUNK_MAX = int(_env("CHUNK_MAX_BYTES", str(256 * 2**20)))
INBOX_MAX = int(_env("INBOX_MAX_BYTES", str(6 * 2**30)))
CLAIM_TTL = int(_env("CLAIM_TTL_HOURS", "48")) * 3600
URL_TTL = 3600
MAX_CHUNKS = 100_000
MAX_ACTIVE_PER_IP = 2
ADMIN_TOKEN = _env("ADMIN_TOKEN")
PUBLIC_URL = _env("PUBLIC_URL", "http://localhost:8000").rstrip("/")
NTFY_URL = os.environ.get("NTFY_URL", "")
NTFY_TOKEN = os.environ.get("NTFY_TOKEN", "")
IP_SALT = os.environ.get("IP_SALT", ADMIN_TOKEN)

HERE = Path(__file__).resolve().parent
CONTRIB_PATH = Path(os.environ.get("CONTRIB_PATH", HERE.parent / "contrib" / "contribute.py"))


# --------------------------------------------------------------------------- S3

def _s3(endpoint: str):
    return boto3.client(
        "s3",
        endpoint_url=endpoint,
        region_name=_env("S3_REGION", "garage"),
        aws_access_key_id=_env("S3_KEY_ID"),
        aws_secret_access_key=_env("S3_SECRET"),
        config=Config(
            signature_version="s3v4",
            connect_timeout=5,
            read_timeout=30,
            retries={"max_attempts": 2},
            s3={"addressing_style": "path"},
            # Newer botocore adds CRC checksums to presigned uploads by default,
            # which plain HTTP clients would then have to send. Opt out.
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
        ),
    )


# Internal endpoint for HEAD/DELETE from inside the VPS, public endpoint for
# URLs that contributors and the puller use (the signature covers the host).
s3_internal = _s3(_env("S3_INTERNAL_ENDPOINT"))
s3_public = _s3(_env("S3_PUBLIC_ENDPOINT"))


def chunk_key(job_id: str, idx: int) -> str:
    return f"jobs/{job_id}/{idx:05d}.tar"


def s3_delete(key: str) -> None:
    try:
        s3_internal.delete_object(Bucket=BUCKET, Key=key)
    except ClientError as exc:
        log.warning("delete %s failed: %s", key, exc)


# --------------------------------------------------------------------------- DB

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id           TEXT PRIMARY KEY,
    token_hash   TEXT NOT NULL,
    area         TEXT NOT NULL,
    name         TEXT,
    ip_hash      TEXT,
    status       TEXT NOT NULL,      -- active | complete | archived | abandoned | rejected
    created_at   REAL NOT NULL,
    updated_at   REAL NOT NULL,
    completed_at REAL,
    archived_at  REAL,
    tiles        INTEGER NOT NULL DEFAULT 0,
    bytes        INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS jobs_area ON jobs(area);
CREATE INDEX IF NOT EXISTS jobs_status ON jobs(status);
CREATE TABLE IF NOT EXISTS chunks (
    job_id     TEXT NOT NULL,
    idx        INTEGER NOT NULL,
    size       INTEGER NOT NULL,
    status     TEXT NOT NULL,        -- issued | uploaded | pulled | rejected | expired
    issued_at  REAL NOT NULL,
    updated_at REAL NOT NULL,
    tiles      INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (job_id, idx)
);
CREATE INDEX IF NOT EXISTS chunks_status ON chunks(status);
"""

_db_lock = threading.Lock()
_conn: sqlite3.Connection | None = None


def _open_db() -> sqlite3.Connection:
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    return conn


@contextmanager
def tx():
    global _conn
    with _db_lock:
        if _conn is None:
            _conn = _open_db()
        try:
            yield _conn
            _conn.commit()
        except Exception:
            _conn.rollback()
            raise


# --------------------------------------------------------------------------- helpers

AREA_RE = re.compile(r"^(\d{1,2})/(\d{1,7})/(\d{1,7})$")
NAME_BAD = re.compile(r"[^\w .,'()&+-]", re.UNICODE)


def parse_area(area: str) -> str:
    m = AREA_RE.match(area.strip())
    if not m:
        raise HTTPException(400, "area must look like 6/33/22")
    z, x, y = map(int, m.groups())
    if z != GRID_Z or not (0 <= x < 2**z and 0 <= y < 2**z):
        raise HTTPException(400, f"area must be a zoom-{GRID_Z} cell, e.g. {GRID_Z}/33/22")
    return f"{z}/{x}/{y}"


def clean_name(name: str | None) -> str | None:
    if not name:
        return None
    name = " ".join(NAME_BAD.sub("", name).split())[:40]
    return name or None


def sha(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def client_ip(request: Request) -> str:
    # Nginx Proxy Manager sets X-Real-IP to the real peer address. The hub is
    # only reachable through NPM, so the header can be trusted.
    return request.headers.get("x-real-ip") or (request.client.host if request.client else "?")


class RateLimiter:
    def __init__(self) -> None:
        self.hits: dict[str, deque] = defaultdict(deque)
        self.lock = threading.Lock()

    def check(self, key: str, limit: int, window: int) -> None:
        now = time.time()
        with self.lock:
            q = self.hits[key]
            while q and q[0] <= now - window:
                q.popleft()
            if len(q) >= limit:
                raise HTTPException(429, "Too many requests, slow down.", headers={"Retry-After": "60"})
            q.append(now)

    def prune(self) -> None:
        now = time.time()
        with self.lock:
            for key in [k for k, q in self.hits.items() if not q or q[-1] < now - 3600]:
                del self.hits[key]


limiter = RateLimiter()


def notify(title: str, message: str) -> None:
    if not NTFY_URL:
        return

    def send() -> None:
        try:
            req = urllib.request.Request(NTFY_URL, data=message.encode(), method="POST")
            req.add_header("Title", title)
            req.add_header("Tags", "world_map")
            if NTFY_TOKEN:
                req.add_header("Authorization", f"Bearer {NTFY_TOKEN}")
            urllib.request.urlopen(req, timeout=10).close()
        except Exception as exc:  # notifications are best effort
            log.warning("ntfy failed: %s", exc)

    threading.Thread(target=send, daemon=True).start()


def job_for_token(db: sqlite3.Connection, job_id: str, authorization: str | None) -> sqlite3.Row:
    token = (authorization or "").removeprefix("Bearer ").strip()
    row = db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if row is None or not token or not secrets.compare_digest(row["token_hash"], sha(token)):
        raise HTTPException(404, "job not found")
    return row


def require_active(job: sqlite3.Row) -> None:
    if job["status"] != "active":
        raise HTTPException(409, f"job is {job['status']}, start a new one")


def require_admin(authorization: str | None) -> None:
    token = (authorization or "").removeprefix("Bearer ").strip()
    if not token or not secrets.compare_digest(token, ADMIN_TOKEN):
        raise HTTPException(401, "admin token required")


def inbox_bytes(db: sqlite3.Connection, now: float, exclude: tuple[str, int] = ("", -1)) -> int:
    """Bytes in the bucket, plus bytes promised by upload URLs that are still valid."""
    row = db.execute(
        "SELECT COALESCE(SUM(size), 0) FROM chunks WHERE "
        "(status = 'uploaded' OR (status = 'issued' AND issued_at > ?)) AND NOT (job_id = ? AND idx = ?)",
        (now - URL_TTL, *exclude),
    ).fetchone()
    return int(row[0])


# --------------------------------------------------------------------------- maintenance

def expire_stale() -> None:
    now = time.time()
    stale_keys: list[str] = []
    with tx() as db:
        db.execute(
            "UPDATE jobs SET status = 'abandoned', updated_at = ? WHERE status = 'active' AND updated_at < ?",
            (now, now - CLAIM_TTL),
        )
        rows = db.execute(
            "SELECT job_id, idx FROM chunks WHERE status = 'issued' AND issued_at < ?",
            (now - URL_TTL - 600,),
        ).fetchall()
        for r in rows:
            stale_keys.append(chunk_key(r["job_id"], r["idx"]))
            db.execute(
                "UPDATE chunks SET status = 'expired', updated_at = ? WHERE job_id = ? AND idx = ?",
                (now, r["job_id"], r["idx"]),
            )
    for key in stale_keys:  # an upload may have landed without being confirmed
        s3_delete(key)


async def maintenance_loop() -> None:
    while True:
        try:
            await asyncio.to_thread(expire_stale)
            limiter.prune()
        except Exception:
            log.exception("maintenance failed")
        await asyncio.sleep(300)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    with tx():
        pass  # create schema at startup
    task = asyncio.create_task(maintenance_loop())
    yield
    task.cancel()


app = FastAPI(title="Strava heatmap archive hub", lifespan=lifespan, docs_url="/api/docs", redoc_url=None)


# --------------------------------------------------------------------------- public read API

@app.get("/api/health")
def health():
    with tx() as db:
        db.execute("SELECT 1")
    return {"ok": True}


@app.get("/api/config")
def config():
    return {"grid_zoom": GRID_Z, "chunk_max_bytes": CHUNK_MAX, "public_url": PUBLIC_URL,
            "claim_ttl_hours": CLAIM_TTL // 3600}


def _area_summaries(db: sqlite3.Connection, area: str | None = None) -> list[dict]:
    now = time.time()
    query = "SELECT * FROM jobs WHERE status != 'rejected'"
    args: tuple = ()
    if area:
        query += " AND area = ?"
        args = (area,)
    by_area: dict[str, list[sqlite3.Row]] = defaultdict(list)
    for row in db.execute(query + " ORDER BY created_at", args):
        by_area[row["area"]].append(row)

    out = []
    for key, jobs in by_area.items():
        active = [j for j in jobs if j["status"] == "active" and j["updated_at"] > now - CLAIM_TTL]
        archived = [j for j in jobs if j["status"] == "archived"]
        uploaded = [j for j in jobs if j["status"] == "complete"]
        partial = [j for j in jobs if j["status"] == "abandoned" and j["tiles"] > 0]
        if active:
            state = "in_progress"
        elif uploaded:
            state = "uploaded"
        elif archived:
            state = "archived"
        elif partial:
            state = "partial"
        else:
            continue  # only abandoned-empty jobs: the area is free again
        done = archived or partial
        latest = max(done, key=lambda j: j["archived_at"] or j["updated_at"]) if done else None
        names = sorted({j["name"] for j in jobs if j["name"] and (j["status"] != "abandoned" or j["tiles"])})
        # A cell often arrives over several uploads (partial ones, then the final one): add them up per person.
        per_person: dict[str, int] = defaultdict(int)
        for j in archived + partial:
            per_person[j["name"] or j["ip_hash"]] += j["tiles"]
        out.append({
            "area": key,
            "state": state,
            "tiles": max(per_person.values(), default=0),
            "copies": len(archived) + len(uploaded),  # complete downloads of the area, by anyone
            "last_archived_at": (latest["archived_at"] or latest["updated_at"]) if latest else None,
            "contributors": names,
            "active_since": active[0]["created_at"] if active else None,
            "active_name": active[0]["name"] if active else None,
        })
    return out


@app.get("/api/areas")
def areas():
    with tx() as db:
        return {"grid_zoom": GRID_Z, "areas": _area_summaries(db)}


@app.get("/api/areas/{z}/{x}/{y}")
def area_detail(z: int, x: int, y: int):
    key = parse_area(f"{z}/{x}/{y}")
    with tx() as db:
        summary = _area_summaries(db, key)
        history = [
            {"name": r["name"], "status": r["status"], "created_at": r["created_at"],
             "completed_at": r["completed_at"], "archived_at": r["archived_at"], "tiles": r["tiles"]}
            for r in db.execute(
                "SELECT * FROM jobs WHERE area = ? AND status != 'rejected' AND NOT (status = 'abandoned' AND tiles = 0) "
                "ORDER BY created_at DESC LIMIT 20", (key,))
        ]
    return {"area": key, "summary": summary[0] if summary else {"area": key, "state": "free"}, "history": history}


@app.get("/api/activity")
def activity(limit: int = 25):
    limit = max(1, min(limit, 100))
    with tx() as db:
        rows = db.execute(
            "SELECT area, name, status, created_at, updated_at, archived_at, tiles FROM jobs "
            "WHERE status != 'rejected' AND NOT (status = 'abandoned' AND tiles = 0) "
            "ORDER BY updated_at DESC LIMIT ?", (limit,)).fetchall()
    return {"activity": [dict(r) for r in rows]}


@app.get("/api/stats")
def stats():
    now = time.time()
    with tx() as db:
        summaries = _area_summaries(db)
        tiles = db.execute("SELECT COALESCE(SUM(tiles), 0) FROM jobs WHERE status IN ('archived', 'abandoned')").fetchone()[0]
        contributors = db.execute(
            "SELECT COUNT(DISTINCT COALESCE(name, ip_hash)) FROM jobs WHERE tiles > 0").fetchone()[0]
        inbox = inbox_bytes(db, now)
    count = lambda s: sum(1 for a in summaries if a["state"] == s)  # noqa: E731
    return {
        "areas_archived": count("archived") + count("partial"),
        "areas_in_progress": count("in_progress") + count("uploaded"),
        "areas_total": 4**GRID_Z,
        "tiles": tiles,
        "contributors": contributors,
        "inbox_used_bytes": inbox,
        "inbox_max_bytes": INBOX_MAX,
    }


# --------------------------------------------------------------------------- contributor API

class ClaimIn(BaseModel):
    area: str
    name: str | None = Field(default=None, max_length=80)


class ChunkIn(BaseModel):
    idx: int = Field(ge=0, lt=MAX_CHUNKS)
    size: int = Field(gt=0)


class CompleteIn(BaseModel):
    chunks: int = Field(ge=0)


@app.post("/api/jobs", status_code=201)
def claim(body: ClaimIn, request: Request):
    ip = client_ip(request)
    limiter.check(f"claim:{ip}", limit=10, window=3600)
    area = parse_area(body.area)
    name = clean_name(body.name)
    ip_hash = sha(IP_SALT + ip)[:16]
    now = time.time()
    job_id = uuid.uuid4().hex
    token = secrets.token_urlsafe(32)
    with tx() as db:
        busy = db.execute(
            "SELECT name, created_at FROM jobs WHERE area = ? AND status = 'active' AND updated_at > ?",
            (area, now - CLAIM_TTL)).fetchone()
        if busy:
            who = busy["name"] or "someone"
            raise HTTPException(409, f"{who} is already archiving {area}. Pick another area or wait for the reservation to expire.")
        mine = db.execute(
            "SELECT COUNT(*) FROM jobs WHERE ip_hash = ? AND status = 'active' AND updated_at > ?",
            (ip_hash, now - CLAIM_TTL)).fetchone()[0]
        if mine >= MAX_ACTIVE_PER_IP:
            raise HTTPException(429, f"You already have {mine} areas in progress. Finish one first.")
        db.execute(
            "INSERT INTO jobs (id, token_hash, area, name, ip_hash, status, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, 'active', ?, ?)",
            (job_id, sha(token), area, name, ip_hash, now, now))
    log.info("claim %s area=%s name=%s", job_id, area, name)
    notify("Area reserved", f"{name or 'Someone'} started archiving {area}")
    return {"job_id": job_id, "token": token, "area": area, "chunk_max_bytes": CHUNK_MAX,
            "expires_in_hours": CLAIM_TTL // 3600}


@app.get("/api/jobs/{job_id}")
def job_status(job_id: str, authorization: str | None = Header(default=None)):
    with tx() as db:
        job = job_for_token(db, job_id, authorization)
        chunks = db.execute("SELECT idx, size, status FROM chunks WHERE job_id = ? ORDER BY idx", (job_id,)).fetchall()
    return {"job_id": job_id, "area": job["area"], "status": job["status"], "tiles": job["tiles"],
            "chunks": [dict(c) for c in chunks]}


@app.post("/api/jobs/{job_id}/chunks")
def chunk_url(job_id: str, body: ChunkIn, request: Request, authorization: str | None = Header(default=None)):
    limiter.check(f"chunk:{client_ip(request)}", limit=1200, window=3600)
    if body.size > CHUNK_MAX:
        raise HTTPException(413, f"chunk too large, max {CHUNK_MAX} bytes")
    now = time.time()
    with tx() as db:
        job = job_for_token(db, job_id, authorization)
        require_active(job)
        existing = db.execute("SELECT status FROM chunks WHERE job_id = ? AND idx = ?", (job_id, body.idx)).fetchone()
        if existing and existing["status"] in ("uploaded", "pulled"):
            raise HTTPException(409, f"chunk {body.idx} is already uploaded")
        if inbox_bytes(db, now, exclude=(job_id, body.idx)) + body.size > INBOX_MAX:
            raise HTTPException(507, "The archive inbox is full while the owner pulls it. Retrying later works.",
                                headers={"Retry-After": "120"})
        db.execute(
            "INSERT INTO chunks (job_id, idx, size, status, issued_at, updated_at) VALUES (?, ?, ?, 'issued', ?, ?) "
            "ON CONFLICT(job_id, idx) DO UPDATE SET size = excluded.size, status = 'issued', "
            "issued_at = excluded.issued_at, updated_at = excluded.updated_at",
            (job_id, body.idx, body.size, now, now))
        db.execute("UPDATE jobs SET updated_at = ? WHERE id = ?", (now, job_id))
    url = s3_public.generate_presigned_url(
        "put_object",
        Params={"Bucket": BUCKET, "Key": chunk_key(job_id, body.idx), "ContentLength": body.size,
                "ContentType": "application/x-tar"},
        ExpiresIn=URL_TTL,
    )
    return {"url": url, "method": "PUT", "expires_in": URL_TTL,
            "headers": {"Content-Type": "application/x-tar", "Content-Length": str(body.size)}}


@app.post("/api/jobs/{job_id}/chunks/{idx}/uploaded")
def chunk_uploaded(job_id: str, idx: int, authorization: str | None = Header(default=None)):
    with tx() as db:
        job = job_for_token(db, job_id, authorization)
        require_active(job)
        chunk = db.execute("SELECT * FROM chunks WHERE job_id = ? AND idx = ?", (job_id, idx)).fetchone()
        if chunk is None:
            raise HTTPException(404, "unknown chunk")
        if chunk["status"] in ("uploaded", "pulled"):
            return {"ok": True}
        declared = chunk["size"]
    key = chunk_key(job_id, idx)
    try:
        head = s3_internal.head_object(Bucket=BUCKET, Key=key)
    except ClientError:
        raise HTTPException(404, "upload not found in the bucket, upload it again")
    if head["ContentLength"] != declared:
        s3_delete(key)
        with tx() as db:
            db.execute("UPDATE chunks SET status = 'rejected', updated_at = ? WHERE job_id = ? AND idx = ?",
                       (time.time(), job_id, idx))
        raise HTTPException(400, "uploaded size does not match the declared size")
    now = time.time()
    with tx() as db:
        db.execute("UPDATE chunks SET status = 'uploaded', updated_at = ? WHERE job_id = ? AND idx = ?", (now, job_id, idx))
        db.execute("UPDATE jobs SET bytes = bytes + ?, updated_at = ? WHERE id = ?", (declared, now, job_id))
    return {"ok": True}


@app.post("/api/jobs/{job_id}/complete")
def complete(job_id: str, body: CompleteIn, authorization: str | None = Header(default=None)):
    now = time.time()
    with tx() as db:
        job = job_for_token(db, job_id, authorization)
        require_active(job)
        rows = db.execute("SELECT status FROM chunks WHERE job_id = ?", (job_id,)).fetchall()
        done = sum(1 for r in rows if r["status"] in ("uploaded", "pulled"))
        if done != body.chunks:
            raise HTTPException(409, f"hub has {done} uploaded chunks, client reported {body.chunks}")
        pending = sum(1 for r in rows if r["status"] == "uploaded")
        status = "complete" if pending else "archived"
        db.execute("UPDATE jobs SET status = ?, completed_at = ?, updated_at = ?, archived_at = "
                   "CASE WHEN ? = 'archived' THEN ? ELSE archived_at END WHERE id = ?",
                   (status, now, now, status, now, job_id))
    log.info("complete %s area=%s chunks=%d", job_id, job["area"], done)
    notify("Area uploaded", f"{job['name'] or 'Someone'} finished uploading {job['area']} ({done} chunks)")
    return {"ok": True, "status": status, "url": f"{PUBLIC_URL}/#area={job['area']}"}


@app.post("/api/jobs/{job_id}/abandon")
def abandon(job_id: str, authorization: str | None = Header(default=None)):
    with tx() as db:
        job = job_for_token(db, job_id, authorization)
        require_active(job)
        db.execute("UPDATE jobs SET status = 'abandoned', updated_at = ? WHERE id = ?", (time.time(), job_id))
    return {"ok": True}


# --------------------------------------------------------------------------- owner (puller) API

class PulledIn(BaseModel):
    tiles: int = Field(ge=0)


class RejectIn(BaseModel):
    reason: str = Field(max_length=500)


@app.get("/api/admin/chunks")
def admin_chunks(limit: int = 20, authorization: str | None = Header(default=None)):
    require_admin(authorization)
    limit = max(1, min(limit, 200))
    with tx() as db:
        rows = db.execute(
            "SELECT c.job_id, c.idx, c.size, j.area, j.name FROM chunks c JOIN jobs j ON j.id = c.job_id "
            "WHERE c.status = 'uploaded' ORDER BY c.updated_at LIMIT ?", (limit,)).fetchall()
    out = []
    for r in rows:
        url = s3_public.generate_presigned_url(
            "get_object", Params={"Bucket": BUCKET, "Key": chunk_key(r["job_id"], r["idx"])}, ExpiresIn=URL_TTL)
        out.append({**dict(r), "url": url})
    return {"chunks": out}


def _finish_chunk(job_id: str, idx: int, status: str, tiles: int = 0) -> sqlite3.Row:
    now = time.time()
    with tx() as db:
        chunk = db.execute("SELECT * FROM chunks WHERE job_id = ? AND idx = ?", (job_id, idx)).fetchone()
        if chunk is None or chunk["status"] != "uploaded":
            raise HTTPException(409, "chunk is not waiting to be pulled")
        db.execute("UPDATE chunks SET status = ?, tiles = ?, updated_at = ? WHERE job_id = ? AND idx = ?",
                   (status, tiles, now, job_id, idx))
        if status == "pulled":
            db.execute("UPDATE jobs SET tiles = tiles + ? WHERE id = ?", (tiles, job_id))
            pending = db.execute("SELECT COUNT(*) FROM chunks WHERE job_id = ? AND status = 'uploaded'",
                                 (job_id,)).fetchone()[0]
            db.execute("UPDATE jobs SET status = 'archived', archived_at = ? WHERE id = ? AND status = 'complete' AND ? = 0",
                       (now, job_id, pending))
            db.execute("UPDATE jobs SET archived_at = ? WHERE id = ? AND status = 'abandoned'", (now, job_id))
        else:
            db.execute("UPDATE jobs SET status = 'rejected', updated_at = ? WHERE id = ?", (now, job_id))
        job = db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    s3_delete(chunk_key(job_id, idx))
    return job


@app.post("/api/admin/chunks/{job_id}/{idx}/pulled")
def admin_pulled(job_id: str, idx: int, body: PulledIn, authorization: str | None = Header(default=None)):
    require_admin(authorization)
    job = _finish_chunk(job_id, idx, "pulled", body.tiles)
    return {"ok": True, "job_status": job["status"]}


@app.post("/api/admin/chunks/{job_id}/{idx}/rejected")
def admin_rejected(job_id: str, idx: int, body: RejectIn, authorization: str | None = Header(default=None)):
    require_admin(authorization)
    job = _finish_chunk(job_id, idx, "rejected")
    log.warning("rejected chunk %s/%d area=%s: %s", job_id, idx, job["area"], body.reason)
    notify("Chunk rejected", f"{job['area']} chunk {idx}: {body.reason}")
    return {"ok": True, "job_status": job["status"]}


# --------------------------------------------------------------------------- static

@app.get("/contribute.py", response_class=PlainTextResponse)
def contribute_script():
    text = CONTRIB_PATH.read_text()
    text = text.replace('DEFAULT_HUB = "https://strava.iliasamri.com"', f"DEFAULT_HUB = {json.dumps(PUBLIC_URL)}", 1)
    return PlainTextResponse(text, media_type="text/x-python",
                             headers={"Content-Disposition": 'inline; filename="contribute.py"'})


app.mount("/", StaticFiles(directory=HERE / "static", html=True), name="static")
