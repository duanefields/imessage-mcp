"""Read the contents of an attachment file, in a form a model can take.

Messages keeps every attachment under ``~/Library/Messages/Attachments`` and
records the path in ``attachment.filename``, written with a literal ``~``. That
path is the only thing that says where the file is, and it is stored in a
database whose rows other people's devices help write, so it is not trusted:
anything that does not resolve inside the attachments directory is refused,
symlinks included.

What comes back depends on the kind of file:

- An image is re-encoded as JPEG (PNG if it has transparency), turned upright
  and scaled to fit ``IMAGE_MAX_EDGE``. iPhone photos are HEIC, which models do
  not accept, and a full-size one is several megabytes larger than a model can
  use.
- A PDF is its text, page by page. A page with no text layer -- a scan, a
  photographed receipt -- is rendered as an image instead, up to
  ``PDF_MAX_RENDERED_PAGES`` per read.
- A plain-text file is its text.

Anything else -- video, audio, archives -- is refused with a reason rather than
sent as bytes nobody downstream can read. Voice messages already reach the
model as transcripts through ``get_messages``.
"""

import dataclasses
import io
import os
import pathlib

# Messages writes this prefix into attachment.filename, tilde and all.
_STORED_PREFIX = "~/Library/Messages/Attachments/"
DEFAULT_ATTACHMENTS_PATH = pathlib.Path.home() / "Library" / "Messages" / "Attachments"

# The long edge Anthropic's vision guidance recommends; anything larger is
# downscaled by the model's side anyway, after costing the bytes to get there.
IMAGE_MAX_EDGE = 1568
JPEG_QUALITY = 85

# Refuse before decoding. A file this large is a video someone mislabeled or
# something worse, and decoding it would stall the server.
MAX_SOURCE_BYTES = 100 * 1024 * 1024

PDF_DEFAULT_PAGES = 20
PDF_MAX_RENDERED_PAGES = 5
MAX_TEXT_CHARS = 100_000

_TEXT_MIME_TYPES = {"application/json", "application/xml"}
_TEXT_UTIS = {"public.plain-text", "public.utf8-plain-text", "public.text",
              "public.comma-separated-values-text", "public.vcard", "public.json"}
_TEXT_SUFFIXES = {".txt", ".csv", ".vcf", ".json", ".md", ".xml", ".ics"}
_IMAGE_SUFFIXES = {".heic", ".heif", ".jpg", ".jpeg", ".png", ".gif", ".webp",
                   ".tif", ".tiff", ".bmp"}


class AttachmentError(Exception):
    """Something the model should be told in plain words, not a crash."""


@dataclasses.dataclass
class Image:
    data: bytes
    mime_type: str
    page: int | None = None


@dataclasses.dataclass
class Contents:
    kind: str  # "image", "pdf" or "text"
    text: str | None = None
    images: list[Image] = dataclasses.field(default_factory=list)
    # PDFs only: how many pages there are, and which were read.
    page_count: int | None = None
    first_page: int | None = None
    last_page: int | None = None
    truncated: bool = False


def attachments_root() -> pathlib.Path:
    """Read at call time, so a launcher or a test can point it elsewhere."""
    return pathlib.Path(
        os.environ.get("IMESSAGE_MCP_ATTACHMENTS_PATH") or DEFAULT_ATTACHMENTS_PATH
    )


def resolve(stored: str | None) -> pathlib.Path:
    """The file behind ``attachment.filename``, or an error saying why not."""
    if not stored:
        raise AttachmentError("Messages has no file recorded for this attachment.")
    if not stored.startswith(_STORED_PREFIX):
        raise AttachmentError(
            "This attachment is stored outside the Messages attachments folder, "
            "so it is not read."
        )
    root = attachments_root().resolve()
    path = (root / stored[len(_STORED_PREFIX):]).resolve()
    if not path.is_relative_to(root):
        raise AttachmentError(
            "This attachment's path leads outside the Messages attachments "
            "folder, so it is not read."
        )
    if not path.is_file():
        raise AttachmentError(
            "The file is not on this Mac. Messages may have offloaded it to "
            "iCloud; opening the conversation in Messages downloads it again."
        )
    if path.stat().st_size > MAX_SOURCE_BYTES:
        raise AttachmentError(
            f"The file is larger than {MAX_SOURCE_BYTES // (1024 * 1024)} MB, "
            "so it is not read."
        )
    return path


