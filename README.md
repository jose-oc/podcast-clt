# podcast-ctl 🎙️

[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![uv](https://img.shields.io/badge/managed_by-uv-261230.svg)](https://github.com/astral-sh/uv)

Fast, modular CLI to discover, inspect, and transcribe podcast episodes, YouTube shows, and local audio files using a smart 4-tier fallback hierarchy (**Direct RSS → YouTube Captions → Local Whisper → Cloud API**).

---

## Key Features

- 🔍 **Universal Source Resolution**: Pass an RSS URL, show title, YouTube video/channel link, or local `.mp3`/`.m4a`/`.wav` file.
- ⚡ **4-Tier Cost-Optimal Fallback Hierarchy**:
  1. **Tier 1 (Instant & Free)**: Podcasting 2.0 `<podcast:transcript>` official tags (SRT, VTT, JSON, HTML, Text).
  2. **Tier 2 (Instant & Free)**: YouTube subtitles extracted via video/channel mappings.
  3. **Tier 3 (Local & Private)**: Local `faster-whisper` (CTranslate2) on GPU/CPU with configurable model sizes.
  4. **Tier 4 (Cloud Speed)**: Groq / OpenAI Whisper APIs with interactive cost guardrails.
- 🛡️ **Gatekeeper & Workload Estimator**: Inspect feeds before running, preview total duration, estimated disk usage, and auto-resolved tiers.
- 🧠 **Persistent Knowledge Learning**: Learns and remembers confirmed Show $\leftrightarrow$ YouTube Channel mappings and episode associations in a local SQLite database (WAL mode).
- 📦 **Multi-Format Exporters**: Output to styled **Markdown** with YAML frontmatter, clean readable **Prose**, **SubRip (.srt)**, **WebVTT (.vtt)**, and structured **JSON**.
- 🧾 **Knowledge Base (Phase 2)**: Derives per-episode Markdown + `INDEX.md` from cached transcripts, and a chunked search index (`kb.sqlite`) with stable IDs and `[Episode @ mm:ss]` citations — FTS5 lexical search plus local embeddings and hybrid (RRF) retrieval, provider-agnostic and LLM-ready (local Ollama, any cloud chat, NotebookLM, or a desktop AI agent driving the CLI itself — see [AGENTS.md](AGENTS.md)).
- 🎨 **Rich Terminal UI**: Vibrant tables, progress spinners, interactive selection menus, and clear visual hierarchy.

---

## Installation

Using [`uv`](https://github.com/astral-sh/uv) (recommended):

```bash
# Clone the repository
git clone https://github.com/jose-oc/podcast-ctl.git
cd podcast-ctl

# Install pinned Python and uv (optional, if using mise)
mise install

# Run directly with uv
uv run --locked podcast-ctl --help
```

Or install in editable mode:
```bash
uv pip install -e .
```

### Optional: local Whisper transcription (Tier 3)

The default install covers Tier 1 (RSS transcripts), Tier 2 (YouTube
captions), and Tier 4 (cloud APIs). Tier 3 (fully local, private
transcription with `faster-whisper`) pulls in heavy native dependencies, so
it ships as an optional extra:

```bash
# From a source checkout
uv sync --locked --extra whisper

# Or as a package
pip install 'podcast-ctl[whisper]'
```

Without the extra, the CLI works normally and simply skips the Whisper tier
in the automatic fallback chain.

### Optional: local speaker diarization

`--diarize` labels each transcript segment with a speaker (`SPEAKER_00`,
`SPEAKER_01`, ...) using [pyannote.audio](https://github.com/pyannote/pyannote-audio)
run locally. It needs the Whisper extra plus the diarization extra, `ffmpeg` on
`PATH`, and a free Hugging Face account that has accepted the model terms:

```bash
# From a source checkout (pulls torch, torchaudio and the pyannote stack)
uv sync --locked --extra whisper --extra diarization

# Or as a package
pip install 'podcast-ctl[whisper,diarization]'
```

```bash
# Accept the terms of pyannote/speaker-diarization-community-1 once on huggingface.co,
# then export a read token (or put it in mise.local.toml):
export HF_TOKEN=hf_...

podcast-ctl transcribe ./interview.m4a --engine whisper --diarize
podcast-ctl transcribe ./panel.m4a --engine whisper --diarize --min-speakers 2 --max-speakers 5
```

Diarization only runs on the local Whisper tier, so `--engine whisper` is the
way to guarantee it: with `--engine auto` an RSS or YouTube transcript can
serve the episode first and you get no speaker labels (the CLI warns when that
happens). Cached transcripts keep the labels they were transcribed with, so use
`--force` to diarize an episode that is already cached. Markdown, prose and
subtitle exports all carry the speaker, and the knowledge base keeps speaker
turns intact for citations.

---

## Quickstart

### 1. Discover Shows
Search Apple Podcasts / iTunes directory directly from your terminal:
```bash
podcast-ctl search "Latent Space"
```

### 2. Inspect a Feed (Pre-Flight Analysis)
Preview episodes, duration, cache storage requirements, and tier resolutions without transcribing:
```bash
podcast-ctl inspect "Latent Space"
```

### 3. Transcribe Episodes
Transcribe the latest episode to Markdown (`.md`) and plain text (`.txt`):
```bash
podcast-ctl transcribe "Latent Space"
```

Transcribe a specific episode using local Whisper `small` model:
```bash
podcast-ctl transcribe "Latent Space" -e "Ilya Sutskever" --model-size small
```

Transcribe several episodes at once - by number list or range, title pattern, publication dates, or an interactive picker. Every selection is shown (number, date, title, duration) before confirming:
```bash
podcast-ctl transcribe "Marketing Online" --episodes 2890,2894,2901
podcast-ctl transcribe "Marketing Online" --episodes 2890..2900
podcast-ctl transcribe "Marketing Online" --match "Kubernetes|Talos"
podcast-ctl transcribe "Marketing Online" --since 2026-01-01 --until 2026-03-31
podcast-ctl transcribe "Marketing Online" --pick
```

Transcribe a local recording to all formats:
```bash
podcast-ctl transcribe ./meeting.m4a -o ./transcripts --format all
```

### 4. Build the Knowledge Base
Turn every cached transcript into browsable Markdown and a searchable index:
```bash
podcast-ctl kb build
```

### 5. (Optional) Add Semantic Search
Install the local embedding backend once, then vectorize the index — everything runs on your machine, no API keys:
```bash
uv sync --locked --extra embeddings
podcast-ctl kb embed
```

### 6. Search — Literal Words or Meaning
```bash
podcast-ctl kb search "vector databases"          # literal words (FTS5 + BM25)
podcast-ctl kb search "shoulder pain"             # once embedded, also finds "trapezius discomfort"
podcast-ctl kb search "shoulder pain" --context   # Markdown blocks, ready to paste into any LLM
```
Every hit cites `[Episode @ mm:ss]` so you can jump back to the audio. See the [Knowledge Base Guide](docs/KNOWLEDGE_BASE.md) for the end-to-end tutorial and [Hybrid Search, Explained](docs/HYBRID_SEARCH.md) for how lexical, vector, and hybrid search differ.

---

## CLI Overview

| Command      | Usage                                           | Description                                                           |
|:-------------|:------------------------------------------------|:----------------------------------------------------------------------|
| `search`     | `podcast-ctl search <query>`                    | Search Apple Podcasts catalog for shows and feeds.                    |
| `inspect`    | `podcast-ctl inspect <input>`                   | Pre-flight inspection & tier breakdown without transcribing.          |
| `transcribe` | `podcast-ctl transcribe <input>`                | Transcribe episodes with multi-tier fallback and multi-format export. |
| `mapping`    | `podcast-ctl mapping [list\|add\|remove]`       | Manage learned Show $\leftrightarrow$ YouTube associations.           |
| `cache`      | `podcast-ctl cache [stats\|list\|clean]`        | Inspect and manage SQLite database and transcript cache.              |
| `kb`         | `podcast-ctl kb [build\|embed\|search\|status]` | Build and query the knowledge base derived from cached transcripts.   |

For detailed documentation on flags, options, and advanced configurations, see the [CLI Reference](docs/CLI_REFERENCE.md).

---

## Architecture & Design

For deep dives into the system design, fallback logic, and database schemas, check out:
- [System Architecture](docs/ARCHITECTURE.md)
- [CLI Reference Guide](docs/CLI_REFERENCE.md)
- [Phase 2 AI Post-Processing Design](docs/POST_PROCESSING_DESIGN.md)
- [Knowledge Base Guide](docs/KNOWLEDGE_BASE.md) — end-to-end example: podcast → transcript → KB → LLM answer
- [Hybrid Search, Explained](docs/HYBRID_SEARCH.md) — lexical vs vector vs hybrid, in plain words
- [Agent Guide](AGENTS.md) — using the CLI and KB from AI agents with shell access (`AGENTS.md` + `skills/podcast-clt/SKILL.md`)
- [Phase 2 Knowledge Base Design](docs/KNOWLEDGE_BASE_DESIGN.md)

---

## Development

```bash
# Install everything (all extras + dev tools)
uv sync --locked --all-extras --all-groups

# Unit tests
uv run --locked pytest -m "not integration"

# Integration tests (hit real feeds, iTunes Search and YouTube;
# they skip on transient network errors and YouTube datacenter-IP blocks)
uv run --locked pytest -m integration

# Lint & type check (also enforced in CI)
uv run --locked ruff check .
uv run --locked mypy
```

---

## License

MIT License © 2026 Jose OC
