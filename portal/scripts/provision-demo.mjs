import { randomBytes, randomUUID } from 'node:crypto';
import { mkdir, readFile, writeFile } from 'node:fs/promises';
import { fileURLToPath } from 'node:url';
import { createClient } from '@supabase/supabase-js';

function unwrap({ data, error }) {
  if (error) throw new Error(error.message);
  return data;
}

async function provision() {
  const number = Number(process.argv[2]);
  const centreCount = Number(process.argv[3] ?? 2);
  if (!Number.isInteger(number) || number < 1 || number > 65535 ||
      !Number.isInteger(centreCount) || centreCount < 1 || centreCount > 500) {
    throw new Error('Usage: npm run provision:demo -- <unused exam number from 1 to 65535> [centre count from 1 to 500]');
  }
  const url = process.env.SUPABASE_URL;
  const key = process.env.SUPABASE_SECRET_KEY || process.env.SUPABASE_SERVICE_ROLE_KEY;
  if (!url || !key) throw new Error('Set SUPABASE_URL and SUPABASE_SECRET_KEY.');

  const supabase = createClient(url, key, { auth: { persistSession: false, autoRefreshToken: false } });
  const bank = await readFile(new URL('../../papers/data/bank.json', import.meta.url));
  const examId = randomUUID();
  const workingDir = new URL('../../run/', import.meta.url);
  const loginFile = new URL(`hosted-demo-${number}-${examId.slice(0, 8)}.json`, workingDir);
  const assignments = [
    { name: 'organizer', role: 'organizer' },
    ...[1, 2, 3, 4, 5].map((slot) => ({ name: `trustee-${slot}`, role: 'trustee', trustee_slot: slot })),
    ...Array.from({ length: centreCount }, (_, index) => ({
      name: `centre-${42 + index}`, role: 'centre', centre_number: 42 + index,
    })),
  ];
  const accounts = assignments.map(({ name, ...assignment }) => ({
    ...assignment,
    email: `${name}-${examId.slice(0, 8)}@example.com`,
    password: randomBytes(24).toString('base64url'),
  }));

  await mkdir(workingDir, { recursive: true, mode: 0o700 });
  await writeFile(loginFile, `${JSON.stringify({ examId, accounts }, null, 2)}\n`, { mode: 0o600, flag: 'wx' });
  try {
    unwrap(await supabase.from('exams').insert({ id: examId, exam_number: number, title: `Ghost Paper rehearsal ${number}` }));
    unwrap(await supabase.storage.from('ghost-paper').upload(`${examId}/bank.json`, bank, { contentType: 'application/json' }));
    const roles = [];
    for (const { email, password, ...assignment } of accounts) {
      const { user } = unwrap(await supabase.auth.admin.createUser({ email, password, email_confirm: true }));
      if (!user) throw new Error('Auth did not return a user.');
      roles.push({ exam_id: examId, user_id: user.id, ...assignment });
    }
    unwrap(await supabase.from('exam_roles').insert(roles));
  } catch (error) {
    throw new Error(`Demo setup stopped for exam ${examId}. Partial setup details: ${fileURLToPath(loginFile)}. ${error.message}`);
  }
  console.log(`Exam ID: ${examId}\nPrivate demo login file: ${fileURLToPath(loginFile)}`);
}

provision().catch((error) => {
  console.error(error.message);
  process.exitCode = 1;
});
