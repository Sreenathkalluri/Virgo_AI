"""OpenAI embeddings adapter shared by indexing and question retrieval."""
import json
import math
from urllib.error import HTTPError, URLError
from urllib.request import Request

from fastapi import HTTPException

from chat.chat_latency import provider_timeout
from config.runtime_config import embedding_api_key, open_provider_request as urlopen, provider_base_url

from config.operational_settings import operational_settings

MODEL = operational_settings().EMBEDDING_MODEL
DIMENSIONS = operational_settings().EMBEDDING_DIMENSIONS
BATCH_SIZE = 64


class EmbeddingResult:
    def __init__(self, values):
        self.values = values

    def tolist(self):
        return self.values


class OpenAIEmbeddings:
    # Keep the existing encode(...).tolist() contract without a local ML dependency.
    def encode(self, texts, normalize_embeddings=True, *, timeout=90):
        single = isinstance(texts, str)
        inputs = [texts] if single else list(texts)
        if not inputs or any(not isinstance(t, str) or not t.strip() for t in inputs):
            raise ValueError("Embedding input must be non-empty text.")
        key = embedding_api_key()
        if not key:
            raise HTTPException(503, "Embedding API key is not configured.")
        try:
            base = provider_base_url("EMBEDDING_BASE_URL", "https://api.openai.com/v1")
        except ValueError:
            raise HTTPException(503, "The embedding provider URL is invalid.") from None
        vectors = []
        for offset in range(0, len(inputs), BATCH_SIZE):
            batch = inputs[offset:offset + BATCH_SIZE]
            request = Request(
                base + "/embeddings",
                data=json.dumps({
                    "model": MODEL, "input": batch,
                    "dimensions": DIMENSIONS, "encoding_format": "float",
                }).encode("utf-8"),
                headers={"Authorization": "Bearer " + key,
                         "Content-Type": "application/json"},
                method="POST",
            )
            try:
                with urlopen(request, timeout=provider_timeout(timeout)) as response:
                    result = json.load(response)
            except HTTPError as exc:
                status = exc.code
                exc.close()
                detail = {
                    401: "Embedding authentication failed. Check the configured API key.",
                    403: "Embedding model access is not permitted for this project.",
                    404: "Embedding model or endpoint is unavailable.",
                    429: "Embedding API quota or rate limit reached.",
                }.get(status, "Embedding provider request failed.")
                raise HTTPException(429 if status == 429 else 502, detail) from None
            except (URLError, TimeoutError, OSError):
                raise HTTPException(502, "Embedding provider could not be reached.") from None
            except (ValueError, UnicodeError):
                raise HTTPException(502, "Embedding provider returned invalid JSON.") from None

            try:
                if result.get("model") != MODEL:
                    raise ValueError("Unexpected model")
                records = result["data"]
                if len(records) != len(batch):
                    raise ValueError("Unexpected embedding count")
                by_index = {}
                for item in records:
                    index, vector = item["index"], item["embedding"]
                    if (type(index) is not int or index in by_index
                            or not 0 <= index < len(batch) or len(vector) != DIMENSIONS):
                        raise ValueError("Invalid response shape")
                    if any(type(v) not in (int, float) or not math.isfinite(v) for v in vector):
                        raise ValueError("Invalid vector")
                    norm = math.sqrt(sum(v*v for v in vector))
                    if norm == 0:
                        raise ValueError("Zero vector")
                    by_index[index] = [v / norm for v in vector] if normalize_embeddings else vector
                vectors.extend(by_index[i] for i in range(len(batch)))
            except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
                raise HTTPException(502, "Embedding provider returned incompatible vectors.") from None
        return EmbeddingResult(vectors[0] if single else vectors)
