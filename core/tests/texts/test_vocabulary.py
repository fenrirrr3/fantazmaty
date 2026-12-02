"""Słownik tagów i gatunków: scalanie haseł, uprawnienia i podpowiedzi oraz
strona słownika z dwiema niezależnymi kolumnami."""
from urllib.parse import parse_qs, urlsplit

from django.core.exceptions import PermissionDenied, ValidationError
from django.test import TestCase
from django.urls import reverse
from lxml import html

from fantazmaty.testing import create_member, create_superuser
from texts.models import Text, VocabularyTerm
from texts.vocabulary import apply_merge, canonicalize, merge_plan, merge_token


class VocabularyMergeTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = create_superuser('dictionary-admin')
        cls.member = create_member('dictionary-reader', 'Recenzent')
        cls.source = VocabularyTerm.objects.create(kind='tag', name='sf')
        cls.target = VocabularyTerm.objects.create(kind='tag', name='science fiction')
        cls.story = Text.objects.create(title='Kosmos', length=10, tags='sf, magia, science fiction',
                                        genre='fantasy')

    def setUp(self):
        self.client.force_login(self.admin)

    def plan(self):
        changes, digest = merge_plan(self.source, self.target)
        return changes, merge_token(self.source, self.target, self.admin, digest)

    def test_preview_then_merge_rewrites_texts_and_removes_previous_name(self):
        """Prawdziwe scalenie: teksty dostają nazwę docelową (bez powtórzeń, pozostałe tagi zostają), a poprzednia
        nazwa znika ze słownika – nowe wpisanie jej nie jest już przekierowywane."""
        changes, token = self.plan()
        self.assertEqual(changes[0]['after'], 'science fiction, magia')
        self.story.refresh_from_db()
        self.assertEqual(self.story.tags, 'sf, magia, science fiction')
        self.assertEqual(apply_merge(self.source.pk, self.target.pk, self.admin, token), 1)
        self.story.refresh_from_db()
        self.assertEqual(self.story.genre, 'fantasy')
        self.assertEqual(self.story.tags, 'science fiction, magia')
        self.assertFalse(VocabularyTerm.objects.filter(pk=self.source.pk).exists())
        self.assertEqual(list(VocabularyTerm.objects.filter(kind='tag').values_list('name', flat=True)), ['science fiction'])
        self.assertEqual(canonicalize('SF, science fiction', 'tag'), 'SF, science fiction')

    def test_genre_merge_changes_every_text_and_novel(self):
        """Przykład z praktyki: „postapo” scalone z „fantastyka postapokaliptyczna” zmienia gatunek we wszystkich
        tekstach i powieściach (także zapisany inną wielkością liter), nie rusza innych i usuwa „postapo”."""
        from texts.models import Anthology
        source = VocabularyTerm.objects.create(kind='genre', name='postapo')
        target = VocabularyTerm.objects.create(kind='genre', name='fantastyka postapokaliptyczna')
        first = Text.objects.create(title='Pustkowie', length=10, genre='postapo')
        second = Text.objects.create(title='Schron', length=10, genre='horror, Postapo')
        other = Text.objects.create(title='Las', length=10, genre='horror')
        novel = Anthology.objects.create(title='Powieść po końcu', is_novel=True).novel
        novel.genre = 'postapo'
        novel.save()
        changes, digest = merge_plan(source, target)
        self.assertEqual(len(changes), 3)
        apply_merge(source.pk, target.pk, self.admin, merge_token(source, target, self.admin, digest))
        values = {obj.title: obj.genre for obj in Text.objects.filter(pk__in=[first.pk, second.pk, other.pk])}
        self.assertEqual(values, {'Pustkowie': 'fantastyka postapokaliptyczna',
                                  'Schron': 'horror, fantastyka postapokaliptyczna', 'Las': 'horror'})
        novel.refresh_from_db()
        self.assertEqual(novel.genre, 'fantastyka postapokaliptyczna')
        self.assertFalse(VocabularyTerm.objects.filter(kind='genre', name='postapo').exists())

    def test_stale_preview_and_invalid_target_are_atomic(self):
        _, token = self.plan()
        self.story.tags = 'sf, nowy'
        self.story.save(update_fields=['tags'])
        with self.assertRaises(ValidationError):
            apply_merge(self.source.pk, self.target.pk, self.admin, token)
        self.assertTrue(VocabularyTerm.objects.filter(pk=self.source.pk, canonical__isnull=True).exists())
        genre = VocabularyTerm.objects.create(kind='genre', name='fantasy')
        with self.assertRaises(ValidationError):
            merge_plan(self.source, genre)

    def test_genre_overflow_does_not_mutate_any_record(self):
        source = VocabularyTerm.objects.create(kind='genre', name='sf')
        target = VocabularyTerm.objects.create(kind='genre', name='x' * 100)
        self.story.genre = 'sf, horror'
        self.story.save(update_fields=['genre'])
        with self.assertRaises(ValidationError):
            merge_plan(source, target)
        self.story.refresh_from_db()
        self.assertEqual(self.story.genre, 'sf, horror')

    def test_vocabulary_pages_permissions_and_suggestions(self):
        self.assertEqual(self.client.get(reverse('core:vocabulary_list')).status_code, 200)
        url = reverse('core:vocabulary_merge', args=[self.source.pk])
        response = self.client.get(url, {'target': self.target.pk})
        self.assertContains(response, 'Kosmos')
        self.assertContains(response, 'Zatwierdź scalenie')
        self.assertEqual(response.context['change_page'].sort_columns,
                         {'Tekst / powieść': 'title', 'Przed': 'before', 'Po': 'after'})
        self.client.force_login(self.member)
        self.assertEqual(self.client.get(url).status_code, 403)
        response = self.client.post(reverse('core:vocabulary_list'), {'kind': 'tag', 'name': 'test'})
        self.assertEqual(response.status_code, 403)
        response = self.client.get(reverse('core:vocabulary_suggestions'), {'kind': 'tag', 'q': 'science'})
        self.assertEqual(response.json()['results'], ['science fiction'])


    def test_merge_page_applies_previewed_change_and_removes_old_aliases(self):
        """Strona scalania: zły token i brak celu odrzucone; po zatwierdzeniu nazwa źródłowa i jej dawne aliasy znikają,
        a komunikat mówi o usunięciu. Nazwa usunięta nie może być już celem."""
        alias = VocabularyTerm.objects.create(kind='tag', name='s-f', canonical=self.source)
        self.story.tags = 's-f, magia'
        self.story.save(update_fields=['tags'])
        url = reverse('core:vocabulary_merge', args=[self.source.pk])
        page = self.client.get(url, {'target': self.target.pk})
        self.assertContains(page, 'zostanie usunięte ze słownika')
        token = page.context['merge_token']
        response = self.client.post(url, {'target': self.target.pk, 'action': 'apply', 'merge_token': 'zły'})
        self.assertContains(response, 'Podgląd wygasł', status_code=400)
        self.assertContains(self.client.post(url, {'action': 'apply'}), 'Wybierz nazwę docelową', status_code=400)
        response = self.client.post(url, {'target': self.target.pk, 'action': 'apply', 'merge_token': token},
                                    follow=True)
        self.assertRedirects(response, reverse('core:vocabulary_list'))
        self.assertContains(response, 'Scalono „sf” z „science fiction”: zmieniono 1 rekordów')
        self.assertFalse(VocabularyTerm.objects.filter(pk__in=[alias.pk, self.source.pk]).exists())
        self.story.refresh_from_db()
        self.assertEqual(self.story.tags, 'science fiction, magia')
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_only_coordinator_applies_merge(self):
        _, token = self.plan()
        with self.assertRaises(PermissionDenied):
            apply_merge(self.source.pk, self.target.pk, self.member, token)
        self.assertTrue(VocabularyTerm.objects.filter(pk=self.source.pk).exists())

    def test_canonicalize_registers_new_terms_and_enforces_limits(self):
        self.assertEqual(canonicalize(' nowe   hasło ', 'tag'), 'nowe hasło')
        self.assertFalse(VocabularyTerm.objects.filter(name='nowe hasło').exists())
        self.assertEqual(canonicalize('nowe hasło', 'tag', register=True), 'nowe hasło')
        self.assertTrue(VocabularyTerm.objects.filter(kind='tag', name='nowe hasło').exists())
        for value, kind in (('a' * 256, 'tag'), ('g' * 101, 'genre'), ('x' * 60 + ', ' + 'y' * 60, 'genre')):
            with self.subTest(kind=kind, length=len(value)), self.assertRaises(ValidationError):
                canonicalize(value, kind, register=True)
        self.assertFalse(VocabularyTerm.objects.filter(name__in=['a' * 256, 'g' * 101]).exists())

    def test_rejected_value_registers_none_of_its_terms(self):
        # Walidacja całej wartości poprzedza zapis: odrzucone pole nie zostawia
        # w słowniku haseł, które stały przed zbyt długim lub przekroczyły limit sumy.
        for value, kind in (('poprawne, ' + 'a' * 256, 'tag'), ('x' * 60 + ', ' + 'y' * 60, 'genre')):
            with self.subTest(kind=kind), self.assertRaises(ValidationError):
                canonicalize(value, kind, register=True)
        self.assertFalse(VocabularyTerm.objects.filter(name__in=['poprawne', 'x' * 60, 'y' * 60]).exists())

    def test_refresh_adds_missing_terms_without_changing_records(self):
        from texts.models import Anthology
        novel = Anthology.objects.create(title='Powieść słownikowa', is_novel=True).novel
        novel.tags = 'smoki'
        novel.save()
        url = reverse('core:vocabulary_list')
        response = self.client.post(url, {'action': 'refresh'}, follow=True)
        self.assertContains(response, 'Dodano brakujące hasła: 3.')
        self.assertEqual(set(VocabularyTerm.objects.filter(kind='tag').values_list('name', flat=True)),
                         {'sf', 'science fiction', 'magia', 'smoki'})
        self.assertEqual(list(VocabularyTerm.objects.filter(kind='genre').values_list('name', flat=True)), ['fantasy'])
        self.story.refresh_from_db()
        self.assertEqual(self.story.tags, 'sf, magia, science fiction')
        self.assertContains(self.client.post(url, {'action': 'refresh'}, follow=True), 'Dodano brakujące hasła: 0.')


class VocabularyPageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = create_superuser('dictionary58')
        for kind in ('genre', 'tag'):
            for i in range(61):
                VocabularyTerm.objects.create(kind=kind, name=f'{kind} {i:02}')

    def setUp(self):
        self.client.force_login(self.admin)
        self.url = reverse('core:vocabulary_list')

    def test_pages_sorting_and_sizes_are_independent_and_preserved(self):
        response = self.client.get(self.url, {'genre_page': 2, 'genre_size': 25, 'genre_sort': '-name',
                                              'tag_page': 2, 'tag_size': 50, 'tag_sort': 'name'})
        self.assertEqual(response.status_code, 200)
        genre, tag = response.context['sections']
        self.assertEqual((genre['page'].number, tag['page'].number), (2, 2))
        self.assertEqual((genre['page'][0].name, tag['page'][0].name), ('genre 35', 'tag 50'))
        params = parse_qs(urlsplit(genre['page'].first_url).query)
        self.assertEqual(params['tag_page'], ['2'])
        self.assertEqual(params['tag_sort'], ['name'])
        doc = html.fromstring(response.content)
        self.assertEqual(doc.xpath('//nav[@data-sort-config]/@data-sort-param'), ['genre_sort', 'tag_sort'])
        self.assertFalse(doc.xpath('//form//form'))
        response = self.client.get(self.url)
        self.assertEqual([s['page'].paginator.per_page for s in response.context['sections']], [25, 50])

    def test_search_and_clear_do_not_reset_other_column(self):
        response = self.client.get(self.url, {'genre_q': 'genre 00', 'tag_q': 'tag 1', 'tag_page': 1})
        genre, tag = response.context['sections']
        self.assertEqual(genre['page'].paginator.count, 1)
        self.assertEqual(tag['page'].paginator.count, 10)
        params = parse_qs(urlsplit(genre['clear_url']).query)
        self.assertEqual(params['tag_q'], ['tag 1'])
        self.assertNotIn('genre_q', params)
        self.assertIn(('tag_q', 'tag 1'), genre['preserved'])

    def test_separate_add_forms_above_tables_save_kind_and_keep_errors_in_correct_column(self):
        doc = html.fromstring(self.client.get(self.url).content)
        self.assertEqual(doc.xpath('//input[@name="kind"]/@value'), ['genre', 'tag'])
        for section in doc.xpath('//section[contains(@class,"vocabulary-column")]'):
            add = section.xpath('.//div[contains(@class,"vocabulary-add")]')[0]
            table = section.xpath('.//table')[0]
            self.assertLess(list(section.iter()).index(add), list(section.iter()).index(table))
        for kind in ('genre', 'tag'):
            self.assertEqual(self.client.post(self.url, {'kind': kind, 'name': 'Nowe hasło'}).status_code, 302)
        self.assertEqual(VocabularyTerm.objects.filter(name='Nowe hasło').count(), 2)
        response = self.client.post(self.url, {'kind': 'genre', 'name': ''})
        self.assertEqual(response.status_code, 400)
        self.assertTrue(response.context['sections'][0]['form'].errors)
        self.assertFalse(response.context['sections'][1]['form'].errors)


