import Link from 'next/link';
import { notFound, redirect } from 'next/navigation';
import { generateExam, sealExam, submitApproval } from '../../actions';
import { CentreUnlock } from '../../../components/centre-unlock';
import MatrixExplorer, { type Batch, type Question } from '../../../components/matrix-explorer';
import { RefreshRelease, ReleaseTime, SealForm } from '../../../components/release-controls';
import { Shell } from '../../../components/shell';
import { bucketName, getExamRole, roleName, type Exam, type ExamRole } from '../../../lib/exams';
import { adminClient, getSession } from '../../../lib/supabase';

type Event = { id: number; kind: string; created_at: string };

async function requireSession() {
  const session = await getSession();
  if (!session) redirect('/');
  return session;
}

const notices: Record<string, string> = {
  time: 'Choose a future release time.',
  'generation-requested': 'Generation requested.',
  'generation-failed': 'Could not request generation. Check the exam status and centre assignments.',
  'seal-requested': 'Sealing requested.',
  'seal-failed': 'Could not request sealing. Check the batch and trustee assignments.',
  'share-file': 'Upload a trustee share JSON file, up to 4 KB.',
  'share-slot': 'This share does not match your trustee slot.',
  'approval-requested': 'Share submitted for verification.',
  'approval-failed': 'Could not submit this share. Check the exam and try again.',
};

const eventNames: Record<string, string> = {
  exam_created: 'Exam created', generation_requested: 'Generation requested', batch_generated: 'Batch certified',
  seal_requested: 'Sealing requested', papers_sealed: 'Papers sealed', round_available: 'Release round available',
  approval_accepted: 'Trustee approval verified', approval_rejected: 'Trustee share rejected',
  release_published: 'Centre tokens published', worker_error: 'Worker reported a problem',
};

function waitingMessage(exam: Exam) {
  if (exam.status === 'released') return 'Release available';
  if (exam.status !== 'sealed') return 'Waiting for the organizer to seal the papers';
  if (!exam.round_available) return 'Waiting for the release round';
  const remaining = 3 - exam.approval_count;
  if (remaining > 0) return remaining === 1 ? 'Waiting for one trustee' : `Waiting for ${remaining} trustees`;
  return 'Publishing centre tokens';
}

function ReleaseStatus({ exam }: { exam: Exam }) {
  return <section className="panel release-status">
    <div className="section-head"><h2>{waitingMessage(exam)}</h2><span className="status">{exam.status}</span></div>
    <dl className="stats">
      <div><dt>Scheduled release</dt><dd><ReleaseTime at={exam.unlock_at} /></dd></div>
      <div><dt>{exam.release_mode === 'local-clock-demo' ? 'Rehearsal clock' : 'Quicknet round'}</dt>
        <dd>{exam.release_mode === 'local-clock-demo' ? 'Local test' : exam.drand_round ?? 'Unassigned'}</dd></div>
      <div><dt>Trustees verified</dt><dd>{exam.approval_count} of 5 <span className="muted">· 3 required</span></dd></div>
      {exam.unlock_at && exam.status !== 'released' && <div><dt>Countdown</dt><dd><ReleaseTime at={exam.unlock_at} countdown /></dd></div>}
    </dl>
  </section>;
}

async function Timeline({ examId }: { examId: string }) {
  const { db } = await requireSession();
  const result = await db.from('release_events').select('id, kind, created_at').eq('exam_id', examId)
    .order('created_at', { ascending: false }).limit(50).returns<Event[]>();
  return <section className="panel">
    <h2>Release timeline</h2>
    {result.error ? <p role="alert">Could not load release events.</p> : result.data.length ?
      <ol className="timeline">{result.data.map((event) => <li key={event.id}>
        <span>{eventNames[event.kind] ?? event.kind}</span><ReleaseTime at={event.created_at} />
      </li>)}</ol> : <p>No release events yet.</p>}
  </section>;
}

