// Sending files to the server within the host's limits.
//
// On Vercel every request body is capped at 4.5 MB: a bigger one is refused by the platform before it
// reaches Vasco. So photos are shrunk in the browser first (like the server would anyway), files go one
// per request, and a message whose attachments would not fit is stopped here with a clear message.
import { apiFetch, httpErrorMessage } from './api.js';

const DEFAULTS = { max_files: 10, max_file_bytes: 4_400_000, max_request_bytes: 4_400_000 };
const SHRINK_ABOVE = 1_500_000; // photos bigger than this are re-encoded before upload
const MAX_DIM = 2048;

let configPromise = null;

/** The server's limits (cached). Falls back to the strictest host's limits if it can't be read. */
export function getUploadConfig() {
  if (!configPromise) {
    configPromise = apiFetch('/api/upload/config')
      .then((r) => (r.ok ? r.json() : DEFAULTS))
      .then((c) => ({ ...DEFAULTS, ...c }))
      .catch(() => {
        configPromise = null; // retry next time
        return DEFAULTS;
      });
  }
  return configPromise;
}

export const formatMb = (bytes) => `${(bytes / (1024 * 1024)).toFixed(bytes < 10 * 1024 * 1024 ? 1 : 0)} Mo`;

/** Which files can be sent: { ok: File[], rejected: [{ filename, category: 'error', error }] }. */
export function planUploads(files, config) {
  const ok = [];
  const rejected = [];
  files.forEach((f, i) => {
    if (i >= config.max_files) {
      rejected.push({ filename: f.name, category: 'error', error: `${config.max_files} fichiers maximum à la fois.` });
    } else if (f.size > config.max_file_bytes) {
      rejected.push({ filename: f.name, category: 'error',
                      error: `Fichier trop volumineux (${formatMb(f.size)}, maximum ${formatMb(config.max_file_bytes)}).` });
    } else {
      ok.push(f);
    }
  });
  return { ok, rejected };
}

/** Approximate size in bytes of the attachments as they travel in a message request. */
export function attachmentsBytes(attachments) {
  return (attachments || []).reduce(
    (n, a) => n + (a.data_url?.length || 0) + (a.base64?.length || 0) + 2 * (a.extracted_text?.length || 0) + 300,
    0
  );
}

/** null if the attachments fit in one message request, otherwise the message to show. */
export function attachmentsTooBig(attachments, config) {
  const budget = config.max_request_bytes - 300_000; // room for the conversation history and options
  const size = attachmentsBytes(attachments);
  return size > budget
    ? `Pièces jointes trop lourdes pour un seul message (${formatMb(size)}, maximum ${formatMb(budget)}). ` +
        'Envoyez-les en plusieurs fois.'
    : null;
}

const SHRINKABLE = /^image\/(jpeg|png|webp|heic|heif|bmp)$/;

/** A big photo re-encoded in the browser (max 2048 px, JPEG); other files are returned as they are. */
export async function shrinkImage(file) {
  if (!SHRINKABLE.test(file.type) || file.size <= SHRINK_ABOVE || typeof createImageBitmap !== 'function') {
    return file;
  }
  try {
    const bitmap = await createImageBitmap(file, { imageOrientation: 'from-image' });
    const scale = Math.min(1, MAX_DIM / Math.max(bitmap.width, bitmap.height));
    const canvas = document.createElement('canvas');
    canvas.width = Math.round(bitmap.width * scale);
    canvas.height = Math.round(bitmap.height * scale);
    const ctx = canvas.getContext('2d');
    ctx.fillStyle = '#fff'; // transparent areas of a PNG become white, not black
    ctx.fillRect(0, 0, canvas.width, canvas.height);
    ctx.drawImage(bitmap, 0, 0, canvas.width, canvas.height);
    bitmap.close?.();
    const blob = await new Promise((resolve) => canvas.toBlob(resolve, 'image/jpeg', 0.85));
    if (!blob || blob.size >= file.size) return file;
    return new File([blob], file.name.replace(/\.\w+$/, '') + '.jpg', { type: 'image/jpeg' });
  } catch (_) {
    return file; // unreadable here (e.g. HEIC on some browsers): the server decides
  }
}

/** Uploads files one per request. Returns the server's result for each file (errors included). */
export async function uploadFiles(fileList, { onProgress } = {}) {
  // Copied before the first await: the caller empties the <input type="file"> right after calling us,
  // which empties its live FileList too.
  const picked = Array.from(fileList);
  const config = await getUploadConfig();
  const files = await Promise.all(picked.map(shrinkImage));
  const { ok, rejected } = planUploads(files, config);
  const results = [...rejected];
  for (let i = 0; i < ok.length; i++) {
    onProgress?.(i + 1, ok.length);
    const form = new FormData();
    form.append('files', ok[i]);
    try {
      const res = await apiFetch('/api/upload', { method: 'POST', body: form });
      if (!res.ok) {
        let detail = '';
        try {
          detail = (await res.json()).detail || '';
        } catch (_) {}
        results.push({ filename: ok[i].name, category: 'error', error: httpErrorMessage(res.status, detail) });
        if (res.status === 401) break;
        continue;
      }
      const data = await res.json();
      results.push(...(data.files || []));
    } catch (_) {
      results.push({ filename: ok[i].name, category: 'error', error: 'Envoi impossible : vérifiez votre connexion.' });
    }
  }
  return results;
}