class CollapseAliasesTests(TestCase):
    """Migracja texts 0047: dawne aliasy zamienione w tekstach na nazwę główną i usunięte; zbyt długi wynik – zostaje."""

    def test_old_aliases_are_rewritten_and_removed(self):
        from texts.models import Anthology, NovelProfile
        from texts.vocabulary import collapse_aliases
        target = VocabularyTerm.objects.create(kind='tag', name='science fiction')
        alias = VocabularyTerm.objects.create(kind='tag', name='sf', canonical=target)
        genre = VocabularyTerm.objects.create(kind='genre', name='g' * 95)
        long_alias = VocabularyTerm.objects.create(kind='genre', name='krótki', canonical=genre)
        story = Text.objects.create(title='Kosmos', length=10, tags='SF, magia, science fiction', genre='krótki, horror')
        novel = Anthology.objects.create(title='Powieść aliasów', is_novel=True).novel
        novel.tags = 'sf'
        novel.save()
        self.assertEqual(collapse_aliases(VocabularyTerm, Text, NovelProfile), 1)
        story.refresh_from_db()
        novel.refresh_from_db()
        self.assertEqual((story.tags, novel.tags), ('science fiction, magia', 'science fiction'))
        self.assertFalse(VocabularyTerm.objects.filter(pk=alias.pk).exists())
        # Zamiana „krótki” na 95-znakowy gatunek przekroczyłaby limit 100 znaków – alias i tekst bez zmian.
        self.assertEqual(story.genre, 'krótki, horror')
        self.assertTrue(VocabularyTerm.objects.filter(pk=long_alias.pk).exists())


