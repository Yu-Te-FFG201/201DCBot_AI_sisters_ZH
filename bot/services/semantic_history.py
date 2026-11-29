from bot.services.round_runtime import query_cached
from pathlib import Path
from hashlib import sha256
from threading import RLock

import numpy as np


QUERY_PREFIX = "为这个句子生成表示以用于检索相关文章："
MAX_LENGTH = 192
BATCH_SIZE = 12
_ENCODING_POLICY = "bge-cls-l2-float32:v2:max192:batch12:separate-documents-query-prefix-v1"


def _model_fingerprint(model_dir: Path) -> str:
    """Content identity, independent of installation path; calculated once at load."""
    digest = sha256(_ENCODING_POLICY.encode("utf-8"))
    for name in ("model_quantized.onnx", "tokenizer.json"):
        digest.update(name.encode("utf-8") + b"\0")
        with (model_dir / name).open("rb") as source:
            for block in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(block)
        digest.update(b"\0")
    return "bge:" + digest.hexdigest()


class SemanticHistory:
    """Run FlagEmbedding's BGE model locally with CLS pooling and cosine similarity."""

    def __init__(self, model_dir: Path) -> None:
        import onnxruntime as ort
        from tokenizers import Tokenizer

        model_dir = Path(model_dir)
        self._lock = RLock()
        self._model_signature = _model_fingerprint(model_dir)
        self.tokenizer = Tokenizer.from_file(str(model_dir / "tokenizer.json"))
        self.tokenizer.enable_truncation(max_length=MAX_LENGTH)
        self.tokenizer.enable_padding(pad_id=self.tokenizer.token_to_id("[PAD]"))
        options = ort.SessionOptions()
        options.intra_op_num_threads = 2
        options.inter_op_num_threads = 1
        self.model = ort.InferenceSession(
            str(model_dir / "model_quantized.onnx"), sess_options=options,
            providers=["CPUExecutionProvider"],
        )
        self.input_names = {entry.name for entry in self.model.get_inputs()}
        shape = self.model.get_outputs()[0].shape
        size = shape[-1] if shape else None
        self._dimension = int(size) if isinstance(size, int) and size > 0 else 0
        if not self._dimension:
            # Models with symbolic output dimensions need one bounded warm-up.
            self._encode_texts([""])

    @property
    def model_signature(self) -> str:
        return self._model_signature

    @property
    def dimension(self) -> int:
        return self._dimension

    def encode_documents(self, passages: list[str]) -> np.ndarray:
        """Encode each document once, without a query prefix or automatic expansion.

        The existing 192-token truncation policy still applies to every document;
        callers may choose bounded source chunks before invoking this method.
        """
        return self._encode_texts(passages)

    def encode_query(self, query: str) -> np.ndarray:
        """Return one normalized float32 query vector, using BGE's query prefix."""
        if not isinstance(query, str):
            raise TypeError("Semantic query must be text")
        return query_cached(self.model_signature,query,lambda:self._encode_texts([QUERY_PREFIX + query])[0])

    def _encode_texts(self, texts: list[str]) -> np.ndarray:
        if not isinstance(texts, (list, tuple)) or any(not isinstance(text, str) for text in texts):
            raise TypeError("Semantic documents must be a list of text")
        with self._lock:
            if not texts:
                return np.empty((0, self._dimension), dtype=np.float32)
            vectors = []
            for offset in range(0, len(texts), BATCH_SIZE):
                encoded = self.tokenizer.encode_batch(texts[offset:offset + BATCH_SIZE])
                inputs = {
                    "input_ids": [entry.ids for entry in encoded],
                    "attention_mask": [entry.attention_mask for entry in encoded],
                    "token_type_ids": [entry.type_ids for entry in encoded],
                }
                hidden = np.asarray(self.model.run(None, {
                    name: np.asarray(inputs[name], dtype=np.int64) for name in self.input_names
                })[0])
                if hidden.ndim != 3 or hidden.shape[0] != len(encoded) or hidden.shape[1] < 1:
                    raise ValueError("Invalid BGE embedding output shape")
                cls = np.asarray(hidden[:, 0, :], dtype=np.float32)
                dimension = cls.shape[1]
                if not self._dimension:
                    self._dimension = dimension
                if dimension != self._dimension or not dimension or not np.isfinite(cls).all():
                    raise ValueError("Invalid BGE embedding dimensions or values")
                norms = np.linalg.norm(cls, axis=1, keepdims=True)
                if not np.isfinite(norms).all() or np.any(norms <= 1e-12):
                    raise ValueError("BGE returned a non-normalizable embedding")
                vectors.append(np.asarray(cls / norms, dtype=np.float32))
            return np.concatenate(vectors, axis=0)

    def scores(self, query: str, passages: list[str]) -> dict[str, float]:
        if not isinstance(query, str):
            raise TypeError("Semantic query must be text")
        if not isinstance(passages, (list, tuple)) or any(not isinstance(text, str) for text in passages):
            raise TypeError("Semantic documents must be a list of text")
        if not passages:
            return {}
        # Use exactly the persistable document/query paths. Dynamic quantization
        # may produce small differences from the previous mixed query/doc batch.
        documents = self.encode_documents(passages)
        question = self.encode_query(query)
        similarities = documents @ question
        return {text: float(score) for text, score in zip(passages, similarities, strict=True)}
