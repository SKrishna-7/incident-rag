"""Offline unit tests for Postmortem and RFC document parsers."""

import re
from pathlib import Path

from incident_rag.core.schemas import CorpusDocument
from incident_rag.ingestion.parsers import (
    PostmortemMarkdownParser,
    RFCPlainTextParser,
    parse_document,
)


def test_postmortem_parser_extracts_hierarchical_sections_and_strips_header() -> None:
    """Verify that PostmortemMarkdownParser strips front-matter and retains section paths."""
    pm_path = Path("data/corpus/postmortems/pm_cloudflare_2023_9825f9.md")
    assert pm_path.exists(), f"Sample postmortem missing at {pm_path}"

    doc = CorpusDocument(
        doc_id="pm_cloudflare_2023_9825f9",
        doc_type="postmortem",
        entity="cloudflare",
        title="HTTP/2 Rapid Reset: deconstructing the record-breaking attack",
        incident_date="2023-10-10",
        incident_year=2023,
        rfc_number=None,
        categories=["security", "http2", "ddos"],
        source_url="https://blog.cloudflare.com/technical-breakdown-http2-rapid-reset-ddos-attack/",
        fetched_from="origin",
        word_count=3934,
        content_hash="sha256:test",
        filepath=str(pm_path),
    )

    sections = parse_document(doc)
    assert len(sections) >= 5, f"Expected multiple sections, got {len(sections)}"

    # Check that metadata front block is stripped from the first section
    first_section = sections[0]
    assert "- **Entity:**" not in first_section.text
    assert "- **Incident Date:**" not in first_section.text

    # Check that hierarchical paths exist
    section_paths = [s.section_path for s in sections]
    assert any("Detecting and Mitigating" in p for p in section_paths)


def test_second_postmortem_parses_cleanly() -> None:
    """Verify another real postmortem (undated Amazon incident) parses without error."""
    pm_path = Path("data/corpus/postmortems/pm_amazon_undated_5468b0.md")
    assert pm_path.exists(), f"Sample postmortem missing at {pm_path}"

    doc = CorpusDocument(
        doc_id="pm_amazon_undated_5468b0",
        doc_type="postmortem",
        entity="amazon",
        title="Amazon SimpleDB US East Region Disruption on June 13",
        incident_date=None,
        incident_year=None,
        rfc_number=None,
        categories=["cloud"],
        source_url="https://aws.amazon.com/message/65649/",
        fetched_from="origin",
        word_count=626,
        content_hash="sha256:test",
        filepath=str(pm_path),
    )

    sections = PostmortemMarkdownParser.parse(doc)
    assert len(sections) >= 1
    assert "- **Entity:**" not in sections[0].text
    assert len(sections[0].text) > 100


def test_rfc_parser_strips_pagination_and_detects_ascii_diagrams() -> None:
    """Verify that RFCPlainTextParser cleans page breaks and extracts ASCII packet diagrams."""
    rfc_path = Path("data/corpus/rfcs/rfc4271.txt")
    assert rfc_path.exists(), f"RFC file missing at {rfc_path}"

    doc = CorpusDocument(
        doc_id="rfc_4271",
        doc_type="rfc",
        entity="ietf",
        title="RFC 4271: A Border Gateway Protocol 4 (BGP-4)",
        incident_date=None,
        incident_year=None,
        rfc_number=4271,
        categories=["bgp", "routing"],
        source_url="https://www.rfc-editor.org/rfc/rfc4271.txt",
        fetched_from="rfc-editor",
        word_count=28995,
        content_hash="sha256:test",
        filepath=str(rfc_path),
    )

    sections = parse_document(doc)
    assert len(sections) >= 20, f"Expected multiple sections, got {len(sections)}"

    # Assert zero form-feeds or page markers remain in parsed section texts
    for section in sections:
        assert "\x0c" not in section.text, "Form feed character found in parsed RFC section"
        has_page = bool(re.search(r"\[Page \d+\]", section.text))
        assert not has_page, "Page marker found in parsed RFC section"

    # Verify at least one section has ASCII diagrams detected
    diagram_sections = [s for s in sections if s.has_ascii_diagram]
    assert len(diagram_sections) > 0, "Expected at least one ASCII diagram section in RFC 4271"


def test_rfc9113_parses_numbered_sections() -> None:
    """Verify modern RFC 9113 parses numbered section outlines."""
    rfc_path = Path("data/corpus/rfcs/rfc9113.txt")
    assert rfc_path.exists(), f"RFC file missing at {rfc_path}"

    doc = CorpusDocument(
        doc_id="rfc_9113",
        doc_type="rfc",
        entity="ietf",
        title="RFC 9113: HTTP/2",
        incident_date=None,
        incident_year=None,
        rfc_number=9113,
        categories=["http2", "streams"],
        source_url="https://www.rfc-editor.org/rfc/rfc9113.txt",
        fetched_from="rfc-editor",
        word_count=26185,
        content_hash="sha256:test",
        filepath=str(rfc_path),
    )

    sections = RFCPlainTextParser.parse(doc)
    assert len(sections) >= 20
    paths = [s.section_path for s in sections]
    assert any("Starting HTTP/2" in p for p in paths)
