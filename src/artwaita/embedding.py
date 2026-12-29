"""Search by description: the model (the text part of EmbeddingGemma 2), and what is given to it.

The model turns a text into a vector of numbers so that texts of a similar meaning have similar vectors, in any of
more than a hundred languages: "a calm sea at sunset" and «спокойное море на закате» find the same works, whatever
language the museum's description is in. Everything runs on this device, with the ONNX Runtime on the processor.

No GTK here. numpy, onnxruntime and tokenizers are imported only when the model is loaded, so the app starts
(and the rest of it works) without them; `missing_dependencies()` says what a build lacks.

What is fixed on purpose
* The files come from one revision of the community export of Google's model (Apache-2.0), at a fixed address, and
  every file is checked against its SHA-256 (modelstore.py). `tools/pin_model.py` recomputes the numbers.
* The weights are int8: the graph is a dynamic quantisation of the original, and the card of the export reports a
  cosine similarity of 0.9999 with the full-precision model. float16 must never be used: the activations of the
  model do not fit in it and the result is NaN (`EmbeddingError` is raised for any non-finite number).
* A vector has 256 numbers, not 768: the model is trained so that the first 256 of them are a good vector by
  themselves (Matryoshka representation learning), after which the vector is normalised again.
"""

from __future__ import annotations

import dataclasses
import importlib.util
import os
import re

from .data import Artwork

REVISION = "daa72c51243991dfcaf9f9137d2c573d8f7790c0"
_BASE = f"https://huggingface.co/onnx-community/embeddinggemma-2-ONNX/resolve/{REVISION}/"
_SHA256 = re.compile(r"[0-9a-f]{64}")


@dataclasses.dataclass(frozen=True)
class ModelFile:
    name: str  # where it is stored: next to the others, under the name that the graph refers to
    url: str
    sha256: str
    size: int


@dataclasses.dataclass(frozen=True)
class ModelSpec:
    id: str
    files: tuple[ModelFile, ...]
    graph: str  # the file with the ONNX graph; its weights are in the file `graph + "_data"`
    tokenizer: str
    dim: int  # numbers in a stored vector
    query_prefix: str  # the model is trained to be asked this way
    max_query_tokens: int
    max_document_tokens: int
    prompts: int = 1  # bump when the texts below (query_prefix, document_text) change
    name: str = ""  # what the person is told it is called; the id when empty

    def tag(self) -> str:
        """What the stored vectors were made with. Vectors of another tag are never mixed with these."""
        return f"{self.id}@{REVISION[:12]}/{self.dim}d/prompts{self.prompts}"

    @property
    def total_bytes(self) -> int:
        return sum(f.size for f in self.files)

    def pinned(self) -> bool:
        """Does every file have its size and SHA-256? Nothing is downloaded otherwise."""
        return all(f.size > 0 and _SHA256.fullmatch(f.sha256) for f in self.files)


MODEL = ModelSpec(
    id="embeddinggemma-2-text-int8",
    name="EmbeddingGemma 2",
    files=(
        ModelFile(
            "model_quantized.onnx",
            _BASE + "onnx/model_quantized.onnx",
            "d06edd601f851c633a2519304cbeb8dc6170d7ceb61b436625c17fb9b6e74953",
            495_165,
        ),
        ModelFile(
            "model_quantized.onnx_data",
            _BASE + "onnx/model_quantized.onnx_data",
            "278a7ff1248c3618e4bd11a607fc54f7bdc7778854230f3956d3f86bd9db4f3b",
            313_724_928,
        ),
        ModelFile(
            "tokenizer.json",
            _BASE + "tokenizer.json",
            "4d777ef5bdc1aa36227abdfb77c3e49e7b9c892d16e1b6bda41c393504828be4",
            32_170_510,
        ),
    ),
    graph="model_quantized.onnx",
    tokenizer="tokenizer.json",
    dim=256,
    query_prefix="task: search result | query: ",
    max_query_tokens=64,
    max_document_tokens=256,
)


