"""Szukajka WWW: katalog opowiadań dla wyszukiwarki na fantazmaty.pl/czytaj/szukaj/.

Ten sam słownik dla endpointu i podglądu w zakładce, dopasowanie wpisów katalogu do antologii i tekstów CMS-u
oraz dodawanie z CMS-u nowych antologii i opowiadań i odświeżanie zapisanych danych wpisów (plan bez zapisu →
zastosowanie w jednej transakcji). Do JSON-a trafiają wyłącznie tytuły, podpisy autorów, gatunki i tagi – nigdy
e-maile ani dane wewnętrzne.

Dane na żywo: dla wpisów powiązanych z CMS-em JSON bierze nazwę antologii z ``Anthology.title``, a tytuł i autora
opowiadania z tekstu (``cms_entry``) albo – dla powieści – z ``NovelProfile`` (``novel_entry``); gatunki i tagi
z CMS-u są dokładane za zapisanymi w katalogu (bez powtórzeń). Dotyczy to każdego powiązanego wpisu, niezależnie
od statusu antologii. Wpisy spoza CMS-u – jak zapisano w katalogu.

Z CMS-u dodawane są tylko antologie Gotowe i niebędące Ekstraktami. Powieść jest jedną pozycją w całości:
wpis katalogu powieści ma jedno „opowiadanie” (tytuł powieści, autorzy, gatunki i tagi z ``NovelProfile``),
bez powiązania ``text`` – rozdziały są pomijane.
"""
import hashlib
import json
import unicodedata

from django.apps import apps as django_apps
from django.db import transaction
from django.db.models import Prefetch

from core.site_models import SiteCatalogAnthology, SiteCatalogStory, with_version
from texts.models import Anthology, Text, authors_signature
from texts.production import active_production_texts
from texts.vocabulary import tokens

QUOTES = str.maketrans({'’': "'", '‘': "'", 'ʼ': "'", '`': "'", '„': '"', '”': '"', '“': '"', '«': '"', '»': '"'})
ROMAN = {'i': '1', 'ii': '2', 'iii': '3', 'iv': '4'}
PLAN_SALT = 'site-catalog-plan'


def fold(value):
    """Klucz porównania: ujednolicone cudzysłowy, bez wielkości liter i diakrytyków, pojedyncze odstępy."""
    value = unicodedata.normalize('NFKD', str(value or '').translate(QUOTES)).casefold().replace('ł', 'l')
    return ' '.join(''.join(c for c in value if not unicodedata.combining(c)).split())


def anthology_key(title):
    """Klucz antologii: jak ``fold``, ale rzymskie I–IV liczą się jak 1–4 („Fantazmaty I” = „Fantazmaty 1”)."""
    return ' '.join(ROMAN.get(word, word) for word in fold(title).split())


def split_genres(value):
    """Gatunki z pola tekstu CMS-u: rozdzielone przecinkiem, średnikiem albo kreską pionową."""
    return tokens((value or '').replace('|', ',').replace(';', ','))


def split_tags(value):
    return tokens(value)


def _fold_set(items):
    return {fold(item) for item in items}


def merge_terms(saved, cms):
    """Gatunki albo tagi zapisane w katalogu, a za nimi te z CMS-u, których jeszcze nie ma (porównanie po ``fold``,
    pisownia z CMS-u, bez powtórzeń)."""
    present, result = _fold_set(saved), list(saved)
    for item in cms:
        if fold(item) not in present:
            present.add(fold(item))
            result.append(item)
    return result


# --- dane dla strony ---------------------------------------------------------------------------------------------

def catalog_anthologies(include_disabled=False):
    """Wpisy katalogu z wszystkim, czego potrzebują dane na żywo (antologia, profil powieści, teksty z autorami)
    – stała liczba zapytań niezależnie od liczby opowiadań."""
    stories = SiteCatalogStory.objects.select_related('text__anthology').prefetch_related(
        'text__authors', 'text__translation__foreign_authors')
    queryset = SiteCatalogAnthology.objects.select_related('anthology__novel').prefetch_related(
        Prefetch('stories', queryset=stories), 'anthology__novel__authors')
    return queryset if include_disabled else queryset.filter(is_enabled=True)


