"""
Backend API tests for MeshCore firmware builder.

Tests cover all Flask routes without requiring PlatformIO or network access.
Build jobs are injected directly into the builds registry using fixtures
defined in conftest.py.
"""

import io
import json
import queue
import zipfile

import pytest

import app as app_module
from app import ARCH_ESP32, ARCH_NRF52
from tests.conftest import make_dfu_zip, make_done_job


# ── Index / static routes ─────────────────────────────────────────────────────

class TestStaticRoutes:
    def test_index_returns_200(self, client):
        resp = client.get("/")
        assert resp.status_code == 200
        assert b"MeshCore" in resp.data

    def test_privacy_returns_200(self, client):
        resp = client.get("/privacy")
        assert resp.status_code == 200

    def test_credits_returns_200(self, client):
        resp = client.get("/credits")
        assert resp.status_code == 200


# ── /api/flags ────────────────────────────────────────────────────────────────

class TestApiFlags:
    def test_returns_list(self, client):
        resp = client.get("/api/flags")
        assert resp.status_code == 200
        data = resp.get_json()
        assert isinstance(data, list)
        assert len(data) > 0

    def test_flags_have_required_keys(self, client):
        data = client.get("/api/flags").get_json()
        for flag in data:
            assert "key" in flag
            assert "label" in flag
            assert "default" in flag


# ── /api/variants ─────────────────────────────────────────────────────────────

class TestApiVariants:
    def test_returns_variants(self, client):
        resp = client.get("/api/variants?branch=main")
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["status"] == "ready"
        variants = data["variants"]
        assert isinstance(variants, list)
        assert len(variants) > 0

    def test_variant_has_arch(self, client):
        data = client.get("/api/variants?branch=main").get_json()
        for v in data["variants"]:
            assert "arch" in v
            assert v["arch"] in (ARCH_ESP32, ARCH_NRF52, "rp2040", "stm32")


# ── /api/build ────────────────────────────────────────────────────────────────

class TestApiBuild:
    def test_invalid_env_returns_400(self, client):
        resp = client.post(
            "/api/build",
            data=json.dumps({"env": "nonexistent_env", "branch": "main"}),
            content_type="application/json",
        )
        assert resp.status_code == 400
        data = resp.get_json()
        assert "error" in data

    def test_valid_env_returns_job_id(self, client, monkeypatch):
        # Prevent the actual build thread from doing anything
        monkeypatch.setattr(
            app_module.threading.Thread, "start", lambda self: None
        )
        resp = client.post(
            "/api/build",
            data=json.dumps({"env": "heltec_v3_repeater", "branch": "main"}),
            content_type="application/json",
        )
        assert resp.status_code == 200
        data = resp.get_json()
        assert "job_id" in data
        assert data["job_id"]


# ── /api/status ───────────────────────────────────────────────────────────────

class TestApiStatus:
    def test_unknown_job_returns_404(self, client):
        resp = client.get("/api/status/nonexistent-job-id")
        assert resp.status_code == 404

    def test_done_esp32_job(self, client, done_esp32_job):
        resp = client.get(f"/api/status/{done_esp32_job}")
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["status"] == "done"
        assert data["filename"].endswith(".bin")
        assert data["has_zip"] is False
        assert data["zip_filename"] is None

    def test_done_nrf52_job_has_zip(self, client, done_nrf52_job):
        resp = client.get(f"/api/status/{done_nrf52_job}")
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["status"] == "done"
        assert data["filename"].endswith(".hex")
        assert data["has_zip"] is True
        assert data["zip_filename"] is not None
        assert data["zip_filename"].endswith(".zip")

    def test_queued_job_has_queue_position(self, client):
        job_id = "queued-test-job"
        with app_module.builds_lock:
            app_module.builds[job_id] = {
                "status": "queued",
                "log_queue": queue.Queue(),
                "bin_path": None,
                "zip_path": None,
                "error": None,
                "env_id": "heltec_v3_repeater",
                "arch": ARCH_ESP32,
                "cancelled": False,
                "current_proc": None,
                "debug_files": {},
            }
        try:
            resp = client.get(f"/api/status/{job_id}")
            assert resp.status_code == 200
            data = resp.get_json()
            assert data["status"] == "queued"
            assert data["queue_position"] is not None
        finally:
            with app_module.builds_lock:
                app_module.builds.pop(job_id, None)


# ── /api/download ─────────────────────────────────────────────────────────────

class TestApiDownload:
    def test_unknown_job_returns_404(self, client):
        resp = client.get("/api/download/nonexistent-job-id")
        assert resp.status_code == 404

    def test_esp32_download_returns_bin(self, client, done_esp32_job):
        resp = client.get(f"/api/download/{done_esp32_job}")
        assert resp.status_code == 200
        assert resp.mimetype == "application/octet-stream"
        cd = resp.headers.get("Content-Disposition", "")
        assert ".bin" in cd

    def test_nrf52_download_returns_hex(self, client, done_nrf52_job):
        resp = client.get(f"/api/download/{done_nrf52_job}")
        assert resp.status_code == 200
        assert resp.mimetype == "application/octet-stream"
        cd = resp.headers.get("Content-Disposition", "")
        assert ".hex" in cd

    def test_download_cleans_up_job(self, client, done_esp32_job):
        client.get(f"/api/download/{done_esp32_job}")
        with app_module.builds_lock:
            assert done_esp32_job not in app_module.builds


# ── /api/download_zip ─────────────────────────────────────────────────────────

class TestApiDownloadZip:
    def test_unknown_job_returns_404(self, client):
        resp = client.get("/api/download_zip/nonexistent-job-id")
        assert resp.status_code == 404

    def test_esp32_job_returns_400(self, client, done_esp32_job):
        """ESP32 builds don't produce a zip."""
        resp = client.get(f"/api/download_zip/{done_esp32_job}")
        assert resp.status_code == 400

    def test_nrf52_download_zip_returns_zip(self, client, done_nrf52_job):
        resp = client.get(f"/api/download_zip/{done_nrf52_job}")
        assert resp.status_code == 200
        assert resp.mimetype == "application/zip"
        cd = resp.headers.get("Content-Disposition", "")
        assert ".zip" in cd

    def test_nrf52_download_preserves_the_generated_dfu_archive(self, client, done_nrf52_job):
        from pathlib import Path

        generated = Path(app_module.builds[done_nrf52_job]["zip_path"]).read_bytes()
        resp = client.get(f"/api/download_zip/{done_nrf52_job}")
        assert resp.status_code == 200
        assert resp.data == generated
        with zipfile.ZipFile(io.BytesIO(resp.data)) as archive:
            manifest = json.loads(archive.read("manifest.json"))["manifest"]["application"]
            assert archive.read(manifest["bin_file"]) == b"application"
            assert archive.read(manifest["dat_file"]) == b"init packet"

    def test_nrf52_zip_does_not_clean_up_job(self, client, done_nrf52_job):
        """Downloading the zip must NOT wipe the build job (firmware fetch should do that)."""
        client.get(f"/api/download_zip/{done_nrf52_job}")
        with app_module.builds_lock:
            assert done_nrf52_job in app_module.builds


# ── /api/firmware ─────────────────────────────────────────────────────────────

class TestApiFirmware:
    def test_unknown_job_returns_404(self, client):
        resp = client.get("/api/firmware/nonexistent-job-id")
        assert resp.status_code == 404

    def test_esp32_firmware_returns_binary(self, client, done_esp32_job):
        resp = client.get(f"/api/firmware/{done_esp32_job}")
        assert resp.status_code == 200
        assert resp.mimetype == "application/octet-stream"
        assert len(resp.data) > 0

    def test_firmware_cleans_up_job(self, client, done_esp32_job):
        client.get(f"/api/firmware/{done_esp32_job}")
        with app_module.builds_lock:
            assert done_esp32_job not in app_module.builds

    def test_firmware_cors_header(self, client, done_esp32_job):
        resp = client.get(f"/api/firmware/{done_esp32_job}")
        assert resp.headers.get("Access-Control-Allow-Origin") == "*"


# ── /api/debug ────────────────────────────────────────────────────────────────

class TestApiDebug:
    def test_unknown_job_returns_404(self, client):
        resp = client.get("/api/debug/nonexistent-job-id")
        assert resp.status_code == 404

    def test_known_job_returns_debug_info(self, client, done_esp32_job):
        resp = client.get(f"/api/debug/{done_esp32_job}")
        assert resp.status_code == 200
        data = resp.get_json()
        assert "ready" in data
        assert "files" in data


# ── /api/cancel ───────────────────────────────────────────────────────────────

class TestApiCancel:
    def test_cancel_unknown_job_returns_ok(self, client):
        resp = client.post("/api/cancel/nonexistent-job-id")
        assert resp.status_code == 200
        assert resp.get_json()["ok"] is True

    def test_cancel_running_job(self, client):
        job_id = "running-cancel-test"
        with app_module.builds_lock:
            app_module.builds[job_id] = {
                "status": "running",
                "log_queue": queue.Queue(),
                "bin_path": None,
                "zip_path": None,
                "error": None,
                "env_id": "heltec_v3_repeater",
                "arch": ARCH_ESP32,
                "cancelled": False,
                "current_proc": None,
                "debug_files": {},
            }
        resp = client.post(f"/api/cancel/{job_id}")
        assert resp.status_code == 200
        assert resp.get_json()["ok"] is True


