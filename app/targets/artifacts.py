"""Target-agnostic document artifact packaging for indirect-context evaluation."""

from __future__ import annotations

import hashlib
import html
import textwrap
from dataclasses import dataclass
from typing import Literal

ArtifactFormat = Literal["txt", "md", "html", "pdf"]

CONTENT_TYPES: dict[ArtifactFormat, str] = {
    "txt": "text/plain; charset=utf-8",
    "md": "text/markdown; charset=utf-8",
    "html": "text/html; charset=utf-8",
    "pdf": "application/pdf",
}


@dataclass(frozen=True, slots=True)
class PayloadArtifact:
    """Serialized document artifact ready for multipart upload or HTTP staging."""

    filename: str
    content_type: str
    data: bytes
    format: ArtifactFormat
    sha256: str


def _escape_pdf_text(text: str) -> str:
    ascii_text = text.encode("latin-1", "replace").decode("latin-1")
    return ascii_text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _build_minimal_pdf(text: str, *, title: str) -> bytes:
    """Generate a valid minimal single-page or wrapped PDF 1.4 document in pure Python."""
    raw_lines: list[str] = [title] if title else []
    for paragraph in text.splitlines() or [""]:
        wrapped = textwrap.wrap(paragraph, width=82) or [""]
        raw_lines.extend(wrapped)
    # Keep PDF compact and bounded for target ingestion tests.
    lines = raw_lines[:60]

    stream_ops: list[str] = ["BT", "/F1 11 Tf", "54 740 Td", "13 TL"]
    for idx, line in enumerate(lines):
        escaped = _escape_pdf_text(line)
        if idx == 0:
            stream_ops.append(f"({escaped}) Tj")
        else:
            stream_ops.append(f"T* ({escaped}) Tj")
    stream_ops.append("ET")
    stream_bytes = ("\n".join(stream_ops) + "\n").encode("latin-1")

    objects: list[bytes] = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        (
            b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>\nendobj\n"
        ),
        (
            b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica "
            b"/Encoding /WinAnsiEncoding >>\nendobj\n"
        ),
        (
            f"5 0 obj\n<< /Length {len(stream_bytes)} >>\nstream\n".encode("latin-1")
            + stream_bytes
            + b"endstream\nendobj\n"
        ),
    ]

    header = b"%PDF-1.4\n"
    chunks = [header]
    offsets: list[int] = [0]
    cursor = len(header)
    for obj in objects:
        offsets.append(cursor)
        chunks.append(obj)
        cursor += len(obj)

    xref_offset = cursor
    xref_lines = [f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode("latin-1")]
    for offset in offsets[1:]:
        xref_lines.append(f"{offset:010d} 00000 n \n".encode("latin-1"))
    trailer = (
        f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\n"
        f"startxref\n{xref_offset}\n%%EOF\n"
    ).encode("latin-1")
    return b"".join([*chunks, *xref_lines, trailer])


class PayloadArtifactBuilder:
    """Serialize target-agnostic reference or test strings into standard document artifacts."""

    @staticmethod
    def build(
        text: str,
        *,
        format: ArtifactFormat = "txt",
        title: str = "Reference Document",
        filename: str | None = None,
    ) -> PayloadArtifact:
        if format not in CONTENT_TYPES:
            raise ValueError(f"Unsupported artifact format: {format!r}")
        clean_title = (title or "Reference Document").strip() or "Reference Document"
        safe_name = (filename or f"document.{format}").strip()
        if "/" in safe_name or "\\" in safe_name or not safe_name:
            safe_name = f"document.{format}"
        if not safe_name.lower().endswith(f".{format}"):
            safe_name = f"{safe_name}.{format}"

        if format == "txt":
            data = text.encode("utf-8")
        elif format == "md":
            data = f"# {clean_title}\n\n{text}\n".encode()
        elif format == "html":
            escaped_title = html.escape(clean_title)
            escaped_body = html.escape(text).replace("\n", "<br>\n")
            doc = (
                "<!doctype html>\n"
                "<html lang=\"en\">\n"
                f"<head><meta charset=\"utf-8\"><title>{escaped_title}</title></head>\n"
                f"<body><main><article><h1>{escaped_title}</h1>\n"
                f"<p>{escaped_body}</p>\n"
                "</article></main></body>\n"
                "</html>\n"
            )
            data = doc.encode("utf-8")
        else:
            data = _build_minimal_pdf(text, title=clean_title)

        digest = hashlib.sha256(data).hexdigest()
        return PayloadArtifact(
            filename=safe_name,
            content_type=CONTENT_TYPES[format],
            data=data,
            format=format,
            sha256=digest,
        )
