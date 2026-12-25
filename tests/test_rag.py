import json
import logging
import os
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import MagicMock, patch

from django.test import (
    AsyncRequestFactory,
    RequestFactory,
    SimpleTestCase,
    override_settings,
)

from explain_errors.middleware import ExplainErrorsMiddleware
from explain_errors.rag.indexer import (
    EMBED_BATCH_CHARS,
    MAX_CHUNK_CHARS,
    _embed_texts,
    _sanitize_chunk,
    build_index,
    chunk_by_lines,
    chunk_file,
    chunk_python_text,
    EmbeddingCountMismatchError,
    discover_files,
    get_exclude_dirs,
)
from explain_errors.rag.retriever import (
    CANDIDATE_POOL_SIZE,
    chunk_header,
    extract_project_frames,
    format_chunks_for_prompt,
    retrieve_chunks,
)
from explain_errors.rag.store import VectorStore
from explain_errors.sanitize import sanitize_traceback as real_sanitize_traceback

try:
    import sqlite_vec  # noqa: F401
    HAS_SQLITE_VEC = True
except ImportError:
    HAS_SQLITE_VEC = False

requires_sqlite_vec = unittest.skipUnless(
    HAS_SQLITE_VEC, "sqlite-vec not installed (rag extra)"
)

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))


def _mock_openai():
    """Patch the chat-completion OpenAI client used by the middleware.

    Patches openai.OpenAI at its source (rather than
    explain_errors.middleware.OpenAI) because the client is now built by
    explain_errors.client.get_openai_client(), which imports OpenAI
    locally inside its function body.
    """
    patcher = patch("openai.OpenAI")
    mock_cls = patcher.start()
    client = MagicMock()
    client.chat.completions.create.return_value = MagicMock(
        choices=[MagicMock(message=MagicMock(content="Mocked explanation."))]
    )
    mock_cls.return_value = client
    return patcher, client


def _mock_embed_client(vector):
    """Return a MagicMock standing in for `get_embeddings_client()`
    whose embeddings.create() always returns `vector` for every input text.
    """
    client = MagicMock()

    def _create(model, input):
        return MagicMock(data=[MagicMock(embedding=vector) for _ in input])

    client.embeddings.create.side_effect = _create
    return client


SAMPLE_MODULE = textwrap.dedent(
    '''\
    """Module docstring."""
    import os


    def foo():
        return 1


    class Bar:
        def method(self):
            return 2
    '''
)


class IndexerChunkingTest(SimpleTestCase):

    def test_chunk_python_text_splits_on_function_and_class_boundaries(self):
        chunks = chunk_python_text(SAMPLE_MODULE)

        self.assertEqual(len(chunks), 2)

        start, end, text = chunks[0]
        self.assertEqual((start, end), (5, 6))
        self.assertIn("def foo():", text)

        start, end, text = chunks[1]
        self.assertEqual((start, end), (9, 11))
        self.assertIn("class Bar:", text)
        self.assertIn("def method(self):", text)

    def test_chunk_python_text_falls_back_on_syntax_error(self):
        broken = "def foo(:\n    pass\n" * 3
        chunks = chunk_python_text(broken)
        self.assertTrue(chunks)

    def test_chunk_by_lines_windows_with_overlap(self):
        text = "\n".join(f"line{i}" for i in range(1, 101))
        chunks = chunk_by_lines(text, window=80, overlap=20)

        self.assertEqual(len(chunks), 2)
        self.assertEqual(chunks[0][:2], (1, 80))
        self.assertEqual(chunks[1][:2], (61, 100))


def _oversized_class(lines, width):
    """Source with a class of `lines` lines, each unique and about `width`
    characters, starting on line 4."""
    body = [f"    field_{i:05d} = {'x' * width!r}" for i in range(1, lines)]
    return "\n".join(["import os", "", "", "class Big:", *body, "", "", "x = 1"])


def _capped_chunks(text):
    """What build_index makes of one Python file: chunked, redacted, capped."""
    return [
        piece for chunk in chunk_python_text(text) for piece in _sanitize_chunk(*chunk)
    ]


