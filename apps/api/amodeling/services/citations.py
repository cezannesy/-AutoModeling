from __future__ import annotations

import asyncio
import difflib
import hashlib
import json
import re
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import quote, quote_plus

import httpx

from ..database import db, now


class CitationVerificationRequired(RuntimeError):
    def __init__(self, records: list[dict[str, Any]], unavailable: bool = False) -> None:
        self.records = records
        self.unavailable = unavailable
        message = "Citation verification services are unavailable" if unavailable else "Unverified citations require review"
        super().__init__(message)


_DOI_RE = re.compile(r"\b10\.\d{4,9}/[-._;()/:A-Z0-9]+", re.I)
_TEX_CITATION_RE = re.compile(
    r"\\(?:cite|citep|citet|citealp|citealt|citeauthor|citeyear|citeyearpar|"
    r"autocite|parencite|textcite|footcite|smartcite|supercite|fullcite|"
    r"footfullcite|notecite|nocite)\*?(?:\s*\[[^]]*\]){0,2}\s*\{([^{}]+)\}",
    re.I,
)
_REFERENCE_TITLE = r"(?:参考文献|references|bibliography)"
_REFERENCE_HEADING_RE = re.compile(
    rf"(?im)(?:^\s{{0,3}}#{{1,6}}\s*{_REFERENCE_TITLE}\s*#*\s*$|"
    rf"^\s*{_REFERENCE_TITLE}\s*[:：]?\s*$|"
    rf"\\(?:chapter|section|subsection)\*?\s*\{{\s*{_REFERENCE_TITLE}\s*\}}|"
    r"\\begin\{thebibliography\}(?:\{[^}]*\})?)"
)
_NEXT_SECTION_RE = re.compile(
    r"(?im)(?:^\s{0,3}#{1,6}\s+|"
    r"\\(?:chapter|section|subsection)\*?\s*\{|"
    r"^\s*(?:附录|appendix|致谢|acknowledg(?:e)?ments?)\s*[:：]?\s*$|"
    r"\\end\{thebibliography\}|\\end\{document\})"
)
_DIAGNOSTIC_TEXT_FILES = {
    "compile_report.md",
    "citation_verification_report.md",
    "document_quota_report.md",
    "figure_manifest.md",
}


def _citation_text_files(workspace: Path) -> list[Path]:
    """Return authored paper sources, never generated diagnostics.

    Compile reports contain copied LaTeX error output.  Treating that output as
    a bibliography creates phantom DOI records and can permanently block the
    citation checkpoint after the underlying TeX error has been fixed.
    """
    paper = workspace / "paper"
    if not paper.is_dir():
        return []
    return [
        path
        for path in paper.rglob("*")
        if path.is_file()
        and path.suffix.lower() in {".tex", ".md"}
        and path.name.casefold() not in _DIAGNOSTIC_TEXT_FILES
        and not any(part.startswith(".") for part in path.relative_to(paper).parts)
    ]


def _clean(value: str | None) -> str:
    if not value:
        return ""
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]+", " ", value.lower()).strip()


def _similar(left: str | None, right: str | None) -> float:
    return difflib.SequenceMatcher(None, _clean(left), _clean(right)).ratio()


def _normalize_doi(value: str | None) -> str:
    if not value:
        return ""
    normalized = re.sub(
        r"^(?:https?://(?:dx\.)?doi\.org/|doi\s*:\s*)",
        "",
        value.strip(),
        flags=re.I,
    )
    return normalized.rstrip(".,;:]}>").lower()


def _latex_to_text(value: str) -> str:
    value = re.sub(r"(?m)(?<!\\)%.*$", " ", value)
    value = re.sub(r"\\(?:url|href)\s*\{([^{}]*)\}(?:\{([^{}]*)\})?", r" \2 \1 ", value)
    value = re.sub(r"\\[A-Za-z@]+\*?(?:\[[^]]*\])?\s*\{([^{}]*)\}", r"\1", value)
    value = re.sub(r"\\[A-Za-z@]+\*?", " ", value)
    value = value.replace(r"\_", "_").replace("~", " ").replace("{", " ").replace("}", " ")
    return re.sub(r"\s+", " ", value).strip()


