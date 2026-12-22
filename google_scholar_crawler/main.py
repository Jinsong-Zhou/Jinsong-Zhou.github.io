"""Fetch the Google Scholar profile and write it to web/src/data/scholar.json.

The 3D résumé reads publications from that file, so re-running this script
(the GitHub Action does it daily) keeps the works gallery in sync with Google
Scholar. The script exits non-zero on failure so that a broken run never
overwrites good data.
"""

import inspect
import json
import os
import re
import sys
from datetime import datetime, timezone

import requests
from scholarly import ProxyGenerator, scholarly

SCHOLAR_ID = os.environ.get("GOOGLE_SCHOLAR_ID", "9GlGW1MAAAAJ")
# Google Scholar blocks most data-centre IPs (including GitHub Actions), so a
# proxy is usually required. Set SCRAPERAPI_KEY (free tier is enough) as a
# repository secret for a reliable sync; otherwise we fall back to free proxies.
SCRAPERAPI_KEY = os.environ.get("SCRAPERAPI_KEY", "").strip()
OUT_PATH = os.environ.get(
    "SCHOLAR_OUT",
    os.path.join(os.path.dirname(__file__), "..", "web", "src", "data", "scholar.json"),
)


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


def _check_scraperapi_account(api_key: str) -> bool:
    """Pre-flight ScraperAPI account check so invalid/exhausted keys log clearly."""
    try:
        resp = requests.get(
            "https://api.scraperapi.com/account",
            params={"api_key": api_key},
            timeout=15,
        )
    except requests.RequestException as exc:
        print(f"ScraperAPI: account check failed ({exc})", file=sys.stderr)
        return False

    if resp.status_code != 200:
        msg = resp.text.strip().splitlines()[0][:120] if resp.text else ""
        print(
            f"ScraperAPI: account check returned HTTP {resp.status_code}"
            + (f" ({msg})" if msg else ""),
            file=sys.stderr,
        )
        return False

    try:
        info = resp.json()
    except ValueError:
        msg = resp.text.strip().splitlines()[0][:120] if resp.text else "empty body"
        print(f"ScraperAPI: non-JSON account response ({msg})", file=sys.stderr)
        return False

    if "error" in info:
        print(f"ScraperAPI: {info['error']}", file=sys.stderr)
        return False

    try:
        used = int(info.get("requestCount", 0))
        limit = int(info.get("requestLimit", 0))
        if limit and used >= limit:
            print(f"ScraperAPI: quota exhausted ({used}/{limit})", file=sys.stderr)
            return False
    except (TypeError, ValueError):
        pass

    return True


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

    if SCRAPERAPI_KEY:
        def scraperapi():
            if not _check_scraperapi_account(SCRAPERAPI_KEY):
                return False
            pg = ProxyGenerator()
            if not pg.ScraperAPI(SCRAPERAPI_KEY):
                return False
            scholarly.use_proxy(pg, pg)
            scholarly.set_retries(3)
            return True
        yield "ScraperAPI", scraperapi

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


def load_previous() -> dict:
    """Previously synced publications, keyed by id and by lower-cased title."""
    try:
        with open(OUT_PATH, encoding="utf-8") as f:
            prev = json.load(f)
    except (OSError, ValueError):
        return {}
    index = {}
    for p in prev.get("publications", []):
        if p.get("id"):
            index[p["id"]] = p
        if p.get("title"):
            index[p["title"].strip().lower()] = p
    return index


def main() -> int:
    try:
        author = fetch_author()
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    previous = load_previous()
    pubs = []
    for pub in author.get("publications", []):
        filled = True
        try:
            scholarly.fill(pub)
        except Exception as exc:  # keep going with the summary data
            filled = False
            print(f"warning: could not fill '{pub.get('bib', {}).get('title')}': {exc}", file=sys.stderr)
        bib = pub.get("bib", {})
        title = bib.get("title", "").strip()
        old = previous.get(pub.get("author_pub_id", "")) or previous.get(title.lower()) or {}
        authors = clean_authors(bib.get("author", "")) if filled else []
        venue = venue_of(bib) or bib.get("citation", "").rsplit(",", 1)[0].strip()
        pubs.append(
            {
                "id": pub.get("author_pub_id", ""),
                "title": title,
                "authors": authors or old.get("authors", []),
                "year": year_of(bib) or old.get("year"),
                "venue": venue or old.get("venue", ""),
                "citations": int(pub.get("num_citations") or 0),
                "url": pub.get("pub_url") or old.get("url", ""),
                "scholar_url": (
                    f"https://scholar.google.com/citations?view_op=view_citation&hl=en"
                    f"&user={SCHOLAR_ID}&citation_for_view={pub.get('author_pub_id', '')}"
                    if pub.get("author_pub_id")
                    else ""
                ),
                "abstract": (bib.get("abstract") or "").strip() or old.get("abstract", ""),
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
