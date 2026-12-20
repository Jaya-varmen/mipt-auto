import json
from io import BytesIO
from pathlib import Path
import subprocess
import sys
from urllib.error import URLError
from zipfile import ZipFile

import pytest

from mipt_auto.errors import AppError
from mipt_auto.updater import asset_name, check_latest_release, install_archive, load_repository, select_release


ROOT = Path(__file__).parents[1]


def test_upgrade_removes_only_retired_reporting_files(tmp_path):
    from PySide6.QtCore import QLockFile
    from mipt_auto.upgrade_cleanup import remove_old_reports
    profile, package = tmp_path / "profile", tmp_path / "package"
    profile.mkdir()
    package.mkdir()
    session = "session-" + "7" * 32
    old_files = ["telegram.json", "reports.sqlite3", "reports.sqlite3-wal", session + ".fault", session + ".json"]
    for name in old_files + ["accounts.csv", "session-personal.json"]:
        (profile / name).touch()
    for name in ["telegram_reports.py", "run_diagnostics.py", "diagnostics.py"]:
        (package / name).touch()
    lock = QLockFile(str(profile / (session + ".lock")))
    assert lock.tryLock(0)
    try:
        remove_old_reports(profile, package)
        assert (profile / "reports.sqlite3").exists()
    finally:
        lock.unlock()
    remove_old_reports(profile, package)
    remove_old_reports(profile, package)
    assert {p.name for p in profile.iterdir()} == {"accounts.csv", "session-personal.json"}
    assert {p.name for p in package.iterdir()} == {"diagnostics.py"}


def test_update_repository_defaults_to_public_project(tmp_path):
    assert load_repository(tmp_path) == "Jaya-varmen/mipt-auto"


def test_release_selects_matching_system_and_newer_version():
    assert asset_name("darwin", "arm64") == "mipt-auto-macos-arm64.zip"
    assert asset_name("win32", "AMD64") == "mipt-auto-windows-x64.zip"
    name = "mipt-auto-windows-x64.zip"
    payload = {"tag_name": "v0.3.1", "draft": False, "prerelease": False,
               "assets": [{"name": name,
                           "browser_download_url": "https://github.com/example/project/releases/download/v0.3.1/" + name,
                           "digest": "sha256:" + "a" * 64}]}
    assert select_release(payload, "0.3.0", name).version == "0.3.1"
    assert select_release(payload, "0.3.1", name) is None
    with pytest.raises(AppError):
        select_release(payload, "0.3.0", "mipt-auto-macos-arm64.zip")


def test_release_check_retries_temporary_network_error(monkeypatch, tmp_path):
    import mipt_auto.updater as updater

    name = "mipt-auto-macos-arm64.zip"
    payload = {"tag_name": "v0.5.3", "draft": False, "prerelease": False,
               "assets": [{"name": name,
                           "browser_download_url": "https://github.com/example/project/releases/download/v0.5.3/" + name,
                           "digest": "sha256:" + "a" * 64}]}
    calls = []

    def fake_urlopen(_request, timeout, context):
        calls.append(timeout)
        assert context.verify_mode != 0
        if len(calls) == 1:
            raise URLError("temporary DNS failure")
        return BytesIO(json.dumps(payload).encode())

    monkeypatch.setattr(updater, "urlopen", fake_urlopen)
    monkeypatch.setattr(updater, "asset_name", lambda: name)
    monkeypatch.setattr(updater.time, "sleep", lambda _seconds: None)
    assert check_latest_release(tmp_path).version == "0.5.3"
    assert calls == [15, 15]


