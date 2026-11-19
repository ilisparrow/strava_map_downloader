# Strava heatmap archive

A community effort to save the Strava global heatmap before it disappears.
Volunteers each download a piece of the world with their own Strava account,
keep a copy, and upload it to one shared archive. The map shows what is
already saved and what still needs someone.

**Map and instructions:** https://strava.iliasamri.com

## Help archive

You need Python 3 and a Strava account. Pick a cell (or a whole country) on
the map that isn't green yet, and run the command it shows, for example:

```bash
curl -fsSO https://strava.iliasamri.com/contribute.py
python3 contribute.py --area 6/33/22 --name "Your name"
python3 contribute.py --area 6/31/25 6/32/25 --name "Your name"   # several cells, one after the other
```

* The first time, it asks for your Strava cookies and explains where to copy
  them from (the browser's developer tools). They last about a day, and it asks
  again when they expire.
* A cell takes a few hours. Stop any time and re-run the same command to resume.
* Only land is downloaded. Open sea has no activity and is skipped.
* **You keep a full copy** in `./strava_tiles`. Uploads are temporary bundles of
  those files, deleted after sending. Your tiles are never deleted.
* **Your cookie never leaves your computer**, except to Strava itself. You can
  check: `contribute.py` is one plain Python file with three network calls.
  `fetch()` asks Strava for a tile (the only place the cookie is sent).
  `Hub.call()` talks to this archive (cell name, your display name, a job token).
  `put()` uploads a bundle of PNG tiles. Your cookie is also saved to
  `~/.strava_cookie` so you don't have to paste it every time.
* Bulk downloading may break Strava's terms of service, and Strava can block
  the account used. Use it knowing that.

## How it works

```
Contributor's PC               VPS (strava.iliasamri.com)                Owner's laptop
contribute.py                  hub: FastAPI + SQLite (Docker)             puller/puller.py
 1. reserve area  ───────────▶ areas: in_progress / uploaded / archived
 2. download tiles locally
    with OWN cookie (kept)
 3. tar chunks ≤200 MB ──────▶ presigned PUT ─▶ Garage `strava-inbox` ◀── 4. pull, validate, merge
                               marks archived ◀────────────────────────── 5. hub deletes chunk
```

* The cookie never leaves the contributor's machine. The hub only hands out
  short-lived presigned URLs; the signature pins the upload size.
* Garage is a bounded buffer (`INBOX_MAX_BYTES`, 6 GiB). When it is full,
  contributors wait and retry automatically while the puller drains it.
* The puller rejects a whole chunk if anything in it is not a PNG tile inside
  the job's area. Nothing from a rejected chunk is kept.
* Areas are the cells of the zoom-6 slippy-map grid (`6/x/y`, 4096 cells).

## Layout

| Path | What |
| --- | --- |
| `hub/app.py` | API: reservations, upload URLs, archive state, owner endpoints |
| `hub/static/index.html` | Public map UI |
| `contrib/contribute.py` | Contributor script, stdlib only, served at `/contribute.py` |
| `puller/puller.py` | Drains Garage into the local archive (owner only) |
| `deploy/` | Compose file, `deploy.sh` and env template for `~/strava_hub` on the VPS |
| `.github/workflows/deploy.yml` | Push to `main` → build image → deploy |
| `dev/` | Local Garage + hub for testing |

## The downloader

`download_area()` in `contrib/contribute.py` fetches the zoom-15 "hot" heatmap
for every land tile of the area into `out_dir/15/<x>/<y>.png`, and lists tiles
with no activity (404) in `out_dir/empty.txt`. Land is a built-in 1x1 degree
mask (`LAND`, Natural Earth 10m land, small islands included). It speeds up step by step, backs off
on 429, waits out network outages, and asks for fresh cookies when Strava
refuses them. An area is only reported complete when every tile answered 200
or 404. Otherwise what was downloaded is uploaded and the area shows as
partial. Self-check, no network: `cd contrib && python3 test_contribute.py`.

Pushing to `main` redeploys, and the hub serves the new script at `/contribute.py`.

## Owner: pulling the tiles

```bash
./00_pull_images.sh                       # every 10 min into ~/strava_archive
ARCHIVE=/data/strava ./00_pull_images.sh  # elsewhere
```

Needs the admin token in `~/.config/strava-hub/admin_token` (from
`~/strava_hub/cfg/hub.env` on the VPS).

## Deploying

From any machine logged into the GitHub account:

```bash
git push origin main                 # or: gh workflow run deploy
```

The workflow builds `ghcr.io/ilisparrow/strava_hub:<sha>`, then SSHes to the
VPS with a deploy key that is **restricted to one command**
(`command="/home/ubuntu/strava_hub/deploy.sh",restrict` in `authorized_keys`).
The SSH "command" is just the image tag, and the registry token comes in on
stdin. A leaked CI key can only redeploy.

Repo secrets: `SSH_PRIVATE_KEY`, `SSH_KNOWN_HOSTS`, `SSH_HOST`, `SSH_USER`.

Changes to `deploy/docker-compose.yml` or `deploy/deploy.sh` are **not** pushed
by CI (the key cannot copy files). Copy them by hand:

```bash
scp deploy/docker-compose.yml deploy/deploy.sh vps:strava_hub/
```

Rollback: `ssh vps 'cd ~/strava_hub && ./deploy.sh <older-sha>'` (needs a
`docker login ghcr.io` first while the package is private), or re-run an older
workflow run in GitHub.

## VPS setup (done once, 2026-11-15)

* Garage: bucket `strava-inbox`, key `strava-hub` with read+write on it only.
* `~/strava_hub/{docker-compose.yml,deploy.sh,.env,cfg/hub.env,data/}`.
  Container `strava_hub` on `172.17.0.1:8150`, data in `data/hub.sqlite`.
* NPM proxy host `strava.iliasamri.com` → `http://172.17.0.1:8150`, Let's Encrypt, force SSL.

## Local development

```bash
dev/setup.sh          # local Garage + dev/.env
dev/run_hub.sh        # hub on http://127.0.0.1:8000
cd /tmp && curl -fsSO http://127.0.0.1:8000/contribute.py && python3 contribute.py --area 6/33/22
STRAVA_ADMIN_TOKEN=dev-admin-token python3 puller/puller.py --hub http://127.0.0.1:8000 --archive /tmp/archive
dev/setup.sh --down   # remove everything
```

## License

The code is under the MIT license (see `LICENSE`): provided as is, without
warranty and without support. The heatmap tiles are Strava's data. This license
does not cover them, and their use is subject to Strava's terms.
