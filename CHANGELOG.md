# Changelog

## 0.13.1 (2026-12-24)

### Fixed

- `build_error_index` no longer fails on projects with a very large top-level class or function. Large classes and functions are now split into pieces of at most 8,000 characters, and so are very long lines in any indexed file. Each embedding request is also limited by total size, not only by number of chunks. An existing index is unchanged until `build_error_index` is run again.

## 0.13.0 (2026-12-21)

### Added

- Opt-in "Open in editor" links in the debug page banner. Set `EXPLAIN_ERRORS_EDITOR_URL` (for example `vscode://file/{path}:{line}`) to link application traceback frames and RAG-cited source files. Off by default; DEBUG only.

### Fixed

- `build_error_index` now fails with a `CommandError` ("Index not built.") when the embeddings provider returns a different number of vectors than texts. Previously, when it returned fewer, the chunks without a vector were dropped silently while the reported chunk count stayed at the full total.

### Documentation

- README documents Google Gemini via the OpenAI-compatible endpoint, including RAG embeddings and thinking-model settings.

## 0.12.0 (2026-11-10)

### Changed

- The default `OPENAI_MODEL` is now `gpt-6-luna` (was `gpt-4o-mini`, which OpenAI retires on 2027-01-14). Users who set `OPENAI_MODEL` are unaffected. `gpt-6-luna` rejects `max_tokens`, so the first explanation in each process makes one rejected call before falling back to `max_completion_tokens`.

## 0.11.1 (2026-10-20)

### Fixed

- OpenAI reasoning models (for example `gpt-6-luna`) reject `max_tokens`, so no explanation was generated. The middleware still sends `max_tokens` by default; if the API rejects that parameter, it retries once with `max_completion_tokens` and uses it for later calls.
- An empty or `None` model response (for example, reasoning consuming the whole token budget) is now reported with the usual "Failed to get an explanation" message instead of printing `None` or showing a blank banner on the debug page. After the `max_completion_tokens` fallback, the truncation warning notes that reasoning tokens count against `OPENAI_MAX_TOKENS`.

## 0.11.0

### Added

- `EXPLAIN_ERRORS_RAG_EMBED_BASE_URL` and `EXPLAIN_ERRORS_RAG_EMBED_API_KEY`, which let the embeddings provider differ from the chat provider.
- Local embeddings backend: `EXPLAIN_ERRORS_RAG_EMBED_BACKEND = "local"`, installed with the `local-embeddings` extra, defaulting to the `all-MiniLM-L6-v2` model.
- Index metadata (backend, model, dimension) with a mismatch warning and fallback to the traceback-only prompt.
- A clear `EmbeddingsNotSupportedError` when Anthropic is used for embeddings.
- README Privacy section.
- Manual workflow for testing against real embeddings.

### Changed

- An embeddings key is now required when the embeddings URL differs from the chat URL.
- README reorganized: features list, section order, and Anthropic RAG options.

### Fixed

- The redactor now catches suffixed secret names (`SECRET_KEY`, `AWS_SECRET_ACCESS_KEY`), quoted dict keys, whole quoted values, URL credentials, and common API key shapes, with an allowlist for non-secret Django settings such as `AUTH_USER_MODEL`.
- Production Safety no longer claims that local variables are sent.
- The test suite works with openai 3.x (httpx2).
