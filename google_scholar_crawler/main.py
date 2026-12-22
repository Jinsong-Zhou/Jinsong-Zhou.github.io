"""Fetch the Google Scholar profile and write it to web/src/data/scholar.json.

The 3D résumé reads publications from that file, so re-running this script
(the GitHub Action does it daily) keeps the works gallery in sync with Google
Scholar without requiring any paid API key.

Strategy:
- Fetch the Google Scholar profile page directly first (fast-fail on 403/CAPTCHA
  instead of sleeping minutes).
- If direct access is blocked (common on GitHub Actions datacenter IPs), race
  fresh HTTP/HTTPS proxies concurrently across multiple free proxy sources
  (free-proxy-list.net, ProxyScrape, and Proxifly) directly against the profile
  URL and use the first working response.
- Enrich missing publication metadata (authors, URL, abstract) via free,
  keyless academic APIs (arXiv and OpenAlex), keeping Scholar requests to a
  single profile fetch per run.
- Never overwrite good data on failure. When SCHOLAR_SOFT_FAIL=1 (used on
  scheduled CI runs) and a valid snapshot already exists, transient Google
  Scholar blocks log a warning and exit 0 instead of failing the workflow.
"""

import concurrent.futures
import json
import os
import random
import re
import sys
import threading
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

import httpx
from bs4 import BeautifulSoup

SCHOLAR_ID = os.environ.get("GOOGLE_SCHOLAR_ID", "9GlGW1MAAAAJ")
OUT_PATH = os.environ.get(
    "SCHOLAR_OUT",
    os.path.join(os.path.dirname(__file__), "..", "web", "src", "data", "scholar.json"),
)
SOFT_FAIL = os.environ.get("SCHOLAR_SOFT_FAIL", "").strip().lower() in ("1", "true", "yes")
SKIP_DIRECT = os.environ.get("SCHOLAR_SKIP_DIRECT", "").strip().lower() in ("1", "true", "yes")

API_HEADERS = {
    "User-Agent": "Jinsong-Zhou.github.io-scholar-sync/2.0 (https://jinsong-zhou.github.io)"
}
BROWSER_USER_AGENTS = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Ubuntu; Linux x86_64; rv:133.0) Gecko/20100101 Firefox/133.0",
)


def _scholar_headers() -> dict:
    return {
        "User-Agent": random.choice(BROWSER_USER_AGENTS),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }


def _parse_int(text: str) -> int:
    cleaned = re.sub(r"[^0-9]", "", text or "")
    return int(cleaned) if cleaned else 0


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


def _clean_venue(citation: str) -> str:
    if not citation:
        return ""
    venue = re.sub(r",\s*(?:\d{4}|0)\s*$", "", citation).strip()
    return venue if venue.lower() not in ("na", "n/a") else ""


def _parse_short_authors(raw: str) -> list:
    if not raw:
        return []
    parts = [p.strip() for p in raw.split(",")]
    return [p for p in parts if p and p != "..." and p != "…"]


def _is_valid_profile_html(html: str) -> bool:
    if not html:
        return False
    if 'id="gsc_prf_in"' not in html:
        return False
    for marker in ('id="gs_captcha_ccl"', 'id="recaptcha"', 'id="captcha-form"'):
        if marker in html:
            return False
    return True


def _normalize_proxy(raw: str) -> str:
    addr = (raw or "").strip()
    if not addr:
        return ""
    if "://" in addr:
        scheme = addr.split("://", 1)[0].lower()
        if scheme not in ("http", "https"):
            return ""
        return addr
    if re.match(r"^\d{1,3}(?:\.\d{1,3}){3}:\d{2,5}$", addr):
        return f"http://{addr}"
    return ""


def _proxies_from_free_proxy_list(url: str) -> list:
    """Parse free-proxy-list.net tables tolerating layout/column changes."""
    try:
        resp = httpx.get(url, headers=_scholar_headers(), timeout=12, follow_redirects=True)
        if resp.status_code != 200:
            return []
    except httpx.HTTPError as exc:
        print(f"warning: proxy source {url} failed ({exc})", file=sys.stderr)
        return []

    soup = BeautifulSoup(resp.text, "html.parser")
    table = soup.select_one("#list table") or soup.find("table")
    if not table:
        return []
    rows = table.find_all("tr")
    if len(rows) < 2:
        return []

    header = [c.get_text(strip=True).lower() for c in rows[0].find_all(["th", "td"])]
    out = []
    for tr in rows[1:]:
        cells = [c.get_text(strip=True) for c in tr.find_all("td")]
        if len(cells) != len(header):
            continue
        row = dict(zip(header, cells))
        proto = row.get("protocol", "").lower()
        if proto and proto not in ("http", "https"):
            continue
        addr = row.get("ip:port") or ""
        if not addr and row.get("ip address") and row.get("port"):
            addr = f"{row['ip address']}:{row['port']}"
        proxy = _normalize_proxy(addr)
        if proxy:
            out.append(proxy)
    return out


