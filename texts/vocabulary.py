"""Canonical vocabulary layered over the existing comma-separated text fields."""
import hashlib
import json
import unicodedata

from django.core import signing
from django.core.exceptions import ValidationError
from django.db import transaction

from texts.models import NovelProfile, Text, VocabularyTerm
from texts.catalog_models import term_key


def tokens(value):
    seen, result = set(), []
    for item in (value or '').replace('\r', '\n').replace('\n', ',').split(','):
        name = ' '.join(unicodedata.normalize('NFKC', item).split())
        key = term_key(name)
        if name and key not in seen:
            seen.add(key)
            result.append(name)
    return result


def canonicalize(value, kind, *, register=False):
    names = tokens(value)
    if any(len(name) > (100 if kind == 'genre' else 255) for name in names):
        raise ValidationError('Nazwa hasła słownika jest zbyt długa.')
    entries = {term.key: term for term in VocabularyTerm.objects.filter(
        kind=kind, key__in=[term_key(name) for name in names]).select_related('canonical')}
    result = []
    for name in names:
        term = entries.get(term_key(name))
        result.append((term.canonical or term).name if term else name)
    value = ', '.join(tokens(', '.join(result)))
    if len(value) > (100 if kind == 'genre' else 5000):
        raise ValidationError('Po ujednoliceniu pole przekracza dopuszczalną długość.')
    # Zapis dopiero po walidacji całej wartości: odrzucone pole nie zostawia haseł w słowniku.
    if register:
        for name in names:
            if term_key(name) not in entries:
                VocabularyTerm.objects.get_or_create(kind=kind, key=term_key(name), defaults={'name': name})
    return value


def refresh_dictionary():
    added = 0
    for model in (Text, NovelProfile):
        for tags, genre in model.objects.values_list('tags', 'genre').iterator():
            for kind, value in [('tag', tags), ('genre', genre)]:
                for name in tokens(value):
                    if len(name) <= (100 if kind == 'genre' else 255):
                        _, created = VocabularyTerm.objects.get_or_create(
                            kind=kind, key=term_key(name), defaults={'name': name})
                        added += created
    return added


