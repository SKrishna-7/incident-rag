"""Hierarchical parent-child chunker with contextual breadcrumbs and identifier extraction."""

import hashlib
import re

from incident_rag.core.schemas import ChildChunk, CorpusDocument, ParentChunk
from incident_rag.core.tokens import count_tokens
from incident_rag.ingestion.parsers import ParsedSection

# Regex patterns matching exact technical entities
IDENTIFIER_PATTERNS = [
    r"\bRFC\s+\d+\b",
    r"\bAS\d{2,6}\b",
    r"\b[A-Z][A-Z0-9_]{3,}[A-Z0-9]\b",
    r"\b[a-z0-9_]+(?:\.[a-z0-9_]+)+\b",
    r"\b0x[0-9a-fA-F]+\b",
    r"\b\d{1,2}:\d{2}\s*UTC\b",
    r"\bCVE-\d{4}-\d{4,7}\b",
]
COMBINED_IDENTIFIER_REGEX = re.compile("|".join(f"({p})" for p in IDENTIFIER_PATTERNS))


def extract_technical_identifiers(text: str) -> list[str]:
    """Extract and sort unique technical identifiers, RFCs, error codes, and hex tokens."""
    matches: set[str] = set()
    for match in COMBINED_IDENTIFIER_REGEX.finditer(text):
        token = match.group(0).strip()
        if token:
            matches.add(token)
    return sorted(matches)


