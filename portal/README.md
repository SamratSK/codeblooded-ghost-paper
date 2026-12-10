# Ghost Paper portal

## Run a local rehearsal

Use Node 22.18 or later, Python 3.12 with `uv`, and a running local Supabase stack. Supabase CLI uses Docker for the local stack. From the repository root, run `supabase init` if `supabase/config.toml` is absent, then start the stack and apply the migration.

```sh
supabase start
supabase migration up --local
cp portal/.env.example portal/.env.local
```

Set `SUPABASE_URL`, `SUPABASE_PUBLISHABLE_KEY`, and `SUPABASE_SECRET_KEY` in `portal/.env.local` using `supabase status`. For a CLI reporting legacy keys, use its anon key as the publishable key and its service role key as the secret key. Keep `portal/.env.local` private.

```sh
cd portal
npm install
npm run provision:demo -- 42
npm run dev
```

The provisioning command takes an unused exam number and an optional centre count. It creates one organizer, five trustee accounts, and two centre accounts by default. Run `npm run provision:demo -- 43 10` to provision a new exam with Centres 42 through 51. Each account gets a different password. The command prints the path to the private login file.

In a separate terminal from the repository root, run the worker. For a Quicknet rehearsal, build the helper with `uv run python drand/build.py --helper-only` and omit `GHOST_PAPER_LOCAL_CLOCK=1`.

```sh
set -a
source portal/.env.local
set +a
GHOST_PAPER_LOCAL_CLOCK=1 uv run --locked python -m app.hosted_worker
```

## Rehearse the release

1. Open `http://localhost:3000` as the organizer. Browse the Bank, select **Generate batch**, and inspect both centres in the Matrix Explorer. Schedule the release several minutes ahead and select **Seal papers**.
2. Sign in as each trustee in a separate browser session. Download the assigned share and submit it. Wait for the verification receipt. For a rehearsal of independent approval, provision each share privately to its trustee and have them upload their own copy.
3. In the early-quorum rehearsal, verify three approvals before the scheduled time. Centre 42 should see **Waiting for the release round**. In the late-quorum rehearsal, allow the round to arrive with two approvals. Centre 42 should see **Waiting for one trustee**. Submit the third share and confirm that the Quicknet round stays the same.
4. Open the Centre 42 and 43 accounts on separate sessions. Download each centre’s encrypted package, credential, and release token. Use **Unlock paper** to verify the token and decrypt in the browser. HTTPS is required outside localhost. To use the offline viewer, run `uv run python -m app.local centre` from the repository and load the downloaded files.

## Deploy the demo

- Apply `supabase/migrations/20261210215741_hosted_portal.sql` to a dedicated Ghost Paper Supabase project. Point the portal and worker to the same project.
- Set the Vercel project root to `portal/` and set the three Supabase variables above. The portal uses an HTTP-only Supabase access-token cookie. Sign in again when that token expires.
- Build `Dockerfile.worker` and deploy one replica with outbound HTTPS access and a persistent volume at `/var/lib/ghost-paper`. The volume must be writable by UID `10001` and have mode `0700`. The worker needs `SUPABASE_URL` and `SUPABASE_SECRET_KEY`. Use the worker’s default Quicknet mode for the hosted demo.

Use a demo bank for judging. The organizer can inspect the frozen papers before release. The share-download convenience also gives the provisioning worker access to the five shares during setup.

## Verify locally

```sh
cd portal
npm run typecheck
npm run build
npm test
```

The browser-format tests use Python to generate the same encrypted packages and signed tokens that the worker issues. Set `GHOST_PAPER_TEST_PYTHON` if the project's Python environment is somewhere other than `.venv`.