def cms_source(story):
    """Dane CMS-u dla wpisu katalogu: ``cms_entry`` powiązanego tekstu, ``novel_entry`` dla pozycji powieści
    (wpis bez tekstu w antologii-powieści); ``None`` – wpis spoza CMS-u."""
    if story.text_id:
        return cms_entry(story.text)
    anthology = story.anthology.anthology
    if anthology is not None and anthology.is_novel:
        return novel_entry(anthology)
    return None


def story_entry(story):
    """Opowiadanie dla strony: tytuł i autor z CMS-u (pusty w CMS-ie – z katalogu), gatunki i tagi z katalogu
    uzupełnione o te z CMS-u; wpis spoza CMS-u – jak zapisano w katalogu."""
    entry = {'tytul': story.title, 'autor': story.author, 'gatunki': story.genre_list, 'tagi': story.tag_list}
    source = cms_source(story)
    if source:
        entry['tytul'] = source['tytul'] or story.title
        entry['autor'] = source['autor'] or story.author
        entry['gatunki'] = merge_terms(entry['gatunki'], source['gatunki'])
        entry['tagi'] = merge_terms(entry['tagi'], source['tagi'])
    return entry


def anthology_entry(item):
    return {'nazwa': item.display_title, 'url': item.url,
            'opowiadania': [story_entry(story) for story in item.stories.all()]}


def catalog_counts(anthologies):
    """Liczby jak w szukajce: antologie, opowiadania, unikalne gatunki i tagi (bez wielkości liter i diakrytyków).

    Opowiadanie bez gatunku dostaje na stronie gatunek „do ustalenia”, który liczy się jako osobny.
    """
    stories = [story for item in anthologies for story in item['opowiadania']]
    genres = {fold(genre) for story in stories for genre in story['gatunki']}
    if any(not story['gatunki'] for story in stories):
        genres.add('do ustalenia')
    tags = {fold(tag) for story in stories for tag in story['tagi']}
    return {'antologie': len(anthologies), 'opowiadania': len(stories), 'gatunki': len(genres), 'tagi': len(tags)}


def catalog_payload(items=None):
    """Słownik wysyłany stronie: dokładnie format bloku ``#fzs-data`` plus ``liczby`` i ``wersja`` (skrót treści).

    ``items`` – wpisy katalogu pobrane już przez ``catalog_anthologies(include_disabled=True)`` (wyłączone są pomijane).
    """
    items = catalog_anthologies() if items is None else [item for item in items if item.is_enabled]
    anthologies = [anthology_entry(item) for item in items]
    return with_version({'liczby': catalog_counts(anthologies), 'antologie': anthologies})


# --- dopasowanie do CMS-u -----------------------------------------------------------------------------------------

def _unique_keys(pairs):
    """{klucz: pk} tylko dla kluczy jednoznacznych (dwie antologie o tym samym kluczu nie są dopasowywane)."""
    keys = {}
    for key, pk in pairs:
        keys.setdefault(key, []).append(pk)
    return {key: pks[0] for key, pks in keys.items() if len(pks) == 1}


def cms_models(apps, *labels):
    """Modele bieżące albo – w migracji – historyczne z rejestru ``apps`` (etykiety ``'aplikacja.Model'``)."""
    registry = apps or django_apps
    return [registry.get_model(label) for label in labels]


