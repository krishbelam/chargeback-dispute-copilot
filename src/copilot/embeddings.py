"""Embedding providers. Each one returns unit-length vectors of EMBEDDING_DIM."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
from typing import Any, Protocol

from copilot.config import EMBEDDING_DIM, Settings


class Embedder(Protocol):
    name: str

    async def embed(self, texts: list[str]) -> list[list[float]]: ...


class HashEmbedder:
    """Feature hashing over words. Lexical only: it knows no synonyms or meaning."""

    name = "hash-v1"

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [self._one(text) for text in texts]

    @staticmethod
    def _one(text: str) -> list[float]:
        vector = [0.0] * EMBEDDING_DIM
        for word in re.findall(r"[a-z0-9]+", text.lower()):
            digest = hashlib.blake2b(word.encode(), digest_size=8).digest()
            index = int.from_bytes(digest[:4], "big") % EMBEDDING_DIM
            vector[index] += 1.0 if digest[4] % 2 else -1.0
        norm = math.sqrt(sum(v * v for v in vector))
        if norm == 0:
            vector[0] = norm = 1.0
        return [v / norm for v in vector]


class TitanEmbedder:
    """Amazon Titan Text Embeddings V2 on Bedrock. Uses the normal AWS credential chain."""

    def __init__(self, settings: Settings, client: Any = None) -> None:
        self.name = settings.titan_model_id
        if client is None:
            import boto3
            from botocore.config import Config

            client = boto3.client(
                "bedrock-runtime",
                region_name=settings.aws_region,
                config=Config(retries={"mode": "adaptive", "max_attempts": 5}, read_timeout=30),
            )
        self._client = client
        self._slots = asyncio.Semaphore(8)

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return list(await asyncio.gather(*(self._one(text) for text in texts)))

    async def _one(self, text: str) -> list[float]:
        async with self._slots:
            return await asyncio.to_thread(self._invoke, text)

    def _invoke(self, text: str) -> list[float]:
        response = self._client.invoke_model(
            modelId=self.name,
            body=json.dumps({"inputText": text, "dimensions": EMBEDDING_DIM, "normalize": True}),
        )
        vector: list[float] = json.loads(response["body"].read())["embedding"]
        return vector


class SentenceTransformerEmbedder:
    """Local model. Needs requirements-local.txt."""

    def __init__(self, settings: Settings) -> None:
        from sentence_transformers import SentenceTransformer

        self.name = settings.local_embedding_model
        self._model = SentenceTransformer(self.name)

    async def embed(self, texts: list[str]) -> list[list[float]]:
        vectors = await asyncio.to_thread(self._model.encode, texts, normalize_embeddings=True)
        result: list[list[float]] = vectors.tolist()
        if result and len(result[0]) != EMBEDDING_DIM:
            raise ValueError(f"{self.name} must produce {EMBEDDING_DIM} dimensions")
        return result


def make_embedder(settings: Settings) -> Embedder:
    if settings.embedding_provider == "titan":
        return TitanEmbedder(settings)
    if settings.embedding_provider == "sentence-transformers":
        return SentenceTransformerEmbedder(settings)
    return HashEmbedder()
