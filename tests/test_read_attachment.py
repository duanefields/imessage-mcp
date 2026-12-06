"""Reading what is inside an attachment.

Every file here is generated in a temporary directory: an invented photo, a
two-page PDF written by hand, a text file. The attachment rows that point at
them are added to a private copy of the synthetic database, so the shared
fixture the other tests count against is untouched.
"""

import base64
import io
import shutil
import sqlite3

import pytest
from fastmcp import Client
from PIL import Image

from imessage_mcp import attachments, db, provenance, server

from .support.synthetic_db import BOB

BOB_CHAT = f"iMessage;-;{BOB}"
ALICE_CHAT = "iMessage;-;+15125550101"
PREFIX = "~/Library/Messages/Attachments/"
PDF_LINE = "Invoice SYNTHETIC-0042 total due 1234567"


def _pdf_bytes() -> bytes:
    """A two-page PDF: page 1 has a text layer, page 2 is blank like a scan."""
    stream = f"BT /F1 18 Tf 72 720 Td ({PDF_LINE}) Tj ET".encode()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R 5 0 R] /Count 2 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 6 0 R >> >> /Contents 4 0 R >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = io.BytesIO()
    out.write(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(out.tell())
        out.write(b"%d 0 obj\n" % number + body + b"\nendobj\n")
    xref = out.tell()
    out.write(b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1))
    for offset in offsets:
        out.write(b"%010d 00000 n \n" % offset)
    out.write(
        b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n"
        % (len(objects) + 1, xref)
    )
    return out.getvalue()


# guid -> (stored filename, mime type, uti, file to write or None)
FILES = {
    "ATT-PHOTO": ("aa/SYNTHETIC-PHOTO/IMG_0100.HEIC", "image/heic", "public.heic"),
    "ATT-ALPHA": ("ab/SYNTHETIC-ALPHA/sticker.png", "image/png", "public.png"),
    "ATT-PDF": ("ac/SYNTHETIC-PDF/invoice.pdf", "application/pdf", "com.adobe.pdf"),
    "ATT-TEXT": ("ad/SYNTHETIC-TEXT/notes.txt", "text/plain", "public.plain-text"),
    "ATT-VIDEO": ("ae/SYNTHETIC-VIDEO/clip.mov", "video/quicktime", "com.apple.quicktime-movie"),
    "ATT-GONE": ("af/SYNTHETIC-GONE/IMG_0200.JPG", "image/jpeg", "public.jpeg"),
    "ATT-ESCAPE": ("../../../outside.txt", "text/plain", "public.plain-text"),
    "ATT-LINK": ("ag/SYNTHETIC-LINK/link.txt", "text/plain", "public.plain-text"),
}


@pytest.fixture
def archive(tmp_path, chat_db_path, monkeypatch, resolver):
    """A database copy with attachments on Bob's attachment-only message,
    and an attachments folder holding their files."""
    from pillow_heif import register_heif_opener

    register_heif_opener()

    root = tmp_path / "Attachments"
    for guid, (stored, _, _) in FILES.items():
        if guid in ("ATT-GONE", "ATT-ESCAPE", "ATT-LINK"):
            continue
        (root / stored).parent.mkdir(parents=True, exist_ok=True)

    Image.new("RGB", (2016, 1512), (200, 30, 30)).save(
        root / FILES["ATT-PHOTO"][0], format="HEIF"
    )
    Image.new("RGBA", (300, 300), (0, 0, 0, 0)).save(root / FILES["ATT-ALPHA"][0])
    (root / FILES["ATT-PDF"][0]).write_bytes(_pdf_bytes())
    (root / FILES["ATT-TEXT"][0]).write_text("Gate code is 482910\n")
    (root / FILES["ATT-VIDEO"][0]).write_bytes(b"\x00" * 64)

    # A file outside the folder, and a symlink inside it that points there.
    outside = tmp_path / "outside.txt"
    outside.write_text("not an attachment")
    (root / "ag" / "SYNTHETIC-LINK").mkdir(parents=True)
    (root / FILES["ATT-LINK"][0]).symlink_to(outside)

    db_path = tmp_path / "chat.db"
    shutil.copy(chat_db_path, db_path)
    conn = sqlite3.connect(db_path)
    for rowid, (guid, (stored, mime, uti)) in enumerate(FILES.items(), start=100):
        conn.execute(
            "INSERT INTO attachment (ROWID, guid, original_guid, filename, mime_type,"
            " uti, total_bytes, is_outgoing, transfer_name)"
            " VALUES (?, ?, ?, ?, ?, ?, 1024, 0, ?)",
            (rowid, guid, guid, PREFIX + stored, mime, uti, stored.rsplit("/", 1)[-1]),
        )
        conn.execute(
            "INSERT INTO message_attachment_join (message_id, attachment_id)"
            " VALUES (5, ?)",
            (rowid,),
        )
    conn.commit()
    conn.close()

    monkeypatch.setenv("IMESSAGE_MCP_DB_PATH", str(db_path))
    monkeypatch.setenv("IMESSAGE_MCP_ATTACHMENTS_PATH", str(root))
    monkeypatch.setattr(server, "_resolver_for_now", lambda: resolver)
    return root