async function Organizer({ exam, view }: { exam: Exam; view?: string }) {
  const base = `/exams/${exam.id}`;
  const inspecting = view === 'bank' || view === 'matrix' || view === 'data';
  const hasBatch = ['generated', 'sealing', 'sealed', 'released'].includes(exam.status);
  const workerResult = inspecting ? null : await adminClient().from('exams').select('last_error').eq('id', exam.id).maybeSingle();
  return <>
    <nav className="exam-navigation" aria-label="Organizer views">
      <Link href={base} aria-current={!inspecting ? 'page' : undefined}>Release</Link>
      <Link href={`${base}?view=bank`} aria-current={view === 'bank' ? 'page' : undefined}>Bank</Link>
      {hasBatch && <Link href={`${base}?view=matrix`} aria-current={view === 'matrix' ? 'page' : undefined}>Matrix Explorer</Link>}
      <Link href={`${base}?view=data`} aria-current={view === 'data' ? 'page' : undefined}>Data</Link>
    </nav>
    {inspecting ? <>
      <Inspection examId={exam.id} view={view} hasBatch={hasBatch} />
      {view === 'data' && <><Assignments examId={exam.id} /><Timeline examId={exam.id} /></>}
    </> : <>
      <RefreshRelease active={exam.status !== 'draft' && exam.status !== 'generated' && exam.status !== 'released'} />
      <ReleaseStatus exam={exam} />
      {workerResult?.data?.last_error && <p className="alert" role="alert">{workerResult.data.last_error}</p>}
      <section className="panel">
        {exam.status === 'draft' && <><h2>Generate batch</h2>
          <p>Create one paper per assigned centre from the approved question bank.</p>
          <form action={generateExam.bind(null, exam.id)} className="inline-form"><button className="button" type="submit">Generate batch</button></form></>}
        {exam.status === 'generating' && <h2>Generating and validating papers…</h2>}
        {exam.status === 'generated' && <><h2>Seal certified papers</h2>
          <p>Inspect the certified batch in the Matrix Explorer before sealing.</p>
          <SealForm action={sealExam.bind(null, exam.id)} /></>}
        {exam.status === 'sealing' && <h2>Sealing centre packages…</h2>}
        {(exam.status === 'sealed' || exam.status === 'released') && <><h2>{exam.status === 'sealed' ? 'Papers sealed' : 'Papers released'}</h2>
          <p>{exam.status === 'sealed' ? 'The worker publishes centre tokens after the scheduled round and three verified approvals.' : 'Signed release tokens are available to their assigned centres.'}</p></>}
      </section>
      <Timeline examId={exam.id} />
    </>}
  </>;
}

async function Inspection({ examId, view, hasBatch }: { examId: string; view: 'bank' | 'matrix' | 'data'; hasBatch: boolean }) {
  const { db } = await requireSession();
  const storage = db.storage.from(bucketName);
  const [bank, batch] = await Promise.all([
    storage.download(`${examId}/bank.json`),
    hasBatch ? storage.download(`${examId}/batch.json`) : null,
  ]);
  if (!bank.data || (hasBatch && !batch?.data)) {
    return <p className="panel" role="status">Question bank or batch is unavailable. Check the exam setup and retry.</p>;
  }
  const [questions, frozen] = await Promise.all([bank.data.text(), batch?.data?.text()]);
  return <MatrixExplorer key={view} bank={JSON.parse(questions) as Question[]} batch={frozen ? JSON.parse(frozen) as Batch : null} view={view} />;
}

async function Assignments({ examId }: { examId: string }) {
  const { db } = await requireSession();
  const { data, error } = await db.from('exam_roles').select('user_id, role, centre_number, trustee_slot')
    .eq('exam_id', examId).order('role').order('centre_number').order('trustee_slot');
  return <section className="panel"><h2>Role assignments</h2>
    {error ? <p role="alert">Could not load assignments.</p> :
      <ul className="plain-list">{data?.map((role) => <li key={role.user_id}>{roleName(role as ExamRole)}</li>)}</ul>}
  </section>;
}

