'use server';

import { randomBytes } from 'node:crypto';
import { cookies } from 'next/headers';
import { redirect } from 'next/navigation';
import { getExamRole, isExamId } from '../lib/exams';
import { adminClient, getSession, publicClient, sessionCookie } from '../lib/supabase';

export async function signIn(form: FormData) {
  const email = form.get('email');
  const password = form.get('password');
  if (typeof email !== 'string' || typeof password !== 'string' || !email || !password) {
    redirect('/?notice=login');
  }
  const { data, error } = await publicClient().auth.signInWithPassword({ email: email.trim(), password });
  if (error || !data.session) redirect('/?notice=login');

  (await cookies()).set(sessionCookie, data.session.access_token, {
    httpOnly: true,
    sameSite: 'lax',
    secure: process.env.NODE_ENV === 'production',
    path: '/',
    maxAge: data.session.expires_in,
  });
  redirect('/');
}

export async function signOut() {
  (await cookies()).delete(sessionCookie);
  redirect('/');
}

export async function createExam(_previous: { error?: string; examId?: string; logins?: string }, form: FormData): Promise<{ error?: string; examId?: string; logins?: string }> {
  const session = await getExamCreator();
  const rawNumber = form.get('exam_number');
  const centreCount = Number(form.get('centre_count'));
  const title = form.get('title');
  const examNumber = Number(rawNumber);
  if (!Number.isInteger(examNumber) || examNumber < 1 || examNumber > 65535 ||
      !Number.isInteger(centreCount) || centreCount < 1 || centreCount > 500 ||
      typeof title !== 'string' || title.trim().length < 1 || title.trim().length > 160) {
    return { error: 'Enter valid exam details and 1–500 centres.' };
  }

  const admin = adminClient();
  const examId = crypto.randomUUID();
  const { data: sourceRole } = await session.db.from('exam_roles').select('exam_id')
    .eq('user_id', session.user.id).eq('role', 'organizer').limit(1).maybeSingle();
  if (!sourceRole) return { error: 'Could not find an existing question bank.' };
  const { data: sourceBank, error: bankError } = await session.db.storage.from('ghost-paper')
    .download(`${sourceRole.exam_id}/bank.json`);
  if (bankError || !sourceBank) return { error: 'Could not load the question bank.' };
  const bank = await sourceBank.arrayBuffer();
  const examResult = await admin.from('exams').insert({ id: examId, exam_number: examNumber, title: title.trim() });
  if (examResult.error) return { error: examResult.error.message.includes('exams_exam_number_key')
    ? 'That exam number already exists. Choose another.' : 'Could not create exam.' };

  const createdUsers: string[] = [];
  try {
    const assignments = [
      ...[1, 2, 3, 4, 5].map((trustee_slot) => ({ role: 'trustee', trustee_slot })),
      ...Array.from({ length: centreCount }, (_, index) => ({ role: 'centre', centre_number: 42 + index })),
    ];
    const accounts = [];
    const credentials = [];
    for (const assignment of assignments) {
      const tag = assignment.role === 'trustee'
        ? `trustee-${'trustee_slot' in assignment ? assignment.trustee_slot : ''}`
        : `centre-${'centre_number' in assignment ? assignment.centre_number : ''}`;
      const email = `${tag}-${examId.slice(0, 8)}@example.com`;
      const password = randomBytes(24).toString('base64url');
      const { data, error } = await admin.auth.admin.createUser({ email, password, email_confirm: true });
      if (error || !data.user) throw new Error('Could not create exam accounts.');
      createdUsers.push(data.user.id);
      accounts.push({ exam_id: examId, user_id: data.user.id, ...assignment });
      credentials.push({ role: tag, email, password });
    }
    const roles = await admin.from('exam_roles').insert([
      { exam_id: examId, user_id: session.user.id, role: 'organizer' },
      ...accounts,
    ]);
    if (roles.error) throw new Error('Could not assign exam roles.');
    const uploaded = await admin.storage.from('ghost-paper').upload(`${examId}/bank.json`, bank, {
      contentType: 'application/json',
    });
    if (uploaded.error) throw new Error('Could not attach the question bank.');
    return { examId, logins: JSON.stringify(credentials, null, 2) };
  } catch (error) {
    await admin.from('exam_roles').delete().eq('exam_id', examId);
    await admin.storage.from('ghost-paper').remove([`${examId}/bank.json`]);
    for (const userId of createdUsers) await admin.auth.admin.deleteUser(userId);
    await admin.from('exams').delete().eq('id', examId);
    return { error: error instanceof Error ? error.message : 'Could not create exam.' };
  }
}

async function getExamCreator() {
  const session = await getSession();
  if (!session) redirect('/');
  const { data } = await session.db.from('exam_roles').select('exam_id')
    .eq('user_id', session.user.id).eq('role', 'organizer').limit(1).maybeSingle();
  if (!data) throw new Error('Only an assigned organizer can create an exam.');
  return session;
}

export async function generateExam(examId: string) {
  if (!isExamId(examId)) redirect('/');
  const membership = await getExamRole(examId);
  if (membership?.membership.role !== 'organizer') redirect('/');
  const seed = Number(randomBytes(8).readBigUInt64BE() & BigInt(Number.MAX_SAFE_INTEGER));
  const { error } = await adminClient().rpc('request_generation', {
    p_exam_id: examId, p_actor_id: membership.user.id, p_seed: seed,
  });
  redirect(`/exams/${examId}?notice=${error ? 'generation-failed' : 'generation-requested'}`);
}

export async function sealExam(examId: string, form: FormData) {
  if (!isExamId(examId)) redirect('/');
  const membership = await getExamRole(examId);
  if (membership?.membership.role !== 'organizer') redirect('/');
  const scheduled = form.get('unlock_at');
  if (typeof scheduled !== 'string') redirect(`/exams/${examId}?notice=time`);
  const unlockAt = new Date(scheduled);
  if (!Number.isFinite(unlockAt.getTime()) || unlockAt.getTime() <= Date.now()) {
    redirect(`/exams/${examId}?notice=time`);
  }
  const { error } = await adminClient().rpc('request_seal', {
    p_exam_id: examId, p_actor_id: membership.user.id, p_unlock_at: unlockAt.toISOString(),
  });
  redirect(`/exams/${examId}?notice=${error ? 'seal-failed' : 'seal-requested'}`);
}

export async function submitApproval(examId: string, form: FormData) {
  if (!isExamId(examId)) redirect('/');
  const access = await getExamRole(examId);
  if (access?.membership.role !== 'trustee') redirect('/');
  const file = form.get('share');
  if (!(file instanceof File) || !file.size || file.size > 4096) {
    redirect(`/exams/${examId}?notice=share-file`);
  }
  let share: { trustee?: unknown; release_id?: unknown; share?: unknown } | null = null;
  try {
    share = JSON.parse(await file.text());
  } catch {
    redirect(`/exams/${examId}?notice=share-file`);
  }
  if (!share || share.trustee !== access.membership.trustee_slot ||
      typeof share.release_id !== 'string' || typeof share.share !== 'string') {
    redirect(`/exams/${examId}?notice=share-slot`);
  }
  const { error } = await adminClient().rpc('submit_approval', {
    p_exam_id: examId, p_actor_id: access.user.id,
    p_share: { trustee: share.trustee, release_id: share.release_id, share: share.share },
  });
  redirect(`/exams/${examId}?notice=${error ? 'approval-failed' : 'approval-requested'}`);
}
