"""The RAG index of a fixture's source, built with the package's build_index()
and kept for later runs.
"""
import hashlib
import json
import math
from collections import namedtuple
from pathlib import Path
from unittest.mock import patch

import openai
from django.test import override_settings

from evals.real_world.audit import source_files
from explain_errors.client import BACKEND_LOCAL, get_embed_backend
from explain_errors.rag.indexer import CHUNK_EXTENSIONS, build_index, chunk_file, get_embed_model
from explain_errors.sanitize import sanitize_traceback

# In the git-ignored directory of checkouts.
INDEXES_DIRNAME = ".indexes"

# USD per million tokens, from https://developers.openai.com/api/docs/pricing. A
# model that is not here is taken to cost as much as the dearest one.
EMBED_USD_PER_1M_TOKENS = {
    "text-embedding-3-small": 0.02,
    "text-embedding-3-large": 0.13,
    "text-embedding-ada-002": 0.10,
}

# Characters in a token. Source code has more, so this errs on the dear side.
CHARS_PER_TOKEN = 3

# The most tokens OpenAI embeds as one text, for every model above, from
# https://developers.openai.com/api/reference/resources/embeddings/methods/create.
# build_index() makes one text of a top-level class or function, however long.
MAX_CHUNK_TOKENS = 8192

# A chunk with more than this share of the limit is counted as near it.
NEAR_LIMIT = 0.8

# USD for one index. With the default model this is 15 MB of source, more than
# twice Django's own. A fixture above it has probably listed too much.
MAX_INDEX_COST = 0.10

# near_limit is how many chunks are near MAX_CHUNK_TOKENS.
IndexInfo = namedtuple(
    "IndexInfo", ["path", "files", "chunks", "near_limit", "cost", "reused"]
)


class IndexBuildError(Exception):
    """The index was not built."""


def index_settings(fixture, checkout, index_path):
    """The settings with which the package indexes and retrieves this source."""
    return {
        "EXPLAIN_ERRORS_RAG_INCLUDE": [str(checkout / path) for path in fixture.source_paths],
        "EXPLAIN_ERRORS_RAG_INDEX_PATH": str(index_path),
    }


def get_index(fixture, checkout, allow_cost=False):
    """The IndexInfo of the fixture's index, built on first use and reused until
    what goes into it changes. Prints its size and estimated cost before any
    text is embedded. Raises IndexBuildError if a chunk is too long to embed, or
    if the cost is above MAX_INDEX_COST and `allow_cost` is false.
    """
    files = [
        str(checkout / path) for path in source_files(fixture, checkout)
        if path.endswith(CHUNK_EXTENSIONS)
    ]
    chunks = _chunks(files)
    if not chunks:
        raise IndexBuildError(f"{fixture.name}: nothing to index under source_paths")
    path = checkout.parent / INDEXES_DIRNAME / f"{checkout.name}-{_key(fixture, chunks)}.db"
    cost = _estimated_cost(chunks)
    near_limit = len(_chunks_above(NEAR_LIMIT * MAX_CHUNK_TOKENS, chunks))
    info = IndexInfo(path, len(files), len(chunks), near_limit, cost, reused=path.exists())
    size = f"{info.files} files, {info.chunks} chunks"
    if info.reused:
        print(f"{fixture.name}: reusing the index of {size}")
        return info

    print(f"{fixture.name}: indexing {size}, estimated cost ${cost:.4f}")
    _refuse_long_chunks(fixture, checkout, chunks)
    if cost > MAX_INDEX_COST and not allow_cost:
        raise IndexBuildError(
            f"{fixture.name}: the index is estimated to cost more than ${MAX_INDEX_COST:.2f}"
        )
    path.parent.mkdir(exist_ok=True)
    # The package can only leave out whole directories, by name.
    with patch("explain_errors.rag.indexer.discover_files", return_value=files), \
            override_settings(**index_settings(fixture, checkout, path)):
        try:
            build_index()
        except openai.OpenAIError as exc:
            raise IndexBuildError(f"{fixture.name}: embedding failed: {exc}") from exc
    return info


def _chunks(files):
    """What build_index() embeds for `files`, as (path, start, end, text)."""
    return [
        (path, start, end, sanitize_traceback(text))
        for path in files
        for start, end, text in chunk_file(path)
        if text.strip()
    ]


def _refuse_long_chunks(fixture, checkout, chunks):
    places = [
        f"\n  {Path(path).relative_to(checkout).as_posix()}:{start}: "
        f"about {math.ceil(tokens)} tokens"
        for path, start, tokens in _chunks_above(MAX_CHUNK_TOKENS, chunks)
    ]
    if places:
        raise IndexBuildError(
            f"{fixture.name}: too long to embed, above {MAX_CHUNK_TOKENS} tokens. "
            f"Add an index_exclude entry for each of these files:{''.join(places)}"
        )


def _estimated_tokens(text):
    return len(text) / CHARS_PER_TOKEN


def _chunks_above(limit, chunks):
    """The (path, start, tokens) of each chunk estimated to have more tokens than
    `limit`. None with local embeddings, which cut a long text short.
    """
    if get_embed_backend() == BACKEND_LOCAL:
        return []
    return [
        (path, start, _estimated_tokens(text)) for path, start, _, text in chunks
        if _estimated_tokens(text) > limit
    ]


def _estimated_cost(chunks):
    if get_embed_backend() == BACKEND_LOCAL:
        return 0.0
    dearest = max(EMBED_USD_PER_1M_TOKENS.values())
    price = EMBED_USD_PER_1M_TOKENS.get(get_embed_model(), dearest)
    return sum(_estimated_tokens(text) for *_, text in chunks) / 1e6 * price


def _key(fixture, chunks):
    """Changes with anything that the index depends on. The chunks are part of it
    so that a change to how the package chunks or sanitizes rebuilds the index.
    """
    parts = [
        fixture.repo_url, fixture.pre_fix_sha,
        fixture.source_paths, fixture.index_exclude, fixture.index_exclude_dirs,
        get_embed_backend(), get_embed_model(), chunks,
    ]
    return hashlib.sha256(json.dumps(parts).encode("utf-8")).hexdigest()[:16]
