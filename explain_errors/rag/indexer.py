"""File discovery, chunking, and embedding for the RAG source index."""
import ast
import contextlib
import os

from django.conf import settings

from ..client import (
    BACKEND_LOCAL,
    DEFAULT_LOCAL_EMBED_MODEL,
    DEFAULT_OPENAI_EMBED_MODEL,
    create_embeddings,
    get_embed_backend,
    get_embeddings_client,
    validate_local_model_name,
)
from ..sanitize import sanitize_traceback
from .store import VectorStore

CHUNK_EXTENSIONS = (".py", ".html", ".txt")

DEFAULT_EXCLUDE = [
    "migrations",
    "venv",
    ".venv",
    "env",
    "node_modules",
    "static",
    "media",
    ".git",
]

WINDOW_LINES = 80
WINDOW_OVERLAP = 20

# The OpenAI embeddings API rejects an input above 8,192 tokens, and one
# rejected input fails the whole build. ASCII text never has more tokens than
# characters. A larger chunk would not help anyway: the prompt never uses more
# than EXPLAIN_ERRORS_RAG_MAX_PROMPT_CHARS (default 6000) of retrieved code.
MAX_CHUNK_CHARS = 8000

# The API also rejects a request above 300,000 tokens in total, so a request
# is limited by its characters as well as by its number of texts.
EMBED_BATCH_SIZE = 100
EMBED_BATCH_CHARS = 250_000


class EmbeddingCountMismatchError(Exception):
    """The embeddings provider returned a different number of vectors than
    the texts it was sent, so chunks cannot be paired with their vectors."""


def get_include_dirs():
    include = getattr(settings, "EXPLAIN_ERRORS_RAG_INCLUDE", None)
    if include:
        return [str(d) for d in include]
    base_dir = getattr(settings, "BASE_DIR", None)
    if not base_dir:
        raise ValueError(
            "EXPLAIN_ERRORS_RAG_INCLUDE is not set and settings.BASE_DIR is undefined."
        )
    return [str(base_dir)]


def get_exclude_dirs():
    exclude = getattr(settings, "EXPLAIN_ERRORS_RAG_EXCLUDE", None)
    if exclude is None:
        return list(DEFAULT_EXCLUDE)
    return [str(d) for d in exclude]


def get_index_path():
    path = getattr(settings, "EXPLAIN_ERRORS_RAG_INDEX_PATH", None)
    if path:
        return str(path)
    base_dir = getattr(settings, "BASE_DIR", None)
    if not base_dir:
        raise ValueError(
            "EXPLAIN_ERRORS_RAG_INDEX_PATH is not set and settings.BASE_DIR is undefined."
        )
    return os.path.join(str(base_dir), ".explain_errors_index.db")


def get_embed_model():
    """Embedding model: EXPLAIN_ERRORS_RAG_EMBED_MODEL, else the default for
    the selected backend. A leftover OpenAI model name is rejected on the
    local backend."""
    model = getattr(settings, "EXPLAIN_ERRORS_RAG_EMBED_MODEL", None)
    if get_embed_backend() == BACKEND_LOCAL:
        if not model:
            return DEFAULT_LOCAL_EMBED_MODEL
        validate_local_model_name(model)
        return model
    return model or DEFAULT_OPENAI_EMBED_MODEL


def discover_files(include_dirs, exclude_dirs):
    """Walk include_dirs, pruning excluded directory names, keep chunkable files."""
    exclude_set = set(exclude_dirs)
    files = []
    for include_dir in include_dirs:
        for root, dirs, filenames in os.walk(include_dir):
            dirs[:] = sorted(d for d in dirs if d not in exclude_set)
            for filename in sorted(filenames):
                if filename.endswith(CHUNK_EXTENSIONS):
                    files.append(os.path.join(root, filename))
    return files


def chunk_by_lines(text, window=WINDOW_LINES, overlap=WINDOW_OVERLAP):
    lines = text.splitlines()
    if not lines:
        return []

    step = max(window - overlap, 1)
    chunks = []
    start = 0
    while start < len(lines):
        end = min(start + window, len(lines))
        chunk_text = "\n".join(lines[start:end])
        chunks.append((start + 1, end, chunk_text))
        if end == len(lines):
            break
        start += step
    return chunks


