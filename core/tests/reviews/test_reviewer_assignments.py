"""Przydziały recenzentów: przypisanie, rezygnacja, zwolnienie miejsca przez koordynatora, opinie i zaległe recenzje."""
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.urls import reverse
from django.utils import timezone

from django.contrib.messages import get_messages

from core.forms import ReviewerOpinionForm
from core.permissions import can_self_assign_reviews
from core.selectors.review_detail import review_assignment_data
from core.selectors.reports import overdue_review_rows
from core.services.reviews import (
    assign_reviewer,
    release_reviewer_slot,
    save_review_content_warnings,
    save_reviewer_opinion,
    unassign_reviewer,
    unblock_review_reading,
    ReviewOwnSubmission,
    ReviewReadingBlocked,
)
from authors.models import Author
from fantazmaty.testing import create_member, edit_token
from people.models import Person, Vacation
from texts.models import Review, ReviewAssignment, ReviewOpinion, Text

from .support import ReviewFixtures


class ReviewerAssignmentTests(ReviewFixtures):
    def test_submitted_review_cannot_be_relinquished(self):
        assignment = ReviewAssignment.objects.create(review=self.review, user=self.reviewer, position=1,
                                                     opinion='yes', notes='Ocena pozostaje')
        with self.assertRaises(ValidationError):
            unassign_reviewer(user=self.reviewer, review_id=self.review.pk)
        assignment.refresh_from_db()
        self.assertEqual(assignment.notes, 'Ocena pozostaje')
        self.client.force_login(self.reviewer)
        page = self.client.get(reverse('core:assigned_review_detail', args=[self.review.pk]))
        self.assertFalse(page.context['can_unassign_review'])
        self.assertNotContains(page, reverse('core:unassign_reviewer', args=[self.review.pk]))

    def test_unsubmitted_review_can_be_relinquished_and_status_follows_remaining_reviewers(self):
        self.assertFalse(unassign_reviewer(user=self.reviewer, review_id=self.review.pk))
        Review.objects.filter(pk=self.review.pk).update(status=Review.Status.IN_REVIEW)
        self.assign(self.admin, position=1)
        mine = self.assign(self.reviewer, position=2)
        self.assertTrue(unassign_reviewer(user=self.reviewer, review_id=self.review.pk))
        self.assertFalse(ReviewAssignment.objects.filter(pk=mine.pk).exists())
        self.review.refresh_from_db()
        self.assertEqual(self.review.status, Review.Status.IN_REVIEW)
        self.assertTrue(unassign_reviewer(user=self.admin, review_id=self.review.pk))
        self.review.refresh_from_db()
        self.assertEqual(self.review.status, Review.Status.NEW)

    def test_review_coordinator_releases_only_unsubmitted_current_slot(self):
        Review.objects.filter(pk=self.review.pk).update(status=Review.Status.IN_REVIEW)
        item = self.assign(self.reviewer, 30)
        voted = self.assign(self.admin, 30, opinion='yes', position=2)
        with self.assertRaises(PermissionDenied):
            release_reviewer_slot(user=self.other, review_id=self.review.pk, assignment_id=item.pk)
        with self.assertRaisesMessage(ValidationError, 'Odśwież stronę'):
            release_reviewer_slot(user=self.coordinator, review_id=self.review.pk, assignment_id=item.pk + 100)
        with self.assertRaisesMessage(ValidationError, 'oddał już opinię'):
            release_reviewer_slot(user=self.coordinator, review_id=self.review.pk, assignment_id=voted.pk)
        release_reviewer_slot(user=self.coordinator, review_id=self.review.pk, assignment_id=item.pk)
        self.assertFalse(ReviewAssignment.objects.filter(pk=item.pk).exists())
        ReviewAssignment.objects.filter(pk=voted.pk).update(opinion='reading')
        release_reviewer_slot(user=self.coordinator, review_id=self.review.pk, assignment_id=voted.pk)
        self.review.refresh_from_db()
        self.assertEqual(self.review.status, Review.Status.NEW)

    def test_role_change_keeps_own_current_reviews_accessible(self):
        """Chroni przed utratą dostępu do własnych recenzji po odebraniu roli Recenzent."""
        ReviewAssignment.objects.create(review=self.review, user=self.reviewer, position=1)
        self.reviewer.person_profile.roles.clear()
        self.client.force_login(self.reviewer)
        self.assertEqual(self.client.get(reverse('core:my_reviews')).status_code, 200)
        self.assertFalse(can_self_assign_reviews(self.reviewer))

    def test_overdue_reviews_are_listed_in_inactivity_report(self):
        Review.objects.filter(pk=self.review.pk).update(title='Zgłoszenie zaległe', status=Review.Status.IN_REVIEW)
        late = self.assign(self.reviewer, 22)
        self.assign(self.admin, 10, position=2)
        rows = overdue_review_rows()
        self.assertEqual([row['review'].pk for row in rows], [self.review.pk])
        self.assertEqual(rows[0]['days'], 22)
        self.client.force_login(self.admin)
        page = self.client.get(reverse('core:workflow_inactivity')).content.decode()
        self.assertIn('Zgłoszenie zaległe', page)
        page = self.client.get(reverse('core:workflow_inactivity'), {'mode': 'reviews'}).content.decode()
        self.assertIn('Zgłoszenie zaległe', page)
        self.assertNotIn('workflow-inactivity-table', page)
        ReviewAssignment.objects.filter(pk=late.pk).update(opinion='yes')
        self.assertEqual(overdue_review_rows(), [])

    def test_only_available_reviewers_assign_to_open_current_reviews(self):
        with self.assertRaises(PermissionDenied):
            assign_reviewer(user=self.coordinator, review_id=self.review.pk)
        blocked = [
            (PermissionDenied, {'is_hidden': True}),
            (ValidationError, {'old_reviews': True}),
            (ValidationError, {'status': Review.Status.ACCEPTED}),
            (ValidationError, {'copied_text': Text.objects.create(title='Kopia', length=1)}),
        ]
        for error, values in blocked:
            review = self.make_review(**values)
            with self.subTest(values=list(values)), self.assertRaises(error):
                assign_reviewer(user=self.reviewer, review_id=review.pk)
            self.assertFalse(review.assignments.exists())
        Vacation.objects.create(person=self.reviewer.person_profile, start_date=timezone.localdate(),
                                until_revoked=True)
        with self.assertRaises(ValidationError):
            assign_reviewer(user=self.reviewer, review_id=self.review.pk)

    def test_assignment_takes_first_free_position_until_slots_are_full(self):
        self.assign(self.admin, position=1)
        self.assign(self.coordinator, position=3)
        first = assign_reviewer(user=self.reviewer, review_id=self.review.pk)
        self.assertEqual((first.position, first.opinion), (2, 'reading'))
        self.assertEqual(assign_reviewer(user=self.reviewer, review_id=self.review.pk).pk, first.pk)
        self.review.refresh_from_db()
        self.assertEqual(self.review.status, Review.Status.IN_REVIEW)
        full = self.make_review(title='Pełne')
        for position in range(1, ReviewAssignment.MAX_REVIEWERS + 1):
            self.assign(create_member(f'slot{position}', 'Recenzent'), position=position, review=full)
        with self.assertRaisesMessage(ValidationError, 'komplet recenzentów'):
            assign_reviewer(user=self.reviewer, review_id=full.pk)

