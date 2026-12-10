import 'server-only';
import { getSession } from './supabase';

export const bucketName = 'ghost-paper';
export const isExamId = (id: string) => /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i.test(id);

export type ExamRole = {
  role: 'organizer' | 'trustee' | 'centre';
  centre_number: number | null;
  trustee_slot: number | null;
};

export type Exam = {
  id: string;
  exam_number: number;
  title: string;
  status: 'draft' | 'generating' | 'generated' | 'sealing' | 'sealed' | 'released';
  unlock_at: string | null;
  drand_round: number | null;
  round_available: boolean;
  approval_count: number;
  release_mode: 'drand-quicknet' | 'local-clock-demo' | null;
};

export async function getExamRole(examId: string) {
  const session = await getSession();
  if (!session || !isExamId(examId)) return null;

  const { data, error } = await session.db.from('exam_roles')
    .select('role, centre_number, trustee_slot')
    .eq('exam_id', examId).eq('user_id', session.user.id).maybeSingle<ExamRole>();
  if (error) throw new Error('Could not load exam access');
  return data ? { ...session, membership: data } : null;
}

export function roleName(role: ExamRole) {
  if (role.role === 'centre') return `Centre ${role.centre_number}`;
  if (role.role === 'trustee') return `Trustee ${role.trustee_slot}`;
  return 'Organizer';
}
