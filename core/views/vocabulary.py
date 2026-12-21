from collections import Counter

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError, PermissionDenied
from django.db import IntegrityError, transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods

from core.filtering import positive_id
from core.pagination import paginate_items
from core.table_sorting import DisplayTable
from core.permissions import team_member_required, coordinator_required, is_coordinator
from texts.models import VocabularyTerm, Text, NovelProfile
from texts.catalog_models import term_key
from texts.vocabulary import (tokens, refresh_dictionary, merge_plan, merge_token, apply_merge, term_usages,
                               rename_plan, rename_token, apply_rename)


class TermForm(forms.ModelForm):
    def __init__(self, *args, fixed_kind=None, **kwargs):
        super().__init__(*args, **kwargs)
        if fixed_kind:
            self.fields['kind'].choices = [(fixed_kind, dict(VocabularyTerm.Kind.choices)[fixed_kind])]
            self.fields['kind'].initial = fixed_kind
            self.fields['kind'].widget = forms.HiddenInput()

    class Meta:
        model = VocabularyTerm
        fields = ('kind', 'name')


@never_cache
@login_required
@require_http_methods(['GET', 'POST'])
@team_member_required
def vocabulary_list(request):
    submitted_kind = request.POST.get('kind')
    forms_by_kind = {
        kind: TermForm(request.POST if request.method == 'POST' and submitted_kind == kind else None,
                       fixed_kind=kind, auto_id=f'id_{kind}_%s')
        for kind in ('genre', 'tag')
    }
    form = forms_by_kind.get(submitted_kind)
    error = None
    if request.method == 'POST':
        if not is_coordinator(request.user):
            raise PermissionDenied
        try:
            with transaction.atomic():
                if request.POST.get('action') == 'refresh':
                    count = refresh_dictionary()
                    messages.success(request, f'Dodano brakujące hasła: {count}. Nie zmieniono treści pól.')
                elif form is not None and form.is_valid():
                    form.save()
                    messages.success(request, 'Dodano hasło słownika.')
                else:
                    raise ValidationError('Popraw nazwę i rodzaj hasła.')
            return redirect(request.get_full_path())
        except (ValidationError, IntegrityError) as exc:
            error = ' '.join(exc.messages) if isinstance(exc, ValidationError) else 'Takie hasło już istnieje.'
    counts = Counter()
    # A novel is counted once, its chapters inherit the same metadata.
    for model, query in [(Text, Text.objects.exclude(anthology__is_novel=True)), (NovelProfile, NovelProfile.objects.all())]:
        for tags, genre in query.values_list('tags', 'genre').iterator():
            for kind, value in [('tag', tags), ('genre', genre)]:
                counts.update((kind, term_key(name)) for name in tokens(value))
    query = VocabularyTerm.objects.all()
    sections = []
    for kind, label in [('genre', 'Gatunek'), ('tag', 'Tagi')]:
        q_param, page_param = f'{kind}_q', f'{kind}_page'
        search = request.GET.get(q_param, '').strip()
        terms = query.filter(kind=kind)
        if search:
            terms = terms.filter(name__plcontains=search)
        page = paginate_items(request, DisplayTable(terms.order_by('name', 'pk'), {
            'Nazwa': ('name', lambda term: term.name),
            'Użycia': ('usage', lambda term: counts[(term.kind, term.key)]),
        }), page_param=page_param, size_param=f'{kind}_size', sort_param=f'{kind}_sort', anchor=f'#{kind}-dictionary')
        for term in page:
            term.usage = counts[(term.kind, term.key)]
        preserved = request.GET.copy()
        for key in (q_param, page_param):
            preserved.pop(key, None)
        clear_url = '?' + preserved.urlencode() + f'#{kind}-dictionary'
        sections.append({'kind': kind, 'label': label, 'page': page, 'form': forms_by_kind[kind],
                         'q': search, 'q_param': q_param, 'clear_url': clear_url,
                         'preserved': [(key, value) for key, values in preserved.lists() for value in values]})
    return render(request, 'core/vocabulary/list.html', {'sections': sections, 'error': error,
        'coordinator': is_coordinator(request.user)},
        status=400 if error else 200)