def _proxies_from_text_list(url: str, sample_limit: int = 120) -> list:
    try:
        resp = httpx.get(url, headers=API_HEADERS, timeout=12, follow_redirects=True)
        if resp.status_code != 200:
            return []
    except httpx.HTTPError as exc:
        print(f"warning: proxy source {url} failed ({exc})", file=sys.stderr)
        return []

    proxies = [p for line in resp.text.splitlines() if (p := _normalize_proxy(line))]
    if len(proxies) > sample_limit:
        proxies = random.sample(proxies, sample_limit)
    return proxies


def collect_free_proxies() -> list:
    """Gather deduplicated HTTP/HTTPS proxies from multiple free sources."""
    sources = (
        lambda: _proxies_from_free_proxy_list("https://free-proxy-list.net/ssl-proxy.html"),
        lambda: _proxies_from_text_list(
            "https://api.proxyscrape.com/v2/?request=displayproxies&protocol=http&timeout=5000&country=all&ssl=yes&anonymity=all",
            sample_limit=100,
        ),
        lambda: _proxies_from_text_list(
            "https://cdn.jsdelivr.net/gh/proxifly/free-proxy-list@main/proxies/protocols/http/data.txt",
            sample_limit=120,
        ),
    )
    seen = set()
    ordered = []
    for fetch in sources:
        for proxy in fetch():
            if proxy not in seen:
                seen.add(proxy)
                ordered.append(proxy)
    return ordered


def _fetch_scholar_page(url: str, proxy: str | None = None, timeout: float = 15.0) -> str | None:
    kwargs = {"headers": _scholar_headers(), "timeout": timeout, "follow_redirects": True}
    if proxy:
        kwargs["proxy"] = proxy
    try:
        with httpx.Client(**kwargs) as client:
            resp = client.get(url)
            if resp.status_code == 200 and _is_valid_profile_html(resp.text):
                return resp.text
    except httpx.HTTPError:
        return None
    return None


def _fetch_via_proxy_pool(url: str, candidates: list, max_workers: int = 25, batch_size: int = 50) -> tuple[str, str]:
    """Race candidate proxies in concurrent batches and return (html, winning_proxy)."""
    if not candidates:
        raise RuntimeError("no free proxy candidates available")

    for start in range(0, len(candidates), batch_size):
        batch = candidates[start : start + batch_size]
        stop = threading.Event()

        def _probe(proxy_url: str):
            if stop.is_set():
                return None
            html = _fetch_scholar_page(url, proxy=proxy_url, timeout=6.0)
            if html:
                stop.set()
                return html, proxy_url
            return None

        executor = concurrent.futures.ThreadPoolExecutor(max_workers=max_workers)
        try:
            futures = [executor.submit(_probe, p) for p in batch]
            for fut in concurrent.futures.as_completed(futures):
                result = fut.result()
                if result is not None:
                    stop.set()
                    executor.shutdown(wait=False, cancel_futures=True)
                    return result
        finally:
            stop.set()
            executor.shutdown(wait=False, cancel_futures=True)

    raise RuntimeError(f"none of {len(candidates)} free proxies could fetch Google Scholar")


def fetch_profile_pages(scholar_id: str) -> list[str]:
    """Fetch all pages of a Google Scholar author profile (direct, then proxy pool)."""
    first_url = (
        f"https://scholar.google.com/citations?hl=en&user={scholar_id}&cstart=0&pagesize=100"
    )
    winning_proxy: str | None = None
    first_html: str | None = None

    if not SKIP_DIRECT:
        print("trying direct connection ...", file=sys.stderr)
        first_html = _fetch_scholar_page(first_url, proxy=None, timeout=15.0)
        if first_html:
            print("direct connection: fetched profile", file=sys.stderr)
        else:
            print("direct connection: blocked or unavailable, falling back to free proxies", file=sys.stderr)

    candidates: list[str] = []
    if not first_html:
        print("trying free proxies ...", file=sys.stderr)
        candidates = collect_free_proxies()
        print(f"collected {len(candidates)} free proxy candidates", file=sys.stderr)
        first_html, winning_proxy = _fetch_via_proxy_pool(first_url, candidates)
        print(f"free proxies: fetched profile via {winning_proxy}", file=sys.stderr)

    pages = [first_html]
    cstart = 100
    while len(BeautifulSoup(pages[-1], "html.parser").select("tr.gsc_a_tr")) == 100:
        next_url = (
            f"https://scholar.google.com/citations?hl=en&user={scholar_id}&cstart={cstart}&pagesize=100"
        )
        next_html = _fetch_scholar_page(next_url, proxy=winning_proxy, timeout=15.0)
        if not next_html and winning_proxy is not None:
            if not candidates:
                candidates = collect_free_proxies()
            next_html, winning_proxy = _fetch_via_proxy_pool(next_url, candidates)
        if not next_html:
            break
        pages.append(next_html)
        cstart += 100

    return pages