async function Trustee({ exam, trusteeSlot }: { exam: Exam; trusteeSlot: number | null }) {
  const { db } = await requireSession();
  const { data: receipt, error } = await db.from('trustee_approvals')
    .select('status, submitted_at, verified_at').eq('exam_id', exam.id)
    .eq('trustee_slot', trusteeSlot).maybeSingle();
  const sealed = exam.status === 'sealed' || exam.status === 'released';
  return <>
    <RefreshRelease active={exam.status !== 'released'} />
    <ReleaseStatus exam={exam} />
    <section className="panel">
      <h2>Trustee approval</h2>
      {sealed ? <a className="button secondary" href={`/exams/${exam.id}/artifact/share`}>Download my share</a> :
        <p>Your share will be available after sealing.</p>}
      {error && <p role="alert">Could not load your approval receipt.</p>}
      {receipt?.status === 'accepted' && <p>Approval verified <ReleaseTime at={receipt.verified_at} /></p>}
      {receipt?.status === 'pending' && <p>Share submitted <ReleaseTime at={receipt.submitted_at} />. Verification pending.</p>}
      {receipt?.status === 'rejected' && <p className="alert" role="alert">Share rejected. Download and submit the share assigned to this release.</p>}
      {!error && exam.status === 'sealed' && receipt?.status !== 'accepted' && receipt?.status !== 'pending' && (
        <form action={submitApproval.bind(null, exam.id)} className="inline-form">
          <label>Trustee share<input type="file" name="share" accept="application/json,.json" required /></label>
          <button className="button" type="submit">Approve release</button>
        </form>
      )}
    </section>
  </>;
}

function Centre({ exam }: { exam: Exam }) {
  const available = exam.status === 'sealed' || exam.status === 'released';
  const artifact = `/exams/${exam.id}/artifact`;
  return <>
    <RefreshRelease active={exam.status !== 'released'} />
    <ReleaseStatus exam={exam} />
    <section className="panel">
      <h2>Centre package</h2>
      {available ? <div className="button-row">
        <a className="button secondary" href={`${artifact}/package`}>Download encrypted paper</a>
        <a className="button secondary" href={`${artifact}/credential`}>Download centre credential</a>
        {exam.status === 'released' && <a className="button secondary" href={`${artifact}/token`}>Download release token</a>}
      </div> : <p>Download links appear after your paper is sealed.</p>}
    </section>
    {exam.status === 'released' && <CentreUnlock artifactUrl={artifact} />}
  </>;
}

export default async function ExamPage({ params, searchParams }: {
  params: Promise<{ id: string }>;
  searchParams: Promise<{ view?: string; notice?: string }>;
}) {
  const [{ id }, { view, notice }] = await Promise.all([params, searchParams]);
  await requireSession();
  const access = await getExamRole(id);
  if (!access) notFound();
  const { data: exam, error } = await access.db.from('exams')
    .select('id, exam_number, title, status, unlock_at, drand_round, release_mode, round_available, approval_count')
    .eq('id', id).maybeSingle<Exam>();
  if (error) throw new Error('Could not load this exam');
  if (!exam) notFound();
  const message = notice && Object.hasOwn(notices, notice) ? notices[notice] : null;

  return <Shell signedIn>
    <Link className="back-link" href="/">All exams</Link>
    <div className="exam-heading"><h1>{exam.title}</h1><span>{roleName(access.membership)}</span></div>
    {message && <p className="notice" role="status">{message}</p>}
    {access.membership.role === 'organizer' && <Organizer exam={exam} view={view} />}
    {access.membership.role === 'trustee' && <Trustee exam={exam} trusteeSlot={access.membership.trustee_slot} />}
    {access.membership.role === 'centre' && <Centre exam={exam} />}
  </Shell>;
}