def link_anthologies(anthology_model, entry_model):
    """Wiąże wpisy strony bez powiązania z antologiami CMS-u po tytule (rzymskie I–IV = 1–4). Tytuł pasujący
    do kilku antologii albo antologia powiązana już z innym wpisem – bez powiązania. Zwraca liczbę nowych powiązań."""
    taken = set(entry_model.objects.exclude(anthology__isnull=True).values_list('anthology_id', flat=True))
    by_title = _unique_keys((anthology_key(title), pk) for pk, title in anthology_model.objects.values_list('pk', 'title'))
    linked = 0
    for pk, title in entry_model.objects.filter(anthology__isnull=True).values_list('pk', 'title'):
        match = by_title.get(anthology_key(title))
        if match and match not in taken:
            entry_model.objects.filter(pk=pk).update(anthology_id=match)
            taken.add(match)
            linked += 1
    return linked


def link_catalog_to_cms(apps=None):
    """Dopasowuje wpisy katalogu bez powiązania do antologii (po tytule, rzymskie I–IV = 1–4) i tekstów CMS-u
    (po antologii i tytule, z ujednoliconymi cudzysłowami). Niedopasowane zostają bez powiązania.
    Powieść dopasowuje się tylko po tytule antologii – jej jedyna pozycja nie ma powiązania ``text``.

    ``apps`` to rejestr modeli historycznych z migracji; bez niego używane są modele bieżące.
    Zwraca liczbę nowo powiązanych antologii i opowiadań.
    """
    anthology_model, text_model, catalog_model, story_model = cms_models(
        apps, 'texts.Anthology', 'texts.Text', 'core.SiteCatalogAnthology', 'core.SiteCatalogStory')
    linked = {'antologie': link_anthologies(anthology_model, catalog_model), 'opowiadania': 0}
    used = set(story_model.objects.exclude(text__isnull=True).values_list('text_id', flat=True))
    for catalog_pk, anthology_id in catalog_model.objects.exclude(anthology__isnull=True).values_list('pk', 'anthology_id'):
        stories = list(story_model.objects.filter(anthology_id=catalog_pk, text__isnull=True).values_list('pk', 'title'))
        if not stories:
            continue
        texts = _unique_keys((fold(title), pk) for pk, title in text_model.objects.filter(
            anthology_id=anthology_id, chapter_number__isnull=True).values_list('pk', 'title'))
        for pk, title in stories:
            match = texts.get(fold(title))
            if match and match not in used:
                story_model.objects.filter(pk=pk).update(text_id=match)
                used.add(match)
                linked['opowiadania'] += 1
    return linked


# --- synchronizacja z CMS-em ----------------------------------------------------------------------------------------

def import_blocked_reason(anthology):
    """Z CMS-u importujemy tylko antologie Gotowe, które nie są Ekstraktami (powieści – tak, w całości); zwraca
    powód odmowy albo pusty napis."""
    if anthology.is_extracts:
        return 'Ekstrakty nie trafiają do katalogu szukajki.'
    if anthology.status != Anthology.Status.READY:
        return 'Antologia niegotowa – import z CMS-u po nadaniu jej statusu „Gotowa”.'
    return ''


def is_importable(anthology):
    return anthology is not None and not import_blocked_reason(anthology)


def update_blocked_reason(catalog_anthology):
    """Dlaczego wpisu katalogu nie da się aktualizować z CMS-u; pusty napis – da się."""
    if catalog_anthology.anthology is None:
        return 'Antologia nie jest powiązana z CMS-em – powiąż ją w panelu administracyjnym.'
    return import_blocked_reason(catalog_anthology.anthology)


def require_importable(anthology):
    reason = ('Wpis katalogu nie jest powiązany z antologią w CMS-ie.' if anthology is None
              else import_blocked_reason(anthology))
    if reason:
        raise ValueError(reason)


def cms_texts(anthology):
    """Teksty antologii, które trafiają do katalogu: bez wycofanych, rozdziałów powieści i Ekstraktów."""
    if not is_importable(anthology) or anthology.is_novel:
        return Text.objects.none()
    return active_production_texts(Text.objects.filter(anthology=anthology, chapter_number__isnull=True)).exclude(
        import_source='extract-volume-v2').select_related('anthology').prefetch_related(
        'authors', 'translation__foreign_authors').order_by('title', 'pk')


