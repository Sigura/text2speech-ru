# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added

- `--events` on `convert`, `synthesize`, `run`, `preview` and `translate`: JSON lines on
  stdout with progress, stages, warnings, results and errors, for programs that drive
  the CLI (SPEC 5.1).
- `--deepseek-key` (or `T2A_DEEPSEEK_KEY`) on `translate`, `ru2en`, `en2ru`, `run`,
  `synthesize` and `preview`: translation and Russian stress marks use the DeepSeek API
  first, the offline models redo what fails or everything when the API fails; no key,
  no network (ADR-0013, SPEC 5.2).
- DeepSeek V4 models (`deepseek-chat` was retired): `deepseek-v4-pro` translates,
  `deepseek-flash` marks stress, both without thinking (SPEC 5.3).
- `text2audio fix`: runs the commands that resolve what `doctor` reports (missing
  `espeak-ng`/`ffmpeg` via apt, a missing language pack, worker environments, model
  files), then `doctor` again; `doctor` now checks the language packs (SPEC 5.4).

### Changed

- The whole-book M4B is no longer written by default: pass `--m4b` to `run` or
  `synthesize` (or put `m4b` in `[output] formats`) (SPEC 5.6).
- NLLB-200 3.3B runs on a GPU only: on CPU a book takes hours, and ru→en has Opus-MT
  for that (SPEC 5.3).

### Fixed

- Generated covers: the SD WebUI could not load the `openai/clip-vit-large-patch14`
  tokenizer offline; it is now pinned in `models.lock` and served from the model store
  (SPEC 5.4).
- The Encode bar reached 100 % while the M4B was still being normalized and written, so
  the book looked finished; it now counts the M4B pieces and the mux, and says
  "writing <book>.m4b — do not move or stop until it is done" (SPEC 5.4).
