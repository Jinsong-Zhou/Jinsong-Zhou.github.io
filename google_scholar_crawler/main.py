"""Fetch the Google Scholar profile and write it to web/src/data/scholar.json.

The 3D résumé reads publications from that file, so re-running this script
(the GitHub Action does it daily) keeps the works gallery in sync with Google
Scholar without requiring any paid API key.

Strategy:
- Fetch profile metrics (citations, h-index, i10-index) and publication counts
  from Google Scholar (direct connection first, then free-proxy fallback).
- Enrich missing publication metadata (authors, URL, abstract) via free,
  keyless academic APIs (arXiv and OpenAlex), only calling scholarly.fill(pub)
  as a last resort. This keeps Google Scholar requests minimal and recovers
  metadata even when Scholar's citation detail pages serve bot verification.
- Never overwrite good data on failure. When SCHOLAR_SOFT_FAIL=1 (used on
  scheduled CI runs) and a valid snapshot already exists, transient Google
  Scholar blocks log a warning and exit 0 instead of failing the workflow.
"""

import inspect
import json
import os
import re
import sys
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

import requests
from scholarly import ProxyGenerator, scholarly

SCHOLAR_ID = os.environ.get("GOOGLE_SCHOLAR_ID", "9GlGW1MAAAAJ")
OUT_PATH = os.environ.get(
    "SCHOLAR_OUT",
    os.path.join(os.path.dirname(__file__), "..", "web", "src", "data", "scholar.json"),
)
SOFT_FAIL = os.environ.get("SCHOLAR_SOFT_FAIL", "").strip().lower() in ("1", "true", "yes")
HTTP_HEADERS = {
    "User-Agent": "Jinsong-Zhou.github.io-scholar-sync/1.0 (https://jinsong-zhou.github.io)"
}


def clean_authors(raw: str) -> list:
    """'A Foo and B Bar' -> ['A Foo', 'B Bar']."""
    if not raw:
        return []
    return [a.strip() for a in re.split(r"\s+and\s+", raw) if a.strip()]


def venue_of(bib: dict) -> str:
    for key in ("venue", "journal", "conference", "booktitle", "publisher"):
        v = bib.get(key)
        if v and v.lower() not in ("na", "n/a"):
            return v
    return ""


def year_of(bib: dict):
    y = bib.get("pub_year") or bib.get("year")
    try:
        return int(y)
    except (TypeError, ValueError):
        return None


def _norm_title(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (title or "").lower()).strip()


def _extract_arxiv_id(*texts: str) -> str:
    for text in texts:
        if not text:
            continue
        m = re.search(r"(?:arxiv[:\s/]+)(\d{4}\.\d{4,5})(?:v\d+)?", text, re.IGNORECASE)
        if m:
            return m.group(1)
    return ""


def fetch_arxiv_metadata(arxiv_id: str) -> dict:
    """Fetch authors, canonical URL, year, and abstract from the free arXiv API."""
    try:
        resp = requests.get(
            "https://export.arxiv.org/api/query",
            params={"id_list": arxiv_id},
            headers=HTTP_HEADERS,
            timeout=15,
        )
        if resp.status_code != 200:
            return {}
        root = ET.fromstring(resp.text)
    except (requests.RequestException, ET.ParseError) as exc:
        print(f"warning: arXiv lookup failed for {arxiv_id}: {exc}", file=sys.stderr)
        return {}

    ns = {"atom": "http://www.w3.org/2005/Atom"}
    entry = root.find("atom:entry", ns)
    if entry is None:
        return {}

    authors = [
        name.strip()
        for a in entry.findall("atom:author", ns)
        if (name := a.findtext("atom:name", "", ns)) and name.strip()
    ]
    abstract = " ".join((entry.findtext("atom:summary", "", ns) or "").split())
    published = entry.findtext("atom:published", "", ns) or ""
    year = None
    if len(published) >= 4 and published[:4].isdigit():
        year = int(published[:4])

    return {
        "authors": authors,
        "abstract": abstract,
        "url": f"https://arxiv.org/abs/{arxiv_id}",
        "year": year,
    }


def _reconstruct_openalex_abstract(inv_index: dict) -> str:
    if not isinstance(inv_index, dict) or not inv_index:
        return ""
    positions = {}
    for word, idxs in inv_index.items():
        if isinstance(idxs, list):
            for i in idxs:
                positions[i] = word
    if not positions:
        return ""
    return " ".join(positions[i] for i in sorted(positions))