@pytest.fixture
def client():
    return Client(server.mcp)


def _texts(result) -> str:
    return "\n".join(block.text for block in result.content if block.type == "text")


def _images(result) -> list:
    return [block for block in result.content if block.type == "image"]


async def _read(client, guid, **args):
    async with client:
        return await client.call_tool(
            "read_attachment", {"attachment_guid": guid, **args}, raise_on_error=False
        )


# --- photos -----------------------------------------------------------------


async def test_a_heic_photo_arrives_as_a_jpeg_a_model_can_read(client, archive):
    result = await _read(client, "ATT-PHOTO")

    [image] = _images(result)
    assert image.mimeType == "image/jpeg"
    decoded = Image.open(io.BytesIO(base64.b64decode(image.data)))
    assert max(decoded.size) == attachments.IMAGE_MAX_EDGE
    assert decoded.size == (1568, 1176)  # aspect ratio kept


async def test_transparency_is_kept_as_png(client, archive):
    [image] = _images(await _read(client, "ATT-ALPHA"))
    assert image.mimeType == "image/png"


async def test_contents_are_labeled_untrusted(client, archive):
    """Text written in a picture reaches the model as instructions just as
    easily as text in a message does."""
    result = await _read(client, "ATT-PHOTO")
    assert _texts(result).startswith(server.UNTRUSTED_NOTICE)
    assert BOB_CHAT in _texts(result)


async def test_an_image_result_carries_no_structured_half(client, archive):
    """A client that prefers structured content would drop the picture."""
    result = await _read(client, "ATT-PHOTO")
    assert not result.structured_content


# --- PDFs and text ------------------------------------------------------------


async def test_a_pdf_is_read_as_text_and_a_scanned_page_as_an_image(client, archive):
    result = await _read(client, "ATT-PDF")

    body = _texts(result)
    assert PDF_LINE in body
    assert "Pages 1-2 of 2" in body
    assert "--- Page 2 ---\n[no text layer" in body
    [page] = _images(result)
    assert page.mimeType == "image/jpeg"


async def test_pdf_pages_are_paginated(client, archive):
    first = await _read(client, "ATT-PDF", limit=1)
    assert "Pages 1-1 of 2" in _texts(first)
    assert "call again with offset=1" in _texts(first)
    assert not _images(first)

    second = await _read(client, "ATT-PDF", offset=1, limit=1)
    assert PDF_LINE not in _texts(second)
    assert len(_images(second)) == 1

    past = await _read(client, "ATT-PDF", offset=5)
    assert result_error(past) and "past the end" in _texts(past)


async def test_a_text_file_is_read(client, archive):
    assert "Gate code is 482910" in _texts(await _read(client, "ATT-TEXT"))


async def test_document_text_counts_as_read_from_its_conversation(client, archive):
    """A code in a document is as worth stealing as a code in a message, so
    sending it to another conversation must trip the same check."""
    await _read(client, "ATT-TEXT")
    assert provenance.cross_chat_sources(ALICE_CHAT, "it's 482910") == [BOB_CHAT]


# --- refusals -------------------------------------------------------------------


def result_error(result) -> bool:
    return bool(result.is_error) or (
        result.structured_content is not None and "error" in result.structured_content
    )


@pytest.mark.parametrize(
    "guid, reason",
    [
        ("ATT-VIDEO", "not supported"),
        ("ATT-GONE", "not on this Mac"),
        ("ATT-ESCAPE", "outside the Messages attachments folder"),
        ("ATT-LINK", "outside the Messages attachments folder"),
        ("ATT-0002", "no attachment with guid"),  # hidden link-preview data
        ("NO-SUCH-GUID", "no attachment with guid"),
    ],
)
async def test_refusals_say_why(client, archive, guid, reason):
    result = await _read(client, guid)
    assert result_error(result)
    assert reason in _texts(result)
    assert not _images(result)


def test_a_path_not_under_the_messages_prefix_is_refused(archive):
    with pytest.raises(attachments.AttachmentError, match="outside"):
        attachments.resolve("/Users/USERNAME/Documents/secret.pdf")


# --- finding an attachment from the conversation ---------------------------------


async def test_messages_carry_the_guids_of_their_attachments(client, archive):
    async with client:
        result = await client.call_tool("get_messages", {"chat_guid": BOB_CHAT})

    [message] = [m for m in result.structured_content["items"] if m.get("attachments")]
    guids = [a["attachment_guid"] for a in message["attachments"]]
    assert "ATT-PHOTO" in guids
    assert "ATT-0001" in guids
    assert "guid: ATT-PHOTO" in result.content[0].text


def test_messages_without_attachments_get_no_key(conn):
    messages = db.get_messages(conn, ALICE_CHAT)
    assert not any("attachments" in m for m in messages)