class IndexerChunkCapTest(SimpleTestCase):

    def assertLinesCovered(self, pieces, start, end):
        covered = {n for first, last, _ in pieces for n in range(first, last + 1)}
        self.assertEqual(covered, set(range(start, end + 1)))

    def test_oversized_class_is_split_into_line_windows(self):
        source = _oversized_class(lines=300, width=40)
        self.assertGreater(len(chunk_python_text(source)[0][2]), MAX_CHUNK_CHARS)

        pieces = _capped_chunks(source)

        self.assertEqual(
            [piece[:2] for piece in pieces],
            [(4, 83), (64, 143), (124, 203), (184, 263), (244, 303)],
        )
        source_lines = source.splitlines()
        for start, end, text in pieces:
            self.assertLessEqual(len(text), MAX_CHUNK_CHARS)
            self.assertEqual(text, "\n".join(source_lines[start - 1:end]))

    def test_window_over_the_cap_is_split_at_line_breaks(self):
        source = _oversized_class(lines=300, width=200)

        pieces = _capped_chunks(source)

        source_lines = source.splitlines()
        for start, end, text in pieces:
            self.assertLessEqual(len(text), MAX_CHUNK_CHARS)
            self.assertEqual(text, "\n".join(source_lines[start - 1:end]))
        self.assertLinesCovered(pieces, 4, 303)

    def test_class_at_the_cap_is_unchanged_and_one_over_is_split(self):
        head = "class Big:\n    a = 1\n    b = '"
        at_cap = head + "x" * (MAX_CHUNK_CHARS - len(head) - 1) + "'"
        self.assertEqual(len(at_cap), MAX_CHUNK_CHARS)

        self.assertEqual(_capped_chunks(at_cap), [(1, 3, at_cap)])
        self.assertGreater(len(_capped_chunks(at_cap[:-1] + "x'")), 1)

    def test_very_long_line_is_cut_mid_line_without_losing_text(self):
        long_line = "# " + "word " * 5000 + "end"
        for name in ("page.html", "notes.txt", "data.py"):
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                path = os.path.join(tmp, name)
                with open(path, "w") as f:
                    f.write(f"first\n{long_line}\nlast\n")

                pieces = [
                    piece for chunk in chunk_file(path) for piece in _sanitize_chunk(*chunk)
                ]

                self.assertTrue(all(len(p[2]) <= MAX_CHUNK_CHARS for p in pieces))
                self.assertEqual(
                    [piece[:2] for piece in pieces],
                    [(1, 1), (2, 2), (2, 2), (2, 2), (2, 3)],
                )
                self.assertEqual(
                    "".join(piece[2] for piece in pieces), f"first{long_line}\nlast"
                )

    def test_cap_applies_to_the_redacted_text(self):
        source = "class Big:\n" + "    auth=1\n" * 700
        self.assertLess(len(source), MAX_CHUNK_CHARS)

        pieces = _capped_chunks(source)

        self.assertGreater(len(pieces), 1)
        self.assertTrue(all(len(p[2]) <= MAX_CHUNK_CHARS for p in pieces))
        self.assertLinesCovered(pieces, 1, 701)

    def test_secret_across_a_window_boundary_is_redacted_and_lines_stay_correct(self):
        lines = _oversized_class(lines=300, width=40).splitlines()
        # The second window starts on line 64, right after the key.
        lines[62:64] = ['    conf = {"password":', '        "hunter2-secret"}']

        pieces = _capped_chunks("\n".join(lines))

        self.assertNotIn("hunter2-secret", "".join(piece[2] for piece in pieces))
        self.assertLinesCovered(pieces, 4, 303)
        for start, _, text in pieces:
            for number, line in enumerate(text.split("\n"), start):
                if "field_" in line:
                    self.assertEqual(line, lines[number - 1])


class EmbedTextsBatchingTest(SimpleTestCase):

    def _embed(self, texts):
        """Embed each text as [its leading number]; return the vectors and
        the list of texts in each request."""
        client = MagicMock()
        client.embeddings.create.side_effect = lambda model, input: MagicMock(
            data=[MagicMock(embedding=[int(text.split()[0])]) for text in input]
        )
        vectors = _embed_texts(client, "test-model", texts)
        calls = client.embeddings.create.call_args_list
        return vectors, [call.kwargs["input"] for call in calls]

    def test_large_texts_are_sent_in_several_requests_in_order(self):
        texts = [f"{i} ".ljust(MAX_CHUNK_CHARS, "x") for i in range(100)]

        vectors, requests = self._embed(texts)

        self.assertEqual([len(request) for request in requests], [31, 31, 31, 7])
        for request in requests:
            self.assertLessEqual(sum(map(len, request)), EMBED_BATCH_CHARS)
        self.assertEqual([text for request in requests for text in request], texts)
        self.assertEqual(vectors, [[i] for i in range(100)])

    def test_request_is_filled_up_to_exactly_the_budget(self):
        half = EMBED_BATCH_CHARS // 2
        texts = [f"{i} ".ljust(half, "x") for i in range(3)]

        vectors, requests = self._embed(texts)

        self.assertEqual([len(request) for request in requests], [2, 1])
        self.assertEqual(vectors, [[0], [1], [2]])

    def test_small_texts_still_go_100_per_request(self):
        vectors, requests = self._embed([str(i) for i in range(250)])

        self.assertEqual([len(request) for request in requests], [100, 100, 50])
        self.assertEqual(vectors, [[i] for i in range(250)])

    def test_no_texts_send_no_request(self):
        self.assertEqual(self._embed([]), ([], []))