def _metadata_from_raw(
    raw: str,
    *,
    key: str,
    path: Path,
    kind: str,
) -> dict[str, Any]:
    plain = _latex_to_text(raw)
    plain = re.sub(
        r"^\s*(?:\[\d+\]|\(\d+\)|（\d+）|\d+[.)、])\s*",
        "",
        plain,
    ).strip(" -*\t")
    doi_match = _DOI_RE.search(plain)
    year_match = re.search(r"(?<!\d)(?:18|19|20)\d{2}[a-z]?(?!\d)", plain, re.I)
    author_prefix = plain[: year_match.start()] if year_match else plain
    author = re.split(r"[.。;；]", author_prefix, maxsplit=1)[0].strip(" ,，()（）")
    return {
        "key": key,
        "title": plain or None,
        "author": author[:300] or None,
        "year": year_match.group(0)[:4] if year_match else None,
        "doi": _normalize_doi(doi_match.group(0)) if doi_match else None,
        "raw": plain,
        "path": path,
        "kind": kind,
    }


def _bib_entries(workspace: Path) -> dict[str, dict[str, Any]]:
    entries: dict[str, dict[str, Any]] = {}
    for path in (workspace / "paper").rglob("*.bib"):
        text = path.read_text(encoding="utf-8", errors="replace")
        for match in re.finditer(r"@\w+\s*\{\s*([^,]+),(.*?)(?=\n\s*@|\Z)", text, re.S):
            key, body = match.groups()
            fields: dict[str, Any] = {"key": key.strip(), "path": path}
            for field in ("title", "author", "year", "doi", "journal", "booktitle"):
                found = re.search(
                    rf"\b{field}\s*=\s*(?:\{{((?:[^{{}}]|\{{[^{{}}]*\}})*)\}}|\"([^\"]*)\")",
                    body,
                    re.S | re.I,
                )
                if found:
                    fields[field] = re.sub(
                        r"\s+", " ", found.group(1) or found.group(2) or ""
                    ).strip(" {}\"")
            fields["doi"] = _normalize_doi(fields.get("doi")) or None
            fields["kind"] = "bibtex"
            entries[fields["key"]] = fields
    return entries


def _bibitem_entries(workspace: Path) -> dict[str, dict[str, Any]]:
    entries: dict[str, dict[str, Any]] = {}
    for path in _citation_text_files(workspace):
        if path.suffix.lower() != ".tex":
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for match in re.finditer(
            r"\\bibitem(?:\s*\[[^]]*\])?\s*\{([^{}]+)\}(.*?)"
            r"(?=\\bibitem(?:\s*\[[^]]*\])?\s*\{|\\end\{thebibliography\}|\Z)",
            text,
            re.S | re.I,
        ):
            key = match.group(1).strip()
            if key:
                entries[key] = _metadata_from_raw(
                    match.group(2), key=key, path=path, kind="bibitem"
                )
    return entries


def _reference_sections(text: str) -> list[str]:
    sections: list[str] = []
    for heading in _REFERENCE_HEADING_RE.finditer(text):
        start = heading.end()
        following = _NEXT_SECTION_RE.search(text, start)
        end = following.start() if following else len(text)
        if end > start:
            sections.append(text[start:end])
    return sections


