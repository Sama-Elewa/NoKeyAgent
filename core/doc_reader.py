from __future__ import annotations

import importlib
from pathlib import Path

from core.sanitizer import strip_bom_and_invisible

DOC_EXTENSIONS = frozenset({".docx", ".pdf"})


class DocumentReadError(Exception):
    """Raised when an optional document cannot be read or its dependency is missing."""

    def __init__(self, message: str, *, missing_package: str | None = None) -> None:
        super().__init__(message)
        self.missing_package = missing_package


def is_supported_document(path: Path) -> bool:
    """Return True if path uses a supported optional document extension (.docx or .pdf)."""
    return path.suffix.lower() in DOC_EXTENSIONS


def _extract_docx(path: Path) -> str:
    try:
        docx_mod = importlib.import_module("docx")
    except ImportError as exc:
        raise DocumentReadError(
            "Optional dependency 'python-docx' is not installed, so .docx files cannot be read. "
            "Install it with: pip install python-docx",
            missing_package="python-docx",
        ) from exc

    try:
        doc = docx_mod.Document(str(path))
        parts: list[str] = [p.text for p in getattr(doc, "paragraphs", [])]
        for table in getattr(doc, "tables", []):
            for row in getattr(table, "rows", []):
                cells = [
                    str(getattr(cell, "text", "")).replace("\r\n", " ").replace("\n", " ").strip()
                    for cell in getattr(row, "cells", [])
                ]
                parts.append(" | ".join(cells))
        return strip_bom_and_invisible("\n".join(parts))
    except DocumentReadError:
        raise
    except Exception as exc:
        raise DocumentReadError(
            f"Failed to extract text from .docx file '{path.name}': {type(exc).__name__}: {exc}"
        ) from exc


def _extract_pdf(path: Path) -> str:
    try:
        pypdf_mod = importlib.import_module("pypdf")
    except ImportError as exc:
        raise DocumentReadError(
            "Optional dependency 'pypdf' is not installed, so .pdf files cannot be read. "
            "Install it with: pip install pypdf",
            missing_package="pypdf",
        ) from exc

    try:
        reader = pypdf_mod.PdfReader(str(path))
        if getattr(reader, "is_encrypted", False):
            decrypted = False
            try:
                decrypted = bool(reader.decrypt(""))
            except Exception:
                decrypted = False
            if not decrypted:
                raise DocumentReadError(
                    f"PDF file '{path.name}' is encrypted and cannot be read without a password."
                )
        pages: list[str] = []
        for idx, page in enumerate(getattr(reader, "pages", []), start=1):
            raw_text = page.extract_text() or ""
            pages.append(f"--- Page {idx} ---\n{raw_text.rstrip()}")
        return strip_bom_and_invisible("\n\n".join(pages))
    except DocumentReadError:
        raise
    except Exception as exc:
        raise DocumentReadError(
            f"Failed to extract text from .pdf file '{path.name}': {type(exc).__name__}: {exc}"
        ) from exc


def extract_document_text(path: Path) -> str:
    """Extract normalized UTF-8 text from a .docx or .pdf file using optional dependencies."""
    suffix = path.suffix.lower()
    if suffix == ".docx":
        return _extract_docx(path)
    if suffix == ".pdf":
        return _extract_pdf(path)
    raise DocumentReadError(f"Unsupported document format: {suffix or '(none)'}")