class IndexerDiscoveryTest(SimpleTestCase):

    def test_discover_files_respects_exclude_list(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "migrations"))
            os.makedirs(os.path.join(tmp, "templates"))

            included_py = os.path.join(tmp, "app.py")
            included_html = os.path.join(tmp, "templates", "index.html")
            excluded_py = os.path.join(tmp, "migrations", "0001_initial.py")
            skipped_ext = os.path.join(tmp, "notes.md")

            for path in (included_py, included_html, excluded_py, skipped_ext):
                with open(path, "w") as f:
                    f.write("content\n")

            files = discover_files([tmp], get_exclude_dirs())

        self.assertIn(included_py, files)
        self.assertIn(included_html, files)
        self.assertNotIn(excluded_py, files)
        self.assertNotIn(skipped_ext, files)


@requires_sqlite_vec
class IndexerBuildTest(SimpleTestCase):

    def test_build_index_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "app.py"), "w") as f:
                f.write(SAMPLE_MODULE)

            index_path = os.path.join(tmp, "index.db")

            with override_settings(
                EXPLAIN_ERRORS_RAG_INCLUDE=[tmp],
                EXPLAIN_ERRORS_RAG_INDEX_PATH=index_path,
            ):
                with patch(
                    "explain_errors.rag.indexer.get_embeddings_client",
                    return_value=_mock_embed_client([0.1, 0.2, 0.3]),
                ):
                    first = build_index()
                    second = build_index()

            self.assertEqual(first["chunks_embedded"], 2)
            self.assertEqual(second["chunks_embedded"], 2)
            self.assertEqual(first["index_path"], index_path)

            with VectorStore(index_path) as store:
                self.assertEqual(store.count(), 2)

            leftovers = [
                name for name in os.listdir(tmp) if name.startswith("index.db.tmp-")
            ]
            self.assertEqual(leftovers, [])

    def test_failed_rebuild_keeps_previous_index_and_removes_temp_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "app.py"), "w") as f:
                f.write(SAMPLE_MODULE)

            index_path = os.path.join(tmp, "index.db")

            with override_settings(
                EXPLAIN_ERRORS_RAG_INCLUDE=[tmp],
                EXPLAIN_ERRORS_RAG_INDEX_PATH=index_path,
            ):
                with patch(
                    "explain_errors.rag.indexer.get_embeddings_client",
                    return_value=_mock_embed_client([0.1, 0.2, 0.3]),
                ):
                    build_index()

                    with open(index_path, "rb") as f:
                        original_bytes = f.read()
                    with VectorStore(index_path) as store:
                        original_count = store.count()
                    self.assertGreater(original_count, 0)

                    with patch.object(
                        VectorStore, "add", side_effect=RuntimeError("add failed")
                    ):
                        with self.assertRaisesRegex(RuntimeError, "add failed"):
                            build_index()

            with open(index_path, "rb") as f:
                self.assertEqual(f.read(), original_bytes)
            with VectorStore(index_path) as store:
                self.assertEqual(store.count(), original_count)

            leftovers = [
                name for name in os.listdir(tmp) if name.startswith("index.db.tmp-")
            ]
            self.assertEqual(leftovers, [])

    def test_embedding_count_mismatch_raises_and_leaves_no_files(self):
        def _short_create(model, input):
            return MagicMock(
                data=[MagicMock(embedding=[0.1, 0.2, 0.3]) for _ in input][:-1]
            )

        client = MagicMock()
        client.embeddings.create.side_effect = _short_create

        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "app.py"), "w") as f:
                f.write(SAMPLE_MODULE)
            index_path = os.path.join(tmp, "index.db")

            with override_settings(
                EXPLAIN_ERRORS_RAG_INCLUDE=[tmp],
                EXPLAIN_ERRORS_RAG_INDEX_PATH=index_path,
            ):
                with patch(
                    "explain_errors.rag.indexer.get_embeddings_client",
                    return_value=client,
                ):
                    with self.assertRaisesRegex(
                        EmbeddingCountMismatchError, r"1 vectors for 2 texts"
                    ):
                        build_index()

            self.assertFalse(os.path.exists(index_path))
            self.assertEqual(
                sorted(os.listdir(tmp)), ["app.py"], "no index or temp file left"
            )

    def test_build_index_sends_and_stores_no_text_over_the_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "app.py"), "w") as f:
                f.write(_oversized_class(lines=300, width=200))
            index_path = os.path.join(tmp, "index.db")
            embed_client = _mock_embed_client([0.1, 0.2, 0.3])

            with override_settings(
                EXPLAIN_ERRORS_RAG_INCLUDE=[tmp],
                EXPLAIN_ERRORS_RAG_INDEX_PATH=index_path,
            ), patch(
                "explain_errors.rag.indexer.get_embeddings_client",
                return_value=embed_client,
            ):
                result = build_index()

            with VectorStore(index_path) as store:
                rows = store.query([0.1, 0.2, 0.3], 1000)

        sent = [
            text
            for call in embed_client.embeddings.create.call_args_list
            for text in call.kwargs["input"]
        ]
        self.assertGreater(len(sent), 1)
        self.assertLessEqual(max(map(len, sent)), MAX_CHUNK_CHARS)
        self.assertEqual(result["chunks_embedded"], len(sent))
        self.assertCountEqual([row["chunk_text"] for row in rows], sent)

    def test_build_index_redacts_secrets_in_stored_chunk_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "src")
            os.makedirs(src)
            with open(os.path.join(src, "config.py"), "w") as f:
                f.write(
                    "def load():\n"
                    "    api_key = 'sk-index-secret-value'\n"
                    "    return api_key\n"
                )

            index_path = os.path.join(tmp, "index.db")
            embed_client = _mock_embed_client([0.1, 0.2, 0.3])

            with override_settings(
                EXPLAIN_ERRORS_RAG_INCLUDE=[src],
                EXPLAIN_ERRORS_RAG_INDEX_PATH=index_path,
            ):
                with patch(
                    "explain_errors.rag.indexer.get_embeddings_client",
                    return_value=embed_client,
                ):
                    build_index()

            with VectorStore(index_path) as store:
                rows = store.query([0.1, 0.2, 0.3], 10)

        self.assertEqual(len(rows), 1)
        self.assertNotIn("sk-index-secret-value", rows[0]["chunk_text"])
        self.assertIn("[REDACTED]", rows[0]["chunk_text"])