class ReviewerOpinionRuleTests(ReviewFixtures):
    def test_opinion_saved_only_by_assigned_reviewer_with_valid_choice(self):
        with self.assertRaises(PermissionDenied):
            save_reviewer_opinion(user=self.reviewer, review_id=self.review.pk, opinion='yes', notes='Uwagi')
        item = self.assign(self.reviewer)
        for opinion, notes in (('reading', 'Uwagi'), ('bad', 'Uwagi'), ('yes', '')):
            with self.subTest(opinion=opinion, notes=notes), self.assertRaises(ValidationError):
                save_reviewer_opinion(user=self.reviewer, review_id=self.review.pk, opinion=opinion, notes=notes)
        save_reviewer_opinion(user=self.reviewer, review_id=self.review.pk, opinion='yes', notes='Dobre',
                              content_warnings='Przemoc')
        item.refresh_from_db()
        self.review.refresh_from_db()
        self.assertEqual((item.opinion, item.notes, item.opinion_changed_at), ('yes', 'Dobre', timezone.localdate()))
        self.assertEqual(self.review.content_warnings, 'Przemoc')

    def test_unchanged_opinion_keeps_original_change_date(self):
        earlier = timezone.localdate() - timedelta(days=5)
        item = self.assign(self.reviewer, opinion='yes')
        ReviewAssignment.objects.filter(pk=item.pk).update(opinion_changed_at=earlier)
        save_reviewer_opinion(user=self.reviewer, review_id=self.review.pk, opinion='yes', notes='Poprawione')
        item.refresh_from_db()
        self.assertEqual((item.notes, item.opinion_changed_at), ('Poprawione', earlier))

    def test_content_warnings_by_coordinator_or_assigned_reviewer_only(self):
        with self.assertRaises(PermissionDenied):
            save_review_content_warnings(user=self.reviewer, review_id=self.review.pk, content_warnings='X')
        save_review_content_warnings(user=self.coordinator, review_id=self.review.pk, content_warnings='Koordynator')
        self.assign(self.reviewer)
        save_review_content_warnings(user=self.reviewer, review_id=self.review.pk, content_warnings='Recenzent')
        self.review.refresh_from_db()
        self.assertEqual(self.review.content_warnings, 'Recenzent')


