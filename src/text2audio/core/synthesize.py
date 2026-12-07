"""`synthesize`: book folder → audiobook (SPEC §5.1, §6.8, FR-08, FR-10, FR-17).

    <book>.md → segments → lexicon → normalization → foreign spans → stress → route + hash
              → render missing segments in workers (journaled) → QA gate (ASR, retries)
              → split plan → part WAVs → loudness + MP3 + tags → playlist → report.json

Language-specific work is done by the components the language profile names; the core
never imports a model or a language (§6.6.1). Every segment's audio is cached by a
content hash, so editing a paragraph re-renders only its segments, and an interrupted
run resumes where it stopped.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import shutil
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from text2audio import __version__
from text2audio.audio import split as splitting
from text2audio.audio.encode import (
    Chapter,
    encode_m4b,
    encode_mp3,
    find_ffmpeg,
    normalize,
    write_m3u,
)
from text2audio.audio.srt import Cue, split_cue, write_srt
from text2audio.audio.wav import ASSEMBLY_RATE, LEAD_IN_MS, PartWriter, atempo, speech
from text2audio.core import report_md
from text2audio.core import resources as res
from text2audio.core.config import Config, parse_qa_mode
from text2audio.core.contracts import (
    BackendDescriptor,
    LanguageProfile,
    Normalizer,
    Segment,
    Span,
    Tier,
    TierRoute,
    Transliterator,
)
from text2audio.core.deepseek import STRESS_LANGS, DeepSeek, DeepSeekError
from text2audio.core.errors import SynthesisError
from text2audio.core.journal import Journal
from text2audio.core.languages import profile as language_profile
from text2audio.core.plugins import discover
from text2audio.core.pool import Pool, cpu_slots, parallel, worker_count
from text2audio.core.workspace import BookFolder, sanitize_name, write_json
from text2audio.models.lock import assets_for, load_lock
from text2audio.models.store import ModelStore
from text2audio.qa import gate
from text2audio.text.lexicon import Lexicon, user_lexicon
from text2audio.text.segment import segment_markdown, write_manifest
from text2audio.text.spans import foreign_spans, replace_spans
from text2audio.text.stress import acute_to_plus, merge_marks, strip_marks
from text2audio.workers.backend import Worker, WorkerBackend

__all__ = ["SynthesisError", "synthesize"]

M4B_PIECE_MS = 60_000  # shortest M4B piece loudness-normalized on its own (§6.8)
HASH_VERSION = 1  # bump when the meaning of a segment hash changes
STRESS_BATCH = 32
SEGMENTS_PER_WORKER = 25  # without max_workers: no worker for fewer pending segments
BATCHES_PER_STRESS_WORKER = 8
SHORT_LETTERS = 15  # pieces with fewer letters take the tier's short route
_FOREIGN = ("transliterated", "unresolved")  # span resolutions that go to the foreign backend
_CORE_ROLES = ("narrator", "dialogue")  # voice roles the segmenter assigns itself

# (stage, done, total): `done == 0` when a stage starts, `done == total` when it ends.
# The callable may also have a `detail(stage, **fields)` method for facts a UI can show
# (route, cached counts, workers, audio rendered, failures); see `_detail` call sites.
Progress = Callable[[str, int, int], None]


def _detail(progress: Progress | None, stage: str, **fields: Any) -> None:
    hook = getattr(progress, "detail", None)
    if hook is not None:
        hook(stage, **fields)


class Timings(dict[str, float]):
    """Wall seconds per stage, for report.json (`timings_s`)."""

    @contextmanager
    def stage(self, name: str) -> Iterator[None]:
        started = time.monotonic()
        try:
            yield
        finally:
            self[name] = round(self.get(name, 0.0) + time.monotonic() - started, 2)


@dataclass
class Plan:
    """What `synthesize` will use for a book; also printed by `--dry-run` (later)."""

    lang: str
    profile: LanguageProfile
    tier: Tier
    route: TierRoute
    backend: BackendDescriptor
    normalizer: Normalizer | None
    g2p: Any | None
    notes: list[str] = field(default_factory=list)
    polisher: BackendDescriptor | None = None  # re-voices the backend's audio (§6.6.6)
    foreign: BackendDescriptor | None = None  # reads segments with foreign words (FR-24)
    short: BackendDescriptor | None = None  # reads headings and very short pieces


@dataclass
class SynthesisReport:
    folder: Path
    files: list[Path]  # the MP3 parts
    report: dict[str, Any]
    m4b: Path | None = None

    @property
    def failed(self) -> int:
        return int(self.report["segments"]["failed"])

    @property
    def flagged(self) -> int:
        return int(self.report.get("qa", {}).get("flagged", 0)) + self.failed


# --------------------------------------------------------------------------- planning


def _book_language(folder: BookFolder, config: Config) -> str:
    meta = folder.metadata() or {}
    lang = config.synthesis.language or meta.get("language")
    if not isinstance(lang, str) or not lang or lang == "und":
        raise SynthesisError(
            f"{folder.path}: unknown book language; set it with --lang or [synthesis] language"
        )
    return lang.split("-")[0].lower()


def make_plan(folder: BookFolder, config: Config, tier: Tier | None = None) -> Plan:
    lang = _book_language(folder, config)
    prof = language_profile(lang)
    if prof is None:
        raise SynthesisError(f"no language pack for {lang!r}; install text2audio-lang-{lang}")
    if not prof.tiers:
        raise SynthesisError(f"the {lang!r} pack defines no synthesis route")
    found = discover(("backends", "normalizers", "g2p", "polishers"))
    overrides = config.lang.get(lang, {})
    notes: list[str] = []
    wanted = tier or config.synthesis.tier
    wanted = wanted or prof.default_tier
    order: list[Tier] = [wanted] if wanted else ["expressive", "fast"]
    chosen: tuple[Tier, TierRoute, Any, Any, Any, Any] | None = None
    for t in order:
        route = prof.tiers.get(t)
        if route is None:
            notes.append(f"tier {t}: not defined by the {lang!r} pack")
            continue
        # [lang.ru] backend.fast = "…", polish.expressive = "…", foreign.expressive = "…"
        names = {
            key: _override(overrides.get(key), t, getattr(route, key))
            for key in ("backend", "polish", "foreign", "short")
        }
        backend = found.get("backends", names["backend"] or "")
        polisher = found.get("polishers", names["polish"]) if names["polish"] else None
        foreign = found.get("backends", names["foreign"]) if names["foreign"] else None
        short = found.get("backends", names["short"]) if names["short"] else None
        missing = [
            f"{key} {names[key]!r}"
            for key, d in (
                ("backend", backend),
                ("polish", polisher),
                ("foreign", foreign),
                ("short", short),
            )
            if (names[key] or key == "backend") and d is None
        ]
        if missing:
            notes.append(f"tier {t}: {', '.join(missing)} not installed")
            continue
        if short is not None and foreign is not None and short.name == foreign.name:
            # Routes are told apart by backend name.
            raise SynthesisError(f"tier {t}: short and foreign routes both name {short.name!r}")
        if t == "expressive" and not wanted:
            # The GPU stage decides: the polisher / foreign backend, else the backend.
            gpu = next(
                (d for d in (polisher, foreign) if d and "cuda" in d.capabilities.devices),
                backend,
            )
            if res.plan(res.probe(), gpu.capabilities).tier != "expressive":
                notes.append("tier expressive: no GPU with enough free VRAM")
                continue
        chosen = (t, route.model_copy(update=names), backend, polisher, foreign, short)
        break
    if chosen is None:
        raise SynthesisError("no usable synthesis route: " + "; ".join(notes))
    t, route, backend, polisher, foreign, short = chosen
    normalizer = found.get("normalizers", prof.normalizer) if prof.normalizer else None
    if prof.normalizer and normalizer is None:
        raise SynthesisError(f"normalizer {prof.normalizer!r} of the {lang!r} pack is missing")
    g2p_name = str(overrides.get("g2p", prof.g2p or ""))
    g2p = None
    if g2p_name and g2p_name != "backend":
        g2p = found.get("g2p", g2p_name)
        if g2p is None:
            raise SynthesisError(f"stress component {g2p_name!r} is not installed")
    return Plan(lang, prof, t, route, backend, normalizer, g2p, notes, polisher, foreign, short)


def _override(value: Any, tier: Tier, default: str | None) -> str | None:
    if isinstance(value, dict) and tier in value:
        return str(value[tier]) or None
    return default


def _model_id(owner: str, lock: list[Any]) -> str:
    """Identity of a plugin's pinned weights: changes when models.lock changes them."""
    digests = sorted(d for a in assets_for(owner, lock) for d in a.sha256.values())
    return hashlib.sha256("".join(digests).encode()).hexdigest()[:16]