def merge_plan(source, target):
    if source.pk == target.pk or source.kind != target.kind or target.canonical_id:
        raise ValidationError('Wybierz inną nazwę główną tego samego rodzaju.')
    keys = {source.key, *source.aliases.values_list('key', flat=True)}
    field = 'tags' if source.kind == 'tag' else 'genre'
    changes = []
    for model in (Text, NovelProfile):
        for row in model.objects.order_by('pk').values('pk', field):
            before = row[field]
            parts = tokens(before)
            if not any(term_key(name) in keys for name in parts):
                continue
            after = ', '.join(tokens(', '.join(target.name if term_key(name) in keys else name for name in parts)))
            if len(after) > (100 if field == 'genre' else 5000):
                raise ValidationError(f'Rekord {row["pk"]}: nazwa docelowa przekroczy limit pola {field}.')
            if before != after:
                changes.append({'model': model._meta.label_lower, 'id': row['pk'], 'field': field, 'before': before, 'after': after})
    data = {'source': [source.pk, source.name, source.canonical_id], 'target': [target.pk, target.name], 'keys': sorted(keys), 'changes': changes}
    digest = hashlib.sha256(json.dumps(data, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    return changes, digest


def term_usages(term):
    """Teksty (bez rozdziałów powieści – te dziedziczą dane powieści) i powieści, których pole tagów albo gatunku
    zawiera hasło: [{'kind': 'text'|'novel', 'id', 'title', 'anthology'}] według tytułu."""
    field = 'tags' if term.kind == 'tag' else 'genre'
    rows = []
    for pk, title, anthology, value in (Text.objects.exclude(anthology__is_novel=True)
                                        .values_list('pk', 'title', 'anthology__title', field).iterator()):
        if any(term_key(name) == term.key for name in tokens(value)):
            rows.append({'kind': 'text', 'id': pk, 'title': title, 'anthology': anthology or ''})
    for anthology_id, title, value in NovelProfile.objects.values_list('anthology_id', 'anthology__title', field).iterator():
        if any(term_key(name) == term.key for name in tokens(value)):
            rows.append({'kind': 'novel', 'id': anthology_id, 'title': title, 'anthology': ''})
    from core.sort_keys import text_key
    return sorted(rows, key=lambda row: (text_key(row['title']), row['kind'], row['id']))


def clean_name(term, value):
    """Nowa nazwa hasła: jedna nazwa bez przecinka, gatunek do 100 znaków; ta sama nazwa albo inne istniejące hasło –
    błąd (do istniejącego hasła służy scalenie)."""
    name = ' '.join(unicodedata.normalize('NFKC', value or '').split())
    if not name or ',' in name:
        raise ValidationError('Podaj jedną nazwę bez przecinków.')
    if len(name) > (100 if term.kind == 'genre' else 255):
        raise ValidationError('Gatunek może mieć najwyżej 100 znaków.' if term.kind == 'genre' else 'Tag może mieć najwyżej 255 znaków.')
    if name == term.name:
        raise ValidationError('Podaj nazwę inną niż obecna.')
    existing = VocabularyTerm.objects.filter(kind=term.kind, key=term_key(name)).exclude(pk=term.pk).first()
    if existing:
        raise ValidationError(f'Hasło „{existing.name}” już istnieje – aby połączyć te nazwy, użyj scalenia.')
    return name


def rename_plan(term, new_name):
    """Zmiana nazwy hasła na nową (nieistniejącą): te same rekordy co przy scaleniu dostają nową nazwę."""
    name = clean_name(term, new_name)
    field = 'tags' if term.kind == 'tag' else 'genre'
    changes = []
    for model in (Text, NovelProfile):
        for row in model.objects.order_by('pk').values('pk', field):
            before = row[field]
            parts = tokens(before)
            if not any(term_key(item) == term.key for item in parts):
                continue
            after = ', '.join(tokens(', '.join(name if term_key(item) == term.key else item for item in parts)))
            if len(after) > (100 if field == 'genre' else 5000):
                raise ValidationError(f'Rekord {row["pk"]}: nowa nazwa przekroczy limit pola {field}.')
            if before != after:
                changes.append({'model': model._meta.label_lower, 'id': row['pk'], 'field': field, 'before': before, 'after': after})
    data = {'term': [term.pk, term.name], 'name': name, 'changes': changes}
    digest = hashlib.sha256(json.dumps(data, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    return name, changes, digest


def rename_token(term, name, user, digest):
    return signing.dumps({'term': term.pk, 'name': name, 'user': user.pk, 'digest': digest}, salt='vocabulary-rename')


@transaction.atomic
def apply_rename(term_id, new_name, user, token):
    """Nowa nazwa hasła w słowniku i we wszystkich tekstach i powieściach (podgląd musi się zgadzać)."""
    from core.permissions import is_coordinator
    from django.core.exceptions import PermissionDenied
    if not is_coordinator(user):
        raise PermissionDenied
    list(Text.objects.select_for_update().order_by('pk').values_list('pk', flat=True))
    list(NovelProfile.objects.select_for_update().order_by('pk').values_list('pk', flat=True))
    entries = {term.pk: term for term in VocabularyTerm.objects.select_for_update().order_by('pk')}
    term = entries[term_id]
    name, changes, digest = rename_plan(term, new_name)
    try:
        data = signing.loads(token, salt='vocabulary-rename', max_age=3600)
    except signing.BadSignature as exc:
        raise ValidationError('Podgląd wygasł. Wygeneruj go ponownie.') from exc
    if data != {'term': term.pk, 'name': name, 'user': user.pk, 'digest': digest}:
        raise ValidationError('Dane zmieniły się od podglądu. Nic nie zapisano; przygotuj nowy podgląd.')
    for change in changes:
        model = Text if change['model'] == 'texts.text' else NovelProfile
        obj = model.objects.get(pk=change['id'])
        setattr(obj, change['field'], change['after'])
        obj.save(update_fields=[change['field']])
    # Model blokuje zmianę nazwy poza słownikiem (VocabularyTerm.clean) – tu robimy ją razem z rekordami.
    VocabularyTerm.objects.filter(pk=term.pk).update(name=name, key=term_key(name))
    return name, len(changes)


def merge_token(source, target, user, digest):
    return signing.dumps({'source': source.pk, 'target': target.pk, 'user': user.pk, 'digest': digest}, salt='vocabulary-merge')


@transaction.atomic
def apply_merge(source_id, target_id, user, token):
    from core.permissions import is_coordinator
    from django.core.exceptions import PermissionDenied
    if not is_coordinator(user):
        raise PermissionDenied
    # Lock content before dictionary records, consistent with text forms.
    list(Text.objects.select_for_update().order_by('pk').values_list('pk', flat=True))
    list(NovelProfile.objects.select_for_update().order_by('pk').values_list('pk', flat=True))
    entries = {term.pk: term for term in VocabularyTerm.objects.select_for_update().order_by('pk')}
    source, target = entries[source_id], entries[target_id]
    changes, digest = merge_plan(source, target)
    try:
        data = signing.loads(token, salt='vocabulary-merge', max_age=3600)
    except signing.BadSignature as exc:
        raise ValidationError('Podgląd wygasł. Wygeneruj go ponownie.') from exc
    if data != {'source': source.pk, 'target': target.pk, 'user': user.pk, 'digest': digest}:
        raise ValidationError('Dane zmieniły się od podglądu. Nic nie zapisano; przygotuj nowy podgląd.')
    for change in changes:
        model = Text if change['model'] == 'texts.text' else NovelProfile
        obj = model.objects.get(pk=change['id'])
        setattr(obj, change['field'], change['after'])
        obj.save(update_fields=[change['field']])
    # Prawdziwe scalenie: poprzednia nazwa (i jej dawne aliasy) znika ze słownika – bez przekierowań.
    source.aliases.all().delete()
    source.delete()
    return len(changes)


def collapse_aliases(term_model, text_model, novel_model):
    """Jednorazowo (migracja texts 0047): dawne aliasy po scaleniach zamienione w tekstach i powieściach na nazwę
    główną i usunięte ze słownika. Alias, którego zamiana przekroczyłaby limit pola, zostaje (nic nie jest ucinane)."""
    removed = 0
    for alias in term_model.objects.filter(canonical__isnull=False).select_related('canonical').order_by('pk'):
        field = 'tags' if alias.kind == 'tag' else 'genre'
        limit = 100 if field == 'genre' else 5000
        updates = []
        for model in (text_model, novel_model):
            for pk, before in model.objects.order_by('pk').values_list('pk', field):
                parts = tokens(before)
                if not any(term_key(name) == alias.key for name in parts):
                    continue
                after = ', '.join(tokens(', '.join(alias.canonical.name if term_key(name) == alias.key else name
                                                   for name in parts)))
                updates.append((model, pk, after))
        if any(len(after) > limit for _, _, after in updates):
            continue
        for model, pk, after in updates:
            model.objects.filter(pk=pk).update(**{field: after})
        alias.delete()
        removed += 1
    return removed