class NotReadOpinionTests(ReviewFixtures):
    """Ocena „Nie doczytałem”: bez treści recenzji, blokada pobierania i odblokowanie przez koordynatora recenzji."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.second = create_member('reader2', 'Recenzent')

    def not_read(self, user=None, position=1):
        self.assign(user or self.reviewer, position=position)
        return save_reviewer_opinion(user=user or self.reviewer, review_id=self.review.pk, opinion='not_read', notes='')

    def post(self, user, name):
        self.client.force_login(user)
        return self.client.post(reverse(f'core:{name}', args=[self.review.pk]),
                                {'_edit_version': edit_token(user, self.review)})

    def test_not_read_needs_no_review_text_and_is_listed_after_no(self):
        """Ocena leży zaraz pod „NIE”, nie wymaga treści recenzji, a inne oceny nadal jej wymagają."""
        values = [value for value, _ in ReviewOpinion.choices]
        self.assertEqual(values[values.index('no') + 1], 'not_read')
        self.assertTrue(ReviewerOpinionForm({'opinion': 'not_read', 'notes': ''}).is_valid())
        self.assertIn('notes', ReviewerOpinionForm({'opinion': 'no', 'notes': '  '}).errors)
        item = self.not_read()
        self.assertEqual((item.opinion, item.notes), ('not_read', ''))

    def test_not_read_blocks_taking_review_until_coordinator_unblocks(self):
        """Blokada: brak „Biorę”, zgłoszenie znika z listy innego recenzenta, serwis odmawia po polsku."""
        self.not_read()
        self.review.refresh_from_db()
        self.assertTrue(self.review.reading_blocked)
        with self.assertRaisesMessage(ReviewReadingBlocked, 'zablokowane po ocenie „Nie doczytałem”'):
            assign_reviewer(user=self.second, review_id=self.review.pk)
        response = self.post(self.second, 'assign_reviewer')
        self.assertIn('zablokowane', [str(m) for m in get_messages(response.wsgi_request)][-1])
        self.assertFalse(self.review.assignments.filter(user=self.second).exists())
        lists = {self.second: False, self.reviewer: True, self.coordinator: True}
        for user, visible in lists.items():
            with self.subTest(user=user.username):
                self.client.force_login(user)
                page = self.client.get(reverse('core:review_list'))
                self.assertEqual(self.review.pk in [row['pk'] for row in page.context['reviews']], visible)
        self.client.force_login(self.second)
        detail = self.client.get(reverse('core:assigned_review_detail', args=[self.review.pk]))
        self.assertContains(detail, 'Pobieranie zablokowane – ocena „Nie doczytałem” od')
        self.assertFalse(detail.context['can_self_assign_review'])
        self.assertNotContains(detail, 'Odblokuj pobieranie do recenzji')
        self.client.force_login(self.coordinator)
        self.assertContains(self.client.get(reverse('core:assigned_review_detail', args=[self.review.pk])),
                            'data-confirm="Odblokować pobieranie')

    def test_unblock_is_remembered_and_new_not_read_blocks_again(self):
        """Odblokowanie zapisuje czas i osobę; ta sama ocena nie blokuje, nowa „Nie doczytałem” – tak."""
        self.not_read()
        for user in (self.second, self.other):
            with self.subTest(user=user.username), self.assertRaises(PermissionDenied):
                unblock_review_reading(user=user, review_id=self.review.pk)
        self.post(self.coordinator, 'unblock_review_reading')
        self.review.refresh_from_db()
        self.assertEqual(self.review.reading_unblocked_by, self.coordinator)
        self.assertFalse(self.review.reading_blocked)
        save_reviewer_opinion(user=self.reviewer, review_id=self.review.pk, opinion='not_read', notes='Bez zmian')
        assign_reviewer(user=self.second, review_id=self.review.pk)
        save_reviewer_opinion(user=self.second, review_id=self.review.pk, opinion='not_read', notes='')
        self.review.refresh_from_db()
        self.assertTrue(self.review.reading_blocked)
        self.assertEqual(Review.objects.reading_blocked().get(), self.review)
        with self.assertRaisesMessage(ValidationError, 'nie jest zablokowane'):
            unblock_review_reading(user=self.admin, review_id=self.make_review(title='Wolne').pk)

    def test_not_read_is_neither_vote_nor_pending_task(self):
        """„Nie doczytałem” to oddana ocena w podsumowaniu (przydzielone/oddane), a przydział nie wisi jako zaległy."""
        self.assign(self.reviewer, 30)
        save_reviewer_opinion(user=self.reviewer, review_id=self.review.pk, opinion='not_read', notes='')
        _, _, others, summary = review_assignment_data(self.review, self.coordinator)
        self.assertEqual(summary, {'assigned': 1, 'completed': 1})
        self.assertEqual([item['opinion_value'] for item in others], ['not_read'])
        self.assertEqual(overdue_review_rows(), [])


class OwnSubmissionTests(ReviewFixtures):
    """Autor nadesłanego tekstu z kontem w CMS-ie (ten sam e-mail w koncie i zgłoszeniu) nie pobiera go do recenzji."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.author_user = create_member('autor', 'Recenzent')
        cls.author = Author.objects.create(first_name='Anna', last_name='Autorska', email='autor@example.com')
        cls.other_author = Author.objects.create(first_name='Inny', last_name='Twórca', email='inny@example.com')

    def own(self, **values):
        """Zgłoszenie nadesłane spod adresu konta „autor” (domyślnie przez adres zgłoszenia)."""
        values.setdefault('email', 'autor@example.com')
        return self.make_review(**values)

    def post(self, user, review):
        self.client.force_login(user)
        return self.client.post(reverse('core:assign_reviewer', args=[review.pk]), {'_edit_version': edit_token(user, review)})

    def test_submission_matches_account_by_any_submission_address(self):
        """Dopasowanie po adresie zgłoszenia, autora w bazie albo współautora; obce adresy nie pasują."""
        matching = {
            'adres zgłoszenia': dict(email='autor@example.com'),
            'adres zgłoszenia – inna wielkość liter': dict(email='Autor@Example.com'),
            'autor w bazie': dict(email='inny@example.com', author=self.author),
            'współautor': dict(email='inny@example.com', author=self.other_author, coauthors=[self.author]),
        }
        for label, values in matching.items():
            with self.subTest(label):
                coauthors = values.pop('coauthors', [])
                review = self.make_review(**values)
                review.coauthors.set(coauthors)
                self.assertTrue(review.submitted_by(self.author_user))
                self.assertEqual(list(Review.objects.filter(pk=review.pk).submitted_by(self.author_user)), [review])
                self.assertFalse(review.submitted_by(self.reviewer))
        foreign = self.make_review(email='inny@example.com', author=self.other_author)
        self.assertFalse(foreign.submitted_by(self.author_user))
        self.assertFalse(Review().submitted_by(self.author_user))
        self.assertEqual(list(Review.objects.submitted_by(get_user_model()())), [])
        # Login i adres osoby liczą się osobno (login mógł nie zostać zsynchronizowany), adres osoby bez względu
        # na wielkość liter i spacje; konto bez żadnego adresu nie pasuje do niczego.
        users = get_user_model().objects
        review = self.own()
        users.filter(pk=self.author_user.pk).update(email='login@example.com')
        Person.objects.filter(user=self.author_user).update(email=' Autor@Example.com ')
        self.author_user.refresh_from_db()
        self.assertTrue(review.submitted_by(self.author_user))
        Person.objects.filter(user=self.author_user).update(email=None)
        self.assertFalse(review.submitted_by(self.author_user))
        self.assertTrue(self.make_review(email='login@example.com').submitted_by(self.author_user))
        users.filter(pk=self.author_user.pk).update(email='')
        self.author_user.refresh_from_db()
        self.assertEqual(list(Review.objects.submitted_by(self.author_user)), [])

    def test_service_refuses_own_submission_and_keeps_other_rules(self):
        """Serwis odmawia własnego zgłoszenia po polsku bez przydziału; obce zgłoszenie i cudzy autor – bez zmian."""
        review = self.own()
        with self.assertRaisesMessage(ReviewOwnSubmission, 'własnego zgłoszenia'):
            assign_reviewer(user=self.author_user, review_id=review.pk)
        self.assertFalse(review.assignments.exists())
        review.refresh_from_db()
        self.assertEqual(review.status, Review.Status.NEW)
        self.assertEqual(assign_reviewer(user=self.reviewer, review_id=review.pk).user, self.reviewer)
        foreign = self.make_review(email='inny@example.com', author=self.other_author)
        self.assertEqual(assign_reviewer(user=self.author_user, review_id=foreign.pk).user, self.author_user)
        # Blokada „Nie doczytałem” ma pierwszeństwo – komunikat nie zdradza, że to zgłoszenie autora.
        blocked = self.own(title='Zablokowane')
        self.assign(self.reviewer, review=blocked)
        save_reviewer_opinion(user=self.reviewer, review_id=blocked.pk, opinion='not_read', notes='')
        with self.assertRaises(ReviewReadingBlocked):
            assign_reviewer(user=self.author_user, review_id=blocked.pk)

    def test_existing_assignment_of_author_is_kept(self):
        """Przydział nadany wcześniej (np. w adminie) pozostaje: serwis zwraca go zamiast odmowy, autor widzi swoją ocenę."""
        review = self.own()
        existing = self.assign(self.author_user, review=review)
        self.assertEqual(assign_reviewer(user=self.author_user, review_id=review.pk).pk, existing.pk)
        self.client.force_login(self.author_user)
        detail = self.client.get(reverse('core:assigned_review_detail', args=[review.pk]))
        self.assertEqual((detail.context['user_slot'], detail.context['own_submission']), (1, False))
        self.assertNotContains(detail, 'To twoje zgłoszenie')

    def test_pages_hide_take_button_from_author_only(self):
        """„Biorę” znika z listy i podglądu dla autora (z wyjaśnieniem), inni recenzenci widzą przycisk; POST odmawia."""
        review = self.own()
        foreign = self.make_review(title='Obcy', email='inny@example.com')
        expectations = {self.author_user: {review.pk: False, foreign.pk: True},
                        self.reviewer: {review.pk: True, foreign.pk: True}}
        for user, allowed in expectations.items():
            self.client.force_login(user)
            page = self.client.get(reverse('core:review_list'))
            rows = {row['pk']: row['can_self_assign_review'] for row in page.context['reviews']}
            with self.subTest(user=user.username, page='lista'):
                self.assertEqual({pk: rows[pk] for pk in allowed}, allowed)
            for pk, expected in allowed.items():
                with self.subTest(user=user.username, review=pk):
                    detail = self.client.get(reverse('core:assigned_review_detail', args=[pk]))
                    self.assertEqual(detail.context['can_self_assign_review'], expected)
                    self.assertEqual(detail.context['own_submission'], not expected)
                    self.assertEqual('To twoje zgłoszenie – nie możesz go recenzować.' in detail.content.decode(), not expected)
        response = self.post(self.author_user, review)
        self.assertRedirects(response, reverse('core:assigned_review_detail', args=[review.pk]), fetch_redirect_response=False)
        self.assertIn('własnego zgłoszenia', [str(m) for m in get_messages(response.wsgi_request)][-1])
        self.assertFalse(review.assignments.exists())
        self.post(self.author_user, foreign)
        self.assertTrue(foreign.assignments.filter(user=self.author_user).exists())

    def test_note_appears_only_where_take_button_would(self):
        """Dopisek zastępuje tylko przycisk „Biorę”: zamknięte lub pełne zgłoszenie autora i konto bez roli recenzenta
        obywają się bez niego (i bez dodatkowych zapytań)."""
        closed = self.own(status=Review.Status.ACCEPTED)
        full = self.own(title='Pełne')
        for position in range(1, ReviewAssignment.MAX_REVIEWERS + 1):
            self.assign(create_member(f'slot{position}', 'Recenzent'), position=position, review=full)
        no_role = self.make_review(title='Bez roli', email='other@example.com')
        for user, review in ((self.author_user, closed), (self.author_user, full), (self.other, no_role)):
            with self.subTest(user=user.username, review=review.title):
                self.client.force_login(user)
                detail = self.client.get(reverse('core:assigned_review_detail', args=[review.pk]))
                self.assertFalse(detail.context['can_self_assign_review'])
                self.assertFalse(detail.context['own_submission'])
                self.assertNotContains(detail, 'To twoje zgłoszenie')
