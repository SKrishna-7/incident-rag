#!/usr/bin/env python3
"""
Download & normalize the Engineering Incident Postmortems + IETF RFCs corpus.

Outputs:
  data/corpus/postmortems/*.md   -> Clean Markdown postmortems (tables/headings preserved)
  data/corpus/rfcs/rfc*.txt      -> Raw plain-text IETF RFCs (ASCII diagrams intact)
  data/corpus/manifest.jsonl     -> Unified metadata index for ingestion & evals
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import re
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
import trafilatura
import yaml
from tqdm import tqdm

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

BASE_DIR = Path("data")
RAW_REPO_DIR = BASE_DIR / "raw" / "icco_postmortems"
OUT_PM_DIR = BASE_DIR / "corpus" / "postmortems"
OUT_RFC_DIR = BASE_DIR / "corpus" / "rfcs"
MANIFEST_PATH = BASE_DIR / "corpus" / "manifest.jsonl"

ICCO_REPO_URL = "https://github.com/icco/postmortems.git"

# Core RFCs aligned with networking, HTTP, TLS, DNS, Auth, and QUIC outages
CORE_RFCS: list[dict[str, Any]] = [
    {"rfc": 9113, "title": "HTTP/2", "tags": ["http2", "streams", "rst_stream"]},
    {"rfc": 9110, "title": "HTTP Semantics", "tags": ["http", "status-codes", "caching"]},
    {"rfc": 9114, "title": "HTTP/3", "tags": ["http3", "quic"]},
    {"rfc": 9000, "title": "QUIC: A UDP-Based Multiplexed and Secure Transport", "tags": ["quic", "udp", "transport"]},
    {"rfc": 8446, "title": "The Transport Layer Security (TLS) Protocol Version 1.3", "tags": ["tls", "security", "handshake"]},
    {"rfc": 4271, "title": "A Border Gateway Protocol 4 (BGP-4)", "tags": ["bgp", "routing", "asn"]},
    {"rfc": 6749, "title": "The OAuth 2.0 Authorization Framework", "tags": ["oauth2", "auth", "tokens"]},
    {"rfc": 7519, "title": "JSON Web Token (JWT)", "tags": ["jwt", "auth"]},
    {"rfc": 1035, "title": "Domain Names - Implementation and Specification", "tags": ["dns", "networking"]},
    {"rfc": 2119, "title": "Key words for use in RFCs to Indicate Requirement Levels", "tags": ["normative", "must"]},
    {"rfc": 7540, "title": "Hypertext Transfer Protocol Version 2 (HTTP/2 - Obsoleted by 9113)", "tags": ["http2", "legacy"]},
    {"rfc": 6265, "title": "HTTP State Management Mechanism (Cookies)", "tags": ["http", "cookies"]},
]

# Guaranteed high-signal incidents for multi-hop, comparative, and RFC-bridging evals
CURATED_SEEDS: list[dict[str, Any]] = [
    {
        "entity": "cloudflare",
        "title": "Cloudflare outage on June 21, 2022",
        "incident_date": "2022-06-21",
        "categories": ["config-change", "bgp", "networking"],
        "url": "https://blog.cloudflare.com/cloudflare-outage-on-june-21-2022/",
        "archive_url": "",
    },
    {
        "entity": "cloudflare",
        "title": "HTTP/2 Rapid Reset: deconstructing the record-breaking attack",
        "incident_date": "2023-10-10",
        "categories": ["security", "http2", "ddos"],
        "url": "https://blog.cloudflare.com/technical-breakdown-http2-rapid-reset-ddos-attack/",
        "archive_url": "",
    },
    {
        "entity": "fastly",
        "title": "Summary of June 8 outage",
        "incident_date": "2021-06-08",
        "categories": ["config-change", "cdn", "software-bug"],
        "url": "https://www.fastly.com/blog/summary-of-june-8-outage",
        "archive_url": "",
    },
    {
        "entity": "github",
        "title": "October 21 post-incident analysis",
        "incident_date": "2018-10-21",
        "categories": ["database", "mysql", "cascading-failure"],
        "url": "https://github.blog/news-insights/company-news/oct21-post-incident-analysis/",
        "archive_url": "",
    },
    {
        "entity": "meta",
        "title": "More details about the October 4 outage",
        "incident_date": "2021-10-04",
        "categories": ["bgp", "dns", "config-change"],
        "url": "https://engineering.fb.com/2021/10/05/networking-traffic/outage-details/",
        "archive_url": "",
    },
]

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

JUNK_PATTERNS = re.compile(
    r"(enable javascript|access denied|cloudflare ray id|verify you are human|"
    r"captcha|403 forbidden|404 not found|page not found)",
    re.IGNORECASE,
)


@dataclass
class CorpusRecord:
    doc_id: str
    doc_type: str  # "postmortem" | "rfc"
    entity: str
    title: str
    incident_date: str | None
    incident_year: int | None
    rfc_number: int | None
    categories: list[str] = field(default_factory=list)
    source_url: str = ""
    fetched_from: str = ""  # "origin" | "wayback" | "rfc-editor"
    word_count: int = 0
    content_hash: str = ""
    filepath: str = ""


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def slugify(text: str, max_len: int = 48) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")
    return (cleaned[:max_len].strip("_")) or "unknown"


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def extract_date_str(val: Any) -> str | None:
    if not val:
        return None
    s = str(val).strip()
    m = re.search(r"(\d{4}-\d{2}-\d{2})", s)
    if m:
        return m.group(1)
    m_year = re.search(r"(\d{4})", s)
    return f"{m_year.group(1)}-01-01" if m_year else None


def extract_year(date_str: str | None) -> int | None:
    if not date_str:
        return None
    m = re.match(r"(\d{4})", date_str)
    return int(m.group(1)) if m else None


def infer_entity(company: str | None, url: str) -> str:
    if company and str(company).strip():
        return slugify(str(company), max_len=30)
    host = urlparse(url).netloc.lower()
    host = re.sub(r"^(www\.|blog\.|engineering\.|status\.)", "", host)
    return slugify(host.split(".")[0], max_len=30)


def clone_icco_repo() -> None:
    if RAW_REPO_DIR.exists() and (RAW_REPO_DIR / ".git").exists():
        print(f"[repo] Already cloned at {RAW_REPO_DIR}, skipping clone.")
        return
    RAW_REPO_DIR.parent.mkdir(parents=True, exist_ok=True)
    print(f"[repo] Shallow-cloning {ICCO_REPO_URL} ...")
    subprocess.run(
        ["git", "clone", "--depth", "1", ICCO_REPO_URL, str(RAW_REPO_DIR)],
        check=True,
    )


def parse_frontmatter(md_path: Path) -> dict[str, Any] | None:
    try:
        raw = md_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    if not raw.startswith("---"):
        return None
    parts = raw.split("---", 2)
    if len(parts) < 3:
        return None
    try:
        meta = yaml.safe_load(parts[1])
        return meta if isinstance(meta, dict) else None
    except yaml.YAMLError:
        return None


def load_postmortem_candidates() -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    seen_urls: set[str] = set()

    # 1. Seed guaranteed benchmark postmortems first
    for seed in CURATED_SEEDS:
        norm = seed["url"].rstrip("/")
        seen_urls.add(norm)
        candidates.append({**seed, "is_seed": True})

    # 2. Load entries from icco/postmortems/data/*.md
    data_dir = RAW_REPO_DIR / "data"
    if not data_dir.exists():
        print(f"[warn] Expected {data_dir} not found; using curated seeds only.")
        return candidates

    for md_file in sorted(data_dir.rglob("*.md")):
        meta = parse_frontmatter(md_file)
        if not meta:
            continue
        url = str(meta.get("url") or "").strip()
        if not url.startswith("http"):
            continue
        # Skip raw PDFs / videos so extraction stays crisp Markdown
        if re.search(r"\.(pdf|mp4|png|jpg)$", url, re.IGNORECASE) or "youtube.com" in url:
            continue
        norm = url.rstrip("/")
        if norm in seen_urls:
            continue
        seen_urls.add(norm)

        date_val = (
            meta.get("start_time")
            or meta.get("source_published_at")
            or meta.get("date")
            or meta.get("created_at")
        )
        cats = meta.get("categories") or []
        if isinstance(cats, str):
            cats = [cats]

        candidates.append(
            {
                "entity": infer_entity(meta.get("company"), url),
                "title": str(meta.get("title") or meta.get("summary") or md_file.stem).strip(),
                "incident_date": extract_date_str(date_val),
                "categories": [slugify(str(c)) for c in cats if c],
                "url": url,
                "archive_url": str(meta.get("archive_url") or "").strip(),
                "is_seed": False,
            }
        )

    return candidates


def extract_clean_markdown(html: str, url: str) -> str | None:
    md = trafilatura.extract(
        html,
        url=url,
        output_format="markdown",
        include_tables=True,
        include_formatting=True,
        include_links=False,
        favor_recall=True,
    )
    if not md:
        return None
    md = md.strip()
    # Reject short error/captcha walls
    if len(md) < 800 and JUNK_PATTERNS.search(md):
        return None
    return md


# ---------------------------------------------------------------------------
# Async Downloaders
# ---------------------------------------------------------------------------

async def fetch_url_html(client: httpx.AsyncClient, url: str) -> str | None:
    try:
        resp = await client.get(url, follow_redirects=True, timeout=20.0)
        if resp.status_code == 200 and "text/html" in resp.headers.get("content-type", ""):
            return resp.text
    except httpx.HTTPError:
        return None
    return None


async def fetch_postmortem(
    client: httpx.AsyncClient,
    sem: asyncio.Semaphore,
    item: dict[str, Any],
    min_words: int,
) -> tuple[dict[str, Any], str, str] | None:
    async with sem:
        # Attempt 1: Origin URL
        html = await fetch_url_html(client, item["url"])
        if html:
            md = extract_clean_markdown(html, item["url"])
            if md and len(md.split()) >= min_words:
                return item, md, "origin"

        # Attempt 2: Recorded Wayback URL (or fallback snapshot query)
        archive_url = item.get("archive_url")
        if not archive_url:
            archive_url = f"https://web.archive.org/web/2/{item['url']}"

        html = await fetch_url_html(client, archive_url)
        if html:
            md = extract_clean_markdown(html, item["url"])
            if md and len(md.split()) >= min_words:
                return item, md, "wayback"

        return None


async def download_postmortems(
    candidates: list[dict[str, Any]],
    max_docs: int,
    min_words: int,
    concurrency: int,
) -> list[CorpusRecord]:
    OUT_PM_DIR.mkdir(parents=True, exist_ok=True)
    sem = asyncio.Semaphore(concurrency)
    records: list[CorpusRecord] = []
    seen_hashes: set[str] = set()

    print(f"[postmortems] Scanning {len(candidates)} candidates (target={max_docs}, min_words={min_words})...")

    async with httpx.AsyncClient(headers=HEADERS, http2=False) as client:
        tasks = [
            asyncio.create_task(fetch_postmortem(client, sem, item, min_words))
            for item in candidates
        ]
        pbar = tqdm(total=max_docs, desc="Postmortems saved", unit="doc")
        try:
            for coro in asyncio.as_completed(tasks):
                result = await coro
                if result is None:
                    continue
                item, md, fetched_from = result
                content_hash = sha256_text(md)
                if content_hash in seen_hashes:
                    continue
                seen_hashes.add(content_hash)

                year = extract_year(item["incident_date"])
                year_tag = str(year) if year else "undated"
                short_hash = content_hash[:6]
                doc_id = f"pm_{item['entity']}_{year_tag}_{short_hash}"
                out_path = OUT_PM_DIR / f"{doc_id}.md"

                header = (
                    f"# {item['title']}\n\n"
                    f"- **Entity:** {item['entity']}\n"
                    f"- **Incident Date:** {item['incident_date'] or 'unknown'}\n"
                    f"- **Source URL:** {item['url']}\n"
                    f"- **Categories:** {', '.join(item['categories'])}\n\n---\n\n"
                )
                out_path.write_text(header + md, encoding="utf-8")

                records.append(
                    CorpusRecord(
                        doc_id=doc_id,
                        doc_type="postmortem",
                        entity=item["entity"],
                        title=item["title"],
                        incident_date=item["incident_date"],
                        incident_year=year,
                        rfc_number=None,
                        categories=item["categories"],
                        source_url=item["url"],
                        fetched_from=fetched_from,
                        word_count=len(md.split()),
                        content_hash=f"sha256:{content_hash}",
                        filepath=str(out_path),
                    )
                )
                pbar.update(1)

                if len(records) >= max_docs:
                    for t in tasks:
                        if not t.done():
                            t.cancel()
                    break
        finally:
            pbar.close()

    return records


async def download_rfcs(concurrency: int) -> list[CorpusRecord]:
    OUT_RFC_DIR.mkdir(parents=True, exist_ok=True)
    sem = asyncio.Semaphore(concurrency)
    records: list[CorpusRecord] = []

    async def _fetch_rfc(client: httpx.AsyncClient, entry: dict[str, Any]) -> CorpusRecord | None:
        num = entry["rfc"]
        url = f"https://www.rfc-editor.org/rfc/rfc{num}.txt"
        async with sem:
            try:
                resp = await client.get(url, follow_redirects=True, timeout=25.0)
                resp.raise_for_status()
            except httpx.HTTPError as exc:
                print(f"[warn] Failed to download RFC {num}: {exc}")
                return None

        text = resp.text
        content_hash = sha256_text(text)
        doc_id = f"rfc_{num}"
        out_path = OUT_RFC_DIR / f"rfc{num}.txt"
        out_path.write_text(text, encoding="utf-8")

        return CorpusRecord(
            doc_id=doc_id,
            doc_type="rfc",
            entity="ietf",
            title=f"RFC {num}: {entry['title']}",
            incident_date=None,
            incident_year=None,
            rfc_number=num,
            categories=entry["tags"],
            source_url=url,
            fetched_from="rfc-editor",
            word_count=len(text.split()),
            content_hash=f"sha256:{content_hash}",
            filepath=str(out_path),
        )

    print(f"[rfcs] Downloading {len(CORE_RFCS)} core IETF RFCs...")
    async with httpx.AsyncClient(headers=HEADERS) as client:
        results = await asyncio.gather(*[_fetch_rfc(client, e) for e in CORE_RFCS])
        records = [r for r in results if r is not None]

    return records


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------

async def main() -> None:
    parser = argparse.ArgumentParser(description="Download Postmortems + RFCs RAG corpus.")
    parser.add_argument("--max-postmortems", type=int, default=90, help="Target number of clean postmortems (default: 90)")
    parser.add_argument("--min-words", type=int, default=350, help="Drop shallow blurbs under this word count (default: 350)")
    parser.add_argument("--concurrency", type=int, default=8, help="Concurrent HTTP connections (default: 8)")
    args = parser.parse_args()

    clone_icco_repo()
    candidates = load_postmortem_candidates()

    pm_records = await download_postmortems(
        candidates=candidates,
        max_docs=args.max_postmortems,
        min_words=args.min_words,
        concurrency=args.concurrency,
    )
    rfc_records = await download_rfcs(concurrency=args.concurrency)

    all_records = pm_records + rfc_records
    MANIFEST_PATH.parent.mkdir(parents=True, exist_ok=True)
    with MANIFEST_PATH.open("w", encoding="utf-8") as f:
        for rec in all_records:
            f.write(json.dumps(asdict(rec), ensure_ascii=False) + "\n")

    origin_hits = sum(1 for r in pm_records if r.fetched_from == "origin")
    wayback_hits = sum(1 for r in pm_records if r.fetched_from == "wayback")
    total_words = sum(r.word_count for r in all_records)

    print("\n=== Corpus Download Complete ===")
    print(f"Postmortems : {len(pm_records)} (origin: {origin_hits}, wayback fallback: {wayback_hits})")
    print(f"IETF RFCs   : {len(rfc_records)}")
    print(f"Total Words : {total_words:,}")
    print(f"Manifest    : {MANIFEST_PATH}")


if __name__ == "__main__":
    asyncio.run(main())
