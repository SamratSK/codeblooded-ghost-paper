import { bucketName, getExamRole } from '../../../../../lib/exams';

function download(payload: Blob | string, filename: string, contentType: string) {
  return new Response(payload, { headers: {
    'Cache-Control': 'private, no-store',
    'Content-Disposition': `attachment; filename="${filename}"`,
    'Content-Type': contentType,
    'X-Content-Type-Options': 'nosniff',
  } });
}

export async function GET(_request: Request, { params }: { params: Promise<{ id: string; kind: string }> }) {
  const { id, kind } = await params;
  const access = await getExamRole(id);
  const missing = () => new Response(null, { status: 404, headers: { 'Cache-Control': 'private, no-store' } });
  if (!access) return missing();

  const { membership, db } = access;
  if (kind === 'share' && membership.role === 'trustee') {
    const name = `trustee-${membership.trustee_slot}.json`;
    const { data } = await db.storage.from(bucketName).download(`${id}/${name}`);
    return data ? download(data, name, 'application/json') : missing();
  }
  if (membership.role !== 'centre' || !['package', 'credential', 'token'].includes(kind)) return missing();

  const { data: artifacts } = await db.from('centre_packages').select('package_path, credential_path, release_token')
    .eq('exam_id', id).eq('centre_number', membership.centre_number).maybeSingle();
  if (!artifacts) return missing();
  const prefix = `centre-${String(membership.centre_number).padStart(3, '0')}`;
  if (kind === 'token') {
    return artifacts.release_token ? download(artifacts.release_token, `${prefix}.token.txt`, 'text/plain; charset=utf-8') : missing();
  }
  const path = kind === 'package' ? artifacts.package_path : artifacts.credential_path;
  const { data } = await db.storage.from(bucketName).download(path);
  return data ? download(data, `${prefix}.${kind}.json`, 'application/json') : missing();
}
