# mydj

mydj is an auto-DJ for Afrobeats, amapiano and hip-hop. You add songs, and it orders them into a set and mixes each one into the next. It splits every song into drums, bass, melody and vocals, changes tempo without changing key, and blends the four parts separately. Friends can join a jam from their own phones and add songs to the set.

It runs at [dj.cmdsocialapp.com](https://dj.cmdsocialapp.com).

## How it works

The browser mixes the audio with the Web Audio API, so playback never waits on a server.

A Cloudflare Worker serves the pages and handles sign-in, with accounts and sessions in Cloudflare D1. It forwards every other request to the web app with a signed identity that expires after two minutes.

The web app runs on Modal. It holds your library and jams, searches and downloads songs from YouTube, and queues each new song through its preparation steps.

Separate Modal machines do the heavy work. One analyses tempo, key and bars. A GPU machine splits the song into four parts with Demucs. A third renders tempo changes with Rubber Band.

A Cloudflare R2 bucket stores every file: originals, parts, renders, song records, libraries and jams.

Downloads leave through a home computer over Tailscale, because YouTube refuses cloud addresses.

## Layout

| Folder | Contents |
| --- | --- |
| `web/` | The pages. `index.html` is the app, `jam.html` a guest's jam, `login.html` sign-in. `mix.js` mixes, `order.js` orders the set, `beats.js` adds the beat layer, `app.css` styles everything |
| `helper/` | The web app (`server.py`) and the work it hands out: analysis, parts, renders, YouTube, storage |
| `cloud/` | The Modal deployments. `web.py` is the web app, `worker.py` the machines |
| `cloud/edge/` | The Cloudflare Worker for sign-in, pages and the proxy to Modal. See [its README](cloud/edge/README.md) |
| `docs/` | Plans and audit notes |
| `helper/tests/`, `web/tests/`, `cloud/edge/tests/` | Tests |

## Run it locally

You need Python 3.11, [uv](https://docs.astral.sh/uv/), Node 22, ffmpeg and the Rubber Band command-line tool (`brew install ffmpeg rubberband`).

```sh
uv venv --python 3.11 helper/.venv
VIRTUAL_ENV=helper/.venv uv pip install -r helper/requirements.txt
helper/.venv/bin/uvicorn server:app --app-dir helper --port 8765
```

Without `helper/r2.env`, the app keeps everything on your computer, prepares songs there too, and turns sign-in off.

To try sign-in locally with a test account and no real data:

```sh
cd cloud/edge && npm ci && node tests/local-integration.mjs --preview
```

## Tests

```sh
helper/.venv/bin/python -m pytest helper/tests -q
node --test web/tests/*.cjs
cd cloud/edge && npm test && npm run check:local
```

## Deploy

```sh
helper/.venv/bin/modal deploy cloud/worker.py
helper/.venv/bin/modal deploy cloud/web.py
cd cloud/edge && npm run build && npx wrangler deploy
```

The first command deploys the machines, the second the web app, the third the pages and sign-in. Modal refuses any request that lacks the Worker's proxy key, so when a change touches both, deploy the Worker first.

## Secrets

The repository holds no secrets. Set these by name:

| Where | Names | Purpose |
| --- | --- | --- |
| Modal secret `r2` | `R2_ENDPOINT`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `R2_BUCKET` | The bucket |
| Modal secret `tailscale-auth` | `TAILSCALE_AUTHKEY` | Joins the tailnet for downloads |
| Modal secret `mydj-web` | `MYDJ_KEY`, `MYDJ_INVITE`, `MYDJ_ADMINS` | Checks the Worker's identities, the sign-up invite word, the admin usernames |
| Modal settings | A proxy auth token | Its id and secret go to the Worker |
| Worker secrets (`npx wrangler secret put`) | `MYDJ_KEY`, `MYDJ_INVITE`, `MYDJ_ADMINS`, `MODAL_KEY`, `MODAL_SECRET` | The same `MYDJ_KEY` as Modal, the invite word, the admin usernames, Modal's proxy token |

Git ignores the local copies: `helper/r2.env` for the bucket, `cloud/web.env` for the web app's secrets, and `cloud/edge/.dev.vars` for local Worker runs.

Songs, their parts and renders live only in your bucket and in `helper/data/`. None are in this repository.