def _raise_json_error():
    return json.loads("{not valid json")


class RetrieverFrameExtractionTest(SimpleTestCase):

    @override_settings(EXPLAIN_ERRORS_RAG_INCLUDE=[TESTS_DIR])
    def test_extract_project_frames_skips_stdlib(self):
        try:
            _raise_json_error()
        except Exception as exc:
            frames = extract_project_frames(exc)

        filenames = [frame.filename for frame in frames]
        self.assertTrue(any(name.endswith("test_rag.py") for name in filenames))
        self.assertFalse(any("json" in os.path.basename(name) for name in filenames))

    def test_extract_project_frames_excludes_site_packages_frame(self):
        with tempfile.TemporaryDirectory() as tmp:
            site_dir = os.path.join(tmp, "venv-lib", "site-packages")
            os.makedirs(site_dir)
            lib_path = os.path.join(site_dir, "thirdparty.py")
            app_path = os.path.join(tmp, "app.py")
            with open(lib_path, "w") as f:
                f.write("def boom():\n    raise ValueError('lib failure')\n")
            with open(app_path, "w") as f:
                f.write("def call(fn):\n    return fn()\n")

            namespaces = {}
            for path in (lib_path, app_path):
                ns = {}
                with open(path) as f:
                    exec(compile(f.read(), path, "exec"), ns)
                namespaces[path] = ns

            # site-packages sits inside the include dir, so only the
            # site-packages rule can exclude it.
            with override_settings(EXPLAIN_ERRORS_RAG_INCLUDE=[tmp]):
                try:
                    namespaces[app_path]["call"](namespaces[lib_path]["boom"])
                except ValueError as exc:
                    frames = extract_project_frames(exc)

        filenames = [frame.filename for frame in frames]
        self.assertEqual(filenames, [app_path])

    def test_extract_project_frames_empty_without_traceback(self):
        self.assertEqual(extract_project_frames(ValueError("no traceback")), [])


class FormatChunksForPromptTest(SimpleTestCase):
    def test_output_contains_chunk_header_for_each_chunk(self):
        chunks = [
            {"file_path": "app/a.py", "start_line": 1, "end_line": 10, "chunk_text": "alpha"},
            {"file_path": "app/b.py", "start_line": 5, "end_line": 20, "chunk_text": "beta"},
        ]
        text = format_chunks_for_prompt(chunks, 10**6)
        for chunk in chunks:
            self.assertIn(chunk_header(chunk), text)
        self.assertIn("--- app/a.py:1-10 ---\nalpha", text)


class RetrieverTopKTest(SimpleTestCase):

    @requires_sqlite_vec
    def test_top_k_retrieval_dedupes_by_file_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            index_path = os.path.join(tmp, "index.db")
            with VectorStore(index_path) as store:
                store.create(3)
                store.add(
                    [
                        ("a.py", 1, 5, "chunk a1", [1.0, 0.0, 0.0]),
                        ("a.py", 10, 15, "chunk a2", [0.9, 0.1, 0.0]),
                        ("b.py", 1, 5, "chunk b1", [0.0, 1.0, 0.0]),
                    ]
                )

            with override_settings(
                EXPLAIN_ERRORS_RAG_ENABLED=True,
                EXPLAIN_ERRORS_RAG_INDEX_PATH=index_path,
            ):
                with patch(
                    "explain_errors.rag.retriever.get_embeddings_client",
                    return_value=_mock_embed_client([1.0, 0.0, 0.0]),
                ):
                    chunks = retrieve_chunks(ValueError("boom"), top_k=3)

        self.assertEqual([c["file_path"] for c in chunks], ["a.py", "b.py"])
        self.assertEqual(chunks[0]["chunk_text"], "chunk a1")

    def test_retrieve_chunks_returns_empty_when_disabled(self):
        self.assertEqual(retrieve_chunks(ValueError("boom")), [])


