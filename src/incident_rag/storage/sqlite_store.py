"""SQLite storage implementation for parent chunks and document idempotency tracking."""

import json
import sqlite3
from pathlib import Path

from incident_rag.core.exceptions import StorageConnectionError
from incident_rag.core.schemas import CorpusDocument, ParentChunk


class SQLiteParentStore:
    """Manages SQLite storage for hydrated parent chunks and document content hashes."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        """Initialize the store with a file path or in-memory database."""
        self.db_path = str(db_path)
        self._ensure_parent_directory()

    def _ensure_parent_directory(self) -> None:
        """Ensure parent directories exist for file-backed databases."""
        if self.db_path == ":memory:":
            return
        db_file = Path(self.db_path)
        db_file.parent.mkdir(parents=True, exist_ok=True)

    def _get_connection(self) -> sqlite3.Connection:
        """Open a database connection with foreign keys and WAL mode enabled."""
        try:
            connection = sqlite3.connect(self.db_path)
            connection.row_factory = sqlite3.Row
            # Enforce foreign key constraints across all connections
            connection.execute("PRAGMA foreign_keys = ON;")
            # Enable WAL mode for concurrent reads on file-backed databases
            if self.db_path != ":memory:":
                connection.execute("PRAGMA journal_mode = WAL;")
            return connection
        except sqlite3.Error as error:
            raise StorageConnectionError(
                f"Failed to connect to SQLite at '{self.db_path}': {error}"
            ) from error

    def init_schema(self) -> None:
        """Initialize the documents and parent_chunks relational tables."""
        create_documents_sql = """
        CREATE TABLE IF NOT EXISTS documents (
            doc_id TEXT PRIMARY KEY,
            doc_type TEXT NOT NULL,
            entity TEXT NOT NULL,
            title TEXT NOT NULL,
            incident_date TEXT,
            incident_year INTEGER,
            rfc_number INTEGER,
            categories_json TEXT NOT NULL,
            source_url TEXT NOT NULL,
            content_hash TEXT NOT NULL,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        """
        create_parents_sql = """
        CREATE TABLE IF NOT EXISTS parent_chunks (
            parent_id TEXT PRIMARY KEY,
            doc_id TEXT NOT NULL REFERENCES documents(doc_id) ON DELETE CASCADE,
            doc_type TEXT NOT NULL,
            entity TEXT NOT NULL,
            incident_year INTEGER,
            rfc_number INTEGER,
            section_path TEXT NOT NULL,
            text TEXT NOT NULL,
            token_count INTEGER NOT NULL,
            has_ascii_diagram INTEGER NOT NULL,
            content_hash TEXT NOT NULL
        );
        """
        create_index_sql = """
        CREATE INDEX IF NOT EXISTS idx_parent_chunks_doc_id
        ON parent_chunks(doc_id);
        """
        try:
            with self._get_connection() as connection:
                connection.execute(create_documents_sql)
                connection.execute(create_parents_sql)
                connection.execute(create_index_sql)
        except sqlite3.Error as error:
            raise StorageConnectionError(
                f"Failed to initialize SQLite schema: {error}"
            ) from error

    def get_doc_hash(self, doc_id: str) -> str | None:
        """Retrieve stored content hash for a document to evaluate idempotency."""
        sql = "SELECT content_hash FROM documents WHERE doc_id = ?;"
        try:
            with self._get_connection() as connection:
                cursor = connection.execute(sql, (doc_id,))
                row = cursor.fetchone()
                if row is None:
                    return None
                return str(row["content_hash"])
        except sqlite3.Error as error:
            raise StorageConnectionError(
                f"Failed to fetch content hash for doc_id '{doc_id}': {error}"
            ) from error

    def upsert_document_and_parents(
        self,
        doc: CorpusDocument,
        parents: list[ParentChunk],
    ) -> None:
        """Persist document metadata and replace all of its parent chunks atomically."""
        upsert_doc_sql = """
        INSERT INTO documents (
            doc_id, doc_type, entity, title, incident_date,
            incident_year, rfc_number, categories_json, source_url, content_hash
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(doc_id) DO UPDATE SET
            doc_type = excluded.doc_type,
            entity = excluded.entity,
            title = excluded.title,
            incident_date = excluded.incident_date,
            incident_year = excluded.incident_year,
            rfc_number = excluded.rfc_number,
            categories_json = excluded.categories_json,
            source_url = excluded.source_url,
            content_hash = excluded.content_hash,
            updated_at = CURRENT_TIMESTAMP;
        """
        delete_parents_sql = "DELETE FROM parent_chunks WHERE doc_id = ?;"
        insert_parent_sql = """
        INSERT INTO parent_chunks (
            parent_id, doc_id, doc_type, entity, incident_year,
            rfc_number, section_path, text, token_count,
            has_ascii_diagram, content_hash
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
        """
        doc_params = (
            doc.doc_id,
            doc.doc_type,
            doc.entity,
            doc.title,
            doc.incident_date,
            doc.incident_year,
            doc.rfc_number,
            json.dumps(doc.categories),
            doc.source_url,
            doc.content_hash,
        )
        parent_rows = [
            (
                parent.parent_id,
                parent.doc_id,
                parent.doc_type,
                parent.entity,
                parent.incident_year,
                parent.rfc_number,
                parent.section_path,
                parent.text,
                parent.token_count,
                1 if parent.has_ascii_diagram else 0,
                parent.content_hash,
            )
            for parent in parents
        ]
        try:
            with self._get_connection() as connection:
                connection.execute(upsert_doc_sql, doc_params)
                # Purge old parent chunks to prevent stale chunk drift
                connection.execute(delete_parents_sql, (doc.doc_id,))
                if parent_rows:
                    connection.executemany(insert_parent_sql, parent_rows)
        except sqlite3.Error as error:
            raise StorageConnectionError(
                f"Failed to upsert document and parents for doc_id '{doc.doc_id}': {error}"
            ) from error

    def delete_document(self, doc_id: str) -> None:
        """Remove a document and its cascading parent chunks from the store."""
        delete_doc_sql = "DELETE FROM documents WHERE doc_id = ?;"
        try:
            with self._get_connection() as connection:
                connection.execute(delete_doc_sql, (doc_id,))
        except sqlite3.Error as error:
            raise StorageConnectionError(
                f"Failed to delete document '{doc_id}': {error}"
            ) from error

    def get_parents(self, parent_ids: list[str]) -> list[ParentChunk]:
        """Retrieve hydrated parent chunks in the exact requested order."""
        if not parent_ids:
            return []

        # Batch lookup parent chunks using parameter placeholders
        placeholders = ", ".join("?" for _ in parent_ids)
        sql = f"""
        SELECT parent_id, doc_id, doc_type, entity, incident_year,
               rfc_number, section_path, text, token_count,
               has_ascii_diagram, content_hash
        FROM parent_chunks
        WHERE parent_id IN ({placeholders});
        """
        try:
            with self._get_connection() as connection:
                cursor = connection.execute(sql, parent_ids)
                rows = cursor.fetchall()
        except sqlite3.Error as error:
            raise StorageConnectionError(
                f"Failed to retrieve parent chunks: {error}"
            ) from error

        # Map by parent_id to preserve the caller's ranked retrieval order
        chunks_by_id: dict[str, ParentChunk] = {}
        for row in rows:
            chunk = ParentChunk(
                parent_id=row["parent_id"],
                doc_id=row["doc_id"],
                doc_type=row["doc_type"],
                entity=row["entity"],
                incident_year=row["incident_year"],
                rfc_number=row["rfc_number"],
                section_path=row["section_path"],
                text=row["text"],
                token_count=row["token_count"],
                has_ascii_diagram=bool(row["has_ascii_diagram"]),
                content_hash=row["content_hash"],
            )
            chunks_by_id[chunk.parent_id] = chunk

        ordered_parents: list[ParentChunk] = []
        for requested_id in parent_ids:
            if requested_id in chunks_by_id:
                ordered_parents.append(chunks_by_id[requested_id])

        return ordered_parents
