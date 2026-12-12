"""Type-aware parsers for Incident Postmortem Markdown and IETF RFC text documents."""

import re
from dataclasses import dataclass
from pathlib import Path

from incident_rag.core.exceptions import CorpusParseError
from incident_rag.core.schemas import CorpusDocument


@dataclass
class ParsedSection:
    """A semantic section extracted from a postmortem or RFC document."""

    section_path: str
    text: str
    has_ascii_diagram: bool = False
    is_table: bool = False
    is_timeline: bool = False


# Regular expressions for structure detection
TIMELINESS_PATTERN = re.compile(
    r"\b(?:\d{1,2}:\d{2}(?::\d{2})?\s*(?:UTC|GMT|PST|PDT|EST|EDT|Z|AM|PM)|\d{4}-\d{2}-\d{2})\b",
    re.IGNORECASE,
)
ASCII_DIAGRAM_PATTERN = re.compile(
    r"(\+-+\+)|(\+-{3,})|(\|[ \w\d\+\-]*\|)|(0\s+1\s+2\s+3\s+4\s+5\s+6\s+7\s+8\s+9)|(<--|-->|<->)",
)
RFC_HEADING_PATTERN = re.compile(
    r"^(?:(?:[0-9]+(?:\.[0-9]+)*\.|Appendix\s+[A-Z](?:\.[0-9]+)*\.)\s+[A-Za-z0-9]|"
    r"(?:Abstract|Status of This Memo|Copyright Notice|Table of Contents|"
    r"Security Considerations|IANA Considerations|References|Authors?\' Addresses)\b)",
    re.MULTILINE,
)


class PostmortemMarkdownParser:
    """Parses clean Markdown incident postmortems into structured sections."""

    @classmethod
    def parse(cls, doc: CorpusDocument) -> list[ParsedSection]:
        """Parse a postmortem markdown file into hierarchical sections."""
        file_path = Path(doc.filepath)
        if not file_path.exists():
            raise CorpusParseError(f"Postmortem file not found: {file_path}")

        raw_content = file_path.read_text(encoding="utf-8")
        if not raw_content.strip():
            raise CorpusParseError(f"Postmortem file is empty: {file_path}")

        # Strip downloader metadata header if present above '---'
        body_content = cls._strip_front_metadata_block(raw_content)
        sections = cls._split_into_sections(body_content)

        if not sections:
            # Fallback to single section if no markdown headings exist
            sections.append(
                ParsedSection(
                    section_path=doc.title,
                    text=body_content.strip(),
                    has_ascii_diagram=bool(ASCII_DIAGRAM_PATTERN.search(body_content)),
                    is_table=cls._is_table_block(body_content),
                    is_timeline=bool(TIMELINESS_PATTERN.search(body_content)),
                )
            )

        return sections

    @classmethod
    def _strip_front_metadata_block(cls, content: str) -> str:
        """Strip downloader-generated metadata block above the first '---' line."""
        if content.startswith("#") and "\n---\n" in content:
            parts = content.split("\n---\n", 1)
            # Verify the top block has downloader markers before discarding
            if "- **Entity:**" in parts[0] or "- **Incident Date:**" in parts[0]:
                return parts[1].strip()
        return content.strip()

    @classmethod
    def _split_into_sections(cls, content: str) -> list[ParsedSection]:
        """Split markdown content by heading tags (#, ##, ###) while maintaining paths."""
        lines = content.splitlines()
        sections: list[ParsedSection] = []
        heading_stack: list[tuple[int, str]] = []
        current_lines: list[str] = []

        for line in lines:
            heading_match = re.match(r"^(#{1,4})\s+(.+)$", line.strip())
            if heading_match:
                # Flush previous section content
                if current_lines:
                    cls._flush_section(sections, heading_stack, current_lines)
                    current_lines = []

                level = len(heading_match.group(1))
                title = heading_match.group(2).strip()
                # Maintain hierarchical heading path
                while heading_stack and heading_stack[-1][0] >= level:
                    heading_stack.pop()
                heading_stack.append((level, title))
            else:
                current_lines.append(line)

        if current_lines:
            cls._flush_section(sections, heading_stack, current_lines)

        return sections

    @classmethod
    def _flush_section(
        cls,
        sections: list[ParsedSection],
        heading_stack: list[tuple[int, str]],
        lines: list[str],
    ) -> None:
        """Format and append a completed section block."""
        text = "\n".join(lines).strip()
        if not text:
            return

        path = " / ".join(title for _, title in heading_stack) or "Overview"
        is_table = cls._is_table_block(text)
        is_timeline = bool(TIMELINESS_PATTERN.search(text))
        has_diagram = bool(ASCII_DIAGRAM_PATTERN.search(text))

        sections.append(
            ParsedSection(
                section_path=path,
                text=text,
                has_ascii_diagram=has_diagram,
                is_table=is_table,
                is_timeline=is_timeline,
            )
        )

    @staticmethod
    def _is_table_block(text: str) -> bool:
        """Detect whether a block represents a markdown table."""
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        if len(lines) < 2:
            return False
        # Check for markdown table divider (| --- | --- |)
        return any(re.match(r"^\|(?:\s*:?-+:?\s*\|)+$", line) for line in lines)


