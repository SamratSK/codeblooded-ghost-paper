# Ghost Paper hosted portal plan

## First milestone

An organizer generates and inspects a certified batch, then seals it for Centres 42 and 43. Five trustee slots serve the whole exam release. Three distinct valid shares and the pinned drand Quicknet round authorize the worker to issue a separate signed token for each centre. On another laptop, Centre 42 opens its own paper with its encrypted package, credential, and token. Centre 43 gets a different paper and cannot fetch Centre 42’s files.

Use the existing `feat/hosted-portal` branch, based on the locally tracked `origin/main`. Keep the local matrix generator and Quicknet handoff in the integration. Keep the current offline viewer working as a fallback.

## Portal and persistence

Deploy Next.js from `portal/` to Vercel. Supabase provides Auth, Postgres, and private Storage. Run the existing Python/Go release path in a separate, single-replica worker with a persistent private volume. The local stack and a test clock are for development. The hosted rehearsal uses Quicknet.

| Record | Contract |
| --- | --- |
| `exams` | Exam number, title, generation seed, lifecycle, frozen batch and bank digest, scheduled UTC time, and exact drand round. |
| `exam_roles` | Auth user, exam, role, centre number or trustee slot. One role per user per exam, one user per centre or trustee slot. |
| `centre_packages` | Per-exam and per-centre paths to the sealed package and credential, plus the persisted signed token. |
| `trustee_approvals` | One submission per exam and slot. Only commitment-verified submissions count. Store validation status and timestamp. |
| Question bank | Use the checked-in 3,000-question bank keyed by digest. Store the exact bank snapshot and certified batch as private organizer-only artifacts for the milestone. |
| `release_events` | Organizer-visible, timestamped records for generation, sealing, approvals, and publication. Keep share and token contents out of events. |

Use the `ghost-paper` private bucket. The worker writes artifacts. The portal authenticates with Supabase. Postgres RLS and Storage policies enforce exam, centre, and trustee membership. Privileged writes go through server-only functions that also check the caller’s role. Keep database and storage service credentials on servers. Provision each share separately for the rehearsal. The hosted share download is a demo convenience because the provisioning worker can access all five during sealing.

## Role screens

- Organizer goes from Bank to Generate, Inspect, Seal, and Release. Show the scheduled time, exact Quicknet round, verified trustee count, and release timeline. Provide a read-only Data view for questions, assignments, and events.
- Trustee downloads their own share and submits their JSON approval. Show pending verification and a timestamped receipt after the share counts. The worker verifies its release ID, slot, and commitment. Repeated submissions count once.
- Centre downloads its encrypted paper and credential and unlocks with its own token. Show whether Quicknet, trustee approvals, or publication is pending. The existing viewer gives the first cross-device proof. Browser unlock verifies the same signed token and decrypts locally.

## Matrix Explorer

- Browse and search the 3,000-question bank. Filter by topic, difficulty, and setter. Show question text and choices on selection.
- Display each topic as a 9×31 grid. For the selected centre, Play, Pause, and Step reveal one selected cell per row. Clicking any cell shows its question.
- Compare two centre papers, highlight any shared cells, and switch to all 90 rows. Show the validator’s actual topic quotas, setter cap, and maximum overlap. Explain that the shipped bank is synthetic and its answers are unverified.
- Read the same immutable bank and batch that the worker passes to sealing. Display the paper’s actual question and option order in its assignment view.

## Automatic release

The worker processes new generation and seal requests and polls pending approvals and releases. It uses the exact round embedded at sealing, including when the third trustee approves after that round has passed. Persist each centre’s first signed token and publish the set atomically. Restarted and concurrent attempts must preserve existing token bytes. Show a release as complete only after both centre tokens are available. Store recoverable failure status and keep private state on the worker volume.

## Integration contract

- `exams` columns include `id` (UUID), `exam_number` (integer), `title`, `status` (`draft`, `generating`, `generated`, `sealing`, `sealed`, `released`), `seed`, `bank_sha256`, `unlock_at` (timestamp with time zone), `drand_round` (bigint), `round_available` (boolean), `approval_count` (verified only), and `last_error`.
- The portal generates a fresh seed on the server. Only the worker can read it from Postgres. A known seed and bank would let a centre reproduce the plaintext paper before release.
- `exam_roles` uses `exam_id`, `user_id`, `role` (`organizer`, `trustee`, `centre`), `trustee_slot`, `centre_number`. `centre_packages` uses `exam_id`, `centre_number`, `package_path`, `credential_path`, `release_token`.
- `trustee_approvals` uses `exam_id`, `trustee_slot`, `share` (JSONB), `status` (`pending`, `accepted`, `rejected`), `submitted_at`, `verified_at`. Use `submitted_at` as a compare-and-set guard when finishing validation. Readers select receipt fields explicitly and cannot read `share`.
- `release_events` uses `id`, `exam_id`, `kind`, `created_at`. Events contain no secrets.
- The authenticated portal calls service-only RPCs `request_generation(p_exam_id,p_actor_id,p_seed)`, `request_seal(p_exam_id,p_actor_id,p_unlock_at)`, and `submit_approval(p_exam_id,p_actor_id,p_share)`. The organizer uses one approved generation per release. The worker updates generated and sealed metadata after uploading and uses service-only `publish_release(p_exam_id,p_tokens)`, where `p_tokens` is a JSON object keyed by centre number, to persist all signed tokens and mark release complete in one transaction.
- Bucket paths start with the exam UUID. Use `bank.json`, `batch.json`, `centre-{NNN}.package.json`, `centre-{NNN}.credential.json`, and `trustee-{slot}.json` underneath it. The directory contains original bank and batch JSON, plus the existing `release.handoff` artifacts. Authentication and Storage policies gate reads even if paths are guessed.

## Build order and acceptance

1. Build schema and access rules, the worker, and the Matrix Explorer in parallel. Integrate them with the portal’s authenticated role screens and offline-compatible downloads.
2. Run local checks for isolation across roles and centres, duplicate and invalid shares, immutable batches, restart safety, and browser decryption compatibility. Verify the same token bytes are returned on retry.
3. Rehearse with Quicknet twice. With three early approvals, Centre 42 stays locked until the round is available. With two early approvals, it stays locked after the scheduled time and opens only after the third approval using the original round.
4. Rehearse two centre accounts on separate devices. Verify that each can open its own paper and that Centre 42’s token fails with Centre 43’s package and credential. Expand the same path to all 500 centres once these checks pass.
