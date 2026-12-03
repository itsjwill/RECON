"""Academic paper search: OpenAlex + Semantic Scholar, queried in parallel, merged and deduped.

OpenAlex (474M works) is strong on journals; Semantic Scholar (~200M) adds SSRN/arXiv working papers,
which is where most Google-Scholar-only finance results live. Both are free. Google Scholar itself has
no API and blocks bots, so it is not used here."""

import logging
import math
from datetime import datetime, timezone

import re
import time
from concurrent.futures import ThreadPoolExecutor

import requests

from . import config

logger = logging.getLogger("auto-research.papers")

OPENALEX_BASE = "https://api.openalex.org"
# Polite pool: include email for faster rate limits (optional)
OPENALEX_HEADERS = {"User-Agent": "auto-research-mcp/0.2.0 (research tool)"}
S2_BASE = "https://api.semanticscholar.org/graph/v1"
S2_FIELDS = "title,authors,year,citationCount,externalIds,url,abstract,openAccessPdf,venue,publicationTypes"
# Papers matching less than this share of the topic's meaningful words (title + abstract) are dropped.
MIN_RELEVANCE = 0.4
STOPWORDS = set("""a an the and or of in on for to with by from at as is are be was were vs versus how what why
when which that this these those into over under about using use based via its it their our your do does
can could should would will not no all any some more most than then also between within across""".split())