def story_warnings(entry):
    warnings = []
    if not entry['gatunki']:
        warnings.append('brak gatunku')
    if not entry['tagi']:
        warnings.append('brak tagów')
    if not entry['autor']:
        warnings.append('brak autora')
    return warnings


def cms_entry(text):
    """Opowiadanie z CMS-u w formacie katalogu (autor jak w stopce: pseudonim albo imię i nazwisko)."""
    entry = {'text_id': text.pk, 'tytul': text.title, 'autor': text.source_authors_display,
             'gatunki': split_genres(text.genre), 'tagi': split_tags(text.tags)}
    entry['ostrzezenia'] = story_warnings(entry)
    return entry


def novel_entry(anthology):
    """Powieść jako jedna pozycja: tytuł antologii, autorzy, gatunki i tagi z ``NovelProfile`` (rozdziały pomijane)."""
    profile = getattr(anthology, 'novel', None)
    entry = {'text_id': None, 'tytul': anthology.title, 'autor': authors_signature(profile.authors.all() if profile else []),
             'gatunki': split_genres(profile.genre if profile else ''), 'tagi': split_tags(profile.tags if profile else ''),
             'powiesc': True}
    entry['ostrzezenia'] = story_warnings(entry)
    return entry


def cms_entries(anthology):
    """Pozycje katalogu z CMS-u: opowiadania antologii albo jedna pozycja powieści."""
    if anthology.is_novel:
        return [novel_entry(anthology)]
    return [cms_entry(text) for text in cms_texts(anthology)]


def candidate_anthologies():
    """Gotowe antologie CMS-u (bez Ekstraktów; powieści w całości), których nie ma jeszcze w katalogu."""
    return Anthology.objects.filter(status=Anthology.Status.READY, is_extracts=False,
                                    site_catalog__isnull=True).order_by('title', 'pk')


def plan_add(anthology):
    """Nowa antologia z CMS-u: wszystkie jej teksty jak w ``cms_entry`` (powieść – jedna pozycja); bez zapisu."""
    if hasattr(anthology, 'site_catalog'):
        raise ValueError('Antologia jest już w katalogu.')
    require_importable(anthology)
    return {'anthology': anthology, 'stories': cms_entries(anthology)}


def _create_story(catalog_anthology, entry, position):
    return SiteCatalogStory.objects.create(
        anthology=catalog_anthology, text_id=entry['text_id'], title=entry['tytul'], author=entry['autor'],
        genres='\n'.join(entry['gatunki']), tags='\n'.join(entry['tagi']), position=position)


@transaction.atomic
def apply_add(anthology, url, plan=None):
    """Dodaje antologię na koniec katalogu (włączoną) z opowiadaniami z planu."""
    plan = plan or plan_add(anthology)
    last = SiteCatalogAnthology.objects.order_by('-position').values_list('position', flat=True).first() or 0
    catalog_anthology = SiteCatalogAnthology.objects.create(anthology=anthology, title=anthology.title, url=url,
                                                            position=last + 1)
    for position, entry in enumerate(plan['stories'], start=1):
        _create_story(catalog_anthology, entry, position)
    return catalog_anthology


def plan_update(catalog_anthology):
    """Nowe opowiadania z CMS-u bez zapisu i raport: wpisy bez powiązania z tekstem oraz powiązane teksty, które
    nie trafiają już do katalogu. Tytułów, autorów, gatunków i tagów nie trzeba aktualizować – powiązane wpisy biorą
    je z CMS-u na bieżąco. Tylko antologie Gotowe spoza Ekstraktów (``ValueError``); powieść dostaje swoją jedyną
    pozycję, gdy wpis katalogu jest pusty."""
    anthology = catalog_anthology.anthology
    require_importable(anthology)
    stories = list(catalog_anthology.stories.all())
    plan = {'anthology': catalog_anthology, 'new_stories': [], 'unlinked': [], 'missing': [],
            'novel': anthology.is_novel}
    if anthology.is_novel:
        plan['new_stories'] = [] if stories else [novel_entry(anthology)]
    else:
        linked = {story.text_id for story in stories if story.text_id}
        entries = cms_entries(anthology)
        seen = {entry['text_id'] for entry in entries}
        plan['new_stories'] = [entry for entry in entries if entry['text_id'] not in linked]
        plan['unlinked'] = [story for story in stories if not story.text_id]
        plan['missing'] = [story for story in stories if story.text_id and story.text_id not in seen]
    plan['has_changes'] = bool(plan['new_stories'])
    return plan


