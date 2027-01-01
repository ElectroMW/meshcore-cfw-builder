"""
MeshCore Firmware Web Builder
Clones the latest MeshCore from GitHub, applies custom flags, builds, and serves the merged .bin
"""

import http.client
import configparser
import hashlib
import io
import os
import re
import json
import uuid
import zipfile
import shutil
import subprocess
import sys
import threading
import tempfile
import time
import queue
import unicodedata
import urllib.request
from urllib.error import HTTPError
from urllib.parse import quote
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from flask import Flask, render_template, request, jsonify, send_file, Response, stream_with_context
from werkzeug.serving import ThreadedWSGIServer, generate_adhoc_ssl_context, load_ssl_context

import logging
logging.getLogger('werkzeug').setLevel(logging.ERROR)  # no per-request logs

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 16 * 1024

GITHUB_URL = "https://github.com/meshcore-dev/MeshCore.git"
RELEASE_PREFIX = "release:"
REPO_RELEASE_PREFIX = "repo-release:"
RELEASE_PREFIXES = (RELEASE_PREFIX, REPO_RELEASE_PREFIX)

# Allow operators to override the firmware source repository via environment variable.
# Example: docker run -e MESHCORE_REPO_URL=https://github.com/myfork/MeshCore.git ...
MESHCORE_REPO_URL = os.environ.get("MESHCORE_REPO_URL", GITHUB_URL).strip()

# Locate the PlatformIO executable — works on both Windows (dev) and Linux (Docker)
if os.name == "nt":  # Windows
    PIO_EXE = str(Path.home() / ".platformio" / "penv" / "Scripts" / "pio.exe")
else:               # Linux / Docker
    import shutil as _shutil
    PIO_EXE = _shutil.which("pio") or str(Path.home() / ".platformio" / "penv" / "bin" / "pio")

BUILDS_DIR = Path(tempfile.gettempdir()) / "meshcore_builds"
BUILDS_DIR.mkdir(exist_ok=True)

# Extra example folders bundled with this app that may not be in the GitHub repo
EXTRA_EXAMPLES_DIR = Path(__file__).parent / "extra_examples"

# ── Startup: wipe any leftover build dirs from previous runs ─────────────────
for _old in BUILDS_DIR.iterdir():
    try:
        shutil.rmtree(_old, ignore_errors=True)
    except Exception:
        pass

# ── Concurrency limit ───────────────────────────────────────────────────────
MAX_PENDING_BUILDS = 10
MAX_CONCURRENT_BUILDS = 2          # max pio processes running at the same time
build_semaphore = threading.Semaphore(MAX_CONCURRENT_BUILDS)

# ── Build registry ──────────────────────────────────────────────────────────
# job_id -> { status, log_queue, bin_path, error, env_id }
builds: dict[str, dict] = {}
builds_lock = threading.Lock()
build_slots_changed = threading.Condition(builds_lock)

# ── Build result cache ───────────────────────────────────────────────────────
# Successful builds that used no custom flags are cached so identical requests
# (same variant, firmware type, branch, and HEAD commit) are served instantly
# without re-running PlatformIO.  Builds with any custom flags are never
# written to the cache.
BUILD_CACHE_DIR = Path(os.environ.get("MESHCORE_BUILD_CACHE_DIR", Path(tempfile.gettempdir()) / "meshcore_build_cache"))
BUILD_CACHE_DIR.mkdir(parents=True, exist_ok=True)
BUILD_CACHE: dict[str, dict] = {}
BUILD_CACHE_LOCK = threading.Lock()
MAINTENANCE_LOCK_PATH = os.environ.get("MESHCORE_MAINTENANCE_LOCK")
PIO_OBJECT_CACHE = os.environ.get("MESHCORE_PIO_OBJECT_CACHE")
FIRMWARE_CACHE_MAX = int(os.environ.get("MESHCORE_FIRMWARE_CACHE_MIB", "256")) * 1024**2
FIRMWARE_CACHE_AGE = int(os.environ.get("MESHCORE_FIRMWARE_CACHE_DAYS", "14")) * 86400
FIRMWARE_CACHE_MIN_FREE = int(os.environ.get("MESHCORE_CACHE_MIN_FREE_MIB", "2048")) * 1024**2
RESULT_LIFETIME = 30 * 60
ARTIFACT_PATHS = ("bin_path", "zip_path", "uf2_path")


def _cached_firmware(key, job_dir=None):
    with BUILD_CACHE_LOCK:
        cached = BUILD_CACHE.get(key)
        if cached is None:
            try:
                cached = json.loads((BUILD_CACHE_DIR / key / "result.json").read_text())
            except (OSError, ValueError):
                return None
        if not Path(cached["bin_path"]).is_file():
            return None
        if any(cached.get(field) and not Path(cached[field]).is_file() for field in ARTIFACT_PATHS[1:]):
            return None
        if job_dir is not None:
            # Cache eviction must not invalidate a job already handed to a browser.
            snapshot = dict(cached)
            try:
                job_dir.mkdir()
                for field in ARTIFACT_PATHS:
                    if not cached.get(field):
                        continue
                    source = Path(cached[field])
                    dest = job_dir / source.name
                    try:
                        os.link(source, dest)
                    except OSError:
                        shutil.copyfile(source, dest)
                    snapshot[field] = str(dest)
                metadata = BUILD_CACHE_DIR / key / "result.json"
                if metadata.exists():
                    os.utime(metadata)
            except OSError:
                shutil.rmtree(job_dir, ignore_errors=True)
                return None
            return snapshot
        return cached


def _trim_firmware_cache(reserve=0):
    """Called with BUILD_CACHE_LOCK held."""
    now = time.time()
    entries = []
    for entry in BUILD_CACHE_DIR.iterdir():
        if not re.fullmatch(r"[a-f0-9]{64}", entry.name) or entry.is_symlink() or not entry.is_dir():
            continue
        metadata = entry / "result.json"
        files = [path for path in entry.iterdir() if path.is_file() and not path.is_symlink()]
        touched = metadata.stat().st_mtime if metadata in files else entry.stat().st_mtime
        entries.append((touched, sum(path.stat().st_size for path in files), entry))

    total = sum(size for _, size, _ in entries)
    free = shutil.disk_usage(BUILD_CACHE_DIR).free
    for touched, size, entry in sorted(entries):
        within_budget = total + reserve <= FIRMWARE_CACHE_MAX and free >= FIRMWARE_CACHE_MIN_FREE + reserve
        if now - touched < FIRMWARE_CACHE_AGE and within_budget:
            break
        shutil.rmtree(entry)
        BUILD_CACHE.pop(entry.name, None)
        total -= size
        free = shutil.disk_usage(BUILD_CACHE_DIR).free
    return total + reserve <= FIRMWARE_CACHE_MAX and free >= FIRMWARE_CACHE_MIN_FREE + reserve


def _prune_results():
    cutoff = time.time() - RESULT_LIFETIME
    with builds_lock:
        expired = [job_id for job_id, job in builds.items() if job.get("finished_at", float("inf")) < cutoff]
        for job_id in expired:
            del builds[job_id]
    for job_id in expired:
        shutil.rmtree(BUILDS_DIR / job_id, ignore_errors=True)
    with BUILD_CACHE_LOCK:
        _trim_firmware_cache()


def _maintain_results():
    while True:
        try:
            _prune_results()
        except OSError:
            app.logger.exception("Could not clean up firmware results")
        time.sleep(300)


def _save_cached_firmware(key, bin_path, zip_path, arch, env_id, version="", uf2_path=None):
    entry = BUILD_CACHE_DIR / key
    artifacts = list(zip(ARTIFACT_PATHS, (bin_path, zip_path, uf2_path)))
    with BUILD_CACHE_LOCK, tempfile.TemporaryDirectory(dir=BUILD_CACHE_DIR) as staging:
        if (entry / "result.json").exists():
            return
        reserve = sum(path.stat().st_size for _, path in artifacts if path is not None)
        if not _trim_firmware_cache(reserve):
            return
        entry.mkdir(exist_ok=True)
        stage = Path(staging)
        result = {"arch": arch, "env_id": env_id, "zip_path": None, "version": version}
        for field, path in artifacts:
            if path is not None:
                dest = entry / path.name
                shutil.copy2(path, stage / path.name)
                (stage / path.name).replace(dest)
                result[field] = str(dest)
        metadata = stage / "result.json"
        metadata.write_text(json.dumps(result))
        metadata.replace(entry / metadata.name)
        BUILD_CACHE[key] = result


