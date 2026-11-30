import base64
import io
import os
import re
from typing import Any, Dict, List, Optional, Tuple

# Pillow, pypdf and python-docx are imported when a file of that kind arrives, not at startup
# (serverless cold starts pay for every module loaded up front).

# An image goes back to the browser and then, with the message, to the agent: the request carrying it must
# stay well under the host's body limit (4.5 MB on Vercel), so photos are re-encoded to fit this budget.
IMAGE_MAX_DIM = 2048
IMAGE_BUDGET_BYTES = 900_000
_DATA_URL_RE = re.compile(r"^data:(image/(?:png|jpeg|webp|gif));base64,([A-Za-z0-9+/=]+)$")

IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
PDF_EXTENSIONS = {".pdf"}
DOCX_EXTENSIONS = {".docx"}
TEXT_EXTENSIONS = {
    ".txt", ".md", ".csv", ".tsv", ".json", ".xml", ".yaml", ".yml",
    ".py", ".js", ".ts", ".tsx", ".jsx", ".html", ".css", ".scss",
    ".java", ".c", ".cpp", ".h", ".hpp", ".cs", ".go", ".rs", ".php",
    ".rb", ".swift", ".kt", ".sql", ".sh", ".bat", ".ps1", ".env",
    ".ini", ".toml", ".log"
}


def format_size(size_bytes: int) -> str:
    if size_bytes < 1024:
        return f"{size_bytes} B"
    elif size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    else:
        return f"{size_bytes / (1024 * 1024):.2f} MB"


def fit_image(img: Any, original: bytes, mime: str, budget: int = IMAGE_BUDGET_BYTES) -> Tuple[bytes, str]:
    """The image as sent on to the AI: unchanged when small enough, otherwise at most IMAGE_MAX_DIM px
    and re-encoded (JPEG, or PNG when it has transparency), shrinking until it fits `budget` bytes."""
    from PIL import Image

    if len(original) <= budget and max(img.size) <= IMAGE_MAX_DIM and mime in ("image/png", "image/jpeg",
                                                                              "image/webp", "image/gif"):
        return original, mime
    has_alpha = img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info)
    work = img.convert("RGBA" if has_alpha else "RGB")
    work.thumbnail((IMAGE_MAX_DIM, IMAGE_MAX_DIM), Image.Resampling.LANCZOS)
    while True:
        buf = io.BytesIO()
        if has_alpha:
            work.save(buf, format="PNG", optimize=True)
        else:
            work.save(buf, format="JPEG", quality=85, optimize=True, progressive=True)
        data = buf.getvalue()
        if len(data) <= budget or max(work.size) <= 512:
            return data, "image/png" if has_alpha else "image/jpeg"
        work = work.resize((max(1, int(work.width * 0.75)), max(1, int(work.height * 0.75))),
                           Image.Resampling.LANCZOS)


def image_parts(att: Dict[str, Any]) -> Optional[Tuple[str, str]]:
    """(mime type, base64) of an image attachment, from its data URL (or a legacy `base64` field)."""
    m = _DATA_URL_RE.match(str(att.get("data_url") or ""))
    if m:
        return m.group(1), m.group(2)
    if att.get("base64"):
        return str(att.get("mime_type") or "image/png"), str(att["base64"])
    return None


