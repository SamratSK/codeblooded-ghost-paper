# Ghost Paper

A secure, fair and traceable examination paper system, built by team **codeblooded** for the
VertechX14 (ASTRA 2026) cybersecurity hackathon.

Every centre gets its own paper. A paper opens only after the exam time **and** approval from
3 of 5 trustees. If questions leak, the system works out which papers explain the leak, or says
that it cannot tell.

> **Status: hackathon prototype.** The core modules run end to end from the command line. The web
> screens in `app/` are still a mockup with sample values. See [Limits](#limits).

## Modules

| Folder | What it does |
|---|---|
| `papers/` | 3,000-question sample bank; fair 90-question papers (9 per topic, at most 6 per setter, own option order); brute-force overlap check |
| `release/` | Encrypted fixed-size packages, drand time lock, 3-of-5 approval, signed 130-byte offline release code |
| `ledger/` | Merkle roots and a small permissioned blockchain with blocks signed by 3 of 5 trustees |
| `attribution/` | Existing exact-ID attribution and the original hybrid text-search facade |
| `app/forensics/` | Local evidence intake, cached hybrid retrieval, pair reranking, fake-item abstention, optional local Ollama review, soft centre/setter attribution, and FastAPI routes |
| `watermark/` | Hidden marks in images and text, read back from screenshots and phone photos ([details](watermark/README.md)) |
| `drand/` | Our own 3-node drand network and a `tlock` helper |
| `app/mockup/` | Screen designs (static) |

```
bank -> fair papers -> sealed packages -> assignment root on chain
                                |
   exam time (drand) + 3 trustees -> release code -> centre opens its paper
                                |
                  leaked questions -> attribution -> verdict
```

## Run it

Developed and tested on Windows with [uv](https://docs.astral.sh/uv/) and Python 3.12.

```powershell
uv sync
uv run python test_modules.py            # tests
uv run python demo.py --centres 500      # end to end, about a minute
```

### Search and investigate leaked text

The optional `app/forensics/` pipeline keeps evidence and model inference local. It hashes the
original artifact before text/OCR extraction, then combines typed number/formula lookup, BM25,
substring alignment, cached BGE token MaxSim, reciprocal-rank fusion, a local cross-encoder, and
an explicit `FAKE / NOT_IN_DB` probability. It accepts low confidence as uncertainty and passes
soft candidate probabilities—not forced best guesses—to paper/setter attribution. No cloud
search or model API is used. Model loading is local-cache-only; install/cache model files before
running on an air-gapped host.

Reranking combines stopword-aware synonym matching with RapidFuzz token similarity (and a
standard-library fallback), retrieval agreement, semantic model scores when locally available,
and typed number/formula consistency. Decimal and fractional spellings are canonicalized before
comparison, so values such as `4`, `4.0`, and `4.00` do not incur a mismatch. Contradictory values
and units reduce the match score. Displayed probabilities come from a bounded bootstrap fit on
synthetic examples; they are useful for triage, not examiner-validated real-world probabilities.

Install optional model/API support and start FastAPI (the module exposes an `APIRouter`):

```powershell
uv sync --extra forensics
uv run python -c "from fastapi import FastAPI; from app.forensics.router import router; app=FastAPI(); app.include_router(router); import uvicorn; uvicorn.run(app, host='127.0.0.1', port=8000)"
```

Use `POST /forensics/index` to fit/persist the local synthetic calibration, `POST
/forensics/search-fragment` to inspect one snippet, and `POST /forensics/investigate` for a text,
image, or PDF artifact. Binary image/PDF requests use `source_type=image` or `source_type=pdf`
query parameters; local OCR/PDF packages are in the `ocr` extra. Pass a `papers_path` to `/index`
inside this repository to enable centre/setter attribution. If the assignment registry or a
verified Merkle status is absent, the response says so and stays inconclusive. The forensics
module accepts the caller's `merkle_verified` result; it does not independently verify ledger
signatures or Merkle proofs, so only pass `true` after the ledger layer has verified them.

For a minimal lexical-only CLI search without model dependencies:

```powershell
uv run python -m attribution.search "What is the SI unit of impulse?"
uv run python -m attribution.search --lexical-only "4.72 m/s^2"
```

The BGE retriever and cross-encoder are disabled gracefully when not present in the local
Hugging Face cache. Prepare them on a connected setup machine before moving the cache to an
air-gapped host:

```powershell
uv sync --extra forensics
uv run python -c "from transformers import AutoTokenizer, AutoModel; AutoTokenizer.from_pretrained('BAAI/bge-small-en-v1.5'); AutoModel.from_pretrained('BAAI/bge-small-en-v1.5')"
uv run python -c "from sentence_transformers import CrossEncoder; CrossEncoder('cross-encoder/ms-marco-MiniLM-L-6-v2')"
```

Optional gray-zone review uses only `http://localhost:11434` (Ollama); install the model locally
and set `GHOST_OLLAMA_MODEL` if needed. It is off by default and never blocks on a remote API.
Optional OCR dependencies are installed with `uv sync --extra ocr`.
Handwritten images can be sent to `/forensics/investigate?source_type=handwritten_image`
(or `source_type=image&ocr_mode=handwritten`). This invokes a local TrOCR handwriting
recognizer after splitting the page into text lines; if the model is unavailable, the response
reports a RapidOCR fallback and its warning instead of claiming handwritten recognition worked.
TrOCR is English handwriting recognition for **single text lines**, so this module segments a
page first. It is not a handwriting math solver; verify OCRed constants and formulas before
using them as forensic evidence.

Prepare the small TrOCR checkpoint on a connected machine, then run offline:

```powershell
uv sync --extra handwriting --extra ocr
uv run python -c "from transformers import TrOCRProcessor, VisionEncoderDecoderModel; name='microsoft/trocr-small-handwritten'; TrOCRProcessor.from_pretrained(name); VisionEncoderDecoderModel.from_pretrained(name)"
```

The runtime loads with `local_files_only=True`; there is no inference-time model download. The
handwriting tests use three generated handwriting-style Segoe Print sample images and a stub
recognizer to check line segmentation, multi-line ordering, evidence hashing, and fallback status.
Run the prepared TrOCR checkpoint on your own handwriting to assess recognition accuracy for the
writer, language, and image quality you expect.

Run the offline adversarial benchmark with `uv run pytest -q -s
tests/test_forensics_benchmark.py`. It builds a deterministic 3,000-question/500-centre fixture
and covers edited snippets, number swaps, setter memory, two/three-centre collusion, fabricated
evidence, and the integrity gate. Synthetic calibration is a bootstrap, not a substitute for
held-out, examiner-labeled hard decoys; production thresholds need that validation before
forensic decisions rely on them.

Open `http://127.0.0.1:8000/forensics/ui` for the local search workbench. It supports pasted text,
handwritten page images, printed scans, and PDFs; it shows OCR warnings, ranked candidates, anchor
tokens, evidence hashes, and a JSON report export. The bundled sample button loads the handwritten
physics fixture so the image-to-search path can be tried without selecting a file.

Without drand built, the demo uses a local clock in place of the time lock. For the real time
lock, install [Go](https://go.dev/dl/) and build once:

```powershell
uv run python drand/build.py             # builds drand and the tlock helper into drand/bin
```

The demo then starts the three drand nodes itself, waits for the exam time and stops them.

Other entry points:

```powershell
uv run python -m ledger.node --port 9001 --dir run/node1 --trustees run/trustees.json
uv run python papers/generate.py         # regenerate the bank (needs the Codex CLI)
cd watermark; uv sync; uv run python ui.py   # watermark demo on http://127.0.0.1:8000
```

The watermark module has its own environment (PyTorch, a large download; tested with an NVIDIA
GPU). Set `$env:PYTHONUTF8 = "1"` before `uv sync` on Windows.

## How it holds up

- **No early opening:** the key is time-locked with `tlock`; trustee approval alone is not enough.
- **Offline centres:** packages arrive ahead of time; at exam time a 130-byte code is enough.
- **No quiet rewrites:** who got which paper is anchored on the chain before the exam.
- **No false certainty:** when evidence is thin, attribution names nobody.

## Limits

- All drand nodes, ledger nodes and keys run on one machine, and drand is built without TLS
  between nodes. This shows the mechanism; it is not real separation of power.
- `release/shamir.py` is a stand-in until the team's Shamir module replaces it.
- The release signing key exists only after the time lock and 3 approvals open; this is not a
  threshold signature.
- The question bank was written by a language model and the answers are **not verified**.
  Setter and difficulty values are simulated. `answers.json` is not encrypted.
- The local BGE and cross-encoder models need to be cached before air-gapped use; no model
  download or remote inference occurs in the search path.
- Synthetic calibration is an initial fit and does not replace held-out calibration using
  examiner-labeled edited leaks and hard decoys.
- The watermark carries a "student" ID field; the paper system should only attribute to a centre
  or room. Printed paper is untested.

Not built yet: trustee-committed generation seed, signed package manifest, setter bias flags,
leak family tree, watermark integration into forensics, and a live application UI.
