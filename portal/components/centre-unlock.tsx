'use client';

import { useState } from 'react';
import { unlockPaper, type UnlockedPaper } from '../lib/unlock-paper';

export function CentreUnlock({ artifactUrl }: { artifactUrl: string }) {
  const [paper, setPaper] = useState<UnlockedPaper | null>(null);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState('');

  async function open() {
    setPending(true);
    setError('');
    try {
      const [sealed, credential, token] = await Promise.all(['package', 'credential', 'token'].map((kind) =>
        fetch(`${artifactUrl}/${kind}`, { cache: 'no-store' }),
      ));
      if (!sealed.ok || !credential.ok || !token.ok) throw new Error('Could not download the release files. Reload and try again.');
      setPaper(await unlockPaper(await sealed.json(), await credential.json(), await token.text()));
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : 'Could not open the paper.');
    } finally {
      setPending(false);
    }
  }

  if (paper) return (
    <section className="panel unlocked-paper">
      <div className="section-head"><h2>Exam paper</h2><button className="secondary" onClick={() => setPaper(null)}>Close paper</button></div>
      <ol>{paper.questions.map((question, index) => (
        <li key={index}><p>{question.text}</p><ol type="A">{question.options.map((option, position) => <li key={position}>{option}</li>)}</ol></li>
      ))}</ol>
    </section>
  );
  return <div>
    <button className="button" onClick={() => void open()} disabled={pending}>{pending ? 'Unlocking…' : 'Unlock paper'}</button>
    {error && <p className="alert" role="alert">{error}</p>}
  </div>;
}
