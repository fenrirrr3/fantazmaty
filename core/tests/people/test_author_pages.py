"""Strony autorów: filtry listy (umowa, kontakt, antologie, wyszukiwanie), profil autora i notatki superusera."""
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from authors.models import Author, AuthorNote
from fantazmaty.testing import create_member, create_superuser
from texts.models import Anthology, Extract, Review, Text
from workflow.models import WorkflowStage


class AuthorPagesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = create_superuser('authors-admin')
        cls.coordinator = create_member('authors-coord', 'Koordynator redakcji')
        cls.member = create_member('authors-member', 'Redaktor')
        cls.first_book = Anthology.objects.create(title='Pierwsza')
        cls.second_book = Anthology.objects.create(title='Druga')
        cls.signed = Author.objects.create(first_name='Anna', last_name='Umowna', email='signed@example.test',
                                           has_contract=True)
        cls.contact = Author.objects.create(first_name='Bartosz', last_name='Kontaktowy', pseudonym='Bart',
                                            email='contact@example.test', contact=True)
        cls.unpublished = Author.objects.create(first_name='Celina', last_name='Bez', email='none@example.test')
        for author, book in ((cls.signed, cls.first_book), (cls.contact, cls.second_book)):
            Text.objects.create(title=f'Tekst {author.last_name}', anthology=book, length=10).authors.add(author)

    def listed(self, **params):
        response = self.client.get(reverse('core:author_list'), params)
        self.assertEqual(response.status_code, 200)
        return [row['pk'] for row in response.context['authors']]

    def test_list_filters_combine_and_ignore_invalid_values(self):
        self.client.force_login(self.coordinator)
        both = [self.contact.pk, self.signed.pk]
        self.assertEqual(self.listed(), both)
        self.assertEqual(self.listed(contract='yes'), [self.signed.pk])
        self.assertEqual(self.listed(contract='no', contact='yes'), [self.contact.pk])
        self.assertEqual(self.listed(contract='maybe', contact=' '), both)
        self.assertEqual(self.listed(anthology=[str(self.first_book.pk), 'abc', '0', '9' * 20]), [self.signed.pk])
        self.assertEqual(self.listed(q='anna umowna'), [self.signed.pk])
        self.assertEqual(self.listed(q='contact@'), [self.contact.pk])
        rows = self.client.get(reverse('core:author_list')).context['authors']
        self.assertEqual({row['display_name']: [a['title'] for a in row['participating_anthologies']]
                          for row in rows}, {'Anna Umowna': ['Pierwsza'], 'Bart': ['Druga']})
        self.client.force_login(self.member)
        self.assertEqual(self.client.get(reverse('core:author_list')).status_code, 403)

    def test_list_keeps_only_authors_of_accepted_or_published_texts(self):
        """Bez przyjętego tekstu (same zgłoszenia, tekst wycofany, porzucona antologia) autora nie ma na liście,
        także po dawnym adresie z odznaczonym filtrem „Przyjęci”."""
        def author_of(name, **book):
            author = Author.objects.create(first_name='Test', last_name=name, email=f'{name}@example.test')
            text = Text.objects.create(title=name, length=5, anthology=Anthology.objects.create(title=name, **book))
            text.authors.add(author)
            return author, text
        published, _ = author_of('Wydany', status=Anthology.Status.READY)
        author_of('Porzucony', status=Anthology.Status.ABANDONED)
        _, withdrawn = author_of('Wycofany')
        withdrawn.workflow_stages.all().delete()
        WorkflowStage.objects.create(text=withdrawn, stage_type='withdrawn', is_current=True, is_released=True)
        Review.objects.create(title='Zgłoszenie', anthology=self.first_book, author=self.unpublished, length=5,
                              author_first_name='Celina', author_last_name='Bez', email='none@example.test',
                              genre='fantasy', status='rejected')
        self.client.force_login(self.coordinator)
        for params in ({}, {'accepted': '0'}):
            with self.subTest(params):
                self.assertEqual(set(self.listed(**params)), {self.signed.pk, self.contact.pk, published.pk})

    def test_extract_authors_show_their_volumes(self):
        """Regresja: autorzy miniatur z rejestru Ekstraktów mieli „Brak przypisanych antologii”."""
        one = Anthology.objects.create(title='Ekstrakty', is_extracts=True)
        two = Anthology.objects.create(title='Ekstrakty 2', is_extracts=True)
        three = Anthology.objects.create(title='Ekstrakty 3', is_extracts=True)
        Anthology.objects.create(title='Ekstrakty 4', is_extracts=True, status=Anthology.Status.ABANDONED)
        cases = {
            # autor: ([(nazwa w rejestrze, przyjęte; '' = odrzucone, None = bez decyzji)], antologie w kolumnie)
            'Pierwszytom': ([('Ekstrakty 1', 'A')], ['Ekstrakty']),
            'Obatomy': ([('ekstrakty, tom II', 'A'), ('Ekstrakty', 'A')], ['Ekstrakty', 'Ekstrakty 2']),
            'Beztomu': ([('Ekstrakty 2026', 'A')], ['Ekstrakty 2026']),
            'Bezdecyzji': ([('Ekstrakty 3', None)], ['Ekstrakty 3']),
            'Odrzucony': ([('Ekstrakty 2', '')], []),
            'Porzucony': ([('Ekstrakty 4', 'A')], []),
        }
        authors = {}
        for name, (entries, _) in cases.items():
            authors[name] = Author.objects.create(first_name='Ex', last_name=name, email=f'{name}@example.test')
            for volume, accepted in entries:
                Extract.objects.create(author=authors[name], full_name=name, email=f'{name}@example.test', title='A',
                                       recruitment=volume, accepted_titles=accepted or '',
                                       rejected_titles='A' if accepted == '' else '')
        # Zwykła antologia i tom Ekstraktów razem, alfabetycznie.
        Extract.objects.create(author=self.signed, full_name='Anna', email='signed@example.test', title='A',
                               recruitment='Ekstrakty 2', accepted_titles='A')
        self.client.force_login(self.coordinator)
        rows = self.client.get(reverse('core:author_list')).context['authors']
        shown = {row['pk']: [book['title'] for book in row['participating_anthologies']] for row in rows}
        for name, (_, books) in cases.items():
            with self.subTest(name):
                self.assertEqual(shown.get(authors[name].pk, []), books)
                profile = self.client.get(reverse('core:author_detail', args=[authors[name].pk]))
                self.assertEqual(profile.context['author_summary']['anthologies'], len(books))
                self.assertEqual([(row['title'], row['anthology']['title']) for row in profile.context['texts']],
                                 [('A', book) for book in books])
                self.assertEqual({row['kind'] for row in profile.context['texts']},
                                 {'Ekstrakt – bez decyzji' if name == 'Bezdecyzji' else 'Ekstrakt'} if books else set())
        self.assertEqual(shown[self.signed.pk], ['Ekstrakty 2', 'Pierwsza'])
        both, second = authors['Obatomy'].pk, [authors['Obatomy'].pk, self.signed.pk]
        filters = {
            # Bez „Odrzucony” i „Porzucony”.
            'wszyscy': ({}, {self.signed.pk, self.contact.pk, both, authors['Pierwszytom'].pk, authors['Beztomu'].pk,
                             authors['Bezdecyzji'].pk}),
            'tom 1': ({'anthology': one.pk}, {both, authors['Pierwszytom'].pk}),
            'tom 2': ({'anthology': two.pk}, set(second)),
            'tom 3 bez decyzji': ({'anthology': three.pk}, {authors['Bezdecyzji'].pk}),
        }
        for label, (params, expected) in filters.items():
            with self.subTest(label):
                found = self.listed(**params)
                self.assertEqual((len(found), set(found)), (len(expected), expected))

    def test_novels_count_as_a_whole_without_chapters(self):
        """Powieść to jedna pozycja z autorami z danych powieści: na liście, w filtrach i na profilu; rozdziały są pomijane."""
        def novel(title, author, chapters=(), **data):
            book = Anthology.objects.create(title=title, is_novel=True, **data)
            book.novel.genre = 'fantasy'
            book.novel.save()
            book.novel.authors.add(author)
            for number, length in enumerate(chapters, 1):
                Text.objects.create(anthology=book, chapter_number=number, length=length).authors.add(author)
            return book
        long = novel('Długa powieść', self.unpublished, (100, 250))
        novel('Bez rozdziałów', self.unpublished)
        novel('Porzucona powieść', self.unpublished, (5,), status=Anthology.Status.ABANDONED)
        # Autor zapisany tylko przy rozdziale (stara kopia) nie jest autorem powieści.
        Text.objects.filter(anthology=long).first().authors.add(self.signed)
        self.client.force_login(self.coordinator)
        rows = self.client.get(reverse('core:author_list')).context['authors']
        shown = {row['pk']: [book['title'] for book in row['participating_anthologies']] for row in rows}
        self.assertEqual(shown, {self.unpublished.pk: ['Bez rozdziałów', 'Długa powieść'], self.signed.pk: ['Pierwsza'],
                                 self.contact.pk: ['Druga']})
        self.assertEqual(self.listed(anthology=long.pk), [self.unpublished.pk])
        page = self.client.get(reverse('core:author_detail', args=[self.unpublished.pk]))
        self.assertEqual([(row['title'], row['length'], row['genre'], row['kind']) for row in page.context['texts']],
                         [('Bez rozdziałów', None, 'fantasy', 'Powieść'), ('Długa powieść', 350, 'fantasy', 'Powieść')])
        self.assertContains(page, reverse('core:novel_detail', args=[long.pk]))
        self.assertEqual((page.context['author_summary']['texts'], page.context['author_summary']['anthologies']), (2, 2))

    def test_profile_shows_texts_and_note_history_but_only_superuser_adds_notes(self):
        AuthorNote.objects.create(author=self.signed, created_by=self.admin, content='Zachowana notatka')
        AuthorNote.objects.create(author=self.signed, content='Notatka bez autora')
        self.client.force_login(self.coordinator)
        page = self.client.get(reverse('core:author_detail', args=[self.signed.pk]))
        self.assertEqual([t['title'] for t in page.context['texts']], ['Tekst Umowna'])
        self.assertEqual([(n['content'], n['created_by'] is None) for n in page.context['author']['note_history']],
                         [('Notatka bez autora', True), ('Zachowana notatka', False)])
        self.assertFalse(page.context['can_manage_author_notes'])
        url = reverse('core:add_author_note', args=[self.signed.pk])
        self.assertEqual(self.client.post(url, {'content': 'Próba'}).status_code, 403)
        self.assertEqual(self.client.get(reverse('core:author_detail', args=[99999])).status_code, 404)

    def test_superuser_adds_note_and_empty_note_is_rejected(self):
        self.client.force_login(self.admin)
        url = reverse('core:add_author_note', args=[self.signed.pk])
        page = self.client.post(url, {'content': '   '})
        self.assertEqual(page.status_code, 400)
        self.assertIn('Wpisz treść', str(page.context['author_note_form'].errors))
        response = self.client.post(url, {'content': ' Nowa notatka '})
        self.assertRedirects(response, reverse('core:author_detail', args=[self.signed.pk]))
        note = AuthorNote.objects.get()
        self.assertEqual((note.content, note.created_by), ('Nowa notatka', self.admin))
        self.assertEqual(self.client.post(reverse('core:add_author_note', args=[99999]), {'content': 'X'}).status_code,
                         404)

    def test_profile_lists_accepted_and_rejected_reviews_without_widening_access(self):
        """Profil pokazuje odrzucone zgłoszenia niepowiązane z autorem (dopasowane po e-mailu) z etykietą statusu;
        zgłoszenie innego autora o tym samym e-mailu i ukryte odrzucenie (czarna lista) nie trafiają do koordynatora."""
        def review(title, **values):
            data = dict(anthology=self.first_book, title=title, author_first_name='Anna', author_last_name='Umowna',
                        email='SIGNED@example.test', genre='fantasy', length=10, decision_at=timezone.localdate())
            return Review.objects.create(**{**data, **values})
        review('Przyjęte', author=self.signed, status=Review.Status.ACCEPTED)
        review('Odrzucone', status=Review.Status.REJECTED)
        review('Cudze', author=self.contact, status=Review.Status.REJECTED)
        review('Ukryte', status=Review.Status.REJECTED, is_hidden=True)
        review('Bieżące')
        expected = {self.coordinator: ['Odrzucone', 'Przyjęte'], self.admin: ['Odrzucone', 'Przyjęte', 'Ukryte']}
        for user, titles in expected.items():
            with self.subTest(user=user.username):
                self.client.force_login(user)
                page = self.client.get(reverse('core:author_detail', args=[self.signed.pk]))
                self.assertEqual(sorted(r.title for r in page.context['historical_reviews']), titles)
                self.assertContains(page, '<span class="stage-status withdrawn">Odrzucony</span>', html=True)
                self.assertEqual(page.context['author_summary']['rejected'], len(titles) - 1)
        self.client.force_login(self.member)
        self.assertEqual(self.client.get(reverse('core:author_detail', args=[self.signed.pk])).status_code, 403)
