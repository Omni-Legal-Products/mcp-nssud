from __future__ import annotations

import asyncio
import io
import re
import subprocess
from collections.abc import Callable
from urllib.parse import urljoin

from pypdf import PdfReader

from .http import create_async_client


DEFAULT_MAX_PDF_BYTES = 25 * 1024 * 1024
DEFAULT_MAX_PDF_PAGES = 400
_ALLOWED_PDF_CONTENT_TYPES = (
    "application/pdf",
    "application/x-pdf",
    "application/acrobat",
    "applications/vnd.pdf",
    "application/octet-stream",
    "binary/octet-stream",
    "application/download",
    "application/force-download",
    "text/pdf",
)


def is_pdf_url(value: str) -> bool:
    return ".pdf" in (value or "").split("?", 1)[0].lower()


async def download_pdf_bytes(
    pdf_url: str,
    *,
    timeout: float,
    verify: bool = True,
    headers: dict[str, str] | None = None,
    max_retries: int = 2,
    range_chunk_size: int = 65536,
    validate_url: Callable[[str], bool] | None = None,
    max_redirects: int = 5,
    max_bytes: int = DEFAULT_MAX_PDF_BYTES,
    retry_backoff_seconds: float = 0.25,
) -> bytes:
    if max_retries < 1:
        raise ValueError("max_retries must be at least 1")
    if retry_backoff_seconds < 0:
        raise ValueError("retry_backoff_seconds must not be negative")
    if max_bytes < 1:
        raise ValueError("max_bytes must be positive")
    if validate_url is not None and not validate_url(pdf_url):
        raise ValueError("PDF URL is not permitted")
    for attempt in range(1, max_retries + 1):
        try:
            async with create_async_client(
                timeout=timeout,
                verify=verify,
                follow_redirects=False,
                headers=headers,
            ) as client:
                current_url = pdf_url
                for _ in range(max_redirects + 1):
                    async with client.stream("GET", current_url) as response:
                        if getattr(response, "is_redirect", False):
                            location = response.headers.get("location")
                            if not location:
                                raise ValueError("PDF redirect response has no location")
                            current_url = urljoin(str(response.url), location)
                            if validate_url is not None and not validate_url(current_url):
                                raise ValueError("PDF redirect URL is not permitted")
                            continue

                        if validate_url is not None and not validate_url(str(response.url)):
                            raise ValueError("Final PDF URL is not permitted")
                        response.raise_for_status()
                        _validate_pdf_response_headers(response.headers, max_bytes=max_bytes)
                        content = bytearray()
                        async for chunk in response.aiter_bytes():
                            content.extend(chunk)
                            if len(content) > max_bytes:
                                raise ValueError(f"PDF exceeds maximum size of {max_bytes} bytes")
                        return _validate_pdf_payload(bytes(content), max_bytes=max_bytes)
                else:
                    raise ValueError("PDF redirect limit exceeded")
        except ValueError:
            raise
        except Exception as exc:
            if validate_url is None and "peer closed connection without sending complete message body" in str(exc):
                try:
                    return await _download_pdf_bytes_with_curl_ranges(
                        pdf_url,
                        timeout=timeout,
                        range_chunk_size=range_chunk_size,
                        max_bytes=max_bytes,
                    )
                except Exception:
                    if attempt == max_retries:
                        raise
            elif attempt == max_retries:
                raise
            if retry_backoff_seconds:
                await asyncio.sleep(retry_backoff_seconds * (2 ** (attempt - 1)))

    raise RuntimeError(f"PDF download failed after {max_retries} attempts: {pdf_url}")


async def extract_pdf_text(
    pdf_content: bytes,
    *,
    ocr_languages: str = "slk+eng",
    record_event: Callable[[str], None] | None = None,
    max_bytes: int = DEFAULT_MAX_PDF_BYTES,
    max_pages: int = DEFAULT_MAX_PDF_PAGES,
) -> str:
    return await asyncio.to_thread(
        _extract_pdf_text_sync,
        pdf_content,
        ocr_languages=ocr_languages,
        record_event=record_event,
        max_bytes=max_bytes,
        max_pages=max_pages,
    )


