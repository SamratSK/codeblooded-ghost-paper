'use client';

import { useActionState } from 'react';
import { useState } from 'react';
import Link from 'next/link';
import { createExam } from '../app/actions';

const initial: { error?: string; examId?: string; logins?: string } = {};

export function CreateExam() {
  const [result, action, pending] = useActionState(createExam, initial);
  const [copied, setCopied] = useState(false);
  const credentials = result.logins ? JSON.parse(result.logins) as { role: string; email: string; password: string }[] : [];
  async function copyCredentials() {
    await navigator.clipboard.writeText(result.logins ?? '');
    setCopied(true);
  }
  return <section className="panel">
    <h2>Create exam</h2>
    {!result.examId && <><p>Create exam workspace, five trustee accounts, and centre accounts.</p>
    <form action={action} className="inline-form">
      <label>Exam number<input name="exam_number" type="number" min="1" max="65535" required /></label>
      <label>Title<input name="title" maxLength={160} defaultValue="Ghost Paper exam" required /></label>
      <label>Centres<input name="centre_count" type="number" min="1" max="500" defaultValue="10" required /></label>
      <button className="button" type="submit" disabled={pending}>{pending ? 'Creating…' : 'Create exam'}</button>
    </form></>}
    {result.error && <p className="alert" role="alert">{result.error}</p>}
    {result.examId && <div className="created-exam" role="status">
      <p><strong>Exam created.</strong> Save these passwords now.</p>
      <div className="button-row">
        <Link className="button secondary" href={`/exams/${result.examId}`}>Open exam</Link>
        <a className="button secondary" download={`exam-${result.examId}-logins.json`}
          href={`data:application/json;charset=utf-8,${encodeURIComponent(result.logins ?? '[]')}`}>Download logins</a>
        <button className="secondary" type="button" onClick={() => void copyCredentials()}>{copied ? 'Copied' : 'Copy logins'}</button>
      </div>
      <div className="credential-list"><div className="credential-row credential-heading"><span>Account</span><span>Email</span><span>Password</span></div>
        {credentials.map((credential) => <div className="credential-row" key={credential.email}>
          <strong>{credential.role}</strong><span>{credential.email}</span><code>{credential.password}</code>
        </div>)}
      </div>
    </div>}
  </section>;
}
