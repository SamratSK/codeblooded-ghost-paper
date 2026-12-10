import 'server-only';
import { createClient } from '@supabase/supabase-js';
import { cookies } from 'next/headers';
import { cache } from 'react';

export const sessionCookie = 'ghost-paper-session';

function config() {
  const url = process.env.SUPABASE_URL;
  const key = process.env.SUPABASE_PUBLISHABLE_KEY;
  if (!url || !key) throw new Error('Missing Supabase URL or publishable key');
  return { url, key };
}

const options = {
  auth: { persistSession: false, autoRefreshToken: false, detectSessionInUrl: false },
  global: { fetch: (input: RequestInfo | URL, init?: RequestInit) => fetch(input, { ...init, cache: 'no-store' }) },
};

export function publicClient() {
  const { url, key } = config();
  return createClient(url, key, options);
}

export function adminClient() {
  const { url } = config();
  const secret = process.env.SUPABASE_SECRET_KEY || process.env.SUPABASE_SERVICE_ROLE_KEY;
  if (!secret) throw new Error('Missing Supabase service role key');
  return createClient(url, secret, options);
}

export const getSession = cache(async () => {
  const token = (await cookies()).get(sessionCookie)?.value;
  if (!token) return null;

  const { data, error } = await publicClient().auth.getUser(token);
  if (error || !data.user) return null;
  const { url, key } = config();
  return { user: data.user, db: createClient(url, key, { ...options, accessToken: async () => token }) };
});