def _looks_like_reference(value: str) -> bool:
    plain = _latex_to_text(value).strip()
    if len(plain) < 12 or re.fullmatch(r"(?:暂无|无|none|n/?a|待补充)[。.]?", plain, re.I):
        return False
    enumerated = bool(
        re.match(r"^\s*(?:\[\d+\]|\(\d+\)|（\d+）|\d+[.)、]|[-*+]\s+)", value)
    )
    has_locator = bool(_DOI_RE.search(plain) or re.search(r"https?://|www\.", plain, re.I))
    has_year = bool(re.search(r"(?<!\d)(?:18|19|20)\d{2}[a-z]?(?!\d)", plain, re.I))
    has_type = bool(
        re.search(
            r"\[(?:J|M|C|D|R|EB/OL)\]|journal|proceedings|conference|press|publisher|"
            r"学报|期刊|出版社|会议论文|硕士学位论文|博士学位论文",
            plain,
            re.I,
        )
    )
    punctuation = len(re.findall(r"[.,，。:：;；]", plain))
    return has_locator or ((has_year or has_type) and (enumerated or punctuation >= 2 or len(plain) >= 35)) or (
        enumerated and punctuation >= 2 and len(plain) >= 25
    )


def _plaintext_reference_entries(workspace: Path) -> dict[str, dict[str, Any]]:
    entries: dict[str, dict[str, Any]] = {}
    for path in _citation_text_files(workspace):
        text = path.read_text(encoding="utf-8", errors="replace")
        for section in _reference_sections(text):
            section = re.sub(
                r"\\bibitem(?:\s*\[[^]]*\])?\s*\{[^{}]+\}.*?"
                r"(?=\\bibitem(?:\s*\[[^]]*\])?\s*\{|\\end\{thebibliography\}|\Z)",
                "",
                section,
                flags=re.S | re.I,
            )
            current: list[str] = []
            candidates: list[str] = []

            def flush() -> None:
                if current:
                    candidates.append(" ".join(current))
                    current.clear()

            for raw_line in section.splitlines():
                line = raw_line.strip()
                if not line:
                    flush()
                    continue
                if re.fullmatch(
                    r"\\(?:printbibliography|bibliography|bibliographystyle)(?:\[[^]]*\])?\{?[^}]*\}?",
                    line,
                    re.I,
                ):
                    continue
                starts_entry = bool(
                    re.match(
                        r"^(?:\[\d+\]|\(\d+\)|（\d+）|\d+[.)、]|[-*+]\s+)",
                        line,
                    )
                )
                if starts_entry or (current and _looks_like_reference(" ".join(current))):
                    flush()
                current.append(line)
            flush()
            for candidate in candidates:
                if not _looks_like_reference(candidate):
                    continue
                plain = _latex_to_text(candidate)
                doi_match = _DOI_RE.search(plain)
                key = (
                    f"doi:{_normalize_doi(doi_match.group(0))}"
                    if doi_match
                    else "plaintext:"
                    + hashlib.sha256(_clean(plain).encode("utf-8")).hexdigest()[:20]
                )
                entries.setdefault(
                    key,
                    _metadata_from_raw(candidate, key=key, path=path, kind="plaintext"),
                )
    return entries


def collect_citation_entries(workspace: Path) -> dict[str, dict[str, Any]]:
    """Collect every reference that can reach a paper or bibliography ledger."""
    entries = _bib_entries(workspace)
    for key, entry in _bibitem_entries(workspace).items():
        entries.setdefault(key, entry)
    for key, entry in _plaintext_reference_entries(workspace).items():
        entries.setdefault(key, entry)

    for path in _citation_text_files(workspace):
        text = path.read_text(encoding="utf-8", errors="replace")
        for block in _TEX_CITATION_RE.findall(text):
            for item in block.split(","):
                key = item.strip()
                if key and key != "*":
                    entries.setdefault(
                        key,
                        {"key": key, "path": path, "kind": "latex_citation"},
                    )
        if path.suffix.lower() == ".md":
            for block in re.findall(r"\[([^]]*@[A-Za-z0-9_:.\-/]+[^]]*)\]", text):
                for key in re.findall(r"(?:^|[;,\s])@([A-Za-z0-9_:.\-/]+)", block):
                    entries.setdefault(
                        key,
                        {"key": key, "path": path, "kind": "pandoc_citation"},
                    )
        # TeX represents a literal underscore as ``\\_``.  Normalize that
        # harmless escape before looking for inline DOI locators so an escaped
        # DOI is not re-added later as a truncated, phantom record.
        doi_text = text.replace(r"\_", "_")
        known_dois = {_normalize_doi(entry.get("doi")) for entry in entries.values()}
        for match in _DOI_RE.finditer(doi_text):
            doi = _normalize_doi(match.group(0))
            if not doi or doi in known_dois:
                continue
            key = f"doi:{doi}"
            context = doi_text[max(0, match.start() - 240) : min(len(doi_text), match.end() + 120)]
            entries.setdefault(
                key,
                _metadata_from_raw(context, key=key, path=path, kind="inline_doi"),
            )
            known_dois.add(doi)
    return entries


