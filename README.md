# mydj

An auto-DJ for Afrobeats, amapiano, hip-hop and more. Add songs, and mydj orders them into a set and mixes from one into the next the way a DJ would: it splits every song into drums, bass, melody and vocals, matches tempos without changing keys, and blends the parts separately. Friends can join a jam and add songs to the set from their own phones.

Live at [dj.cmdsocialapp.com](https://dj.cmdsocialapp.com).

## How it works

- **The page mixes the audio**, live in your phone's browser with the Web Audio API, so playback never waits on a server.
- **A Cloudflare Worker** serves the pages and handles sign-in (accounts and sessions in Cloudflare D1). It forwards everything else to the web app with a signed, two-minute identity.
- **A web app on Modal** holds the API: your library, jams, YouTube search and downloads, and the queue that prepares each song.
- **Cloud machines on Modal** do the heavy work: analysis (tempo, key, bars), splitting into four parts with Demucs on a GPU, and key-locked tempo renders with Rubber Band.
- **A Cloudflare R2 bucket** keeps every file: originals, parts, renders, song records, libraries and jams.
- **Downloads go out through a home computer** over Tailscale, since YouTube refuses cloud addresses.

Why each part is the way it is: [docs/decisions.md](docs/decisions.md).

## Layout

| Folder | What's in it |
| --- | --- |
| `web/` | The pages: `index.html` (the app), `jam.html` (a guest's jam), `login.html`, the mixer (`mix.js`), set ordering (`order.js`), beat layer (`beats.js`), shared styles (`app.css`) |
| `helper/` | The web app (`server.py`) and the work it hands out: analysis, stems, renders, YouTube, storage |
| `cloud/` | Modal deployments: `web.py` (the web app), `worker.py` (the cloud machines) |
| `cloud/edge/` | The Cloudflare Worker: sign-in, pages, the signed proxy to Modal ([its README](cloud/edge/README.md)) |
| `docs/` | Decisions, plans and audit notes |
| `helper/tests/`, `web/tests/`, `cloud/edge/tests/` | The tests |

## Run it locally

You need Python 3.11, [uv](https://docs.astral.sh/uv/), Node 22, ffmpeg and the Rubber Band command-line tool (`brew install ffmpeg rubberband`).

```sh
uv venv --python 3.11 helper/.venv
VIRTUAL_ENV=helper/.venv uv pip install -r helper/requirements.txt
helper/.venv/bin/uvicorn server:app --app-dir helper --port 8765
```

Without `helper/r2.env` it keeps everything on this computer and prepares songs on it too, with sign-in off. To try the full sign-in flow locally, with a test account and no real data:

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
helper/.venv/bin/modal deploy cloud/worker.py   # the cloud machines
helper/.venv/bin/modal deploy cloud/web.py      # the web app
cd cloud/edge && npm run build && npx wrangler deploy   # pages and sign-in
```

When a change touches the Worker and Modal together, deploy the Worker first: Modal refuses any request without the Worker's proxy key.

## Secrets

None are in this repository. Set them by name:

| Where | Name | What |
| --- | --- | --- |
| Modal secret `r2` | `R2_ENDPOINT`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `R2_BUCKET` | The bucket |
| Modal secret `tailscale-auth` | `TAILSCALE_AUTHKEY` | Joins the tailnet for downloads |
| Modal secret `mydj-web` | `MYDJ_KEY`, `MYDJ_INVITE`, `MYDJ_ADMINS` | Verifies the Worker's identities; the invite word; bench admins |
| Modal settings | A proxy auth token | Its id and secret go to the Worker below |
| Worker secrets (`npx wrangler secret put`) | `MYDJ_KEY`, `MYDJ_INVITE`, `MODAL_KEY`, `MODAL_SECRET` | The same `MYDJ_KEY` as Modal; the invite word; Modal's proxy token |

Local files, all ignored by git: `helper/r2.env` (the bucket, for the Mac), `cloud/web.env` (the web app's secrets, to copy into Modal), `cloud/edge/.dev.vars` (the Worker's, for local runs).

Songs, their parts and renders live only in your bucket and `helper/data/`; none are in this repository.