- CUDA out of memory on a shared GPU (another job's memory grew after the probe): the
  cover generator now takes the GPU with the most free memory and retries once on
  another card; plugin workers move once to the roomiest other GPU; the error names
  the processes holding the card (SPEC 5.5).

## [1.0.0] - 2026-11-07

### Added

- Project specification ([SPEC.md](SPEC.md)), approved for milestone M0.
- README, CONTRIBUTING, CLAUDE.md, architecture decision records 0001–0007 and the
  language-pack guide.
- ADR-0008: Russian is the first language (M2), English second (M4); SPEC.md 1.2-M0.
- M0 scaffold: `text2audio` CLI and Python API with `doctor`, `resources`, `plugins`,
  `models list/verify/pull`, `version` (other commands report their milestone).
- Plugin discovery via entry points for every pipeline stage and covers.
- Model store with `models.lock` (pinned revision + SHA-256) and `models pull`.
- Offline contract: HF offline flags and caches redirected into the model store;
  socket-free test suite and `scripts/test-offline.sh`.
- Backend worker protocol 1 (NDJSON over stdin/stdout) with crash restart, and a
  `sine` dummy backend.
- Resource planning: usable CPU/RAM/GPU within affinity, cgroup and
  `CUDA_VISIBLE_DEVICES` limits; worker slots from free VRAM with NUMA-pinned CPUs.
- ADR-0009 and SPEC.md 1.3-M0: covers (embedded → local Stable Diffusion WebUI →
  typographic) and the loopback-only local-service exception.
- SPEC.md: the editable `<book>.md` lives next to the audio; the original input is
  copied into `_work/` for `convert --reconvert`; `.md` input accepted.
- `install.sh`: uv environment, system tool check, every pinned weight for the chosen
  languages/tiers, `doctor`.
- `models.lock` supports `url` assets (content-addressed) and pins the Russian
  assets found by the `ru-smoke` spike (Silero v5.6, Piper irina, RUAccent, GigaAM-v3).
- `spikes/ru-smoke`: offline Russian smoke test and findings.
- `text2audio convert` (M1, FR-01–03, FR-05, FR-08, FR-21): FB2 / `.fb2.zip` → book
  folder with the editable `<book>.md`, `_work/source.*`, `book.converted.md`,
  `metadata.json` and the embedded cover; detection by content; resume, name clashes,
  batch folders, `--reconvert` that never overwrites an edited `<book>.md`. Library
  banners outside the FB2 schema are dropped, `* * *` becomes a scene break, a lone
  wrapper section is unwrapped. Safe input: defusedxml, ZIP limits.
- TXT and `.md` input (M1): encoding detection (UTF-8/16, cp1251, KOI8-R), three
  paragraph layouts (blank lines, lib.ru indents, line per paragraph), headings from
  the language pack, contents lists skipped, heading confidence in `metadata.json`;
  `.md` kept verbatim; `convert --lang`. First language pack `plugins/lang-ru`
  (text structure only; installed with the core via the `langs` dependency group).
- EPUB 2/3 input (M1): chapters from the nav document or NCX (levels by depth, in-text
  duplicates folded), XHTML headings otherwise; footnotes from `epub:type` semantics
  and EPUB 2 numbered links (back-links ignored, notes never read in place);
  epigraphs, poems, OPF metadata (series via `belongs-to-collection` or calibre,
  ISBN, translators) and cover; empty headings dropped.
- PDF input (M1): pymupdf4llm 1.28.2 with its bundled layout model (chosen by the
  `spikes/pdf-readers` benchmark), then clean-up: paragraphs and words split by page
  breaks re-joined, page numbers and repeated running headers dropped, plain headings
  with chapters at `##`; scanned and password-protected PDFs refused. A Markdown →
  Document parser (markdown-it-py) feeds the PDF output through the same writer.
- Segment manifest `_work/segments.jsonl` (M1, §6.4.2) on every conversion, always
  from the current (possibly edited) `<book>.md`: title, headings, prose chunked at
  sentence boundaries (≤ 300 characters), quotes, poem stanzas, footnotes at the end
  of their chapter, default pauses. Rule-based sentence splitter (dialogue remarks,
  initials and the language pack's abbreviations stay inside a sentence) instead of
  pySBD, which split Russian dialogue wrongly.
- SPEC.md 1.7-M1: readers as built (§6.3), defusedxml without lxml (§6.12), PDF
  default reader, rule-based sentence splitting (§6.5), `ru` pack from M1; README
  usage for `convert`; `spikes/pdf-readers` benchmark.
- `spikes/ru-polish`: two-stage synthesis spike (enhancement, Chatterbox VC, Chatterbox
  Multilingual TTS) and Russian text with English terms; SPEC.md 1.5-M0 records the
  hybrid Russian T1 pipeline, 1.6-M0 adds FR-24 (foreign-script spans) and the `xenia`
  narrator voice.
- CI (lint, format, types, tests, strict offline job, requirements freshness) and
  pre-commit hooks.
- `environment.yaml` (conda) and `requirements.txt` / `requirements-dev.txt` (pip),
  exported from `uv.lock` by `scripts/export-requirements.sh`.
- M2 step 1 — first audiobook on CPU: `text2audio run` / `synthesize` turn a Russian
  book into MP3s (`report.json`, playlist); `envs sync` / `envs list`.
- `ru` normalization: numbers with case and gender agreement, years, centuries, Roman
  numerals after names and chapter words, dates, times, percentages, currency, units,
  ranges, abbreviations, initials, acronyms (test set of > 300 cases, FR-11); pack
  lexicon (FR-13 levels: pack → user → book).
- Plugins `g2p-ruaccent` (stress + ё, kept offline) and `backend-silero` (`xenia`,
  48 kHz, CPU), each in its own uv environment; stdlib worker runtime with a network
  guard; `Worker` client for components; ADR-0010.
- Audio assembly: edge trimming, generated pauses, split plan (§6.8.1), two-pass
  loudness (−19 LUFS, −3 dBTP), MP3 64 kbps with ID3v2.3 tags, cover and chapters.
- Incremental re-render by segment hash and resume from the render journal (FR-08,
  FR-10); unchanged output files are not re-encoded.
- `doctor` reports plugin environments; `install.sh` creates them.
- Terminal progress for `run` / `synthesize` (FR-17): a plan header, one line per finished
  stage, a live bar with rate and ETA on a terminal (`rich`, stderr only).
- `run` / `synthesize` progress (FR-17): book header and route, one ✓ line per
  finished stage (convert, normalize, stress, synthesize, encode) with counts, cached
  items and time; a live bar for the running stage with rate, ETA, audio rendered
  and × realtime, and a "loading voices" note while workers start. Plain stage lines
  without a terminal; segment failures shown as they happen; Ctrl-C exits 130 with a
  resume hint.
- M2 step 2 — QA gate (§6.9, FR-12): every rendered segment is transcribed by the
  language's QA ASR (plugin `asr-gigaam`: GigaAM-v3 `rnnt`, own environment, GPU when one
  has free VRAM, else CPU), compared with the normalized text (fails only when both WER
  and CER are above their thresholds, so differently spelled names pass) and checked for speaking rate, clipping, long silences and silence; failures are rendered
  again (Silero: own stress on attempt 2), the best attempt is kept, the rest flagged
  in `report.json`, exit code 4. `--qa on|off|sample=N%`; results journaled, so QA
  resumes too.
- Subtitles: a `.srt` with the book text next to every MP3, timed from the assembly
  (`output.subtitles`).
- `report.md`: readable summary next to `report.json` (files, QA flags with what ASR
  heard, time per stage, warnings).
- `report.json`: time per stage (`timings_s`), whole-run `rtf_wall`, `cached` vs
  `duplicate` segments, per-part titles and durations.
- Test fixtures: the `sine` backend injects faults (`T2A_SINE_FAULT`) and has a
  `sine-echo` ASR; a kill-and-restart resume test; `tests/e2e/test_novel.py::test_t0`
  renders the full «Капитанская дочка» (`tests/fixtures/fetch_novel.py`) on 4 cores.
- M2 step 3a — Latin-script words in Russian text (FR-24): the core tags foreign-script
  spans; the `ru` pack fixes Latin look-alike letters in Cyrillic words, reads brands
  and terms from the lexicon (Russian endings after `'` or `-` attach: `iPhone'а`),
  spells acronyms (`HTTP` → «эйчтитипи́») and transliterates the rest through
  `espeak-ng` English IPA. Every span and how it was read is listed in `report.json`
  (`foreign_spans`) and `report.md`; segments carry `spans` in `segments.jsonl`
  (golden manifests regenerated). The QA gate does not score acronym or transliterated
  readings that GigaAM did not write at all and lists them as `unverified`.
- M2 step 3b — Russian T1 hybrid (§6.6.6): plugin `backend-chatterbox` (Chatterbox
  Multilingual TTS and VC in one worker, own environment, weights in `models.lock`);
  `ru` expressive route Silero → Chatterbox VC into the `xenia` reference, Chatterbox
  TTS for segments with transliterated words (read in Latin script). Fast-tier audio is
  reused as VC source; new `polish` stage on a GPU pool; QA retries polish again, then
  keep the unpolished source (`qa.unpolished`); `report.json` `polish`, `report.md`
  line. `[lang.<code>] polish.<tier>` / `foreign.<tier>` overrides. Test fixture
  `sine-polish`; `tests/e2e/test_novel.py::test_t1`.
- SPEC 1.13-M2: T1 `ru` measured on the full novel (`rtf_wall` 0.21, 0.5 % flagged,
  §9); the owner's QA limit of 100 segments per run and batches of ≤ 100 is recorded
  as proposed (§6.9).
- M2 step 4a — the `ru` pack restores compound hyphens lost at PDF line ends
  («понастоящему» → «по-настоящему», «ктото» → «кто-то») for words pymorphy3 does not
  know (SPEC 1.14-M2).
- M2 step 4b — QA limit (§6.9): at most 100 segments checked per run (`[qa]
  max_segments`, `--qa-max`), the first in hash order; polish and QA run in batches of
  ≤ 100 (`[qa] batch`) on worker pools kept loaded across batches; `report.json`
  `qa.sample` / `qa.max_segments`. The novel tests assert `checked == min(100, total)`
  (SPEC 1.15-M2).
- M2 step 4c — covers (§6.8.2): typographic covers (Pillow, bundled DejaVu Serif);
  plugin `cover-sd-webui` starts its own Stable Diffusion WebUI on 127.0.0.1 with a
  private data dir on the first GPU with enough free VRAM; plugin `mt-opus` (Opus-MT
  ru→en, pinned in `models.lock`) translates title and description for the prompt;
  title colour by contrast; covers cached by key; `[cover]` / `[cover.sd]` config;
  `doctor` reports the cover route; new plugin group `translators` (SPEC 1.16-M2).
- M2 step 4d — `text2audio preview <book> [--chapter N] [--seconds 30]` (API
  `api.preview`): a short MP3 of a chapter's opening in `_work/preview/`, no QA; its
  segments are reused by `run` (SPEC 1.17-M2).
- M2 step 4c+ — small embedded covers (< 800 px) are repainted with img2img from
  WD14-tagger tags (plugin `tagger-wd14`, ONNX, pinned in `models.lock`; group
  `taggers`); embedded placeholders under 64 px are replaced (SPEC 1.18-M2).
- M2 step 4e — language-pack template `templates/lang/` and `scripts/new_lang.py`
  (standard library, no cookiecutter); `docs/adding-a-language.md` updated
  (SPEC 1.19-M2).
- M2 step 4f — benchmark spike `spikes/ru-bench/`: Silero and the hybrid against
  Qwen3-TTS, ESpeech-TTS and XTTS-v2 (GigaAM WER/CER, RTF on T1 and T0, VRAM, text
  metrics) and a blind listening page ([findings](spikes/ru-bench/FINDINGS.md)); all
  systems pass the WER floor, T0 stays Silero, and the T1 winner is decided by the
  owner's listening test. ADR-0007: "quality" means TTS quality judged by listening
  (SPEC 1.20-M2).
- M2 step 4f — benchmark decided by the owner's blind listening: T1 stays the
  hybrid (preferred to Silero, XTTS-v2 and ESpeech, tied with Qwen3-TTS); ESpeech and
  XTTS-v2 dropped; Qwen3-TTS kept as an M3 candidate for dialogue and expressive
  segments (SPEC 1.21-M2).
- M2 step 5 — an M4B of the whole book next to the MP3s, on by default: AAC-LC
  64 kbps mono, one chapter per MP3, cover and tags; `[output] formats = ["mp3"]`
  turns it off; re-encoded only when it changes (FR-09, SPEC 1.22-M2).
- M2 closed against every SPEC §11 exit criterion; README status, TODO carry-overs
  for M3; `voices` now planned for M3 (SPEC 2.0-M3).
- M3 step 0 — `envs sync` accepts plugin names (`silero`) as well as environment
  names and rejects unknown ones with exit code 1 instead of doing nothing;
  `report.json` counts segments per route (`segments.routes`) and splits the GPU
  stage into `polish.polished` (VC) and `polish.foreign`; spans read in their own
  script by the foreign backend are labelled `foreign`, not `transliterated`; the
  full-novel fixture reads «pour être» (a Latin-1 byte in lib.ru's KOI8-R text).
  Owner's decisions: M3 scope, dialogue voice = narrator `xenia`, RUAccent stays
  after the stress listening (SPEC 2.1-M3). `spikes/dialogue-voice`: voice samples.
- M3 step 1 — `segments.jsonl` records each boundary's pause type (`pause`); the
  language profile overrides pause lengths by type, and an unknown type is an error;
  new pauses after a poem stanza (900 ms) and after a blockquote or epigraph
  (1000 ms); the split plan reads paragraph ends from the type. The segment hash
  covers the voice role and emotion when they are set (SPEC 2.2-M3).
- Every audio file starts with 1.5 s of silence instead of 0.3 s (owner: players
  start late) — book parts, M4B, previews and sample clips (SPEC 2.3-M3).
- M3 step 2 — dialogue paragraphs (dash convention) are split into dialogue lines
  and the author's remarks, read in the narrator voice with a 200 ms `remark` pause
  between them; `LanguageProfile.dialogue` and `remark_words`; the `ru` pack turns it
  on with its verbs of speech (SPEC 2.4-M3). Golden manifests regenerated.
- M3 step 3 — `<!-- t2a: … -->` directives in `book.md` (E3): `voice=`, `pause=`,
  `rate=`, `emotion=`/`intensity=`, `skip`, `reset`; block scope until `reset`, inline
  for the containing sentence; `rate` is applied at assembly (FFmpeg `atempo`) on
  every backend; unknown keys, unknown voices and ignored emotions are report
  warnings. New manifest field `rate` (SPEC 2.5-M3); golden manifests regenerated.
- M3 step 4 — `text2audio config show <book> [--lang] [--tier]`: the effective
  settings as TOML with the source of each value (core, profile, metadata, user,
  book, CLI); `text2audio voices [--lang]`: voice roles per language pack and voices
  per backend. `convert` writes the commented view to a new book's
  `_work/text2audio.toml` (SPEC 2.6-M3).
- M3 step 5 — `[synthesis] expression = "E0"` (no dialogue split, three pause
  lengths); `scripts/listen_ab.py` builds blind A/B pairs (E1 vs E0, T1 vs T0 on
  narration) from the full novel within 100 segments per call and scores the answers
  (≥ 60 % rule); `preview` rendering split into `render_selection` / `write_clip`
  (SPEC 2.7-M3).
- M3 step 6 — E2 deferred and documented (SPEC 2.8-M3, §6.7); `expression = "E2"`
  is now a configuration error instead of silently acting as E1.
- M3 step 5 result: E1 preferred in 61 % of decided blind pairs, stays the default.
- M3 step 7 — `spikes/qwen3-dialogue`: Qwen3-TTS vs the T1 hybrid on dialogue lines;
  the hybrid won every decided pair, Qwen3-TTS is not integrated (SPEC 2.9-M3).
- M3 step 8a — `ru` numbers agree with transitive verbs and accusative nouns,
  named days after «завтра», sentence-final «и т. д.» / «до н. э.» keep the dot
  (SPEC 2.10-M3).
- M3 step 8b — `ru` pack lexicon: Пугачёв, Гринёв, Зурин, Нижнеозёрная, «небо»,
  «уже», «кругом»; lexicon replacements keep a capital and skip author-stressed
  words (SPEC 2.11-M3).
- M3 step 8c — novel fixture script: no stray `"` at paragraph ends (SPEC 2.12-M3);
  it follows the charset lib.ru sends, with the same pin (SPEC 2.13-M3).
- M3 step 5 result: `LanguageProfile.default_tier`; `ru` defaults to the fast tier on
  every machine after T1 won 27 % of decided blind pairs (SPEC 2.14-M3).
- M3 closed against every SPEC §11 exit criterion; end-to-end test that dialogue
  renders at its own pitch; TODO carry-overs for M4 (SPEC 3.0-M4).
- M4 step 0 — `plugins/lang-en` generated from the template and registered (SPEC 3.1-M4).
- M4 step 1 — `en` headings, front matter and abbreviations; FB2, TXT and Markdown
  fixtures with goldens (SPEC 3.2-M4).
- M4 step 2 — `en` normalization by rules, 324-case test set (SPEC 3.3-M4).
- M4 step 3 — quote dialogue for `en`, attribution read by the narrator (SPEC 3.4-M4).
- M4 steps 4–6 — `asr-whisper` (faster-whisper QA), `backend-kokoro` (fast tier),
  Chatterbox for `en` (expressive tier); an English book passes the QA gate on both
  tiers (SPEC 3.5-M4).
- M4 step 7 — `en` benchmark spike (`spikes/en-bench/`): Kokoro, Chatterbox and
  IndexTTS-2 on 100 segments of a Project Gutenberg novel
  (`tests/fixtures/fetch_novel_en.py`) (SPEC 3.6-M4).
- M4 step 8 — `en` voices chosen by ear (narrator `af_nicole`, dialogue `am_michael`),
  fast tier by default after the blind test, QA rate floor 7 letters/s;
  `scripts/listen_ab.py --lang` (SPEC 3.7-M4).
- M4 closed: English e2e and `config show` tests, quote-dialogue pitch test; the language
  guide is final (SPEC 4.0-M5).
- `text2audio translate <book folder or .md> [--to en] [--from ru] [-o file]` (alias
  `ru2en`): the Markdown in English through the language's translator (Opus-MT for
  `ru`), offline, structure, footnotes and directives kept; `text2audio cover <book
  folder>… [--mode …]` chooses a cover again without re-conversion (SPEC 4.9-M5).
- The translator runs on a GPU when one has room, else on CPU: a whole novel in 1 min
  14 s instead of 72 min (SPEC 4.11-M5).
- en→ru book translation (`translate --to ru`, `en2ru`): Tower-Plus-9B (the owner's
  choice by blind reading; Seed-X-PPO-7B when it has no room) by paragraph, checked,
  with NLLB-200 3.3B by sentence for failed pieces; Latin abbreviations kept;
  resumable; weights via `models pull --feature translate` (ADR-0011, SPEC 4.14–4.15-M5).
- ru→en book translation (`translate --to en`, `ru2en`): Seed-X-PPO-7B by paragraph,
  NLLB-200 3.3B fallback, Opus-MT where those are not installed; uninstalled or
  device-less translators are skipped with a warning; cover prompts use the lightest
  (SPEC 4.16-M5).
- `text2audio revoice <book, .md, audio or video>`: re-voice English in Russian.
  - Books chain `translate` and `run`.
  - Audio comes out in the same format.
  - Video keeps its picture and gets a Russian track timed to the original (at most
    1.3× faster), plus `.srt` subtitles.
  - Whisper has a new `timed` op that returns word times (ADR-0012, SPEC 4.17-M5).
- `text2audio bundle export` / `bundle import` and `./install.sh --bundle`: install on a
  machine with no network from one archive with the models, the Python packages of the
  environments they need, CPython and uv; `scripts/test-bundle.sh` checks the round
  trip with networking blocked (FR-16, SPEC 4.19-M5).
- `text2audio doctor --lang --tier` checks only the models installed for them.
- PDFs are read in a child process that is stopped after 5000 s (§6.12); tests for
  hostile EPUBs, ZIP limits and forged headers, and a source check that weights load
  safely (`tests/test_model_loading.py`); `scripts/audit.sh` runs pip-audit over the
  main and every plugin env lock (SPEC 4.20-M5).
- Definition of Done review (SPEC 4.21-M5): the e2e runs check MP3 tags, the cover and
  M4B chapters; `tests/test_zero_config_audio.py` renders a book per language with no
  configuration; the ru and en packs are checked to use different components; README
  section on voices and expression levels.

### Changed

- Voice cloning needs no consent flag: `--i-have-consent` is dropped from the spec at the owner's decision (personal use; SPEC 4.18-M5).
- README rewritten as a solution description with usage examples, open questions and
  a TODO list; Russian narrator voice defaults to female.
- README keeps the solution description, installation, usage and open questions; the
  roadmap checklist and improvement ideas moved to `TODO.md`.
- QA gate ASR model and WER threshold come from the language profile (SPEC.md §6.9).
- SPEC.md 1.8-M2: rutextnorm rejected, lexicon before normalization, plugin worker
  environments, manifest fields and journals, grouping in the split plan, CPU-only
  Silero and a default cap of 8 workers.
- `segments.jsonl` records each heading's level (golden manifests regenerated).
- Output parts are encoded in parallel (two-pass loudnorm is single-threaded): Banks
  "Выбор оружия" (9 h, 18 files) assembles in 3 m 41 s instead of ~23 min; stress runs
  on up to 8 RUAccent workers.
- SPEC.md 4.1-M5: the novel e2e tests render an excerpt of at most 100 segments (every
  chapter heading with its first paragraphs) instead of the whole book; T0 there has no
  core or memory limit (still no GPU).
- `en` normalization: *St.* after a comma reads Saint, pre-decimal shillings and pence
  are read, an abbreviation's dot ends the sentence before a closing quote, and a
  Roman numeral opening a heading is read as a number.
- Tier routes take an optional `short` backend: headings and pieces under 15 letters
  skip the cloned backend (`en` expressive → Kokoro, `ru` expressive → unpolished
  Silero); SPEC.md 4.3-M5.
- `en` QA: faster-whisper no longer suppresses digit tokens (it dropped spoken
  numbers such as «Three.» in headings); `QaProfile.normalize_heard` runs the pack's
  normalizer on the transcript before WER. An explicit `max_workers` / `--workers` is
  the worker count, without the one-per-25-segments floor; SPEC.md 4.4-M5.
- CPU worker slots spread over NUMA nodes (8 Kokoro workers packed on CPUs 0–31 ran
  2.6× slower each); SPEC.md 4.5-M5.
- The `short` route renders alongside the tier backend when their devices differ
  (Kokoro on CPU beside Chatterbox on GPU): `en` T1 novel excerpt `rtf_wall` 0.528 →
  0.49; SPEC.md 4.6-M5.
- The M4B is loudness-normalized in up to 8 pieces in parallel and streamed to one AAC
  encoder (10 min of audio: 36.8 s → 15.8 s); SPEC.md 4.7-M5.
- `ru` reads quoted speech outside dash paragraphs as dialogue (`«…», — сказал он`,
  `"Кто там?" спросила`); titles and terms in quotes stay narration; SPEC.md 4.8-M5.
- Worker counts follow resources and work instead of fixed caps of 8: CPU stages plan
  within a third of the usable CPUs (at least 4), assembly runs one FFmpeg job per CPU of
  that budget (9 h book: parts 7 min 32 s → 3 min 44 s); SPEC.md 4.12-M5.

### Fixed

- `install.sh --lang ru` ended with a failing `doctor`, which checked the models of
  every language; it also ran a stray `pip install -r requirements.txt` outside uv.
- `en` normalization read an amount followed by a comma, such as «$5.20, and», as
  «five dollars.20»: the money rule backed off to the whole units.
- `en` QA: a lowercase transcript (`on march 5th 1984 mr smith`) is normalized like
  the book text, so Chatterbox's correct reading no longer fails the T1 gate; SPEC.md
  4.10-M5.
