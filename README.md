# Strava heatmap archive — community infrastructure

Lets anyone archive areas of the Strava global heatmap into one shared archive,
and shows everyone what has already been archived.

**Public site:** https://strava.iliasamri.com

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

## Plugging in the real downloader

Replace `download_area()` in `contrib/contribute.py`. Contract: write every tile
of area `z/x/y` as `out_dir/<zoom>/<x>/<y>.png`, skip tiles already on disk, and
send the cookie to Strava only. The rest of the script (resume, chunking,
upload) does not change. Pushing to `main` redeploys, and the hub serves the new
script at `/contribute.py`.

## Contributing (what users run)

```bash
curl -fsSO https://strava.iliasamri.com/contribute.py
python3 contribute.py --area 6/33/22 --name "Your name"   # re-run to resume
```

## Owner: draining the inbox

```bash
mkdir -p ~/.config/strava-hub && echo '<ADMIN_TOKEN>' > ~/.config/strava-hub/admin_token
chmod 600 ~/.config/strava-hub/admin_token
python3 puller/puller.py --archive ~/strava_archive --loop 300
```

`ADMIN_TOKEN` is in `~/strava_hub/cfg/hub.env` on the VPS.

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
