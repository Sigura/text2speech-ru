"""`text2audio doctor`: environment, resources and offline-readiness check (§6.10)."""

from __future__ import annotations

import os
import shutil
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from text2audio.core import resources as res
from text2audio.core.config import Config, load_config
from text2audio.core.contracts import Tier
from text2audio.core.envs import plugin_env
from text2audio.core.languages import profile
from text2audio.core.offline import is_offline
from text2audio.core.plugins import Discovery, discover
from text2audio.models.lock import LockError, load_lock
from text2audio.models.store import ModelStore

Status = Literal["ok", "warn", "fail"]


@dataclass
class Check:
    name: str
    status: Status
    detail: str
    # The command that resolves it (`text2audio fix` runs it); None when it needs a person.
    fix: list[str] | None = None
    hint: str | None = None  # what to do by hand when there is no command


@dataclass
class DoctorReport:
    checks: list[Check] = field(default_factory=list)
    resources: res.Resources | None = None
    plan: res.ResourcePlan | None = None

    @property
    def ok(self) -> bool:
        return all(c.status != "fail" for c in self.checks)

    def add(
        self,
        name: str,
        status: Status,
        detail: str,
        fix: list[str] | None = None,
        hint: str | None = None,
    ) -> None:
        self.checks.append(Check(name, status, detail, fix, hint))


def _self(*args: str) -> list[str]:
    """This installation's CLI (the running interpreter), not whatever is first on PATH."""
    return [sys.executable, "-m", "text2audio", *args]


TOOLS = {
    "ffmpeg": "decodes and encodes all audio (MP3 parts, M4B, previews)",
    "espeak-ng": "reads Latin-script words in Russian text (FR-24); English G2P fallback (Kokoro)",
}


def _tool(
    report: DoctorReport,
    name: str,
    path: str | None,
    required: bool,
    which: Callable[[str], str | None],
) -> None:
    apt = ["sudo", "apt-get", "install", "-y", name] if which("apt-get") else None
    manual = (
        f"install {name} with the system package manager, "
        "or use the conda environment (conda env create -f environment.yaml)"
    )
    if path is None:
        need = "required" if required else "optional, but some books fail without it"
        report.add(
            name,
            "fail" if required else "warn",
            f"not found on PATH ({need}): {TOOLS[name]}",
            apt,
            None if apt else manual,
        )
    elif "conda" in path and not path.startswith(sys.prefix):
        # Borrowed from another conda env (it may vanish); our own env's copy is fine.
        report.add(
            name,
            "warn",
            f"{path} (from another conda env; prefer a system install)",
            apt,
            None if apt else manual,
        )
    else:
        report.add(name, "ok", path)


def _cli(report: DoctorReport, path: str | None) -> None:
    """The `text2audio` on PATH should be this installation: another one (an old venv,
    `uv tool`, pipx) has its own plugins, e.g. no language packs."""
    here = Path(sys.executable).parent
    if path is None:
        report.add(
            "cli",
            "warn",
            "text2audio is not on PATH",
            hint=f"run it as `uv run text2audio` in the checkout, or add {here} to PATH",
        )
    elif Path(path).resolve().parent != here.resolve() and Path(path).parent != here:
        report.add(
            "cli",
            "warn",
            f"text2audio on PATH is {path}, another installation than this one ({here}); "
            "its plugins (language packs, backends) may differ",
            hint=f"use `uv run text2audio` in the checkout, or put {here} first on PATH",
        )
    else:
        report.add("cli", "ok", path)


def _resources(report: DoctorReport, r: res.Resources, p: res.ResourcePlan) -> None:
    report.add(
        "cpu",
        "ok",
        f"{r.usable_cpus} usable CPU(s); RAM {r.ram_available_mb // 1024} of "
        f"{r.ram_total_mb // 1024} GiB available",
    )
    if r.gpus:
        report.add("gpu", "ok", "; ".join(g.label for g in r.gpus))
    else:
        report.add("gpu", "ok", "none (CPU-only, fast tier)")
    for note in r.notes:
        report.add("limits", "ok", note)
    slots = ", ".join(sorted({s.device for s in p.slots})) or "none"
    report.add("tier", "ok" if p.slots else "warn", f"{p.tier}; worker devices: {slots}")


