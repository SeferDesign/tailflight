# tailflight

Install an iOS build on your iPhone or iPad over Tailscale. Give it a built `.app` or an `.ipa`; it serves an install page on your tailnet, and you tap Install in Safari.

```sh
tailflight publish --app build/Debug-iphoneos/MyApp.app
```

```
Serving the build on your tailnet for 10 minutes.

  Open https://my-mac.my-tailnet.ts.net:38443 on the iPhone or iPad (Tailscale on) and tap Install.
```

The page shows the app's name and icon, version, build number, when it was built, an Install button and short instructions.

<p align="center"><img src="docs/install-page.png" alt="The install page on an iPhone: the Biz app icon, its name, version and build, an Install button, and numbered steps" width="300"></p>

## Requirements

- macOS. Python 3.9+, which pipx and uv find or fetch for you. There are no Python dependencies.
- Tailscale on the Mac, with HTTPS certificates turned on (admin console, DNS).
- A build for an iPhone or iPad, signed for over-the-air install: development (the device is registered to your developer account) or ad hoc. A simulator build, or one with no provisioning profile in it, is caught before it is sent.

Mac apps are not supported. iOS installs over the air from a link in Safari, and macOS has no such thing: a Mac app is shared as a `.app`, `.pkg` or `.dmg`, and an iOS app on a Mac comes from the App Store. A Mac build is refused with a message saying so.

## Install

With [pipx](https://pipx.pypa.io) or [uv](https://docs.astral.sh/uv/). Either gives it its own environment and Python, so it doesn't depend on whatever `python3` is first on your PATH.

```sh
pipx install git+https://github.com/SeferDesign/tailflight
# or
uv tool install git+https://github.com/SeferDesign/tailflight
```

Upgrade with `pipx upgrade tailflight` or `uv tool upgrade tailflight`.

To work on it, clone the repo and run `make install`, which does the same as an editable install from the checkout.

## Usage

```
tailflight publish [--app MyApp.app | --ipa MyApp.ipa] [options]
tailflight status
tailflight stop
```

With neither `--app` nor `--ipa`, `publish` serves the last build again. `--title`, `--icon` and `--step` still apply then; the options that describe a build (`--app-version`, `--build`, `--bundle-id`, `--built-at`) are refused, since nothing is being sent.

`status` says whether it is serving, until when and at what address, and shows the latest build. Run `tailflight publish --help` for every option.

| Option | |
|---|---|
| `--title` | Name on the page. Default: the app's. |
| `--icon` | SVG or PNG. Default: the largest icon inside the app. |
| `--app-version`, `--build`, `--bundle-id` | Override what the app reports. |
| `--built-at` | UTC time, `2026-12-19T18:13:00Z`. Default: now. |
| `--step "text"` | One line of instructions. Repeat for each. Replaces the defaults. |
| `--minutes` | How long to serve. Default 10, `0` until `stop`. Each publish restarts the clock. |
| `--out` | Folder to serve from, replaced on each send, so it must be new, empty or tailflight's. Default `build/ota`. |
| `--port` | HTTPS port on your tailnet name. Default 38443. Port 443 is refused, so it never touches anything else you serve. |
| `--local-port` | Local server behind it. Default 38444. |
| `--on-ready "cmd"` | Run a command once it's up. See below. |
| `--no-serve` | Skip Tailscale and serve on 127.0.0.1, to look at the page. |
| `--url` | With `--no-serve`, the address the page and manifest name. Default `http://127.0.0.1:<local port>`. |
| `--config` | A JSON file of options. Default: `tailflight.json` in this folder, if there is one. See below. |

## Using it from another repo

Put a `tailflight.json` in the repo root. Flags override it (`--app` or `--ipa` replaces either key), and paths in it are relative to the file.

```json
{
  "title": "My App",
  "icon": "assets/icon.svg",
  "out": "build/ota",
  "steps": ["Open this page in Safari.", "Tap Install."]
}
```

Every option can be a key: its flag with underscores. They are `app`, `ipa`, `title`, `icon`, `app_version`, `build`, `built_at`, `bundle_id`, `steps` (a list, for `--step`), `minutes`, `on_ready`, `out`, `port` and `local_port`. A key that is not one of these is reported and ignored.

Then the build script only needs to build and call:

```sh
tailflight publish --app "$APP"
```

The app name, bundle id, version and build number are read from the `.app`. Two apps on the default ports share them, so the last one sent is the one served. Give each its own `port` and `local_port` to serve both at once.

## On ready

`--on-ready` runs after the build is up, with these set:

`TAILFLIGHT_URL`, `TAILFLIGHT_INSTALL_LINK`, `TAILFLIGHT_TITLE`, `TAILFLIGHT_VERSION`, `TAILFLIGHT_BUILD`

Use it to send a push, post to chat, or copy the address. If it fails, the publish still succeeds.

## What gets served

In `--out`: `index.html`, `manifest.plist`, the `.ipa`, the icon, and `latest.json`:

```json
{"version": "1.2", "build": "2612190013", "short_version": "1.2", "bundle_id": "com.example.app",
 "built_at": "2026-12-19T18:13:00Z", "title": "My App", "ipa": "My-App-2612190013.ipa"}
```

The server also answers `/status.json` with `{"ipa_downloads": n}`. The count goes up when iOS fetches the IPA, which is the moment someone taps Install on its prompt. An app can poll `latest.json` to learn a newer build is waiting, and `/status.json` to know the install has started. A UTC timestamp (`date -u +%y%m%d%H%M`) makes a good build number, since a larger number is then a newer build.

Files are served by a small local server with Tailscale's HTTPS in front, because the Tailscale app is sandboxed and can't read your folders. That server stops itself when the time is up. `tailflight stop` ends it early and clears the Tailscale setting for the port.

### Who can reach it

Tailscale's `serve`, never `funnel`: nothing is on the public internet. But "your tailnet" is every device and person your Tailscale access controls let reach this Mac, not only your iPhone or iPad. On a shared tailnet that can include teammates, and anyone who can open the page can download the build. A development build can carry staging addresses and keys, so on a tailnet you share, restrict who can reach this Mac in your [access controls](https://tailscale.com/kb/1018/acls), or keep `--minutes` short.

## Development

```sh
make test
```

MIT licensed.