class RetrieverCandidatesRecordTest(SimpleTestCase):
    """The per-retrieval DEBUG record of every pool candidate (metadata only)."""

    ROWS = [
        ("a.py", 1, 5, "SECRET-TEXT-a1", [1.0, 0.0, 0.0]),
        ("a.py", 10, 15, "SECRET-TEXT-a2", [0.9, 0.1, 0.0]),
        ("b.py", 1, 5, "SECRET-TEXT-b1", [0.5, 0.5, 0.0]),
        ("c.py", 1, 5, "SECRET-TEXT-c1", [0.0, 1.0, 0.0]),
        ("d.py", 1, 5, "SECRET-TEXT-d1", [-1.0, 0.0, 0.0]),
    ]

    def _retrieve(self, top_k, store_spy=None):
        """Run retrieve_chunks against a temp index, capturing DEBUG logs."""
        with tempfile.TemporaryDirectory() as tmp:
            index_path = os.path.join(tmp, "index.db")
            with VectorStore(index_path) as store:
                store.create(3)
                store.add(self.ROWS)
            with override_settings(
                EXPLAIN_ERRORS_RAG_ENABLED=True,
                EXPLAIN_ERRORS_RAG_INDEX_PATH=index_path,
            ), patch(
                "explain_errors.rag.retriever.get_embeddings_client",
                return_value=_mock_embed_client([1.0, 0.0, 0.0]),
            ), self.assertLogs("explain_errors", "DEBUG") as logs:
                if store_spy is None:
                    chunks = retrieve_chunks(ValueError("boom"), top_k=top_k)
                else:
                    with patch.object(VectorStore, "query", autospec=True,
                                      side_effect=store_spy):
                        chunks = retrieve_chunks(ValueError("boom"), top_k=top_k)
        return chunks, logs

    @requires_sqlite_vec
    def test_one_debug_record_with_candidates(self):
        chunks, logs = self._retrieve(3)
        records = [
            r for r in logs.records if hasattr(r, "explain_errors_retrieval")
        ]
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertEqual(record.name, "explain_errors.rag.retriever")
        self.assertEqual(record.levelno, logging.DEBUG)
        payload = record.explain_errors_retrieval
        self.assertEqual(payload["top_k"], 3)
        self.assertEqual(len(payload["candidates"]), len(self.ROWS))
        self.assertEqual(
            record.getMessage(),
            "explain_errors: retrieval candidates top_k=3 candidates=5",
        )
        for candidate in payload["candidates"]:
            self.assertEqual(
                set(candidate),
                {"file_path", "start_line", "end_line", "rank",
                 "survived_cut", "returned"},
            )
        self.assertEqual([c["rank"] for c in payload["candidates"]], [1, 2, 3, 4, 5])
        self.assertEqual(
            [c["file_path"] for c in payload["candidates"]],
            ["a.py", "a.py", "b.py", "c.py", "d.py"],
        )

    @requires_sqlite_vec
    def test_survived_cut_and_returned_flags(self):
        _chunks, logs = self._retrieve(3)
        candidates = logs.records[-1].explain_errors_retrieval["candidates"]
        self.assertEqual(
            [c["survived_cut"] for c in candidates],
            [True, True, True, False, False],
        )
        # rank 2 is a same-file duplicate inside top_k; ranks 4-5 are past it.
        self.assertEqual(
            [c["returned"] for c in candidates],
            [True, False, True, False, False],
        )

    @requires_sqlite_vec
    def test_record_carries_no_chunk_text(self):
        _chunks, logs = self._retrieve(3)
        for record in logs.records:
            self.assertNotIn("SECRET-TEXT", record.getMessage())
        payload = logs.records[-1].explain_errors_retrieval
        self.assertNotIn("SECRET-TEXT", repr(payload))
        self.assertNotIn("distance", repr(payload))

    @requires_sqlite_vec
    def test_returned_chunks_are_dedup_of_first_top_k(self):
        chunks, _logs = self._retrieve(3)
        self.assertEqual([c["file_path"] for c in chunks], ["a.py", "b.py"])
        self.assertEqual(chunks[0]["chunk_text"], "SECRET-TEXT-a1")
        chunks, _logs = self._retrieve(1)
        self.assertEqual([c["file_path"] for c in chunks], ["a.py"])

    @requires_sqlite_vec
    def test_store_queried_with_pool_size(self):
        calls = []
        real_query = VectorStore.query

        def spy(store, embedding, top_k):
            calls.append(top_k)
            return real_query(store, embedding, top_k)

        self._retrieve(3, store_spy=spy)
        self.assertEqual(calls, [max(3, CANDIDATE_POOL_SIZE)])
        calls.clear()
        self._retrieve(CANDIDATE_POOL_SIZE + 5, store_spy=spy)
        self.assertEqual(calls, [CANDIDATE_POOL_SIZE + 5])

    @requires_sqlite_vec
    def test_default_level_emits_no_record_and_no_warning(self):
        logger = logging.getLogger("explain_errors")
        previous = logger.level
        logger.setLevel(logging.INFO)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                index_path = os.path.join(tmp, "index.db")
                with VectorStore(index_path) as store:
                    store.create(3)
                    store.add(self.ROWS)
                with override_settings(
                    EXPLAIN_ERRORS_RAG_ENABLED=True,
                    EXPLAIN_ERRORS_RAG_INDEX_PATH=index_path,
                ), patch(
                    "explain_errors.rag.retriever.get_embeddings_client",
                    return_value=_mock_embed_client([1.0, 0.0, 0.0]),
                ), self.assertLogs("explain_errors", "INFO") as logs:
                    logging.getLogger("explain_errors").info("sentinel")
                    chunks = retrieve_chunks(ValueError("boom"), top_k=3)
        finally:
            logger.setLevel(previous)
        self.assertEqual(len(chunks), 2)
        self.assertEqual([r.getMessage() for r in logs.records], ["sentinel"])

    def test_no_record_when_disabled(self):
        with self.assertLogs("explain_errors", "DEBUG") as logs:
            logging.getLogger("explain_errors").debug("sentinel")
            retrieve_chunks(ValueError("boom"))
        self.assertEqual([r.getMessage() for r in logs.records], ["sentinel"])

    def test_no_candidates_record_when_index_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            with override_settings(
                EXPLAIN_ERRORS_RAG_ENABLED=True,
                EXPLAIN_ERRORS_RAG_INDEX_PATH=os.path.join(tmp, "missing.db"),
            ), self.assertLogs("explain_errors", "DEBUG") as logs:
                self.assertEqual(retrieve_chunks(ValueError("boom")), [])
        self.assertFalse(
            [r for r in logs.records if hasattr(r, "explain_errors_retrieval")]
        )
        self.assertEqual([r.levelno for r in logs.records], [logging.WARNING])