def segment_hash(seg: Segment, voice_id: str, model: str) -> str:
    data = {
        "v": HASH_VERSION,
        "text": seg.tts_text,
        "voice": voice_id,
        "route": seg.route,
        "backend": seg.backend,
        "model": model,
        "seed": seg.seed,
    }
    # Only when set, so the hashes of segments rendered before E1/E3 stay valid.
    if seg.voice != "narrator":
        data["role_voice"] = seg.voice
    if seg.emotion:
        data |= {"emotion": seg.emotion, "intensity": seg.intensity}
    return hashlib.sha256(json.dumps(data, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def polish_hash(source_hash: str, polisher: str, voice: str, model: str, seed: int) -> str:
    """Hash of a polished segment: its source audio plus what re-voiced it."""
    data = {"v": HASH_VERSION, "source": source_hash, "polish": polisher}
    data |= {"voice": voice, "model": model, "seed": str(seed)}
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def _voice_key(voice_id: str) -> str:
    """A reference clip counts by its content, so the hash does not depend on its path."""
    path = Path(voice_id)
    if voice_id and path.is_file():
        return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
    return voice_id


def _voice(prof: LanguageProfile, seg: Segment, backend: str) -> str:
    voices = prof.voices
    return voices.get(seg.voice, voices.get("narrator", {})).get(backend, "")


# --------------------------------------------------------------------------- text


def prepare(
    folder: BookFolder,
    plan: Plan,
    config: Config,
    store: ModelStore,
    progress: Progress | None = None,
    timings: Timings | None = None,
    select: Callable[[list[Segment]], list[Segment]] | None = None,
    deepseek: DeepSeek | None = None,
) -> tuple[list[Segment], list[dict[str, str]], dict[str, Segment], list[dict[str, str]]]:
    """Segments with normalized, stressed text, route and hash; uncertain spans; the
    backend-rendered source of every segment on a polish route, by the segment's hash;
    and warnings about `t2a` directives (§6.7 E3).

    A `voice=` directive names a voice role of the profile or a voice id of the backend;
    for the latter, `plan.profile` gains a role of that name, and its segments skip the
    polisher, which has no reference clip for it and would turn it back into the
    narrator. An emotion on a backend without emotion control is dropped with a warning.

    Routes (§6.6.6): `<backend>`; `<backend>><polisher>` (the source is the segment as the
    backend alone would render it, same hash, so fast-tier audio is reused); `<foreign>`
    for segments with words the pack could only transliterate (FR-24) — that backend
    reads them in their own script, while `text_norm` keeps the transliteration for QA.
    """
    timings = Timings() if timings is None else timings
    notes: list[dict[str, str]] = []
    with timings.stage("segment"):
        segments = segment_markdown(
            folder.markdown.read_text(encoding="utf-8"),
            plan.lang,
            plan.profile,
            seed=config.synthesis.seed,
            warnings=notes,
            expression=config.synthesis.expression,
        )
        if select is not None:
            segments = select(segments)
    roles = set(plan.profile.voices) | set(_CORE_ROLES)
    plan.profile = _directive_voices(plan, segments, notes)
    prof = plan.profile
    lexicon = Lexicon.layered(
        Path(prof.lexicon) if prof.lexicon else None,
        user_lexicon(plan.lang),
        folder.work / "lexicon.tsv",
    )
    uncertain: list[dict[str, str]] = []
    marked: dict[str, str] = {}
    foreign_ids: set[str] = set()
    translit = plan.normalizer if isinstance(plan.normalizer, Transliterator) else None
    with timings.stage("normalize"):
        for i, seg in enumerate(segments, 1):
            found = foreign_spans(seg.text, prof.script)
            text = lexicon.apply(seg.text)
            left = Counter(r.text for r in foreign_spans(text, prof.script))
            spans: list[Span] = []
            for r in found:
                if left[r.text]:
                    left[r.text] -= 1
                else:
                    reading = lexicon.entries.get(r.text.lower())
                    spans.append(
                        Span(text=r.text, script=r.script, resolution="lexicon", reading=reading)
                    )
            text = acute_to_plus(text)
            if plan.normalizer is not None:
                result = plan.normalizer.normalize(text, seg.role)
                text = result.text
                uncertain += [{"segment": seg.id, "span": s} for s in result.uncertain]
                spans += result.resolved
            kept = text
            text = _resolve_foreign(text, prof.script, translit, spans)
            seg.spans = spans
            seg.text_norm = strip_marks(text)
            marked[seg.id] = text
            if plan.foreign is not None and any(s.resolution in _FOREIGN for s in spans):
                foreign_ids.add(seg.id)
                marked[seg.id] = kept
            if progress:
                progress("normalize", i, len(segments))
    _detail(progress, "normalize", segments=len(segments), uncertain=len(uncertain))
    with timings.stage("stress"):
        stressed = _stress(folder, plan, store, list(marked.values()), progress, deepseek)
    lock = load_lock()
    backend = plan.route.backend
    model = _model_id(backend, lock)
    keys: dict[str, str] = {}

    def voice_key(seg: Segment, name: str) -> str:
        voice = _voice(prof, seg, name)
        if voice not in keys:
            keys[voice] = _voice_key(voice)
        return keys[voice]

    sources: dict[str, Segment] = {}
    ignored: dict[tuple[str, str], list[str]] = {}
    for seg in segments:
        foreign = plan.foreign is not None and seg.id in foreign_ids
        short = plan.short if not foreign and _is_short(seg) else None
        target = plan.foreign if foreign and plan.foreign is not None else short or plan.backend
        if seg.emotion and target.capabilities.emotion == "none":
            ignored.setdefault((seg.emotion, target.name), []).append(seg.id)
            seg.emotion, seg.intensity = None, 0.0
        text = marked[seg.id]
        seg.text_stress = (
            merge_marks(text, stressed[strip_marks(text)])
            if plan.g2p
            else (text if "+" in text else None)
        )
        if foreign and plan.foreign is not None:
            seg.text_stress = seg.text_stress or text  # unlike text_norm, keeps the Latin
            seg.backend = seg.route = plan.foreign.name
            for span in seg.spans:
                if span.resolution in _FOREIGN:
                    span.resolution = "foreign"
            seg.hash = segment_hash(seg, voice_key(seg, seg.backend), _model_id(seg.backend, lock))
            continue
        if short is not None:
            seg.backend = seg.route = short.name
            seg.hash = segment_hash(seg, _voice(prof, seg, short.name), _model_id(short.name, lock))
            continue
        seg.backend = seg.route = backend
        seg.hash = segment_hash(seg, _voice(prof, seg, backend), model)
        if plan.polisher is not None and seg.voice in roles:
            source = seg.model_copy()
            name = plan.polisher.name
            seg.route = f"{backend}>{name}"
            seg.hash = polish_hash(
                source.hash or "", name, voice_key(seg, name), _model_id(name, lock), seg.seed
            )
            sources[seg.hash] = source
    for (emotion, name), ids in ignored.items():
        notes.append(
            {
                "segment": ids[0],
                "warning": f"t2a: emotion={emotion} ignored on {len(ids)} segment(s): "
                f"{name} has no emotion control",
            }
        )
    return segments, uncertain, sources, notes


def _is_short(seg: Segment) -> bool:
    letters = sum(c.isalpha() for c in seg.text_norm or seg.text)
    return seg.role in ("heading", "title") or letters < SHORT_LETTERS


def _short_route(plan: Plan, segments: list[Segment]) -> list[Segment]:
    """Segments the short backend renders, when it is not the tier's backend."""
    short = plan.short
    if short is None or short.name == plan.route.backend:
        return []
    return [s for s in segments if s.route == short.name]


def _directive_voices(
    plan: Plan, segments: list[Segment], notes: list[dict[str, str]]
) -> LanguageProfile:
    """The profile with a role for each backend voice id a `voice=` directive names;
    other unknown names fall back to the narrator, with a warning."""
    prof = plan.profile
    backend = plan.backend.name
    for name in sorted({s.voice for s in segments} - set(prof.voices) - set(_CORE_ROLES)):
        ids = [s.id for s in segments if s.voice == name]
        if name in plan.backend.capabilities.voices:
            role = {**prof.voices.get("narrator", {}), backend: name}
            prof = prof.model_copy(update={"voices": {**prof.voices, name: role}})
            if plan.polisher is not None:
                warning = f"t2a: voice={name} is read by {backend} alone, not polished"
                notes.append({"segment": ids[0], "warning": warning})
            continue
        known = ", ".join([*plan.profile.voices, *plan.backend.capabilities.voices])
        notes.append(
            {
                "segment": ids[0],
                "warning": f"t2a: unknown voice {name!r} on {len(ids)} segment(s), read by "
                f"the narrator; known: {known}",
            }
        )
        for seg in segments:
            if seg.voice == name:
                seg.voice = "narrator"
    return prof


def _resolve_foreign(
    text: str, script: str, translit: Transliterator | None, spans: list[Span]
) -> str:
    """Spans left after the lexicon and the normalizer: the pack's reading, or flagged."""
    runs = foreign_spans(text, script)
    readings = {
        r.text: translit.transliterate(r.text, r.script) if translit is not None else None
        for r in runs
    }
    for r in runs:
        reading = readings[r.text]
        how = "unresolved" if reading is None else "transliterated"
        spans.append(Span(text=r.text, script=r.script, resolution=how, reading=reading))
    readable = [r for r in runs if readings[r.text] is not None]
    return replace_spans(text, readable, lambda r: readings[r.text] or "")


def _stress(
    folder: BookFolder,
    plan: Plan,
    store: ModelStore,
    texts: list[str],
    progress: Progress | None,
    deepseek: DeepSeek | None = None,
) -> dict[str, str]:
    """Stress-marked text per unmarked text, cached in `_work/stress.jsonl`: by DeepSeek
    when a key is given, by the pack's stress component for the rest."""
    if plan.g2p is None:
        return {}
    plain = list(dict.fromkeys(strip_marks(t) for t in texts))
    done: dict[str, str] = {}
    if deepseek is not None and plan.lang in STRESS_LANGS:
        done = _stress_remote(folder, deepseek, plain, progress)
    rest = [t for t in plain if t not in done]
    return {**_stress_local(folder, plan, store, rest, progress), **done}


def _stress_remote(
    folder: BookFolder, deepseek: DeepSeek, plain: list[str], progress: Progress | None
) -> dict[str, str]:
    """DeepSeek's marks for the texts it marked without changing them; a rejected answer
    is journaled as `null`, so it is not asked again and the component marks that text."""
    journal = Journal(folder.work / "stress.jsonl", key="key")

    def key(text: str) -> str:
        return hashlib.sha256(f"{deepseek.stress_name}\0{text}".encode()).hexdigest()

    todo = [t for t in plain if key(t) not in journal]
    _detail(
        progress,
        "stress",
        texts=len(plain),
        cached=len(plain) - len(todo),
        component=deepseek.stress_name,
    )
    if todo and progress:
        progress("stress", 0, len(todo))
    try:
        for start in range(0, len(todo), STRESS_BATCH):
            batch = todo[start : start + STRESS_BATCH]
            for src, dst in zip(batch, deepseek.stress(batch), strict=True):
                journal.add({"key": key(src), "text": dst})
            if progress:
                progress("stress", start + len(batch), len(todo))
    except DeepSeekError as exc:
        _detail(progress, "stress", deepseek_error=str(exc))
    out = {}
    for t in plain:
        entry = journal.get(key(t))
        if entry is not None and entry["text"] is not None:
            out[t] = str(entry["text"])
    _detail(progress, "stress", deepseek_marked=len(out), fallback=len(plain) - len(out))
    return out


def _stress_local(
    folder: BookFolder,
    plan: Plan,
    store: ModelStore,
    plain: list[str],
    progress: Progress | None,
) -> dict[str, str]:
    assert plan.g2p is not None
    name = plan.g2p.name
    journal = Journal(folder.work / "stress.jsonl", key="key")

    def key(text: str) -> str:
        return hashlib.sha256(f"{name}\0{text}".encode()).hexdigest()

    todo = [t for t in plain if key(t) not in journal]
    _detail(progress, "stress", texts=len(plain), cached=len(plain) - len(todo), component=name)
    if todo:
        owner = getattr(plan.g2p, "component", name)
        payload = store.payload(assets_for(owner, load_lock()))
        batches = [todo[i : i + STRESS_BATCH] for i in range(0, len(todo), STRESS_BATCH)]
        threads = getattr(plan.g2p, "threads", 2)
        slots = cpu_slots(threads, 1500, len(batches), BATCHES_PER_STRESS_WORKER)
        done = [0]
        lock = threading.Lock()
        _detail(progress, "stress", workers=len(slots))
        if progress:
            progress("stress", 0, len(todo))

        def work(worker: Worker, batch: list[str]) -> None:
            out = worker.call("process", texts=batch)["texts"]
            for src, dst in zip(batch, out, strict=True):
                journal.add({"key": key(src), "text": dst})
            with lock:
                done[0] += len(batch)
                if progress:
                    progress("stress", done[0], len(todo))

        parallel(
            [Worker(plan.g2p, store.root, slot) for slot in slots],
            batches,
            work,
            load={"assets": payload},
        )
    return {t: str(journal.entries[key(t)]["text"]) for t in plain if key(t) in journal}


# --------------------------------------------------------------------------- workers

# A segment's request on a worker for one attempt: (op, fields).
Job = Callable[[Segment, int], tuple[str, dict[str, Any]]]


def _job(plan: Plan, backend: str, sources: dict[str, Segment], audio_dir: Path) -> Job:
    """`synthesize` the segment, or `polish` its source audio if it has one."""

    def job(seg: Segment, attempt: int) -> tuple[str, dict[str, Any]]:
        fields: dict[str, Any] = {
            "segment": seg.model_dump(mode="json"),
            "out": str(gate.wav_path(audio_dir, seg.hash or "", attempt)),
            "voice_id": _voice(plan.profile, seg, backend),
            "attempt": attempt,
        }
        source = sources.get(seg.hash or "")
        if source is None:
            return "synthesize", fields
        return "polish", fields | {"source": str(gate.wav_path(audio_dir, source.hash or ""))}

    return job


def _gpu_groups(
    plan: Plan, segments: list[Segment], sources: dict[str, Segment]
) -> dict[str, tuple[BackendDescriptor, list[Segment]]]:
    """Segments of the polish and foreign routes, by the worker that renders them."""
    groups: dict[str, tuple[BackendDescriptor, list[Segment]]] = {}
    for seg in segments:
        if seg.hash in sources:
            d = plan.polisher
        elif plan.foreign is not None and seg.route == plan.foreign.name:
            d = plan.foreign
        else:
            continue
        assert d is not None
        groups.setdefault(d.name, (d, []))[1].append(seg)
    return groups


def _slots(
    backend: BackendDescriptor,
    tier: Tier,
    pending: int,
    config: Config,
    max_workers: int | None,
) -> list[res.WorkerSlot]:
    rc = config.resources
    slots = res.plan(
        res.probe(),
        backend.capabilities,
        tier=tier,
        devices=rc.devices,
        max_workers=rc.max_workers,
        threads_per_worker=rc.threads_per_worker,
    ).slots
    if not slots:
        raise SynthesisError(f"no device to run {backend.name!r} on")
    return slots[
        : worker_count(len(slots), pending, SEGMENTS_PER_WORKER, max_workers or rc.max_workers)
    ]


class Pools:
    """Backend worker pools kept loaded across polish and QA batches (§6.9).

    One pool per backend and tier, sized by the first batch that needs it; closed at
    the end of the run.
    """

    def __init__(self, config: Config, store: ModelStore, max_workers: int | None) -> None:
        self.config = config
        self.store = store
        self.max_workers = max_workers
        self.pools: dict[tuple[str, Tier], tuple[Pool, list[res.WorkerSlot]]] = {}

    def get(
        self, backend: BackendDescriptor, tier: Tier, pending: int
    ) -> tuple[Pool, list[res.WorkerSlot]]:
        key = (backend.name, tier)
        if key not in self.pools:
            slots = _slots(backend, tier, pending, self.config, self.max_workers)
            payload = self.store.payload(assets_for(backend.name, load_lock()))
            workers = [WorkerBackend(backend, self.store.root, slot) for slot in slots]
            self.pools[key] = (Pool(workers, {"assets": payload}), slots)
        return self.pools[key]

    def close(self) -> None:
        for pool, _ in self.pools.values():
            pool.close()


def _render_pool(
    backend: BackendDescriptor,
    tier: Tier,
    segments: list[Segment],
    job: Job,
    config: Config,
    store: ModelStore,
    on_done: Callable[[Segment, dict[str, Any]], None],
    on_fail: Callable[[Segment, Exception], None],
    max_workers: int | None = None,
    attempt: int = 1,
    on_start: Callable[[list[res.WorkerSlot]], None] | None = None,
    pools: Pools | None = None,
) -> list[res.WorkerSlot]:
    """Run `job` for `segments` on `backend` workers (from `pools` if given); their slots."""

    def work(worker: WorkerBackend, seg: Segment) -> None:
        op, fields = job(seg, attempt)
        on_done(seg, worker.call(op, **fields))

    if pools is not None:
        pool, slots = pools.get(backend, tier, len(segments))
        if on_start:
            on_start(slots)
        pool.run(segments, work, on_error=on_fail)
        return slots
    slots = _slots(backend, tier, len(segments), config, max_workers)
    payload = store.payload(assets_for(backend.name, load_lock()))
    workers = [WorkerBackend(backend, store.root, slot) for slot in slots]
    if on_start:
        on_start(slots)
    parallel(workers, segments, work, load={"assets": payload}, on_error=on_fail)
    return slots


def render(
    folder: BookFolder,
    backend: BackendDescriptor,
    tier: Tier,
    segments: list[Segment],
    job: Job,
    config: Config,
    store: ModelStore,
    journal: Journal,
    progress: Progress | None = None,
    max_workers: int | None = None,
    stage: str = "synthesize",
    sources: dict[str, Segment] | None = None,
    pools: Pools | None = None,
) -> dict[str, Any]:
    """Render every segment whose hash is not in the journal yet on `backend` workers."""
    audio_dir = folder.work / "audio" / "segments"
    sources = sources or {}
    unique: dict[str, Segment] = {}
    cached = duplicate = 0
    for seg in segments:
        assert seg.hash is not None
        entry = journal.get(seg.hash)
        if entry is not None and gate.wav_path(audio_dir, seg.hash).is_file():
            cached += 1  # rendered by an earlier run
        elif seg.hash in unique:
            duplicate += 1  # same text and settings as a segment rendered now
        else:
            unique[seg.hash] = seg
    pending = list(unique.values())
    stats: dict[str, Any] = {
        "rendered": 0,
        "cached": cached,
        "duplicate": duplicate,
        "elapsed_ms": 0,
        "workers": 0,
        "device": None,
        "wall_s": 0.0,
    }
    _detail(progress, stage, segments=len(segments), pending=len(pending))
    if not pending:
        return stats
    lock = threading.Lock()
    started = time.monotonic()
    processed = [0]  # rendered + failed, so the bar ends even when segments fail
    audio_ms = [0]

    def done(seg: Segment, reply: dict[str, Any]) -> None:
        assert seg.hash is not None
        entry: dict[str, Any] = {
            "hash": seg.hash,
            "segment": seg.id,
            "duration_ms": int(reply["duration_ms"]),
            "elapsed_ms": int(reply.get("elapsed_ms", 0)),
            "backend": backend.name,
            "warnings": reply.get("warnings", []),
        }
        if seg.hash in sources:
            entry["source"] = sources[seg.hash].hash
        journal.add(entry)
        with lock:
            stats["rendered"] += 1
            stats["elapsed_ms"] += int(reply.get("elapsed_ms", 0))
            processed[0] += 1
            audio_ms[0] += int(reply["duration_ms"])
            _detail(progress, stage, audio_ms=audio_ms[0])
            if progress:
                progress(stage, processed[0], len(pending))

    def failed(seg: Segment, exc: Exception) -> None:
        with lock:
            stats.setdefault("failures", []).append({"segment": seg.id, "error": str(exc)})
            processed[0] += 1
            _detail(progress, stage, failed=seg.id, error=str(exc))
            if progress:
                progress(stage, processed[0], len(pending))

    def start(slots: list[res.WorkerSlot]) -> None:
        _detail(progress, stage, workers=len(slots), backend=backend.name)
        if progress:
            progress(stage, 0, len(pending))

    slots = _render_pool(
        backend,
        tier,
        pending,
        job,
        config,
        store,
        done,
        failed,
        max_workers,
        on_start=start,
        pools=pools,
    )
    stats["workers"] = len(slots)
    stats["device"] = slots[0].device
    stats["wall_s"] = round(time.monotonic() - started, 2)
    return stats


def rerenderer(
    folder: BookFolder,
    plan: Plan,
    sources: dict[str, Segment],
    config: Config,
    store: ModelStore,
    journal: Journal,
    pools: Pools,
    warnings: list[dict[str, str]],
) -> gate.Rerender:
    """`gate.Rerender` for this book: attempt `n` of a segment goes to `<hash>.a<n>.wav`.

    A polished segment is polished again with a new seed; its last attempt is the
    unpolished source audio, marked `final` (§6.6.6 fallback).
    """
    audio_dir = folder.work / "audio" / "segments"

    def rerender(segments: list[Segment], attempt: int) -> dict[str, dict[str, Any]]:
        replies: dict[str, dict[str, Any]] = {}
        lock = threading.Lock()

        def done(seg: Segment, reply: dict[str, Any]) -> None:
            with lock:
                replies[seg.hash or ""] = reply

        def failed(seg: Segment, exc: Exception) -> None:
            with lock:
                warnings.append({"segment": seg.id, "warning": f"attempt {attempt}: {exc}"})

        last = attempt >= gate.MAX_ATTEMPTS
        for seg in segments:
            source = sources.get(seg.hash or "")
            entry = journal.get(source.hash or "") if source else None
            if last and source is not None and entry is not None:
                src = gate.wav_path(audio_dir, source.hash or "")
                shutil.copyfile(src, gate.wav_path(audio_dir, seg.hash or "", attempt))
                replies[seg.hash or ""] = {"duration_ms": entry["duration_ms"], "final": True}
        own = [s for s in segments if s.hash not in sources and s.route == plan.route.backend]
        groups = _gpu_groups(plan, [s for s in segments if s.hash not in replies], sources)
        runs: list[tuple[BackendDescriptor, Tier, list[Segment], dict[str, Segment]]] = []
        if own:
            runs.append((plan.backend, plan.tier, own, {}))
        short = _short_route(plan, segments)
        if short and plan.short is not None:
            runs.append((plan.short, "fast", short, {}))
        runs += [(d, "expressive", segs, sources) for d, segs in groups.values()]
        for backend, tier, segs, srcs in runs:
            _render_pool(
                backend,
                tier,
                segs,
                _job(plan, backend.name, srcs, audio_dir),
                config,
                store,
                done,
                failed,
                attempt=attempt,
                pools=pools,
            )
        return replies

    return rerender


def _ready(segments: list[Segment], sources: dict[str, Segment], journal: Journal) -> list[Segment]:
    """Segments whose source audio exists: a segment whose source failed stays failed."""
    return [s for s in segments if s.hash not in sources or (sources[s.hash].hash or "") in journal]


def _add_stats(total: dict[str, Any], part: dict[str, Any]) -> None:
    for key in ("rendered", "cached", "duplicate", "elapsed_ms", "wall_s"):
        total[key] = total.get(key, 0) + part[key]
    total["wall_s"] = round(total["wall_s"], 2)
    total["workers"] = max(total.get("workers", 0), part["workers"])
    total["device"] = total.get("device") or part["device"]


def _alongside(backend: BackendDescriptor, short: BackendDescriptor) -> bool:
    """Whether the short route can render while `backend` does: Kokoro on CPU beside
    Chatterbox on GPU."""
    return set(short.capabilities.devices).isdisjoint(backend.capabilities.devices)


class _Shared:
    """A `Progress` for stages that run at the same time: calls are serialized, and
    `loaded` is set once the synthesize stage reports a rendered segment."""

    def __init__(self, progress: Progress | None) -> None:
        self.progress = progress
        self.lock = threading.Lock()
        self.loaded = threading.Event()

    def __call__(self, stage: str, done: int, total: int) -> None:
        if stage == "synthesize" and done:
            self.loaded.set()
        if self.progress:
            with self.lock:
                self.progress(stage, done, total)

    def detail(self, stage: str, **fields: Any) -> None:
        with self.lock:
            _detail(self.progress, stage, **fields)


class _Batches:
    """Progress for stages that run batch by batch: one bar over all batches.

    `totals` is each stage's expected count for the run; `finish` closes a bar that
    ended short (failed segments, sample hashes that were never rendered).
    """

    def __init__(self, progress: Progress | None, totals: dict[str, int]) -> None:
        self.progress = progress
        self.totals = totals
        self.base = dict.fromkeys(totals, 0)

    def __call__(self, stage: str, done: int, total: int) -> None:
        if self.progress is None:
            return
        if stage not in self.totals:
            self.progress(stage, done, total)
            return
        overall = self.base[stage] + done
        self.totals[stage] = max(self.totals[stage], overall)
        self.progress(stage, overall, self.totals[stage])
        if done >= total:
            self.base[stage] = overall

    def detail(self, stage: str, **fields: Any) -> None:
        _detail(self.progress, stage, **fields)

    def finish(self) -> None:
        for stage, done in self.base.items():
            if self.progress is not None and 0 < done < self.totals[stage]:
                self.progress(stage, done, done)


# --------------------------------------------------------------------------- assembly


def _items(segments: list[Segment], journal: Journal) -> list[splitting.Item]:
    items = []
    for seg in segments:
        entry = journal.get(seg.hash or "")
        ms = round(int(entry["duration_ms"]) / seg.rate) if entry else 0
        items.append(
            splitting.Item(
                duration_ms=ms + seg.pause_after_ms,
                heading_level=seg.heading_level,
                title=seg.text if seg.heading_level else None,
                paragraph_end=seg.pause != "sentence",
            )
        )
    return items


def _settings(config: Config) -> splitting.SplitSettings:
    o = config.output
    return splitting.SplitSettings(
        mode=o.split,
        min_parts=o.min_parts,
        max_parts=o.max_parts,
        min_part_minutes=o.min_part_minutes,
        max_part_minutes=o.max_part_minutes,
        target_part_minutes=o.target_part_minutes,
        max_merge_ratio=o.max_merge_ratio,
    )


def _cover(folder: BookFolder) -> Path | None:
    found = sorted(folder.work.glob("cover.*"))
    return found[0] if found else None


def _file_names(folder: BookFolder, parts: list[splitting.Part], single: bool) -> list[str]:
    if single:
        return [f"{folder.path.name}.mp3"]
    width = max(2, len(str(len(parts))))
    return [f"{n:0{width}d} - {sanitize_name(p.title)}.mp3" for n, p in enumerate(parts, 1)]


def assemble(
    folder: BookFolder,
    segments: list[Segment],
    journal: Journal,
    config: Config,
    meta: dict[str, Any],
    narrator: str,
    plan: Plan,
    progress: Progress | None = None,
) -> tuple[list[Path], splitting.SplitPlan, Path | None]:
    title = str(meta.get("title") or folder.path.name)
    items = _items(segments, journal)
    split = splitting.plan_split(
        items,
        title,
        _settings(config),
        heading_confidence=meta.get("heading_confidence"),
        part_title=plan.profile.part_title,
    )
    ffmpeg = find_ffmpeg(config.tools.ffmpeg)
    cover = _cover(folder)
    names = _file_names(folder, split.parts, split.single)
    audio_dir = folder.work / "audio" / "segments"
    parts_dir = folder.work / "audio" / "parts"
    state_path = folder.work / "parts.json"
    previous = json.loads(state_path.read_text("utf-8")) if state_path.is_file() else {}
    authors = ", ".join(meta.get("authors") or []) if isinstance(meta.get("authors"), list) else ""
    year = str(meta.get("year") or meta.get("date") or "")[:4]
    cover_digest = hashlib.sha256(cover.read_bytes()).hexdigest() if cover else ""
    state: dict[str, Any] = {}
    files: list[Path] = []
    playlist: list[tuple[str, int, str]] = []
    jobs: list[tuple[int, splitting.Part, Path, dict[str, str], list[Chapter]]] = []
    for n, (part, name) in enumerate(zip(split.parts, names, strict=True), 1):
        tags = {
            "title": part.title,
            "album": title,
            "artist": authors or title,
            "album_artist": authors or title,
            "track": f"{n}/{len(split.parts)}",
            "genre": "Audiobook",
            "narrator": narrator,
            "encoded_by": f"text2audio {__version__}",
        }
        if year:
            tags["date"] = year
        chapters = [
            Chapter(c.title, _offset(items, c.start), _offset(items, c.end))
            for c in (split.chapters if split.single else [])
        ]
        fingerprint = hashlib.sha256(
            json.dumps(
                [
                    [_assembled(s) for s in segments[part.start : part.end]],
                    tags,
                    [(c.title, c.start_ms, c.end_ms) for c in chapters],
                    cover_digest,
                    config.output.loudness,
                    LEAD_IN_MS,
                ],
                ensure_ascii=False,
            ).encode()
        ).hexdigest()
        out = folder.path / name
        state[name] = fingerprint
        if previous.get(name) != fingerprint or not out.is_file():
            jobs.append((n, part, out, tags, chapters))
        files.append(out)
        playlist.append((name, part.duration_ms, part.title))

    subtitles = config.output.subtitles
    if subtitles:  # parts whose MP3 is current but whose subtitles are missing
        current = {j[2] for j in jobs}
        for n, part in enumerate(split.parts, 1):
            out = folder.path / names[n - 1]
            if out not in current and not out.with_suffix(".srt").is_file():
                write_srt(
                    out.with_suffix(".srt"),
                    _part_audio(segments[part.start : part.end], audio_dir, None, ffmpeg),
                )

    def encode(job: tuple[int, splitting.Part, Path, dict[str, str], list[Chapter]]) -> None:
        n, part, out, tags, chapters = job
        wav = parts_dir / f"{n:04d}.wav"
        with PartWriter(wav, ASSEMBLY_RATE) as writer:
            cues = _part_audio(segments[part.start : part.end], audio_dir, writer, ffmpeg)
        encode_mp3(ffmpeg, wav, out, tags=tags, cover=cover, chapters=chapters)
        wav.unlink(missing_ok=True)
        if subtitles:
            write_srt(out.with_suffix(".srt"), cues)

    m4b: Path | None = None
    m4b_job: tuple[Path, dict[str, str], list[Chapter]] | None = None
    if "m4b" in config.output.formats:
        m4b = folder.path / f"{folder.path.name}.m4b"
        book_tags = {
            "title": title,
            "album": title,
            "artist": authors or title,
            "album_artist": authors or title,
            "genre": "Audiobook",
            "narrator": narrator,
            "encoded_by": f"text2audio {__version__}",
        }
        if year:
            book_tags["date"] = year
        # One chapter per file of the split plan, or the single file's chapter marks.
        marks = split.chapters if split.single else split.parts
        book_chapters = [
            Chapter(c.title, _offset(items, c.start), _offset(items, c.end)) for c in marks
        ]
        fingerprint = hashlib.sha256(
            json.dumps(
                [
                    [_assembled(s) for s in segments],
                    book_tags,
                    [(c.title, c.start_ms, c.end_ms) for c in book_chapters],
                    cover_digest,
                    config.output.loudness,
                    LEAD_IN_MS,
                ],
                ensure_ascii=False,
            ).encode()
        ).hexdigest()
        state[m4b.name] = fingerprint
        if previous.get(m4b.name) != fingerprint or not m4b.is_file():
            m4b_job = (m4b, book_tags, book_chapters)

    # Parts are independent and FFmpeg's loudnorm is single-threaded: encode in parallel.
    # The M4B is normalized in pieces in the same pool and streamed, in order, to one AAC
    # encoder, so its loudnorm passes run in parallel without seams in the AAC stream.
    encoders = res.cpu_budget(res.probe())  # one single-threaded FFmpeg job per CPU
    pieces: list[tuple[int, int]] = []
    if m4b_job is not None:
        total_ms = sum(i.duration_ms for i in items)
        pieces = _pieces(items, min(encoders, total_ms // M4B_PIECE_MS))

    # Steps of the bar: every MP3 part, every M4B piece and the M4B mux, so it does not
    # reach the end while the M4B is still being written into the book folder.
    unchanged = len(split.parts) - len(jobs)
    total = len(split.parts) + (len(pieces) + 1 if m4b_job is not None else 0)
    done = unchanged
    step_lock = threading.Lock()

    def step(**fields: Any) -> None:
        nonlocal done
        with step_lock:
            done += 1
            _detail(progress, "assemble", **fields)
            if progress:
                progress("assemble", done, total)

    def book_piece(k: int) -> Path:
        start, end = pieces[k]
        wav = parts_dir / f"book-{k:02d}.wav"
        with PartWriter(wav, ASSEMBLY_RATE, LEAD_IN_MS if k == 0 else 0) as writer:
            _part_audio(segments[start:end], audio_dir, writer, ffmpeg)
        pcm = wav.with_suffix(".pcm")
        normalize(ffmpeg, wav, pcm)
        wav.unlink()
        step(current=f"M4B: {k + 1} of {len(pieces)} pieces normalized — still writing")
        return pcm

    threads = max(1, min(len(jobs) + len(pieces), encoders))
    _detail(
        progress,
        "assemble",
        parts=len(split.parts),
        reason=split.reason,
        threads=threads,
        m4b_pieces=len(pieces),
    )
    if progress:
        progress("assemble", unchanged, total)
    with ThreadPoolExecutor(max_workers=threads) as pool, ThreadPoolExecutor(1) as muxer:
        book = None
        if m4b_job is not None:
            book_out, book_tags, book_chapters = m4b_job
            normalized = [pool.submit(book_piece, k) for k in range(len(pieces))]
            book = muxer.submit(
                encode_m4b,
                ffmpeg,
                (f.result() for f in normalized),
                book_out,
                tags=book_tags,
                cover=cover,
                chapters=book_chapters,
            )
        for encoded, _ in enumerate(pool.map(encode, jobs), 1):
            step(encoded=encoded)
        if book is not None:
            assert m4b is not None
            _detail(
                progress,
                "assemble",
                current=f"writing {m4b.name} — do not move or stop until it is done",
            )
            book.result()
            step(current="")
    for stale in set(previous) - set(state):
        (folder.path / stale).unlink(missing_ok=True)
        (folder.path / stale).with_suffix(".srt").unlink(missing_ok=True)
    if not subtitles:
        for out in files:
            out.with_suffix(".srt").unlink(missing_ok=True)
    write_json(state_path, state)
    if not split.single:
        write_m3u(folder.path / f"{folder.path.name}.m3u", playlist)
    else:
        (folder.path / f"{folder.path.name}.m3u").unlink(missing_ok=True)
    return files, split, m4b


def _assembled(seg: Segment) -> tuple[Any, ...]:
    """What a segment adds to a part's fingerprint; the rate only when set, so parts
    assembled before `rate=` existed stay current."""
    return (seg.hash, seg.pause_after_ms) + ((seg.rate,) if seg.rate != 1 else ())


def _part_audio(
    segments: list[Segment], audio_dir: Path, writer: PartWriter | None, ffmpeg: str
) -> list[Cue]:
    """Write a part's audio (or only measure it) and return its subtitle cues."""
    frames = ASSEMBLY_RATE * LEAD_IN_MS // 1000 if writer is None else writer.frames
    cues: list[Cue] = []
    for seg in segments:
        path = gate.wav_path(audio_dir, seg.hash or "")
        if path.is_file():
            samples = atempo(speech(path), ASSEMBLY_RATE, seg.rate, ffmpeg)
            start = frames * 1000 // ASSEMBLY_RATE
            if writer is not None:
                writer.add(samples)
            frames += samples.size
            cues += split_cue(start, frames * 1000 // ASSEMBLY_RATE, seg.text)
        if writer is not None:
            writer.silence(seg.pause_after_ms)
        frames += ASSEMBLY_RATE * seg.pause_after_ms // 1000
    return cues


def _pieces(items: list[splitting.Item], count: int) -> list[tuple[int, int]]:
    """At most `count` (at least one) segment ranges of about equal duration."""
    count = max(1, count)
    total = sum(i.duration_ms for i in items)
    bounds, done = [0], 0
    for n, item in enumerate(items[:-1], 1):
        done += item.duration_ms
        if len(bounds) < count and done * count >= total * len(bounds):
            bounds.append(n)
    bounds.append(len(items))
    return list(itertools.pairwise(bounds))


def _offset(items: list[splitting.Item], index: int) -> int:
    return LEAD_IN_MS + sum(i.duration_ms for i in items[:index])


# --------------------------------------------------------------------------- entry


def synthesize(
    path: Path,
    config: Config,
    *,
    store: ModelStore | None = None,
    tier: Tier | None = None,
    max_workers: int | None = None,
    progress: Progress | None = None,
    deepseek: DeepSeek | None = None,
) -> SynthesisReport:
    folder = BookFolder(path)
    if not folder.markdown.is_file():
        raise SynthesisError(f"{path}: not a book folder (no {folder.markdown.name})")
    store = store or ModelStore()
    started = time.monotonic()
    timings = Timings()
    qa_percent = parse_qa_mode(config.qa.mode)
    plan = make_plan(folder, config, tier)
    meta = folder.metadata() or {}
    voices = plan.profile.voices
    narrator = voices.get("narrator", {}).get(plan.route.backend, plan.route.backend)
    _detail(
        progress,
        "plan",
        lang=plan.lang,
        tier=plan.tier,
        backend=plan.route.backend,
        polish=plan.route.polish,
        foreign=plan.route.foreign,
        voice=narrator,
        notes=plan.notes,
    )
    segments, uncertain, sources, directive_warnings = prepare(
        folder, plan, config, store, progress, timings, deepseek=deepseek
    )
    write_manifest(folder.work / "segments.jsonl", segments)
    journal = Journal(folder.work / "render.jsonl")
    audio_dir = folder.work / "audio" / "segments"
    with timings.stage("synthesize"):
        own = [
            sources.get(s.hash or "", s)
            for s in segments
            if s.hash in sources or s.route == plan.route.backend
        ]
        stage_started = time.monotonic()
        short = _short_route(plan, segments)
        side = plan.short if short else None
        # The short backend starts once the tier backend's workers have loaded, so its
        # RAM plan sees them.
        alongside = side is not None and _alongside(plan.backend, side)
        shared = _Shared(progress)

        def render_short() -> dict[str, Any]:
            assert side is not None
            shared.loaded.wait()
            return render(
                folder,
                side,
                "fast",
                short,
                _job(plan, side.name, {}, audio_dir),
                config,
                store,
                journal,
                shared,
                max_workers,
                stage="short",
            )

        with ThreadPoolExecutor(max_workers=1) as side_pool:
            later = side_pool.submit(render_short) if alongside else None
            try:
                stats = render(
                    folder,
                    plan.backend,
                    plan.tier,
                    own,
                    _job(plan, plan.backend.name, {}, audio_dir),
                    config,
                    store,
                    journal,
                    shared,
                    max_workers,
                )
            finally:
                shared.loaded.set()
            part = later.result() if later else render_short() if side else None
        if part is not None:
            _add_stats(stats, part)
            stats.setdefault("failures", []).extend(part.get("failures", []))
        stats["wall_s"] = round(time.monotonic() - stage_started, 2)
    retry_warnings: list[dict[str, str]] = []
    pools = Pools(config, store, max_workers)
    qa = gate.Gate(
        segments,
        journal,
        audio_dir,
        plan.profile,
        config,
        store,
        rerenderer(folder, plan, sources, config, store, journal, pools, retry_warnings),
        normalizer=plan.normalizer,
    )
    polishing = {
        s.hash or ""
        for _, segs in _gpu_groups(plan, _ready(segments, sources, journal), sources).values()
        for s in segs
        if not ((s.hash or "") in journal and gate.wav_path(audio_dir, s.hash or "").is_file())
    }
    batched = _Batches(progress, {"polish": len(polishing), "qa": qa.todo})
    qa.progress = batched
    polish_stats: dict[str, Any] = {}
    try:
        # Polish, then QA, a batch at a time (§6.9); the worker pools stay loaded.
        for i in range(0, len(segments), config.qa.batch):
            batch = segments[i : i + config.qa.batch]
            groups = _gpu_groups(plan, _ready(batch, sources, journal), sources)
            if groups:
                with timings.stage("polish"):
                    for backend, segs in groups.values():
                        part = render(
                            folder,
                            backend,
                            "expressive",
                            segs,
                            _job(plan, backend.name, sources, audio_dir),
                            config,
                            store,
                            journal,
                            batched,
                            max_workers,
                            stage="polish",
                            sources=sources,
                            pools=pools,
                        )
                        _add_stats(polish_stats, part)
                        stats.setdefault("failures", []).extend(part.get("failures", []))
            with timings.stage("qa"):
                qa.check(batch)
    finally:
        qa.close()
        pools.close()
    batched.finish()
    for seg in segments:
        entry = journal.get(seg.hash or "")
        seg.status = "done" if entry else "failed"
        seg.duration_ms = int(entry["duration_ms"]) if entry else None
        if entry and "qa" in entry:
            seg.wer = entry["qa"]["wer"]
            seg.attempts = int(entry.get("attempts", 1))
            seg.flags = list(entry["qa"]["flags"])
            seg.status = "flagged" if entry.get("flagged") else "done"
    write_manifest(folder.work / "segments.jsonl", segments)
    with timings.stage("assemble"):
        files, split, m4b = assemble(
            folder, segments, journal, config, meta, narrator, plan, progress
        )
    report = _report(
        folder, plan, segments, sources, journal, stats, polish_stats, split, files, uncertain, meta
    )
    report["m4b"] = m4b.name if m4b else None
    report["qa"] = gate.summary(segments, journal, qa.stats, qa_percent)
    if sources:
        # Polished segments whose kept attempt is the unpolished source (§6.6.6 fallback).
        report["qa"]["unpolished"] = sum(
            1
            for s in segments
            if s.hash in sources
            and (journal.get(s.hash or "") or {}).get("qa", {}).get("attempt") == gate.MAX_ATTEMPTS
        )
    report["warnings"] = directive_warnings + report["warnings"] + retry_warnings
    report["wall_s"] = round(time.monotonic() - started, 2)
    if report["duration_ms"]:
        report["rtf_wall"] = round(report["wall_s"] * 1000 / report["duration_ms"], 4)
    timings["total"] = report["wall_s"]
    report["timings_s"] = dict(timings)
    write_json(folder.path / "report.json", report)
    (folder.path / "report.md").write_text(report_md.render(report), encoding="utf-8")
    return SynthesisReport(folder.path, files, report, m4b)


PREVIEW_CHARS_PER_SEC = 14  # rough narration speed, to pick segments before rendering


def preview_segments(segments: list[Segment], chapter: int | None, seconds: float) -> list[Segment]:
    """The opening segments of `chapter` (default: the first chapter after the front
    matter) whose estimated duration reaches `seconds`."""
    chapters = sorted({s.chapter for s in segments})
    if chapter is None:
        chapter = next((c for c in chapters if c > 0), chapters[0] if chapters else 0)
    out: list[Segment] = []
    estimate = 0.0
    for seg in segments:
        if seg.chapter != chapter:
            continue
        out.append(seg)
        estimate += len(seg.text) / PREVIEW_CHARS_PER_SEC + seg.pause_after_ms / 1000
        if estimate >= seconds:
            break
    return out


def render_selection(
    path: Path,
    config: Config,
    select: Callable[[list[Segment]], list[Segment]],
    *,
    store: ModelStore | None = None,
    tier: Tier | None = None,
    max_workers: int | None = None,
    progress: Progress | None = None,
    deepseek: DeepSeek | None = None,
) -> list[Segment]:
    """Render the segments `select` picks through the stages up to polish, no QA, into
    the book's segment cache (`preview`, listening tests)."""
    folder = BookFolder(path)
    if not folder.markdown.is_file():
        raise SynthesisError(f"{path}: not a book folder (no {folder.markdown.name})")
    store = store or ModelStore()
    plan = make_plan(folder, config, tier)
    segments, _, sources, _ = prepare(
        folder, plan, config, store, progress, select=select, deepseek=deepseek
    )
    if not segments:
        return []
    journal = Journal(folder.work / "render.jsonl")
    audio_dir = folder.work / "audio" / "segments"
    own = [
        sources.get(s.hash or "", s)
        for s in segments
        if s.hash in sources or s.route == plan.route.backend
    ]
    render(
        folder,
        plan.backend,
        plan.tier,
        own,
        _job(plan, plan.backend.name, {}, audio_dir),
        config,
        store,
        journal,
        progress,
        max_workers,
    )
    short = _short_route(plan, segments)
    if short and plan.short is not None:
        render(
            folder,
            plan.short,
            "fast",
            short,
            _job(plan, plan.short.name, {}, audio_dir),
            config,
            store,
            journal,
            progress,
            max_workers,
            stage="short",
        )
    for backend, segs in _gpu_groups(plan, _ready(segments, sources, journal), sources).values():
        render(
            folder,
            backend,
            "expressive",
            segs,
            _job(plan, backend.name, sources, audio_dir),
            config,
            store,
            journal,
            progress,
            max_workers,
            stage="polish",
            sources=sources,
        )
    missing = [s.id for s in segments if (s.hash or "") not in journal]
    if missing:
        raise SynthesisError(f"segments failed: {', '.join(missing)}")
    return segments


def write_clip(
    path: Path, groups: list[list[Segment]], out: Path, config: Config, tags: dict[str, str]
) -> Path:
    """One MP3 of rendered segment groups in order, after the lead-in."""
    folder = BookFolder(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    wav = out.with_suffix(".wav")
    ffmpeg = find_ffmpeg(config.tools.ffmpeg)
    with PartWriter(wav, ASSEMBLY_RATE) as writer:
        for group in groups:
            _part_audio(group, folder.work / "audio" / "segments", writer, ffmpeg)
    encode_mp3(ffmpeg, wav, out, tags=tags, cover=_cover(folder))
    wav.unlink(missing_ok=True)
    return out


def preview(
    path: Path,
    config: Config,
    *,
    chapter: int | None = None,
    seconds: float = 30,
    store: ModelStore | None = None,
    tier: Tier | None = None,
    max_workers: int | None = None,
    progress: Progress | None = None,
    deepseek: DeepSeek | None = None,
) -> Path:
    """A short sample of a chapter (§6.11): the pipeline up to polish, no QA, one MP3 in
    `_work/preview/`. Rendered segments go into the book's cache, so `run` reuses them."""
    segments = render_selection(
        path,
        config,
        lambda found: preview_segments(found, chapter, seconds),
        store=store,
        tier=tier,
        max_workers=max_workers,
        progress=progress,
        deepseek=deepseek,
    )
    if not segments:
        raise SynthesisError(f"chapter {chapter} has no text")
    folder = BookFolder(path)
    meta = folder.metadata() or {}
    tags = {
        "title": f"Preview: {segments[0].text[:60]}",
        "album": str(meta.get("title") or folder.path.name),
    }
    name = f"chapter-{segments[0].chapter:02d}"
    return write_clip(path, [segments], folder.work / "preview" / f"{name}.mp3", config, tags)


def _report(
    folder: BookFolder,
    plan: Plan,
    segments: list[Segment],
    sources: dict[str, Segment],
    journal: Journal,
    stats: dict[str, Any],
    polish_stats: dict[str, Any],
    split: splitting.SplitPlan,
    files: list[Path],
    uncertain: list[dict[str, str]],
    meta: dict[str, Any],
) -> dict[str, Any]:
    entries = [journal.get(s.hash or "") for s in segments]
    # As assembled: a `rate=` directive stretches the rendered audio.
    spoken = [
        round(int(e["duration_ms"]) / s.rate) if e else 0
        for s, e in zip(segments, entries, strict=True)
    ]
    synth_ms = sum(spoken)
    audio_ms = synth_ms + sum(s.pause_after_ms for s in segments)
    first = {plan.route.backend, plan.short.name if plan.short else ""}  # synthesize stage
    own = [
        journal.get(sources[s.hash].hash or "") if s.hash in sources else e
        for s, e in zip(segments, entries, strict=True)
        if s.hash in sources or s.route in first
    ]
    own_ms = sum(int(e["duration_ms"]) for e in own if e)
    elapsed = sum(int(e.get("elapsed_ms", 0)) for e in own if e)
    gpu = [e for s, e in zip(segments, entries, strict=True) if e and s.route not in first]
    gpu_ms = sum(int(e["duration_ms"]) for e in gpu)
    gpu_elapsed = sum(int(e.get("elapsed_ms", 0)) for e in gpu)
    chapters: dict[int, int] = {}
    for seg, ms in zip(segments, spoken, strict=True):
        chapters[seg.chapter] = chapters.get(seg.chapter, 0) + ms + seg.pause_after_ms
    titles = {s.chapter: s.text for s in segments if s.heading_level and s.heading_level <= 2}
    warnings = [
        {"segment": seg.id, "warning": w}
        for seg, e in zip(segments, entries, strict=True)
        if e
        for w in e.get("warnings", [])
    ]
    return {
        "text2audio": __version__,
        "book": meta.get("title") or folder.path.name,
        "language": plan.lang,
        "tier": plan.tier,
        "route": plan.route.model_dump(),
        "notes": plan.notes,
        "segments": {
            "total": len(segments),
            "rendered_now": stats.get("rendered", 0),
            "cached": stats.get("cached", 0),
            "duplicate": stats.get("duplicate", 0),
            "failed": sum(1 for s in segments if s.status == "failed"),
            "failures": stats.get("failures", []),
            "routes": dict(Counter(s.route for s in segments)),
        },
        "duration_ms": audio_ms,
        "speech_ms": synth_ms,
        "synthesis": {
            "workers": stats.get("workers", 0),
            "elapsed_ms": elapsed,
            # RTF = synthesis time ÷ audio duration, per worker (NFR-05).
            "rtf": round(elapsed / own_ms, 4) if own_ms else None,
            "wall_s_this_run": stats.get("wall_s", 0.0),
        },
        # The GPU stage of the expressive tier: VC of the backend's audio and foreign-word
        # segments (§6.6.6); None on routes without one.
        "polish": {
            "backend": plan.route.polish or plan.route.foreign,
            "workers": polish_stats.get("workers", 0),
            "device": polish_stats.get("device"),
            "segments": len(gpu),
            "polished": sum(1 for s in segments if s.hash in sources),
            "foreign": sum(
                1 for s in segments if plan.foreign is not None and s.route == plan.foreign.name
            ),
            "elapsed_ms": gpu_elapsed,
            "rtf": round(gpu_elapsed / gpu_ms, 4) if gpu_ms else None,
            "wall_s_this_run": polish_stats.get("wall_s", 0.0),
        }
        if plan.route.polish or plan.route.foreign
        else None,
        # Whole-run wall time ÷ audio duration (stress, QA and encoding included); set by
        # `synthesize` once the run is over.
        "rtf_wall": None,
        "chapters": [
            {"chapter": c, "title": titles.get(c, ""), "duration_ms": ms}
            for c, ms in sorted(chapters.items())
        ],
        "split": split.summary(),
        "files": [f.name for f in files],
        "parts": [
            {"file": f.name, "title": p.title, "duration_ms": p.duration_ms}
            for f, p in zip(files, split.parts, strict=True)
        ],
        "normalization": {"uncertain": uncertain},
        # FR-24: every foreign-script span and how it was read.
        "foreign_spans": [
            {"segment": seg.id, **span.model_dump()} for seg in segments for span in seg.spans
        ],
        "warnings": warnings,
    }