class VocabularyTermPageTests(TestCase):
    """Strona hasła: teksty i powieści z hasłem (z linkami) dla zespołu; zmiana nazwy na nową przez koordynatora
    – z podglądem, zamianą we wszystkich rekordach i bez scalania z istniejącym hasłem."""

    @classmethod
    def setUpTestData(cls):
        from texts.models import Anthology
        cls.admin = create_superuser('term-admin')
        cls.member = create_member('term-reader', 'Recenzent')
        cls.term = VocabularyTerm.objects.create(kind='genre', name='postapo')
        cls.other = VocabularyTerm.objects.create(kind='genre', name='horror')
        cls.tag = VocabularyTerm.objects.create(kind='tag', name='postapo')
        cls.book = Anthology.objects.create(title='Po końcu')
        cls.first = Text.objects.create(title='Schron', length=10, genre='horror, Postapo', anthology=cls.book)
        cls.second = Text.objects.create(title='Pustkowie', length=10, genre='postapo')
        cls.unrelated = Text.objects.create(title='Las', length=10, genre='horror', tags='postapo')
        cls.novel = Anthology.objects.create(title='Powieść po końcu', is_novel=True).novel
        cls.novel.genre = 'postapo'
        cls.novel.save()
        cls.chapter = Text.objects.create(title='Rozdział 1', length=10, genre='postapo', anthology=cls.novel.anthology,
                                          chapter_number=1)
        cls.url = reverse('core:vocabulary_term', args=[cls.term.pk])

    def test_page_lists_linked_texts_and_novels_using_the_term(self):
        """Lista: teksty z hasłem (w dowolnej wielkości liter) z antologią i linkiem do tekstu, powieść z linkiem do
        panelu powieści; bez tekstów z hasłem innego rodzaju i bez rozdziałów powieści. Widzi ją każdy z zespołu,
        formularz zmiany nazwy – tylko koordynator. Nazwa na liście słownika prowadzi do tej strony."""
        self.client.force_login(self.member)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        doc = html.fromstring(response.content.decode())
        links = [(a.text_content(), a.get('href')) for a in doc.xpath('//ul[@data-term-usages]//a')]
        self.assertEqual(links, [('Powieść po końcu', reverse('core:novel_detail', args=[self.novel.anthology_id])),
                                 ('Pustkowie', reverse('core:assigned_text_detail', args=[self.second.pk])),
                                 ('Schron', reverse('core:assigned_text_detail', args=[self.first.pk]))])
        self.assertIn('– Po końcu', doc.xpath('string(//ul[@data-term-usages])'))
        self.assertEqual(doc.xpath('//form[@data-rename-form]'), [])
        self.assertEqual(self.client.get(self.url, {'name': 'x'}).status_code, 403)
        self.assertEqual(self.client.post(self.url, {'name': 'x', 'action': 'apply'}).status_code, 403)
        listing = html.fromstring(self.client.get(reverse('core:vocabulary_list')).content.decode())
        self.assertIn(self.url, listing.xpath('//table[@id="genre-dictionary-table"]//a/@href'))
        empty = self.client.get(reverse('core:vocabulary_term', args=[self.other.pk]))
        self.assertEqual([a.text_content() for a in html.fromstring(empty.content.decode()).xpath('//ul[@data-term-usages]//a')],
                         ['Las', 'Schron'])

    def test_rename_to_new_name_rewrites_all_records_after_preview(self):
        """Zmiana „postapo” na nową nazwę: podgląd pokazuje rekordy przed i po (także rozdział i powieść), zatwierdzenie
        zamienia hasło wszędzie i w słowniku; tag o tej samej nazwie i inne gatunki zostają."""
        self.client.force_login(self.admin)
        preview = self.client.get(self.url, {'name': '  fantastyka   postapokaliptyczna '})
        self.assertEqual(preview.status_code, 200)
        self.assertEqual(len(preview.context['changes']), 4)
        self.assertContains(preview, '„postapo” → „fantastyka postapokaliptyczna”')
        token = preview.context['rename_token']
        response = self.client.post(self.url, {'action': 'apply', 'name': 'fantastyka postapokaliptyczna',
                                               'rename_token': token}, follow=True)
        self.assertRedirects(response, self.url)
        self.assertContains(response, 'Zmieniono nazwę „postapo” na „fantastyka postapokaliptyczna” w słowniku i w 4 rekordach.')
        values = dict(Text.objects.values_list('title', 'genre'))
        self.assertEqual(values, {'Schron': 'horror, fantastyka postapokaliptyczna', 'Pustkowie': 'fantastyka postapokaliptyczna',
                                  'Las': 'horror', 'Rozdział 1': 'fantastyka postapokaliptyczna'})
        self.novel.refresh_from_db()
        self.assertEqual(self.novel.genre, 'fantastyka postapokaliptyczna')
        self.term.refresh_from_db()
        self.assertEqual(self.term.name, 'fantastyka postapokaliptyczna')
        self.assertEqual(Text.objects.get(title='Las').tags, 'postapo')
        self.assertEqual(VocabularyTerm.objects.get(pk=self.tag.pk).name, 'postapo')
        self.assertEqual(canonicalize('Fantastyka postapokaliptyczna', 'genre'), 'fantastyka postapokaliptyczna')

    def test_case_only_rename_and_refused_names(self):
        """Zmiana samej wielkości liter jest dozwolona; ta sama nazwa, pusta, z przecinkiem, za długi gatunek
        i nazwa istniejącego hasła – odmowa (dla istniejącego – wskazanie scalenia), nic nie zmienione."""
        from texts.vocabulary import apply_rename, rename_plan, rename_token
        self.client.force_login(self.admin)
        cases = {'postapo': 'inną niż obecna', '   ': 'jedną nazwę', 'a, b': 'bez przecinków', 'g' * 101: '100 znaków',
                 'HORROR': 'Hasło „horror” już istnieje – aby połączyć te nazwy, użyj scalenia.'}
        for name, message in cases.items():
            with self.subTest(name=name[:10]):
                response = self.client.get(self.url, {'name': name}) if name.strip() else self.client.post(self.url, {'name': name})
                self.assertContains(response, message, status_code=400)
        self.assertEqual(Text.objects.get(title='Pustkowie').genre, 'postapo')
        name, changes, digest = rename_plan(self.term, 'Postapo')
        # „horror, Postapo” ma już tę pisownię – zmieniają się tylko pozostałe rekordy.
        self.assertEqual(sorted(change['before'] for change in changes), ['postapo', 'postapo', 'postapo'])
        self.assertEqual(apply_rename(self.term.pk, 'Postapo', self.admin, rename_token(self.term, name, self.admin, digest)),
                         ('Postapo', 3))
        self.assertEqual(Text.objects.get(title='Pustkowie').genre, 'Postapo')

    def test_stale_or_foreign_preview_is_rejected(self):
        """Zmiana rekordów po podglądzie, zły token albo inny użytkownik – nic nie zapisane; tylko koordynator."""
        from django.core.exceptions import PermissionDenied as Denied
        from texts.vocabulary import apply_rename, rename_plan, rename_token
        name, _, digest = rename_plan(self.term, 'apokalipsa')
        token = rename_token(self.term, name, self.admin, digest)
        Text.objects.filter(pk=self.second.pk).update(genre='postapo, horror')
        with self.assertRaisesMessage(ValidationError, 'Dane zmieniły się od podglądu'):
            apply_rename(self.term.pk, 'apokalipsa', self.admin, token)
        with self.assertRaisesMessage(ValidationError, 'Podgląd wygasł'):
            apply_rename(self.term.pk, 'apokalipsa', self.admin, 'zły')
        with self.assertRaises(Denied):
            apply_rename(self.term.pk, 'apokalipsa', self.member, token)
        self.term.refresh_from_db()
        self.assertEqual(self.term.name, 'postapo')