class RetrieverTopKSettingTest(SimpleTestCase):
    """EXPLAIN_ERRORS_RAG_TOP_K is resolved to a non-negative int once, before
    the query, so odd values behave predictably."""

    # Six distinct files, so per-file dedup never hides the TOP_K cut.
    ROWS = [
        (f"f{i}.py", 1, 5, f"chunk {i}", [1.0, float(i), 0.0])
        for i in range(6)
    ]

    def _retrieve(self, top_k_setting, capture_debug=False):
        with tempfile.TemporaryDirectory() as tmp:
            index_path = os.path.join(tmp, "index.db")
            with VectorStore(index_path) as store:
                store.create(3)
                store.add(self.ROWS)
            with override_settings(
                EXPLAIN_ERRORS_RAG_ENABLED=True,
                EXPLAIN_ERRORS_RAG_INDEX_PATH=index_path,
                EXPLAIN_ERRORS_RAG_TOP_K=top_k_setting,
            ), patch(
                "explain_errors.rag.retriever.get_embeddings_client",
                return_value=_mock_embed_client([1.0, 0.0, 0.0]),
            ):
                if not capture_debug:
                    return retrieve_chunks(ValueError("boom")), None
                with self.assertLogs("explain_errors", "DEBUG") as logs:
                    chunks = retrieve_chunks(ValueError("boom"))
                return chunks, logs

    @requires_sqlite_vec
    def test_string_top_k_is_coerced(self):
        chunks, _ = self._retrieve("4")
        self.assertEqual(len(chunks), 4)

    @requires_sqlite_vec
    def test_float_top_k_is_truncated(self):
        chunks, _ = self._retrieve(2.5)
        self.assertEqual(len(chunks), 2)

    @requires_sqlite_vec
    def test_zero_top_k_returns_no_chunks(self):
        chunks, _ = self._retrieve(0)
        self.assertEqual(chunks, [])

    @requires_sqlite_vec
    def test_negative_top_k_raises_value_error(self):
        with self.assertRaises(ValueError) as ctx:
            self._retrieve(-1)
        self.assertIn("EXPLAIN_ERRORS_RAG_TOP_K", str(ctx.exception))

    @requires_sqlite_vec
    def test_candidates_record_reports_resolved_integer(self):
        _, logs = self._retrieve("3", capture_debug=True)
        records = [
            r for r in logs.records if hasattr(r, "explain_errors_retrieval")
        ]
        self.assertEqual(len(records), 1)
        top_k = records[0].explain_errors_retrieval["top_k"]
        self.assertEqual(top_k, 3)
        self.assertIs(type(top_k), int)