def _build_cache_key(variant: str, firmware_type: str, branch: str, commit: str = "", env_id: str = "", *, arch: str = "") -> str:
    """Return a stable hex digest for a (variant, firmware_type, branch, commit) combination.

    Builds that use custom flags are never cached, so flags are not included
    in the key.  The commit hash is resolved via ``_get_branch_head_commit``
    (git ls-remote — no checkout required).
    """
    canonical = json.dumps(
        {"variant": variant, "firmware_type": firmware_type, "branch": branch, "commit": commit,
         "repo": _firmware_source(branch)[0], "env": env_id,
         "format": 3 if arch == ARCH_NRF52 else 2 if arch == ARCH_RP2040 else 1},
        sort_keys=True,
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def _firmware_source(selection: str) -> tuple[str, str]:
    if selection.startswith(REPO_RELEASE_PREFIX):
        return MESHCORE_REPO_URL, "refs/tags/" + selection.removeprefix(REPO_RELEASE_PREFIX)
    if selection.startswith(RELEASE_PREFIX):
        return GITHUB_URL, "refs/tags/" + selection.removeprefix(RELEASE_PREFIX)
    return MESHCORE_REPO_URL, "refs/heads/" + selection


def _get_branch_head_commit(branch: str) -> str:
    """Resolve a branch or release tag to a commit without checking it out."""
    repo_url, ref = _firmware_source(branch)
    peeled_ref = ref + "^{}"
    try:
        result = subprocess.run(
            ["git", "ls-remote", repo_url, ref, peeled_ref],
            capture_output=True, text=True, timeout=10, encoding="utf-8", errors="replace",
        )
        if result.returncode == 0:
            refs = {}
            for line in result.stdout.splitlines():
                commit, _, name = line.partition("\t")
                if name in (ref, peeled_ref) and re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", commit):
                    refs[name] = commit
            return refs.get(peeled_ref, refs.get(ref, ""))
    except (subprocess.TimeoutExpired, OSError, ValueError):
        pass
    return ""


RELEASES_LOCK = threading.Lock()
RELEASES_CACHE: dict[tuple[str, str, bool], tuple[float, dict[str, str]]] = {}
# The standard MeshCore version each release says it is based on ("... based on MeshCore v1.19.0."), by tag.
RELEASE_BASES: dict[str, str] = {}
MESHCORE_BASE = re.compile(r"\bbased on (?:standard )?MeshCore (v\d+\.\d+\.\d+)\b", re.I)


def _get_releases(repo_url: str, *, include_prereleases: bool = False,
                  require_images: bool = False) -> dict[str, str]:
    """List published releases from a configured GitHub repository."""
    repo = _parse_github_repo(repo_url)
    if repo is None:
        return {}
    owner, name = repo
    all_key = (owner.lower(), name.lower(), include_prereleases, False)
    key = (owner.lower(), name.lower(), include_prereleases, require_images)
    with RELEASES_LOCK:
        refresh_at, cached = RELEASES_CACHE.get(key, (0, {}))
        if time.monotonic() < refresh_at:
            return cached

    try:
        releases = {}
        with_images = {}
        page = 1
        while True:
            url = f"https://api.github.com/repos/{owner}/{name}/releases?per_page=100&page={page}"
            req = urllib.request.Request(url, headers={"User-Agent": "MeshCore-Builder/1.0"})
            with urllib.request.urlopen(req, timeout=8) as response:
                entries = json.load(response)
            for item in entries:
                if item["draft"] or (item["prerelease"] and not include_prereleases):
                    continue
                tag = item["tag_name"]
                date = (item.get("published_at") or "")[:10]
                releases[tag] = date
                base = MESHCORE_BASE.search(item.get("body") or "")
                if base:
                    with RELEASES_LOCK:
                        RELEASE_BASES[tag] = base.group(1)
                if require_images and _prebuilt_family(tag):
                    try:
                        if _collect_prebuilt_targets(item.get("assets", [])):
                            with_images[tag] = date
                    except (ValueError, KeyError, TypeError):
                        app.logger.warning("Could not index release images for %s", tag)
            if len(entries) < 100:
                break
            page += 1
        refresh_delay = 900
        if require_images:
            with RELEASES_LOCK:
                RELEASES_CACHE[all_key] = (time.monotonic() + refresh_delay, releases)
            releases = with_images
            refresh_delay = 180
    except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError) as exc:
        app.logger.warning("Firmware release lookup failed for %s/%s: %s", owner, name, exc)
        releases = cached
        refresh_delay = 60

    with RELEASES_LOCK:
        RELEASES_CACHE[key] = (time.monotonic() + refresh_delay, releases)
    return releases


def _get_official_releases() -> dict[str, str]:
    return _get_releases(GITHUB_URL)


PREBUILT_FAMILIES = {   # shown in this order
    "bbn": ("BBN Brew (NOC Schema 2 + various features)", "bbn-brew-v", "bbn-brew"),
    "noc02": ("NOC Schema 2 (NOC + JHubert’s filters + Dale’s Spam 9 Model)", "noc-schema-02-v",
              "repeater-filter-noc-schema-02"),
    "noc01": ("NOC Schema 1 (NOC + JHubert’s filters + JHubert’s Spamguard model)", "noc-schema-01-v",
              "repeater-filter-noc-schema-01"),
}
PREBUILT_ASSET = re.compile(r"(?P<env>[A-Za-z0-9_-]{1,100})--(?P<arch>esp32|nrf52|rp2040|stm32)\.(?P<format>bin|zip|uf2|hex)")
WIFI_UPDATE_ASSET = re.compile(r"(?P<env>[A-Za-z0-9_-]{1,100})--esp32-wifi-update\.bin")
LEGACY_PREBUILT_ASSET = re.compile(
    r"(?P<env>[A-Za-z0-9_-]{1,100}?)-(?P<version>v[0-9]+\.[0-9]+(?:\.[0-9]+)?(?:[-.][A-Za-z0-9]+)*?)"
    r"(?P<merged>-merged)?\.(?P<format>bin|zip|uf2|hex)", re.IGNORECASE,
)
PREBUILT_ROLE = re.compile(r"[-_](?:companion_radio_(?:usb|ble)|room_server|repeater(?:_.+)?)$", re.IGNORECASE)
CUSTOM_REPEATER_ROLE = re.compile(r"[-_]repeater_(?:bridge|observer|room_hybrid)(?:_|$)", re.IGNORECASE)
PREBUILT_FORMATS = {"esp32": {"bin"}, "nrf52": {"zip", "uf2", "hex"},
                    "rp2040": {"uf2"}, "stm32": {"hex", "bin"}}
PREBUILT_LIMIT = 16 * 1024**2
PREBUILT_CACHE = {}


def _prebuilt_family(tag):
    return next((key for key, (_, prefix, _) in PREBUILT_FAMILIES.items()
                 if re.fullmatch(re.escape(prefix) + r"[0-9][A-Za-z0-9._-]{0,79}", tag)), None)


def _is_prebuilt_target(env):
    return (PREBUILT_ROLE.search(env) is not None and
            CUSTOM_REPEATER_ROLE.search(env) is None and not env.lower().endswith("_ota"))


def _collect_prebuilt_targets(assets):
    filenames = [asset["name"] for asset in assets
                 if asset["state"] == "uploaded" and 0 < asset["size"] <= PREBUILT_LIMIT]
    targets = {}
    legacy = {}
    wifi_updates = {}
    for filename in filenames:
        wifi = WIFI_UPDATE_ASSET.fullmatch(filename)
        if wifi:
            wifi_updates[wifi.group("env")] = filename
            continue
        match = PREBUILT_ASSET.fullmatch(filename)
        if not match:
            match = LEGACY_PREBUILT_ASSET.fullmatch(filename)
            if match:
                env, version, merged, kind = match.group("env", "version", "merged", "format")
                if _is_prebuilt_target(env) and not version.lower().endswith("-seed"):
                    legacy.setdefault(env, {}).setdefault(version, {})["merged" if merged else kind] = filename
            continue
        env, arch, kind = match.group("env", "arch", "format")
        if not _is_prebuilt_target(env) or kind not in PREBUILT_FORMATS[arch]:
            continue
        target = targets.setdefault(env, {"env": env, "arch": arch, "assets": {}})
        if target["arch"] != arch:
            raise ValueError("Conflicting release architectures for one target")
        target["assets"][kind] = filename

    for env, versions in legacy.items():
        if env in targets or len(versions) != 1:
            continue
        files = next(iter(versions.values()))
        if files.get("merged", "").lower().endswith(".bin"):
            arch, assets = "esp32", {"bin": files["merged"]}
        elif "zip" in files:
            arch = "nrf52"
            assets = {kind: files[kind] for kind in ("zip", "uf2", "hex") if kind in files}
        elif "uf2" in files:
            arch, assets = "uf2", {"uf2": files["uf2"]}
        elif "hex" in files:
            arch, assets = "hex", {"hex": files["hex"]}
        else:
            continue
        targets[env] = {"env": env, "arch": arch, "assets": assets}

    # The app-only Wi-Fi update file is never the USB image. It is offered only next to an
    # ESP32 target that already has its USB file, and only as its own "wifi_update" kind.
    for env, filename in wifi_updates.items():
        target = targets.get(env)
        if target and target["arch"] == "esp32" and "bin" in target["assets"]:
            target["assets"]["wifi_update"] = filename
    return targets


