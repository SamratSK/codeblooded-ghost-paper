import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { existsSync } from 'node:fs';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';
import { unlockPaper } from '../lib/unlock-paper.ts';

const root = fileURLToPath(new URL('../../', import.meta.url));
const venvPython = `${root}.venv/bin/python`;
const python = process.env.GHOST_PAPER_TEST_PYTHON || (existsSync(venvPython) ? venvPython : 'python3');
const fixture = JSON.parse(execFileSync(python, ['-c', `
import base64
import json
from release import LocalClock, Sealer, make_token, open_master

encode = lambda value: base64.urlsafe_b64encode(value).decode('ascii')
clock = LocalClock(clock=lambda: 2)
sealer = Sealer(12, 1, clock)
master = open_master(sealer.public, clock, sealer.shares[:3])
manifest = {key: sealer.public[key] for key in ('exam', 't', 'verify_key')}
paper = {'questions': [{'text': 'Which option is correct?', 'options': ['A', 'B', 'C', 'D']}]}
artifacts = []
for centre in (42, 43):
    key = bytes([centre]) * 32
    sealed = {'release_id': 'sample', 'centre': centre, 'round': 2, 'variant': 1,
              'manifest': manifest, 'ciphertext': encode(sealer.package(paper, centre, 2, 1))}
    credential = {'release_id': 'sample', 'centre': centre, 'exam': 12, 'verify_key': manifest['verify_key'],
                  'centre_key': encode(key)}
    artifacts.append({'sealed': sealed, 'credential': credential,
                      'token': encode(make_token(master, 12, centre, 2, 1, key))})
print(json.dumps({'paper': paper, 'artifacts': artifacts}))
`], { cwd: root, encoding: 'utf8' }));

const [own, other] = fixture.artifacts;

test('Web Crypto reads the current Python release format', async () => {
  assert.deepEqual(await unlockPaper(own.sealed, own.credential, own.token), fixture.paper);
});

test('centre credentials and tokens cannot be swapped', async () => {
  await assert.rejects(unlockPaper(own.sealed, other.credential, own.token), /different releases or centres/);
  await assert.rejects(unlockPaper(own.sealed, own.credential, other.token), /different paper/);
});

test('tampering with the signature or paper fails authentication', async () => {
  const token = Buffer.from(own.token, 'base64url');
  token[token.length - 1] ^= 1;
  await assert.rejects(unlockPaper(own.sealed, own.credential, token.toString('base64url')), /signature is invalid/);
  const sealed = { ...own.sealed };
  const ciphertext = Buffer.from(sealed.ciphertext, 'base64url');
  ciphertext[ciphertext.length - 1] ^= 1;
  sealed.ciphertext = ciphertext.toString('base64url');
  await assert.rejects(unlockPaper(sealed, own.credential, own.token), /Could not authenticate/);
});