def parse_profile(pages: list[str]) -> dict:
    """Extract author metrics and publication summaries from Scholar HTML pages."""
    soup = BeautifulSoup(pages[0], "html.parser")
    name_el = soup.select_one("#gsc_prf_in")
    name = name_el.get_text(strip=True) if name_el else ""
    aff_el = soup.select_one(".gsc_prf_il")
    affiliation = aff_el.get_text(strip=True) if aff_el else ""

    stats = [_parse_int(td.get_text(strip=True)) for td in soup.select("#gsc_rsb_st tbody td.gsc_rsb_std")]
    citedby = stats[0] if len(stats) > 0 else 0
    citedby5y = stats[1] if len(stats) > 1 else 0
    hindex = stats[2] if len(stats) > 2 else 0
    i10index = stats[4] if len(stats) > 4 else 0

    pubs = []
    seen_ids = set()
    for page_html in pages:
        page_soup = BeautifulSoup(page_html, "html.parser")
        for tr in page_soup.select("tr.gsc_a_tr"):
            title_el = tr.select_one("a.gsc_a_at")
            if not title_el:
                continue
            title = title_el.get_text(strip=True)
            href = title_el.get("href", "")
            m = re.search(r"citation_for_view=([^&]+)", href)
            pub_id = m.group(1) if m else ""
            if pub_id and pub_id in seen_ids:
                continue
            if pub_id:
                seen_ids.add(pub_id)

            grays = [d.get_text(strip=True) for d in tr.select("div.gs_gray")]
            authors_short = _parse_short_authors(grays[0]) if len(grays) > 0 else []
            citation = grays[1] if len(grays) > 1 else ""
            venue = _clean_venue(citation)

            cites_el = tr.select_one("a.gsc_a_ac")
            citations = _parse_int(cites_el.get_text(strip=True)) if cites_el else 0

            year_el = tr.select_one("span.gsc_a_h")
            year_txt = year_el.get_text(strip=True) if year_el else ""
            year = int(year_txt) if year_txt.isdigit() and int(year_txt) > 0 else None

            pubs.append(
                {
                    "id": pub_id,
                    "title": title,
                    "authors_short": authors_short,
                    "citation": citation,
                    "venue": venue,
                    "year": year,
                    "citations": citations,
                }
            )

    return {
        "name": name,
        "affiliation": affiliation,
        "citedby": citedby,
        "citedby5y": citedby5y,
        "hindex": hindex,
        "i10index": i10index,
        "publications": pubs,
    }


def fetch_arxiv_metadata(arxiv_id: str) -> dict:
    """Fetch authors, canonical URL, year, and abstract from the free arXiv API."""
    try:
        resp = httpx.get(
            "https://export.arxiv.org/api/query",
            params={"id_list": arxiv_id},
            headers=API_HEADERS,
            timeout=15.0,
            follow_redirects=True,
        )
        if resp.status_code != 200:
            return {}
        root = ET.fromstring(resp.text)
    except (httpx.HTTPError, ET.ParseError) as exc:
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
    year = int(published[:4]) if len(published) >= 4 and published[:4].isdigit() else None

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
        resp = httpx.get(
            "https://api.openalex.org/works",
            params={"search": title, "per-page": 5},
            headers=API_HEADERS,
            timeout=15.0,
            follow_redirects=True,
        )
        if resp.status_code != 200:
            return {}
        results = resp.json().get("results", [])
    except (httpx.HTTPError, ValueError) as exc:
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


def enrich_publication(pub: dict, old: dict) -> dict:
    """Fill missing authors/url/abstract via arXiv -> OpenAlex -> Scholar short authors."""
    title = pub["title"]
    venue = pub["venue"] or old.get("venue", "")
    citation = pub["citation"]
    authors = list(old.get("authors") or [])
    url = old.get("url") or ""
    abstract = old.get("abstract") or ""
    year = pub["year"] or old.get("year")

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

    return {
        "authors": authors or pub.get("authors_short", []),
        "url": url,
        "abstract": abstract,
        "year": year,
        "venue": venue,
    }


def main() -> int:
    previous, has_valid_snapshot = load_previous()

    try:
        pages = fetch_profile_pages(SCHOLAR_ID)
        author = parse_profile(pages)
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
    for pub in author["publications"]:
        title = pub["title"]
        old = previous.get(pub["id"]) or previous.get(title.lower()) or {}
        enriched = enrich_publication(pub, old)
        pubs.append(
            {
                "id": pub["id"],
                "title": title,
                "authors": enriched["authors"],
                "year": enriched["year"],
                "venue": enriched["venue"],
                "citations": pub["citations"],
                "url": enriched["url"],
                "scholar_url": (
                    f"https://scholar.google.com/citations?view_op=view_citation&hl=en"
                    f"&user={SCHOLAR_ID}&citation_for_view={pub['id']}"
                    if pub["id"]
                    else ""
                ),
                "abstract": enriched["abstract"],
            }
        )

    pubs.sort(key=lambda p: (p["year"] or 0, p["citations"]), reverse=True)

    data = {
        "scholar_id": SCHOLAR_ID,
        "profile_url": f"https://scholar.google.com/citations?user={SCHOLAR_ID}",
        "name": author["name"],
        "affiliation": author["affiliation"],
        "citedby": author["citedby"],
        "citedby5y": author["citedby5y"],
        "hindex": author["hindex"],
        "i10index": author["i10index"],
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