def fetch_openalex_metadata(title: str) -> dict:
    """Fetch authors, URL, year, and abstract from the free OpenAlex API."""
    target = _norm_title(title)
    if not target:
        return {}
    try:
        resp = requests.get(
            "https://api.openalex.org/works",
            params={"search": title, "per-page": 5},
            headers=HTTP_HEADERS,
            timeout=15,
        )
        if resp.status_code != 200:
            return {}
        results = resp.json().get("results", [])
    except (requests.RequestException, ValueError) as exc:
        print(f"warning: OpenAlex lookup failed for '{title}': {exc}", file=sys.stderr)
        return {}

    for work in results:
        if _norm_title(work.get("title", "")) != target:
            continue
        authors = [
            name.strip()
            for authorship in work.get("authorships", [])
            if (name := (authorship.get("author") or {}).get("display_name", "")) and name.strip()
        ]
        abstract = _reconstruct_openalex_abstract(work.get("abstract_inverted_index") or {})
        primary_loc = work.get("primary_location") or {}
        oa = work.get("open_access") or {}
        url = primary_loc.get("landing_page_url") or oa.get("oa_url") or work.get("doi") or ""
        year = work.get("publication_year")
        return {
            "authors": authors,
            "abstract": abstract,
            "url": url,
            "year": int(year) if isinstance(year, int) else None,
        }
    return {}


def _patch_free_proxy() -> None:
    """Work around free-proxy 1.3.1 breaking on free-proxy-list.net layout changes.

    free-proxy-list.net removed the 'Code' column (keeping 'Country'), causing
    free-proxy 1.3.1 to raise FreeProxyException('... missing columns: code').
    scholarly never filters by country_id, so the 'code' column is unused.
    Also give get_proxy_list a default repeat=False so scholarly's refill call
    does not raise TypeError when the initial proxy list is exhausted.
    """
    try:
        from fp.fp import FreeProxy
    except ImportError:
        return

    required = getattr(FreeProxy, "_REQUIRED_COLUMNS", None)
    if required and "code" in required:
        FreeProxy._REQUIRED_COLUMNS = tuple(c for c in required if c != "code")

    orig_get_proxy_list = getattr(FreeProxy, "get_proxy_list", None)
    if orig_get_proxy_list is not None and not getattr(orig_get_proxy_list, "_patched_default_repeat", False):
        sig = inspect.signature(orig_get_proxy_list)
        repeat_param = sig.parameters.get("repeat")
        if repeat_param is not None and repeat_param.default is inspect.Parameter.empty:
            def _get_proxy_list(self, repeat=False):
                return orig_get_proxy_list(self, repeat)
            _get_proxy_list._patched_default_repeat = True
            FreeProxy.get_proxy_list = _get_proxy_list


def strategies():
    """Yield (name, setup) pairs; setup() configures scholarly and returns bool."""

    def direct():
        # Pass an unconfigured ProxyGenerator for both primary and secondary slots:
        # scholarly.use_proxy(None, None) invokes FreeProxies() whenever pg2 is None.
        pg = ProxyGenerator()
        scholarly.use_proxy(pg, pg)
        scholarly.set_timeout(20)
        scholarly.set_retries(2)
        return True
    yield "direct connection", direct

    def free_proxies():
        _patch_free_proxy()
        pg = ProxyGenerator()
        if not pg.FreeProxies(timeout=2, wait_time=180):
            return False
        scholarly.use_proxy(pg, pg)
        scholarly.set_timeout(20)
        scholarly.set_retries(4)
        return True
    yield "free proxies", free_proxies


def fetch_author() -> dict:
    last_error = None
    for name, setup in strategies():
        try:
            print(f"trying {name} ...", file=sys.stderr)
            if not setup():
                print(f"{name}: proxy setup failed, skipping", file=sys.stderr)
                continue
            author = scholarly.search_author_id(SCHOLAR_ID)
            scholarly.fill(author, sections=["basics", "indices", "counts", "publications"])
            print(f"{name}: fetched profile", file=sys.stderr)
            return author
        except Exception as exc:
            last_error = exc
            print(f"{name}: failed ({exc})", file=sys.stderr)
    raise RuntimeError(f"all strategies failed; last error: {last_error}")


def load_previous() -> tuple[dict, bool]:
    """Return (index_by_id_or_title, has_valid_snapshot) from existing OUT_PATH."""
    try:
        with open(OUT_PATH, encoding="utf-8") as f:
            prev = json.load(f)
    except (OSError, ValueError):
        return {}, False
    pubs = prev.get("publications", [])
    has_valid = bool(prev.get("name")) and isinstance(pubs, list) and len(pubs) > 0
    index = {}
    for p in pubs:
        if p.get("id"):
            index[p["id"]] = p
        if p.get("title"):
            index[p["title"].strip().lower()] = p
    return index, has_valid