# ── /api/manifest ─────────────────────────────────────────────────────────────

class TestApiManifest:
    def test_unknown_job_returns_404(self, client):
        resp = client.get("/api/manifest/nonexistent-job-id")
        assert resp.status_code == 404

    def test_esp32_manifest_is_valid_json(self, client, done_esp32_job):
        resp = client.get(f"/api/manifest/{done_esp32_job}")
        assert resp.status_code == 200
        data = resp.get_json()
        assert "name" in data
        assert "builds" in data
        assert isinstance(data["builds"], list)


# ── Internal helpers ──────────────────────────────────────────────────────────

class TestHelpers:
    def test_env_filename_esp32(self):
        from app import _env_filename
        assert _env_filename("heltec_v3_repeater", ARCH_ESP32).endswith(".bin")

    def test_env_filename_nrf52(self):
        from app import _env_filename
        assert _env_filename("rak4631_repeater", ARCH_NRF52).endswith(".hex")

    def test_detect_arch_from_extends(self):
        from app import _detect_arch
        ini = "[env:myenv]\nextends = nrf52_base\n"
        assert _detect_arch(ini) == ARCH_NRF52

    def test_detect_arch_from_platform(self):
        from app import _detect_arch
        ini = "[env:myenv]\nplatform = espressif32\n"
        assert _detect_arch(ini) == ARCH_ESP32

    def test_variant_folder_to_label(self):
        from app import _variant_folder_to_label
        assert _variant_folder_to_label("heltec_v3") == "Heltec V3"
        assert "SX1262" in _variant_folder_to_label("lilygo_tbeam_sx1262")


# ── _fix_pio_packages ─────────────────────────────────────────────────────────

class TestFixPioPackages:
    """Unit tests for the corrupt-package-manifest repair helper."""

    def _packages_dir(self, tmp_path: "Path") -> "Path":
        d = tmp_path / ".platformio" / "packages"
        d.mkdir(parents=True)
        return d

    def test_no_packages_dir_returns_empty(self, tmp_path, monkeypatch):
        from app import _fix_pio_packages
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path / "nonexistent")
        assert _fix_pio_packages() == []

    def test_valid_package_not_removed(self, tmp_path, monkeypatch):
        from app import _fix_pio_packages
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        pkg = self._packages_dir(tmp_path) / "toolchain-xtensa-esp32"
        pkg.mkdir()
        (pkg / "package.json").write_text('{"name": "toolchain-xtensa-esp32", "version": "1.0.0"}')
        result = _fix_pio_packages()
        assert result == []
        assert pkg.exists()

    def test_missing_manifest_removed(self, tmp_path, monkeypatch):
        from app import _fix_pio_packages
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        pkg = self._packages_dir(tmp_path) / "toolchain-xtensa-esp32s3"
        pkg.mkdir()
        # No package.json created — simulates a failed/interrupted download
        result = _fix_pio_packages()
        assert "toolchain-xtensa-esp32s3" in result
        assert not pkg.exists()

    def test_empty_manifest_removed(self, tmp_path, monkeypatch):
        from app import _fix_pio_packages
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        pkg = self._packages_dir(tmp_path) / "toolchain-xtensa-esp32s3"
        pkg.mkdir()
        (pkg / "package.json").write_text("")
        result = _fix_pio_packages()
        assert "toolchain-xtensa-esp32s3" in result
        assert not pkg.exists()

    def test_invalid_json_manifest_removed(self, tmp_path, monkeypatch):
        from app import _fix_pio_packages
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        pkg = self._packages_dir(tmp_path) / "toolchain-xtensa-esp32s3"
        pkg.mkdir()
        (pkg / "package.json").write_text("{not valid json")
        result = _fix_pio_packages()
        assert "toolchain-xtensa-esp32s3" in result
        assert not pkg.exists()

    def test_mixed_packages(self, tmp_path, monkeypatch):
        """Valid packages are kept; corrupt ones are removed."""
        from app import _fix_pio_packages
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        pkgs_dir = self._packages_dir(tmp_path)

        good = pkgs_dir / "tool-cmake"
        good.mkdir()
        (good / "package.json").write_text('{"name": "tool-cmake"}')

        corrupt = pkgs_dir / "toolchain-xtensa-esp32s3"
        corrupt.mkdir()
        # empty manifest

        result = _fix_pio_packages()
        assert result == ["toolchain-xtensa-esp32s3"]
        assert good.exists()
        assert not corrupt.exists()

    def test_non_directory_entries_ignored(self, tmp_path, monkeypatch):
        """Regular files inside packages/ do not trigger removal."""
        from app import _fix_pio_packages
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        pkgs_dir = self._packages_dir(tmp_path)
        (pkgs_dir / "some_file.txt").write_text("hello")
        result = _fix_pio_packages()
        assert result == []


# ── Build cache ───────────────────────────────────────────────────────────────