def test_release_archive_preserves_local_data_and_rejects_secrets(tmp_path):
    output = tmp_path / "dist"
    subprocess.run([sys.executable, str(ROOT / "scripts" / "build_release.py"), "--output", str(output),
                    "--tag", "v0.5.2"], check=True, capture_output=True)
    archive = output / "mipt-auto-macos-arm64.zip"
    with ZipFile(archive) as bundle:
        assert "config/edu-8-9.json" in bundle.namelist()
        assert "src/mipt_auto/resources/solutions-10-11.json" in bundle.namelist()
        assert "src/mipt_auto/resources/solutions-8-9.json" in bundle.namelist()
        assert "src/mipt_auto/resources/attestation-solutions-8-9.json" in bundle.namelist()
        assert "accounts.csv" not in bundle.namelist()
        assert "solutions.local.json" not in bundle.namelist()
    project = tmp_path / "installed"
    project.mkdir()
    (project / "accounts.csv").write_text("email,password\nuser@example.test,secret\n", encoding="utf-8")
    (project / "solutions.local.json").write_text("[]", encoding="utf-8")
    (project / "config.local.json").write_text(json.dumps({"course_key": "private"}), encoding="utf-8")
    (project / "data").mkdir()
    (project / "data" / "progress.sqlite3").write_bytes(b"history")
    install_archive(project, archive, expected_version="0.5.2", run_pip=False)
    assert (project / "accounts.csv").read_text(encoding="utf-8").endswith("secret\n")
    assert (project / "solutions.local.json").read_text(encoding="utf-8") == "[]"
    assert json.loads((project / "config.local.json").read_text(encoding="utf-8"))["course_key"] == "private"
    assert (project / "data" / "progress.sqlite3").read_bytes() == b"history"
    assert (project / "src" / "mipt_auto" / "resources" / "solutions-10-11.json").is_file()
    with pytest.raises(AppError):
        install_archive(project, archive, expected_version="0.5.3", run_pip=False)
    bad = tmp_path / "bad.zip"
    with ZipFile(bad, "w") as bundle:
        bundle.writestr("accounts.csv", "email,password\n")
    with pytest.raises(AppError):
        install_archive(project, bad, run_pip=False)


def test_release_builds_when_repository_has_no_readme(tmp_path, monkeypatch):
    from scripts import build_release

    for name in build_release.TOP_LEVEL:
        (tmp_path / name).write_text("release file", encoding="utf-8")
    for name in build_release.CONFIG:
        path = tmp_path / "config" / name
        path.parent.mkdir(exist_ok=True)
        path.write_text("{}", encoding="utf-8")
    for name in build_release.BUNDLED_SOLUTIONS + build_release.BUNDLED_ATTESTATION:
        path = tmp_path / "src" / "mipt_auto" / "resources" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("[]", encoding="utf-8")
    version_file = tmp_path / "src" / "mipt_auto" / "__init__.py"
    version_file.parent.mkdir(parents=True, exist_ok=True)
    version_file.write_text('__version__ = "0.3.4"\n', encoding="utf-8")
    monkeypatch.setattr(build_release, "ROOT", tmp_path)
    monkeypatch.setattr(build_release, "VERSION_FILE", version_file)

    archives = build_release.build(tmp_path / "dist", "v0.3.4")
    with ZipFile(archives[0]) as bundle:
        assert "README.md" not in bundle.namelist()
        assert "src/mipt_auto/__init__.py" in bundle.namelist()


def test_windows_module_two_upgrade_preserves_local_profiles_and_banks(tmp_path):
    from mipt_auto.config import load_config
    from mipt_auto.module_conditions import ModuleConditionBank
    from mipt_auto.windows_setup import create_windows_config, create_windows_8_9_config

    output = tmp_path / "dist"
    subprocess.run([sys.executable, str(ROOT / "scripts/build_release.py"),
                    "--output", str(output)], check=True, capture_output=True)
    project = tmp_path / "installed"
    data = project / "data"
    data.mkdir(parents=True)
    previous = {}
    for key, filename in [("8-9", "config.windows.8-9.json"), ("10-11", "config.windows.json")]:
        profile = project / filename
        profile.write_text(json.dumps({"course_key": f"python-{key}", "browser_channel": "",
                                      "module_title": "Модуль 1. Старое название",
                                      "collection": {"scope_css": "#first"}}), encoding="utf-8")
        old_bank = data / f"module-conditions-{key}.json"
        old_bank.write_text("old bank", encoding="utf-8")
        previous[profile] = profile.read_bytes()
        previous[old_bank] = old_bank.read_bytes()
    install_archive(project, output / "mipt-auto-windows-x64.zip", expected_version="0.5.2", run_pip=False)
    for profile in (create_windows_config(project), create_windows_8_9_config(project)):
        config = load_config(profile)
        assert config.module_title == "Модуль 2"
        assert not config.browser_channel and "scope_css" not in config.collection
        assert not ModuleConditionBank.for_course(data, config.course_key).records
    assert all(path.read_bytes() == contents for path, contents in previous.items())
