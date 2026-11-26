# StopAndGo

StopAndGo is a small mpv extension for browsing and playing videos stored on another machine. It has four pieces:

- a dependency-free Python server that scans a directory and streams files with HTTP byte-range support;
- an mpv Lua script that opens a remote library picker with `Ctrl+b`;
- export helpers that create 15-second clips and screenshots on the server;
- a small web gallery for viewing clips and screenshots from any tailnet device.

Byte ranges matter: unlike `ssh server 'cat movie.mkv' | mpv -`, mpv can seek without reading the whole file up to the new position.

## Recommended layout

```text
Mac / mpv  ── HTTPS over Tailscale ──▶  Tailscale Serve
                                                │
                                                ▼
                                     StopAndGo on 127.0.0.1
                                                │
                                                ▼
                                         Downloads directory
```

Tailscale and mpv are not alternatives. Tailscale provides the private network connection; mpv is still the video player. If Tailscale is not wanted, use the SSH-tunnel setup below.

## 1. Run the server

The server requires Python 3.10 or newer and no packages. Keep machine-specific
paths, addresses, and the application token in a local `.env`:

```sh
cp .env.example .env
chmod 600 .env
${EDITOR:-vi} .env
python3 server/stopandgo_server.py
```

The project automatically loads its root `.env`. You can instead pass
`--env-file /path/to/file`; ordinary environment variables override the file,
and explicit command-line options override both. The real `.env` is ignored by
Git, while `.env.example` documents the available settings without real values.

The catalog is scanned again each time it is opened, so newly downloaded files appear without restarting the service. Symlinks and non-video extensions are not served.

For an always-on server cloned at `~/stopandgo`, install the included user
service after creating `.env`:

```sh
mkdir -p ~/.config/systemd/user
cp config/stopandgo-user.service ~/.config/systemd/user/stopandgo.service
systemctl --user daemon-reload
systemctl --user enable --now stopandgo
```

The user unit assumes the repository is at `~/stopandgo`. For a system-wide
installation, copy the project to `/opt/stopandgo`, put its environment file at
`/etc/stopandgo.env`, adapt [the system service example](config/stopandgo.service.example), and run:

```sh
sudo systemctl daemon-reload
sudo systemctl enable --now stopandgo
```

### Private access with Tailscale (recommended)

Keep StopAndGo bound to localhost and proxy it privately:

```sh
tailscale serve --bg 8765
tailscale serve status
```

Use the HTTPS URL printed by `tailscale serve status` as `--public-base-url` and in the mpv config. Tailscale Serve remains limited to your tailnet and its access rules; do not use Tailscale Funnel for a private movie library.

An extra StopAndGo token is normally unnecessary in this layout because the backend listens only on localhost and Tailscale controls access. If the tailnet has other users who should not see this service, restrict it with tailnet grants.

### Web gallery

Open the Tailscale Serve HTTPS URL in a browser to view completed clips and
screenshots. Clips are H.264/AAC MP4 files and should play in current browsers.
The site deliberately does not expose the movie catalog; use the MPV Library
for browsing and playing movies.

The gallery is served by the same dependency-free Python process as the API, so
there is no second web server to install. If `STOPANDGO_TOKEN` is configured, the
gallery asks for it and retains it only for the current browser tab. With a
localhost backend behind Tailscale Serve, the token can normally be omitted and
tailnet grants can control which users or devices have access.

### Private access without Tailscale

Keep the server on `127.0.0.1`, omit `--public-base-url`, and create a tunnel from the Mac:

```sh
ssh -N -L 8765:127.0.0.1:8765 your-server
```

Set the mpv API URL to `http://127.0.0.1:8765/api/files`. This retains full seeking because only the HTTP connection travels inside SSH. A macOS LaunchAgent or `autossh` can make the tunnel persistent later.

### Direct HTTP and tokens

If the server must listen on a network interface, generate a strong token and
put it in `.env` along with the server's private address:

```sh
openssl rand -hex 32
# Set STOPANDGO_TOKEN, STOPANDGO_HOST, and STOPANDGO_PUBLIC_BASE_URL in .env.
python3 server/stopandgo_server.py
```

The token is access control, not encryption. Do not expose this server to the public internet, and do not use an unencrypted route over an untrusted network.

## 2. Mac client: IINA migration

