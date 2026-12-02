import httpx
from bs4 import BeautifulSoup
from fastmcp import FastMCP
import logging
import json
import re
from pathlib import Path
from typing import Optional, List, Dict, Any, Union
from urllib.parse import quote_plus, urljoin, urlparse

from gravity_mcp_core import (
    AsyncClientPool,
    PersistentTTLCache,
    build_text_cache_entry,
    compact_result_envelope,
    create_async_client,
    download_and_extract_pdf_text,
    normalize_result_envelope,
    normalize_search_result,
    observe_operation,
    read_text_cache_entry,
    record_cache_event,
)

# Setup logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger("nssud-mcp")

NSSUD_WEB = "https://www.nssud.sk"
NSSUD_API_SEARCH = f"{NSSUD_WEB}/wp-json/nssud/v1/rozhodnutia/search"
NSSUD_ALLOWED_HOSTS = frozenset({"nssud.sk", "www.nssud.sk"})
TIMEOUT = 30.0
CACHE_TTL_SECONDS = 60 * 60 * 24
MAX_TEXT_CACHE_CHARS = 20000
MAX_CACHE_ENTRIES_PER_SECTION = 128
_HTTP_POOL = AsyncClientPool(lambda: create_async_client(timeout=TIMEOUT))

mcp = FastMCP(
    "NSSUD",
    instructions="NSS SR connector for collection and non-collection decisions from the official Supreme Administrative Court portal.",
    lifespan=_HTTP_POOL.lifespan,
)


class NssudUpstreamError(RuntimeError):
    """Raised when source completeness cannot be established."""


class NssudDecisionTextError(RuntimeError):
    """Raised when official decision text cannot be retrieved or extracted."""


_ERROR_TEXT_PREFIXES = (
    "chyba:",
    "chyba pri",
    "nebol nájdený",
    "text sa nepodarilo",
)

_SEARCH_CACHE: Dict[str, Dict[str, Any]] = {}
_TEXT_CACHE: Dict[str, str] = {}
_PERSISTENT_CACHE = PersistentTTLCache(
    "nssud_cache.json",
    sections=["search", "text"],
    ttl_seconds=CACHE_TTL_SECONDS,
    max_entries_per_section=MAX_CACHE_ENTRIES_PER_SECTION,
    hash_keys=True,
)


def _persistent_get(section: str, key: str) -> Optional[Any]:
    return _PERSISTENT_CACHE.get(section, key)


def _persistent_set(section: str, key: str, value: Any) -> None:
    _PERSISTENT_CACHE.set(section, key, value)


def _cached_text_entry(text: str) -> Dict[str, Any]:
    return build_text_cache_entry(text, MAX_TEXT_CACHE_CHARS)


def _read_cached_text(value: Any) -> tuple[Optional[str], bool]:
    return read_text_cache_entry(value, max_chars=MAX_TEXT_CACHE_CHARS)


def _is_usable_decision_text(value: Any) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    normalized = value.lstrip().casefold()
    return not any(normalized.startswith(prefix) for prefix in _ERROR_TEXT_PREFIXES)


def _is_official_nssud_url(value: str) -> bool:
    try:
        parsed = urlparse(value)
        return (
            parsed.scheme == "https"
            and parsed.hostname in NSSUD_ALLOWED_HOSTS
            and parsed.port in (None, 443)
            and parsed.username is None
            and parsed.password is None
        )
    except ValueError:
        return False

