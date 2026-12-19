# Voice Recipes (`recipe/`)

A **voice recipe** defines one narrator: the TTS engine and its pinned model
weights, the reference voice, the performance styles, and the annotation
contract that turns the author's intent into delivery. Its scope runs from
the author's intent to narrator execution — the things that make great
narration happen — and then it plugs into the rest of the pipeline.

In this repo a recipe is also a Docker image: the TTS worker runs it as the
narration stage of a convert job — book package mounted read-only at `/input`,
audiobook package written to `/output`. The container executes the whole
convert flow, but only the narration layer is recipe-specific. The ACX
mastering chain and the retail packaging it runs are pipeline-standard
components, identical across recipes; they ride along in the recipe image
because the convert stage is fully containerized (see the Recipe scope
section below).

Two recipes ship today, plus the shared library every recipe image carries:

| Directory | What it is | Stack |
|---|---|---|
| [`michael-cosyvoice/`](michael-cosyvoice/) | CosyVoice 3 recipe (`FunAudioLLM/Fun-CosyVoice3-0.5B-2512`, Apache-2.0), reference voice Grover Gardner | `cosyvoice3` |
| [`ggardner-indextts/`](ggardner-indextts/) | IndexTTS-2.5 recipe (`IndexTeam/IndexTTS-2.5`, bilibili Model Use License) | `indextts2.5` |
| [`common/`](common/) | Engine-neutral library (annotation, text, audio, packaging) shipped into every recipe image — not a recipe itself | — |

This README is written for both humans and agents. It explains what a recipe
is, why the pipeline is organized around them, and the narration-industry
terms needed to create a recipe that performs like a human-class narrator
instead of a flat text-to-speech read.

The goal every recipe serves is **reproducing the author's intent**: the
audiobook must sound like the author reading their own work aloud — their
words, their intent, their pronunciations. That is the operator's locked
principle "the narration is the author's reading" (docs/explanation/PRINCIPLES.md,
wording locked 2026-11-19), and it cuts both ways: a recipe may never change
what is read, and it may never deliver a flat read that loses how the author
meant it. The recipe's scope is exactly the gap between those two duties —
author's intent to narrator execution.

## Recipe scope: intent to narrator execution

The concept is deliberately narrow. What makes a recipe a recipe is the
narration; the delivery machinery around it belongs to the pipeline.

| Recipe-specific (the narration) | Pipeline-standard (the delivery — not recipe identity) |
|---|---|
| The engine + pinned model weights (`model:`, the Dockerfile) | The ACX mastering chain (`mastering-chain.yaml` — identical in both shipped recipes) |
| The reference voice (`voices/`, `tts.voice`) | Retail packaging (`packaging.yaml` — per docs/reference/audiobook-package.md) |
| Performance styles (`styles/`, `recipe.yaml styles:`) | M4B/MP3 container parameters, chapter marker styles |
| The annotation contract (`engine/capabilities.yaml`) | Opening/closing credits, retail sample |
| TTS performance knobs: pacing, emotion channels, priming, seed | QC thresholds and `qc-report.json` |

The boundary is what makes the plug work: swapping an engine or a voice means
writing a new recipe, while the delivery standard changes once at the
pipeline level and applies to every recipe at the same time. The recipe hands
the pipeline narration that can pass the pipeline's own gates.

## Where a recipe sits in the pipeline

The pipeline has two job types:

1. **Prep** (CPU): a PDF/EPUB becomes a voice-agnostic **book package** —
   clean EPUB, narrator script, page ledger, cover art, metadata, LLM analysis.
   Nothing in the book package knows about voices or engines.
2. **Convert** (GPU): the recipe takes over. The TTS worker claims the convert
   job, runs the recipe's Docker image, and the recipe turns the book package
   into the finished audiobook package.

The convert job names a recipe (its Docker image) and a
**performance style**, which the coordinator validates against the recipe's
declared styles before queueing. If the job carries no image, the worker falls
back to `default_recipe_image` / `DEFAULT_RECIPE_IMAGE`, finally
`audiobook-recipe-michael-cosyvoice:local`.

Contract between the TTS worker and the recipe container:

