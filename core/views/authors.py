from core.public_authors import name_matches
from core.translation_scope import frontend_scope
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Count, Q, Sum
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from authors.models import Author, AuthorNote
from core.filtering import positive_id
from core.forms import AuthorNoteForm
from core.pagination import paginate_items
from core.permissions import superuser_required, coordinator_required
from texts.extract_volumes import accepted_extracts, assigned_extracts, assigned_extracts_of, extract_books
from texts.models import Anthology, NovelProfile, Review, Text



# Pole is_blacklisted pozostaje dostępne wyłącznie w panelu admina.
AUTHOR_DISPLAY_FIELDS = (
    "pk",
    "first_name",
    "last_name",
    "pseudonym",
    "email",
    "phone_number",
    "has_contract",
    "contact",
)




def _yes_no_filter(value):
    value = value.strip()
    return value if value in {"yes", "no"} else ""


def _author_display_data(author):
    return {
        **{field: getattr(author, field) for field in AUTHOR_DISPLAY_FIELDS},
        "display_name": author.display_name,
    }


def _novels():
    """Autorzy całych powieści (dane powieści); autorzy zapisani przy rozdziałach są tylko ich kopią."""
    return NovelProfile.objects.filter(
        anthology__in=frontend_scope(Anthology.objects).filter(is_novel=True).order_by().values("pk"))


def _whole_works(author):
    """Pozycje tabeli tekstów spoza zwykłych tekstów: powieści (jedna pozycja na całość) i miniatury Ekstraktów."""
    rows = [{
        "title": novel["anthology__title"],
        "url": reverse("core:novel_detail", args=[novel["anthology_id"]]),
        "length": novel["length"],
        "anthology": {"pk": novel["anthology_id"], "title": novel["anthology__title"]},
        "genre": novel["genre"],
        "kind": "Powieść",
    } for novel in _novels().filter(authors=author.pk).values("anthology_id", "anthology__title", "genre").annotate(
        length=Sum("anthology__texts__length"))]
    for extract in assigned_extracts_of([author.pk]):
        rows.extend({
            "title": title, "url": reverse("core:extract_edit", args=[extract.pk]), "length": None,
            "anthology": extract.book, "genre": "", "kind": "Ekstrakt" if extract.decided else "Ekstrakt – bez decyzji",
        } for title in extract.titles)
    return rows


