"""The RAG index of a fixture's source, built with the package's build_index()
and kept for later runs.
"""
import hashlib
import json
import time
from collections import namedtuple
from unittest.mock import patch

import openai
from django.test import override_settings

from evals.real_world.audit import source_files
from explain_errors.client import BACKEND_LOCAL, get_embed_backend
from explain_errors.rag.indexer import (
    CHUNK_EXTENSIONS,
    _sanitize_chunk,
    build_index,
    chunk_file,
    get_embed_model,
)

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

# USD for one index. With the default model this is 15 MB of source, more than
# twice Django's own. A fixture above it has probably listed too much.
MAX_INDEX_COST = 0.10

# The embedding provider limits tokens per minute, and two runs indexing at once
# can pass the limit. Each attempt embeds the fixture from the start again.
INDEX_MAX_ATTEMPTS = 5
INDEX_RETRY_WAIT_SECONDS = 60

IndexInfo = namedtuple("IndexInfo", ["path", "files", "chunks", "cost", "reused"])


class IndexBuildError(Exception):
    """The index was not built."""


def index_settings(fixture, checkout, index_path):
    """The settings with which the package indexes and retrieves this source."""
    return {
        "EXPLAIN_ERRORS_RAG_INCLUDE": [str(checkout / path) for path in fixture.source_paths],
        "EXPLAIN_ERRORS_RAG_INDEX_PATH": str(index_path),
    }


def get_index(fixture, checkout, allow_cost=False, sleep=time.sleep):
    """The IndexInfo of the fixture's index, built on first use and reused until
    what goes into it changes. Prints its size and estimated cost before any
    text is embedded. Raises IndexBuildError if the cost is above
    MAX_INDEX_COST and `allow_cost` is false, or if embedding fails. `sleep`
    waits out a rate limit (see _build_within_rate_limit).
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
    info = IndexInfo(path, len(files), len(chunks), cost, reused=path.exists())
    size = f"{info.files} files, {info.chunks} chunks"
    if info.reused:
        print(f"{fixture.name}: reusing the index of {size}")
        return info

    print(f"{fixture.name}: indexing {size}, estimated cost ${cost:.4f}")
    if cost > MAX_INDEX_COST and not allow_cost:
        raise IndexBuildError(
            f"{fixture.name}: the index is estimated to cost more than ${MAX_INDEX_COST:.2f}"
        )
    path.parent.mkdir(exist_ok=True)
    # The package can only leave out whole directories, by name.
    with patch("explain_errors.rag.indexer.discover_files", return_value=files), \
            override_settings(**index_settings(fixture, checkout, path)):
        _build_within_rate_limit(fixture.name, sleep)
    return info


def _build_within_rate_limit(name, sleep):
    """build_index(), started again after a wait while the provider's rate limit
    refuses it. An account out of quota gets the same error, which no wait ends.
    """
    for attempt in range(1, INDEX_MAX_ATTEMPTS + 1):
        try:
            build_index()
            return
        except openai.OpenAIError as exc:
            worth_waiting = (
                isinstance(exc, openai.RateLimitError) and exc.code != "insufficient_quota"
            )
            if not worth_waiting or attempt == INDEX_MAX_ATTEMPTS:
                raise IndexBuildError(f"{name}: embedding failed: {exc}") from exc
        print(
            f"{name}: rate limited on attempt {attempt} of {INDEX_MAX_ATTEMPTS}, "
            f"waiting {INDEX_RETRY_WAIT_SECONDS} seconds"
        )
        sleep(INDEX_RETRY_WAIT_SECONDS)


def _chunks(files):
    """What build_index() embeds and stores for `files`, as (path, start, end,
    text): each chunk redacted, and split if it is too long to embed.
    """
    return [
        (path, *piece)
        for path in files
        for start, end, text in chunk_file(path)
        if text.strip()
        for piece in _sanitize_chunk(start, end, text)
    ]


def _estimated_tokens(text):
    return len(text) / CHARS_PER_TOKEN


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
