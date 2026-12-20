// QR code for the desktop « Télécharger l'app » sheet, drawn in the page: no external QR service.
import qrcode from 'qrcode-generator';

/**
 * Returns the dark modules of the QR code of `text` as one SVG path, to draw in a
 * `viewBox="0 0 size size"`. Rendered by React as <path d>, never as HTML.
 */
export function qrPath(text) {
  const qr = qrcode(0, 'M'); // type 0: the smallest version that fits
  qr.addData(text);
  qr.make();
  const size = qr.getModuleCount();
  let d = '';
  for (let y = 0; y < size; y += 1) {
    for (let x = 0; x < size; x += 1) {
      if (qr.isDark(y, x)) d += `M${x} ${y}h1v1h-1z`;
    }
  }
  return { size, d };
}
