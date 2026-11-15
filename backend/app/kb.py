from dataclasses import dataclass
from functools import lru_cache

import boto3

from .config import get_settings


@dataclass
class Chunk:
    text: str
    score: float
    uri: str

    @property
    def name(self) -> str:
        return self.uri.rsplit("/", 1)[-1] if self.uri else "unknown"


@lru_cache
def _client():
    return boto3.client("bedrock-agent-runtime", region_name=get_settings().aws_region)


def retrieve(question: str) -> list[Chunk]:
    """Fetch passages from the Bedrock Knowledge Base, dropping low-relevance ones."""
    s = get_settings()
    resp = _client().retrieve(
        knowledgeBaseId=s.kb_id,
        retrievalQuery={"text": question},
        retrievalConfiguration={
            "vectorSearchConfiguration": {"numberOfResults": s.retrieval_top_k}
        },
    )
    chunks = []
    for r in resp.get("retrievalResults", []):
        text = (r.get("content") or {}).get("text", "").strip()
        score = r.get("score") or 0.0
        uri = (r.get("location") or {}).get("s3Location", {}).get("uri", "")
        if text and score >= s.min_relevance_score:
            chunks.append(Chunk(text=text, score=score, uri=uri))
    return chunks