def chunk_python_text(text):
    """Chunk by top-level function/class via ast; fall back to line windows."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return chunk_by_lines(text)

    lines = text.splitlines()
    chunks = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            start = node.lineno
            end = getattr(node, "end_lineno", start)
            chunk_text = "\n".join(lines[start - 1:end])
            chunks.append((start, end, chunk_text))

    if not chunks:
        return chunk_by_lines(text)
    return chunks


def chunk_file(path):
    """Return list of (start_line, end_line, chunk_text) for a single file."""
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            text = f.read()
    except OSError:
        return []

    if path.endswith(".py"):
        return chunk_python_text(text)
    return chunk_by_lines(text)


def _split_to_cap(start_line, text):
    """Yield (start_line, end_line, piece) with every piece within
    MAX_CHUNK_CHARS, cutting at the last line break in reach. A line longer
    than the cap is cut mid-line."""
    pos = 0
    while len(text) - pos > MAX_CHUNK_CHARS:
        limit = pos + MAX_CHUNK_CHARS
        newline = text.rfind("\n", pos, limit + 1)
        # A line break at the cut belongs to neither piece.
        cut, skip = (limit, 0) if newline == -1 else (newline, 1)
        end_line = start_line + text.count("\n", pos, cut)
        yield start_line, end_line, text[pos:cut]
        pos, start_line = cut + skip, end_line + skip
    yield start_line, start_line + text.count("\n", pos), text[pos:]


def _sanitize_chunk(start_line, end_line, text):
    """Return the chunk redacted, as a list of (start_line, end_line, text)
    with every text within MAX_CHUNK_CHARS.

    The whole chunk is redacted before it is split. Splitting first could
    separate a secret from its name, or cut it in half, and leave it
    unredacted.
    """
    sanitized = sanitize_traceback(text)
    if len(sanitized) <= MAX_CHUNK_CHARS:
        return [(start_line, end_line, sanitized)]

    sanitized = sanitize_traceback(text, preserve_lines=True)
    return [
        (first, last, piece)
        for window_start, _, window in chunk_by_lines(sanitized)
        for first, last, piece in _split_to_cap(start_line + window_start - 1, window)
        if piece.strip()
    ]


def _embed_batches(texts):
    """Yield consecutive lists of texts, each within EMBED_BATCH_SIZE texts
    and EMBED_BATCH_CHARS characters."""
    batch, chars = [], 0
    for text in texts:
        if batch and (
            len(batch) == EMBED_BATCH_SIZE or chars + len(text) > EMBED_BATCH_CHARS
        ):
            yield batch
            batch, chars = [], 0
        batch.append(text)
        chars += len(text)
    if batch:
        yield batch


def _embed_texts(client, model, texts):
    embeddings = []
    for batch in _embed_batches(texts):
        response = create_embeddings(client, model, batch)
        embeddings.extend(item.embedding for item in response.data)
    return embeddings


def build_index():
    """Rebuild the RAG index. Idempotent: writes to a temp file then renames
    it into place atomically, so a failed or concurrent build never leaves a
    partial index.
    """
    include_dirs = get_include_dirs()
    exclude_dirs = get_exclude_dirs()
    index_path = get_index_path()
    embed_backend = get_embed_backend()
    embed_model = get_embed_model()

    files = discover_files(include_dirs, exclude_dirs)

    chunks = []  # (file_path, start_line, end_line, sanitized_text)
    for path in files:
        for start_line, end_line, text in chunk_file(path):
            if not text.strip():
                continue
            chunks.extend(
                (path, *piece) for piece in _sanitize_chunk(start_line, end_line, text)
            )

    sanitized_texts = [text for _, _, _, text in chunks]

    embeddings = []
    if sanitized_texts:
        client = get_embeddings_client()
        embeddings = _embed_texts(client, embed_model, sanitized_texts)
        if len(embeddings) != len(sanitized_texts):
            raise EmbeddingCountMismatchError(
                f"The embeddings provider returned {len(embeddings)} vectors "
                f"for {len(sanitized_texts)} texts."
            )

    tmp_path = f"{index_path}.tmp-{os.getpid()}"
    if os.path.exists(tmp_path):
        os.remove(tmp_path)

    if embeddings:
        dimensions = len(embeddings[0])
    else:
        dimensions = 384 if embed_backend == BACKEND_LOCAL else 1536
    try:
        with VectorStore(tmp_path) as store:
            store.create(dimensions)
            store.write_meta(embed_backend, embed_model, dimensions)
            store.add(
                (*chunk, embedding) for chunk, embedding in zip(chunks, embeddings)
            )

        os.replace(tmp_path, index_path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.remove(tmp_path)
        raise

    return {
        "files_scanned": len(files),
        "chunks_embedded": len(chunks),
        "index_path": index_path,
    }
