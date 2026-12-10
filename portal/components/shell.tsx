import Link from 'next/link';
import type { ReactNode } from 'react';
import { signOut } from '../app/actions';

export function Shell({ children, signedIn }: { children: ReactNode; signedIn: boolean }) {
  return (
    <>
      <header className="site-header">
        <Link className="wordmark" href="/"><span className="brand-mark" aria-hidden="true">GP</span>Ghost Paper</Link>
        {signedIn && <form action={signOut}><button className="quiet" type="submit">Sign out</button></form>}
      </header>
      <main className="page">{children}</main>
    </>
  );
}
