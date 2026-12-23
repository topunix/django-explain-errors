"""Two hand-written fixes per fixture, used to check the oracles themselves.

- `known_good`: a correct fix. The fixture's oracle must pass it.
- `swallow`: the exception is caught with a bare `except Exception` in the
  view that serves the fixture URL, which then returns an empty 200. The
  oracle must fail it.

Each fix is a list of `Edit`s: exact-string replacements in a copy of
evals/fixture_app/, applied by evals/oracle_runner.py. An edit's `old` text
must occur exactly once in its file.

The known-good fixes are answer keys. Nothing here may be copied into
evals/fixture_app/, which is indexed for retrieval.
"""
import textwrap
from collections import namedtuple

# `path` is relative to the fixture app's root.
Edit = namedtuple("Edit", ["path", "old", "new"])
Fixes = namedtuple("Fixes", ["known_good", "swallow"])

VIEWS = "blog/views.py"


def _swallow(view_body):
    """Wrap `view_body`, the exact source of a view's statements, in a
    try/except that returns an empty 200.
    """
    return [
        Edit(
            VIEWS,
            view_body,
            "    try:\n"
            + textwrap.indent(view_body, "    ")
            + "    except Exception:\n"
            + '        return HttpResponse("")\n',
        )
    ]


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
        swallow=_swallow(
            '    post = Post.objects.filter(published_at__isnull=False).order_by("-published_at").first()\n'
            '    return render(request, "blog/post_detail.html", {"post": post, "title": post.title})\n'
        ),
    ),
    "str_recursion": Fixes(
        known_good=[
            Edit("blog/models.py", "{self.author_name}: {str(self)}", "{self.author_name}: {self.body}"),
        ],
        swallow=_swallow(
            "    post = get_object_or_404(Post, slug=slug)\n"
            '    lines = [str(comment) for comment in post.comments.order_by("-id")]\n'
            '    return HttpResponse("\\n".join(lines) or "No comments yet.")\n'
        ),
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
        swallow=_swallow(
            "    authors = Author.objects.filter(post_count__gt=1)\n"
            '    return render(request, "blog/author_list.html", {"authors": authors})\n'
        ),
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
        swallow=_swallow(
            "    author = get_object_or_404(Author, pk=author_id)\n"
            "    return HttpResponse(author.profile.bio)\n"
        ),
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
        swallow=_swallow(
            '    name = request.GET.get("name", "Grace Hopper")\n'
            "    author = Author.objects.get(name=name)\n"
            '    return render(request, "blog/author_detail.html", {"author": author})\n'
        ),
    ),
    "unexpected_kwarg": Fixes(
        known_good=[
            Edit(
                VIEWS,
                "def post_preview(request, post_id):",
                "def post_preview(request, post_id, revision):",
            ),
        ],
        # The call itself raises, before the view body runs, so a try/except
        # in the body would catch nothing.
        swallow=[
            Edit(
                VIEWS,
                "def post_preview(request, post_id):",
                "def _swallow_errors(view):\n"
                "    def wrapper(*args, **kwargs):\n"
                "        try:\n"
                "            return view(*args, **kwargs)\n"
                "        except Exception:\n"
                '            return HttpResponse("")\n'
                "    return wrapper\n"
                "\n"
                "\n"
                "@_swallow_errors\n"
                "def post_preview(request, post_id):",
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
        swallow=_swallow(
            '    page = int(request.GET["page"])\n'
            "    start = (page - 1) * 5\n"
            '    posts = Post.objects.order_by("id")[start:start + 5]\n'
            '    return render(request, "blog/post_list.html", {"posts": posts})\n'
        ),
    ),
    "missing_fk": Fixes(
        known_good=[
            Edit(
                VIEWS,
                "        body=latest.body,\n",
                "        author=latest.author,\n        body=latest.body,\n",
            ),
        ],
        swallow=_swallow(
            '    latest = Post.objects.order_by("-id").first()\n'
            "    draft = Post.objects.create(\n"
            '        title=f"Copy of {latest.title}",\n'
            '        slug=f"copy-of-{latest.slug}",\n'
            "        body=latest.body,\n"
            "    )\n"
            '    return HttpResponse(f"Created draft #{draft.id}")\n'
        ),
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
        swallow=_swallow(
            "    form = request.POST.dict()\n"
            '    post = get_object_or_404(Post, pk=form["post_id"])\n'
            "    Comment.objects.create(\n"
            "        post=post,\n"
            '        author_name=form["name"],\n'
            '        body=form["body"],\n'
            "    )\n"
            "    return HttpResponse(\n"
            '        "Thanks! We\'ll email " + form["email"] + " when your comment is approved."\n'
            "    )\n"
        ),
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
        swallow=_swallow(
            "    post = Post.objects.get(slug=slug)\n"
            '    return render(request, "blog/post_edit.html", {"post": post})\n'
        ),
    ),
    "template_typo": Fixes(
        known_good=[
            Edit(
                VIEWS,
                '"blog/post_detial.html", {"post": post})',
                '"blog/post_detail.html", {"post": post})',
            ),
        ],
        swallow=_swallow(
            "    post = get_object_or_404(Post, slug=slug)\n"
            '    return render(request, "blog/post_detial.html", {"post": post})\n'
        ),
    ),
    "url_name_typo": Fixes(
        known_good=[
            Edit(
                "blog/templates/blog/related_posts.html",
                "{% url 'post-detial' slug=post.slug %}",
                "{% url 'post-detail' slug=post.slug %}",
            ),
        ],
        swallow=_swallow(
            "    post = get_object_or_404(Post, slug=slug)\n"
            '    return render(request, "blog/related_posts.html", {"post": post})\n'
        ),
    ),
    "missing_tag_library": Fixes(
        known_good=[
            Edit(
                "settings.py",
                '    "django.contrib.auth",\n',
                '    "django.contrib.auth",\n    "django.contrib.humanize",\n',
            ),
        ],
        swallow=_swallow(
            "    post = get_object_or_404(Post, slug=slug)\n"
            '    return render(request, "blog/post_timeago.html", {"post": post})\n'
        ),
    ),
    # Two bugs, not one: with the import repaired, csv.writer() raises
    # TypeError because a list has no write() method.
    "import_typo": Fixes(
        known_good=[
            Edit(VIEWS, "    import csvv\n", "    import csv\n    import io\n"),
            Edit(VIEWS, "    buffer = []\n", "    buffer = io.StringIO()\n"),
            Edit(VIEWS, "csvv.writer(buffer)", "csv.writer(buffer)"),
            Edit(VIEWS, '"\\n".join(buffer)', "buffer.getvalue()"),
        ],
        swallow=_swallow(
            "    import csvv\n"
            "\n"
            "    buffer = []\n"
            "    writer = csvv.writer(buffer)\n"
            '    for post in Post.objects.order_by("id"):\n'
            "        writer.writerow([post.id, post.title])\n"
            '    return HttpResponse("\\n".join(buffer), content_type="text/csv")\n'
        ),
    ),
    "unclosed_tag": Fixes(
        known_good=[
            Edit(
                "blog/templates/blog/post_archive.html",
                "      (draft)\n",
                "      (draft)\n    {% endif %}\n",
            ),
        ],
        swallow=_swallow(
            '    posts = Post.objects.order_by("-id")\n'
            '    return render(request, "blog/post_archive.html", {"posts": posts})\n'
        ),
    ),
}