def _cited_keys(workspace: Path) -> set[str]:
    return set(collect_citation_entries(workspace))


def _first_author(value: str | None) -> str:
    if not value:
        return ""
    first = re.split(r"\s+and\s+|[;；、&]", value, maxsplit=1, flags=re.I)[0]
    if "," in first or "，" in first:
        first = re.split(r"[,，]", first, maxsplit=1)[0]
    cleaned = _clean(first).split()
    return cleaned[-1] if cleaned else ""


def _metadata_matches(entry: dict[str, Any], candidate: dict[str, Any]) -> bool:
    entry_title = _clean(entry.get("title"))
    candidate_title = _clean(candidate.get("title"))
    raw = _clean(entry.get("raw"))
    title_ok = _similar(entry_title, candidate_title) >= 0.82 or bool(
        len(candidate_title) >= 8 and candidate_title in raw
    )
    year = str(entry.get("year") or "")
    candidate_year = str(candidate.get("year") or "")
    year_ok = not year or not candidate_year or year == candidate_year
    author = _first_author(entry.get("author"))
    candidate_author = _first_author(candidate.get("author"))
    author_ok = not author or not candidate_author or author == candidate_author
    return title_ok and year_ok and author_ok


async def _provider_results(entry: dict[str, Any]) -> tuple[list[dict[str, Any]], int]:
    title = str(entry.get("title") or "")
    doi = str(entry.get("doi") or "").removeprefix("https://doi.org/").strip()
    sources: list[tuple[str, str]] = []
    if doi:
        sources.append(("crossref", f"https://api.crossref.org/works/{quote(doi, safe='')}"))
        sources.append(("doi", f"https://doi.org/{quote(doi, safe='/')}"))
    if title:
        encoded = quote_plus(title)
        sources.extend(
            [
                ("crossref_search", f"https://api.crossref.org/works?query.bibliographic={encoded}&rows=3"),
                ("openalex", f"https://api.openalex.org/works?search={encoded}&per-page=3"),
                ("semantic_scholar", f"https://api.semanticscholar.org/graph/v1/paper/search?query={encoded}&limit=3&fields=title,authors,year,externalIds,url"),
                ("dblp", f"https://dblp.org/search/publ/api?q={encoded}&h=3&format=json"),
            ]
        )
    matches: list[dict[str, Any]] = []
    reachable = 0
    headers = {"User-Agent": "AModeling/0.2 citation-verifier"}
    async with httpx.AsyncClient(timeout=20, follow_redirects=True, headers=headers) as client:
        for source, url in sources:
            try:
                response = await client.get(url, headers={"Accept": "application/json"})
                if response.status_code >= 500 or response.status_code in {408, 429}:
                    continue
                reachable += 1
                if response.status_code >= 400:
                    continue
                if source == "doi":
                    matches.append({"source": source, "doi_resolves": True, "url": str(response.url)})
                    continue
                data = response.json()
                matches.extend(_normalize_provider(source, data))
            except (httpx.HTTPError, ValueError, json.JSONDecodeError):
                continue
    return matches, reachable