def plan_digest(plan):
    """Skrót nowych opowiadań planu: zastosowanie wymaga tego samego planu co podgląd."""
    data = [entry['text_id'] for entry in plan.get('new_stories', plan.get('stories', []))]
    return hashlib.sha256(json.dumps(data).encode()).hexdigest()[:32]


@transaction.atomic
def apply_update(plan):
    """Dopisuje nowe opowiadania na końcu antologii; niczego nie usuwa ani nie nadpisuje. Zwraca ich liczbę."""
    catalog_anthology = plan['anthology']
    position = catalog_anthology.stories.order_by('-position').values_list('position', flat=True).first() or 0
    for position, entry in enumerate(plan['new_stories'], start=position + 1):
        _create_story(catalog_anthology, entry, position)
    if plan['new_stories']:
        catalog_anthology.save(update_fields=['updated_at'])
    return len(plan['new_stories'])


def plan_update_all():
    """``plan_update`` dla każdego wpisu katalogu, który da się aktualizować (bez zapisu): ``changed`` – plany ze
    zmianami, ``unchanged`` – bez zmian, ``skipped`` – pominięte wpisy z powodem (niepowiązane, niegotowe)."""
    overview = {'changed': [], 'unchanged': [], 'skipped': []}
    for item in catalog_anthologies(include_disabled=True):
        reason = update_blocked_reason(item)
        if reason:
            overview['skipped'].append({'anthology': item, 'reason': reason})
            continue
        plan = plan_update(item)
        overview['changed' if plan['has_changes'] else 'unchanged'].append(plan)
    return overview


def plans_digest(plans):
    """Skrót zestawu planów (wpis katalogu + ``plan_digest``): zbiorcze zastosowanie wymaga tego samego podglądu."""
    data = [[plan['anthology'].pk, plan_digest(plan)] for plan in plans]
    return hashlib.sha256(json.dumps(data).encode()).hexdigest()[:32]


@transaction.atomic
def apply_update_all(plans):
    """Stosuje wszystkie plany w jednej transakcji (``apply_update`` po kolei); zwraca liczby antologii i opowiadań."""
    return {'anthologies': len(plans), 'added': sum(apply_update(plan) for plan in plans)}


# --- odświeżenie zapisanych danych z CMS-u ---------------------------------------------------------------------------

REFRESH_FIELDS = (('title', 'tytuł'), ('author', 'autor'), ('genres', 'gatunki'), ('tags', 'tagi'))


def refreshed_values(story, source):
    """Dane wpisu po odświeżeniu z CMS-u: tytuł i autor z CMS-u (pusty w CMS-ie – zapisany), gatunki i tagi dokładnie
    jak w CMS-ie (usuwa nieaktualne, np. po zmianie nazwy w słowniku); pusta lista w CMS-ie – zapisane zostają."""
    return {'title': (source['tytul'] or story.title)[:255], 'author': (source['autor'] or story.author)[:255],
            'genres': source['gatunki'] or story.genre_list, 'tags': source['tagi'] or story.tag_list}


def _saved_values(story):
    return {'title': story.title, 'author': story.author, 'genres': story.genre_list, 'tags': story.tag_list}


def _shown(value):
    return ', '.join(value) if isinstance(value, list) else value


