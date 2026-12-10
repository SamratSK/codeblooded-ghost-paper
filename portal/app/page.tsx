import Link from 'next/link';
import { Shell } from '../components/shell';
import { roleName, type ExamRole } from '../lib/exams';
import { getSession } from '../lib/supabase';
import { signIn } from './actions';
import { CreateExam } from '../components/create-exam';

type Assignment = ExamRole & { exam_id: string };

export default async function Home({ searchParams }: { searchParams: Promise<{ notice?: string }> }) {
  const session = await getSession();
  if (!session) {
    const { notice } = await searchParams;
    return (
      <Shell signedIn={false}>
        <section className="panel login">
          <h1>Sign in</h1>
          <p>Use the account assigned to you for this exam.</p>
          {notice === 'login' && <p className="alert" role="alert">Could not sign in. Check your email and password.</p>}
          <form action={signIn} className="fields">
            <label>Email<input name="email" type="email" autoComplete="username" required /></label>
            <label>Password<input name="password" type="password" autoComplete="current-password" required /></label>
            <button className="button" type="submit">Sign in</button>
          </form>
        </section>
      </Shell>
    );
  }

  const [assignments, exams] = await Promise.all([
    session.db.from('exam_roles').select('exam_id, role, centre_number, trustee_slot').eq('user_id', session.user.id),
    session.db.from('exams').select('id, title, exam_number, status').order('exam_number'),
  ]);
  const own = new Map((assignments.data as Assignment[] | null)?.map((assignment) => [assignment.exam_id, assignment]));
  const available = exams.data?.filter((exam) => own.has(exam.id)) ?? [];

  return (
    <Shell signedIn>
      <h1>Your exams</h1>
      {own.values().next().value?.role === 'organizer' && <CreateExam />}
      {(assignments.error || exams.error) ? <p role="alert">Could not load your exams. Reload to try again.</p> :
        available.length ? <ul className="exam-list">{available.map((exam) => (
          <li key={exam.id}>
            <Link className="panel exam-link" href={`/exams/${exam.id}`}>
              <div><h2>{exam.title}</h2><p>{roleName(own.get(exam.id)!)}</p></div>
              <span className="status">{exam.status}</span>
            </Link>
          </li>
        ))}</ul> : <p>No exam assigned to this account.</p>}
    </Shell>
  );
}