class TestBuildCache:
    """Unit tests for the firmware build result cache.

    The cache key is composed of four independent dimensions:
      - hardware variant  (variant folder name, e.g. "heltec_v3")
      - firmware type     (e.g. "repeater", "room_server")
      - branch            (e.g. "main", "develop")
      - git commit hash   (resolved via git ls-remote; "" when unavailable)

    Builds that use any custom flags are never written to or read from the
    cache — they are always built fresh.
    """

    def _prime_cache(self, tmp_path, variant, firmware_type, branch,
                     arch=ARCH_ESP32, commit="a" * 40):
        """Create a cache entry for the given parameters and return the cache key."""
        from app import _build_cache_key, BUILD_CACHE, BUILD_CACHE_LOCK

        key = _build_cache_key(variant, firmware_type, branch, commit, f"{variant}_{firmware_type}", arch=arch)
        cache_dir = tmp_path / "cache" / key
        cache_dir.mkdir(parents=True)

        ext = ".hex" if arch == ARCH_NRF52 else ".bin"
        bin_file = cache_dir / f"firmware{ext}"
        bin_file.write_bytes(b"\xca\xfe\xba\xbe" * 4)

        entry = {
            "bin_path": str(bin_file),
            "zip_path": None,
            "arch": arch,
            "env_id": f"{variant}_{firmware_type}",
        }
        with BUILD_CACHE_LOCK:
            BUILD_CACHE[key] = entry
        return key

    def teardown_method(self):
        """Remove any cache entries and associated files added by tests."""
        import shutil as _shutil
        import app as app_module
        with app_module.BUILD_CACHE_LOCK:
            for entry in app_module.BUILD_CACHE.values():
                try:
                    from pathlib import Path as _Path
                    bin_parent = _Path(entry["bin_path"]).parent
                    if bin_parent.is_dir():
                        _shutil.rmtree(str(bin_parent), ignore_errors=True)
                except Exception:
                    pass
            app_module.BUILD_CACHE.clear()

    # ── Key unit tests ────────────────────────────────────────────────────────

    def test_cache_key_is_deterministic(self):
        from app import _build_cache_key
        commit = "a" * 40
        k1 = _build_cache_key("heltec_v3", "repeater", "main", commit)
        k2 = _build_cache_key("heltec_v3", "repeater", "main", commit)
        assert k1 == k2

    def test_cache_key_differs_for_different_variant(self):
        from app import _build_cache_key
        k1 = _build_cache_key("heltec_v3", "repeater", "main", "")
        k2 = _build_cache_key("rak4631",   "repeater", "main", "")
        assert k1 != k2

    def test_cache_key_differs_for_different_firmware_type(self):
        from app import _build_cache_key
        k1 = _build_cache_key("heltec_v3", "repeater",    "main", "")
        k2 = _build_cache_key("heltec_v3", "room_server", "main", "")
        assert k1 != k2

    def test_cache_key_differs_for_different_branch(self):
        from app import _build_cache_key
        k1 = _build_cache_key("heltec_v3", "repeater", "main",    "")
        k2 = _build_cache_key("heltec_v3", "repeater", "develop", "")
        assert k1 != k2

    def test_cache_key_differs_for_different_commit(self):
        from app import _build_cache_key
        k1 = _build_cache_key("heltec_v3", "repeater", "main", "a" * 40)
        k2 = _build_cache_key("heltec_v3", "repeater", "main", "b" * 40)
        assert k1 != k2

    def test_cache_key_with_commit_differs_from_without(self):
        from app import _build_cache_key
        k1 = _build_cache_key("heltec_v3", "repeater", "main", "")
        k2 = _build_cache_key("heltec_v3", "repeater", "main", "a" * 40)
        assert k1 != k2

    def test_cache_key_all_dimensions_independent(self):
        """Changing any single dimension produces a distinct key."""
        from app import _build_cache_key
        base         = _build_cache_key("heltec_v3", "repeater",    "main",    "")
        diff_variant = _build_cache_key("rak4631",   "repeater",    "main",    "")
        diff_fw_type = _build_cache_key("heltec_v3", "room_server", "main",    "")
        diff_branch  = _build_cache_key("heltec_v3", "repeater",    "develop", "")
        diff_commit  = _build_cache_key("heltec_v3", "repeater",    "main",    "a" * 40)
        assert len({base, diff_variant, diff_fw_type, diff_branch, diff_commit}) == 5

    # ── Parametrized key-uniqueness tests ─────────────────────────────────────

    def test_all_key_combinations_are_unique(self):
        """Every combination of test dimensions must produce a distinct cache key."""
        from app import _build_cache_key
        combos = [
            ("heltec_v3", "repeater",    "main",    ""),
            ("heltec_v3", "repeater",    "develop", ""),
            ("heltec_v3", "room_server", "main",    ""),
            ("rak4631",   "repeater",    "main",    ""),
            ("heltec_v3", "repeater",    "main",    "a" * 40),
            ("rak4631",   "repeater",    "main",    "b" * 40),
            ("heltec_v3", "room_server", "develop", "a" * 40),
            ("rak4631",   "repeater",    "develop", "b" * 40),
        ]
        keys = [_build_cache_key(*c) for c in combos]
        assert len(set(keys)) == len(keys), "Duplicate cache key detected"

    # ── Cache hit / miss via /api/build ───────────────────────────────────────

    def test_cache_hit_returns_done_job_immediately(self, client, tmp_path):
        """Cache hit must return a job already in 'done' state — no build thread."""
        self._prime_cache(tmp_path, "heltec_v3", "repeater", "main")

        resp = client.post(
            "/api/build",
            data=json.dumps({"env": "heltec_v3_repeater", "branch": "main"}),
            content_type="application/json",
        )
        assert resp.status_code == 200
        job_id = resp.get_json()["job_id"]
        with app_module.builds_lock:
            job = app_module.builds.get(job_id)
        assert job is not None
        assert job["status"] == "done"

    def test_cache_hit_job_has_correct_bin_path(self, client, tmp_path):
        """Cached job bin_path must point to an existing file."""
        self._prime_cache(tmp_path, "heltec_v3", "repeater", "main")

        resp = client.post(
            "/api/build",
            data=json.dumps({"env": "heltec_v3_repeater", "branch": "main"}),
            content_type="application/json",
        )
        job_id = resp.get_json()["job_id"]
        with app_module.builds_lock:
            job = app_module.builds[job_id]
        from pathlib import Path
        assert Path(job["bin_path"]).exists()

    def test_cache_miss_starts_build_thread(self, client, monkeypatch):
        """Cache miss must start a build thread."""
        from app import BUILD_CACHE, BUILD_CACHE_LOCK
        with BUILD_CACHE_LOCK:
            BUILD_CACHE.clear()

        thread_started = []
        monkeypatch.setattr(
            app_module.threading.Thread, "start",
            lambda self: thread_started.append(True),
        )
        resp = client.post(
            "/api/build",
            data=json.dumps({"env": "heltec_v3_repeater", "branch": "main"}),
            content_type="application/json",
        )
        assert resp.status_code == 200
        assert thread_started, "Build thread was not started on cache miss"

    def test_status_endpoint_for_cached_job(self, client, tmp_path):
        """The /api/status endpoint must report 'done' for a cache-hit job."""
        self._prime_cache(tmp_path, "heltec_v3", "repeater", "main")

        build_resp = client.post(
            "/api/build",
            data=json.dumps({"env": "heltec_v3_repeater", "branch": "main"}),
            content_type="application/json",
        )
        job_id = build_resp.get_json()["job_id"]
        assert client.get(f"/api/status/{job_id}").get_json()["status"] == "done"

    # ── Commit-hash cache behaviour ───────────────────────────────────────────

    def test_cache_miss_for_different_commit(self, client, tmp_path, monkeypatch):
        """Cache entry stored under commit_A must not serve a request for commit_B."""
        commit_a = "a" * 40
        commit_b = "b" * 40
        self._prime_cache(tmp_path, "heltec_v3", "repeater", "main", commit=commit_a)
        monkeypatch.setattr(app_module, "_get_branch_head_commit", lambda branch: commit_b)

        thread_started = []
        monkeypatch.setattr(
            app_module.threading.Thread, "start",
            lambda self: thread_started.append(True),
        )
        resp = client.post(
            "/api/build",
            data=json.dumps({"env": "heltec_v3_repeater", "branch": "main"}),
            content_type="application/json",
        )
        assert resp.status_code == 200
        assert thread_started, "Build thread should start when commit differs from cached entry"

    def test_cache_hit_with_matching_commit(self, client, tmp_path, monkeypatch):
        """Cache entry for a specific commit is served when the same commit is current."""
        commit = "a" * 40
        self._prime_cache(tmp_path, "heltec_v3", "repeater", "main", commit=commit)
        monkeypatch.setattr(app_module, "_get_branch_head_commit", lambda branch: commit)

        resp = client.post(
            "/api/build",
            data=json.dumps({"env": "heltec_v3_repeater", "branch": "main"}),
            content_type="application/json",
        )
        assert resp.status_code == 200
        job_id = resp.get_json()["job_id"]
        with app_module.builds_lock:
            job = app_module.builds.get(job_id)
        assert job is not None
        assert job["status"] == "done"

    def test_cache_miss_when_ls_remote_fails(self, client, tmp_path, monkeypatch):
        """When ls-remote returns '' (network failure), entries stored with a real
        commit hash must not be served."""
        commit = "d" * 40
        self._prime_cache(tmp_path, "heltec_v3", "repeater", "main", commit=commit)
        monkeypatch.setattr(app_module, "_get_branch_head_commit", lambda branch: "")

        thread_started = []
        monkeypatch.setattr(
            app_module.threading.Thread, "start",
            lambda self: thread_started.append(True),
        )
        resp = client.post(
            "/api/build",
            data=json.dumps({"env": "heltec_v3_repeater", "branch": "main"}),
            content_type="application/json",
        )
        assert resp.status_code == 200
        assert thread_started, "Build should start when ls-remote returns no commit"

    @pytest.mark.parametrize("commit", ["a" * 40, "f" * 40])
    def test_cache_hit_parametrized_by_commit(self, client, tmp_path, monkeypatch, commit):
        """Cache hit works for a resolved firmware revision."""
        self._prime_cache(tmp_path, "heltec_v3", "repeater", "main", commit=commit)
        monkeypatch.setattr(app_module, "_get_branch_head_commit", lambda branch: commit)

        resp = client.post(
            "/api/build",
            data=json.dumps({"env": "heltec_v3_repeater", "branch": "main"}),
            content_type="application/json",
        )
        assert resp.status_code == 200
        job_id = resp.get_json()["job_id"]
        with app_module.builds_lock:
            job = app_module.builds.get(job_id)
        assert job is not None
        assert job["status"] == "done"

    # ── Custom-flags bypass ───────────────────────────────────────────────────

    @pytest.mark.parametrize("flags", [
        {"ADVERT_NAME": "mynode"},
        {"ADVERT_NAME": "mynode", "WIFI_SSID": "myhome"},
        {"BLE_PIN_CODE": "123456"},
    ])
    def test_flagged_build_skips_cache_lookup(self, client, tmp_path, monkeypatch, flags):
        """Any non-empty custom_flags dict must bypass the cache and start a build."""
        self._prime_cache(tmp_path, "heltec_v3", "repeater", "main")

        thread_started = []
        monkeypatch.setattr(
            app_module.threading.Thread, "start",
            lambda self: thread_started.append(True),
        )
        resp = client.post(
            "/api/build",
            data=json.dumps({"env": "heltec_v3_repeater", "branch": "main", "flags": flags}),
            content_type="application/json",
        )
        assert resp.status_code == 200
        assert thread_started, f"Flagged build with {flags!r} should bypass cache"

    # ── Variant and firmware_type dimension hit/miss ──────────────────────────

    def test_cache_miss_for_different_variant(self, client, tmp_path, monkeypatch):
        """Cache entry for heltec_v3 must not be served for rak4631."""
        self._prime_cache(tmp_path, "heltec_v3", "repeater", "main")

        thread_started = []
        monkeypatch.setattr(
            app_module.threading.Thread, "start",
            lambda self: thread_started.append(True),
        )
        resp = client.post(
            "/api/build",
            data=json.dumps({"env": "rak4631_repeater", "branch": "main"}),
            content_type="application/json",
        )
        assert resp.status_code == 200
        assert thread_started, "Different variant should cause cache miss"

    def test_cache_miss_for_different_firmware_type(self, client, tmp_path, monkeypatch):
        """Cache entry for 'repeater' must not be served for 'room_server'."""
        self._prime_cache(tmp_path, "heltec_v3", "repeater", "main")

        thread_started = []
        monkeypatch.setattr(
            app_module.threading.Thread, "start",
            lambda self: thread_started.append(True),
        )
        resp = client.post(
            "/api/build",
            data=json.dumps({"env": "heltec_v3_room_server", "branch": "main"}),
            content_type="application/json",
        )
        assert resp.status_code == 200
        assert thread_started, "Different firmware type should cause cache miss"

    def test_cache_miss_for_different_branch(self, client, tmp_path, monkeypatch):
        """Cache entry for 'main' must not be served when 'develop' is requested."""
        self._prime_cache(tmp_path, "heltec_v3", "repeater", "main")

        monkeypatch.setattr(
            app_module, "BRANCH_ENV_TO_VARIANT",
            {
                "main":    {"heltec_v3_repeater": "heltec_v3", "heltec_v3_room_server": "heltec_v3", "rak4631_repeater": "rak4631"},
                "develop": {"heltec_v3_repeater": "heltec_v3"},
            },
        )
        monkeypatch.setattr(
            app_module, "BRANCH_ENV_TYPE_MAP",
            {
                "main":    {"heltec_v3_repeater": "repeater", "heltec_v3_room_server": "room_server", "rak4631_repeater": "repeater"},
                "develop": {"heltec_v3_repeater": "repeater"},
            },
        )
        monkeypatch.setattr(
            app_module, "BRANCH_ENV_ARCH_MAP",
            {
                "main":    {"heltec_v3_repeater": ARCH_ESP32, "heltec_v3_room_server": ARCH_ESP32, "rak4631_repeater": ARCH_NRF52},
                "develop": {"heltec_v3_repeater": ARCH_ESP32},
            },
        )

        thread_started = []
        monkeypatch.setattr(
            app_module.threading.Thread, "start",
            lambda self: thread_started.append(True),
        )
        resp = client.post(
            "/api/build",
            data=json.dumps({"env": "heltec_v3_repeater", "branch": "develop"}),
            content_type="application/json",
        )
        assert resp.status_code == 200
        assert thread_started, "Different branch should cause cache miss"

    # ── _get_branch_head_commit unit tests ────────────────────────────────────

    def test_get_branch_head_commit_returns_empty_on_timeout(self, monkeypatch):
        """A subprocess.TimeoutExpired must be swallowed and '' returned."""
        import subprocess as _sp
        monkeypatch.setattr(_sp, "run",
            lambda *a, **kw: (_ for _ in ()).throw(_sp.TimeoutExpired(cmd="git", timeout=10)))
        from app import _get_branch_head_commit
        assert _get_branch_head_commit("main") == ""

    def test_get_branch_head_commit_returns_empty_on_oserror(self, monkeypatch):
        """An OSError (e.g. git not installed) must be swallowed and '' returned."""
        import subprocess as _sp
        monkeypatch.setattr(_sp, "run",
            lambda *a, **kw: (_ for _ in ()).throw(OSError("not found")))
        from app import _get_branch_head_commit
        assert _get_branch_head_commit("main") == ""

    def test_get_branch_head_commit_ignores_invalid_hash(self, monkeypatch):
        """A result whose hash is not 40 or 64 chars must be ignored and '' returned."""
        import subprocess as _sp
        class _FakeResult:
            returncode = 0
            stdout = "deadbeef\trefs/heads/main\n"  # only 8 chars
        monkeypatch.setattr(_sp, "run", lambda *a, **kw: _FakeResult())
        from app import _get_branch_head_commit
        assert _get_branch_head_commit("main") == ""

    def test_get_branch_head_commit_returns_valid_sha1(self, monkeypatch):
        """A well-formed 40-char SHA-1 hash must be returned as-is."""
        import subprocess as _sp
        sha = "a" * 40
        class _FakeResult:
            returncode = 0
            stdout = f"{sha}\trefs/heads/main\n"
        monkeypatch.setattr(_sp, "run", lambda *a, **kw: _FakeResult())
        from app import _get_branch_head_commit
        assert _get_branch_head_commit("main") == sha