def _render_author_detail(request, author, *, form=None, status=200):
    author_data = _author_display_data(author)

    notes = (
        AuthorNote.objects.filter(author_id=author.pk)
        .select_related("created_by")
        .order_by("-created_at", "-pk")
    )
    note_history = []

    for note in notes:
        creator = note.created_by
        note_history.append(
            {
                "pk": note.pk,
                "content": note.content,
                "created_at": note.created_at,
                "created_by": (
                    {
                        "get_full_name": creator.get_full_name(),
                        "username": "",
                    }
                    if creator is not None
                    else None
                ),
            }
        )

    author_data["note_history"] = note_history

    text_queryset = frontend_scope(Text.objects).filter(authors__pk=author.pk).exclude(anthology__is_novel=True)
    texts = []

    for item in text_queryset.order_by("title", "pk").values(
        "pk",
        "title",
        "length",
        "anthology_id",
        "anthology__title",
        "genre",
    ):
        texts.append(
            {
                "url": reverse("core:assigned_text_detail", args=[item["pk"]]),
                "title": item["title"],
                "length": item["length"],
                "anthology": (
                    {
                        "pk": item["anthology_id"],
                        "title": item["anthology__title"],
                    }
                    if item["anthology_id"] is not None
                    else None
                ),
                "genre": item["genre"] or "",
            }
        )
    whole_works = _whole_works(author)
    texts = sorted(texts + whole_works, key=lambda row: row["title"].casefold())

    # Odrzucone zgłoszenia zwykle nie są powiązane z profilem (wiązanie następuje przy
    # przeniesieniu przyjętego tekstu), więc dopasowujemy też niepowiązane po e-mailu.
    own_reviews = Q(author_id=author.pk) | Q(coauthors__pk=author.pk)
    if author.email:
        own_reviews |= Q(author__isnull=True, email__iexact=author.email)
    historical_reviews = frontend_scope(Review.objects.accessible_to(request.user), include_abandoned=True).archived().filter(
        own_reviews,
    ).select_related("anthology").distinct().order_by("-created_at", "-pk")
    historical_page = paginate_items(request, historical_reviews,
        page_param='archive_page', size_param='archive_page_size', anchor='#archiwalne-recenzje')

    # Archiwalne recenzje nie wpływają na żaden licznik zgłoszeń.
    submissions = frontend_scope(Review.objects.accessible_to(request.user)).filter(
        own_reviews,
        old_reviews=False,
    ).distinct()
    author_summary = submissions.aggregate(
        submissions=Count("pk"),
        accepted=Count(
            "pk",
            filter=Q(status=Review.Status.ACCEPTED),
        ),
        rejected=Count(
            "pk",
            filter=Q(status=Review.Status.REJECTED),
        ),
    )
    author_summary["texts"] = len(texts)
    anthology_ids = set(frontend_scope(Anthology.objects).filter(
        Q(
            pk__in=text_queryset.order_by().values("anthology_id"),
        )
        | Q(
            pk__in=submissions.order_by().values("anthology_id"),
        )
    ).order_by().values_list("pk", flat=True))
    # Powieści i tomy Ekstraktów z rejestru miniatur; tom bez antologii w CMS-ie liczy się po nazwie.
    anthology_ids |= {row["anthology"]["pk"] or row["anthology"]["title"] for row in whole_works}
    author_summary["anthologies"] = len(anthology_ids)

    return render(
        request,
        "core/author_detail.html",
        {
            "author": author_data,
            "texts": texts,
            "historical_reviews": historical_page,
            "author_summary": author_summary,
            "can_manage_author_notes": request.user.is_superuser,
            "author_note_form": form if form is not None else AuthorNoteForm(),
        },
        status=status,
    )