def _prebuilt_targets(tag):
    repo = _parse_github_repo(MESHCORE_REPO_URL)
    if (not repo or not _prebuilt_family(tag) or
            tag not in _get_releases(MESHCORE_REPO_URL, include_prereleases=True)):
        return None
    owner, name = repo
    cache_key = (owner, name, tag)
    with RELEASES_LOCK:
        expires, cached = PREBUILT_CACHE.get(cache_key, (0, []))
        if time.monotonic() < expires:
            return cached

    url = f"https://api.github.com/repos/{owner}/{name}/releases/tags/{quote(tag, safe='')}"
    req = urllib.request.Request(url, headers={"User-Agent": "MeshCore-Builder/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=8) as response:
            release = json.load(response)
    except HTTPError as exc:
        if exc.code != 404:
            raise
        return None
    if release["draft"] or release["tag_name"] != tag:
        return None

    targets = _collect_prebuilt_targets(release["assets"])
    result = sorted(targets.values(), key=lambda target: target["env"].casefold())
    for target in result:
        env = target["env"]
        split = next(((_variant_folder_to_label(env[:-len(suffix)]), role)
                      for suffix, role, _ in ENV_SUFFIXES if env.lower().endswith(suffix)), None)
        target["label"] = f"{split[0]} · {split[1]}" if split else _variant_folder_to_label(env)
        target["hardware"], target["role"] = split or (target["label"], "Default")
    with RELEASES_LOCK:
        if len(PREBUILT_CACHE) >= 48:
            PREBUILT_CACHE.pop(next(iter(PREBUILT_CACHE)))
        PREBUILT_CACHE[cache_key] = (time.monotonic() + (300 if result else 45), result)
    return result


def _read_prebuilt_file(owner, repo, tag, filename, limit):
    url = f"https://github.com/{owner}/{repo}/releases/download/{quote(tag, safe='')}/{quote(filename, safe='')}"
    req = urllib.request.Request(url, headers={"User-Agent": "MeshCore-Builder/1.0"})
    with urllib.request.urlopen(req, timeout=20) as response:
        data = response.read(limit + 1)
    if not 0 < len(data) <= limit:
        raise ValueError("Invalid release asset size")
    return data


# ── Variant / environment discovery ─────────────────────────────────────────
# Firmware types we expose, matched against env names in each variant ini.
# _repeater_room_hybrid is matched first (before _repeater) to avoid false match.
ENV_SUFFIXES = [
    ("_companion_radio_ble",     "Companion Radio \u2013 BLE",      "companion_radio_ble"),
    ("_companion_radio_wifi",    "Companion Radio \u2013 WiFi",     "companion_radio_wifi"),
    ("_companion_radio_usb",     "Companion Radio \u2013 USB",      "companion_radio_usb"),
    ("_room_server",             "Room Server",                  "room_server"),
    ("_repeater_room_hybrid",    "Repeater + Room Server",       "repeater_room_hybrid"),
    ("_repeater",                "Repeater",                     "repeater"),
]

# Map PlatformIO platform identifiers → short architecture names shown in the UI.
ARCH_ESP32  = "esp32"
ARCH_NRF52  = "nrf52"
ARCH_RP2040 = "rp2040"
ARCH_STM32  = "stm32"

PLATFORM_ARCH_MAP = {
    "espressif32": ARCH_ESP32,
    "nordicnrf52": ARCH_NRF52,
}

# The root platformio.ini defines base sections whose names encode the architecture.
# Stripping the "_base" suffix gives the arch name (e.g. "esp32_base" → "esp32").
BASE_SECTION_ARCH_MAP = {
    "esp32_base":  ARCH_ESP32,
    "esp32c6_base": ARCH_ESP32,
    "nrf52_base":  ARCH_NRF52,
    "rp2040_base": ARCH_RP2040,
    "stm32_base":  ARCH_STM32,
}

VARIANT_CACHE_LOCK         = threading.Lock()
VARIANT_READY              = threading.Event()

# Per-branch caches  – branch name → list-of-variant-dicts (or None while loading)
BRANCH_VARIANT_CACHE:     dict[str, list | None] = {}
BRANCH_VARIANT_REVISIONS: dict[str, str] = {}
BRANCH_ENV_TO_VARIANT:    dict[str, dict]        = {}  # env_id → variant folder
BRANCH_ENV_TYPE_MAP:      dict[str, dict]        = {}  # env_id → type_key
BRANCH_ENV_INJECT_INFO:   dict[str, dict]        = {}  # env_id → inject_info
BRANCH_ENV_ARCH_MAP:      dict[str, dict]        = {}  # env_id → arch

# Keep a plain reference to the default-branch cache for routes that don't specify a branch
VARIANT_CACHE: list | None = None   # None = not yet loaded (legacy alias for default branch)
ENV_TO_VARIANT: dict       = {}     # env_id → variant folder name  (default branch)
ENV_TYPE_MAP:   dict       = {}     # env_id → type_key             (default branch)
ENV_INJECT_INFO: dict      = {}     # env_id → inject_info          (default branch)
ENV_ARCH_MAP:   dict       = {}     # env_id → arch                 (default branch)


def _variant_folder_to_label(name: str) -> str:
    """heltec_v3 → 'Heltec V3',  lilygo_tbeam_supreme_SX1262 → 'LilyGo TBeam Supreme SX1262'"""
    UPPER_WORDS = {
        "sx1262", "sx1268", "sx1276", "ble", "usb", "gps", "nrf", "nrf52",
        "rp2040", "esp32", "stm32", "e22", "ct62", "c3", "c6", "s3", "l1",
        "v2", "v3", "v4", "m1", "m2", "m3", "m5", "m6", "tft", "wsl3", "rs232", "dfu",
    }
    parts = re.split(r'[-_]', name)
    result = [p.upper() if p.lower() in UPPER_WORDS else p.capitalize() for p in parts if p]
    return ' '.join(result)


def _env_matches_suffix(env_name: str, suffix: str) -> bool:
    """Return True if env_name (possibly with trailing underscore) ends with suffix."""
    return env_name.rstrip('_').lower().endswith(suffix.lower())


def _radio_flags(content: str, shared_config: str) -> dict[str, tuple[bool, bool, bool]]:
    """Resolve companion flags through local and shared PlatformIO sections."""
    config = configparser.ConfigParser(
        interpolation=None, strict=False, inline_comment_prefixes=(";", "#"),
    )
    try:
        for source in (shared_config, content):
            config.read_string(source)
    except configparser.Error:
        return {}

    def resolve(section, option, seen=frozenset()):
        key = (section, option)
        if key in seen or not config.has_section(section):
            return None
        seen = seen | {key}
        value = config.get(section, option, fallback=None)
        if value is not None:
            return re.sub(
                r"\$\{([^}]+)\.([^}.]+)\}",
                lambda match: resolve(*match.groups(), seen) or "",
                value,
            )
        parents = re.split(r"[,\s]+", config.get(section, "extends", fallback="").strip())
        for parent in reversed(parents):
            value = resolve(parent, option, seen)
            if value is not None:
                return value
        return None

    modes = {}
    for env in config.sections():
        if not env.startswith("env:"):
            continue
        def flags(option):
            value = resolve(env, option)
            return value if value is not None else resolve("env", option) or ""

        enabled = set(re.findall(r"(?:^|\s)-D\s*([A-Z_0-9]+)(?==|\s|$)", flags("build_flags")))
        removed = set(re.findall(r"(?:^|\s)-[DU]\s*([A-Z_0-9]+)(?==|\s|$)", flags("build_unflags")))
        removed.update(re.findall(r"(?:^|\s)-U\s*([A-Z_0-9]+)(?=\s|$)", flags("build_flags")))
        active = enabled - removed
        radio = re.findall(r"(?:^|\s)-D\s*RADIO_CLASS=([^\s]+)", flags("build_flags"))
        modes[env[4:]] = (
            "BLE_PIN_CODE" in active, "ENABLE_WIFI_INTERFACE" in active,
            radio == ["CustomSX1276"] and "RADIO_CLASS" in active,
        )
    return modes


def _is_bbn_brew_source(selection: str) -> bool:
    return selection == "bbn-brew" or selection.startswith(f"{REPO_RELEASE_PREFIX}bbn-brew-v")


def _variant_environments(folder: str, content: str, branch: str = "", shared_config: str = "") -> list[dict]:
    """List the PlatformIO targets for each supported firmware role."""
    groups = {role: [] for _, _, role in ENV_SUFFIXES}
    folder_prefix = folder.replace("-", "_").casefold()
    radio_flags = _radio_flags(content, shared_config)

    for env_id in dict.fromkeys(re.findall(r"^\[env:([^\]]+)\]", content, re.MULTILINE)):
        name = env_id.rstrip("_")
        for suffix, label, role in ENV_SUFFIXES:
            match = re.search(re.escape(suffix) + r"(?=_|$)", name, re.IGNORECASE)
            if not match:
                continue
            before, after = name[:match.start()], name[match.end():].strip("_")
            if before.replace("-", "_").casefold().startswith(folder_prefix + "_"):
                before = before[len(folder_prefix) + 1:]
            qualifier = _variant_folder_to_label("_".join(filter(None, (before, after))))
            qualifier = re.sub(r"(\d+)dbm\b", r"\1 dBm", qualifier, flags=re.IGNORECASE)
            env = {"id": env_id, "label": label, "type": role, "arch": _detect_env_arch(content, env_id)}
            ble, wifi, sx1276 = radio_flags.get(env_id, (False, False, False))
            if sx1276:
                env["sx1276"] = True
            if _is_bbn_brew_source(branch) and role in ("companion_radio_ble", "companion_radio_wifi"):
                if ble and wifi:
                    env["label"] = "Companion Radio – BLE + Wi-Fi"
                    env["combined_wifi"] = True
                elif wifi and not ble:
                    env["label"] = "Companion Radio – Wi-Fi only"
            groups[role].append((env, qualifier))
            break

    matching = []
    for group in groups.values():
        if len(group) > 1:
            qualifiers = [qualifier for _, qualifier in group]
            for env, qualifier in group:
                if qualifiers.count(qualifier) > 1:
                    qualifier = env["id"]
                env["label"] += f" — {qualifier}"
        matching.extend(env for env, _ in group)

    # The synthetic hybrid uses a shared base section. On a board with multiple
    # repeater or room-server targets, that base can omit hardware-specific settings.
    repeaters = [env for env, _ in groups["repeater"] if _env_matches_suffix(env["id"], "_repeater")]
    room_servers = [env for env, _ in groups["room_server"] if _env_matches_suffix(env["id"], "_room_server")]
    if len(repeaters) == 1 and len(room_servers) == 1 and not groups["repeater_room_hybrid"]:
        repeater = repeaters[0]
        hybrid_id = repeater["id"].rstrip("_")[:-len("_repeater")] + "_repeater_room_hybrid"
        matching.append({
            "id": hybrid_id,
            "label": "Repeater + Room Server",
            "type": "repeater_room_hybrid",
            "arch": repeater["arch"],
            "inject": True,
            "base_section": _find_variant_base_section(content),
            "repeater_env_id": repeater["id"],
        })
    return matching


def _detect_arch(content: str) -> str:
    """Return the short architecture name detected from a platformio.ini content string.

    Checks for ``extends = <arch>_base`` directives first — base sections with that
    naming convention are defined in the root platformio.ini and encode the arch in
    their name.  Falls back to searching for a ``platform = ...`` line directly.
    """
    # Primary: extends = <arch>_base (base sections live in the root platformio.ini)
    for m in re.finditer(r'^\s*extends\s*=\s*(\S+)', content, re.MULTILINE | re.IGNORECASE):
        base_sec = m.group(1).strip().lower()
        if base_sec in BASE_SECTION_ARCH_MAP:
            return BASE_SECTION_ARCH_MAP[base_sec]

    # Fallback: platform = <platform_id> defined directly in the variant ini
    m = re.search(r'^\s*platform\s*=\s*(\S+)', content, re.MULTILINE | re.IGNORECASE)
    if m:
        # Strip any version specifier (e.g. "espressif32@6.5.0" → "espressif32")
        platform = m.group(1).split('@')[0].lower()
        return PLATFORM_ARCH_MAP.get(platform, platform)
    return ""


def _detect_env_arch(content: str, env_id: str) -> str:
    """Return the arch for a specific env_id within a platformio.ini content string.

    Searches the ``[env:{env_id}]`` section for an ``extends = <arch>_base`` or
    ``platform = ...`` directive before falling back to file-level detection.
    """
    env_m = re.search(
        r'^\[env:' + re.escape(env_id) + r'\](.*?)(?=^\[|\Z)',
        content, re.MULTILINE | re.DOTALL,
    )
    if env_m:
        env_body = env_m.group(1)

        # extends = <arch>_base in the env section
        ext_m = re.search(r'^\s*extends\s*=\s*(\S+)', env_body, re.MULTILINE | re.IGNORECASE)
        if ext_m:
            base_sec = ext_m.group(1).strip().lower()
            if base_sec in BASE_SECTION_ARCH_MAP:
                return BASE_SECTION_ARCH_MAP[base_sec]

        # platform = ... in the env section
        plat_m = re.search(r'^\s*platform\s*=\s*(\S+)', env_body, re.MULTILINE | re.IGNORECASE)
        if plat_m:
            platform = plat_m.group(1).split('@')[0].lower()
            return PLATFORM_ARCH_MAP.get(platform, platform)

    # Fall back to file-level detection (searches all sections in the file)
    return _detect_arch(content)


def _parse_github_repo(url: str):
    """
    Return (owner, repo) if *url* is a GitHub HTTPS URL, otherwise None.
    Handles both  https://github.com/owner/repo  and  …/owner/repo.git
    """
    m = re.match(r'https://github\.com/([^/]+)/([^/]+?)(?:\.git)?$', url)
    if m:
        return m.group(1), m.group(2)
    return None


def _get_branch_heads(repo_url: str) -> dict[str, str]:
    """List branch names and their head commits in one Git request."""
    try:
        result = subprocess.run(
            ["git", "ls-remote", "--heads", repo_url], capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=20,
        )
        if result.returncode == 0:
            return {
                name: commit for commit, name in re.findall(
                    r"^([0-9a-f]+)\trefs/heads/(.+)$", result.stdout, re.MULTILINE
                )
            }
    except (subprocess.TimeoutExpired, OSError, ValueError):
        pass
    return {}


def _fetch_variant_ini(args):
    """Fetch a variant's platformio.ini from GitHub raw. Returns (folder, content|None)."""
    folder, owner, repo, branch = args
    url = f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/variants/{folder}/platformio.ini"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "MeshCore-Builder/1.0"})
        with urllib.request.urlopen(req, timeout=12) as resp:
            return folder, resp.read().decode("utf-8")
    except Exception:
        return folder, None


def _discover_variants(branch: str = "main", commit: str = "") -> list:
    """Fetch variants from GitHub; return sorted list of {id, label, envs} dicts."""
    repo_url, _ = _firmware_source(branch)
    gh = _parse_github_repo(repo_url)
    if gh is None:
        raise ValueError(f"Firmware source is not a recognised GitHub HTTPS URL: {repo_url!r}")
    owner, repo = gh
    commit = commit or _get_branch_head_commit(branch)
    if not commit:
        raise RuntimeError(f"Could not resolve firmware source {branch!r}")
    tree_url = f"https://api.github.com/repos/{owner}/{repo}/git/trees/{commit}?recursive=1"
    req = urllib.request.Request(tree_url, headers={"User-Agent": "MeshCore-Builder/1.0"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        tree = json.loads(resp.read())

    if tree.get("truncated"):
        raise RuntimeError("GitHub returned an incomplete variant tree")

    folders = [
        item["path"].split('/')[1]
        for item in tree["tree"]
        if re.match(r'^variants/[^/]+/platformio\.ini$', item["path"])
    ]

    shared_config = ""
    if _is_bbn_brew_source(branch):
        url = f"https://raw.githubusercontent.com/{owner}/{repo}/{commit}/platformio.ini"
        req = urllib.request.Request(url, headers={"User-Agent": "MeshCore-Builder/1.0"})
        with urllib.request.urlopen(req, timeout=12) as response:
            shared_config = response.read().decode("utf-8")

    results = {}
    args_list = [(folder, owner, repo, commit) for folder in folders]
    with ThreadPoolExecutor(max_workers=12) as pool:
        for folder, content in pool.map(_fetch_variant_ini, args_list):
            if content is None:
                raise RuntimeError(f"Could not fetch variant configuration for {folder}")
            matching = _variant_environments(folder, content, branch, shared_config)
            if matching:
                variant_arch = next((env["arch"] for env in matching if env["arch"]), "")
                results[folder] = {"envs": matching, "arch": variant_arch}

    return [
        {
            "id":    folder,
            "label": _variant_folder_to_label(folder),
            "arch":  results[folder]["arch"],
            "envs":  results[folder]["envs"],
        }
        for folder in sorted(results, key=str.lower)
    ]


VARIANT_REFRESH_INTERVAL = 120  # seconds between branch revision checks

_DEFAULT_BRANCH = "main"   # updated to first branch in the repo list once branches are known


def _update_branch_cache(branch: str, data: list, commit: str):
    """Store *data* in the per-branch cache and refresh the global default-branch aliases."""
    global VARIANT_CACHE, _DEFAULT_BRANCH
    e2v = {}
    etm = {}
    eii = {}
    eam = {}
    for v in data:
        for e in v["envs"]:
            e2v[e["id"]] = v["id"]
            etm[e["id"]] = e["type"]
            eam[e["id"]] = e.get("arch") or v.get("arch") or ARCH_ESP32
            if e.get("inject"):
                eii[e["id"]] = {
                    "base_section":    e["base_section"],
                    "repeater_env_id": e["repeater_env_id"],
                }
    with VARIANT_CACHE_LOCK:
        BRANCH_VARIANT_CACHE[branch]   = data
        BRANCH_VARIANT_REVISIONS[branch] = commit
        BRANCH_ENV_TO_VARIANT[branch]  = e2v
        BRANCH_ENV_TYPE_MAP[branch]    = etm
        BRANCH_ENV_INJECT_INFO[branch] = eii
        BRANCH_ENV_ARCH_MAP[branch]    = eam
        # Keep legacy default-branch aliases in sync
        if branch == _DEFAULT_BRANCH:
            VARIANT_CACHE = data
            ENV_TO_VARIANT.clear()
            ENV_TO_VARIANT.update(e2v)
            ENV_TYPE_MAP.clear()
            ENV_TYPE_MAP.update(etm)
            ENV_INJECT_INFO.clear()
            ENV_INJECT_INFO.update(eii)
            ENV_ARCH_MAP.clear()
            ENV_ARCH_MAP.update(eam)


def _refresh_branch_variants(branch: str, commit: str = "") -> list:
    commit = commit or _get_branch_head_commit(branch)
    if not commit:
        raise RuntimeError(f"Could not resolve firmware source {branch!r}")
    with VARIANT_CACHE_LOCK:
        existing = BRANCH_VARIANT_CACHE.get(branch)
        if existing is not None and BRANCH_VARIANT_REVISIONS.get(branch) == commit:
            return existing
    data = _discover_variants(branch, commit)
    _update_branch_cache(branch, data, commit)
    return data


def _load_variants_background():
    while True:
        with VARIANT_CACHE_LOCK:
            branches = dict.fromkeys((_DEFAULT_BRANCH, *BRANCH_VARIANT_CACHE))
        # Release catalogs are loaded on demand from tagged source.
        heads = _get_branch_heads(MESHCORE_REPO_URL)
        for branch in branches:
            if branch not in heads:
                continue
            try:
                _refresh_branch_variants(branch, heads[branch])
                if branch == _DEFAULT_BRANCH:
                    VARIANT_READY.set()
            except Exception as exc:
                app.logger.warning("Variant refresh for %r failed: %s", branch, exc)
        time.sleep(VARIANT_REFRESH_INTERVAL)


threading.Thread(target=_load_variants_background, daemon=True).start()


# ── Configurable flags ───────────────────────────────────────────────────────
# section:   "$env"          → inject into [env:{env_id}]
#            "$variant_base" → inject into the first non-env section of variant ini
# env_types: "all" | list of type_key strings (values from ENV_SUFFIXES)
FLAGS = [
    # ── Node / Repeater / Room Server ─────────────────────────────────────────
    {"key": "ADVERT_NAME",    "label": "Advertised Name",  "default": "My Node",
     "file": "variant", "section": "$env", "group": "Node Settings", "quoted": True,
     "env_types": ["repeater", "room_server", "repeater_room_hybrid"]},
    {"key": "ADVERT_LAT",     "label": "Latitude",         "default": "0.0",
     "file": "variant", "section": "$env", "group": "Node Settings",
     "env_types": ["repeater", "room_server", "repeater_room_hybrid"]},
    {"key": "ADVERT_LON",     "label": "Longitude",        "default": "0.0",
     "file": "variant", "section": "$env", "group": "Node Settings",
     "env_types": ["repeater", "room_server", "repeater_room_hybrid"]},
    {"key": "ADMIN_PASSWORD", "label": "Admin Password",   "default": "password",
     "file": "variant", "section": "$env", "group": "Node Settings", "quoted": True,
     "no_share": True,
     "env_types": ["repeater", "room_server", "repeater_room_hybrid"]},
    # ── Room Server / Hybrid ─────────────────────────────────────────────────
    {"key": "ROOM_PASSWORD",  "label": "Room Password",    "default": "hello",
     "file": "variant", "section": "$env", "group": "Room Server Settings", "quoted": True,
     "no_share": True,
     "env_types": ["room_server", "repeater_room_hybrid"]},
    # ── BLE ───────────────────────────────────────────────────────────────────
    {"key": "BLE_PIN_CODE",   "label": "BLE PIN Code",     "default": "123456",
     "file": "variant", "section": "$env", "group": "BLE Settings",
     "validate": "digits6", "no_share": True,
     "env_types": ["companion_radio_ble"]},
    # ── WiFi ──────────────────────────────────────────────────────────────────
    {"key": "WIFI_SSID",      "label": "WiFi SSID",        "default": "myssid",
     "file": "variant", "section": "$env", "group": "WiFi Settings", "quoted": True,
     "no_share": True,
     "env_types": ["companion_radio_wifi"]},
    {"key": "WIFI_PWD",       "label": "WiFi Password",    "default": "mypwd",
     "file": "variant", "section": "$env", "group": "WiFi Settings", "quoted": True,
     "no_share": True,
     "env_types": ["companion_radio_wifi"]},
]


# Flags are interpolated by PlatformIO and the compiler, so validate inputs
# before writing them into configuration files.
RADIO_OPTIONS = {
    "LORA_FREQ": ("Frequency (MHz)", 137, 1020),
    "LORA_BW": ("Bandwidth (kHz)", ("7.8", "10.4", "15.6", "20.8", "31.25", "41.7", "62.5", "125", "250", "500")),
    "LORA_SF": ("Spreading factor", ("7", "8", "9", "10", "11", "12")),
    "LORA_CR": ("Coding rate denominator (4/x)", ("5", "6", "7", "8")),
    "LORA_FREQ_OFFSET_KHZ": ("SX1276 frequency correction (kHz)", -100, 100),
}
FLAGS.extend({
    "key": key, "label": spec[0], "default": "", "group": "Radio Settings",
    "env_types": "all", "radio_option": True,
    "sx1276_only": key == "LORA_FREQ_OFFSET_KHZ",
} for key, spec in RADIO_OPTIONS.items())


_FLAG_TEXT_RESERVED = frozenset(("'", '"', "\\", "`", "$", "%", ";", "#"))
_COORDINATE_LIMITS = {"ADVERT_LAT": 90, "ADVERT_LON": 180}


def _flag_validation_error(flags: dict, env_type: str) -> str | None:
    for flag in FLAGS:
        key = flag["key"]
        if key not in flags or (flag["env_types"] != "all" and env_type not in flag["env_types"]):
            continue
        raw = flags[key]
        label = flag["label"]
        if isinstance(raw, bool) or not isinstance(raw, (str, int, float)):
            return f"{label} must be text or a number."
        value = str(raw).strip()
        if not value:
            continue
        if key in RADIO_OPTIONS:
            spec = RADIO_OPTIONS[key]
            if len(spec) == 2:
                if value not in spec[1]:
                    return f"{label} must be one of {', '.join(spec[1])}."
            else:
                lo, hi = spec[1:]
                if not re.fullmatch(r"[+-]?[0-9]{1,4}(?:\.[0-9]{1,3})?", value) or not lo <= float(value) <= hi:
                    return f"{label} must be between {lo} and {hi}, with up to three decimal places."
        elif key in _COORDINATE_LIMITS:
            limit = _COORDINATE_LIMITS[key]
            if not re.fullmatch(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)", value) or abs(float(value)) > limit:
                return f"{label} must be a number between -{limit} and {limit}."
        elif flag.get("validate") == "digits6":
            if not re.fullmatch(r"[1-9][0-9]{5}", value):
                return f"{label} must contain six digits and start with a nonzero digit."
        elif any(c in _FLAG_TEXT_RESERVED or unicodedata.category(c).startswith("C") for c in str(raw)):
            return f"{label} contains characters that cannot be used in firmware build flags."
    return None


# ── Flag injection helpers ───────────────────────────────────────────────────

def set_flag_in_file(filepath: Path, section: str, flag_key: str, raw_value: str):
    """
    Replace or append  -D FLAG_KEY=value  inside the named [section] of an INI file.
    raw_value is the literal text that should appear in the file after the '='.
    Uses lambda replacements so raw_value is never interpreted as a regex pattern.
    """
    content = filepath.read_text(encoding="utf-8")

    header = re.search(r"(?m)^\[" + re.escape(section) + r"\][ \t]*$", content)
    if not header:
        return
    following = re.search(r"(?m)^\[", content[header.end():])
    end = header.end() + following.start() if following else len(content)
    body = content[header.end():end]
    flags = re.search(r"(?m)^build_flags[ \t]*=[^\n]*(?:\n[ \t]+[^\n]*)*", body)
    definition = f"-D {flag_key}={raw_value}"
    if flags:
        existing = re.compile(r"-D[ \t]+" + re.escape(flag_key) + r"=[^\n]*")
        block, replacements = existing.subn(lambda _: definition, flags.group())
        if not replacements:
            block += "\n  " + definition
        body = body[:flags.start()] + block + body[flags.end():]
    else:
        body = "\nbuild_flags = ${env.build_flags}\n  " + definition + "\n" + body
    filepath.write_text(content[:header.end()] + body + content[end:], encoding="utf-8")


def _find_variant_base_section(content: str) -> str:
    """Return the first non-env [section] name found in the INI content."""
    for m in re.finditer(r'^\[([^\]]+)\]', content, re.MULTILINE):
        sec = m.group(1)
        if not sec.startswith('env:'):
            return sec
    return ""


def _prepare_radio_overrides(repo_dir: Path, variant_folder: str, env_id: str, flags: dict) -> Path | None:
    values = {key: str(flags[key]).strip() for key in RADIO_OPTIONS if key in flags and str(flags[key]).strip()}
    if not values:
        return None

    offset = values.get("LORA_FREQ_OFFSET_KHZ")
    if offset is not None and float(offset) != 0:
        variant = repo_dir / "variants" / variant_folder / "platformio.ini"
        root = repo_dir / "platformio.ini"
        modes = _radio_flags(variant.read_text(encoding="utf-8"), root.read_text(encoding="utf-8"))
        if not modes.get(env_id, (False, False, False))[2]:
            raise RuntimeError("Frequency correction is available only for confirmed SX1276 targets.")
        driver = repo_dir / "src" / "helpers" / "radiolib" / "CustomSX1276.h"
        if not driver.is_file():
            raise RuntimeError("This firmware revision has no compatible SX1276 driver.")
        source = driver.read_text(encoding="utf-8")
        anchor = r"CustomSX1276\s*\(\s*Module\s*\*\s*mod\s*\)\s*:\s*SX1276\s*\(\s*mod\s*\)\s*\{\s*\}"
        patched, count = re.subn(anchor, lambda match: match[0] + """
    int16_t setFrequency(float freq) override {
      return SX1276::setFrequency(freq + (float)LORA_FREQ_OFFSET_KHZ / 1000.0f);
    }
""", source, count=1)
        if count != 1 or re.search(r"\bsetFrequency\s*\(", source):
            raise RuntimeError("This firmware revision's SX1276 driver is incompatible with frequency correction.")
        driver.write_text(patched, encoding="utf-8")
    elif offset is not None:
        values.pop("LORA_FREQ_OFFSET_KHZ")

    if not values:
        return None
    # Forced inclusion runs after compiler -D settings, including inherited definitions.
    header = repo_dir / "meshcore_builder_radio_overrides.h"
    header.write_text("".join(f"#undef {key}\n#define {key} {value}\n" for key, value in values.items()), encoding="utf-8")
    return header


def apply_custom_flags(repo_dir: Path, env_id: str, variant_folder: str,
                       env_type: str, custom: dict):
    """Apply user-supplied flag overrides to the cloned repo files."""
    root_ini    = repo_dir / "platformio.ini"
    variant_ini = repo_dir / "variants" / variant_folder / "platformio.ini"

    variant_base = ""
    if variant_ini.exists():
        variant_base = _find_variant_base_section(
            variant_ini.read_text(encoding="utf-8")
        )

    for flag in FLAGS:
        key = flag["key"]
        if key not in custom or flag.get("radio_option"):
            continue
        value = str(custom[key]).strip()
        if not value:
            continue

        # Filter by env type
        et = flag.get("env_types", "all")
        if et != "all" and env_type not in et:
            continue

        quoted = flag.get("quoted", False)
        raw_value = ("'" + '"' + value + '"' + "'") if quoted else value

        # Resolve dynamic section placeholders
        sec_tmpl = flag["section"]
        if sec_tmpl == "$env":
            section = f"env:{env_id}"
        elif sec_tmpl == "$variant_base":
            section = variant_base
        else:
            section = sec_tmpl

        target_file = root_ini if flag["file"] == "root" else variant_ini
        if target_file.exists():
            set_flag_in_file(target_file, section, key, raw_value)


# ── Hybrid env injection ──────────────────────────────────────────────────

def _inject_hybrid_env(variant_ini: Path, env_id: str,
                       base_section: str, repeater_env_id: str):
    """
    Append a [env:{env_id}] block (repeater + room server hybrid) to the variant
    platformio.ini.  Build flags and src filter are derived from the existing
    repeater env so display-class and other board-specific settings carry over.
    """
    content = variant_ini.read_text(encoding="utf-8")

    # Extract the repeater env's section body (up to the next section header)
    rep_block_m = re.search(
        r'\[env:' + re.escape(repeater_env_id) + r'\](.*?)(?=\n\[|\Z)',
        content, re.DOTALL
    )
    rep_block = rep_block_m.group(1) if rep_block_m else ""

    # Pull out any -D DISPLAY_CLASS=... line from the repeater env
    display_flag = ""
    dm = re.search(r'(-D\s+DISPLAY_CLASS=[^\n]+)', rep_block)
    if dm:
        display_flag = f"\n  {dm.group(1).strip()}"

    # Pull display .cpp lines from the repeater's build_src_filter
    display_src = ""
    src_block_m = re.search(r'build_src_filter[^\n]*\n((?:[ \t]+[^\n]+\n)*)', rep_block)
    if src_block_m:
        for line in src_block_m.group(1).splitlines():
            if re.search(r'[Dd]isplay', line):
                display_src += f"\n  {line.strip()}"

    block = (
        f"\n[env:{env_id}]\n"
        f"extends = {base_section}\n"
        f"build_flags =\n"
        f"  ${{{base_section}.build_flags}}{display_flag}\n"
        f"  -D ADVERT_NAME='\"Room Repeater\"'\n"
        f"  -D ADVERT_LAT=0.0\n"
        f"  -D ADVERT_LON=0.0\n"
        f"  -D ADMIN_PASSWORD='\"password\"'\n"
        f"  -D ROOM_PASSWORD='\"hello\"'\n"
        f"  -D MAX_NEIGHBOURS=50\n"
        f"build_src_filter = ${{{base_section}.build_src_filter}}{display_src}\n"
        f"  +<../examples/simple_repeater_room_server>\n"
        f"lib_deps =\n"
        f"  ${{{base_section}.lib_deps}}\n"
        f"  ${{esp32_ota.lib_deps}}\n"
        f"  bakercp/CRC32 @ ^2.0.0\n"
    )
    variant_ini.write_text(content + block, encoding="utf-8")


# ── PlatformIO package cache repair ──────────────────────────────────────────

def _fix_pio_packages() -> list[str]:
    """
    Scan ``~/.platformio/packages/`` for package directories whose
    ``package.json`` manifest is missing, empty, or contains invalid JSON.
    Such entries are left behind by interrupted / partial downloads and cause
    PlatformIO's Tool Manager to raise::

        MissingPackageManifestError: Could not find one of 'package.json'
        manifest files in the package

    This failure is particularly common for the ``toolchain-xtensa-esp32s3``
    package that the Heltec V3 (ESP32-S3) variant requires.

    Each corrupt directory is removed so that PlatformIO will download a fresh
    copy during the subsequent build.  Returns the list of removed package
    names (may be empty).
    """
    packages_dir = Path.home() / ".platformio" / "packages"
    if not packages_dir.exists():
        return []

    removed: list[str] = []
    for pkg_dir in packages_dir.iterdir():
        if not pkg_dir.is_dir():
            continue
        manifest = pkg_dir / "package.json"
        corrupt = False
        if not manifest.exists():
            corrupt = True
        elif manifest.stat().st_size == 0:
            corrupt = True
        else:
            try:
                json.loads(manifest.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                corrupt = True
        if corrupt:
            try:
                shutil.rmtree(str(pkg_dir))
                removed.append(pkg_dir.name)
            except Exception:
                pass
    return removed


# ── Build worker ─────────────────────────────────────────────────────────────

def _wait_for_build_slot(job_id: str) -> bool:
    with build_slots_changed:
        while builds.get(job_id, {}).get("status") == "queued":
            head = next(key for key, job in builds.items() if job["status"] == "queued")
            if head == job_id and build_semaphore.acquire(blocking=False):
                builds[job_id]["status"] = "running"
                build_slots_changed.notify_all()
                return True
            build_slots_changed.wait()
        return False


def _firmware_artifacts(build_dir: Path, arch: str) -> tuple[Path, Path | None]:
    if arch == ARCH_ESP32:
        expected, pattern = "firmware-merged.bin", "*merged*.bin"
    elif arch == ARCH_NRF52:
        expected, pattern = "firmware.hex", "*.hex"
    else:
        expected, pattern = "firmware.bin", "*.bin"

    firmware = build_dir / expected
    uf2 = build_dir / "firmware.uf2"
    if arch == ARCH_RP2040 and uf2.is_file():
        firmware = uf2
    elif not firmware.is_file():
        firmware = next(iter(sorted(build_dir.glob(pattern))), None)
        if firmware is None:
            raise RuntimeError(f"Build produced no {expected} artifact.")

    package = build_dir / "firmware.zip"
    if arch != ARCH_NRF52 or not package.is_file():
        return firmware, None
    try:
        with zipfile.ZipFile(package) as archive:
            application = json.loads(archive.read("manifest.json"))["manifest"]["application"]
            for field, extension in (("bin_file", ".bin"), ("dat_file", ".dat")):
                filename = application[field]
                if not filename.endswith(extension) or not archive.getinfo(filename).file_size:
                    raise ValueError(f"Invalid DFU {field}")
            if archive.testzip() is not None:
                raise ValueError("DFU ZIP has a damaged member")
    except (OSError, ValueError, TypeError, AttributeError, KeyError, zipfile.BadZipFile) as exc:
        raise RuntimeError("PlatformIO generated an invalid nRF52 DFU ZIP.") from exc
    return firmware, package


def _nrf52_uf2(repo_dir: Path, firmware: Path, is_nrf52840: bool) -> Path | None:
    uf2 = firmware.parent / "firmware.uf2"
    if uf2.is_file() and uf2.stat().st_size:
        return uf2
    converter = repo_dir / "bin" / "uf2conv" / "uf2conv.py"
    if not is_nrf52840 or not converter.is_file():
        return None
    # Use the same application HEX conversion as MeshCore's release builds.
    result = subprocess.run(
        [sys.executable, str(converter), str(firmware), "-c", "-o", str(uf2), "-f", "0xADA52840"],
        capture_output=True, timeout=30, check=False,
    )
    return uf2 if result.returncode == 0 and uf2.is_file() and uf2.stat().st_size else None


def _firmware_version(repo_dir: Path, env_type: str, source: str) -> str:
    if source.startswith(RELEASE_PREFIXES):
        return source.partition(":")[2]
    example = {
        "repeater": "simple_repeater",
        "room_server": "simple_room_server",
        "repeater_room_hybrid": "simple_repeater_room_server",
    }.get(env_type)
    if env_type.startswith("companion_radio_"):
        example = "companion_radio"
    if example:
        header = repo_dir / "examples" / example / "MyMesh.h"
        if header.is_file():
            match = re.search(r'^\s*#\s*define\s+FIRMWARE_VERSION\s+"([^"\n]+)"',
                              header.read_text(encoding="utf-8", errors="replace"), re.MULTILINE)
            if match:
                return match[1]
    return ""


def run_build(job_id: str, env_id: str, variant_folder: str, env_type: str, custom_flags: dict,
              branch: str = "main", arch: str = ARCH_ESP32, maintenance_lock=None):
    job_dir = BUILDS_DIR / job_id
    with builds_lock:
        job = builds.get(job_id)
    if job is None:
        if maintenance_lock is not None:
            maintenance_lock.close()
        return
    q: queue.Queue = job["log_queue"]
    _semaphore_acquired = False

    def log(msg: str):
        q.put(msg)

    def is_cancelled() -> bool:
        with builds_lock:
            return builds.get(job_id, {}).get("cancelled", True)

    def set_proc(proc):
        """Store the current subprocess so cancel can kill it."""
        with builds_lock:
            if job_id in builds:
                builds[job_id]["current_proc"] = proc

    try:
        _semaphore_acquired = _wait_for_build_slot(job_id)
        if not _semaphore_acquired:
            return
        log("[builder] Build slot acquired.")
        if is_cancelled():
            return

        job_dir.mkdir(parents=True, exist_ok=True)
        # Fetch explicit release refs so a branch with the same name cannot shadow a tag.
        repo_url, ref = _firmware_source(branch)
        repo_dir = job_dir / "repo"
        if branch.startswith(RELEASE_PREFIXES):
            git_commands = [
                ["git", "init", str(repo_dir)],
                ["git", "-C", str(repo_dir), "fetch", "--depth=1", repo_url, ref],
                ["git", "-C", str(repo_dir), "checkout", "--detach", "FETCH_HEAD"],
            ]
        else:
            git_commands = [["git", "clone", "--depth=1", "--branch", branch, repo_url, str(repo_dir)]]
        log(f"[builder] Fetching {repo_url} ({ref}) ...")
        for command in git_commands:
            clone_proc = subprocess.Popen(
                command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace",
            )
            set_proc(clone_proc)
            clone_out, _ = clone_proc.communicate()
            if is_cancelled():
                return
            if clone_proc.returncode != 0:
                raise RuntimeError(f"Git checkout failed:\n{clone_out}")
        log("[builder] Source checkout complete.")

        # Capture the exact commit that was checked out for use in the cache key.
        try:
            _cp = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=str(repo_dir),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            repo_commit = _cp.stdout.strip() if _cp.returncode == 0 else ""
        except (OSError, subprocess.SubprocessError):
            repo_commit = ""
        log(f"[builder] Checked out commit: {repo_commit or '(unknown)'}")

        # 1a. Copy any bundled extra examples into the cloned repo
        if EXTRA_EXAMPLES_DIR.exists():
            for extra in EXTRA_EXAMPLES_DIR.iterdir():
                dest = repo_dir / "examples" / extra.name
                if not dest.exists():
                    shutil.copytree(str(extra), str(dest))
                    log(f"[builder] Injected bundled example: examples/{extra.name}")

        if is_cancelled():
            return

        # 1b. Inject hybrid env block if this is a synthetic repeater+room env
        with VARIANT_CACHE_LOCK:
            branch_inject = BRANCH_ENV_INJECT_INFO.get(branch, {})
            inject_info = branch_inject.get(env_id)
        if inject_info:
            variant_ini = repo_dir / "variants" / variant_folder / "platformio.ini"
            if variant_ini.exists():
                log("[builder] Injecting repeater+room hybrid env block ...")
                _inject_hybrid_env(
                    variant_ini,
                    env_id,
                    inject_info["base_section"],
                    inject_info["repeater_env_id"],
                )
                log("[builder] Hybrid env injected.")
            else:
                raise RuntimeError(f"Variant ini not found: {variant_ini}")

        if is_cancelled():
            return

        # 2. Apply custom flags
        log("[builder] Applying custom build flags ...")
        apply_custom_flags(repo_dir, env_id, variant_folder, env_type, custom_flags)
        radio_overrides = _prepare_radio_overrides(repo_dir, variant_folder, env_id, custom_flags)
        log("[builder] Flags applied.")

        # 2b. Capture files for the debug viewer
        debug_files = {}
        if radio_overrides:
            debug_files[radio_overrides.name] = radio_overrides.read_text(encoding="utf-8")

        # Variant platformio.ini (with any injected hybrid block + flag overrides)
        _v_ini = repo_dir / "variants" / variant_folder / "platformio.ini"
        if _v_ini.exists():
            debug_files[f"variants/{variant_folder}/platformio.ini"] = \
                _v_ini.read_text(encoding="utf-8")

        with builds_lock:
            if job_id in builds:
                builds[job_id]["debug_files"] = debug_files

        if is_cancelled():
            return

        # 3. Repair any corrupt PlatformIO package manifests before building.
        # Heltec V3 (ESP32-S3) requires toolchain-xtensa-esp32s3; if a prior
        # interrupted download left that package directory without a valid
        # package.json, PlatformIO raises MissingPackageManifestError.
        removed_pkgs = _fix_pio_packages()
        if removed_pkgs:
            log("[builder] Removed corrupt PlatformIO package(s) so they will "
                "be re-downloaded: " + ", ".join(removed_pkgs))

        if is_cancelled():
            return

        # 4. Run PlatformIO build
        log(f"[builder] Starting build for env: {env_id} ...")
        pio_cmd = [PIO_EXE, "run", "-e", env_id, "-j", "2"]
        if arch == ARCH_ESP32:
            pio_cmd += ["-t", "mergebin"]
        pio_env = os.environ.copy()
        if radio_overrides:
            existing_flags = pio_env.get("PLATFORMIO_BUILD_FLAGS", "")
            pio_env["PLATFORMIO_BUILD_FLAGS"] = f'{existing_flags}\n-include "{radio_overrides.as_posix()}"'.strip()
        if PIO_OBJECT_CACHE and not custom_flags:
            pio_env["PLATFORMIO_BUILD_CACHE_DIR"] = PIO_OBJECT_CACHE
        proc = subprocess.Popen(
            pio_cmd,
            env=pio_env,
            cwd=str(repo_dir),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace"
        )
        set_proc(proc)
        is_nrf52840 = False
        for line in proc.stdout:
            if is_cancelled():
                proc.kill()
                proc.wait()
                return
            if line.startswith("HARDWARE: NRF52840 "):
                is_nrf52840 = True
            log(line.rstrip())
        proc.wait()

        if is_cancelled():
            return

        if proc.returncode != 0:
            raise RuntimeError(f"PlatformIO build failed (exit {proc.returncode})")

        build_dir = repo_dir / ".pio" / "build" / env_id
        bin_path, zip_path = _firmware_artifacts(build_dir, arch)
        uf2_path = None
        if arch == ARCH_NRF52:
            try:
                uf2_path = _nrf52_uf2(repo_dir, bin_path, is_nrf52840)
            except (OSError, subprocess.TimeoutExpired):
                log("[builder] UF2 conversion could not complete. Other build artifacts are available.")
            if uf2_path:
                log("[builder] ✓ UF2 package available for a compatible USB bootloader.")
        if zip_path is not None:
            log(f"[builder] ✓ PlatformIO DFU package available: {zip_path.name}")
        elif arch == ARCH_NRF52:
            log("[builder] No PlatformIO DFU package generated. The HEX download is available.")

        version = _firmware_version(repo_dir, env_type, branch)

        # ── Cache the result so identical requests are served instantly ───────
        # Builds with custom flags are never cached — they are personalised and
        # must not be served to other users.
        if not custom_flags and repo_commit:
            key = _build_cache_key(variant_folder, env_type, branch, repo_commit, env_id, arch=arch)
            try:
                _save_cached_firmware(key, bin_path, zip_path, arch, env_id, version, uf2_path)
            except OSError as cache_exc:
                log(f"[builder] Warning: could not cache build result: {cache_exc}")

        with builds_lock:
            builds[job_id]["status"] = "done"
            builds[job_id]["finished_at"] = time.time()
            builds[job_id]["bin_path"] = str(bin_path)
            builds[job_id]["revision"] = repo_commit
            builds[job_id]["version"] = version
            if zip_path is not None:
                builds[job_id]["zip_path"] = str(zip_path)
            if uf2_path is not None:
                builds[job_id]["uf2_path"] = str(uf2_path)

        log(f"[builder] ✓ Build complete! {bin_path.name}")

    except Exception as exc:
        if not is_cancelled():
            with builds_lock:
                builds[job_id]["status"] = "error"
                builds[job_id]["finished_at"] = time.time()
                builds[job_id]["error"] = str(exc)
            log(f"[builder] ✗ Error: {exc}")
    finally:
        if _semaphore_acquired:
            with build_slots_changed:
                build_semaphore.release()
                build_slots_changed.notify_all()
        if maintenance_lock is not None:
            maintenance_lock.close()
        q.put(None)  # sentinel


# ── Routes ───────────────────────────────────────────────────────────────────

@app.route("/")
def index():
    return render_template("index.html", flags=FLAGS)


@app.route("/privacy")
def privacy():
    return render_template("privacy.html")


@app.route("/credits")
def credits():
    return render_template("credits.html")


@app.route("/api/branches")
def api_branches():
    """Return the sorted list of branch names for the configured firmware repo."""
    heads = _get_branch_heads(MESHCORE_REPO_URL)
    return jsonify({"branches": sorted(heads), "branch_commits": heads, "repo_url": MESHCORE_REPO_URL})


@app.route("/api/releases")
def api_releases():
    dates = _get_official_releases()
    return jsonify({"releases": list(dates), "release_dates": dates, "repo_url": GITHUB_URL})


@app.route("/api/repo-releases")
def api_repo_releases():
    dates = {}
    if _parse_github_repo(MESHCORE_REPO_URL) != _parse_github_repo(GITHUB_URL):
        dates = _get_releases(MESHCORE_REPO_URL, include_prereleases=True)
    return jsonify({"releases": list(dates), "release_dates": dates, "repo_url": MESHCORE_REPO_URL})


@app.get("/api/prebuilt")
def api_prebuilt_releases():
    images = _get_releases(MESHCORE_REPO_URL, include_prereleases=True, require_images=True)
    releases = _get_releases(MESHCORE_REPO_URL, include_prereleases=True)
    return jsonify({"repo_url": MESHCORE_REPO_URL, "families": [
        {"id": key, "label": label, "source_branch": source_branch,
         "releases": [tag for tag in releases if _prebuilt_family(tag) == key],
         "image_releases": [tag for tag in images if _prebuilt_family(tag) == key],
         "meshcore_versions": {tag: RELEASE_BASES[tag] for tag in releases
                               if _prebuilt_family(tag) == key and tag in RELEASE_BASES}}
        for key, (label, _, source_branch) in PREBUILT_FAMILIES.items()
    ]})


@app.get("/api/prebuilt/<tag>")
def api_prebuilt_targets(tag):
    try:
        targets = _prebuilt_targets(tag)
    except (OSError, ValueError, KeyError, TypeError):
        return jsonify({"error": "Release images are temporarily unavailable"}), 502
    if targets is None:
        return jsonify({"error": "Release not found"}), 404
    return jsonify({"targets": targets})


@app.get("/api/prebuilt/<tag>/<filename>")
def api_prebuilt_artifact(tag, filename):
    if not (PREBUILT_ASSET.fullmatch(filename) or WIFI_UPDATE_ASSET.fullmatch(filename)
            or LEGACY_PREBUILT_ASSET.fullmatch(filename)):
        return jsonify({"error": "Release image not found"}), 404
    serial_dfu = request.args.get("format") == "serial-dfu"
    try:
        targets = _prebuilt_targets(tag)
        target = next((item for item in targets or [] if filename in item["assets"].values()), None)
        if target is None:
            return jsonify({"error": "Release image not found"}), 404
        if serial_dfu and (target["arch"] != "nrf52" or target["assets"].get("zip") != filename):
            return jsonify({"error": "A Nordic DFU ZIP is required"}), 422
        owner, repo = _parse_github_repo(MESHCORE_REPO_URL)
        data = _read_prebuilt_file(owner, repo, tag, filename, PREBUILT_LIMIT)
    except (OSError, ValueError, KeyError, TypeError):
        return jsonify({"error": "Could not fetch the release image"}), 502
    if serial_dfu:
        return _serial_dfu_response(data)
    return send_file(io.BytesIO(data), as_attachment=True, download_name=filename,
                     mimetype="application/octet-stream")


@app.route("/api/variants")
def api_variants():
    """Return the list of hardware variants and their available envs.

    Optional query parameter:
        branch  – which branch to fetch variants for (default: the background-loaded branch).
                  If the requested branch is not yet cached a synchronous fetch is performed.
    """
    branch = request.args.get("branch", "").strip() or _DEFAULT_BRANCH
    with VARIANT_CACHE_LOCK:
        data = BRANCH_VARIANT_CACHE.get(branch)

    if data is None:
        # First request for this branch – check if the default is still loading
        if branch == _DEFAULT_BRANCH and not VARIANT_READY.is_set():
            return jsonify({"status": "loading", "variants": []})
        # Fetch on demand for non-default (or never-loaded default) branches
        try:
            data = _refresh_branch_variants(branch)
        except Exception as exc:
            app.logger.error(f"Variant discovery for branch {branch!r} failed: {exc}")
            return jsonify({"status": "error", "error": str(exc), "variants": []}), 502

    return jsonify({"status": "ready", "variants": data})


@app.route("/api/flags")
def api_flags():
    return jsonify(FLAGS)


@app.route("/api/build", methods=["POST"])
def api_build():
    data = request.get_json(force=True, silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Request body must be a JSON object."}), 400
    env_id = data.get("env")
    branch = data.get("branch", "")
    if not isinstance(env_id, str) or not isinstance(branch, str):
        return jsonify({"error": "Invalid firmware target or source."}), 400
    branch = branch.strip() or _DEFAULT_BRANCH

    with VARIANT_CACHE_LOCK:
        branch_e2v  = BRANCH_ENV_TO_VARIANT.get(branch, ENV_TO_VARIANT if branch == _DEFAULT_BRANCH else {})
        branch_etm  = BRANCH_ENV_TYPE_MAP.get(branch, ENV_TYPE_MAP if branch == _DEFAULT_BRANCH else {})
        branch_eam  = BRANCH_ENV_ARCH_MAP.get(branch, ENV_ARCH_MAP if branch == _DEFAULT_BRANCH else {})
        variant_folder = branch_e2v.get(env_id)
        env_type       = branch_etm.get(env_id, "")
        env_arch       = branch_eam.get(env_id, ARCH_ESP32)

    if not variant_folder:
        if not VARIANT_READY.is_set():
            return jsonify({"error": "Variants still loading – please wait and try again"}), 503
        return jsonify({"error": "Invalid env"}), 400

    custom_flags = data.get("flags", {})
    if not isinstance(custom_flags, dict):
        return jsonify({"error": "Build flags must be a JSON object."}), 400
    error = _flag_validation_error(custom_flags, env_type)
    if error:
        return jsonify({"error": error}), 400

    # ── Cache check ──────────────────────────────────────────────────────────
    # Builds that use custom flags are never served from cache.
    if not custom_flags:
        commit = _get_branch_head_commit(branch)
        cache_key = _build_cache_key(variant_folder, env_type, branch, commit, env_id, arch=env_arch)
        job_id = str(uuid.uuid4())
        cached = _cached_firmware(cache_key, BUILDS_DIR / job_id) if commit else None
        if cached:
            q: queue.Queue = queue.Queue()
            q.put(f"[cache] Returning cached firmware for {env_id}.")
            q.put(None)  # sentinel — tells the SSE stream this is done
            with builds_lock:
                builds[job_id] = {
                    "status": "done",
                    "finished_at": time.time(),
                    "log_queue": q,
                    "bin_path": cached["bin_path"],
                    "zip_path": cached.get("zip_path"),
                    "uf2_path": cached.get("uf2_path"),
                    "source": branch,
                    "revision": commit,
                    "version": cached.get("version", ""),
                    "error": None,
                    "env_id": env_id,
                    "variant_folder": variant_folder,
                    "arch": cached["arch"],
                    "cancelled": False,
                    "current_proc": None,
                    "debug_files": {},
                }
            return jsonify({"job_id": job_id})

    maintenance_lock = None
    if MAINTENANCE_LOCK_PATH:
        import fcntl

        try:
            maintenance_lock = open(MAINTENANCE_LOCK_PATH, "rb")
            fcntl.flock(maintenance_lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError:
            if maintenance_lock is not None:
                maintenance_lock.close()
            return jsonify({"error": "Builder maintenance in progress. Please try again shortly."}), 503

    job_id = str(uuid.uuid4())

    with builds_lock:
        pending = sum(job["status"] in ("queued", "running") for job in builds.values())
        if pending >= MAX_PENDING_BUILDS:
            if maintenance_lock is not None:
                maintenance_lock.close()
            return jsonify({"error": "The build queue is full. Please try again shortly."}), 503
        builds[job_id] = {
            "status": "queued",
            "source": branch,
            "log_queue": queue.Queue(),
            "bin_path": None,
            "error": None,
            "env_id": env_id,
            "variant_folder": variant_folder,
            "arch": env_arch,
            "cancelled": False,
            "current_proc": None,
        }

    t = threading.Thread(
        target=run_build,
        args=(job_id, env_id, variant_folder, env_type, custom_flags, branch, env_arch, maintenance_lock),
        daemon=True,
    )
    try:
        t.start()
    except RuntimeError:
        if maintenance_lock is not None:
            maintenance_lock.close()
        with build_slots_changed:
            builds.pop(job_id, None)
            build_slots_changed.notify_all()
        raise

    return jsonify({"job_id": job_id})


@app.route("/api/debug/<job_id>")
def api_debug(job_id: str):
    """Return captured ini file contents for the debug viewer."""
    with builds_lock:
        if job_id not in builds:
            return jsonify({"error": "Unknown job"}), 404
        files = builds[job_id].get("debug_files")
    if files is None:
        return jsonify({"ready": False, "files": {}})
    return jsonify({"ready": True, "files": files})


@app.route("/api/log/<job_id>")
def api_log(job_id: str):
    """Server-Sent Events stream of build log lines."""
    with builds_lock:
        if job_id not in builds:
            return jsonify({"error": "Unknown job"}), 404
        q: queue.Queue = builds[job_id]["log_queue"]

    def generate():
        while True:
            try:
                line = q.get(timeout=30)
            except queue.Empty:
                # Check if the job is still alive (queued or running) — if so,
                # send a keepalive comment and keep waiting indefinitely.
                with builds_lock:
                    status = builds.get(job_id, {}).get("status", "gone")
                if status in ("queued", "running"):
                    yield ": keepalive\n\n"
                    continue
                # Job is gone, done, error, or cancelled — stop streaming.
                yield "data: [timeout]\n\n"
                break
            if line is None:
                yield "data: __DONE__\n\n"
                break
            yield f"data: {json.dumps(line)}\n\n"

    return Response(stream_with_context(generate()),
                    mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.route("/api/cancel/<job_id>", methods=["POST"])
def api_cancel(job_id: str):
    """Cancel a queued or running build. Called via sendBeacon when the page unloads."""
    with build_slots_changed:
        if job_id not in builds:
            return jsonify({"ok": True})  # already gone
        job = builds[job_id]
        if job["status"] in ("done", "error", "cancelled"):
            return jsonify({"ok": True})  # nothing to do
        job["cancelled"] = True
        job["status"] = "cancelled"
        build_slots_changed.notify_all()
        proc = job.get("current_proc")

    # Kill the subprocess outside the lock to avoid blocking
    if proc is not None:
        try:
            proc.kill()
        except Exception:
            pass

    # Clean up temp dir and job record (best-effort; the thread may still be winding down)
    job_dir = BUILDS_DIR / job_id

    def _cleanup():
        shutil.rmtree(job_dir, ignore_errors=True)
        with builds_lock:
            builds.pop(job_id, None)

    threading.Thread(target=_cleanup, daemon=True).start()

    return jsonify({"ok": True})


@app.route("/api/status/<job_id>")
def api_status(job_id: str):
    with builds_lock:
        if job_id not in builds:
            return jsonify({"error": "Unknown job"}), 404
        job = builds[job_id]

        # Calculate queue position (1-indexed) among jobs with status "queued"
        queue_position = None
        if job["status"] == "queued":
            pos = 0
            for jid, j in builds.items():
                if j["status"] == "queued":
                    pos += 1
                if jid == job_id:
                    break
            queue_position = pos

        has_zip = bool(job.get("zip_path"))
        has_uf2 = bool(job.get("uf2_path"))
        return jsonify({
            "status":         job["status"],
            "error":          job["error"],
            "filename":       _job_filename(job),
            "has_zip":        has_zip,
            "zip_filename":   _job_filename(job, "zip_path") if has_zip else None,
            "uf2_filename":   _job_filename(job, "uf2_path") if has_uf2 else None,
            "arch":           job.get("arch", ARCH_ESP32),
            "queue_position": queue_position,
        })


def _env_filename(env_id: str, arch: str = ARCH_ESP32, path: str | None = None, *,
                  source: str = "", version: str = "", revision: str = "") -> str:
    """Name an artifact from the exact source used for the build."""
    ext = Path(path).suffix if path else (".hex" if arch == ARCH_NRF52 else ".bin")
    if source.startswith(RELEASE_PREFIXES):
        version = source.partition(":")[2]
        source = "repo-release" if source.startswith(REPO_RELEASE_PREFIX) else "upstream-release"
    parts = ["meshcore", env_id, source, version, revision[:7]]
    safe = [re.sub(r"[^a-zA-Z0-9._-]+", "-", part).strip(".-")[:72] for part in parts if part]
    return "_".join(filter(None, safe)) + ext


def _job_filename(job: dict, artifact: str = "bin_path") -> str:
    return _env_filename(
        job.get("env_id", ""), job.get("arch", ARCH_ESP32), job.get(artifact),
        source=job.get("source", ""), version=job.get("version", ""), revision=job.get("revision", ""),
    )


def _env_display_label(env_id: str) -> str:
    """Return 'Variant Label – Firmware Type' for an env_id."""
    with VARIANT_CACHE_LOCK:
        folder = ENV_TO_VARIANT.get(env_id, "")
        for v in (VARIANT_CACHE or []):
            if v["id"] == folder:
                for e in v["envs"]:
                    if e["id"] == env_id:
                        return f"{v['label']} – {e['label']}"
    return env_id

@app.route("/api/download/<job_id>")
def api_download(job_id: str):
    bin_data, download_name = _read_build_artifact(job_id, "bin_path")
    if isinstance(download_name, int):
        return bin_data, download_name

    # ── Privacy: wipe all build artefacts and job record right away ──────────
    job_dir = BUILDS_DIR / job_id
    shutil.rmtree(job_dir, ignore_errors=True)
    with builds_lock:
        builds.pop(job_id, None)

    return send_file(
        io.BytesIO(bin_data),
        as_attachment=True,
        download_name=download_name,
        mimetype="application/octet-stream"
    )


@app.route("/api/download_zip/<job_id>")
def api_download_zip(job_id: str):
    return _download_build_artifact(job_id, "zip_path", "application/zip")


@app.route("/api/download_uf2/<job_id>")
def api_download_uf2(job_id: str):
    return _download_build_artifact(job_id, "uf2_path", "application/octet-stream")


def _read_build_artifact(job_id, field):
    with builds_lock:
        job = builds.get(job_id)
        if job is None:
            return jsonify({"error": "Unknown job"}), 404
        if job["status"] != "done" or not job.get(field):
            return jsonify({"error": "Artifact not available"}), 400
        try:
            data = Path(job[field]).read_bytes()
        except FileNotFoundError:
            return jsonify({"error": "Artifact not found"}), 404
        return data, _job_filename(job, field)


def _download_build_artifact(job_id, field, mimetype):
    data, filename = _read_build_artifact(job_id, field)
    if isinstance(filename, int):
        return data, filename
    return send_file(
        io.BytesIO(data),
        as_attachment=True,
        download_name=filename,
        mimetype=mimetype,
    )


@app.route("/api/serial_dfu/<job_id>")
def api_serial_dfu(job_id: str):
    data, filename = _read_build_artifact(job_id, "zip_path")
    if isinstance(filename, int):
        return data, filename
    return _serial_dfu_response(data)


def _serial_dfu_response(data):
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as package:
            if package.getinfo("manifest.json").file_size > 16384:
                raise ValueError("Invalid serial DFU manifest size")
            application = json.loads(package.read("manifest.json"))["manifest"]["application"]
            if not (0 < package.getinfo(application["dat_file"]).file_size <= 512 and
                    0 < package.getinfo(application["bin_file"]).file_size <= 1024**2):
                raise ValueError("Invalid serial DFU package size")
            init = package.read(application["dat_file"])
            image = package.read(application["bin_file"])
    except (ValueError, TypeError, KeyError, RuntimeError, zipfile.BadZipFile):
        return jsonify({"error": "Invalid serial DFU package"}), 422
    return Response(
        len(init).to_bytes(4, "little") + init + image,
        mimetype="application/octet-stream",
        headers={"Cache-Control": "no-store"},
    )


@app.route("/api/manifest/<job_id>")
def api_manifest(job_id: str):
    """
    Returns an esp-web-tools manifest JSON for the given build job.
    The merged .bin is flashed at offset 0x0 (it already includes bootloader + partitions).
    """
    with builds_lock:
        if job_id not in builds:
            return jsonify({"error": "Unknown job"}), 404
        job = builds[job_id]

    if job["status"] != "done" or not job["bin_path"]:
        return jsonify({"error": "Build not ready"}), 400

    env_id  = job.get("env_id", "")
    label   = _env_display_label(env_id)

    manifest = {
        "name": f"MeshCore – {label}",
        "version": "custom-build",
        "builds": [
            {
                "chipFamily": "ESP32-S3",
                "parts": [
                    {
                        "path": f"/api/firmware/{job_id}",
                        "offset": 0
                    }
                ]
            }
        ]
    }
    resp = jsonify(manifest)
    # esp-web-tools fetches the manifest cross-origin from the button element
    resp.headers["Access-Control-Allow-Origin"] = "*"
    return resp


@app.route("/api/firmware/<job_id>")
def api_firmware(job_id: str):
    """Serves the raw merged .bin for esp-web-tools, then wipes all build artefacts."""
    bin_data, filename = _read_build_artifact(job_id, "bin_path")
    if isinstance(filename, int):
        return bin_data, filename

    # Privacy: wipe artefacts and job record immediately
    job_dir = BUILDS_DIR / job_id
    shutil.rmtree(job_dir, ignore_errors=True)
    with builds_lock:
        builds.pop(job_id, None)

    resp = send_file(
        io.BytesIO(bin_data),
        mimetype="application/octet-stream"
    )
    resp.headers["Access-Control-Allow-Origin"] = "*"
    return resp


class ThreadedTLSServer(ThreadedWSGIServer):
    def process_request_thread(self, client, address):
        # Keep slow TLS handshakes off the accept loop so other clients can connect.
        try:
            with self.ssl_context.wrap_socket(
                client, server_side=True, do_handshake_on_connect=False
            ) as tls_client:
                tls_client.settimeout(10)
                tls_client.do_handshake()
                tls_client.settimeout(None)
                super().process_request_thread(tls_client, address)
        except OSError:
            client.close()


if __name__ == "__main__":
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", 5000))
    threading.Thread(target=_maintain_results, name="firmware-cache-cleanup", daemon=True).start()

    # HTTPS support: provide SSL_CERT + SSL_KEY paths for a real certificate,
    # or set SSL_ADHOC=false to disable HTTPS entirely.
    # By default (SSL_ADHOC not set to false and no cert/key pair supplied),
    # Flask uses a self-signed certificate via pyopenssl.
    ssl_context = None
    ssl_cert = os.environ.get("SSL_CERT", "").strip()
    ssl_key  = os.environ.get("SSL_KEY",  "").strip()
    if ssl_cert and ssl_key:
        ssl_context = load_ssl_context(ssl_cert, ssl_key)
    elif os.environ.get("SSL_ADHOC", "true").strip().lower() in ("0", "false", "no"):
        ssl_context = None  # HTTPS explicitly disabled
    else:
        ssl_context = generate_adhoc_ssl_context()

    url_scheme = "https" if ssl_context else "http"
    print(f"Using pio: {PIO_EXE}")
    print(f"Build temp dir: {BUILDS_DIR}")
    print(f"Listening on {url_scheme}://{host}:{port}")
    if ssl_context is None:
        app.run(host=host, port=port, debug=False)
    else:
        server = ThreadedTLSServer(host, port, app)
        server.ssl_context = ssl_context
        server.serve_forever()