- The book package is mounted read-only at `/input`; the recipe writes the
  audiobook package to `/output`.
- When the node provides a model cache, it is mounted at `/models` and
  `HF_HOME=/models/huggingface`, so engine weights download once per node,
  not once per job.
- **GPU is mandatory.** A TTS recipe launch without a GPU device request is a
  configuration error that fails loudly (GPU-or-fail, #103) — it never
  silently renders CPU-only.
- Environment passed in: `RECIPE_VERSION`, `PERFORMANCE_STYLE` (defaults to
  `neutral`), `COVER_ART=/input/cover.jpg`, and the `LLM_*` variables when the
  node runs an annotation LLM.

Inside the container, `run.py` runs four stages in order:

1. **LLM annotation** — optional; active when `LLM_BASE_URL` and `LLM_MODEL`
   are set. An LLM performance-director reads each chunk of the clean script
   and returns cues (declared inline tags, a delivery direction) per the
   engine's declared contract.
2. **TTS generation** — zero-shot voice cloning from the recipe's reference
   clip, one chunk per call, chapters in parallel and chunks serial inside a
   chapter.
3. **Mastering** — the pipeline-standard ACX chain (loudnorm, resample,
   mono; identical across recipes), measured and gated by QC thresholds.
4. **Packaging** — the pipeline-standard retail package: M4B assembly,
   per-chapter MP3s, credits, retail sample, metadata, QC report.

Output layout under `/output` (the pipeline's standard audiobook package):
`m4b/audiobook.m4b`, `mp3/chapter-NNN.mp3` with `opening-credits.mp3`,
`closing-credits.mp3`, `retail-sample.mp3`, `metadata.json`, `qc-report.json`.

That is the whole plug: the pipeline hands the recipe a voice-agnostic book
package and a performance style; the recipe hands back narration that passes
the pipeline's delivery gates.

## Why recipes matter

1. **The recipe is the pluggable voice layer.** Prep is voice-agnostic on
   purpose (ADR-004, voice-agnostic prep): the narrator script carries no
   voice- or engine-specific markup. Everything voice-specific — engine,
   weights, styles, chunking, performance knobs — lives inside the recipe.
   Swapping or adding an engine means adding a recipe, not touching prep.
2. **Reproducibility.** Every take-defining choice is pinned inside the
   recipe: the model revision (downloaded via `snapshot_download` at a pinned
   SHA), the Docker image, the chunk size, the performance knobs, and a fixed
   seed that is re-applied before every inference call (an advancing RNG
   rotates the sampled speaker mid-take). The goal stated in the schema doc:
   any worker meeting `min_hardware` produces identical output for the same
   input + recipe.
3. **Fidelity to the author's words.** The recipe must not change what is
   read. "Not one of the author's words can be changed. Not one." The clean
   script is the single text authority; annotations are metadata keyed by
   segment ID, never a second copy of the text; each LLM-returned chunk is
   validated word-exact against the source and rejected and retried on
   mismatch; undeclared markup is dropped and counted, never spoken.
4. **Reproducing the author's intent.** Reading the right words is only half
   the contract. The recipe's whole performance apparatus — style prompts,
   the annotation contract's cues, pacing and pronunciation — exists to
   deliver the words *as the author meant them*, so the audiobook sounds like
   the author reading their own work aloud. Intent is served through
   delivery alone: cues never reach the EPUB, and anything that would change
   the spoken text belongs to prep, never to the recipe. This is the
   enforced form of the operator's principles: *accurate narration is the
   end goal*, and *the narration is the author's reading*.
5. **Retail-grade output, via the pipeline's standard.** A recipe does not
   end at "audio exists," but the delivery bar is not the recipe's to invent:
   it masters to the ACX spec and packages the standard audiobook package
   (M4B for playback, per-chapter CBR MP3 for platform submission, credits,
   retail sample, QC report) with the same chain every other recipe uses —
   distribution-ready, not a raw render.

## Anatomy of a recipe (as-built)

```
recipe/<name>/
├── recipe.yaml              ← Recipe manifest: stack, min_hardware, pinned model,
│                              engine paths, styles, tts, mastering, packaging, image
├── run.py                   ← Container entry point: annotation → TTS → mastering → packaging
├── requirements.txt         ← Pinned engine dependencies (torch is installed in the image)
├── voices/                  ← Reference voice clip(s) + verbatim transcript(s)
│   ├── <voice>.wav
│   └── <voice>.wav.transcript.txt
├── engine/                  ← RECIPE-SPECIFIC: engine capabilities + the annotation contract
│   ├── capabilities.yaml
│   ├── markup-examples.md
│   └── annotation-prompt.j2
├── styles/                  ← RECIPE-SPECIFIC: performance style prompts (one .j2 per style)
├── mastering-chain.yaml     ← PIPELINE-STANDARD: ACX chain, identical across recipes
├── packaging.yaml           ← PIPELINE-STANDARD: retail packaging (audiobook-package spec)
├── tests/                   ← Pure-helper unit tests (no engine install required)
└── image                    ← Built from deploy/recipe-<name>.Dockerfile
```

`recipe.yaml` top-level blocks:

| Block | Declares |
|---|---|
| `name` / `version` / `stack` | Recipe identity, semantic version, TTS engine identifier |
| `min_hardware` | `gpu`, `vram_gb`, `ram_gb`, `disk_gb` the node must meet |
| `model` | HuggingFace repo, pinned revision, exact files to download |
| `engine` | Paths to capabilities, markup examples, annotation prompt; chunk strategy |
| `styles` | Named performance styles (name, description, prompt template) |
| `tts` | Sample rate, voice clip, seed, chunk size, seam overlap, pacing and emotion knobs, engine flags |
| `mastering` | Pipeline-standard delivery block: target loudness, peak ceiling, noise floor, room tone |
| `packaging` | Pipeline-standard delivery block: formats, codecs, chapter marker style, metadata, cover art |
| `image` | Image name/tag and the `deploy/` Dockerfile that builds it |

The narration blocks (`model`, `engine`, `styles`, `tts`) are the recipe;
`mastering` and `packaging` are the pipeline-standard delivery blocks —
inherited from the pipeline's spec, not authored per recipe.

Field-by-field tables for the schema live in
[docs/reference/voice-recipe.md](../docs/reference/voice-recipe.md);
that doc is the schema reference, this README describes the as-built.

## The shared library: `recipe/common/`

Every recipe image ships `recipe/common` at `/opt/recipe/common` (see the
`deploy/recipe-*.Dockerfile` lines: `COPY recipe/common /opt/recipe/common`,
`PYTHONPATH` includes `/opt/recipe`), so recipe code imports
`common.annotation` rather than keeping per-recipe copies. One behavior, one
definition:

1. `common/annotation.py` — builds the LLM annotation prompt **from the
   engine's declared capabilities** (`engine/capabilities.yaml` → the
   `annotation_contract` block, #112): engine vocabulary + markup examples +
   style prompt + previous chunk state + chunk text. The prompt is never
   hardcoded per recipe; swap engines and the prompt follows the declaration.
2. `common/annotate_exec.py` — the engine-neutral annotation execution loop:
   serial segments with state passing inside a chapter, chapters as emotional
   reset points, reject-and-retry per the declared contract, chapter
   parallelism bounded by the declared LLM seats.
3. `common/text.py` — engine-neutral text helpers (sentence-boundary chunking,
   word-exact validation of LLM output against the source).
4. `common/audio.py` — engine-neutral audio measurement, crossfade joins, and
   mastering (all knobs passed in; nothing here reads a recipe.yaml).
5. `common/pkg.py` — engine-neutral packaging: M4B container, chapter MP3s,
   the fixed output layout (`m4b/audiobook.m4b`, `mp3/`, credits, retail
   sample, `metadata.json`, `qc-report.json`).

On the scope boundary: `annotation.py`, `annotate_exec.py`, and `text.py`
serve the narration side; `audio.py` and `pkg.py` carry the
pipeline-standard delivery side — one mastering/packaging definition shared
by every recipe, which is exactly why it is not recipe-specific.

## Industry terms for a human-class narrator recipe

ACX — Amazon's audiobook distribution marketplace (Audible's submission path)
— publishes the audio submission requirements retail audiobooks must pass.
Those requirements are written for human narrators — ACX requires human
narration unless it authorizes otherwise — so the practical bar for a
synthetic narrator is a performance that stands with a competent human read:
one consistent voice for the whole book and human prosody. The terms below
are the working vocabulary for getting there; each is grounded in where it
lives in this repo. The narration terms are recipe scope; the delivery terms
(ACX, packaging) are the pipeline's bar, included as context.

### Reproducing the author's intent

| Term | Meaning | In the recipe |
|---|---|---|
| **the author's reading** | The operator's locked bar (docs/explanation/PRINCIPLES.md, principle 3): the audiobook must sound like the author reading their own work aloud — their words, their intent, their pronunciations. Intent is reproduced through delivery — style, prosody, pacing, pronunciation — never by editing what is read | The purpose of the whole performance layer below: styles and annotation cues steer delivery, and the clean script is never edited to chase it |

### The voice

| Term | Meaning | In the recipe |
|---|---|---|
| **zero-shot voice cloning** | Cloning a voice from a short reference recording, with no per-voice training run | Both recipes; `tts.voice` + engine cloning mode |
| **reference clip** | The short recording the engine clones timbre (and some delivery) from; engines are trained on ~3–10 s references | `voices/*.wav`; the active clip is `tts.voice` |
| **transcript** | The verbatim text of the reference clip. CosyVoice's zero-shot mode requires it; IndexTTS needs no transcript; keep one on file either way for provenance | `voices/*.wav.transcript.txt` |
| **timbre** | The voice's identity/color — who it sounds like. Distinct from *delivery* (how a line is read); CosyVoice: timbre comes from the reference clip and is not instruct-controllable | `engine/capabilities.yaml` cloning block |
| **performance style** | A named combination of tone, mood, register, and delivery instructions — the narrator's overall approach to the book | `styles/` + `recipe.yaml styles:`; the job's `performance_style` must be one of these names |
| **tone / mood / register / delivery** | Attitude toward the subject (serious, playful, ominous) / atmosphere (dark, light, tense) / formality and vocal quality (conversational, elevated, gravelly) / pacing, rhythm, emphasis | Style descriptions and `styles/*.j2` prompt text |
| **narrator** | The performing voice, credited as such in the retail metadata | `packaging.metadata.narrator` |

The shipped reference clips are expressive human readings of public-domain
text (Grover Gardner reading the introduction to Machiavelli's *The Prince*),
with the verbatim transcript stored beside the clip. That is the norm for new
recipes: a licensed or public-domain reference, transcript on file.

### The performance layer (annotation)

| Term | Meaning | In the recipe |
|---|---|---|
| **annotation** | The LLM performance-director pass: it reads clean script chunks and returns performance cues without touching the text | `engine/annotation-prompt.j2`, `common/annotation.py`, `common/annotate_exec.py` |
| **annotation contract** | The declared statement of what ONE engine can consume — inline tag vocabulary, direction channel, punctuation rules, retries — from which the annotation prompt is built (#112). Swap engines, the prompt follows the declaration | `engine/capabilities.yaml` → `annotation_contract` |
| **chunk** | The unit of TTS work: a sentence-boundary slice of a chapter (~300 characters per call in both recipes) | `tts.chunk_size`, `common/text.py chunk_text` |
| **inline tags** | Engine-native in-text tokens interpreted, not spoken (`[breath]`, `[laughter]` on CosyVoice). IndexTTS-2.5 has none — any bracket would be read aloud, so its contract declares an empty vocabulary and the prompt forbids brackets | `annotation_contract.inline_tags`; `engine/markup-examples.md` |
| **instruct channel** | Natural-language delivery direction attached to the synthesis call (CosyVoice `inference_instruct2`: `You are a helpful assistant. <direction><|endofprompt|>`). Trained on SHORT directions — CosyVoice allows ≤ 12 words, IndexTTS ≤ 8; long comma-spliced instructs leak into the narration | `annotation_contract.instruct_channel`; the style templates are the instruct text on CosyVoice |
| **emotion channels** | IndexTTS-2.5 steers expression through three disentangled-from-timbre channels: `emo_text` (short natural-language emotion phrase, translated by the bundled QwenEmotion 0.6B), `emo_vector` (8 floats: happy, angry, sad, afraid, disgusted, melancholic, surprised, calm), `emo_audio` (a separate emotion-reference recording). `emo_alpha` (0–1) is the conditioning-strength knob | `recipe.yaml tts.emotion_mode`, `emotion_vector`, `emo_alpha`; `engine/capabilities.yaml emotion` |
| **cross-speaker style transfer** | Synthesizing speech that keeps the target speaker's timbre while performing the speaking style of a different source speaker — "speech samples that are perceived to have the identity of a target speaker and the speaking style of a supporting speaker" (Raitio & Sainio 2022). Speaking style is how speech is expressed — "in reading, chat, story-telling style, or in some emotional state such as happy and sad" (Pan & He 2021). It requires style/prosody disentangled from timbre, and its classic failure is **speaker leakage**: synthetic speech takes on the source speaker's voice identity rather than the target's. A narration-side engine capability, so it is recipe scope — declare it honestly per engine | IndexTTS-2.5 performs a bounded form of it: `emo_audio` transfers emotion from a separate emotion-reference recording, disentangled from timbre, scaled by `emo_alpha`. CosyVoice does not support it — timbre comes from the reference clip and style is steered descriptively via the instruct channel |
| **prosody** | The music of speech — pacing, pauses, pitch contour, emphasis. Controlled per engine via punctuation rules, inline tags, or the instruct channel; never by silently editing the author's text | `engine/capabilities.yaml prosody_control`, `annotation_contract.punctuation_rules` |
| **pacing** | How fast or slow the narration moves. Engine speed knobs have OPPOSITE semantics: CosyVoice `speed` scales rendered duration (0.9 = slower); IndexTTS `duration_factor` is inverted (>1 slows, <1 speeds) | `tts.speed` vs `tts.duration_factor` comments |
| **priming / tone priming** | Keeping tone continuous across chunk seams by priming each chunk after a chapter's first from the previous chunk's tail (rolling-reference tone priming, #115); each chapter resets to the canonical reference clip. IndexTTS verdict (#119): chained engine-output references drift the voice within ~4 hops — canonical clip every chunk instead | `tts.priming`, `priming_tail_ms`; `RECIPE_PRIMING=0` kills it |
| **emotional reset point** | A boundary where performance state resets — chapters. Chapters annotate and synthesize in parallel; chunks within a chapter run serially with state passing | `common/annotate_exec.py`; both `run.py` docstrings |
| **seam / crossfade** | The join between two chunks, blended by a short overlap (`overlap_ms`, 200 ms in both recipes); IndexTTS also turns chunk joins into deliberate reader pauses (`seam_pause_ms`) | `tts.overlap_ms`, `tts.seam_pause_ms` |

### The delivery bar the pipeline enforces (ACX)

Not recipe vocabulary: these are the pipeline-standard gates every recipe's
narration must pass — the mastering chain is identical across recipes. They
are defined here because a human-class narrator has to clear them; the
recipe's job ends at narration that does.

| Term | Meaning | Where it is set (pipeline-standard) |
|---|---|---|
| **mastering** | Post-TTS audio processing: loudness normalization, peak limiting, resampling, channel format — applied with FFmpeg before packaging | `mastering-chain.yaml`; `recipe.yaml mastering` |
| **ACX** | Amazon's audiobook distribution marketplace; its published audio submission requirements are the retail bar (table below) | `mastering-chain.yaml` QC thresholds; `packaging.yaml` |
| **RMS / LUFS** | Average loudness over time. ACX measures RMS between −23 dB and −18 dB; this pipeline normalizes integrated loudness (LUFS) into that window — CosyVoice recipe at −16 LUFS, IndexTTS recipe at −18, both inside the ACX band | `mastering-chain.yaml loudnorm I`, `recipe.yaml mastering.target_rms_db` |
| **true peak (dBTP)** | The loudest single instant, ceiling −3 dB — headroom below clipping and for the store's re-encoding | `loudnorm TP`, `qc.max_true_peak_db` |
| **LRA (loudness range)** | Variation between quiet and loud passages; the recipes target a moderate 11 LU for speech | `loudnorm LRA` |
| **noise floor** | The level of the quietest non-speech moment; ACX requires ≤ −60 dB RMS | `qc.max_noise_floor_db` |
| **room tone** | Deliberate silence framing every chapter — 1–5 s at the head and tail, per the ACX file spec | `mastering.room_tone_ms.head/tail` |
| **QC** | Measured verification after mastering: loudness within tolerance, peak, noise floor, minimum duration; chapters that fail are rejected | `mastering-chain.yaml qc`; `qc-report.json` |

The ACX numbers the pipeline enforces on every recipe's output:

| ACX requirement | Value | Where it is enforced (pipeline-standard) |
|---|---|---|
| RMS loudness | −23 dB to −18 dB | `loudnorm I` (−16 / −18 LUFS targets) |
| Peak level | ≤ −3 dB | `loudnorm TP`, `qc.max_true_peak_db: -3.0` |
| Noise floor | ≤ −60 dB RMS | `qc.max_noise_floor_db: -60.0` |
| File format | 192 kbps or higher CBR MP3, 44.1 kHz, all mono or all stereo | `packaging.yaml mp3: 192k CBR, 44100, mono` |
| Room tone | 1–5 s at head and tail of each file | `mastering.room_tone_ms` |
| Credits | Opening and closing credits as separate files | `mp3/opening-credits.mp3`, `mp3/closing-credits.mp3` |
| Retail sample | 5 minutes or less, taken from the audiobook | `mp3/retail-sample.mp3` |

### Retail packaging (the pipeline's output spec)

The M4B/MP3 package is the pipeline's delivery format, defined in
docs/reference/audiobook-package.md — not recipe identity. The recipe
container assembles it; the formats, credits, and retail sample are the
pipeline's spec.

| Term | Meaning | Where it is set (pipeline-standard) |
|---|---|---|
| **M4B** | The audiobook container: MPEG-4 with `ftyp` brand `M4B `, `stik=2` (Apple's audiobook flag — resume position, chapter navigation, files under Books), embedded cover art, metadata | `packaging.yaml m4b`; built by `common/pkg.py` |
| **chapter markers** | Embedded chapter navigation. Two styles: QuickTime chapter track (Apple Books) and Nero `chpl` atom (VLC/Android); the audiobook-package spec mandates both, per-recipe config chooses | `packaging.yaml chapters.style` (`quicktime` / `nero` / `both`) |
| **per-chapter MP3s** | One file per chapter (`chapter-001.mp3`, …) for platform submission — Spotify, ACX, aggregators | `packaging.yaml mp3.separate_files`, `naming` |
| **opening / closing credits** | Spoken title, author, narrator at the start; "The End" at the finish, as separate files | `common/pkg.py output_layout` |
| **retail sample** | The store-preview excerpt (≤ 5 min; ACX asks for the first five minutes, no explicit material) | `mp3/retail-sample.mp3`, `packaging.yaml extras` |
| **metadata** | Package metadata describing the produced audiobook | `metadata.json` |
| **QC report** | The measured proof the output passed its gates | `qc-report.json` |

## Creating a new recipe (checklist for humans and agents)

1. Start by copying the recipe closest to your engine (`michael-cosyvoice/`
   for an instruct-channel LLM-based engine, `ggardner-indextts/` for an
   emotion-channel engine). One recipe = one directory = one Dockerfile.
2. **Declare the engine honestly in `engine/capabilities.yaml`** — with
   evidence (model card, paper sections, source revisions) for every claim.
   The `annotation_contract` block is what the system reads to build the
   LLM prompt: only tags you declare here survive into TTS input; undeclared
   brackets are dropped and counted. If the engine has no inline tags, declare
   an empty vocabulary.
3. **Record the reference voice with provenance**: a licensed or
   public-domain clip in `voices/`, the verbatim transcript beside it, and
   the rights note in the recipe description.
4. **Pin everything**: model repo + revision + exact file list; engine code
   revision in the Dockerfile; dependencies in `requirements.txt`.
5. **Declare `min_hardware` you have actually run** (GPU is required — the
   launch fails loudly without a GPU device request, #103).
6. **Write styles as delivery direction**, not scene lists: tone, mood,
   register, pacing, punctuation guidance. Keep instruct directions inside
   the engine's trained length (≤ 12 words CosyVoice, ≤ 8 IndexTTS).
7. **Inherit the delivery chain, don't author it.** `mastering-chain.yaml`
   and `packaging.yaml` are pipeline-standard: the ACX chain is identical
   across recipes and the packaging follows
   docs/reference/audiobook-package.md. Copy them from an existing recipe
   and leave the pipeline's bar alone.
8. **Let the QC gates judge the narration.** The inherited thresholds —
   loudness in band, peak ≤ −3 dBTP, noise floor ≤ −60 dB, room tone 1–5 s —
   reject what misses. Fix the narration, not the bar.
9. **Add pure-helper tests** under `tests/` (no engine install required) and
   run the shared suite too: `recipe/common/tests` bootstraps its import path
   via its `conftest.py`.
10. **Serve the author's intent, never rewrite it.** Annotations are
    metadata keyed by segment ID; the clean script is the single text
    authority; word-exact validation rejects and retries any LLM drift.
    Styles, cues, pacing, and pronunciation shape *how* the words are
    delivered — the goal is the author's reading, not an editor's. If a
    change to the spoken text seems necessary, that is prep-stage work,
    never recipe work.

Build and test (from the repo root — the Dockerfiles `COPY recipe/...`):

```bash
# Build a recipe image
docker build -f deploy/recipe-michael-cosyvoice.Dockerfile \
    -t audiobook-recipe-michael-cosyvoice:local .

# Per-recipe pure-helper tests (no torch/engine required)
cd recipe/michael-cosyvoice && PYTHONPATH=. python3 -m pytest tests/

# Shared library tests
python3 -m pytest recipe/common/tests
```

Version the recipe semantically: MAJOR for an incompatible voice change
(different voice actor or style), MINOR for an improvement (better model,
new performance style), PATCH for a fix with no audible change.

## Further reading

1. [docs/reference/voice-recipe.md](../docs/reference/voice-recipe.md) — the voice recipe schema: full field-definition tables, worker execution flow, consistency guarantees, versioning.
2. [docs/explanation/PRINCIPLES.md](../docs/explanation/PRINCIPLES.md) — the operator's principles; principle 3, "the narration is the author's reading", is the intent bar every recipe serves.
3. [docs/reference/narrator-script.md](../docs/reference/narrator-script.md) — the voice-agnostic script a recipe consumes.
4. [docs/reference/audiobook-package.md](../docs/reference/audiobook-package.md) — the pipeline's output spec the recipe container assembles.
5. [ggardner-indextts/engine/qwenemotion-safe-words.md](ggardner-indextts/engine/qwenemotion-safe-words.md) — empirically verified QwenEmotion safe-word mapping the IndexTTS annotation directions are grounded in.
6. [michael-cosyvoice/engine/annotation-prompt.j2](michael-cosyvoice/engine/annotation-prompt.j2) and [ggardner-indextts/engine/annotation-prompt.j2](ggardner-indextts/engine/annotation-prompt.j2) — the system-built annotation prompt templates (#112).
7. [michael-cosyvoice/README.md](michael-cosyvoice/README.md) — the per-recipe README pattern: engine pins, known limits, build and test.
8. [docs/explanation/overview.md](../docs/explanation/overview.md) — where the convert stage and recipe containers sit in the system.
9. ACX audio submission requirements: https://help.acx.com/s/article/what-are-the-acx-audio-submission-requirements
10. Cross-speaker style transfer — Pan & He, "Cross-Speaker Style Transfer with Prosody Bottleneck in Neural Speech Synthesis" (Interspeech 2021): https://www.isca-archive.org/interspeech_2021/pan21d_interspeech.pdf, and Raitio & Sainio, "Cross-speaker style transfer for text-to-speech using data augmentation" (2022): https://arxiv.org/abs/2202.05083