def run_doctor(
    store: ModelStore | None = None,
    lock_path: Path | None = None,
    *,
    which: Callable[[str], str | None] | None = None,
    resources: res.Resources | None = None,
    plugins: Discovery | None = None,
    env: Mapping[str, str] | None = None,
    config: Config | None = None,
    langs: list[str] | None = None,
    tier: Tier | None = None,
) -> DoctorReport:
    """`langs` and `tier` limit the model check to what was installed for them
    (`install.sh --lang ru --tier fast`); by default every pinned asset is checked."""
    env = os.environ if env is None else env
    which = which or shutil.which
    store = store or ModelStore()
    report = DoctorReport()

    v = sys.version_info
    report.add("python", "ok" if v >= (3, 11) else "fail", f"{v.major}.{v.minor}.{v.micro}")
    report.add(
        "offline",
        "ok" if is_offline(dict(env)) else "warn",
        "HF offline flags set"
        if is_offline(dict(env))
        else "offline flags not set "
        "(the CLI sets them; set them yourself when using the Python API)",
    )
    _tool(report, "ffmpeg", which("ffmpeg"), required=True, which=which)
    _tool(report, "espeak-ng", which("espeak-ng"), required=False, which=which)
    _cli(report, which("text2audio"))

    report.resources = resources or res.probe()
    report.plan = res.plan(report.resources)
    _resources(report, report.resources, report.plan)

    if store.root.exists() and not os.access(store.root, os.W_OK):
        report.add("model store", "fail", f"{store.root} is not writable")
    else:
        report.add("model store", "ok", str(store.root))

    try:
        assets = load_lock(lock_path)
    except LockError as exc:
        report.add("models.lock", "fail", str(exc))
        assets = []
    else:
        scope: list[str | None] = list(langs) if langs else [None]
        assets = [
            a
            for a in assets
            if any(a.wanted(x, tier, (a.feature,) if a.feature else ()) for x in scope)
        ]
        optional = [a for a in assets if a.feature]
        assets = [a for a in assets if not a.feature]
        problems = store.verify(assets)
        for problem in problems:
            pull = ["models", "pull"]
            if problem.asset.langs:
                pull += ["--lang", ",".join(problem.asset.langs)]
            report.add("asset", "fail", str(problem), _self(*pull))
        for feature in sorted({str(a.feature) for a in optional}):
            missing = store.verify([a for a in optional if a.feature == feature])
            report.add(
                f"feature {feature}",
                "warn" if missing else "ok",
                f"not installed (text2audio models pull --feature {feature})"
                if missing
                else "installed",
            )
        _language_packs(report, langs or sorted({x for a in assets for x in a.langs}), which)
        n_files = sum(len(a.files) for a in assets)
        report.add(
            "models.lock",
            "fail" if problems else "ok",
            f"{len(assets)} asset(s), {n_files} file(s), {len(problems)} problem(s)",
        )

    plugins = plugins or discover()
    for error in plugins.errors:
        report.add("plugin", "warn", error)
    for name, backend in sorted(plugins.plugins.get("backends", {}).items()):
        caps = backend.capabilities
        licenses = sorted({a.license for a in backend.assets()}) or ["no assets"]
        report.add(
            f"backend {name}",
            "ok",
            f"languages {','.join(caps.languages)}; licenses: {', '.join(licenses)}",
        )
    for group in ("backends", "g2p", "asr", "polishers", "translators", "taggers"):
        for name, plugin in sorted(plugins.plugins.get(group, {}).items()):
            penv = plugin_env(plugin)
            if penv is None:
                continue
            if penv.installed:
                report.add(f"env {penv.name}", "ok", str(penv.path))
            else:
                report.add(
                    f"env {penv.name}",
                    "warn",
                    f"not installed (for {name}); fix: {penv.fix}",
                    _self("envs", "sync", penv.name),
                )
    _covers(report, plugins, config or load_config())
    return report


def _language_packs(
    report: DoctorReport, langs: list[str], which: Callable[[str], str | None]
) -> None:
    """Every language the models are installed for needs its pack (text rules, routes)."""
    plugins = Path(__file__).resolve().parents[3] / "plugins"
    uv = which("uv") or str(Path.home() / ".local" / "bin" / "uv")
    for lang in langs:
        if profile(lang) is not None:
            report.add(f"language {lang}", "ok", "pack installed")
            continue
        pack = plugins / f"lang-{lang}"
        fix = (
            [uv, "pip", "install", "--python", sys.executable, "-e", str(pack)]
            if pack.is_dir()
            else None
        )
        report.add(
            f"language {lang}",
            "fail",
            f"no language pack: books in {lang!r} cannot be converted or voiced",
            fix,
            None
            if fix
            else f"install text2audio-lang-{lang} into {sys.prefix} (or rerun ./install.sh)",
        )


def _covers(report: DoctorReport, plugins: Discovery, config: Config) -> None:
    """Which cover a book without one gets (§6.8.2); typographic always works."""
    name = config.cover.generator
    if config.cover.mode not in ("auto", "generate"):
        report.add("covers", "ok", f"mode {config.cover.mode}")
        return
    generator = plugins.get("covers", name)
    reason = (
        f"cover generator {name!r} is not installed"
        if generator is None
        else generator.unavailable(config.cover)
    )
    if reason:
        report.add("covers", "warn", f"typographic only: {reason}")
    else:
        report.add("covers", "ok", f"generated by {name}, typographic as fallback")