def _extract_pdf_text_sync(
    pdf_content: bytes,
    *,
    ocr_languages: str,
    record_event: Callable[[str], None] | None,
    max_bytes: int,
    max_pages: int,
) -> str:
    if max_pages < 1:
        raise ValueError("max_pages must be positive")
    _validate_pdf_payload(pdf_content, max_bytes=max_bytes)
    with io.BytesIO(pdf_content) as f:
        reader = PdfReader(f)
        if len(reader.pages) > max_pages:
            raise ValueError(f"PDF exceeds maximum page count of {max_pages}")
        text = "\n".join((page.extract_text() or "") for page in reader.pages).strip()
        if text:
            if record_event:
                record_event("pdf_success")
            return text

    if record_event:
        record_event("ocr_fallback")
    try:
        from pdf2image import convert_from_bytes
        import pytesseract

        images = convert_from_bytes(pdf_content)
        ocr_text = "\n".join(
            pytesseract.image_to_string(img, lang=ocr_languages) for img in images
        ).strip()
        if ocr_text:
            if record_event:
                record_event("ocr_success")
            return ocr_text
    except ImportError:
        if record_event:
            record_event("ocr_unavailable")
    except Exception:
        if record_event:
            record_event("ocr_error")

    if record_event:
        record_event("empty_result")
    return ""


async def download_and_extract_pdf_text(
    pdf_url: str,
    *,
    timeout: float,
    verify: bool = True,
    headers: dict[str, str] | None = None,
    max_retries: int = 2,
    ocr_languages: str = "slk+eng",
    record_event: Callable[[str], None] | None = None,
    validate_url: Callable[[str], bool] | None = None,
    max_bytes: int = DEFAULT_MAX_PDF_BYTES,
    max_pages: int = DEFAULT_MAX_PDF_PAGES,
) -> str:
    pdf_content = await download_pdf_bytes(
        pdf_url,
        timeout=timeout,
        verify=verify,
        headers=headers,
        max_retries=max_retries,
        validate_url=validate_url,
        max_bytes=max_bytes,
    )
    return await extract_pdf_text(
        pdf_content,
        ocr_languages=ocr_languages,
        record_event=record_event,
        max_bytes=max_bytes,
        max_pages=max_pages,
    )


async def _download_pdf_bytes_with_curl_ranges(
    pdf_url: str,
    *,
    timeout: float,
    range_chunk_size: int,
    max_bytes: int,
) -> bytes:
    def _run() -> bytes:
        base_cmd = [
            "curl",
            "-L",
            "--fail",
            "--silent",
            "--show-error",
            "--max-time",
            str(int(timeout)),
            "--max-filesize",
            str(max_bytes),
        ]
        try:
            completed = subprocess.run(
                [*base_cmd, pdf_url],
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            return _validate_pdf_payload(completed.stdout, max_bytes=max_bytes)
        except subprocess.CalledProcessError:
            head = subprocess.run(
                ["curl", "-sS", "-I", "-L", "--max-time", str(int(timeout)), pdf_url],
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            lengths = [
                int(match.group(1))
                for match in re.finditer(r"(?im)^content-length:\s*(\d+)\s*$", head.stdout)
            ]
            if not lengths:
                raise

            total = lengths[-1]
            if total > max_bytes:
                raise ValueError(f"PDF exceeds maximum size of {max_bytes} bytes")
            chunks = bytearray()
            for start in range(0, total, range_chunk_size):
                end = min(start + range_chunk_size - 1, total - 1)
                part = subprocess.run(
                    [*base_cmd, "-r", f"{start}-{end}", pdf_url],
                    check=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                chunks.extend(part.stdout)
            return _validate_pdf_payload(bytes(chunks), max_bytes=max_bytes)

    return await asyncio.to_thread(_run)


def _validate_pdf_response_headers(headers: object, *, max_bytes: int) -> None:
    content_length = getattr(headers, "get", lambda *_: None)("content-length")
    if content_length:
        try:
            declared_size = int(content_length)
        except (TypeError, ValueError) as exc:
            raise ValueError("Invalid PDF Content-Length header") from exc
        if declared_size > max_bytes:
            raise ValueError(f"PDF exceeds maximum size of {max_bytes} bytes")

    content_type = str(getattr(headers, "get", lambda *_: "")("content-type", ""))
    normalized_type = content_type.split(";", 1)[0].strip().casefold()
    if normalized_type and normalized_type not in _ALLOWED_PDF_CONTENT_TYPES:
        raise ValueError(f"Unexpected PDF content type: {normalized_type}")


def _validate_pdf_payload(payload: bytes, *, max_bytes: int) -> bytes:
    if not payload:
        raise ValueError("PDF response is empty")
    if len(payload) > max_bytes:
        raise ValueError(f"PDF exceeds maximum size of {max_bytes} bytes")
    if b"%PDF-" not in payload[:1024]:
        raise ValueError("Response payload is not a PDF document")
    return payload
