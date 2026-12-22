# MeshCore CFW Builder

Open the [live MeshCore flasher](https://meshcore-flasher.thebuzzard.uk/) to choose a [firmware branch](https://github.com/ElectroMW/MeshCore), board, and firmware type. **BBN Firmware** selects `bbn-brew` when that branch is available. The selector starts with [ElectroMW releases](https://github.com/ElectroMW/MeshCore/releases), followed by branches and published stable [official MeshCore releases](https://github.com/meshcore-dev/MeshCore/releases). Selecting a release builds from its tagged source and loads the hardware targets available at that version.

The builder compiles firmware with PlatformIO, streams build logs, and offers firmware downloads. Supported ESP32 devices can also be flashed from the builder using a Web Serial–capable browser. The builder checks `main` and branches opened since startup for changes about every two minutes, then reloads a hardware catalog when its source revision changes. It keeps the latest successful catalog if a refresh fails.

### nRF52 DFU

For supported nRF52 boards, build the firmware and download the Intel HEX file. On boards that support a 1200-baud USB reset, **Enter DFU Mode** in Chrome or Edge can reboot the board into its bootloader. Use the board's documented update tool and firmware format to install the update. When PlatformIO generates a DFU ZIP for the selected board, the builder offers that package alongside the HEX download. Use the ZIP with a compatible DFU tool.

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
