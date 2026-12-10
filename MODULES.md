# Modules, owners and shared formats

| Module | Features | Owner | State |
|---|---|---|---|
| `papers` | F1 fair papers | Samrat | built |
| `attribution` | Exact-ID paper attribution and shared-answer check | Samrat | built |
| `app/forensics` | Local retrieval, reranking, fake calibration, custody, optional Ollama judge, soft attribution and API | Both | implemented |
| `ledger` | F5 verifiable assignments | Samrat | built |
| `release` | F2-F4 disclosure, time lock, offline retrieval | Samrat | built |
| `release/threshold_bls_witness_encryption.py` | Pedersen DKG, Threshold BLS12-381, Witness Encryption, HW-bound dual-PIN, 96B RS(96,64) | Teammate | built |
| `watermark` | F6 screenshot and photo tracing | Samrat | built |
| similarity engine, question generator, Shamir | matching, bank, key splitting | Teammate | search implemented; generator/Shamir tracked separately |
| `app` | demo flow | Both | mockup only |

## Shared formats (JSON)

Question (answers are kept in a separate file):

```json
{"id": "Q0001", "topic": 0, "setter": 0, "difficulty": 0.0, "text": "...", "options": ["a", "b", "c", "d"]}
```

`topic` 0-9, `setter` 0-39, `difficulty` is `b` in `P = 1 / (1 + exp(-(ability - b)))`.

Paper (`option_order[i]` lists original option indexes in printed order):

```json
{"centre": 0, "round": 1, "variant": 0, "questions": ["Q0001"], "option_order": [[2, 0, 3, 1]]}
```

Match, from the similarity engine to `attribution`:

```json
{"leaked_text": "...", "question_id": "Q0001", "score": 0.93, "option_order": [2, 0, 3, 1]}
```

`question_id` is null when nothing matches. `option_order` is null when the leak has no options.

Shamir: `split(secret: bytes, n=5, k=3) -> list[bytes]`, `combine(shares: list[bytes]) -> bytes`.

## Blockchain

Own small permissioned chain in Python. A block holds a 32-byte root, a timestamp, the previous
block hash and signatures, and is valid only with 3 of 5 trustee signatures.

## Open items

- Plain Shamir lets whoever splits the key see it whole; distributed key generation would fix that.
- With several variants per round, one question's option order does not pin a centre on its own.