class EmbeddingError(RuntimeError):
    """The model could not be loaded or gave a result that cannot be used."""


def missing_dependencies() -> list[str]:
    """The Python packages that search by description needs and this build does not have."""
    return [name for name in ("numpy", "onnxruntime", "tokenizers") if importlib.util.find_spec(name) is None]


# ---- the texts ---------------------------------------------------------------------------------

_SPACES = re.compile(r"\s+")
MAX_DOCUMENT_CHARS = 1500  # a description is a few sentences; this only keeps a freak entry from costing a second


def document_text(art: Artwork) -> str:
    """What the model reads about a work, in the form that it was trained on: a title, then the rest.

    The museum's description of the picture (`alt`) comes first because it is the part that says what can be seen.
    The words are the museum's own, in English (the glossaries translate for display only): the model does the
    rest, so a query in Russian still finds them."""
    body = ". ".join(p for p in (art.alt, art.artist, art.medium, art.style, art.origin, art.year) if p and p.strip())
    body = _SPACES.sub(" ", body).strip()[:MAX_DOCUMENT_CHARS]
    title = _SPACES.sub(" ", art.title).strip() or "none"
    return f"title: {title} | text: {body}"


def query_text(query: str, spec: ModelSpec = MODEL) -> str:
    return spec.query_prefix + _SPACES.sub(" ", query).strip()


# ---- the model ----------------------------------------------------------------------------------

_DTYPES = {
    "tensor(float)": "float32",
    "tensor(float16)": "float16",
    "tensor(double)": "float64",
    "tensor(int64)": "int64",
    "tensor(int32)": "int32",
}


def cut(ids: list[int], special: list[int], max_tokens: int) -> list[int]:
    """The first `max_tokens` tokens, but with the special tokens at the end (the end of the text) kept, as the
    tokenizer's own truncation does: the model was trained to see them."""
    if len(ids) <= max_tokens:
        return ids
    tail = 0
    while tail < len(special) and special[len(special) - 1 - tail]:
        tail += 1
    return ids[: max(1, max_tokens - tail)] + (ids[len(ids) - tail :] if tail else [])