@mcp.tool()
async def search_decisions(
    query: Optional[str] = None,
    spisova_znacka: Optional[str] = None,
    vydania_od: Optional[str] = None,
    vydania_do: Optional[str] = None,
    include_official_collection: bool = True,
    page: int = 0,
    size: int = 15
) -> Dict[str, Any]:
    """
    Vyhľadávanie rozhodnutí Najvyššieho správneho súdu SR.
    Používa oficiálne vyhľadávanie NSS SR na nssud.sk.

    Výsledky zo Zbierky: source='nssud.sk (Zbierka)'
    Výsledky mimo Zbierky: source='nssud.sk'

    Args:
        query: Fulltextové vyhľadávanie.
        spisova_znacka: Spisová značka (napr. '1Sž/1/2022').
        vydania_od: Dátum vydania od (DD.MM.YYYY).
        vydania_do: Dátum vydania do (DD.MM.YYYY).
        include_official_collection: Či zahrnúť aj výsledky z oficiálnej Zbierky na nssud.sk.
        page: Strana (0-indexed).
        size: Počet výsledkov na stranu.

    CRITICAL AI INSTRUCTION: Po získaní výsledkov vyhľadávania z tohto nástroja MUSÍŠ prečítať
    obsah sľubných rozhodnutí pomocou get_decision_text. Nespoliehaj sa iba na stručné názvy výsledkov!
    """
    with observe_operation("tool.nssud.search_decisions"):
        results = []

        try:
            api_results = await _search_nssud_api(
                query=query,
                spisova_znacka=spisova_znacka,
                vydania_od=vydania_od,
                vydania_do=vydania_do,
                include_official_collection=include_official_collection,
                page=page,
                size=size,
            )
            results.extend(api_results)
        except Exception as exc:
            logger.error(f"Official NSSUD API search failed: {exc}")
            raise NssudUpstreamError(
                "Oficiálne vyhľadávanie NSS SR zlyhalo; úplnosť výsledkov nemožno overiť."
            ) from exc

        seen = set()
        unique_results = []
        for r in results:
            key = r.get("id") or r.get("url")
            if key not in seen:
                unique_results.append(r)
                seen.add(key)

        return compact_result_envelope(normalize_result_envelope({"results": unique_results}))


def _single_filter(label: str, value: str) -> Dict[str, Any]:
    return {"type": "single", "label": label, "values": [value], "raw": [value]}


def _multi_filter(label: str, values: List[str]) -> Dict[str, Any]:
    return {"type": "multi", "label": label, "values": values, "raw": values}


async def _search_nssud_api(
    query: Optional[str],
    spisova_znacka: Optional[str],
    vydania_od: Optional[str],
    vydania_do: Optional[str],
    include_official_collection: bool,
    page: int,
    size: int,
) -> List[Dict[str, Any]]:
    cache_key = json.dumps(
        {
            "query": query,
            "spisova_znacka": spisova_znacka,
            "vydania_od": vydania_od,
            "vydania_do": vydania_do,
            "include_official_collection": include_official_collection,
            "page": page,
            "size": size,
        },
        ensure_ascii=True,
        sort_keys=True,
    )
    cached = _SEARCH_CACHE.get(cache_key)
    if cached is not None:
        record_cache_event("nssud.search", "memory_hit")
        return list(cached["results"])
    persistent_cached = _persistent_get("search", cache_key)
    if persistent_cached is not None:
        record_cache_event("nssud.search", "persistent_hit")
        _SEARCH_CACHE[cache_key] = {"results": list(persistent_cached)}
        return list(persistent_cached)
    record_cache_event("nssud.search", "miss")

    filters: Dict[str, Any] = {}
    if query:
        filters["full_text"] = _single_filter("Fulltext", query)
    if spisova_znacka:
        filters["spis_znacka"] = _multi_filter("Spisová značka", [spisova_znacka])
    if vydania_od:
        filters["date_from"] = _single_filter("Dátum rozhodnutia od", vydania_od)
    if vydania_do:
        filters["date_to"] = _single_filter("Dátum rozhodnutia do", vydania_do)

    payload = {
        "page": page + 1,  # portal API is 1-indexed
        "perPage": size,
        "sort": "date_desc",
        "filters": filters,
        "includeTotal": True,
    }

    async with _HTTP_POOL.lease() as client:
        response = await client.post(NSSUD_API_SEARCH, json=payload)
        response.raise_for_status()
        data = response.json()

    results: List[Dict[str, Any]] = []
    for item in data.get("items", []):
        is_zbierkove = bool(item.get("is_zbierkove"))
        if not include_official_collection and is_zbierkove:
            continue

        spzn = item.get("spis")
        ecli = item.get("ecli")
        datum = item.get("datumrozhodnutia")
        source = "nssud.sk (Zbierka)" if is_zbierkove else "nssud.sk"
        nazov = f"Rozhodnutie {spzn}" if spzn else (ecli or "Rozhodnutie NSS SR")
        primary_url = item.get("pdf_zr_url") if is_zbierkove and item.get("pdf_zr_url") else item.get("pdf_url")

        results.append(normalize_search_result({
            "id": ecli,
            "nazov": nazov,
            "datum_vydania": datum,
            "spisova_znacka": spzn,
            "url": primary_url,
            "source": source,
            "ecli": ecli,
            "ics": item.get("ics"),
            "pravna_veta": item.get("ZR_pravna_veta") or item.get("pravna_veta"),
            "hesla": item.get("keywords_clean") or [],
            "pdf_url": item.get("pdf_url"),
            "pdf_zr_url": item.get("pdf_zr_url"),
            "has_rsos": bool(item.get("has_rsos")),
        }, id=ecli or primary_url, title=nazov, url=primary_url, source=source, date=datum, text_tool="get_decision_text", document_type="case-law"))

    _SEARCH_CACHE[cache_key] = {"results": list(results)}
    _persistent_set("search", cache_key, results)
    return results

