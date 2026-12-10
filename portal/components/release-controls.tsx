'use client';

import { useEffect, useState } from 'react';
import { useRouter } from 'next/navigation';

export function RefreshRelease({ active }: { active: boolean }) {
  const router = useRouter();
  useEffect(() => {
    if (!active) return;
    const timer = window.setInterval(() => {
      if (document.visibilityState === 'visible') router.refresh();
    }, 2500);
    return () => window.clearInterval(timer);
  }, [active, router]);
  return null;
}

export function ReleaseTime({ at, countdown = false }: { at: string | null; countdown?: boolean }) {
  const [now, setNow] = useState<number | null>(null);
  useEffect(() => {
    const tick = () => setNow(Date.now());
    tick();
    if (!countdown) return;
    const timer = window.setInterval(tick, 1000);
    return () => window.clearInterval(timer);
  }, [countdown]);
  if (!at) return 'Unscheduled';
  if (countdown && now !== null) {
    const seconds = Math.max(0, Math.ceil((Date.parse(at) - now) / 1000));
    if (seconds > 0) return `${Math.floor(seconds / 60)}m ${seconds % 60}s`;
    return 'Scheduled time reached';
  }
  return <time dateTime={at}>{now === null ? at : new Date(at).toLocaleString()}</time>;
}

export function SealForm({ action }: { action: (form: FormData) => Promise<void> }) {
  const [localTime, setLocalTime] = useState('');
  useEffect(() => {
    const suggested = new Date(Date.now() + 3 * 60 * 1000);
    suggested.setMinutes(suggested.getMinutes() - suggested.getTimezoneOffset());
    setLocalTime(suggested.toISOString().slice(0, 16));
  }, []);
  const time = Date.parse(localTime);
  return <form action={action} className="inline-form">
    <label>Scheduled release (local time)<input type="datetime-local" value={localTime} onChange={(event) => setLocalTime(event.target.value)} required /></label>
    <input name="unlock_at" type="hidden" value={Number.isFinite(time) ? new Date(time).toISOString() : ''} />
    <button className="button" type="submit" disabled={!Number.isFinite(time)}>Seal papers</button>
  </form>;
}