def _normalize_provider(source: str, data: dict[str, Any]) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    if source == "crossref":
        items = [data.get("message") or {}]
    elif source == "crossref_search":
        items = (data.get("message") or {}).get("items") or []
    elif source == "openalex":
        for item in data.get("results") or []:
            authors = "; ".join(
                str(author.get("author", {}).get("display_name") or "") for author in item.get("authorships") or []
            )
            results.append({"source": source, "title": item.get("display_name"), "year": item.get("publication_year"), "author": authors, "doi": item.get("doi"), "url": item.get("id")})
        return results
    elif source == "semantic_scholar":
        for item in data.get("data") or []:
            authors = "; ".join(str(author.get("name") or "") for author in item.get("authors") or [])
            results.append({"source": source, "title": item.get("title"), "year": item.get("year"), "author": authors, "doi": (item.get("externalIds") or {}).get("DOI"), "url": item.get("url")})
        return results
    elif source == "dblp":
        hits = ((data.get("result") or {}).get("hits") or {}).get("hit") or []
        for hit in hits:
            item = hit.get("info") or {}
            authors_raw = (item.get("authors") or {}).get("author") or []
            if isinstance(authors_raw, dict):
                authors_raw = [authors_raw]
            authors = "; ".join(str(author.get("text") if isinstance(author, dict) else author) for author in authors_raw)
            results.append({"source": source, "title": item.get("title"), "year": item.get("year"), "author": authors, "doi": item.get("doi"), "url": item.get("url")})
        return results
    else:
        items = []
    for item in items:
        authors = "; ".join(
            " ".join(filter(None, (author.get("given"), author.get("family"))))
            for author in item.get("author") or []
        )
        date_parts = (item.get("published") or item.get("published-print") or {}).get("date-parts") or [[None]]
        results.append({"source": source, "title": (item.get("title") or [""])[0] if isinstance(item.get("title"), list) else item.get("title"), "year": date_parts[0][0], "author": authors, "doi": item.get("DOI"), "url": item.get("URL")})
    return results


async def _verify_one(entry: dict[str, Any]) -> dict[str, Any]:
    candidates, reachable = await _provider_results(entry)
    metadata_matches = [item for item in candidates if item.get("title") and _metadata_matches(entry, item)]
    matching_sources = sorted({str(item["source"]) for item in metadata_matches})
    doi_resolves = any(item.get("doi_resolves") for item in candidates)
    normalized_doi = _normalize_doi(entry.get("doi"))
    # Crossref's direct /works/<DOI> result is authoritative DOI metadata.  It
    # satisfies the same "DOI resolves and metadata matches" condition even
    # when a publisher's DOI landing page rejects the JSON Accept header.
    direct_doi_metadata = any(
        item.get("source") == "crossref"
        and normalized_doi
        and _normalize_doi(item.get("doi")) == normalized_doi
        for item in metadata_matches
    )
    verified = bool(
        (normalized_doi and (doi_resolves or direct_doi_metadata) and metadata_matches)
        or len(matching_sources) >= 2
    )
    return {
        "status": "verified" if verified else "unverified",
        "sources": matching_sources + (["doi"] if doi_resolves else []),
        "evidence": {"candidates": candidates[:12], "reachable_providers": reachable},
        "unavailable": reachable == 0,
    }


