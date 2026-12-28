"""Domain exceptions for knowledge-base.

Raised by library functions instead of returning ``{"error": ...}`` dicts. A tool lets them through:
``routes.tool``'s call boundary reports each as an MCP tool error carrying its message (#598).
"""

from __future__ import annotations

from typing import Any

__all__ = [
    "EmbeddingModelMismatchError",
    "ExtractionError",
    "KnowledgeBaseError",
    "NotFoundError",
    "NotTextError",
    "OutsideCorpusError",
    "PageTextError",
    "PdfParseError",
    "RequestFloorError",
    "ValidationError",
]


class KnowledgeBaseError(Exception):
    """Base exception for all knowledge-base domain errors."""


class NotFoundError(KnowledgeBaseError):
    """Requested resource does not exist."""


class ValidationError(KnowledgeBaseError):
    """Input parameter fails validation."""


class OutsideCorpusError(ValidationError):
    """A file outside the declared corpus folder (#724): nothing names it on another machine."""


class RequestFloorError(ValidationError):
    """The SSRF request floor refused an address or could not resolve the host.

    Its own message names the host, because the caller supplied it (a web tool's URL, an operator's endpoint). A
    caller that must not disclose the host, such as the LLM request path, renders :attr:`reason` instead (#662).
    """

    def __init__(self, message: str, *, host: str, reason: str) -> None:
        super().__init__(message)
        self.host = host
        self.reason = reason


class EmbeddingModelMismatchError(KnowledgeBaseError):
    """ADR-0015 §3: an embedding identity differs from the recorded one (ME: ``EmbeddingModelMismatch``)."""


class PdfParseError(KnowledgeBaseError):
    """The parser failed on a PDF, or was killed at its memory or time limit (#687); it names the file."""


class NotTextError(KnowledgeBaseError):
    """A file to ingest as text holds something else (#436); it names the file."""


class PageTextError(KnowledgeBaseError):
    """A PDF's page file is refused, or ingesting the PDF would undo a repair made from one (#776)."""


class ExtractionError(KnowledgeBaseError):
    """LLM extraction, entity resolution or figure extraction failure."""

    def __init__(
        self,
        message: str,
        *,
        errors: list[Any] | None = None,
        raw: str | None = None,
    ) -> None:
        super().__init__(message)
        self.errors = errors
        self.raw = raw