The native client is being added to [your IINA fork](https://github.com/koushik255/iina)
on `codex/stopandgo-integration`. It includes the movie/clip library, keyboard
navigation, server clips, subtitle-inclusive screenshot uploads, and the disabled
right-arrow shortcut. The existing Python server and web gallery are shared by
both clients.

After building that branch with full Xcode or its **Build StopAndGo IINA** workflow,
install the resulting app:

```sh
./macos/install-iina-client.sh /absolute/path/to/IINA.app
```

This creates `~/Applications/IINA Library.app` and installs the fork as
`~/Applications/IINA StopAndGo.app`. Existing server settings are copied once to
`~/.config/stopandgo/stopandgo.conf` and `clip-last.conf` (or under
`$XDG_CONFIG_HOME`). Later installs preserve those settings. Restart IINA after
editing them. The installer checks that the app contains the fork integration;
an ordinary upstream IINA build is not sufficient.

The fork opens the library on launch. Ctrl+B opens it during playback; Tab/C
switches libraries, Return plays, R reloads, and Escape closes. The 5 and S keys
retain their export behavior. Right-arrow seeking is disabled; timeline clicks
continue to work.

The old mpv client remains installed until the built IINA fork passes playback,
keyboard, clip-export, and screenshot-upload checks on the Mac. A local Swift
type check alone is not an end-to-end verification.

### Existing mpv client (retained during migration)

Run:

```sh
./macos/install-client.sh
```

Then edit `~/.config/mpv/script-opts/stopandgo.conf`:

```ini
api_url=https://your-server.your-tailnet.ts.net/api/files
clips_api_url=
token=
key=Ctrl+b
```

If the server was started with a token, put the same value in `token`. Start mpv, press `Ctrl+b`, select with the arrow keys, and press Enter. Press `Tab` or `c` to switch between the movie library and completed server clips, `r` to rescan, or Esc to close the picker. TV shows appear as one folder row (`Show Name/  24 episodes`); press Enter to open it, and Backspace or Left to go back. The server detects episodes from names such as `S01E02`, `1x02`, or `Show - E012` and returns `show`, `season`, `episode`, and `episode_title` for them in `/api/files`; a show is only folded when it has at least two episodes. Reopening the picker returns to the show and episode you last played. `clips_api_url` can normally stay blank because it is inferred from `api_url`.

During playback, press `5` to queue an exact 15-second MP4 clip on the server, or `s` to capture the current mpv frame with subtitles and upload it as a PNG. The server stores them in the `clips` and `screenshots` folders below `STOPANDGO_EXPORT_ROOT`. Configure the keys, server URL, token, or duration in `~/.config/mpv/script-opts/clip-last.conf`.

The right-arrow key is disabled during playback to avoid accidentally fast-forwarding through a movie. You can still seek by clicking the timeline.

To open directly into the library without first choosing a video, double-click `macos/open-library.command`. It launches a fresh mpv window in idle mode and opens the picker automatically; an alias to that file can be placed in the Dock.

The macOS installer also creates `~/Applications/MPV Library.app`. It appears separately from the original mpv in Spotlight and Raycast and launches directly into the remote library.

The script uses the system `curl`. mpv's macOS app bundle includes `/usr/bin` in its command path, so the built-in macOS copy is visible.

### Client updates

The installer also adds `stopandgo-update.lua` and writes `script-opts/stopandgo-update.conf` with the path of the clone you installed from (that file is rewritten on every install; `stopandgo.conf` and `clip-last.conf` are not touched). A few seconds after mpv starts, the script runs `git fetch` on that clone in the background. If upstream has new commits that change `client/` or the installers, a prompt appears: press `y` to run `git pull --ff-only` and the installer, or `n`/Esc to skip. The prompt disappears on its own after 30 seconds. When offline, nothing is shown.

The pull is fast-forward only, so local edits are never overwritten: if they would conflict, the update is refused and the error is shown. After updating, quit and reopen mpv to load the new scripts. Updates follow the clone's current branch, which should normally be `main`.

To check by hand, bind a key in `input.conf` (`Ctrl+u script-binding stopandgo_update/check-update`) or send `script-message stopandgo-check-update`. To turn off the startup check, add `script-opts-append=stopandgo-update-check_on_start=no` to `mpv.conf`. Fetching a `git@github.com:` remote needs an SSH key that works without an interactive password prompt (macOS Keychain or ssh-agent is fine).

## 3. Finder “Open in mpv”

This part does not need an mpv plugin. Install an **mpv.app bundle** in `/Applications`; a command-line-only Homebrew formula does not provide Finder application registration. Once installed, right-click any video and choose **Open With → mpv**. To make mpv the default, use **Get Info → Open with → mpv → Change All**.

For a separately named Finder action:

1. Open Automator and create a **Quick Action**.
2. Set “Workflow receives current” to **files or folders** in **Finder**.
3. Add **Run Shell Script**, set “Pass input” to **as arguments**, and use:

   ```sh
   /usr/bin/open -a mpv "$@"
   ```

4. Save it as **Open in mpv**.

It will appear in Finder's **Quick Actions** menu. A true custom top-level context-menu entry requires shipping and signing a Finder Sync app extension, which is disproportionate for this use case.

## Windows client

The server does not change. On Windows 10 or 11, install Tailscale and sign in to the same tailnet, install `mpv.exe`, and copy this project to the PC. Then run PowerShell from the project directory:

```powershell
.\windows\install.ps1
```

It prompts for the server URL and securely prompts for the StopAndGo application token. You can also pass `-ServerUrl "http://your-server:8765"` and `-MpvPath "C:\path\to\mpv.exe"`. The installer uses `%APPDATA%\mpv` unless a `portable_config` directory exists beside `mpv.exe`, registers the original mpv in Explorer's **Open with** menu, and creates a separate searchable **MPV Library** Start-menu shortcut. The keys, server-side export behavior, and [client updates](#client-updates) are the same as on macOS. Updates run `install.ps1 -UpdateOnly`, which copies the scripts without prompting and leaves both `.conf` files alone. Git must be on `PATH`.

## API

- `GET /` — tailnet web gallery
- `GET /static/app.js` — gallery script
- `GET /healthz` — unauthenticated health check
- `GET /api/files` — JSON catalog
- `GET /api/clips` — JSON catalog of completed server clips, newest first
- `GET /api/screenshots` — JSON catalog of server screenshots, newest first
- `GET /thumbnail/<library>/<relative-path>` — cached FFmpeg thumbnail
- `GET` or `HEAD /media/<relative-path>` — video stream with one HTTP byte range per request
- `GET` or `HEAD /clips/<relative-path>` — completed clip stream with byte-range support
- `GET /screenshots/<relative-path>` — completed screenshot image
- `POST /api/clips` — queue a reusable server-side ffmpeg clip
- `POST /api/export/screenshot` — upload an mpv-rendered PNG
- `GET /api/clips/jobs/<id>` — check clip progress and get its playable URL

The older `POST /api/export/clip` and `GET /api/export/jobs/<id>` routes remain
available as compatibility aliases.

### Clipping API

The mpv script and other applications use the same API. The source `path` is
relative to `STOPANDGO_ROOT`, `end` is the current playback time in seconds, and
`duration` is the number of seconds immediately before that time (1–60):

```sh
curl -X POST http://127.0.0.1:8765/api/clips \
  -H 'Authorization: Bearer your-token' \
  -H 'Content-Type: application/json' \
  --data '{"path":"Movies/Alien.mkv","end":725.5,"duration":15}'
```

The `202 Accepted` response contains a `status_url`. Poll that URL with the same
authorization header until `status` is `complete` or `failed`. A completed job
contains `clip_url`, which can be given directly to a video player:

```json
{
  "id": "73abc123",
  "status": "complete",
  "filename": "Alien - 2026-08-22 12.30.00-ab12.mp4",
  "status_url": "http://127.0.0.1:8765/api/clips/jobs/73abc123",
  "clip_url": "http://127.0.0.1:8765/clips/Alien%20-....mp4?token=..."
}
```

Applications should keep the `path` returned by `GET /api/files` alongside the
playback URL and send that unchanged when creating a clip. No video data is
uploaded: StopAndGo reads and transcodes the original file locally on the
server. Existing clipping behavior—including filenames, HDR tone mapping,
H.264/AAC output, job concurrency, and clip catalog discovery—is shared by all
API clients.

When configured, authentication accepts `Authorization: Bearer <token>`. Media URLs include the token as a query parameter because mpv/FFmpeg must issue its own range requests.

## Test

```sh
python3 -m unittest discover -s tests -v
```

## Publishing to GitHub

The repository ignores `.env`, generated archives, Python caches, logs, and
common editor files. Before each push, use `git status --ignored` to confirm
that local configuration remains ignored. A Tailscale `100.x` address is not an
authentication secret and is unreachable without tailnet access, but keeping it
out of the repository avoids publishing network metadata and makes the project
portable. The application token is a credential and must never be committed.
