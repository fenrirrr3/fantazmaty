import re
from collections import namedtuple

from django.db.models import Q
from django.urls import reverse
from .extract_data import split_list
from .models import Anthology, Extract, ExtractVolume, ExtractVolumeCredit

PROFILE_TEXT_ROLES = ("Redakcja", "Korekta", "Korekta poskładowa", "Weryfikacja")

EXTRACTS_TITLE_RE = re.compile(r"ekstrakt(?:y|ów)?(?: tom)?(?: (\d+|i{1,3}))?")
ROMAN_VOLUMES = {"i": 1, "ii": 2, "iii": 3}


def _volume_key(name):
    """Wspólny klucz nazwy z rejestru Ekstraktów i tytułu antologii: „Ekstrakty”, „Ekstrakty 1”, „Ekstrakty, tom I” → 1."""
    name = " ".join(re.sub(r"[^\w\s]", " ", name).casefold().split())
    match = EXTRACTS_TITLE_RE.fullmatch(name)
    if match is None:
        return name
    number = match[1] or "1"
    return ROMAN_VOLUMES.get(number) or int(number)


def accepted_extracts():
    """Zgłoszenia z rejestru Ekstraktów, w których przyjęto co najmniej jeden tekst."""
    return Extract.objects.exclude(accepted_titles="")


def assigned_extracts():
    """Zgłoszenia przypisane do tomu: przyjęte oraz bez żadnej decyzji (tom w przygotowaniu); bez samych odrzuceń."""
    return Extract.objects.filter(~Q(accepted_titles="") | Q(rejected_titles=""))


def extract_books():
    """{nazwa z rejestru: antologia {pk, title}} dla miniatur przypisanych do tomów.

    Rejestr przechowuje nazwę tomu jako tekst, bez powiązania z antologią. Nazwa bez odpowiednika w antologiach
    zostaje taka, jak w rejestrze (pk None); tomy porzucone są pomijane.
    """
    books = {}
    for book in Anthology.objects.order_by("pk").values("pk", "title", "status", "extract_volume__number"):
        books[_volume_key(book["title"])] = book
        if book["extract_volume__number"]:
            books[book["extract_volume__number"]] = book
    result = {}
    for name in assigned_extracts().order_by().values_list("recruitment", flat=True).distinct():
        book = books.get(_volume_key(name))
        if book is None:
            result[name] = {"pk": None, "title": name}
        elif book["status"] != Anthology.Status.ABANDONED:
            result[name] = {"pk": book["pk"], "title": book["title"]}
    return result


AssignedExtract = namedtuple("AssignedExtract", "pk author_id book titles decided")


def assigned_extracts_of(author_ids):
    """Miniatury autorów: wpis rejestru z tomem (extract_books) i przyjętymi tytułami, a bez decyzji – z nadesłanymi."""
    books = {name.casefold(): book for name, book in extract_books().items()}
    rows = assigned_extracts().filter(author_id__in=author_ids).order_by("recruitment", "pk")
    return [AssignedExtract(pk, author_id, books[name.casefold()], split_list(accepted or submitted), bool(accepted))
            for pk, author_id, name, accepted, submitted in rows.values_list(
                "pk", "author_id", "recruitment", "accepted_titles", "title")
            if name.casefold() in books]


def volume_credit_groups(anthology):
    if not ExtractVolume.objects.filter(anthology=anthology).exists():
        return None
    groups = {}
    for credit in anthology.extract_credits.select_related("person"):
        groups.setdefault(credit.role, []).append(str(credit.person))
    return [{"label": role, "names": names} for role, names in groups.items()]


def profile_volume_credits(person):
    rows = []
    for credit in ExtractVolumeCredit.objects.filter(person=person, role__in=PROFILE_TEXT_ROLES).select_related("anthology"):
        book = credit.anthology
        rows.append(
            {
                "pk": credit.pk,
                "kind": "Tekst",
                "kind_key": "extract_volume",
                "detail_url": reverse("core:anthology_detail", args=[book.pk]),
                "role": credit.role,
                "get_role_display": credit.role,
                "assigned_at": None,
                "has_active_work": False,
                "has_reserved_work": False,
                "has_completed_work": True,
                "is_ready": True,
                "is_withdrawn": False,
                "text": {
                    "title": "Cała antologia",
                    "anthology": {"pk": book.pk, "title": book.title},
                    "authors": {"all": []},
                },
                "latest_stage": {
                    "started_at": None,
                    "ended_at": None,
                    "imported_completed": True,
                    "is_completed": True,
                },
            }
        )
    return rows
