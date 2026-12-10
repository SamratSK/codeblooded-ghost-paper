const packageSize = 64 * 1024;
const headerSize = 6;
const signatureSize = 64;
const tokenSize = 130;

type SealedPaper = {
  release_id: string;
  centre: number;
  round: number;
  variant: number;
  manifest: { exam: number; verify_key: string };
  ciphertext: string;
};

type Credential = {
  release_id: string;
  centre: number;
  exam: number;
  verify_key: string;
  centre_key: string;
};

export type UnlockedPaper = { questions: { text: string; options: string[] }[] };

function decode(value: string, bytes: number) {
  if (typeof value !== 'string' || !/^[A-Za-z0-9_-]+={0,2}$/.test(value)) {
    throw new Error('An artifact has invalid encoding.');
  }
  const raw = atob(value.replaceAll('-', '+').replaceAll('_', '/'));
  if (raw.length !== bytes) throw new Error('An artifact has the wrong length.');
  return Uint8Array.from(raw, (character) => character.charCodeAt(0));
}

async function decrypt(key: Uint8Array<ArrayBuffer>, data: Uint8Array<ArrayBuffer>, header: Uint8Array<ArrayBuffer>) {
  const aes = await crypto.subtle.importKey('raw', key, 'AES-GCM', false, ['decrypt']);
  return crypto.subtle.decrypt({ name: 'AES-GCM', iv: data.slice(0, 12), additionalData: header }, aes, data.slice(12));
}

export async function unlockPaper(sealed: SealedPaper, credential: Credential, code: string): Promise<UnlockedPaper> {
  if (!globalThis.crypto?.subtle) throw new Error('Open this portal over HTTPS to unlock your paper.');
  const manifest = sealed?.manifest;
  if (!manifest || !credential || typeof sealed.release_id !== 'string' ||
      sealed.release_id !== credential.release_id || sealed.centre !== credential.centre ||
      manifest.exam !== credential.exam || manifest.verify_key !== credential.verify_key ||
      !/^[a-f0-9]{64}$/i.test(manifest.verify_key)) {
    throw new Error('The paper and credential belong to different releases or centres.');
  }

  const token = decode(code.trim(), tokenSize);
  const body = token.slice(0, -signatureSize);
  const signature = token.slice(-signatureSize);
  const header = body.slice(0, headerSize);
  const fields = new DataView(header.buffer);
  const pick = fields.getUint8(5);
  if (fields.getUint8(0) !== 1 || fields.getUint16(1) !== manifest.exam || fields.getUint16(3) !== sealed.centre ||
      pick >> 4 !== sealed.round || (pick & 15) !== sealed.variant) {
    throw new Error('The release token belongs to a different paper.');
  }

  const keyBytes = Uint8Array.from(manifest.verify_key.match(/../g)!, (pair) => parseInt(pair, 16));
  const verifyKey = await crypto.subtle.importKey('raw', keyBytes, 'Ed25519', false, ['verify']);
  if (!await crypto.subtle.verify('Ed25519', verifyKey, signature, body)) {
    throw new Error('The release token signature is invalid.');
  }

  const wrappingKey = decode(credential.centre_key, 32);
  const wrapped = body.slice(headerSize);
  const ciphertext = decode(sealed.ciphertext, packageSize + 28);
  let plaintext: ArrayBuffer;
  try {
    const paperKey = new Uint8Array(await decrypt(wrappingKey, wrapped, header));
    plaintext = await decrypt(paperKey, ciphertext, header);
  } catch {
    throw new Error('Could not authenticate the encrypted paper or centre credential.');
  }
  const length = new DataView(plaintext).getUint32(0);
  if (length === 0 || length > packageSize - 4) throw new Error('The encrypted paper has invalid content.');
  const paper: UnlockedPaper = JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(new Uint8Array(plaintext, 4, length)));
  if (!Array.isArray(paper?.questions) || !paper.questions.every((question) =>
    typeof question?.text === 'string' && Array.isArray(question.options) && question.options.every((option) => typeof option === 'string'),
  )) throw new Error('The encrypted paper has invalid questions.');
  return paper;
}