@never_cache
@login_required
@require_GET
@coordinator_required
def author_list(request):
    query = request.GET.get("q", "").strip()
    contract_filter = _yes_no_filter(request.GET.get("contract", ""))
    contact_filter = _yes_no_filter(request.GET.get("contact", ""))
    selected_anthology_ids = [value for item in request.GET.getlist("anthology")
                              if (value := positive_id(item)) is not None]

    accepted_only = request.GET.get("accepted", "1").strip() != "0"
    authors = Author.objects.all()
    # Miniatury Ekstraktów są w osobnym rejestrze: tom ma jeden wspólny tekst bez autorów.
    extract_names = [name for name, book in extract_books().items()
                     if not selected_anthology_ids or book["pk"] in selected_anthology_ids]
    # „Przyjęci” to tylko zgłoszenia z przyjętym tekstem; bez tego filtra liczą się też wpisy bez decyzji.
    extracts = accepted_extracts() if accepted_only else assigned_extracts()
    extract_authors = extracts.filter(recruitment__in=extract_names).order_by().values("author_id")
    novels = _novels()
    if selected_anthology_ids:
        novels = novels.filter(anthology_id__in=selected_anthology_ids)
    # Powieść ma autorów w swoich danych, a nie przy rozdziałach.
    whole_authors = Q(pk__in=extract_authors) | Q(pk__in=novels.filter(authors__isnull=False).order_by().values("authors"))
    if accepted_only:
        # Teksty w antologiach – bez tłumaczeń, rozdziałów powieści i porzuconych antologii.
        ready_texts = (Text.objects.exclude(anthology__is_translated=True).exclude(anthology__is_novel=True)
                       .exclude(anthology__status='abandoned').filter(anthology__isnull=False))
        if selected_anthology_ids:
            ready_texts = ready_texts.filter(anthology_id__in=selected_anthology_ids)
        authors = authors.filter(
            Q(pk__in=ready_texts.order_by().values("authors__pk")) | whole_authors)
    elif selected_anthology_ids:
        authors = authors.filter(
            Q(pk__in=Text.objects.filter(anthology_id__in=selected_anthology_ids).exclude(anthology__is_novel=True)
              .order_by().values("authors__pk")) | whole_authors)

    # Każdy człon zapytania musi pasować do przynajmniej jednego pola.
    # Obsługuje to również wyszukiwanie po pełnym imieniu i nazwisku.
    for term in query.split():
        authors = authors.filter(
            name_matches(term, '')
            | Q(email__plcontains=term)
        )

    if contract_filter:
        authors = authors.filter(
            has_contract=contract_filter == "yes",
        )

    if contact_filter:
        authors = authors.filter(
            contact=contact_filter == "yes",
        )

    anthology_options = frontend_scope(Anthology.objects).all()

    authors = authors.order_by(
        "last_name",
        "first_name",
        "pk",
    ).values(*AUTHOR_DISPLAY_FIELDS)

    # Najpierw stronicowanie w bazie, potem pobranie antologii
    # wyłącznie dla autorów widocznych na bieżącej stronie.
    page_obj = paginate_items(request, authors)
    page_authors = list(page_obj.object_list)
    author_ids = [author["pk"] for author in page_authors]
    anthologies_by_author = {
        author_id: []
        for author_id in author_ids
    }

    if author_ids:
        participations = (
            frontend_scope(Text.objects).filter(
                authors__pk__in=author_ids,
                anthology__isnull=False,
            )
            .exclude(anthology__is_novel=True)
            .order_by(
                "anthology__title",
                "anthology_id",
                "authors__pk",
            )
            .values(
                "authors__pk",
                "anthology_id",
                "anthology__title",
            )
            .distinct()
        )

        for item in participations:
            anthologies_by_author[item["authors__pk"]].append(
                {
                    "pk": item["anthology_id"],
                    "title": item["anthology__title"],
                }
            )
        whole = [(extract.author_id, extract.book) for extract in assigned_extracts_of(author_ids)]
        whole += [(author_id, {"pk": pk, "title": title}) for author_id, pk, title in _novels().filter(
            authors__in=author_ids).values_list("authors", "anthology_id", "anthology__title")]
        for author_id, book in whole:
            if book not in anthologies_by_author[author_id]:
                anthologies_by_author[author_id].append(book)
        for books in anthologies_by_author.values():
            books.sort(key=lambda book: book["title"].casefold())

    for author in page_authors:
        author["display_name"] = author["pseudonym"].strip() or f"{author['first_name']} {author['last_name']}".strip()
        author["participating_anthologies"] = anthologies_by_author[
            author["pk"]
        ]

    page_obj.object_list = page_authors

    return render(
        request,
        "core/author_list.html",
        {
            "authors": page_obj,
            "page_obj": page_obj,
            "anthologies": anthology_options.order_by(
                "title",
                "pk",
            ).values("pk", "title"),
            "query": query,
            "contract_filter": contract_filter,
            "contact_filter": contact_filter,
            "accepted_only": accepted_only,
            "selected_anthology_ids": selected_anthology_ids,
        },
    )


@never_cache
@login_required
@require_GET
@coordinator_required
def author_detail(request, author_id):
    author = get_object_or_404(Author, pk=author_id)

    return _render_author_detail(request, author)


@never_cache
@login_required
@require_POST
@superuser_required
def add_author_note(request, author_id):
    form = AuthorNoteForm(request.POST)

    with transaction.atomic():
        author = get_object_or_404(
            Author.objects.select_for_update(),
            pk=author_id,
        )

        if form.is_valid():
            note = form.save(commit=False)
            note.author = author
            note.created_by = request.user
            note.save()
            saved = True
        else:
            saved = False

    if not saved:
        return _render_author_detail(
            request,
            author,
            form=form,
            status=400,
        )

    messages.success(request, "Dodano notatkę o autorze.")

    return redirect(
        "core:author_detail",
        author_id=author.pk,
    )
