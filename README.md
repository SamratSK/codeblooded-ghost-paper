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
| `attribution/` | Finds the papers that explain a leak, with a chance test, time cone and shared-wrong-answer check |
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
- Attribution has been tested with exact question IDs; matching edited leaked text needs the
  similarity engine.
- The watermark carries a "student" ID field; the paper system should only attribute to a centre
  or room. Printed paper is untested.

Not built yet: trustee-committed generation seed, signed package manifest, setter bias flags,
leak family tree, similarity and watermark integration, and a live web app.
