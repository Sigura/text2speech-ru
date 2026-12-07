"""M0 exit criterion: `doctor` passes; CLI commands and exit codes (§6.11)."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import pytest
from conftest import gpu, resources, write_lock
from typer.testing import CliRunner

from text2audio.cli import ExitCode, app
from text2audio.core.contracts import ModelAsset
from text2audio.core.doctor import run_doctor
from text2audio.models.store import ModelStore

runner = CliRunner()
ON_PATH = {"ffmpeg": "/usr/bin/ffmpeg", "espeak-ng": "/usr/bin/espeak-ng"}
OFFLINE_ENV = {"HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1", "HF_DATASETS_OFFLINE": "1"}


def _doctor(store: ModelStore, lock: Path, which: dict[str, str]):  # type: ignore[no-untyped-def]
    return run_doctor(
        store,
        lock,
        which=which.get,
        resources=resources(gpus=(gpu(0, 24000),)),
        env=OFFLINE_ENV,
    )


def test_doctor_passes_with_verified_assets(
    tmp_path: Path, store: ModelStore, make_asset: Callable[..., ModelAsset]
) -> None:
    report = _doctor(store, write_lock(tmp_path / "models.lock", [make_asset()]), ON_PATH)
    assert report.ok, [c for c in report.checks if c.status == "fail"]
    names = {c.name for c in report.checks}
    assert {"python", "offline", "ffmpeg", "gpu", "tier", "models.lock", "backend sine"} <= names
    assert report.plan is not None and report.plan.tier == "expressive"


def test_doctor_fails_on_missing_asset_and_names_the_fix(
    tmp_path: Path, store: ModelStore, make_asset: Callable[..., ModelAsset]
) -> None:
    lock = write_lock(tmp_path / "models.lock", [make_asset(install=False)])
    report = _doctor(store, lock, ON_PATH)
    assert not report.ok
    assert any("text2audio models pull --lang ru" in c.detail for c in report.checks)


def test_doctor_warns_on_conda_ffmpeg_and_fails_without_it(
    tmp_path: Path, store: ModelStore
) -> None:
    lock = tmp_path / "none.lock"
    conda = _doctor(store, lock, {"ffmpeg": "/home/u/miniconda3/envs/t110/bin/ffmpeg"})
    assert {c.name: c.status for c in conda.checks}["ffmpeg"] == "warn"
    assert {c.name: c.status for c in conda.checks}["espeak-ng"] == "warn"
    assert not _doctor(store, lock, {}).ok


def test_cli_doctor_exit_code_3_on_missing_asset(
    tmp_path: Path, make_asset: Callable[..., ModelAsset], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("T2A_MODEL_HOME", str(tmp_path / "store"))
    lock = write_lock(tmp_path / "models.lock", [make_asset(install=False)])
    result = runner.invoke(app, ["doctor", "--lock", str(lock)])
    assert result.exit_code == ExitCode.MISSING_ASSET
    assert "NOT ready" in result.output


def test_cli_sets_offline_flags(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for var in OFFLINE_ENV:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("T2A_MODEL_HOME", str(tmp_path))
    assert runner.invoke(app, ["version"]).exit_code == 0
    import os

    assert all(os.environ[v] == "1" for v in OFFLINE_ENV)
    assert os.environ["HF_HOME"] == str(tmp_path / "hf")


def test_cli_plugins_and_models(
    tmp_path: Path, make_asset: Callable[..., ModelAsset], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("T2A_MODEL_HOME", str(tmp_path / "store"))
    backends = next(
        x for x in runner.invoke(app, ["plugins"]).output.splitlines() if x.startswith("backends:")
    )
    assert {"sine", "silero"} <= set(backends.removeprefix("backends: ").split(", "))
    lock = str(write_lock(tmp_path / "models.lock", [make_asset(install=False)]))
    listed = runner.invoke(app, ["models", "list", "--lang", "ru", "--lock", lock])
    assert "org/model@aaaaaaaaaaaa" in listed.output
    assert runner.invoke(app, ["models", "list", "--lang", "en", "--lock", lock]).output == ""
    verify = runner.invoke(app, ["models", "verify", "--lock", lock])
    assert verify.exit_code == ExitCode.MISSING_ASSET


def test_doctor_checks_only_the_languages_it_is_given(
    tmp_path: Path, store: ModelStore, make_asset: Callable[..., ModelAsset]
) -> None:
    ru = make_asset()
    en = make_asset(install=False, langs=("en",)).model_copy(update={"repo": "org/english"})
    lock = write_lock(tmp_path / "models.lock", [ru, en])
    every = _doctor(store, lock, ON_PATH)
    assert not every.ok
    report = run_doctor(
        store,
        lock,
        which=ON_PATH.get,
        resources=resources(gpus=(gpu(0, 24000),)),
        env=OFFLINE_ENV,
        langs=["ru"],
    )
    assert report.ok, [c for c in report.checks if c.status == "fail"]


def test_cli_resources_json() -> None:
    result = runner.invoke(app, ["resources", "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data["plan"]["tier"] in ("fast", "expressive")
    assert data["plan"]["slots"]


def test_synthesize_rejects_a_folder_that_is_not_a_book(tmp_path: Path) -> None:
    result = runner.invoke(app, ["synthesize", str(tmp_path)])
    assert result.exit_code == ExitCode.INPUT
    assert "not a book folder" in result.output


def test_doctor_names_runnable_fixes(
    tmp_path: Path,
    store: ModelStore,
    make_asset: Callable[..., ModelAsset],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from text2audio.core import doctor

    monkeypatch.setattr(doctor, "profile", lambda code: None if code == "xx" else object())
    asset = make_asset(install=False, langs=("xx",))
    lock = write_lock(tmp_path / "models.lock", [asset])
    report = _doctor(store, lock, {"ffmpeg": "/usr/bin/ffmpeg", "apt-get": "/usr/bin/apt-get"})
    checks = {c.name: c for c in report.checks}
    assert checks["espeak-ng"].fix == ["sudo", "apt-get", "install", "-y", "espeak-ng"]
    assert checks["asset"].fix is not None and checks["asset"].fix[-4:] == [
        "models",
        "pull",
        "--lang",
        "xx",
    ]
    assert checks["language xx"].status == "fail"
    assert checks["language xx"].fix is None  # no plugins/lang-xx checkout to install from
    bare = {c.name: c for c in _doctor(store, lock, {}).checks}
    assert bare["espeak-ng"].fix is None and "package manager" in str(bare["espeak-ng"].hint)
    assert "Latin-script words in Russian" in bare["espeak-ng"].detail
    assert bare["cli"].status == "warn" and "uv run text2audio" in str(bare["cli"].hint)


def test_doctor_warns_when_path_runs_another_installation(
    tmp_path: Path, store: ModelStore
) -> None:
    import sys

    lock = tmp_path / "none.lock"
    mine = str(Path(sys.executable).with_name("text2audio"))
    ours = {c.name: c for c in _doctor(store, lock, {**ON_PATH, "text2audio": mine}).checks}
    assert ours["cli"].status == "ok"
    other = {
        c.name: c for c in _doctor(store, lock, {"text2audio": "/opt/old/bin/text2audio"}).checks
    }
    assert other["cli"].status == "warn" and "/opt/old/bin/text2audio" in other["cli"].detail


def test_cli_doctor_prints_the_fix_under_each_problem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    from text2audio import api
    from text2audio.core.doctor import DoctorReport

    report = DoctorReport()
    report.add("asset", "fail", "missing", [sys.executable, "-m", "text2audio", "models", "pull"])
    report.add("cli", "warn", "not on PATH", hint="use uv run text2audio")
    monkeypatch.setattr(api, "doctor", lambda **kw: report)
    out = runner.invoke(app, ["doctor"]).output.splitlines()
    assert out[1] == "       fix: text2audio models pull"
    assert out[3] == "       how: use uv run text2audio"
    assert "`text2audio fix`" in out[-1]


def test_doctor_installs_a_missing_pack_from_the_checkout(
    tmp_path: Path, store: ModelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    from text2audio.core import doctor

    monkeypatch.setattr(doctor, "profile", lambda code: None)
    report = doctor.DoctorReport()
    doctor._language_packs(report, ["en"], {"uv": "/usr/bin/uv"}.get)
    [check] = report.checks
    assert check.status == "fail" and check.fix is not None
    assert check.fix[:3] == ["/usr/bin/uv", "pip", "install"]
    assert check.fix[-1].endswith("plugins/lang-en")


def test_cli_fix_runs_the_commands_then_doctor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    from text2audio import api
    from text2audio.core.doctor import DoctorReport

    report = DoctorReport()
    report.add("espeak-ng", "warn", "not found", ["sudo", "apt-get", "install", "-y", "espeak-ng"])
    report.add("feature translate", "warn", "not installed")
    report.add("gpu", "fail", "broken driver")
    monkeypatch.setattr(api, "doctor", lambda **kw: report)
    ran: list[list[str]] = []

    def run(cmd: list[str], check: bool) -> subprocess.CompletedProcess[bytes]:
        ran.append(cmd)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(subprocess, "run", run)
    result = runner.invoke(app, ["fix", "--yes"])
    assert result.exit_code == 0, result.output
    assert ran[0] == ["sudo", "apt-get", "install", "-y", "espeak-ng"]
    assert ran[1][1:] == ["-m", "text2audio", "doctor"]
    assert len(ran) == 2
    assert "[manual] gpu: broken driver" in result.output