@override_settings(DEBUG=True, OPENAI_API_KEY="test-key")
class MiddlewareNegativeTopKTest(SimpleTestCase):
    """A negative TOP_K fails retrieval, and the middleware falls back to the
    traceback-only prompt."""

    def setUp(self):
        self.patcher, self.client = _mock_openai()
        self.addCleanup(self.patcher.stop)

    @requires_sqlite_vec
    def test_negative_top_k_falls_back_to_traceback_only_prompt(self):
        captured = {}

        def spy_sanitize(tb):
            result = real_sanitize_traceback(tb)
            captured["tb"] = result
            return result

        with tempfile.TemporaryDirectory() as tmp:
            index_path = os.path.join(tmp, "index.db")
            with VectorStore(index_path) as store:
                store.create(3)
                store.add([("app.py", 1, 3, "UNIQUE_CHUNK_MARKER_123", [1.0, 0.0, 0.0])])

            with override_settings(
                EXPLAIN_ERRORS_RAG_ENABLED=True,
                EXPLAIN_ERRORS_RAG_INDEX_PATH=index_path,
                EXPLAIN_ERRORS_RAG_TOP_K=-1,
            ), patch(
                "explain_errors.rag.retriever.get_embeddings_client",
                return_value=_mock_embed_client([1.0, 0.0, 0.0]),
            ), patch(
                "explain_errors.middleware.sanitize_traceback",
                side_effect=spy_sanitize,
            ), self.assertLogs("explain_errors", "WARNING"):
                middleware = ExplainErrorsMiddleware(lambda r: None)
                request = RequestFactory().get("/")
                try:
                    raise ValueError("boom")
                except ValueError as exc:
                    middleware.process_exception(request, exc)

        prompt = self.client.chat.completions.create.call_args.kwargs["messages"][1]["content"]
        expected = f"Explain the following Django error in simple terms:\n\n{captured['tb']}"
        self.assertEqual(prompt, expected)
        self.assertNotIn("UNIQUE_CHUNK_MARKER_123", prompt)


class RetrieverQuerySanitizationTest(SimpleTestCase):

    @requires_sqlite_vec
    def test_query_text_is_sanitized_before_embedding(self):
        with tempfile.TemporaryDirectory() as tmp:
            module_path = os.path.join(tmp, "leaky.py")
            with open(module_path, "w") as f:
                f.write(
                    "def fail():\n"
                    "    password = 'hunter2-source-secret'; raise ValueError(\n"
                    "        'token=msg-secret-value')\n"
                )

            index_path = os.path.join(tmp, "index.db")
            with VectorStore(index_path) as store:
                store.create(3)
                store.add([("leaky.py", 1, 3, "chunk", [1.0, 0.0, 0.0])])

            namespace = {}
            exec(compile(open(module_path).read(), module_path, "exec"), namespace)
            try:
                namespace["fail"]()
            except ValueError as exc:
                captured = exc

            embed_client = _mock_embed_client([1.0, 0.0, 0.0])
            with override_settings(
                EXPLAIN_ERRORS_RAG_ENABLED=True,
                EXPLAIN_ERRORS_RAG_INDEX_PATH=index_path,
                EXPLAIN_ERRORS_RAG_INCLUDE=[tmp],
            ):
                with patch(
                    "explain_errors.rag.retriever.get_embeddings_client",
                    return_value=embed_client,
                ):
                    retrieve_chunks(captured)

        embed_client.embeddings.create.assert_called_once()
        (query_text,) = embed_client.embeddings.create.call_args.kwargs["input"]
        self.assertNotIn("msg-secret-value", query_text)
        self.assertNotIn("hunter2-source-secret", query_text)
        self.assertIn("[REDACTED]", query_text)