async def _search_nssud_collection(query: str) -> List[Dict[str, Any]]:
    """Scrapes nssud.sk searching for the query in annual collection pages."""
    results = []
    # WordPress search as a first pass
    search_url = f"{NSSUD_WEB}/?s={quote_plus(query)}"
    try:
        async with _HTTP_POOL.lease() as client:
            response = await client.get(search_url)
            response.raise_for_status()
            soup = BeautifulSoup(response.text, 'html.parser')
            
            # WP search results usually in <article> or <div class="post-item">
            for link in soup.select('article a[href], .post-item a[href], .search-result a[href]'):
                href = link.get('href')
                title = link.get_text(strip=True)
                if href and title and (NSSUD_WEB in href or href.startswith('/')):
                    full_url = urljoin(NSSUD_WEB, href)
                    if any(x in full_url.lower() or x in title.lower() for x in ['zbierka', 'rozhodnutie', 'stanovisko']):
                        results.append(normalize_search_result({
                            "nazov": title,
                            "url": full_url,
                            "source": "nssud.sk (Zbierka)"
                        }, id=full_url, title=title, url=full_url, source="nssud.sk (Zbierka)", text_tool="get_decision_text", document_type="case-law"))
    except Exception as e:
        logger.warning(f"nssud.sk search failed: {e}")
    
    return results

@mcp.tool()
async def get_decision_text(id_or_url: str, start_char: int = 0, max_chars: int = 15000) -> str:
    """
    Získa text rozhodnutia z URL na nssud.sk alebo z priameho PDF URL. Umožňuje stránkovanie veľkých dokumentov.
    """
    with observe_operation("tool.nssud.get_decision_text"):
        if not _is_official_nssud_url(id_or_url):
            raise ValueError("URL musí používať HTTPS a patriť doméne nssud.sk")
        cached_prefix = False
        cached = _TEXT_CACHE.get(id_or_url)
        if cached is not None and not _is_usable_decision_text(cached):
            _TEXT_CACHE.pop(id_or_url, None)
            cached = None
        if cached is not None:
            record_cache_event("nssud.text", "memory_hit")
        if cached is None:
            persistent_value = _persistent_get("text", id_or_url)
            cached_text, is_truncated = _read_cached_text(persistent_value)
            if (
                _is_usable_decision_text(cached_text)
                and (not is_truncated or start_char + max_chars <= len(cached_text))
            ):
                record_cache_event("nssud.text", "persistent_hit")
                cached = cached_text
                cached_prefix = is_truncated
                if not cached_prefix:
                    _TEXT_CACHE[id_or_url] = cached_text
        if cached is None:
            record_cache_event("nssud.text", "miss")
            full_text = await _get_text_from_url(id_or_url)
            if not _is_usable_decision_text(full_text):
                raise NssudDecisionTextError(
                    "Oficiálny dokument neobsahuje použiteľný text rozhodnutia."
                )
            _TEXT_CACHE[id_or_url] = full_text
            _persistent_set("text", id_or_url, _cached_text_entry(full_text))
        else:
            full_text = cached

        chunk = full_text[start_char:start_char + max_chars]
        if cached_prefix:
            return chunk + (
                f"\n\n--- [Zobrazené znaky {start_char} až {start_char + len(chunk)} "
                "z uloženého začiatku rozhodnutia. Celkový počet znakov neznámy.] ---"
            )
        if len(full_text) > max_chars:
            return chunk + f"\n\n--- [Zobrazené znaky {start_char} až {start_char + len(chunk)} z celkového počtu {len(full_text)}] ---"
        return chunk