class RFCPlainTextParser:
    """Parses raw IETF RFC plain-text files into clean numbered sections."""

    @classmethod
    def parse(cls, doc: CorpusDocument) -> list[ParsedSection]:
        """Parse an RFC text file into numbered hierarchical sections."""
        file_path = Path(doc.filepath)
        if not file_path.exists():
            raise CorpusParseError(f"RFC file not found: {file_path}")

        raw_content = file_path.read_text(encoding="utf-8")
        if not raw_content.strip():
            raise CorpusParseError(f"RFC file is empty: {file_path}")

        # Strip pagination boilerplate (form feeds and headers/footers)
        cleaned_content = cls._strip_pagination(raw_content)
        sections = cls._split_into_sections(cleaned_content)

        if not sections:
            sections.append(
                ParsedSection(
                    section_path=f"RFC {doc.rfc_number or ''}".strip(),
                    text=cleaned_content.strip(),
                    has_ascii_diagram=bool(ASCII_DIAGRAM_PATTERN.search(cleaned_content)),
                )
            )

        return sections

    @classmethod
    def _strip_pagination(cls, content: str) -> str:
        """Remove page break footers, form feeds, and repeating page headers."""
        # Strip classic RFC [Page N] followed by form feed and header
        cleaned = re.sub(r"\n?[^\n]*\[Page \d+\]\s*\n\x0c\s*\n[^\n]*\n", "\n", content)
        # Clean any remaining form feed characters and isolated page markers
        cleaned = re.sub(r"\x0c", "", cleaned)
        cleaned = re.sub(r"^[^\n]*\[Page \d+\][^\n]*$", "", cleaned, flags=re.MULTILINE)
        return cleaned

    @classmethod
    def _split_into_sections(cls, content: str) -> list[ParsedSection]:
        """Split cleaned RFC text on numbered section headings."""
        lines = content.splitlines()
        sections: list[ParsedSection] = []
        heading_stack: list[str] = []
        current_lines: list[str] = []

        for line in lines:
            line_stripped = line.strip()
            if cls._is_rfc_heading(line_stripped):
                if current_lines:
                    cls._flush_section(sections, heading_stack, current_lines)
                    current_lines = []
                cls._update_heading_stack(heading_stack, line_stripped)
            else:
                current_lines.append(line)

        if current_lines:
            cls._flush_section(sections, heading_stack, current_lines)

        return sections

    @staticmethod
    def _is_rfc_heading(line: str) -> bool:
        """Check if a line matches a top-level or subsection RFC heading."""
        if not line or len(line) > 90:
            return False
        # Match numbered headings (e.g., '5.1.2.  Stream Concurrency')
        num_pattern = r"^(?:[0-9]+(?:\.[0-9]+)*\.|Appendix\s+[A-Z](?:\.[0-9]+)*\.)\s+[A-Za-z0-9]"
        if re.match(num_pattern, line):
            return True
        # Match major standard sections
        standard_sections = {
            "abstract",
            "status of this memo",
            "copyright notice",
            "table of contents",
            "security considerations",
            "iana considerations",
            "references",
            "author's address",
            "authors' addresses",
        }
        return line.lower() in standard_sections

    @classmethod
    def _update_heading_stack(cls, stack: list[str], heading_line: str) -> None:
        """Update hierarchy stack based on numbered heading depth."""
        match = re.match(r"^([0-9]+(?:\.[0-9]+)*)\.", heading_line)
        if not match:
            stack.clear()
            stack.append(heading_line)
            return

        section_num = match.group(1)
        depth = len(section_num.split("."))
        while len(stack) >= depth:
            stack.pop()
        stack.append(heading_line)

    @classmethod
    def _flush_section(
        cls,
        sections: list[ParsedSection],
        heading_stack: list[str],
        lines: list[str],
    ) -> None:
        """Format and append a completed RFC section."""
        text = "\n".join(lines).strip()
        if not text:
            return

        path = " / ".join(heading_stack) or "General"
        has_diagram = bool(ASCII_DIAGRAM_PATTERN.search(text))

        sections.append(
            ParsedSection(
                section_path=path,
                text=text,
                has_ascii_diagram=has_diagram,
                is_table=False,
                is_timeline=False,
            )
        )


def parse_document(doc: CorpusDocument) -> list[ParsedSection]:
    """Route document parsing based on doc_type (postmortem vs. rfc)."""
    if doc.doc_type == "postmortem":
        return PostmortemMarkdownParser.parse(doc)
    if doc.doc_type == "rfc":
        return RFCPlainTextParser.parse(doc)
    raise CorpusParseError(f"Unsupported document type: {doc.doc_type}")
