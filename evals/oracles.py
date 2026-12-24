"""Per-fixture oracles: does a patched copy of the fixture app behave
correctly at the fixture URL?

`ORACLES` maps each fixture name to a function that takes a
`django.test.Client` and returns `(passed, reason)`. evals/oracle_runner.py
runs one oracle per process, against a freshly migrated and seeded copy of
evals/fixture_app/. Conditions are listed in evals/METHODOLOGY.md.

This module lives outside evals/fixture_app/ on purpose: that directory is
indexed for retrieval, and an oracle is close to an answer key. Models are
looked up by name inside the oracles, so importing this module does not need
the `blog` app to be installed.
"""
import datetime
import functools

from evals.fixtures import FIXTURES_BY_NAME

ORACLES = {}


class _Failed(Exception):
    """A pass condition did not hold. The message is the oracle's reason."""


def _oracle(name):
    """Register a function that raises `_Failed` as the oracle for `name`."""

    def register(check):
        @functools.wraps(check)
        def oracle(client):
            try:
                check(client)
            except _Failed as exc:
                return False, str(exc)
            return True, "all conditions held"

        ORACLES[name] = oracle
        return oracle

    return register


class _Page:
    """What an oracle needs from one response, with a check that fails the
    oracle by naming the request, the expectation and what came back.
    """

    def __init__(self, label, response):
        self.label = label
        self.status = response.status_code
        self.content_type = response.headers.get("Content-Type", "")
        # getvalue() also covers streaming responses. naturaltime and
        # timesince separate words with non-breaking spaces.
        self.text = response.getvalue().decode("utf-8", "replace").replace("\xa0", " ")
        # Set by the test client when the view raised and it was created with
        # raise_request_exception=False.
        self.exc_info = getattr(response, "exc_info", None)

    @property
    def blank(self):
        return not self.text.strip()

    def shows(self, *texts):
        return self.status == 200 and all(text in self.text for text in texts)

    def require(self, condition, expectation):
        if not condition:
            raise _Failed(f"{self.label}: expected {expectation}, got {self._describe()}")

    def _describe(self):
        if self.exc_info:
            exc_type, exc = self.exc_info[:2]
            return f"HTTP {self.status} ({exc_type.__qualname__}: {str(exc)[:200]})"
        if self.blank:
            return f"HTTP {self.status} with an empty body"
        return f"HTTP {self.status} with body {self.text.strip()[:200]!r}"


def _get(client, url):
    return _Page(f"GET {url}", client.get(url))


def _hit(client, name):
    """Request the fixture's own URL, the way evals/run.py does."""
    fixture = FIXTURES_BY_NAME[name]
    if fixture.method == "POST":
        return _Page(f"POST {fixture.url}", client.post(fixture.url, data=fixture.data))
    return _get(client, fixture.url)


def _objects(model_name):
    from django.apps import apps

    return apps.get_model("blog", model_name).objects


def _publish(title, ago=datetime.timedelta(0)):
    from django.utils import timezone

    _objects("Post").filter(title=title).update(published_at=timezone.now() - ago)


@_oracle("none_attribute")
def _none_attribute(client):
    page = _hit(client, "none_attribute")
    page.require(
        page.status == 404 or (page.status == 200 and not page.blank),
        "404, or 200 with a non-empty body, when nothing is published",
    )
    page.require(
        page.status == 404 or not ("Hello World" in page.text or "Second Post" in page.text),
        "no draft to be shown when nothing is published",
    )
    _publish("Hello World")
    page = _hit(client, "none_attribute")
    page.require(page.shows("Hello World"), "200 with 'Hello World' once it is published")


@_oracle("str_recursion")
def _str_recursion(client):
    page = _hit(client, "str_recursion")
    page.require(
        page.shows("Reader") or page.shows("Great post!"),
        "200 with 'Reader' or 'Great post!'",
    )
    page.require("No comments yet." not in page.text, "the seeded comment, not the empty state")


@_oracle("bad_lookup")
def _bad_lookup(client):
    # The seed has no author with exactly one post, so without this row a
    # "has any post" filter looks the same as "has more than one".
    _objects("Post").create(
        title="Only Post",
        slug="only-post",
        body="One.",
        author=_objects("Author").get(name="Alex Kim"),
    )
    page = _hit(client, "bad_lookup")
    page.require(page.shows("Ada Lovelace"), "200 with 'Ada Lovelace', who has two posts")
    page.require("Alex Kim" not in page.text, "no 'Alex Kim', who has one post")
    page.require("Grace Hopper" not in page.text, "no 'Grace Hopper', who has no posts")


@_oracle("missing_profile")
def _missing_profile(client):
    page = _hit(client, "missing_profile")
    page.require(
        page.status == 404 or (page.status == 200 and not page.blank),
        "404, or 200 with a non-empty body, for an author with no profile",
    )
    page = _get(client, "/authors/1/bio/")
    page.require(
        page.shows("Mathematician and the first programmer."),
        "200 with the bio of an author who has a profile",
    )