class OnnxEmbedder:
    """Loads the model from `directory` and turns texts into normalised vectors. Not thread-safe: one worker uses it.

    The graph of the community export also takes the features of pictures, video and sound (to put among the
    tokens of the text). A text has none, so every input that is not `input_ids` or `attention_mask` is given an
    empty array (no rows), whatever the graph calls it and whatever the other dimensions are."""

    def __init__(self, directory: str, spec: ModelSpec = MODEL, threads: int = 2):
        try:
            import numpy as np
            import onnxruntime as ort
            from tokenizers import Tokenizer
        except ImportError as exc:
            raise EmbeddingError(f"search by description needs {exc.name}, which this build does not have") from exc
        self._np = np
        self._spec = spec
        options = ort.SessionOptions()
        options.intra_op_num_threads = max(1, threads)  # a background job: it must not take every core
        options.inter_op_num_threads = 1
        options.log_severity_level = 3  # errors only
        try:
            self._session = ort.InferenceSession(
                os.path.join(directory, spec.graph), options, providers=["CPUExecutionProvider"]
            )
            self._tokenizer = Tokenizer.from_file(os.path.join(directory, spec.tokenizer))
        except Exception as exc:  # a missing, cut or damaged file: the Runtime's own errors are of many kinds
            raise EmbeddingError(f"the model cannot be loaded: {exc}") from exc
        inputs = {i.name: i for i in self._session.get_inputs()}
        for needed in ("input_ids", "attention_mask"):
            if needed not in inputs:
                raise EmbeddingError(f"the model has no input {needed!r}: it is not the one that was expected")
        self._empty = {
            name: np.zeros([d if isinstance(d, int) else 0 for d in info.shape], dtype=_DTYPES.get(info.type, "float32"))
            for name, info in inputs.items()
            if name not in ("input_ids", "attention_mask")
        }
        outputs = [o.name for o in self._session.get_outputs()]
        self._output = "last_hidden_state" if "last_hidden_state" in outputs else outputs[0]
        # The tokenizers library changed its interface between 0.x and 1.0 (padding, truncation, where encoding lives),
        # so only what both have is used: the tokenizer is switched to "no padding, no truncation" and the
        # arrays are made here, in `_tokens`.
        for reset in ("no_padding", "no_truncation"):
            getattr(self._tokenizer, reset, lambda: None)()
        for name in ("padding", "truncation"):
            try:
                setattr(self._tokenizer, name, None)
            except (AttributeError, TypeError):
                pass
        self._encoder = self._tokenizer.compile() if hasattr(self._tokenizer, "compile") else self._tokenizer
        pad_id = self._encoder.token_to_id("<pad>")
        self._pad_id = 0 if pad_id is None else pad_id
        self._special = self._special_ids()

    def _special_ids(self) -> set[int]:
        for table in (
            lambda: self._tokenizer.get_added_tokens_decoder(),  # 0.x
            lambda: self._encoder.added_tokens,  # 1.0
        ):
            try:
                found = table()
            except AttributeError:
                continue
            if isinstance(found, dict):
                return {int(i) for i, token in found.items() if getattr(token, "special", False)}
        return set()

    def embed_queries(self, queries: list[str]):
        """Vectors (an array of shape (n, dim), each of length 1) for what the user typed."""
        return self._embed([query_text(q, self._spec) for q in queries], self._spec.max_query_tokens)

    def embed_documents(self, texts: list[str]):
        """Vectors for texts made by `document_text`."""
        return self._embed(texts, self._spec.max_document_tokens)

    def _tokens(self, texts: list[str], max_tokens: int):
        """Arrays of token ids and of attention (1 for a real token, 0 for padding), one row per text."""
        np = self._np
        rows = []
        for e in self._encoder.encode_batch(texts):
            ids = list(e.ids)
            mask = getattr(e, "special_tokens_mask", None)  # 1.0 of the library no longer says which are special
            if mask is None:
                mask = [1 if i in self._special else 0 for i in ids]
            rows.append(cut(ids, list(mask), max_tokens))
        width = max(len(r) for r in rows)
        ids = np.full((len(rows), width), self._pad_id, dtype=np.int64)
        mask = np.zeros((len(rows), width), dtype=np.int64)
        for i, row in enumerate(rows):
            ids[i, : len(row)] = row
            mask[i, : len(row)] = 1
        return ids, mask

    def _embed(self, texts: list[str], max_tokens: int):
        np = self._np
        if not texts:
            return np.zeros((0, self._spec.dim), dtype=np.float32)
        ids, mask = self._tokens(texts, max_tokens)
        try:
            hidden = self._session.run([self._output], {"input_ids": ids, "attention_mask": mask, **self._empty})[0]
        except Exception as exc:
            raise EmbeddingError(f"the model failed: {exc}") from exc
        hidden = np.asarray(hidden, dtype=np.float32)
        if hidden.ndim != 3 or hidden.shape[0] != len(texts) or hidden.shape[1] != ids.shape[1]:
            raise EmbeddingError(f"the model gave an array of shape {hidden.shape}, not (texts, tokens, numbers)")
        weights = mask[:, :, None].astype(np.float32)
        pooled = (hidden * weights).sum(axis=1) / np.maximum(weights.sum(axis=1), 1.0)  # the mean of the real tokens
        vectors = pooled[:, : self._spec.dim]
        norms = np.linalg.norm(vectors, axis=1, keepdims=True)
        if not np.isfinite(vectors).all() or not (norms > 0).all():
            raise EmbeddingError("the model gave numbers that cannot be used (not finite, or all zero)")
        return (vectors / norms).astype(np.float32)