@never_cache
@login_required
@require_GET
@team_member_required
def vocabulary_suggestions(request):
    kind = request.GET.get('kind', '')
    if kind not in dict(VocabularyTerm.Kind.choices):
        return JsonResponse({'results': []})
    search = request.GET.get('q', '').strip()[:255]
    query = VocabularyTerm.objects.filter(kind=kind).select_related('canonical')
    if search:
        query = query.filter(name__plcontains=search)
    names = list(dict.fromkeys((term.canonical or term).name for term in query.order_by('name', 'pk')[:40]))[:12]
    return JsonResponse({'results': names})


MERGE_COLUMNS = {'Tekst / powieść': ('title', lambda change: change['title']),
                 'Przed': ('before', lambda change: change['before']), 'Po': ('after', lambda change: change['after'])}


def _titles(changes):
    """Tytuły tekstów i powieści do tabeli podglądu zmian."""
    titles = {obj.pk: obj.title for obj in Text.objects.filter(pk__in=[c['id'] for c in changes or [] if c['model'] == 'texts.text'])}
    novels = {obj.pk: obj.anthology.title for obj in NovelProfile.objects.select_related('anthology').filter(pk__in=[c['id'] for c in changes or [] if c['model'] == 'texts.novelprofile'])}
    for change in changes or []:
        change['title'] = (titles if change['model'] == 'texts.text' else novels)[change['id']]


@never_cache
@login_required
@require_http_methods(['GET', 'POST'])
@coordinator_required
def vocabulary_merge(request, term_id):
    source = get_object_or_404(VocabularyTerm, pk=term_id)
    target = None
    changes = None
    token = ''
    error = None
    value = request.POST.get('target') if request.method == 'POST' else request.GET.get('target')
    if target_id := positive_id(value):
        target = VocabularyTerm.objects.filter(pk=target_id, kind=source.kind, canonical__isnull=True).exclude(pk=source.pk).first()
    if request.method == 'POST' or target:
        try:
            if not target:
                raise ValidationError('Wybierz nazwę docelową.')
            if request.POST.get('action') == 'apply':
                count = apply_merge(source.pk, target.pk, request.user, request.POST.get('merge_token', ''))
                messages.success(request, f'Scalono „{source.name}” z „{target.name}”: zmieniono {count} rekordów, '
                                          f'a poprzednia nazwa została usunięta ze słownika.')
                return redirect('core:vocabulary_list')
            changes, digest = merge_plan(source, target)
            token = merge_token(source, target, request.user, digest)
        except ValidationError as exc:
            error = ' '.join(exc.messages)
    _titles(changes)
    return render(request, 'core/vocabulary/merge.html', {'source': source, 'target': target, 'changes': changes,
        'change_page': paginate_items(request, DisplayTable(changes, MERGE_COLUMNS) if changes else []) if changes is not None else None,
        'merge_token': token, 'error': error, 'targets': VocabularyTerm.objects.filter(kind=source.kind, canonical__isnull=True).exclude(pk=source.pk)},
        status=400 if error else 200)


@never_cache
@login_required
@require_http_methods(['GET', 'POST'])
@team_member_required
def vocabulary_term(request, term_id):
    """Podgląd hasła: teksty i powieści, które go używają (z linkami); koordynator zmienia tu nazwę na nową –
    z podglądem zmian i zamianą we wszystkich rekordach."""
    term = get_object_or_404(VocabularyTerm, pk=term_id)
    coordinator = is_coordinator(request.user)
    new_name = (request.POST.get('name') if request.method == 'POST' else request.GET.get('name', '')) or ''
    changes, token, error, name = None, '', None, ''
    if request.method == 'POST' or new_name.strip():
        if not coordinator:
            raise PermissionDenied
        try:
            if request.POST.get('action') == 'apply':
                name, count = apply_rename(term.pk, new_name, request.user, request.POST.get('rename_token', ''))
                messages.success(request, f'Zmieniono nazwę „{term.name}” na „{name}” w słowniku i w {count} rekordach.')
                return redirect('core:vocabulary_term', term_id=term.pk)
            name, changes, digest = rename_plan(term, new_name)
            token = rename_token(term, name, request.user, digest)
        except ValidationError as exc:
            error = ' '.join(exc.messages)
    _titles(changes)
    usages = term_usages(term)
    return render(request, 'core/vocabulary/term.html', {
        'term': term, 'usages': usages, 'coordinator': coordinator, 'new_name': name or new_name.strip(),
        'changes': changes, 'rename_token': token, 'error': error,
        'change_page': paginate_items(request, DisplayTable(changes, MERGE_COLUMNS)) if changes else None,
    }, status=400 if error else 200)