async def verify_citations(workflow_id: str, workspace: Path) -> dict[str, Any]:
    entries = collect_citation_entries(workspace)
    keys = sorted(entries)
    records: list[dict[str, Any]] = []

    # The ledger is a current-paper ledger, not an append-only log of compiler
    # diagnostics.  Retire records whose source no longer exists so they cannot
    # keep a later citation checkpoint blocked.
    if keys:
        placeholders = ",".join("?" for _ in keys)
        db.execute(
            f"UPDATE citation_records SET status='deleted',checked_at=? "
            f"WHERE workflow_id=? AND citation_key NOT IN ({placeholders}) "
            "AND status NOT IN ('deleted')",
            (now(), workflow_id, *keys),
        )
    else:
        db.execute(
            "UPDATE citation_records SET status='deleted',checked_at=? "
            "WHERE workflow_id=? AND status NOT IN ('deleted')",
            (now(), workflow_id),
        )

    async def verify(key: str) -> dict[str, Any]:
        existing = db.one(
            "SELECT * FROM citation_records WHERE workflow_id=? AND citation_key=?", (workflow_id, key)
        )
        if existing and existing.get("user_confirmed"):
            return existing
        entry = entries.get(key, {"key": key})
        result = await _verify_one(entry)
        result["evidence"]["origin"] = {
            "kind": entry.get("kind"),
            "path": (
                entry["path"].relative_to(workspace).as_posix()
                if isinstance(entry.get("path"), Path)
                else None
            ),
            "raw": entry.get("raw"),
        }
        record_id = existing["id"] if existing else uuid.uuid4().hex
        db.execute(
            """INSERT INTO citation_records(id,workflow_id,citation_key,title,authors,year,doi,status,sources,evidence,user_confirmed,checked_at,created_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,0,?,?) ON CONFLICT(workflow_id,citation_key) DO UPDATE SET
               title=excluded.title,authors=excluded.authors,year=excluded.year,doi=excluded.doi,status=excluded.status,
               sources=excluded.sources,evidence=excluded.evidence,checked_at=excluded.checked_at""",
            (
                record_id,
                workflow_id,
                key,
                entry.get("title"),
                json.dumps([item.strip() for item in re.split(r"\s+and\s+|;", str(entry.get("author") or "")) if item.strip()], ensure_ascii=False),
                int(entry["year"]) if str(entry.get("year") or "").isdigit() else None,
                entry.get("doi"),
                result["status"],
                json.dumps(result["sources"], ensure_ascii=False),
                json.dumps(result["evidence"], ensure_ascii=False),
                now(),
                now(),
            ),
        )
        return db.one("SELECT * FROM citation_records WHERE id=?", (record_id,)) or {}

    if keys:
        records = list(await asyncio.gather(*(verify(key) for key in keys)))
    unresolved = [record for record in records if record.get("status") != "verified"]
    unavailable = bool(unresolved) and all(
        int((json.loads(record.get("evidence") or "{}")).get("reachable_providers") or 0) == 0
        for record in unresolved
    )
    lines = ["# Citation Verification Report", "", f"- Cited records: {len(records)}", f"- Verified: {len(records) - len(unresolved)}", f"- Unresolved: {len(unresolved)}", ""]
    for record in records:
        lines.append(f"- [{record['status']}] {record['citation_key']}: {record.get('title') or 'metadata missing'}")
    (workspace / "CITATION_VERIFICATION_REPORT.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"records": records, "unresolved": unresolved, "unavailable": unavailable}


def remove_citation(workflow_id: str, workspace: Path, citation_key: str) -> None:
    escaped = re.escape(citation_key)
    for path in (workspace / "paper").rglob("*.bib"):
        text = path.read_text(encoding="utf-8", errors="replace")
        updated = re.sub(rf"@\w+\s*\{{\s*{escaped}\s*,.*?(?=\n@|\Z)", "", text, flags=re.S)
        if updated != text:
            path.write_text(updated, encoding="utf-8")
    for path in (workspace / "paper").rglob("*"):
        if not path.is_file() or path.suffix.lower() not in {".tex", ".md"}:
            continue
        text = path.read_text(encoding="utf-8", errors="replace")

        def replace(match: re.Match[str]) -> str:
            keys = [item.strip() for item in match.group(2).split(",") if item.strip() != citation_key]
            return match.group(1) + "{" + ",".join(keys) + "}" if keys else ""

        updated = re.sub(
            r"(\\(?:cite|citep|citet|citealp|citealt|citeauthor|citeyear|citeyearpar|"
            r"autocite|parencite|textcite|footcite|smartcite|supercite|fullcite|"
            r"footfullcite|notecite)(?:\s*\[[^]]*\]){0,2})\s*\{([^}]+)\}",
            replace,
            text,
            flags=re.I,
        )
        if updated != text:
            path.write_text(updated, encoding="utf-8")
    db.execute(
        "UPDATE citation_records SET status='deleted',checked_at=? WHERE workflow_id=? AND citation_key=?",
        (now(), workflow_id, citation_key),
    )
