"""Korekta poskładowa na Pulpicie: przydziały „W trakcie” liczą się do „Etapów w toku”, a „Przydzielony” do
„Zarezerwowanych zadań” (bez nowych kategorii) i pojawiają się na listach „Prace w toku” i „Rezerwacje”."""
from datetime import date

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from lxml import html

from core.models import PostLayoutAssignment
from texts.models import Anthology

from .support import PostLayoutTestData

HOME = reverse('core:home')


class PostLayoutDashboardTests(PostLayoutTestData, TestCase):
    def dashboard(self, user=None):
        self.client.force_login(user or self.reader)
        response = self.client.get(HOME)
        doc = html.fromstring(response.content.decode())
        counters = {box.xpath('string(span[1])').strip(): int(box.xpath('string(strong)'))
                    for box in doc.xpath('//div[contains(@class, "dashboard-counter")]')}
        lists = {heading: [int(pk) for pk in doc.xpath(
            f'//section[.//h2[@id="{heading}"]]//li/@data-post-layout-item')]
            for heading in ('active-stages-heading', 'reserved-assignments-heading')}
        return response, doc, counters, lists

    def make(self, **values):
        """Przydział jak PostLayoutTestData.item, z możliwością zmiany osoby, antologii i stron."""
        data = dict(anthology=self.book, proofreader=self.reader, page_from=1, page_to=20,
                    assigned_start=date(2026, 1, 1), created_by=self.manager)
        return PostLayoutAssignment.objects.create(**{**data, **values})

    def in_progress(self, **values):
        return self.make(status='in_progress', assigned_end=date(2026, 1, 2), work_start=date(2026, 1, 2), **values)

    def test_open_assignments_count_as_active_or_reserved(self):
        """Tylko własne, nieusunięte przydziały „W trakcie” i „Przydzielony”; zakończone, historyczne, usunięte
        i cudze nie wchodzą do liczników ani list."""
        working = self.in_progress()
        waiting = self.item()
        self.completed_item()
        deleted = self.item()
        PostLayoutAssignment.objects.filter(pk=deleted.pk).update(deleted_at=timezone.now(), deleted_by=self.manager)
        self.make(proofreader=self.other)
        PostLayoutAssignment.objects.create(anthology=self.book, proofreader=self.reader, historical=True,
                                            status='completed', assigned_start=None)
        _, _, counters, lists = self.dashboard()
        self.assertEqual((counters['Etapy w toku'], counters['Zarezerwowane zadania']), (1, 1))
        self.assertEqual(lists, {'active-stages-heading': [working.pk], 'reserved-assignments-heading': [waiting.pk]})
        _, _, counters, lists = self.dashboard(self.other)
        self.assertEqual((counters['Etapy w toku'], counters['Zarezerwowane zadania']), (0, 1))
        _, _, counters, lists = self.dashboard(self.editor)
        self.assertEqual((counters['Etapy w toku'], counters['Zarezerwowane zadania']), (0, 0))
        self.assertEqual(lists, {'active-stages-heading': [], 'reserved-assignments-heading': []})

    def test_list_item_links_to_assignment_and_shows_pages_and_date(self):
        """Wpis na liście: antologia z linkiem do przydziału na stronie korekty, zakres stron, odznaka i data."""
        waiting = self.item()
        working = self.in_progress(page_from=5, page_to=9)
        _, doc, _, _ = self.dashboard()
        rows = {int(li.get('data-post-layout-item')): li for li in doc.xpath('//li[@data-post-layout-item]')}
        expectations = {waiting: ('Strony 1–20', 'Przypisano 01.01.2026'), working: ('Strony 5–9', 'Od 02.01.2026')}
        for item, (pages, when) in expectations.items():
            with self.subTest(status=item.status):
                row = rows[item.pk]
                self.assertEqual(row.xpath('string(.//a/@href)'), f"{reverse('core:post_layout')}?assignment={item.pk}")
                self.assertEqual(row.xpath('string(.//a/strong)'), 'Antologia poskładowa')
                self.assertEqual(row.xpath('string(.//div)').strip(), pages)
                self.assertEqual(row.xpath('string(.//span[@data-palette="proofreading"])'), 'Korekta poskładowa')
                self.assertEqual(row.xpath('string(.//small)').strip(), when)
        # Strona korekty pokazuje dokładnie wskazany przydział.
        page = self.client.get(f"{reverse('core:post_layout')}?assignment={working.pk}")
        self.assertEqual([item.pk for item in page.context['assignments']], [working.pk])

    def test_status_change_moves_assignment_between_counters(self):
        """Rozpoczęcie przenosi przydział z rezerwacji do pracy w toku, zakończenie zdejmuje go z Pulpitu."""
        item = self.item()
        steps = [(None, (0, 1)), ('in_progress', (1, 0)), ('completed', (0, 0))]
        for status, expected in steps:
            if status:
                item.refresh_from_db()
                self.assertEqual(self.transition(item, status).status_code, 302)
            with self.subTest(status=status or 'assigned'):
                _, _, counters, _ = self.dashboard()
                self.assertEqual((counters['Etapy w toku'], counters['Zarezerwowane zadania']), expected)

    def test_many_assignments_are_listed_without_paging_button(self):
        """Przydziały korekty nie są stronicowane: wszystkie na liście, a „Pokaż kolejne” zależy tylko od etapów."""
        books = [Anthology.objects.create(title=f'Tom {number}') for number in range(7)]
        items = [self.make(anthology=book) for book in books]
        response, doc, counters, lists = self.dashboard()
        self.assertEqual(counters['Zarezerwowane zadania'], 7)
        self.assertEqual(sorted(lists['reserved-assignments-heading']), sorted(item.pk for item in items))
        self.assertEqual(doc.xpath('string(//section[.//h2[@id="reserved-assignments-heading"]]//span[@class="record-counter"])').strip(), '7')
        self.assertNotContains(response, 'data-dashboard-more')
        self.assertNotContains(response, 'Nie masz zarezerwowanych zadań.')
        self.assertContains(response, 'Nie masz rozpoczętych etapów.')