# ── Room-server existence check removed ────────────────────────────────────────

class TestRoomServerCheckRemoved:
    """Verify that run_build no longer adds a room-server folder check to debug_files."""

    def test_debug_files_do_not_contain_room_server_key(self, client, done_esp32_job):
        """The debug_files dict must not include the removed room-server existence entry."""
        resp = client.get(f"/api/debug/{done_esp32_job}")
        assert resp.status_code == 200
        data = resp.get_json()
        files = data.get("files", {})
        assert "examples/simple_repeater_room_server" not in files



def test_flag_override_only_changes_selected_environment(tmp_path):
    from app import set_flag_in_file

    ini = tmp_path / "platformio.ini"
    ini.write_text(
        "[board]\nbuild_flags = -D COMMON=1\n\n"
        "[env:first]\nbuild_flags = ${board.build_flags}\n  -D ADVERT_LAT=0.0\n\n"
        "[env:second]\nbuild_flags = ${board.build_flags}\n  -D ADVERT_LAT=1.0\n"
    )
    set_flag_in_file(ini, "env:second", "ADVERT_LAT", "2.0")
    content = ini.read_text()
    assert "[env:first]\nbuild_flags = ${board.build_flags}\n  -D ADVERT_LAT=0.0" in content
    assert "[env:second]\nbuild_flags = ${board.build_flags}\n  -D ADVERT_LAT=2.0" in content


def test_flag_override_adds_to_selected_environment(tmp_path):
    from app import set_flag_in_file

    ini = tmp_path / "platformio.ini"
    ini.write_text("[env:first]\nbuild_flags =\n  ${board.build_flags}\n\n[env:second]\n")
    set_flag_in_file(ini, "env:first", "BLE_PIN_CODE", "654321")
    assert "  ${board.build_flags}\n  -D BLE_PIN_CODE=654321\n\n[env:second]" in ini.read_text()


def test_persistent_firmware_cache_survives_loss_of_memory_index(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "BUILD_CACHE_DIR", tmp_path)
    monkeypatch.setattr(app_module, "BUILD_CACHE", {})
    firmware = tmp_path / "firmware.bin"
    firmware.write_bytes(b"firmware")
    app_module._save_cached_firmware("test-key", firmware, None, ARCH_ESP32, "test-env")
    app_module.BUILD_CACHE.clear()
    firmware.unlink()
    cached = app_module._cached_firmware("test-key")
    assert cached["env_id"] == "test-env"
    from pathlib import Path
    assert Path(cached["bin_path"]).read_bytes() == b"firmware"