def enrich_publication(pub: dict, title: str, venue: str, citation: str, old: dict) -> dict:
    """Fill missing authors/url/abstract via arXiv -> OpenAlex -> scholarly.fill."""
    authors = list(old.get("authors") or [])
    url = old.get("url") or ""
    abstract = old.get("abstract") or ""
    year = year_of(pub.get("bib", {})) or old.get("year")

    def needs_enrichment() -> bool:
        return not (authors and url and abstract)

    if needs_enrichment():
        arxiv_id = _extract_arxiv_id(venue, citation, url)
        if arxiv_id:
            meta = fetch_arxiv_metadata(arxiv_id)
            if meta:
                print(f"enriched '{title}' via arXiv:{arxiv_id}", file=sys.stderr)
                authors = authors or meta.get("authors", [])
                url = url or meta.get("url", "")
                abstract = abstract or meta.get("abstract", "")
                year = year or meta.get("year")

    if needs_enrichment():
        meta = fetch_openalex_metadata(title)
        if meta:
            print(f"enriched '{title}' via OpenAlex", file=sys.stderr)
            authors = authors or meta.get("authors", [])
            url = url or meta.get("url", "")
            abstract = abstract or meta.get("abstract", "")
            year = year or meta.get("year")

    if needs_enrichment():
        try:
            scholarly.fill(pub)
            bib = pub.get("bib", {})
            authors = authors or clean_authors(bib.get("author", ""))
            url = url or pub.get("pub_url") or ""
            abstract = abstract or (bib.get("abstract") or "").strip()
            year = year or year_of(bib)
            venue = venue_of(bib) or venue
        except Exception as exc:
            print(f"warning: could not fill '{title}' from Scholar: {exc}", file=sys.stderr)

    return {
        "authors": authors,
        "url": url,
        "abstract": abstract,
        "year": year,
        "venue": venue,
    }


def main() -> int:
    previous, has_valid_snapshot = load_previous()

    try:
        author = fetch_author()
    except Exception as exc:
        if SOFT_FAIL and has_valid_snapshot:
            print(
                f"::warning::Google Scholar temporarily unreachable ({exc}); "
                "keeping existing scholar.json",
                file=sys.stderr,
            )
            return 0
        print(f"error: {exc}", file=sys.stderr)
        return 1

    pubs = []
    for pub in author.get("publications", []):
        bib = pub.get("bib", {})
        title = bib.get("title", "").strip()
        old = previous.get(pub.get("author_pub_id", "")) or previous.get(title.lower()) or {}
        citation = bib.get("citation", "")
        venue = venue_of(bib) or citation.rsplit(",", 1)[0].strip() or old.get("venue", "")
        enriched = enrich_publication(pub, title, venue, citation, old)
        pubs.append(
            {
                "id": pub.get("author_pub_id", ""),
                "title": title,
                "authors": enriched["authors"],
                "year": enriched["year"],
                "venue": enriched["venue"],
                "citations": int(pub.get("num_citations") or 0),
                "url": enriched["url"],
                "scholar_url": (
                    f"https://scholar.google.com/citations?view_op=view_citation&hl=en"
                    f"&user={SCHOLAR_ID}&citation_for_view={pub.get('author_pub_id', '')}"
                    if pub.get("author_pub_id")
                    else ""
                ),
                "abstract": enriched["abstract"],
            }
        )

    pubs.sort(key=lambda p: (p["year"] or 0, p["citations"]), reverse=True)

    data = {
        "scholar_id": SCHOLAR_ID,
        "profile_url": f"https://scholar.google.com/citations?user={SCHOLAR_ID}",
        "name": author.get("name", ""),
        "affiliation": author.get("affiliation", ""),
        "citedby": int(author.get("citedby") or 0),
        "citedby5y": int(author.get("citedby5y") or 0),
        "hindex": int(author.get("hindex") or 0),
        "i10index": int(author.get("i10index") or 0),
        "updated": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "publications": pubs,
    }

    if not data["name"] or not pubs:
        if SOFT_FAIL and has_valid_snapshot:
            print(
                "::warning::Google Scholar returned an empty profile; "
                "keeping existing scholar.json",
                file=sys.stderr,
            )
            return 0
        print("error: empty profile returned; not writing output", file=sys.stderr)
        return 1

    os.makedirs(os.path.dirname(os.path.abspath(OUT_PATH)), exist_ok=True)
    with open(OUT_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    print(f"wrote {len(pubs)} publications, {data['citedby']} citations -> {OUT_PATH}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
