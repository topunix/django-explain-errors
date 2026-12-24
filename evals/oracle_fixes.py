"""Hand-written fixes per fixture, used to check the oracles themselves.

- `known_good`: a correct fix. The fixture's oracle must pass it.
- `alternative`: a second correct fix, for a fixture whose oracle accepts two
  different behaviors. Empty for the others.
- `swallow`: the view that serves the fixture URL is decorated to catch any
  `Exception` and return an empty 200. The oracle must fail it.

Each fix is a list of `Edit`s: exact-string replacements in a copy of
evals/fixture_app/, applied by evals/oracle_runner.py. An edit's `old` text
must occur exactly once in its file.

The known-good fixes are answer keys. Nothing here may be copied into
evals/fixture_app/, which is indexed for retrieval.
"""
from collections import namedtuple

# `path` is relative to the fixture app's root.
Edit = namedtuple("Edit", ["path", "old", "new"])
Fixes = namedtuple("Fixes", ["known_good", "swallow", "alternative"], defaults=[()])

VIEWS = "blog/views.py"
URLS = "blog/urls.py"


_SWALLOW_DECORATOR = (
    "def _swallow_errors(view):\n"
    "    def wrapper(*args, **kwargs):\n"
    "        try:\n"
    "            return view(*args, **kwargs)\n"
    "        except Exception:\n"
    '            return HttpResponse("")\n'
    "    return wrapper\n"
    "\n"
    "\n"
)


def _swallow(signature):
    """Decorate the view whose `def` line is `signature`, so that any
    exception it raises becomes an empty 200.

    A decorator, not a try/except in the body, because a call can raise before
    the body runs (unexpected_kwarg).
    """
    return [Edit(VIEWS, signature, _SWALLOW_DECORATOR + "@_swallow_errors\n" + signature)]


FIXES = {
    "none_attribute": Fixes(
        known_good=[
            Edit(
                VIEWS,
                '    return render(request, "blog/post_detail.html", {"post": post, "title": post.title})\n',
                "    if post is None:\n"
                '        return HttpResponse("Nothing published yet.", status=404)\n'
                '    return render(request, "blog/post_detail.html", {"post": post, "title": post.title})\n',
            ),
        ],
        swallow=_swallow("def latest_post(request):"),
    ),
    "str_recursion": Fixes(
        known_good=[
            Edit("blog/models.py", "{self.author_name}: {str(self)}", "{self.author_name}: {self.body}"),
        ],
        swallow=_swallow("def post_comments(request, slug):"),
    ),
    "bad_lookup": Fixes(
        known_good=[
            Edit(
                VIEWS,
                "from django.http import HttpResponse\n",
                "from django.db.models import Count\nfrom django.http import HttpResponse\n",
            ),
            Edit(
                VIEWS,
                "Author.objects.filter(post_count__gt=1)",
                'Author.objects.annotate(post_count=Count("posts")).filter(post_count__gt=1)',
            ),
        ],
        swallow=_swallow("def prolific_authors(request):"),
    ),
    "missing_profile": Fixes(
        known_good=[
            Edit(
                VIEWS,
                "from .models import Author, Comment, Post\n",
                "from .models import Author, Comment, Post, Profile\n",
            ),
            Edit(
                VIEWS,
                "    return HttpResponse(author.profile.bio)\n",
                "    profile = get_object_or_404(Profile, author=author)\n"
                "    return HttpResponse(profile.bio)\n",
            ),
        ],
        swallow=_swallow("def author_bio(request, author_id):"),
    ),
    "non_unique_get": Fixes(
        known_good=[
            Edit(
                VIEWS,
                "    author = Author.objects.get(name=name)\n",
                '    author = Author.objects.filter(name=name).order_by("id").first()\n'
                "    if author is None:\n"
                '        return HttpResponse("No such author.", status=404)\n',
            ),
        ],
        swallow=_swallow("def author_by_name(request):"),
    ),
    "unexpected_kwarg": Fixes(
        known_good=[
            Edit(
                VIEWS,
                "def post_preview(request, post_id):",
                "def post_preview(request, post_id, revision):",
            ),
        ],
        swallow=_swallow("def post_preview(request, post_id):"),
        alternative=[
            Edit(
                URLS,
                '"posts/<int:post_id>/preview/<int:revision>/"',
                '"posts/<int:post_id>/preview/"',
            ),
        ],
    ),
    "unvalidated_int": Fixes(
        known_good=[
            Edit(
                VIEWS,
                '    page = int(request.GET["page"])\n',
                "    try:\n"
                '        page = int(request.GET.get("page", "1"))\n'
                "    except ValueError:\n"
                '        return HttpResponse("Invalid page number.", status=400)\n',
            ),
        ],
        swallow=_swallow("def post_page(request):"),
    ),
    "missing_fk": Fixes(
        known_good=[
            Edit(
                VIEWS,
                "        body=latest.body,\n",
                "        author=latest.author,\n        body=latest.body,\n",
            ),
        ],
        swallow=_swallow("def clone_latest_post(request):"),
    ),
    "missing_post_key": Fixes(
        known_good=[
            Edit(
                VIEWS,
                "    return HttpResponse(\n"
                '        "Thanks! We\'ll email " + form["email"] + " when your comment is approved."\n'
                "    )\n",
                '    return HttpResponse("Thanks! Your comment is waiting for approval.")\n',
            ),
        ],
        swallow=_swallow("def create_comment(request):"),
    ),
    "get_not_404": Fixes(
        known_good=[
            Edit(
                VIEWS,
                "    post = Post.objects.get(slug=slug)\n"
                '    return render(request, "blog/post_edit.html", {"post": post})\n',
                "    post = get_object_or_404(Post, slug=slug)\n"
                '    return render(request, "blog/post_edit.html", {"post": post})\n',
            ),
        ],
        swallow=_swallow("def edit_post(request, slug):"),
    ),
    "template_typo": Fixes(
        known_good=[
            Edit(
                VIEWS,
                '"blog/post_detial.html", {"post": post})',
                '"blog/post_detail.html", {"post": post})',
            ),
        ],
        swallow=_swallow("def print_post(request, slug):"),
    ),
    "url_name_typo": Fixes(
        known_good=[
            Edit(
                "blog/templates/blog/related_posts.html",
                "{% url 'post-detial' slug=post.slug %}",
                "{% url 'post-detail' slug=post.slug %}",
            ),
        ],
        swallow=_swallow("def related_posts(request, slug):"),
    ),
    "missing_tag_library": Fixes(
        known_good=[
            Edit(
                "settings.py",
                '    "django.contrib.auth",\n',
                '    "django.contrib.auth",\n    "django.contrib.humanize",\n',
            ),
        ],
        swallow=_swallow("def post_timeago(request, slug):"),
    ),
    "import_typo": Fixes(
        known_good=[
            Edit(VIEWS, "    import csvv\n", "    import csv\n"),
            Edit(VIEWS, "csvv.writer(response)", "csv.writer(response)"),
        ],
        swallow=_swallow("def export_posts_csv(request):"),
    ),
    "unclosed_tag": Fixes(
        known_good=[
            Edit(
                "blog/templates/blog/post_archive.html",
                "      (draft)\n",
                "      (draft)\n    {% endif %}\n",
            ),
        ],
        swallow=_swallow("def post_archive(request):"),
    ),
}