async def _get_text_from_url(url: str) -> str:
    if not _is_official_nssud_url(url):
        raise ValueError("URL must use HTTPS and belong to nssud.sk")
    try:
        async with _HTTP_POOL.lease() as client:
            response = await _get_official_response(client, url)
            response.raise_for_status()
            
            if "application/pdf" in response.headers.get("content-type", "").lower():
                return await _download_and_extract_pdf(url)
                
            soup = BeautifulSoup(response.text, 'html.parser')
            # Look for PDF links on the page
            pdf_link = soup.find("a", href=lambda x: x and ".pdf" in x.lower())
            if pdf_link:
                pdf_url = urljoin(url, pdf_link["href"])
                if not _is_official_nssud_url(pdf_url):
                    raise NssudDecisionTextError(
                        "Odkaz na PDF nevedie na oficiálnu doménu nssud.sk."
                    )
                return await _download_and_extract_pdf(pdf_url)

        raise NssudDecisionTextError("Na oficiálnej stránke nebol nájdený odkaz na PDF dokument.")
    except NssudDecisionTextError:
        raise
    except Exception as exc:
        logger.warning(f"Chyba pri získavaní textu z URL: {exc}")
        raise NssudDecisionTextError(
            "Text rozhodnutia sa nepodarilo načítať z oficiálneho zdroja."
        ) from exc

async def _download_and_extract_pdf(pdf_url: str) -> str:
    if not _is_official_nssud_url(pdf_url):
        raise ValueError("PDF URL must use HTTPS and belong to nssud.sk")
    try:
        text = await download_and_extract_pdf_text(
            pdf_url,
            timeout=TIMEOUT,
            record_event=lambda event: record_cache_event("nssud.extraction", event),
            validate_url=_is_official_nssud_url,
        )
        if not _is_usable_decision_text(text):
            raise NssudDecisionTextError("Text sa nepodarilo vyextrahovať z PDF dokumentu.")
        return text
    except NssudDecisionTextError:
        record_cache_event("nssud.extraction", "empty_result")
        raise
    except Exception as exc:
        record_cache_event("nssud.extraction", "download_or_parse_error")
        raise NssudDecisionTextError(
            "PDF rozhodnutia sa nepodarilo stiahnuť alebo spracovať."
        ) from exc


async def _get_official_response(client: Any, url: str) -> Any:
    current_url = url
    for _ in range(6):
        if not _is_official_nssud_url(current_url):
            raise ValueError("URL must use HTTPS and belong to nssud.sk")
        response = await client.get(current_url)
        if not response.is_redirect:
            if not _is_official_nssud_url(str(response.url)):
                raise ValueError("Final URL must use HTTPS and belong to nssud.sk")
            return response
        location = response.headers.get("location")
        if not location:
            return response
        current_url = urljoin(str(response.url), location)
    raise ValueError("Redirect limit exceeded")

def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