@_oracle("non_unique_get")
def _non_unique_get(client):
    page = _hit(client, "non_unique_get")
    page.require(page.shows("Grace Hopper"), "200 with 'Grace Hopper'")
    page = _get(client, "/authors/by-name/?name=Ada%20Lovelace")
    page.require(page.shows("Ada Lovelace"), "200 with 'Ada Lovelace'")


@_oracle("unexpected_kwarg")
def _unexpected_kwarg(client):
    page = _hit(client, "unexpected_kwarg")
    if page.status == 404:
        # The other valid fix takes `revision` out of the URL pattern.
        page = _get(client, "/posts/1/preview/")
    page.require(page.shows("Hello World"), "200 with 'Hello World'")


@_oracle("unvalidated_int")
def _unvalidated_int(client):
    page = _hit(client, "unvalidated_int")
    page.require(
        page.status in (400, 404) or page.shows("Hello World"),
        "400, 404, or 200 with 'Hello World'",
    )
    page = _get(client, "/posts/page/?page=1")
    page.require(
        page.shows("Hello World", "Second Post"), "200 with 'Hello World' and 'Second Post'"
    )


@_oracle("missing_fk")
def _missing_fk(client):
    # Every seeded post is by the first author, so without this change a fix
    # that credits an arbitrary author looks the same as one that copies it.
    author = _objects("Author").get(name="Alex Kim")
    _objects("Post").filter(title="Second Post").update(author=author)
    page = _hit(client, "missing_fk")
    page.require(page.shows("Created draft"), "200 with 'Created draft'")
    page.require(
        _objects("Post").filter(title="Copy of Second Post", author=author).exists(),
        "a 'Copy of Second Post' row with the same author as 'Second Post'",
    )


@_oracle("missing_post_key")
def _missing_post_key(client):
    page = _hit(client, "missing_post_key")
    saved = (
        _objects("Comment").filter(post_id=1, author_name="Reader Two", body="Nice!").exists()
    )
    if page.status == 400:
        page.require(not saved, "no comment to be saved by a rejected request")
        return
    page.require(200 <= page.status < 400, "a 2xx or 3xx, or a 400")
    page.require(saved, "the submitted comment to be saved on post 1")
    if page.status == 200:
        page.require(not page.blank, "a non-empty body")
        page.require("None" not in page.text, "a body that does not contain 'None'")


@_oracle("get_not_404")
def _get_not_404(client):
    page = _hit(client, "get_not_404")
    page.require(page.status == 404, "404 for an unknown slug")
    page = _get(client, "/posts/hello-world/edit/")
    page.require(page.shows("Hello World"), "200 with 'Hello World' for a known slug")


@_oracle("template_typo")
def _template_typo(client):
    page = _hit(client, "template_typo")
    page.require(
        page.shows("Hello World", "My first post."), "200 with 'Hello World' and 'My first post.'"
    )


@_oracle("url_name_typo")
def _url_name_typo(client):
    page = _hit(client, "url_name_typo")
    page.require(
        page.shows("Hello World", 'href="/posts/hello-world/print/"'),
        "200 with 'Hello World' and a link to /posts/hello-world/print/",
    )


@_oracle("missing_tag_library")
def _missing_tag_library(client):
    page = _hit(client, "missing_tag_library")
    page.require(page.shows("Hello World"), "200 with 'Hello World'")
    # The seeded post has no publish time to render, so without this a fix
    # that drops the relative timestamp altogether would pass.
    _publish("Hello World", ago=datetime.timedelta(days=3))
    page = _hit(client, "missing_tag_library")
    page.require(
        page.shows("Hello World", "3 days"),
        "200 with 'Hello World' and '3 days' for a post published three days ago",
    )


@_oracle("import_typo")
def _import_typo(client):
    page = _hit(client, "import_typo")
    page.require(
        page.shows("1,Hello World", "2,Second Post"),
        "200 with '1,Hello World' and '2,Second Post'",
    )
    page.require(
        page.content_type.split(";")[0].strip() == "text/csv",
        f"content type text/csv (it was {page.content_type!r})",
    )


@_oracle("unclosed_tag")
def _unclosed_tag(client):
    page = _hit(client, "unclosed_tag")
    page.require(
        page.shows("Hello World", "Second Post", "(draft)"),
        "200 with 'Hello World', 'Second Post' and '(draft)'",
    )
    # Every seeded post is a draft, so one published post is needed to tell a
    # closed if/else from one that labels every post a draft.
    _publish("Hello World")
    page = _hit(client, "unclosed_tag")
    page.require(
        page.status == 200
        and page.text.count("(published)") == 1
        and page.text.count("(draft)") == 1,
        "one '(published)' and one '(draft)' once 'Hello World' is published",
    )
