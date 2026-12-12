"""Qdrant vector store adapter supporting dense and sparse hybrid retrieval with RRF."""

import uuid

from qdrant_client import QdrantClient, models
from qdrant_client.http.exceptions import UnexpectedResponse

from incident_rag.core.exceptions import RetrievalError, StorageConnectionError
from incident_rag.core.schemas import ChildChunk, MetadataFilter, RetrievedChunk, SparseVector


class QdrantVectorStore:
    """Manages Qdrant vector operations with named dense and sparse vectors."""

    def __init__(
        self,
        url: str = "http://localhost:6333",
        collection_name: str = "incident_rag",
        client: QdrantClient | None = None,
    ) -> None:
        """Initialize with an endpoint URL, collection name, or injected client."""
        self.url = url
        self.collection_name = collection_name
        self._client = client

    @property
    def client(self) -> QdrantClient:
        """Lazily initialize the QdrantClient if not injected."""
        if self._client is None:
            self._client = QdrantClient(url=self.url)
        return self._client

    def _chunk_id_to_uuid(self, chunk_id: str) -> str:
        """Deterministically convert a human-readable chunk_id into a valid UUID string.

        Qdrant requires point IDs to be valid UUIDs or integers. Using UUIDv5 ensures
        idempotent point updates while keeping chunk_id in the payload for human inspection.
        """
        return str(uuid.uuid5(uuid.NAMESPACE_DNS, chunk_id))

    def ensure_collection(self, dense_dim: int) -> None:
        """Create the collection with named dense and sparse vectors and payload indexes."""
        try:
            if self.client.collection_exists(self.collection_name):
                return

            # Configure dual named vector spaces: dense for semantics, sparse for BM25
            vectors_config = {
                "dense": models.VectorParams(
                    size=dense_dim,
                    distance=models.Distance.COSINE,
                ),
            }
            sparse_vectors_config = {
                # Why Modifier.IDF: FastEmbed Qdrant/bm25 emits term-frequency document weights,
                # allowing Qdrant to compute exact collection-wide IDF dynamically on query.
                "sparse": models.SparseVectorParams(modifier=models.Modifier.IDF),
            }

            self.client.create_collection(
                collection_name=self.collection_name,
                vectors_config=vectors_config,
                sparse_vectors_config=sparse_vectors_config,
            )

            # Build metadata payload indexes for fast pre-filtering
            self._create_payload_indexes()
        except (UnexpectedResponse, Exception) as error:
            raise StorageConnectionError(
                f"Failed to ensure Qdrant collection '{self.collection_name}': {error}"
            ) from error

    def _create_payload_indexes(self) -> None:
        """Create keyword and integer payload indexes for metadata pre-filtering."""
        keyword_fields = ["doc_id", "doc_type", "entity", "categories"]
        for field in keyword_fields:
            self.client.create_payload_index(
                collection_name=self.collection_name,
                field_name=field,
                field_schema=models.PayloadSchemaType.KEYWORD,
            )

        integer_fields = ["incident_year", "rfc_number"]
        for field in integer_fields:
            self.client.create_payload_index(
                collection_name=self.collection_name,
                field_name=field,
                field_schema=models.PayloadSchemaType.INTEGER,
            )

    def delete_by_doc_id(self, doc_id: str) -> None:
        """Delete all child chunk points belonging to a specific document."""
        doc_filter = models.Filter(
            must=[
                models.FieldCondition(
                    key="doc_id",
                    match=models.MatchValue(value=doc_id),
                ),
            ]
        )
        try:
            self.client.delete(
                collection_name=self.collection_name,
                points_selector=doc_filter,
                wait=True,
            )
        except (UnexpectedResponse, Exception) as error:
            raise StorageConnectionError(
                f"Failed to delete points for doc_id '{doc_id}': {error}"
            ) from error

    def upsert_chunks(
        self,
        chunks: list[ChildChunk],
        dense_vectors: list[list[float]],
        sparse_vectors: list[SparseVector],
    ) -> None:
        """Batch-insert child chunks with both dense embeddings and sparse BM25 vectors."""
        if not chunks:
            return

        if len(chunks) != len(dense_vectors) or len(chunks) != len(sparse_vectors):
            raise ValueError(
                f"Length mismatch: {len(chunks)} chunks, "
                f"{len(dense_vectors)} dense vectors, {len(sparse_vectors)} sparse vectors"
            )

        points = self._build_points(chunks, dense_vectors, sparse_vectors)
        batch_size = 64

        try:
            for offset in range(0, len(points), batch_size):
                batch = points[offset : offset + batch_size]
                self.client.upsert(
                    collection_name=self.collection_name,
                    points=batch,
                    wait=True,
                )
        except (UnexpectedResponse, Exception) as error:
            raise StorageConnectionError(
                f"Failed to upsert points into collection '{self.collection_name}': {error}"
            ) from error

    def _build_points(
        self,
        chunks: list[ChildChunk],
        dense_vectors: list[list[float]],
        sparse_vectors: list[SparseVector],
    ) -> list[models.PointStruct]:
        """Convert chunk models and vectors into Qdrant PointStruct instances."""
        points: list[models.PointStruct] = []
        for index, chunk in enumerate(chunks):
            point_id = self._chunk_id_to_uuid(chunk.chunk_id)
            vector_dict = {
                "dense": dense_vectors[index],
                "sparse": models.SparseVector(
                    indices=sparse_vectors[index].indices,
                    values=sparse_vectors[index].values,
                ),
            }
            payload = {
                "chunk_id": chunk.chunk_id,
                "parent_id": chunk.parent_id,
                "doc_id": chunk.doc_id,
                "doc_type": chunk.doc_type,
                "entity": chunk.entity,
                "incident_date": chunk.incident_date,
                "incident_year": chunk.incident_year,
                "rfc_number": chunk.rfc_number,
                "categories": chunk.categories,
                "section_path": chunk.section_path,
                "contextual_header": chunk.contextual_header,
                "raw_text": chunk.raw_text,
                "indexed_text": chunk.indexed_text,
                "extracted_identifiers": chunk.extracted_identifiers,
            }
            points.append(
                models.PointStruct(id=point_id, vector=vector_dict, payload=payload)
            )
        return points

    def _build_qdrant_filter(
        self, metadata_filter: MetadataFilter | None
    ) -> models.Filter | None:
        """Translate domain metadata filter constraints into Qdrant Filter conditions."""
        if metadata_filter is None:
            return None

        conditions: list[models.Condition] = []

        if metadata_filter.doc_type:
            conditions.append(
                models.FieldCondition(
                    key="doc_type",
                    match=models.MatchValue(value=metadata_filter.doc_type),
                )
            )
        if metadata_filter.entity:
            conditions.append(
                models.FieldCondition(
                    key="entity",
                    match=models.MatchValue(value=metadata_filter.entity),
                )
            )
        if metadata_filter.incident_year is not None:
            conditions.append(
                models.FieldCondition(
                    key="incident_year",
                    match=models.MatchValue(value=metadata_filter.incident_year),
                )
            )
        if metadata_filter.rfc_number is not None:
            conditions.append(
                models.FieldCondition(
                    key="rfc_number",
                    match=models.MatchValue(value=metadata_filter.rfc_number),
                )
            )
        if metadata_filter.categories:
            conditions.append(
                models.FieldCondition(
                    key="categories",
                    match=models.MatchAny(any=metadata_filter.categories),
                )
            )

        if not conditions:
            return None
        return models.Filter(must=conditions)

    def search_dense(
        self,
        query_vector: list[float],
        top_k: int,
        filter_criteria: MetadataFilter | None = None,
    ) -> list[RetrievedChunk]:
        """Execute nearest-neighbor vector search over dense vector embeddings."""
        qdrant_filter = self._build_qdrant_filter(filter_criteria)
        try:
            response = self.client.query_points(
                collection_name=self.collection_name,
                query=query_vector,
                using="dense",
                query_filter=qdrant_filter,
                limit=top_k,
                with_payload=True,
            )
            return [
                self._map_point_to_retrieved_chunk(point, "dense")
                for point in response.points
            ]
        except (UnexpectedResponse, Exception) as error:
            raise RetrievalError(f"Dense search failed on Qdrant: {error}") from error

    def search_hybrid(
        self,
        dense_vector: list[float],
        sparse_vector: SparseVector,
        dense_top_k: int,
        sparse_top_k: int,
        rrf_k: int,
        filter_criteria: MetadataFilter | None = None,
    ) -> list[RetrievedChunk]:
        """Execute prefetch hybrid search across dense and sparse vectors fused with RRF."""
        qdrant_filter = self._build_qdrant_filter(filter_criteria)
        dense_prefetch = models.Prefetch(
            query=dense_vector,
            using="dense",
            filter=qdrant_filter,
            limit=dense_top_k,
        )
        sparse_prefetch = models.Prefetch(
            query=models.SparseVector(
                indices=sparse_vector.indices,
                values=sparse_vector.values,
            ),
            using="sparse",
            filter=qdrant_filter,
            limit=sparse_top_k,
        )
        fusion_query = models.FusionQuery(fusion=models.Fusion.RRF)
        total_limit = max(dense_top_k, sparse_top_k)

        try:
            response = self.client.query_points(
                collection_name=self.collection_name,
                prefetch=[dense_prefetch, sparse_prefetch],
                query=fusion_query,
                limit=total_limit,
                with_payload=True,
            )
            return [
                self._map_point_to_retrieved_chunk(point, "hybrid_rrf")
                for point in response.points
            ]
        except (UnexpectedResponse, Exception) as error:
            raise RetrievalError(f"Hybrid search failed on Qdrant: {error}") from error

    def _map_point_to_retrieved_chunk(
        self,
        point: models.ScoredPoint,
        stage: str,
    ) -> RetrievedChunk:
        """Map a scored Qdrant point to the domain RetrievedChunk schema."""
        payload = point.payload or {}
        return RetrievedChunk(
            chunk_id=str(payload.get("chunk_id", "")),
            parent_id=str(payload.get("parent_id", "")),
            doc_id=str(payload.get("doc_id", "")),
            score=float(point.score),
            rerank_score=None,
            source_stage=stage,  # type: ignore[arg-type]
            text=str(payload.get("raw_text", "")),
            section_path=str(payload.get("section_path", "")),
            entity=str(payload.get("entity", "")),
            doc_type=payload.get("doc_type", "postmortem"),
        )
