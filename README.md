# MeshCore CFW Builder

Open the [live MeshCore flasher](https://meshcore-flasher.thebuzzard.uk/) to choose a [firmware branch](https://github.com/ElectroMW/MeshCore), board, and firmware type. **BBN Firmware** selects `bbn-brew` when that branch is available. The selector starts with [ElectroMW releases](https://github.com/ElectroMW/MeshCore/releases), followed by branches and published stable [official MeshCore releases](https://github.com/meshcore-dev/MeshCore/releases). Selecting a release builds from its tagged source and loads the hardware targets available at that version.

The builder compiles firmware with PlatformIO, streams build logs, and offers firmware downloads. Supported ESP32 devices can also be flashed from the builder using a Web Serial–capable browser. The builder checks `main` and branches opened since startup for changes about every two minutes, then reloads a hardware catalog when its source revision changes. It keeps the latest successful catalog if a refresh fails.

### nRF52 DFU

In Chrome or Edge, connect the board over USB, choose **Enter DFU Mode**, then click **Flash Device via USB** and select the bootloader port. For boards that require a manual reset, follow their bootloader instructions before selecting the port.

If either USB step fails, the builder opens **Use a UF2 file instead** when a UF2 is available. On boards that use a double reset, tap **RESET** twice quickly, wait for the bootloader drive, and copy the UF2 file onto it. **Other firmware files** holds the original DFU ZIP and HEX when available. Browsers without Web Serial get a download-first flow.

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

Changes to `main` are deployed after the automated backend and browser tests pass. Releases wait for queued and running firmware builds to finish. Routine cleanup clears temporary PlatformIO data while the builder is idle and keeps installed toolchains.

Default firmware is cached by source revision and target, and eligible builds can reuse compiled objects. Firmware with custom flags is built separately because those flags can contain credentials. Build job URLs are temporary.


### Firmware cache limits

The builder checks the cached firmware every five minutes and before writing
a new cache entry. It expires unused entries after 14 days and evicts the
oldest entries first to stay under 256 MiB or regain a 2 GiB free-space
reserve. Tune those defaults with `MESHCORE_FIRMWARE_CACHE_DAYS`,
`MESHCORE_FIRMWARE_CACHE_MIB`, and `MESHCORE_CACHE_MIN_FREE_MIB`.
Cached downloads stay available to jobs already handed to browsers. Finished
jobs that have not been downloaded expire after 30 minutes. The host's
existing PlatformIO maintenance still manages the separate compiler caches.
