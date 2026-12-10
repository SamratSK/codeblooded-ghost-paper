# Ghost Paper

A secure, fair and traceable examination paper system, built by team **codeblooded** for the
VertechX14 (ASTRA 2026) cybersecurity hackathon.

Every centre gets its own paper. A paper opens only after the exam time **and** approval from
3 of 5 trustees. If questions leak, the system works out which papers explain the leak, or says
that it cannot tell.

> **Status: hackathon prototype.** The core modules run end to end from the command line. The hosted
> portal is in [`portal/`](portal/README.md). See the [build plan](plan.md) and [limits](#limits).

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

Build and verify a frozen question batch from the checked-in bank:

```sh
mkdir -p run
uv run python -m papers generate --centres 500 --seed 0 > run/question-batch.json
uv run python -m papers validate run/question-batch.json
```

The batch contains the 90 × 31 question-ID matrix, one paper per centre in the release module's
format, and a certificate. The validator recomputes quotas, setter counts, difficulty spreads,
pairwise paper overlap, and how many papers can share two questions. The existing multi-variant `demo.py`
uses its per-paper selector.

### Two-device release demo

The organizer uses public drand Quicknet and your friend unlocks locally. Send the files and
token through private chat. The two laptops can use different networks.

On the organizer laptop, install [Go](https://go.dev/dl/), build the helper once, and start the app
with the certified batch:

```sh
uv run python drand/build.py --helper-only
uv run python -m app.local organizer --quicknet --batch run/question-batch.json --directory run/quicknet-demo --centres 42
```

Open `http://127.0.0.1:8765`. Set the delay, encrypt, and select **Download Centre 42 ZIP**. Send it
to your friend as a document in private chat. It contains the viewer, sealed paper, and their
private credential. Export one private share per trustee and import their returned files together.
After the countdown, select **Issue release token**. This checks three distinct trustee shares and
the drand round. Copy the signed token to your friend's chat.

On the other laptop, extract the ZIP and run this from the extracted folder while online:

```sh
uv run --locked python -m app.local centre --kit
```

Open `http://127.0.0.1:8766` and paste the signed token when it arrives. The two files are already
loaded, so your friend can disconnect from Wi-Fi before opening the paper. To load individual
files from an existing setup, start the centre page without `--kit`.

### Hosted token delivery

Deploy `Dockerfile.relay` behind HTTPS. Set `GHOST_PAPER_RELAY_KEY` to a random URL-safe secret of
at least 32 characters. Mount persistent storage at `/var/lib/ghost-paper` and use `/healthz`
for the platform health check. The image contains the token API and its client.

Set the same `GHOST_PAPER_RELAY_KEY` in the organizer terminal and add
`--relay-url https://your-relay.example` to the organizer command. Download a fresh centre ZIP.
It contains a read credential for that centre and release. After you issue the token, the organizer
publishes it automatically. Your friend can click **Unlock paper** with the token field blank.
The centre app fetches its signed token and verifies and decrypts locally. Manual pasting still works.

For a rehearsal using the system clock, use `--local-clock` in place of `--quicknet` and choose a
fresh directory such as `--directory run/rehearsal`. The same three trustee shares are required.

If both laptops are on the same network, add `--share-host` with your laptop's Wi-Fi IPv4 address
and select the centre for the handoff link:

```sh
uv run python -m app.local organizer --batch run/question-batch.json --directory run/rehearsal --local-clock --share-host 192.168.1.20 --share-centre 42
```

Replace `192.168.1.20` with the address shown in your Wi-Fi settings. Send your friend the
**Centre 42 link** shown in the organizer page. They can download the sealed paper after you
encrypt it and get the token after you issue it for Centre 42. Provision the centre credential
privately as before. Trustee shares and organizer controls stay on localhost. Once your friend
has the paper and token, they can turn Wi-Fi off and use their local unlock page.

To use the private drand network, build both binaries as below and run
`uv run python drand/network.py` in a separate terminal. Use a fresh release directory and omit
both clock flags. `python -m release.handoff --help` lists the equivalent CLI commands.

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
leak family tree, and similarity and watermark integration.