def _search_openalex(query: str, limit: int = 10) -> dict:
    """
    Search OpenAlex for academic papers on a topic.

    Returns:
        {
            "query": str,
            "papers": [{title, doi, url, authors, year, citations, abstract, open_access_url, score}],
            "total_results": int,
        }
    """
    try:
        params = {
            "search": query,
            "per_page": min(limit * 2, 50),  # Fetch extra for filtering
            "sort": "relevance_score:desc",
            "filter": "type:article|review|book-chapter,language:en",
            "select": "id,doi,title,authorships,publication_year,cited_by_count,"
                      "primary_location,open_access,abstract_inverted_index,relevance_score",
        }

        resp = requests.get(
            f"{OPENALEX_BASE}/works",
            params=params,
            headers=OPENALEX_HEADERS,
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()

        results = data.get("results", [])
        total = data.get("meta", {}).get("count", 0)

        papers = []
        for work in results:
            paper = _parse_work(work, query)
            if paper:
                papers.append(paper)

        for p in papers:
            p["source_db"] = "openalex"
        return {"query": query, "papers": papers, "total_results": total}

    except Exception as e:
        logger.error(f"OpenAlex search failed: {e}")
        return {"query": query, "papers": [], "total_results": 0, "error": str(e)}


def search_papers(query: str, limit: int = 10) -> dict:
    """
    Search OpenAlex and Semantic Scholar in parallel, merge duplicates, drop off-topic papers, score, rank.

    Returns:
        {
            "query": str,
            "papers": [{title, doi, url, authors, year, citations, abstract, open_access_url, score, source_db}],
            "total_results": int,          # OpenAlex + Semantic Scholar hit counts
            "sources_searched": {...},     # per-database status
        }
    """
    with ThreadPoolExecutor(2) as ex:
        fa = ex.submit(_search_openalex, query, limit)
        fs = ex.submit(_search_semantic_scholar, query, limit)
        oa, s2 = fa.result(), fs.result()
    status = {
        "openalex": oa.get("error") or f"{len(oa.get('papers', []))} papers",
        "semantic_scholar": s2.get("error") or f"{len(s2.get('papers', []))} papers",
    }
    merged = _merge(oa.get("papers", []) + s2.get("papers", []))
    kept = []
    for p in merged:
        p["relevance"] = round(_relevance(p, query), 2)
        if p["relevance"] >= MIN_RELEVANCE:
            p["score"] = _score_paper(p, query)
            kept.append(p)
    kept.sort(key=lambda x: x["score"], reverse=True)
    out = {
        "query": query,
        "papers": kept[:limit],
        "total_results": oa.get("total_results", 0) + s2.get("total_results", 0),
        "sources_searched": status,
        "dropped_off_topic": len(merged) - len(kept),
    }
    if not kept and oa.get("error") and s2.get("error"):
        out["error"] = f"openalex: {oa['error']}; semantic_scholar: {s2['error']}"
    return out


def _search_semantic_scholar(query: str, limit: int = 10) -> dict:
    """Semantic Scholar Graph API paper search (free; optional SEMANTIC_SCHOLAR_API_KEY raises the rate limit)."""
    headers = {"User-Agent": OPENALEX_HEADERS["User-Agent"]}
    if getattr(config, "SEMANTIC_SCHOLAR_API_KEY", ""):
        headers["x-api-key"] = config.SEMANTIC_SCHOLAR_API_KEY
    params = {"query": query, "limit": min(limit * 2, 50), "fields": S2_FIELDS}
    last_err = ""
    for attempt in range(4):
        try:
            resp = requests.get(f"{S2_BASE}/paper/search", params=params, headers=headers, timeout=20)
            if resp.status_code == 429:  # shared unauthenticated pool is busy: back off and retry
                last_err = "rate limited (429)"
                time.sleep(1.5 * (attempt + 1))
                continue
            resp.raise_for_status()
            data = resp.json()
            papers = [p for p in (_parse_s2(w) for w in data.get("data") or []) if p]
            return {"query": query, "papers": papers, "total_results": data.get("total", 0)}
        except Exception as e:
            last_err = str(e)
            time.sleep(1.0)
    logger.warning(f"Semantic Scholar search failed: {last_err}")
    return {"query": query, "papers": [], "total_results": 0, "error": last_err}


def _parse_s2(w: dict) -> dict | None:
    title = (w.get("title") or "").strip()
    if not title:
        return None
    ext = w.get("externalIds") or {}
    doi = f"https://doi.org/{ext['DOI']}" if ext.get("DOI") else ""
    oa_pdf = (w.get("openAccessPdf") or {}).get("url") or ""
    arxiv = f"https://arxiv.org/pdf/{ext['ArXiv']}" if ext.get("ArXiv") else ""
    oa_url = oa_pdf or arxiv
    best_url = oa_url or doi or w.get("url") or ""
    return {
        "title": title,
        "authors": [a.get("name", "") for a in (w.get("authors") or [])[:5] if a.get("name")],
        "year": w.get("year"),
        "citations": w.get("citationCount") or 0,
        "doi": doi,
        "url": best_url,
        "open_access_url": oa_url or None,
        "is_open_access": bool(oa_url),
        "journal": w.get("venue") or "",
        "abstract": (w.get("abstract") or "")[:500],
        "source_type": "paper",
        "source_db": "semantic_scholar",
    }


def _norm_title(t: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (t or "").lower()).strip()


def _merge(papers: list[dict]) -> list[dict]:
    """Dedupe across databases by DOI, else normalized title. Keep the richer record (more citations,
    open-access URL, longer abstract) and mark papers found in both databases."""
    by_key: dict[str, dict] = {}
    for p in papers:
        doi = (p.get("doi") or "").lower().replace("https://doi.org/", "")
        key = f"doi:{doi}" if doi else f"t:{_norm_title(p.get('title', ''))}"
        tkey = f"t:{_norm_title(p.get('title', ''))}"
        existing = by_key.get(key) or by_key.get(tkey)
        if not existing:
            by_key[key] = p
            by_key[tkey] = p
            continue
        if existing.get("source_db") != p.get("source_db"):
            existing["source_db"] = "both"
        existing["citations"] = max(existing.get("citations") or 0, p.get("citations") or 0)
        if not existing.get("open_access_url") and p.get("open_access_url"):
            existing["open_access_url"] = p["open_access_url"]
            existing["is_open_access"] = True
            existing["url"] = p["open_access_url"]
        if len(p.get("abstract") or "") > len(existing.get("abstract") or ""):
            existing["abstract"] = p["abstract"]
        for f in ("doi", "journal", "year"):
            if not existing.get(f) and p.get(f):
                existing[f] = p[f]
    seen, out = set(), []
    for p in by_key.values():
        if id(p) not in seen:
            seen.add(id(p)); out.append(p)
    return out


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", (text or "").lower()) if w not in STOPWORDS and len(w) > 1}


def _relevance(paper: dict, query: str) -> float:
    """Share of the query's meaningful words found in title + abstract (stopwords ignored, light stemming)."""
    q = _words(query)
    if not q:
        return 0.5
    text = _words(paper.get("title", "")) | _words(paper.get("abstract", ""))
    stems = {w[:5] for w in text}
    hits = sum(1 for w in q if w in text or w[:5] in stems)
    score = hits / len(q)
    if query.lower() in (paper.get("title") or "").lower():
        score = min(1.0, score + 0.3)
    return score


def _parse_work(work: dict, query: str) -> dict | None:
    """Parse an OpenAlex work into our paper format."""
    title = work.get("title", "")
    if not title:
        return None

    # Extract authors (first 5)
    authors = []
    for auth in (work.get("authorships") or [])[:5]:
        name = auth.get("author", {}).get("display_name", "")
        if name:
            authors.append(name)

    # Get DOI and URLs
    doi = work.get("doi", "")
    openalex_id = work.get("id", "")

    # Open access URL
    oa_info = work.get("open_access", {})
    oa_url = oa_info.get("oa_url", "")
    is_oa = oa_info.get("is_oa", False)

    # Primary location for journal/source info
    location = work.get("primary_location", {}) or {}
    source = location.get("source", {}) or {}
    journal = source.get("display_name", "")

    # Landing page URL
    landing_url = location.get("landing_page_url", "")

    # Reconstruct abstract from inverted index
    abstract = _reconstruct_abstract(work.get("abstract_inverted_index"))

    # Best URL for NotebookLM (prefer open access PDF, then DOI, then landing page)
    best_url = oa_url or doi or landing_url or f"https://openalex.org/works/{openalex_id.split('/')[-1]}"

    return {
        "title": title,
        "authors": authors,
        "year": work.get("publication_year"),
        "citations": work.get("cited_by_count", 0),
        "doi": doi,
        "url": best_url,
        "open_access_url": oa_url if is_oa else None,
        "is_open_access": is_oa,
        "journal": journal,
        "abstract": (abstract or "")[:500],
        "source_type": "paper",
    }


def _reconstruct_abstract(inverted_index: dict | None) -> str:
    """Reconstruct abstract text from OpenAlex inverted index format."""
    if not inverted_index:
        return ""

    # Inverted index: {"word": [position1, position2, ...]}
    word_positions = []
    for word, positions in inverted_index.items():
        for pos in positions:
            word_positions.append((pos, word))

    word_positions.sort(key=lambda x: x[0])
    return " ".join(w for _, w in word_positions)


def _score_paper(paper: dict, query: str) -> float:
    """
    Score a paper 0-100.

    Factors:
    - Citations (30%): log-scaled citation count
    - Recency (25%): newer papers score higher
    - Relevance (25%): title/abstract keyword match
    - Open access (20%): OA papers score higher (NotebookLM can read them)
    """
    # Citation score (log scale)
    citations = paper.get("citations", 0)
    if citations <= 0:
        citation_score = 0
    else:
        citation_score = min(1.0, math.log10(citations + 1) / 3)  # 1000 citations = 1.0

    # Recency score
    year = paper.get("year") or 2020
    current_year = datetime.now(timezone.utc).year
    age = current_year - year
    if age <= 2:
        recency_score = 1.0
    elif age <= 5:
        recency_score = 0.7
    elif age <= 10:
        recency_score = 0.4
    else:
        recency_score = 0.2

    # Relevance score (stopwords ignored, so "and"/"in" no longer count as matches)
    relevance_score = _relevance(paper, query)

    # Open access bonus
    oa_score = 1.0 if paper.get("is_open_access") else 0.3

    # Weighted combination
    total = (
        citation_score * 0.30
        + recency_score * 0.25
        + relevance_score * 0.25
        + oa_score * 0.20
    ) * 100

    return round(total, 1)
