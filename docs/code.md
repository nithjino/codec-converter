# Work on the code

How to build, run and test the app, and which file does what. Run the commands from the repository's folder. The [README](../README.md) covers using the app.

## Build the image from source

```bash
git clone https://github.com/nithjino/codec-converter && cd codec-converter
./setup.sh
docker compose up -d --build
```

In a checkout, `compose.override.yaml` builds the image from the source. The page files in `app/static` are read straight from the checkout, so a change there shows after a browser refresh. A change to the Python code needs `docker compose up -d --build`, which restarts a running encode from 0%. Pause the queue and let the current job finish first.

The image is Fedora 44 with RPM Fusion's ffmpeg 8. The `Dockerfile` builds a pinned libvmaf 3.2.1 for it, because Fedora 44's 3.0.0 lacks the VMAF v1 models the app scores with. `mesa-va-drivers-freeworld` adds H.264 and HEVC GPU encoding on AMD, `intel-media-driver` and `intel-vpl-gpu-rt` do so on Intel, and `mesa-vulkan-drivers` lets the GPU tonemap HDR. Nothing is installed on the host.

## Run it without Docker, and test it

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt pytest httpx
.venv/bin/python -m pytest -q tests
APP_USER=me APP_PASSWORD=test MEDIA_ROOT=/path/to/media LIBRARIES=Movies CACHE_ROOT=/tmp/cache .venv/bin/uvicorn app.main:app --port 8090
```

On a Mac, run `brew install ffmpeg python` first. Homebrew's ffmpeg has VideoToolbox, VMAF, x265 and SVT-AV1. On any system, scoring needs libvmaf 3.2 or later.

## Where to change what

The server is Python, in `app/`. Each feature has its own file, which starts by saying what it does:

| File | What it does |
|---|---|
| `main.py` | Starts the app, saves the page's settings, clears old previews |
| `library.py` | Reads `.env` settings, checks paths, turns goals into encode settings |
| `config.py` | The `.env` settings that the Settings window can change: hours, trash days, notifications, media servers |
| `login.py` | Sign-in and `API_TOKEN` |
| `preview.py` | Browsing, stills, clips, size estimate, VMAF |
| `queue.py` | Adding, holding, retrying and clearing jobs, and the totals |
| `worker.py` | Runs a job from start to finish, sends notifications |
| `replacing.py` | Replaces the original with its encode: the trash, Restore, hardlinks and symlinks |
| `quick.py` | Quick convert |
| `scans.py` | Savings finder, and the check for damaged videos |
| `watch.py` | Watched folders, and the Sonarr and Radarr webhook |
| `servers.py` | Tells Jellyfin, Plex, Sonarr and Radarr about replaced files, and asks who is watching |
| `detect.py` | The optional animation detector |

Everything that runs ffmpeg is in `app/ffmpeg/`, and the files above call it as `ff.`:

| File | What it does |
|---|---|
| `options.py` | The switches that change while the app runs, such as GPU decoding |
| `encoders.py` | The encoder list, and which ones work on this machine |
| `probing.py` | Reads a file's details, and picks the tracks to keep |
| `sizes.py` | The size of the encoded picture: cropped, scaled down |
| `hdr.py` | What an encode keeps of a video's HDR, and turning HDR into SDR |
| `commands.py` | Turns settings into ffmpeg arguments: video, audio, size limit |
| `stills.py` | Stills, clips and samples for the previews, black bars |
| `quality.py` | VMAF, the quality search, the size estimate |
| `encoding.py` | The full encode, and the checks on its output |

The page is `app/static/`: `index.html`, `style.css` and these scripts, with no build step:

| File | What it does |
|---|---|
| `base.js` | Shared by the others: formatting, saved settings, calls to the server, messages |
| `encoding.js` | The Encoding panel, HDR, the VMAF rule, presets |
| `library.js` | The list of folders and files |
| `scans.js` | Savings finder, the check for damaged videos, and the Scans panel |
| `preview.js` | The open video: details, recommendation, stills |
| `compare.js` | Moving preview, zoom, slider, phone layout |
| `measure.js` | Estimated size, VMAF, Auto quality |
| `watched.js` | The Watched panel |
| `queue.js` | Adding to the queue, and the Queue panel |
| `drawers.js` | Opening and closing the side panels: Queue, Scans, Watched |
| `history.js` | Space saved over time |
| `quick.js` | Quick convert |
| `settings.js` | What each control does when it changes, and the Settings window |
| `boot.js` | Starts the page and refreshes it |

The scripts share their names, and `index.html` loads them in order. Code that runs as a file loads can only use names from the files above it. To find the code behind a button, search `app/static` for its `id`. To follow it to the server, search `app/` for the `/api/...` address it calls.

The tests are in `tests/`, one file for each app file. For example, `tests/test_queue.py` tests `app/queue.py`. `test_commands.py` also covers `sizes.py` and `hdr.py`. Shared helpers are in `helpers.py`, and the shared videos in `conftest.py`. To test one file:

```bash
.venv/bin/python -m pytest -q tests/test_queue.py
```
