# YouTube downloader deployment notes

The downloader is registered automatically as `plugins/ytdl.py` and is owner-only.

## Commands

- `/ytdl https://www.youtube.com/shorts/VIDEO_ID` — best available video.
- `/ytdl URL 1080p` — cap video height at 1080p.
- `/ytdl URL 720p` — cap video height at 720p.
- `/ytdl URL audio` — extract MP3 audio (requires FFmpeg).
- `/ytstatus` — show yt-dlp, Node, FFmpeg, cookie and local PO-token-provider status.
- `/setytcookies` — in a private chat with the bot, reply to a Netscape-format `cookies.txt` document.
- `/clearytcookies` — remove locally saved cookies. To disable environment cookies permanently, also remove `YT_COOKIES_B64` from Railway Variables.

The downloaded file is sent to the current group/topic when the command is run in a group. In a private chat, it is sent to the configured destination group (set with `/settarget`).

## Railway variables

Optional variables:

- `YT_COOKIES_B64`: Base64-encoded Netscape-format YouTube `cookies.txt`. Prefer a Railway secret variable. Never commit the cookie file or paste cookie contents into logs. Treat the file like an account password and upload it only in your private chat with the bot.
  - Windows PowerShell: `[Convert]::ToBase64String([IO.File]::ReadAllBytes("cookies.txt"))`
  - Linux/macOS: `base64 -w0 cookies.txt` (on macOS, use `base64 cookies.txt | tr -d '\n'`)
- `YT_COOKIES_FILE`: Alternative cookies file path. Defaults to `${DATA_DIR}/youtube_cookies.txt` (with `DATA_DIR` defaulting to `data`).
- `DATA_DIR`: Use your Railway persistent volume path if you want `/setytcookies` uploads to survive restarts/redeploys.
- `YTDL_POT_PROVIDER_URL`: Defaults to `http://127.0.0.1:4416`; normally do not change it.
- `YT_MAX_FILE_MB`: Optional maximum download size. `0` means no application-level cap.
- `YT_SOCKET_TIMEOUT`: Network timeout in seconds; defaults to `25`.

The Docker image builds the bgutil provider at version `2.0.2` and installs the matching Python plugin at the same version. The service listens only on `127.0.0.1:4416` inside the container. Do not expose port `4416` publicly or add it as a Railway public service port.

## Why this may still fail on Railway

The bgutil plugin/provider supplies YouTube Proof-of-Origin (PO) tokens for supported player clients (especially `mweb`). The current yt-dlp guide recommends using a PO-token provider plugin for `mweb` GVS requests, and notes that tokens are client/context specific. A valid PO token does **not** guarantee that a server IP passes YouTube's independent bot checks. Railway may still be rejected because of its datacenter IP reputation or an account/session challenge. The downloader therefore logs each player-client attempt and its actual failure category; it does not claim to bypass an IP-level block.

If `/ytstatus` says the provider is not reachable, check the `BGUTIL` startup lines in Railway Deploy Logs and rebuild using the Dockerfile in this project. If it says reachable but YouTube still returns `Sign in to confirm you're not a bot`, the provider is running but YouTube is continuing to reject that extraction context/IP.

## Rebuild

Use the Dockerfile as Railway's builder/deployment source and trigger a fresh deployment after committing the updated files. Do not deploy only the new Python module: the Dockerfile and requirements install/run the token provider.