def test_deployment_lock_rejects_new_build(client, tmp_path, monkeypatch):
    fcntl = pytest.importorskip("fcntl")
    lock_path = tmp_path / "builds.lock"
    monkeypatch.setattr(app_module, "MAINTENANCE_LOCK_PATH", str(lock_path))
    with lock_path.open("wb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        response = client.post("/api/build", json={"env": "heltec_v3_repeater", "flags": {"ADVERT_NAME": "Test"}})
    assert response.status_code == 503
    assert "maintenance" in response.get_json()["error"].lower()


def test_official_release_catalog_filters_prereleases(monkeypatch):
    monkeypatch.setattr(app_module, "RELEASES_CACHE", {})
    releases = [
        {"tag_name": "repeater-v1.19.0", "draft": False, "prerelease": False, "published_at": "2026-12-05T12:00:00Z"},
        {"tag_name": "repeater-v1.20.0-rc1", "draft": False, "prerelease": True},
        {"tag_name": "repeater-v1.20.0", "draft": True, "prerelease": False},
    ]

    def fetch(request, **kwargs):
        assert request.full_url.startswith("https://api.github.com/repos/meshcore-dev/MeshCore/releases?")
        return io.BytesIO(json.dumps(releases).encode())

    monkeypatch.setattr(app_module.urllib.request, "urlopen", fetch)
    assert app_module._get_official_releases() == {"repeater-v1.19.0": "2026-12-05"}


def test_repo_release_catalog_and_tag_source(client, monkeypatch):
    repo_url = "https://github.com/ElectroMW/MeshCore.git"
    tag = "bbn-brew-v0.3.2"
    monkeypatch.setattr(app_module, "MESHCORE_REPO_URL", repo_url)
    monkeypatch.setattr(app_module, "RELEASES_CACHE", {})
    releases = [
        {"tag_name": tag, "draft": False, "prerelease": False, "published_at": "2026-12-20T12:00:00Z"},
        {"tag_name": "bbn-brew-v0.4.0-dev.1", "draft": False, "prerelease": True},
        {"tag_name": "bbn-brew-v0.4.0", "draft": True, "prerelease": False},
    ]

    def fetch(request, **kwargs):
        assert request.full_url.startswith("https://api.github.com/repos/ElectroMW/MeshCore/releases?")
        return io.BytesIO(json.dumps(releases).encode())

    monkeypatch.setattr(app_module.urllib.request, "urlopen", fetch)
    data = client.get("/api/repo-releases").get_json()
    assert data == {
        "releases": [tag, "bbn-brew-v0.4.0-dev.1"],
        "release_dates": {tag: "2026-12-20", "bbn-brew-v0.4.0-dev.1": ""},
        "repo_url": repo_url,
    }
    source = f"repo-release:{tag}"
    assert app_module._firmware_source(source) == (repo_url, f"refs/tags/{tag}")
    assert app_module._firmware_source(f"release:{tag}") == (app_module.GITHUB_URL, f"refs/tags/{tag}")
    assert app_module._env_filename("heltec_v3_repeater", source=source) == (
        "meshcore_heltec_v3_repeater_repo-release_bbn-brew-v0.3.2.bin"
    )


def test_prebuilt_catalog_gives_the_meshcore_version_each_release_is_based_on(client, monkeypatch):
    monkeypatch.setattr(app_module, "RELEASES_CACHE", {})
    monkeypatch.setattr(app_module, "RELEASE_BASES", {})
    releases = [
        {"tag_name": "bbn-brew-v0.7.0", "draft": False, "prerelease": False, "assets": [],
         "body": "BBN Brew 0.7.0 is based on MeshCore v1.19.0. Files for each board."},
        {"tag_name": "bbn-brew-v0.3.3", "draft": False, "prerelease": False, "assets": [],
         "body": "Board-specific firmware images for this tag."},
        {"tag_name": "bbn-brew-v0.3.2", "draft": False, "prerelease": False, "assets": [], "body": None},
        {"tag_name": "bbn-brew-v0.9.0", "draft": True, "prerelease": False, "assets": [],
         "body": "based on MeshCore v1.20.0"},
    ]
    monkeypatch.setattr(app_module.urllib.request, "urlopen",
                        lambda request, **kwargs: io.BytesIO(json.dumps(releases).encode()))
    family = client.get("/api/prebuilt").get_json()["families"][0]
    assert family["meshcore_versions"] == {"bbn-brew-v0.7.0": "v1.19.0"}


def test_prebuilt_release_catalog_identifies_downloadable_releases(client, monkeypatch):
    monkeypatch.setattr(app_module, "RELEASES_CACHE", {})
    available = "bbn-brew-v0.3.2"
    empty = "bbn-brew-v0.3.3"
    releases = [
        {"tag_name": tag, "draft": False, "prerelease": False,
         "assets": [{"name": asset, "state": "uploaded", "size": 100}]}
        for tag, asset in [(empty, "SHA256SUMS.txt"), (available, "RAK_4631_repeater--nrf52.uf2")]
    ]
    requests = []

    def fetch(request, **kwargs):
        requests.append(request.full_url)
        return io.BytesIO(json.dumps(releases).encode())

    monkeypatch.setattr(app_module.urllib.request, "urlopen", fetch)
    family = client.get("/api/prebuilt").get_json()["families"][0]
    assert family["releases"] == [empty, available]
    assert family["image_releases"] == [available]
    assert len(requests) == 1


def test_annotated_release_uses_upstream_commit(monkeypatch):
    import subprocess

    ref = "refs/tags/repeater-v1.19.0"

    def ls_remote(args, **kwargs):
        assert args == ["git", "ls-remote", app_module.GITHUB_URL, ref, ref + "^{}"]
        return subprocess.CompletedProcess(args, 0, "a" * 40 + f"\t{ref}\n" + "b" * 40 + f"\t{ref}^{{}}\n")

    monkeypatch.setattr(app_module.subprocess, "run", ls_remote)
    assert app_module._get_branch_head_commit("release:repeater-v1.19.0") == "b" * 40


def test_queue_slots_follow_submission_order(monkeypatch):
    import threading

    monkeypatch.setattr(app_module, "builds", {"first": {"status": "queued"}, "second": {"status": "queued"}})
    monkeypatch.setattr(app_module, "build_semaphore", threading.Semaphore(1))
    attempted = threading.Event()
    acquired = threading.Event()

    def wait_second():
        attempted.set()
        if app_module._wait_for_build_slot("second"):
            acquired.set()

    thread = threading.Thread(target=wait_second, daemon=True)
    thread.start()
    try:
        assert attempted.wait(1)
        assert app_module._wait_for_build_slot("first")
        assert not acquired.is_set()
        with app_module.build_slots_changed:
            app_module.build_semaphore.release()
            app_module.build_slots_changed.notify_all()
        assert acquired.wait(1)
    finally:
        with app_module.build_slots_changed:
            app_module.builds["second"]["status"] = "cancelled"
            app_module.build_slots_changed.notify_all()
        thread.join(1)


def test_hardware_targets_keep_distinct_transmit_power_options():
    folder = "ikoka_nano_nrf"
    targets = [f"{folder}_{power}dbm_{role}"
               for power in (22, 30, 33) for role in ("repeater", "room_server")]
    content = "[ikoka_nano_nrf]\nextends = nrf52_base\n" + "".join(
        f"\n[env:{target}]\nextends = ikoka_nano_nrf\n" for target in targets
    )
    variants = app_module._variant_environments(folder, content)
    assert {variant["id"] for variant in variants} == set(targets)
    assert [variant["label"] for variant in variants if variant["type"] == "repeater"] == [
        "Repeater — 22 dBm", "Repeater — 30 dBm", "Repeater — 33 dBm",
    ]
    assert all(variant["arch"] == ARCH_NRF52 for variant in variants)


def test_hardware_targets_keep_radio_and_role_qualifiers():
    content = """
[e22]
extends = esp32_base

[env:Generic_E22_sx1262_repeater]
[env:Generic_E22_sx1268_repeater]
[env:Generic_E22_sx1268_repeater_bridge_espnow]
"""
    targets = app_module._variant_environments("generic-e22", content)
    assert {target["label"] for target in targets} == {
        "Repeater — SX1262", "Repeater — SX1268", "Repeater — SX1268 Bridge Espnow",
    }


def test_variant_refresh_fetches_only_when_branch_revision_changes(client, monkeypatch):
    branch = "spam9b-any-region"
    old_commit, new_commit = "a" * 40, "b" * 40
    target = "ikoka_nano_nrf_30dbm_repeater_ble_dfu"
    content = (
        "[ikoka_nano_nrf]\nextends = nrf52_base\n"
        "[env:ikoka_nano_nrf_30dbm_repeater]\n"
        f"[env:{target}]\nextends = env:ikoka_nano_nrf_30dbm_repeater\n"
    )
    environments = app_module._variant_environments("ikoka_nano_nrf", content)
    assert next(e for e in environments if e["id"] == target)["label"] == "Repeater — 30 dBm BLE DFU"
    old_catalog = [{"id": "ikoka_nano_nrf", "envs": environments[:1]}]
    new_catalog = [{"id": "ikoka_nano_nrf", "envs": environments}]
    monkeypatch.setitem(app_module.BRANCH_VARIANT_CACHE, branch, old_catalog)
    monkeypatch.setitem(app_module.BRANCH_VARIANT_REVISIONS, branch, old_commit)
    fetched = []

    def discover(selected_branch, commit):
        fetched.append((selected_branch, commit))
        return new_catalog

    monkeypatch.setattr(app_module, "_discover_variants", discover)
    assert app_module._refresh_branch_variants(branch, old_commit) is old_catalog
    assert fetched == []
    assert app_module._refresh_branch_variants(branch, new_commit) is new_catalog
    assert app_module._refresh_branch_variants(branch, new_commit) is new_catalog
    assert fetched == [(branch, new_commit)]
    assert app_module.BRANCH_ENV_ARCH_MAP[branch][target] == ARCH_NRF52


def test_dfu_cache_key_skips_legacy_hex_wrappers():
    from app import _build_cache_key

    args = ("ikoka_nano_nrf", "repeater", "main", "a" * 40, "ikoka_nano_nrf_30dbm_repeater_ble_dfu")
    assert _build_cache_key(*args, arch=ARCH_NRF52) != _build_cache_key(*args)
    assert _build_cache_key(*args, arch=ARCH_ESP32) == _build_cache_key(*args)


def test_esp32c6_base_uses_esp32_build_architecture():
    ini = "[board]\nextends = esp32c6_base\n[env:board_repeater]\nextends = board\n"
    assert app_module._variant_environments("board", ini)[0]["arch"] == ARCH_ESP32


@pytest.mark.parametrize("arch, files, expected", [
    (ARCH_ESP32, ("firmware.bin", "firmware-merged.bin"), "firmware-merged.bin"),
    (ARCH_NRF52, ("firmware.hex",), "firmware.hex"),
    ("rp2040", ("firmware.bin", "firmware.uf2"), "firmware.uf2"),
    ("rp2040", ("firmware.bin",), "firmware.bin"),
    ("stm32", ("firmware.bin", "firmware.elf"), "firmware.bin"),
])
def test_native_firmware_artifact_is_downloaded_with_its_actual_extension(client, tmp_path, arch, files, expected):
    for name in files:
        (tmp_path / name).write_bytes(name.encode())
    artifact, package = app_module._firmware_artifacts(tmp_path, arch)
    assert artifact.name == expected
    assert package is None
    job_id = "native-artifact"
    app_module.builds[job_id] = {
        "status": "done", "error": None, "env_id": "board", "arch": arch,
        "bin_path": str(artifact),
    }
    status = client.get(f"/api/status/{job_id}").get_json()
    assert status["filename"] == f"meshcore_board{artifact.suffix}"
    assert not status["has_zip"]
    response = client.get(f"/api/download/{job_id}")
    assert status["filename"] in response.headers["Content-Disposition"]
    assert response.data == expected.encode()


def test_dfu_artifact_preserves_platformio_archive_and_rejects_hex_wrapper(tmp_path):
    (tmp_path / "firmware.hex").write_bytes(b":00000001FF\n")
    package = tmp_path / "firmware.zip"
    with zipfile.ZipFile(package, "w") as archive:
        archive.writestr("firmware.hex", ":00000001FF\n")
    with pytest.raises(RuntimeError, match="invalid nRF52 DFU ZIP"):
        app_module._firmware_artifacts(tmp_path, ARCH_NRF52)
    make_dfu_zip(package)
    original = package.read_bytes()
    assert app_module._firmware_artifacts(tmp_path, ARCH_NRF52) == (tmp_path / "firmware.hex", package)
    assert package.read_bytes() == original


def test_legacy_hex_only_cache_is_replaced_by_real_dfu_for_identical_requests(client, tmp_path, monkeypatch):
    cache_dir = tmp_path / "firmware-cache"
    cache_dir.mkdir()
    monkeypatch.setattr(app_module, "BUILD_CACHE_DIR", cache_dir)
    monkeypatch.setattr(app_module, "BUILD_CACHE", {})
    variant, role, branch, revision = "rak4631", "repeater", "main", "a" * 40
    env = "rak4631_repeater"
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    hex_file = legacy / "firmware.hex"
    hex_file.write_bytes(b":00000001FF\n")
    legacy_zip = legacy / "firmware_dfu.zip"
    with zipfile.ZipFile(legacy_zip, "w") as archive:
        archive.write(hex_file, "firmware.hex")
    legacy_key = app_module._build_cache_key(variant, role, branch, revision, env)
    app_module._save_cached_firmware(legacy_key, hex_file, legacy_zip, ARCH_NRF52, env)

    output = tmp_path / "platformio"
    output.mkdir()
    (output / "firmware.hex").write_bytes(hex_file.read_bytes())
    make_dfu_zip(output / "firmware.zip")
    compiled = []

    def complete_build(job_id, env_id, folder, env_type, flags, source, arch, maintenance_lock):
        compiled.append(env_id)
        firmware, package = app_module._firmware_artifacts(output, arch)
        key = app_module._build_cache_key(folder, env_type, source, revision, env_id, arch=arch)
        app_module._save_cached_firmware(key, firmware, package, arch, env_id)
        app_module.builds[job_id].update(status="done", bin_path=str(firmware), zip_path=str(package))

    monkeypatch.setattr(app_module, "run_build", complete_build)
    monkeypatch.setattr(app_module.threading.Thread, "start", lambda thread: thread.run())
    for _ in range(2):
        response = client.post("/api/build", json={"env": env, "branch": branch})
        assert response.status_code == 200
        job = response.get_json()["job_id"]
        archive = client.get(f"/api/download_zip/{job}")
        assert archive.status_code == 200
        assert archive.data == (output / "firmware.zip").read_bytes()
        with zipfile.ZipFile(io.BytesIO(archive.data)) as package:
            manifest = json.loads(package.read("manifest.json"))["manifest"]["application"]
            assert package.read(manifest["bin_file"]) == b"application"
            assert package.read(manifest["dat_file"]) == b"init packet"
    assert compiled == [env]


@pytest.mark.parametrize("flags, message", [
    (["ADVERT_NAME"], "JSON object"),
    ({"ADVERT_NAME": "Line one\nLine two"}, "cannot be used"),
    ({"ADVERT_LAT": "100"}, "between -90 and 90"),
    ({"ADVERT_LON": True}, "text or a number"),
])
def test_invalid_flags_are_rejected_before_build_admission(client, flags, message):
    response = client.post("/api/build", json={"env": "heltec_v3_repeater", "flags": flags})
    assert response.status_code == 400
    assert message in response.get_json()["error"]


def test_build_queue_has_a_pending_limit(client, monkeypatch):
    monkeypatch.setattr(app_module, "MAX_PENDING_BUILDS", 1)
    app_module.builds["running-test"] = {"status": "running"}
    response = client.post("/api/build", json={"env": "heltec_v3_repeater", "flags": {"ADVERT_NAME": "Test"}})
    assert response.status_code == 503
    assert "queue is full" in response.get_json()["error"]


def test_bbn_heltec_combined_companion_requires_wifi_flag():
    source = """
[env:heltec_v4_r8_companion_radio_ble]
build_flags =
  -D BLE_PIN_CODE=123456
  -D ENABLE_WIFI_INTERFACE
[env:heltec_v4_r8_tft_companion_radio_ble]
build_flags =
  -D BLE_PIN_CODE=123456
[env:heltec_v4_r8_tft_companion_radio_wifi]
build_flags =
  -D ENABLE_WIFI_INTERFACE
"""
    catalog = app_module._variant_environments("heltec_v4_r8", source, "bbn-brew")
    oled, tft, wifi = catalog
    assert "BLE + Wi-Fi" in oled["label"] and oled["combined_wifi"]
    assert "BLE + Wi-Fi" not in tft["label"] and "combined_wifi" not in tft
    assert "Wi-Fi only" in wifi["label"]
    assert not any(row.get("combined_wifi") for row in app_module._variant_environments("heltec_v4_r8", source, "main"))


def test_bbn_companion_modes_use_shared_flags_and_respect_build_unflags():
    shared = "[radio_base]\nbuild_flags = -DBLE_PIN_CODE=123456 -DENABLE_WIFI_INTERFACE\n"
    board = """
[env:other_oled_companion_radio_ble]
extends = radio_base
[env:other_tft_companion_radio_ble]
extends = radio_base
build_unflags = -D ENABLE_WIFI_INTERFACE
[env:other_oled_companion_radio_wifi]
build_flags = ${radio_base.build_flags}
build_unflags = -D BLE_PIN_CODE=123456
"""
    oled, tft, wifi = app_module._variant_environments("other", board, "bbn-brew", shared)
    assert oled["combined_wifi"] and "BLE + Wi-Fi" in oled["label"]
    assert "combined_wifi" not in tft and "BLE" in tft["label"]
    assert "Wi-Fi only" in wifi["label"] and "combined_wifi" not in wifi


def test_radio_options_validate_numbers_and_choices(client):
    for flags in (
        {"LORA_FREQ": "1050"}, {"LORA_BW": "80"}, {"LORA_SF": "13"},
        {"LORA_CR": "4"}, {"LORA_FREQ_OFFSET_KHZ": "101"},
    ):
        response = client.post("/api/build", json={"env": "heltec_v3_repeater", "flags": flags})
        assert response.status_code == 400
    assert app_module._flag_validation_error(
        {"LORA_FREQ": "869.618", "LORA_BW": "62.5", "LORA_SF": "8", "LORA_CR": "5"},
        "repeater",
    ) is None


def test_radio_overrides_only_patch_a_confirmed_sx1276(tmp_path):
    (tmp_path / "platformio.ini").write_text("[env]\nbuild_flags = -D LORA_FREQ=915\n")
    board = tmp_path / "variants" / "board"
    board.mkdir(parents=True)
    ini = board / "platformio.ini"
    env = "board_repeater"
    ini.write_text(f"[env:{env}]\nbuild_flags = -D RADIO_CLASS=CustomSX1262\n")
    options = {"LORA_FREQ": "869.618", "LORA_FREQ_OFFSET_KHZ": "-5"}
    with pytest.raises(RuntimeError, match="confirmed SX1276"):
        app_module._prepare_radio_overrides(tmp_path, "board", env, options)

    ini.write_text(f"[env:{env}]\nbuild_flags = -D RADIO_CLASS=CustomSX1276\n")
    driver = tmp_path / "src/helpers/radiolib/CustomSX1276.h"
    driver.parent.mkdir(parents=True)
    driver.write_text("CustomSX1276(Module *mod) : SX1276(mod) { }\n")
    header = app_module._prepare_radio_overrides(tmp_path, "board", env, options)
    assert "#undef LORA_FREQ\n#define LORA_FREQ 869.618" in header.read_text()
    assert "#define LORA_FREQ_OFFSET_KHZ -5" in header.read_text()
    assert "int16_t setFrequency(float freq) override" in driver.read_text()
    assert app_module._variant_environments("board", ini.read_text())[0]["sx1276"]


def test_download_names_include_build_source_version_and_revision(client, done_nrf52_job):
    job = app_module.builds[done_nrf52_job]
    job.update(source="feature/radio", version="v1.19.0", revision="a1b2c3d" + "0" * 33)
    status = client.get(f"/api/status/{done_nrf52_job}").get_json()
    base = "meshcore_rak4631_repeater_feature-radio_v1.19.0_a1b2c3d"
    assert status["filename"] == base + ".hex"
    assert status["zip_filename"] == base + ".zip"
    assert status["zip_filename"] in client.get(f"/api/download_zip/{done_nrf52_job}").headers["Content-Disposition"]
    assert status["filename"] in client.get(f"/api/download/{done_nrf52_job}").headers["Content-Disposition"]


def test_release_download_uses_tag_as_version():
    assert app_module._env_filename(
        "heltec_v3_repeater", source="release:repeater-v1.19.0", revision="a1b2c3d000",
    ) == "meshcore_heltec_v3_repeater_upstream-release_repeater-v1.19.0_a1b2c3d.bin"


def test_nrf52_auxiliary_artifacts_remain_available_until_primary_download(client, done_nrf52_job, tmp_path):
    uf2 = tmp_path / "firmware.uf2"
    uf2.write_bytes(b"uf2 image")
    app_module.builds[done_nrf52_job]["uf2_path"] = str(uf2)
    status = client.get(f"/api/status/{done_nrf52_job}").get_json()
    assert status["arch"] == ARCH_NRF52
    assert status["uf2_filename"].endswith(".uf2")
    assert client.get(f"/api/download_uf2/{done_nrf52_job}").data == uf2.read_bytes()
    serial = client.get(f"/api/serial_dfu/{done_nrf52_job}")
    assert serial.data == len(b"init packet").to_bytes(4, "little") + b"init packetapplication"
    assert client.get(f"/api/firmware/{done_nrf52_job}").status_code == 200
    assert client.get(f"/api/download_uf2/{done_nrf52_job}").status_code == 404


def test_cache_cleanup_keeps_a_returned_job_downloadable(client, tmp_path, monkeypatch):
    import os
    import time

    cache = tmp_path / "cache"
    cache.mkdir()
    monkeypatch.setattr(app_module, "BUILD_CACHE_DIR", cache)
    monkeypatch.setattr(app_module, "BUILD_CACHE", {})
    monkeypatch.setattr(app_module, "FIRMWARE_CACHE_MIN_FREE", 0)
    firmware = tmp_path / "firmware.hex"
    firmware.write_bytes(b"firmware")
    uf2 = tmp_path / "firmware.uf2"
    uf2.write_bytes(b"uf2")
    key = "a" * 64
    app_module._save_cached_firmware(key, firmware, None, ARCH_NRF52, "board", uf2_path=uf2)
    job_id = "cache-expiry-test"
    snapshot = app_module._cached_firmware(key, app_module.BUILDS_DIR / job_id)
    app_module.builds[job_id] = {**snapshot, "status": "done", "error": None, "finished_at": time.time()}

    stale = time.time() - app_module.FIRMWARE_CACHE_AGE - 1
    os.utime(cache / key / "result.json", (stale, stale))
    app_module._prune_results()
    assert not (cache / key).exists()
    assert key not in app_module.BUILD_CACHE
    assert client.get(f"/api/download_uf2/{job_id}").data == b"uf2"
    assert client.get(f"/api/firmware/{job_id}").data == b"firmware"


def test_firmware_cache_budget_evicts_the_oldest_result(tmp_path, monkeypatch):
    import os

    cache = tmp_path / "cache"
    cache.mkdir()
    monkeypatch.setattr(app_module, "BUILD_CACHE_DIR", cache)
    monkeypatch.setattr(app_module, "BUILD_CACHE", {})
    monkeypatch.setattr(app_module, "FIRMWARE_CACHE_MIN_FREE", 0)
    monkeypatch.setattr(app_module, "FIRMWARE_CACHE_MAX", 4000)
    firmware = tmp_path / "firmware.bin"
    firmware.write_bytes(bytes(2500))
    older, newer = "a" * 64, "b" * 64
    app_module._save_cached_firmware(older, firmware, None, ARCH_ESP32, "board")
    app_module._save_cached_firmware(newer, firmware, None, ARCH_ESP32, "board")
    assert not (cache / older).exists()
    assert (cache / newer / "firmware.bin").is_file()
    assert app_module._cached_firmware(older) is None


def test_firmware_cache_reclaims_space_below_the_reserve(tmp_path, monkeypatch):
    from collections import namedtuple
    import os
    import time

    cache = tmp_path / "cache"
    cache.mkdir()
    monkeypatch.setattr(app_module, "BUILD_CACHE_DIR", cache)
    monkeypatch.setattr(app_module, "BUILD_CACHE", {})
    monkeypatch.setattr(app_module, "FIRMWARE_CACHE_MIN_FREE", 0)
    firmware = tmp_path / "firmware.bin"
    firmware.write_bytes(b"firmware")
    older, newer = "a" * 64, "b" * 64
    for key in (older, newer):
        app_module._save_cached_firmware(key, firmware, None, ARCH_ESP32, "board")
    old_time = time.time() - 60
    os.utime(cache / older / "result.json", (old_time, old_time))
    monkeypatch.setattr(app_module, "FIRMWARE_CACHE_MIN_FREE", 1000)
    Usage = namedtuple("Usage", "total used free")

    def disk_usage(_):
        return Usage(10000, 9500, 500) if (cache / older).exists() else Usage(10000, 8500, 1500)

    monkeypatch.setattr(app_module.shutil, "disk_usage", disk_usage)
    app_module._prune_results()
    assert not (cache / older).exists()
    assert (cache / newer).is_dir()


def test_prebuilt_catalog_serves_only_matching_release_assets(client, monkeypatch, tmp_path):
    tag = "noc-schema-02-v1.0.0"
    uf2 = "RAK_4631_repeater--nrf52.uf2"
    dfu = "RAK_4631_repeater--nrf52.zip"
    other = "heltec_v4_repeater--esp32.bin"
    merged = "Heltec_v3_repeater-v1.19.0-a292187-merged.bin"
    legacy_zip = "Xiao_nrf52_repeater-v1.19.0-a292187.zip"
    legacy_uf2 = "Xiao_nrf52_repeater-v1.19.0-a292187.uf2"
    pico = "PicoW_repeater-v1.19.0.uf2"
    seed = "Xiao_nrf52_repeater_ota-v1.19.0-seed.zip"
    ble = "T_Beam_S3_Supreme_SX1262_companion_radio_ble--esp32.bin"
    hardware_variant = "LilyGo_T3_STM32_repeater_ina219--stm32.hex"
    custom_only = [
        "T_Beam_S3_Supreme_SX1262_companion_radio_wifi--esp32.bin",
        "LilyGo_TBeam_1W_companion_radio_wifi-v1.19.0-merged.bin",
        "RAK_4631_repeater_bridge_rs232_serial1--nrf52.uf2",
        "Heltec_v3_repeater_bridge_espnow-v1.19.0-merged.bin",
        "Heltec_v3_repeater_observer--esp32.bin",
        "Example_repeater_room_hybrid--esp32.bin",
        "Xiao_nrf52_repeater_ota--nrf52.zip",
    ]
    package = tmp_path / "firmware.zip"
    make_dfu_zip(package)
    urls = []
    monkeypatch.setattr(app_module, "MESHCORE_REPO_URL", "https://github.com/example/MeshCore.git")
    monkeypatch.setattr(app_module, "PREBUILT_CACHE", {})
    monkeypatch.setattr(app_module, "_get_releases", lambda *a, **kw: {
        "bbn-brew-v0.3.3": "", tag: "", "v1.1.0": "",
    })

    def fetch(req, timeout):
        url = req.full_url
        urls.append(url)
        if url.endswith(f"/releases/tags/{tag}"):
            assets = [
                {"name": name, "state": "uploaded", "size": 100}
                for name in [uf2, dfu, other, merged, legacy_zip, legacy_uf2, pico, seed,
                             "Heltec_v3_repeater-v1.19.0-a292187.bin", "another_repeater-v1.19.0.bin",
                             "firmwares-v1.19.0.zip", "old.bin", "bad--esp32.zip",
                             ble, hardware_variant, *custom_only]
            ]
            assets.append({"name": "inactive--esp32.bin", "state": "new", "size": 100})
            return io.BytesIO(json.dumps({"tag_name": tag, "draft": False, "assets": assets}).encode())
        if url.endswith(f"/releases/download/{tag}/{dfu}") or url.endswith(f"/releases/download/{tag}/{legacy_zip}"):
            return io.BytesIO(package.read_bytes())
        if url.endswith(f"/releases/download/{tag}/{uf2}"):
            return io.BytesIO(b"UF2")
        pytest.fail(f"Unexpected outgoing request {url}")

    monkeypatch.setattr(app_module.urllib.request, "urlopen", fetch)
    families = client.get("/api/prebuilt").json["families"]
    assert [family["releases"] for family in families] == [["bbn-brew-v0.3.3"], [tag], []]
    assert [(family["id"], family["label"]) for family in families] == [
        ("bbn", "BBN Brew (NOC Schema 2 + various features)"),
        ("noc02", "NOC Schema 2 (NOC + JHubert’s filters + Dale’s Spam 9 Model)"),
        ("noc01", "NOC Schema 1 (NOC + JHubert’s filters + JHubert’s Spamguard model)"),
    ]
    targets = client.get(f"/api/prebuilt/{tag}").json["targets"]
    assert [board["assets"] for board in targets] == [
        {"bin": merged}, {"bin": other}, {"hex": hardware_variant}, {"uf2": pico},
        {"zip": dfu, "uf2": uf2}, {"bin": ble}, {"zip": legacy_zip, "uf2": legacy_uf2},
    ]
    assert targets[0]["label"].endswith("· Repeater")
    assert next(board for board in targets if board["assets"] == {"bin": ble})["label"].endswith("· Companion Radio – BLE")
    assert next(board for board in targets if board["env"] == "PicoW_repeater")["arch"] == "uf2"
    assert client.get(f"/api/prebuilt/{tag}/{uf2}").data == b"UF2"
    assert client.get(f"/api/prebuilt/{tag}/{dfu}?format=serial-dfu").data == b"\x0b\x00\x00\x00init packetapplication"
    assert client.get(f"/api/prebuilt/{tag}/{legacy_zip}?format=serial-dfu").data == b"\x0b\x00\x00\x00init packetapplication"
    assert client.get(f"/api/prebuilt/{tag}/{uf2}?format=serial-dfu").status_code == 422
    assert client.get(f"/api/prebuilt/{tag}/{seed}").status_code == 404
    for filename in custom_only:
        assert client.get(f"/api/prebuilt/{tag}/{filename}").status_code == 404
    assert client.get(f"/api/prebuilt/{tag}/Heltec_v3_repeater-v1.19.0-a292187.bin").status_code == 404
    assert client.get(f"/api/prebuilt/{tag}/unknown--esp32.bin").status_code == 404
    assert client.get("/api/prebuilt/v1.1.0").status_code == 404
    assert len([url for url in urls if url.endswith(f"/releases/tags/{tag}")]) == 1


def test_prebuilt_wifi_update_file_is_never_the_usb_image(client, monkeypatch):
    """Each ESP32 release also carries <target>--esp32-wifi-update.bin, the app-only
    file for the repeater's Wi-Fi update page. It must never be offered, or served,
    as a USB image: USB flashing writes the merged file at offset 0."""
    tag = "bbn-brew-v1.0.0"
    merged = "heltec_v4_repeater--esp32.bin"
    wifi = "heltec_v4_repeater--esp32-wifi-update.bin"
    wifi_only = "orphan_room_server--esp32-wifi-update.bin"
    # An older release keeps the legacy names: -merged is the USB image, the plain
    # .bin is app-only. Mixing a wifi-update file in must not change that.
    legacy_merged = "Heltec_v3_repeater-v1.19.0-a292187-merged.bin"
    legacy_wifi = "Heltec_v3_repeater--esp32-wifi-update.bin"
    assert _wifi_names_ignored_by_both_patterns([wifi, wifi_only, legacy_wifi])
    assert app_module.WIFI_UPDATE_ASSET.fullmatch(wifi)
    monkeypatch.setattr(app_module, "MESHCORE_REPO_URL", "https://github.com/example/MeshCore.git")
    monkeypatch.setattr(app_module, "PREBUILT_CACHE", {})
    monkeypatch.setattr(app_module, "_get_releases", lambda *a, **kw: {tag: ""})
    urls = []

    def fetch(req, timeout):
        urls.append(req.full_url)
        if req.full_url.endswith(f"/releases/tags/{tag}"):
            assets = [{"name": name, "state": "uploaded", "size": 100}
                      for name in (wifi, merged, wifi_only, legacy_merged, legacy_wifi, "SHA256SUMS.txt")]
            return io.BytesIO(json.dumps({"tag_name": tag, "draft": False, "assets": assets}).encode())
        pytest.fail(f"Unexpected outgoing request {req.full_url}")

    monkeypatch.setattr(app_module.urllib.request, "urlopen", fetch)
    targets = client.get(f"/api/prebuilt/{tag}").json["targets"]
    assert [(t["env"], t["arch"], t["assets"]) for t in targets] == [
        ("Heltec_v3_repeater", "esp32", {"bin": legacy_merged, "wifi_update": legacy_wifi}),
        ("heltec_v4_repeater", "esp32", {"bin": merged, "wifi_update": wifi}),
    ]
    # It is its own kind, never the USB file, and a file with no USB image beside it is not offered.
    assert all(t["assets"]["bin"] in (legacy_merged, merged) for t in targets)
    assert not any(t["env"].startswith("orphan") for t in targets)
    assert client.get(f"/api/prebuilt/{tag}/{wifi_only}").status_code == 404
    assert not any(wifi in url for url in urls)


def test_prebuilt_target_without_a_wifi_update_file_has_no_wifi_kind(client, monkeypatch):
    tag = "bbn-brew-v1.0.0"
    monkeypatch.setattr(app_module, "MESHCORE_REPO_URL", "https://github.com/example/MeshCore.git")
    monkeypatch.setattr(app_module, "PREBUILT_CACHE", {})
    monkeypatch.setattr(app_module, "_get_releases", lambda *a, **kw: {tag: ""})
    assets = [{"name": n, "state": "uploaded", "size": 100}
              for n in ("a_repeater--esp32.bin", "a_repeater--esp32-wifi-update.bin",
                        "b_repeater--esp32.bin", "c_repeater--nrf52.zip")]
    monkeypatch.setattr(app_module.urllib.request, "urlopen", lambda req, timeout: io.BytesIO(
        json.dumps({"tag_name": tag, "draft": False, "assets": assets}).encode()))
    targets = {t["env"]: t for t in client.get(f"/api/prebuilt/{tag}").json["targets"]}
    assert targets["a_repeater"]["assets"] == {"bin": "a_repeater--esp32.bin",
                                               "wifi_update": "a_repeater--esp32-wifi-update.bin"}
    assert targets["b_repeater"]["assets"] == {"bin": "b_repeater--esp32.bin"}
    assert "wifi_update" not in targets["c_repeater"]["assets"]
    assert targets["a_repeater"]["hardware"] == "A" and targets["a_repeater"]["role"] == "Repeater"


def test_prebuilt_targets_split_into_hardware_and_role(client, monkeypatch):
    tag = "bbn-brew-v1.0.0"
    monkeypatch.setattr(app_module, "MESHCORE_REPO_URL", "https://github.com/example/MeshCore.git")
    monkeypatch.setattr(app_module, "PREBUILT_CACHE", {})
    monkeypatch.setattr(app_module, "_get_releases", lambda *a, **kw: {tag: ""})
    names = ["heltec_t114_repeater--nrf52.zip", "heltec_t114_companion_radio_ble--nrf52.zip",
             "heltec_t114_room_server--nrf52.zip", "Station_G2_repeater--esp32.bin"]
    assets = [{"name": n, "state": "uploaded", "size": 100} for n in names]
    monkeypatch.setattr(app_module.urllib.request, "urlopen", lambda req, timeout: io.BytesIO(
        json.dumps({"tag_name": tag, "draft": False, "assets": assets}).encode()))
    targets = client.get(f"/api/prebuilt/{tag}").json["targets"]
    got = {t["env"]: (t["hardware"], t["role"], t["label"]) for t in targets}
    assert got["heltec_t114_repeater"] == ("Heltec T114", "Repeater", "Heltec T114 · Repeater")
    assert got["heltec_t114_companion_radio_ble"][:2] == ("Heltec T114", "Companion Radio \u2013 BLE")
    assert got["heltec_t114_room_server"][:2] == ("Heltec T114", "Room Server")
    assert got["Station_G2_repeater"][1] == "Repeater"


def test_prebuilt_target_with_no_known_role_suffix_falls_back_to_default(client, monkeypatch):
    tag = "bbn-brew-v1.0.0"
    monkeypatch.setattr(app_module, "MESHCORE_REPO_URL", "https://github.com/example/MeshCore.git")
    monkeypatch.setattr(app_module, "PREBUILT_CACHE", {})
    monkeypatch.setattr(app_module, "_get_releases", lambda *a, **kw: {tag: ""})
    assets = [{"name": "x_repeater_extra--esp32.bin", "state": "uploaded", "size": 100}]
    monkeypatch.setattr(app_module.urllib.request, "urlopen", lambda req, timeout: io.BytesIO(
        json.dumps({"tag_name": tag, "draft": False, "assets": assets}).encode()))
    (target,) = client.get(f"/api/prebuilt/{tag}").json["targets"]
    assert target["hardware"] == target["label"] and target["role"] == "Default"


def _wifi_names_ignored_by_both_patterns(names):
    return not any(app_module.PREBUILT_ASSET.fullmatch(n) or app_module.LEGACY_PREBUILT_ASSET.fullmatch(n)
                   for n in names)


def test_release_list_cut_off_keeps_the_last_good_one(monkeypatch):
    import http.client

    class CutOff:
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def read(self, *args): raise http.client.IncompleteRead(b"[", 10)

    url = "https://github.com/example/cut-off"
    key = ("example", "cut-off", False, False)
    monkeypatch.setitem(app_module.RELEASES_CACHE, key, (0, {"v1": "2026-01-01"}))
    monkeypatch.setattr(app_module.urllib.request, "urlopen", lambda *args, **kwargs: CutOff())
    assert app_module._get_releases(url) == {"v1": "2026-01-01"}