class ParentChildChunker:
    """Builds large hydrated ParentChunks and focused ChildChunks with contextual headers."""

    def __init__(
        self,
        parent_token_target: int = 900,
        child_token_target: int = 220,
        child_token_overlap: int = 35,
    ) -> None:
        """Initialize chunker with configurable token window targets."""
        self.parent_token_target = parent_token_target
        self.child_token_target = child_token_target
        self.child_token_overlap = child_token_overlap

    def chunk_document(
        self,
        doc: CorpusDocument,
        sections: list[ParsedSection],
    ) -> tuple[list[ParentChunk], list[ChildChunk]]:
        """Orchestrate parent grouping and child window generation for a document."""
        parent_chunks = self.build_parent_chunks(doc, sections)
        child_chunks = self.build_child_chunks(doc, parent_chunks)
        return parent_chunks, child_chunks

    def build_parent_chunks(
        self,
        doc: CorpusDocument,
        sections: list[ParsedSection],
    ) -> list[ParentChunk]:
        """Group or split parsed sections into parent chunks (~800-1000 tokens)."""
        parent_chunks: list[ParentChunk] = []
        current_sections: list[ParsedSection] = []
        current_tokens = 0
        parent_index = 0

        for section in sections:
            section_tokens = count_tokens(section.text)

            # Never split atomic structures: keep diagrams and tables intact
            if section.has_ascii_diagram or section.is_table:
                if current_sections:
                    parent_chunks.append(
                        self._create_parent_chunk(doc, current_sections, parent_index)
                    )
                    parent_index += 1
                    current_sections = []
                    current_tokens = 0

                parent_chunks.append(
                    self._create_parent_chunk(doc, [section], parent_index)
                )
                parent_index += 1
                continue

            # Group adjacent sections if they fit within parent target
            if current_tokens + section_tokens <= self.parent_token_target:
                current_sections.append(section)
                current_tokens += section_tokens
            else:
                if current_sections:
                    parent_chunks.append(
                        self._create_parent_chunk(doc, current_sections, parent_index)
                    )
                    parent_index += 1
                    current_sections = []
                    current_tokens = 0

                # If single section exceeds target, partition it by paragraphs
                if section_tokens > self.parent_token_target:
                    sub_chunks = self._split_large_section(doc, section, parent_index)
                    parent_chunks.extend(sub_chunks)
                    parent_index += len(sub_chunks)
                else:
                    current_sections.append(section)
                    current_tokens = section_tokens

        if current_sections:
            parent_chunks.append(
                self._create_parent_chunk(doc, current_sections, parent_index)
            )

        return parent_chunks

    def _create_parent_chunk(
        self,
        doc: CorpusDocument,
        sections: list[ParsedSection],
        index: int,
    ) -> ParentChunk:
        """Construct a ParentChunk model from a list of grouped parsed sections."""
        combined_text = "\n\n".join(sec.text for sec in sections).strip()
        # Deduplicate section path breadcrumbs
        paths = [sec.section_path for sec in sections if sec.section_path]
        unique_paths = list(dict.fromkeys(paths))
        section_path = " / ".join(unique_paths) if unique_paths else doc.title

        content_hash = f"sha256:{hashlib.sha256(combined_text.encode('utf-8')).hexdigest()}"
        has_diagram = any(sec.has_ascii_diagram for sec in sections)

        return ParentChunk(
            parent_id=f"{doc.doc_id}_p{index:03d}",
            doc_id=doc.doc_id,
            doc_type=doc.doc_type,
            entity=doc.entity,
            incident_year=doc.incident_year,
            rfc_number=doc.rfc_number,
            section_path=section_path,
            text=combined_text,
            token_count=count_tokens(combined_text),
            has_ascii_diagram=has_diagram,
            content_hash=content_hash,
        )

    def _split_large_section(
        self,
        doc: CorpusDocument,
        section: ParsedSection,
        start_index: int,
    ) -> list[ParentChunk]:
        """Split an oversized section across paragraph boundaries into parent chunks."""
        paragraphs = section.text.split("\n\n")
        chunks: list[ParentChunk] = []
        accumulated: list[str] = []
        current_tokens = 0
        idx = start_index

        for para in paragraphs:
            para_tokens = count_tokens(para)
            if current_tokens + para_tokens <= self.parent_token_target or not accumulated:
                accumulated.append(para)
                current_tokens += para_tokens
            else:
                text = "\n\n".join(accumulated).strip()
                chunks.append(
                    ParentChunk(
                        parent_id=f"{doc.doc_id}_p{idx:03d}",
                        doc_id=doc.doc_id,
                        doc_type=doc.doc_type,
                        entity=doc.entity,
                        incident_year=doc.incident_year,
                        rfc_number=doc.rfc_number,
                        section_path=section.section_path,
                        text=text,
                        token_count=count_tokens(text),
                        has_ascii_diagram=section.has_ascii_diagram,
                        content_hash=f"sha256:{hashlib.sha256(text.encode()).hexdigest()}",
                    )
                )
                idx += 1
                accumulated = [para]
                current_tokens = para_tokens

        if accumulated:
            text = "\n\n".join(accumulated).strip()
            chunks.append(
                ParentChunk(
                    parent_id=f"{doc.doc_id}_p{idx:03d}",
                    doc_id=doc.doc_id,
                    doc_type=doc.doc_type,
                    entity=doc.entity,
                    incident_year=doc.incident_year,
                    rfc_number=doc.rfc_number,
                    section_path=section.section_path,
                    text=text,
                    token_count=count_tokens(text),
                    has_ascii_diagram=section.has_ascii_diagram,
                    content_hash=f"sha256:{hashlib.sha256(text.encode()).hexdigest()}",
                )
            )

        return chunks

    def build_child_chunks(
        self,
        doc: CorpusDocument,
        parents: list[ParentChunk],
    ) -> list[ChildChunk]:
        """Create granular child chunks with contextual headers and overlap."""
        child_chunks: list[ChildChunk] = []
        global_child_index = 0

        for parent in parents:
            # Build deterministic contextual header prefix
            if doc.doc_type == "postmortem":
                date_tag = doc.incident_date or "undated"
                contextual_header = (
                    f"[Postmortem | {doc.entity} | {date_tag} | Section: {parent.section_path}]"
                )
            else:
                contextual_header = (
                    f"[RFC {doc.rfc_number or ''} | Section: {parent.section_path}]"
                )

            windows = self._slice_into_windows(parent.text)

            for raw_chunk_text in windows:
                indexed_text = f"{contextual_header}\n{raw_chunk_text}"
                identifiers = extract_technical_identifiers(raw_chunk_text)

                child_chunks.append(
                    ChildChunk(
                        chunk_id=f"{doc.doc_id}_c{global_child_index:04d}",
                        parent_id=parent.parent_id,
                        doc_id=doc.doc_id,
                        doc_type=doc.doc_type,
                        entity=doc.entity,
                        incident_date=doc.incident_date,
                        incident_year=doc.incident_year,
                        rfc_number=doc.rfc_number,
                        categories=doc.categories,
                        section_path=parent.section_path,
                        contextual_header=contextual_header,
                        raw_text=raw_chunk_text,
                        indexed_text=indexed_text,
                        extracted_identifiers=identifiers,
                    )
                )
                global_child_index += 1

        return child_chunks

    def _slice_into_windows(self, text: str) -> list[str]:
        """Slice parent text into overlapping child chunks using paragraph boundaries."""
        paragraphs = [p.strip() for p in text.split("\n\n") if p.strip()]
        if not paragraphs:
            return [text.strip()] if text.strip() else []

        windows: list[str] = []
        current_block: list[str] = []
        current_tokens = 0

        for para in paragraphs:
            para_tokens = count_tokens(para)

            # If single paragraph exceeds target, split by sentences
            if para_tokens > self.child_token_target:
                if current_block:
                    windows.append("\n\n".join(current_block))
                    current_block = []
                    current_tokens = 0
                sentence_windows = self._slice_by_sentences(para)
                windows.extend(sentence_windows)
                continue

            if current_tokens + para_tokens <= self.child_token_target:
                current_block.append(para)
                current_tokens += para_tokens
            else:
                if current_block:
                    windows.append("\n\n".join(current_block))
                # Carry over last paragraph for overlap
                overlap_block = [current_block[-1]] if current_block else []
                current_block = overlap_block + [para]
                current_tokens = sum(count_tokens(p) for p in current_block)

        if current_block:
            windows.append("\n\n".join(current_block))

        return windows

    def _slice_by_sentences(self, paragraph: str) -> list[str]:
        """Slice an oversized paragraph into overlapping sentence windows."""
        sentences = re.split(r"(?<=[.!?])\s+", paragraph)
        windows: list[str] = []
        current: list[str] = []
        current_tokens = 0

        for sentence in sentences:
            sent_tokens = count_tokens(sentence)
            if current_tokens + sent_tokens <= self.child_token_target or not current:
                current.append(sentence)
                current_tokens += sent_tokens
            else:
                windows.append(" ".join(current))
                # Retain last sentence for window overlap
                current = [current[-1], sentence]
                current_tokens = sum(count_tokens(s) for s in current)

        if current:
            windows.append(" ".join(current))

        return windows