def kind_of(path: pathlib.Path, mime_type: str | None, uti: str | None) -> str | None:
    mime = (mime_type or "").lower()
    uti = (uti or "").lower()
    suffix = path.suffix.lower()
    if mime == "application/pdf" or uti == "com.adobe.pdf" or suffix == ".pdf":
        return "pdf"
    if mime.startswith("image/") or uti in {"public.heic", "public.heif",
                                            "public.jpeg", "public.png"} \
            or suffix in _IMAGE_SUFFIXES:
        return "image"
    if mime.startswith("text/") or mime in _TEXT_MIME_TYPES or uti in _TEXT_UTIS \
            or suffix in _TEXT_SUFFIXES:
        return "text"
    return None


def read(
    path: pathlib.Path,
    mime_type: str | None = None,
    uti: str | None = None,
    offset: int = 0,
    limit: int | None = None,
) -> Contents:
    """Read ``path`` as an image, a PDF or text. ``offset``/``limit`` are PDF pages."""
    kind = kind_of(path, mime_type, uti)
    if kind == "image":
        return Contents(kind="image", images=[_image(path)])
    if kind == "pdf":
        return _pdf(path, offset, limit or PDF_DEFAULT_PAGES)
    if kind == "text":
        return _text(path)
    raise AttachmentError(
        f"Reading {mime_type or uti or path.suffix or 'this kind of file'} "
        "attachments is not supported. Images, PDFs and plain-text files are."
    )


def _encode(picture) -> Image:
    """Upright, fitted to IMAGE_MAX_EDGE, and in a format every model takes."""
    from PIL import ImageOps

    picture = ImageOps.exif_transpose(picture)
    picture.thumbnail((IMAGE_MAX_EDGE, IMAGE_MAX_EDGE))
    buffer = io.BytesIO()
    if picture.mode in ("RGBA", "LA") or "transparency" in picture.info:
        picture.convert("RGBA").save(buffer, format="PNG", optimize=True)
        return Image(buffer.getvalue(), "image/png")
    picture.convert("RGB").save(buffer, format="JPEG", quality=JPEG_QUALITY)
    return Image(buffer.getvalue(), "image/jpeg")


def _image(path: pathlib.Path) -> Image:
    from PIL import Image as PILImage
    from PIL import UnidentifiedImageError
    from pillow_heif import register_heif_opener

    register_heif_opener()
    try:
        with PILImage.open(path) as picture:
            # An animated GIF is shown by its first frame.
            picture.seek(0)
            picture.load()
            return _encode(picture)
    except (UnidentifiedImageError, OSError) as exc:
        raise AttachmentError(f"The image could not be decoded: {exc}") from exc


def _text(path: pathlib.Path) -> Contents:
    raw = path.read_bytes()
    body = raw.decode("utf-8", errors="replace")
    truncated = len(body) > MAX_TEXT_CHARS
    return Contents(kind="text", text=body[:MAX_TEXT_CHARS], truncated=truncated)


def _pdf(path: pathlib.Path, offset: int, limit: int) -> Contents:
    import pypdfium2 as pdfium

    try:
        document = pdfium.PdfDocument(str(path))
    except pdfium.PdfiumError as exc:
        raise AttachmentError(f"The PDF could not be opened: {exc}") from exc

    try:
        page_count = len(document)
        if offset >= page_count and page_count:
            raise AttachmentError(
                f"The PDF has {page_count} page{'s' if page_count != 1 else ''}; "
                f"offset {offset} is past the end."
            )
        last = min(page_count, offset + limit)
        sections: list[str] = []
        images: list[Image] = []
        length = 0
        truncated = False
        for index in range(offset, last):
            number = index + 1
            page = document[index]
            try:
                textpage = page.get_textpage()
                try:
                    body = textpage.get_text_bounded().strip()
                finally:
                    textpage.close()
                if not body:
                    if len(images) < PDF_MAX_RENDERED_PAGES:
                        images.append(_render(page, number))
                        body = "[no text layer; rendered as an image below]"
                    else:
                        body = (
                            "[no text layer; not rendered, the per-read image "
                            "limit was reached -- read again from this page]"
                        )
            finally:
                page.close()
            section = f"--- Page {number} ---\n{body}"
            if length + len(section) > MAX_TEXT_CHARS:
                truncated = True
                if sections:
                    last = index
                    break
                # One page longer than the whole budget: show what fits.
                sections.append(section[:MAX_TEXT_CHARS])
                last = number
                break
            sections.append(section)
            length += len(section)
    finally:
        document.close()

    return Contents(
        kind="pdf",
        text="\n\n".join(sections),
        images=images,
        page_count=page_count,
        first_page=offset + 1 if last > offset else None,
        last_page=last if last > offset else None,
        truncated=truncated,
    )


def _render(page, number: int) -> Image:
    width, height = page.get_size()
    scale = min(IMAGE_MAX_EDGE / max(width, height, 1), 3.0)
    bitmap = page.render(scale=scale)
    try:
        image = _encode(bitmap.to_pil())
    finally:
        bitmap.close()
    image.page = number
    return image
