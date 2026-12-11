# MeshCore CFW Builder

Open the [live MeshCore flasher](https://meshcore-flasher.thebuzzard.uk/) to choose a [firmware branch](https://github.com/ElectroMW/MeshCore), board, and firmware type. **BBN Firmware** selects `spam9b-any-region` when that branch is available.

The builder compiles firmware with PlatformIO, streams build logs, and offers firmware downloads. Supported ESP32 devices can also be flashed from the builder using a Web Serial–capable browser. The builder refreshes its hardware catalog every 15 minutes for `main` and branches opened since startup. It keeps the latest successful catalog if a refresh fails.

![MeshCore CFW Builder](Screenshot.png)

## Custom build flags

The form shows flags for the selected firmware type. Empty fields leave firmware defaults in place.

| Firmware type | Flags |
| --- | --- |
| Repeater, Room Server, and hybrid | `ADVERT_NAME`, `ADVERT_LAT`, `ADVERT_LON`, `ADMIN_PASSWORD` |
| Room Server and hybrid | `ROOM_PASSWORD` |
| BLE Companion | `BLE_PIN_CODE` |
| Wi-Fi Companion | `WIFI_SSID`, `WIFI_PWD` |

Firmware may prefer settings saved on the device over compile-time defaults. In particular, some display-equipped companions use `123456` to request a random BLE PIN when no PIN is saved.

## Run with Docker

```sh
docker compose up -d --build
```

Open [https://localhost:5000](https://localhost:5000). The default certificate is self-signed. PlatformIO downloads are cached in the named `pio-cache` volume.

| Variable | Default | Purpose |
| --- | --- | --- |
| `HOST` | `0.0.0.0` in Docker | Listen address |
| `PORT` | `5000` | Listen port |
| `MESHCORE_REPO_URL` | `https://github.com/meshcore-dev/MeshCore.git` | Public GitHub firmware source repository. The live deployment uses ElectroMW/MeshCore. |
| `SSL_ADHOC` | `true` | Set to `false` for plain HTTP. |
| `SSL_CERT` and `SSL_KEY` | Unset | Certificate and key paths for HTTPS. |

For local development, run `pip install -r requirements.txt` and `python app.py`. The app allows two concurrent builds and keeps build artifacts in a temporary directory.

## Live deployment

The GitHub Actions **Tests** workflow runs backend and browser tests. A VPS systemd timer checks `main` every two minutes and deploys its exact commit after those checks pass. The server builds an image tagged with the commit SHA, waits for the new container's HTTPS health check, and rolls back to the previous image if startup fails. A separate timer restarts the container if Docker marks it unhealthy after three failed checks.

The production Compose configuration and systemd units are in [deploy/](deploy/). On the VPS the scripts are installed under `/opt/meshcore-flasher`, and the timers are named `meshcore-flasher-release.timer` and `meshcore-flasher-watchdog.timer`. The production Compose project keeps using the same PlatformIO cache volume across releases.

The release timer defers container replacement while any firmware build is running or queued. During replacement, the builder briefly declines new compile requests. Firmware built without custom flags is reused for the same repository, branch, firmware commit, and target environment, including after container replacement. PlatformIO can also reuse compiled objects for default builds. Custom firmware is built separately because its flags can contain credentials. Build job URLs are temporary.

PlatformIO's package and toolchain volume survives releases. For disk maintenance, inspect `pio system prune --dry-run` and use `pio system prune --cache --force` under the deployment build lock to clear download and temporary caches while retaining installed toolchains.