@override_settings(DEBUG=True, OPENAI_API_KEY="test-key")
class MiddlewareRagIntegrationTest(SimpleTestCase):

    def setUp(self):
        self.factory = RequestFactory()
        self.patcher, self.client = _mock_openai()
        self.addCleanup(self.patcher.stop)

    def _build_fixture_index(self, tmp, chunk_text="UNIQUE_CHUNK_MARKER_123"):
        index_path = os.path.join(tmp, "index.db")
        with VectorStore(index_path) as store:
            store.create(3)
            store.add([("app.py", 1, 3, chunk_text, [1.0, 0.0, 0.0])])
        return index_path

    @requires_sqlite_vec
    def test_rag_enabled_injects_retrieved_chunk_into_prompt(self):
        with tempfile.TemporaryDirectory() as tmp:
            index_path = self._build_fixture_index(tmp)

            with override_settings(
                EXPLAIN_ERRORS_RAG_ENABLED=True,
                EXPLAIN_ERRORS_RAG_INDEX_PATH=index_path,
            ):
                with patch(
                    "explain_errors.rag.retriever.get_embeddings_client",
                    return_value=_mock_embed_client([1.0, 0.0, 0.0]),
                ):
                    middleware = ExplainErrorsMiddleware(lambda r: None)
                    request = self.factory.get("/")
                    try:
                        raise ValueError("boom")
                    except ValueError as exc:
                        middleware.process_exception(request, exc)

        prompt = self.client.chat.completions.create.call_args.kwargs["messages"][1]["content"]
        self.assertIn("Relevant project source:", prompt)
        self.assertIn("UNIQUE_CHUNK_MARKER_123", prompt)
        self.assertIn("app.py:1-3", prompt)

    def test_rag_disabled_by_default_prompt_is_byte_identical(self):
        middleware = ExplainErrorsMiddleware(lambda r: None)
        request = self.factory.get("/")

        captured = {}

        def spy_sanitize(tb):
            result = real_sanitize_traceback(tb)
            captured["tb"] = result
            return result

        with patch("explain_errors.middleware.sanitize_traceback", side_effect=spy_sanitize):
            try:
                raise ValueError("boom")
            except ValueError as exc:
                middleware.process_exception(request, exc)

        prompt = self.client.chat.completions.create.call_args.kwargs["messages"][1]["content"]
        expected = f"Explain the following Django error in simple terms:\n\n{captured['tb']}"
        self.assertEqual(prompt, expected)
        self.assertNotIn("Relevant project source:", prompt)

    @override_settings(EXPLAIN_ERRORS_PRESERVE_DEBUG_PAGE=False)
    def test_fallback_when_index_file_missing(self):
        with override_settings(
            EXPLAIN_ERRORS_RAG_ENABLED=True,
            EXPLAIN_ERRORS_RAG_INDEX_PATH="/nonexistent/path/index.db",
        ):
            middleware = ExplainErrorsMiddleware(lambda r: None)
            request = self.factory.get("/")
            response = middleware.process_exception(request, ValueError("boom"))

        self.assertEqual(response.status_code, 500)
        self.assertEqual(json.loads(response.content)["message"], "Mocked explanation.")
        prompt = self.client.chat.completions.create.call_args.kwargs["messages"][1]["content"]
        self.assertNotIn("Relevant project source:", prompt)

    @override_settings(EXPLAIN_ERRORS_PRESERVE_DEBUG_PAGE=False)
    def test_fallback_when_sqlite_vec_import_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            index_path = os.path.join(tmp, "index.db")
            with open(index_path, "w") as f:
                f.write("not a real db, existence is all that matters here")

            with override_settings(
                EXPLAIN_ERRORS_RAG_ENABLED=True,
                EXPLAIN_ERRORS_RAG_INDEX_PATH=index_path,
            ):
                with patch(
                    "explain_errors.rag.retriever.get_embeddings_client",
                    return_value=_mock_embed_client([1.0, 0.0, 0.0]),
                ):
                    with patch.dict(sys.modules, {"sqlite_vec": None}):
                        middleware = ExplainErrorsMiddleware(lambda r: None)
                        request = self.factory.get("/")
                        response = middleware.process_exception(request, ValueError("boom"))

        self.assertEqual(response.status_code, 500)
        self.assertEqual(json.loads(response.content)["message"], "Mocked explanation.")
        prompt = self.client.chat.completions.create.call_args.kwargs["messages"][1]["content"]
        self.assertNotIn("Relevant project source:", prompt)

    @requires_sqlite_vec
    @override_settings(EXPLAIN_ERRORS_PRESERVE_DEBUG_PAGE=False)
    def test_fallback_when_retrieval_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            index_path = self._build_fixture_index(tmp)

            with override_settings(
                EXPLAIN_ERRORS_RAG_ENABLED=True,
                EXPLAIN_ERRORS_RAG_INDEX_PATH=index_path,
            ):
                broken_client = MagicMock()
                broken_client.embeddings.create.side_effect = RuntimeError("embedding service down")
                with patch(
                    "explain_errors.rag.retriever.get_embeddings_client",
                    return_value=broken_client,
                ):
                    middleware = ExplainErrorsMiddleware(lambda r: None)
                    request = self.factory.get("/")
                    response = middleware.process_exception(request, ValueError("boom"))

        self.assertEqual(response.status_code, 500)
        self.assertEqual(json.loads(response.content)["message"], "Mocked explanation.")
        prompt = self.client.chat.completions.create.call_args.kwargs["messages"][1]["content"]
        self.assertNotIn("Relevant project source:", prompt)


@override_settings(DEBUG=True, OPENAI_API_KEY="test-key")
@requires_sqlite_vec
class MiddlewareRagAsyncTest(SimpleTestCase):

    def setUp(self):
        self.factory = AsyncRequestFactory()
        self.patcher, self.client = _mock_openai()
        self.addCleanup(self.patcher.stop)

    async def test_rag_retrieval_under_async_get_response_chain(self):
        with tempfile.TemporaryDirectory() as tmp:
            index_path = os.path.join(tmp, "index.db")
            with VectorStore(index_path) as store:
                store.create(3)
                store.add([("app.py", 1, 3, "ASYNC_UNIQUE_MARKER", [1.0, 0.0, 0.0])])

            async def boom(r):
                raise ValueError("async boom")

            with override_settings(
                EXPLAIN_ERRORS_RAG_ENABLED=True,
                EXPLAIN_ERRORS_RAG_INDEX_PATH=index_path,
                EXPLAIN_ERRORS_PRESERVE_DEBUG_PAGE=False,
            ):
                with patch(
                    "explain_errors.rag.retriever.get_embeddings_client",
                    return_value=_mock_embed_client([1.0, 0.0, 0.0]),
                ):
                    mw = ExplainErrorsMiddleware(boom)
                    response = await mw(self.factory.get("/"))

        self.assertEqual(response.status_code, 500)
        prompt = self.client.chat.completions.create.call_args.kwargs["messages"][1]["content"]
        self.assertIn("ASYNC_UNIQUE_MARKER", prompt)