def plan_refresh():
    """Odświeżenie zapisanych danych wpisów powiązanych z CMS-em (bez zapisu): ``changes`` – wpisy, których zapisane
    tytuł, autor, gatunki albo tagi różnią się od CMS-u (pola przed i po), ``kept`` – wpisy, którym zostają zapisane
    gatunki lub tagi, bo w CMS-ie są puste, ``checked`` – liczba sprawdzonych wpisów powiązanych, ``manual`` –
    wpisy spoza CMS-u (nietknięte). Obejmuje także antologie wyłączone."""
    plan = {'changes': [], 'kept': [], 'checked': 0, 'manual': 0}
    for item in catalog_anthologies(include_disabled=True):
        for story in item.stories.all():
            source = cms_source(story)
            if source is None:
                plan['manual'] += 1
                continue
            plan['checked'] += 1
            before, after = _saved_values(story), refreshed_values(story, source)
            empty = [label for key, field, label in (('gatunki', 'genres', 'gatunki'), ('tagi', 'tags', 'tagi'))
                     if not source[key] and before[field]]
            if empty:
                plan['kept'].append({'anthology': item, 'story': story, 'fields': empty})
            if before != after:
                plan['changes'].append({
                    'anthology': item, 'story': story, 'values': after,
                    'fields': [{'label': label, 'before': _shown(before[field]), 'after': _shown(after[field])}
                               for field, label in REFRESH_FIELDS if before[field] != after[field]]})
    plan['has_changes'] = bool(plan['changes'])
    return plan


def refresh_digest(plan):
    """Skrót zmian odświeżenia: zastosowanie wymaga tych samych wartości co podgląd."""
    data = [[change['story'].pk, change['values']] for change in plan['changes']]
    return hashlib.sha256(json.dumps(data, ensure_ascii=False).encode()).hexdigest()[:32]


@transaction.atomic
def apply_refresh(plan):
    """Zapisuje dane z CMS-u we wpisach z planu (tylko zmienione pola); zwraca liczbę zmienionych wpisów."""
    touched = {}
    for change in plan['changes']:
        values = change['values']
        SiteCatalogStory.objects.filter(pk=change['story'].pk).update(
            title=values['title'], author=values['author'],
            genres='\n'.join(values['genres']), tags='\n'.join(values['tags']))
        touched[change['anthology'].pk] = change['anthology']
    for item in touched.values():
        item.save(update_fields=['updated_at'])
    return len(plan['changes'])


# --- ostrzeżenia -----------------------------------------------------------------------------------------------------

def catalog_warnings(items=None):
    """Ostrzeżenia zakładki (na danych, które dostaje strona): antologia włączona bez adresu, opowiadania bez gatunku
    i bez tagów, gotowe antologie CMS-u poza katalogiem, wpisy bez powiązania z CMS-em (informacyjnie), powtórzone
    tytuły w antologii. ``items`` – wpisy pobrane już przez ``catalog_anthologies(include_disabled=True)``."""
    warnings = {'no_url': [], 'no_genre': [], 'no_tags': [], 'candidates': [], 'unlinked_anthologies': [],
                'unlinked_stories': [], 'duplicates': []}
    for item in catalog_anthologies(include_disabled=True) if items is None else items:
        name = item.display_title
        novel = bool(item.anthology_id and item.anthology.is_novel)
        if item.is_enabled and not item.url:
            warnings['no_url'].append(name)
        if not item.anthology_id:
            warnings['unlinked_anthologies'].append(name)
        titles = {}
        for story in item.stories.all():
            entry = story_entry(story)
            label = f'{name}: {entry["tytul"]}'
            if not entry['gatunki']:
                warnings['no_genre'].append(label)
            if not entry['tagi']:
                warnings['no_tags'].append(label)
            if not story.text_id and not novel:
                warnings['unlinked_stories'].append(label)
            titles.setdefault(fold(entry['tytul']), []).append(entry['tytul'])
        warnings['duplicates'].extend(f'{name}: {names[0]} ({len(names)}×)'
                                      for names in titles.values() if len(names) > 1)
    warnings['candidates'] = [anthology.title for anthology in candidate_anthologies()]
    return warnings