def normalize_attachments(attachments: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Attachments sent back by the browser: images travel once (as a data URL) and get their `base64`
    and `mime_type` back here for the providers that want them; a malformed image is dropped."""
    out: List[Dict[str, Any]] = []
    for att in attachments or []:
        if not isinstance(att, dict):
            continue
        if att.get("category") == "image":
            parts = image_parts(att)
            if not parts:
                continue
            mime, b64 = parts
            att = {**att, "mime_type": mime, "base64": b64, "data_url": f"data:{mime};base64,{b64}"}
        out.append(att)
    return out


async def process_uploaded_file(filename: str, content: bytes, content_type: str = "") -> Dict[str, Any]:
    """
    Processes an uploaded file (image, PDF, Word document, code, or text file)
    and returns structured metadata, base64 data (for images), and extracted text.
    """
    ext = os.path.splitext(filename)[1].lower()
    size_bytes = len(content)
    size_human = format_size(size_bytes)

    # 1. Image Processing (Photos, Screenshots, Diagrams)
    if ext in IMAGE_EXTENSIONS or (content_type and content_type.startswith("image/")):
        try:
            from PIL import Image, ImageOps

            img = Image.open(io.BytesIO(content))
            img_format = (img.format or ext.replace(".", "") or "PNG").upper()
            source_mime = Image.MIME.get(img.format or "", "")
            img = ImageOps.exif_transpose(img)  # phone photos: apply the camera's rotation
            width, height = img.size

            # One encoded copy (data URL) only: it is what the browser shows and sends back with the message.
            processed_bytes, mime_type = fit_image(img, content, source_mime)
            b64_data = base64.b64encode(processed_bytes).decode("ascii")
            data_url = f"data:{mime_type};base64,{b64_data}"

            # Compute basic visual descriptors (dominant colors, orientation, brightness)
            avg_r, avg_g, avg_b = img.convert("RGB").resize((1, 1), Image.Resampling.BOX).getpixel((0, 0))
            avg_hex = f"#{avg_r:02x}{avg_g:02x}{avg_b:02x}"
            orientation = "Paysage (horizontale)" if width > height else ("Portrait (verticale)" if height > width else "Carrée")

            return {
                "filename": filename,
                "category": "image",
                "mime_type": mime_type,
                "size": size_bytes,
                "size_human": size_human,
                "dimensions": f"{width}x{height}",
                "data_url": data_url,
                "extracted_text": (
                    f"[Image jointe: {filename} | Format: {img_format} | Dimensions: {width}x{height}px ({orientation}) | "
                    f"Taille: {size_human} | Teinte moyenne dominante: RGB({avg_r}, {avg_g}, {avg_b}) / {avg_hex}]"
                ),
                "summary": f"Image {img_format} • {width}×{height} • {size_human}"
            }
        except Exception as e:
            return {
                "filename": filename,
                "category": "error",
                "error": f"Impossible de lire l'image: {str(e)}"
            }

    # 2. PDF Processing
    if ext in PDF_EXTENSIONS or content_type == "application/pdf":
        try:
            from pypdf import PdfReader

            reader = PdfReader(io.BytesIO(content))
            num_pages = len(reader.pages)
            pages_text = []
            max_pages_to_extract = min(num_pages, 50)
            for idx in range(max_pages_to_extract):
                page_txt = reader.pages[idx].extract_text() or ""
                if page_txt.strip():
                    pages_text.append(f"--- Page {idx + 1} ---\n{page_txt.strip()}")

            full_text = "\n\n".join(pages_text)
            if len(full_text) > 60000:
                full_text = full_text[:60000] + "\n\n[... Contenu PDF tronqué à 60 000 caractères ...]"

            if not full_text.strip():
                full_text = "[Ce PDF ne contient pas de texte sélectionnable (document scanné ou images uniquement).]"

            return {
                "filename": filename,
                "category": "pdf",
                "mime_type": "application/pdf",
                "size": size_bytes,
                "size_human": size_human,
                "pages": num_pages,
                "extracted_text": full_text,
                "summary": f"Document PDF • {num_pages} page(s) • {size_human}"
            }
        except Exception as e:
            return {
                "filename": filename,
                "category": "error",
                "error": f"Erreur lors de la lecture du PDF: {str(e)}"
            }

    # 3. Word (.docx) Processing
    if ext in DOCX_EXTENSIONS or "wordprocessingml" in (content_type or ""):
        try:
            import docx

            doc = docx.Document(io.BytesIO(content))
            paragraphs = [p.text.strip() for p in doc.paragraphs if p.text.strip()]
            # Extract tables as well
            for table in doc.tables:
                for row in table.rows:
                    row_cells = [cell.text.strip() for cell in row.cells if cell.text.strip()]
                    if row_cells:
                        paragraphs.append(" | ".join(row_cells))

            full_text = "\n\n".join(paragraphs)
            if len(full_text) > 60000:
                full_text = full_text[:60000] + "\n\n[... Document Word tronqué à 60 000 caractères ...]"

            return {
                "filename": filename,
                "category": "document",
                "mime_type": content_type or "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                "size": size_bytes,
                "size_human": size_human,
                "extracted_text": full_text or "[Document Word vide]",
                "summary": f"Document Word • {len(paragraphs)} paragraphes • {size_human}"
            }
        except Exception as e:
            return {
                "filename": filename,
                "category": "error",
                "error": f"Erreur lors de la lecture du fichier DOCX: {str(e)}"
            }

    # 4. Code, CSV, JSON, Markdown, and Text files
    try:
        try:
            decoded_text = content.decode("utf-8")
        except UnicodeDecodeError:
            decoded_text = content.decode("latin-1", errors="replace")

        lines_count = decoded_text.count("\n") + 1
        if len(decoded_text) > 60000:
            decoded_text = decoded_text[:60000] + "\n\n[... Fichier texte tronqué à 60 000 caractères ...]"

        is_code = ext in {
            ".py", ".js", ".ts", ".tsx", ".jsx", ".html", ".css", ".java",
            ".c", ".cpp", ".cs", ".go", ".rs", ".php", ".sql", ".sh", ".json", ".yaml", ".yml"
        }
        category = "code" if is_code else "text"
        label = "Fichier Code" if is_code else "Fichier Texte"

        return {
            "filename": filename,
            "category": category,
            "mime_type": content_type or "text/plain",
            "size": size_bytes,
            "size_human": size_human,
            "lines": lines_count,
            "extracted_text": decoded_text,
            "summary": f"{label} ({ext or 'txt'}) • {lines_count} lignes • {size_human}"
        }
    except Exception as e:
        return {
            "filename": filename,
            "category": "error",
            "error": f"Format de fichier non supporté ou illisible: {str(e)}"
        }
