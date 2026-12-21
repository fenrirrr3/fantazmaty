"""Powtórzenia etapów: nowe wykonanie dla innej osoby, zamknięcie bieżącej pracy, walidacja wyboru, kolejka
powtórzeń i jej zakończenie (także pominięcie czwartej korekty w kolejce), anulowanie, podgląd i wejście z admina."""
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from core.edit_versions import version_of
from core.forms import RestartWorkflowForm
from core.services.texts import start_assigned_stage
from workflow.models import WorkflowRepetition, WorkflowRoleAssignment as A, WorkflowStage as S
from workflow.repetitions import cancel_repetition, eligible_repeat_users, repeat_stages
from workflow.services import claim_stage, complete_stage, skip_fourth_proofreading
from fantazmaty.testing import create_member, create_superuser
from fantazmaty.testing.workflow import StatusAssignmentFixtures, WorkflowTestDataMixin

from .support import add_roles

StageType = S.StageType
Role = A.Role


class RepeatStagesTests(StatusAssignmentFixtures):
    """Tekst w trakcie redakcji (Jan Test); Anna Test może przejąć powtórzenie."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        for user in (cls.member, cls.other):
            add_roles(user, 'Redaktor', 'Weryfikator', 'Korektor')
        cls.editor = A.objects.create(text=cls.text, role='editor', assigned_to=cls.member)
        cls.editing = S.objects.create(text=cls.text, stage_type='editing', assignment=cls.editor,
                                       started_at=cls.today - timedelta(days=3))

    def change(self, selected=None, assignees=None, **kwargs):
        return repeat_stages(self.text, selected or ['editing'], self.admin,
                             assignees=assignees or {'editor': self.other}, **kwargs)

    def test_change_finishes_current_work_and_creates_second_execution_for_new_person(self):
        original_start = self.editing.started_at
        run = self.change()
        self.editing.refresh_from_db()
        self.editor.refresh_from_db()
        new = run.stages.get()
        self.assertTrue(self.editing.is_completed)
        self.assertFalse(self.editing.is_current)
        self.assertEqual(self.editing.started_at, original_start)
        self.assertEqual(self.editing.ended_at, self.today)
        self.assertEqual(self.editing.assignment_id, self.editor.pk)
        self.assertEqual(self.editor.assigned_to_id, self.member.pk)
        self.assertFalse(self.editor.is_current)
        self.assertEqual(new.execution_number, 2)
        self.assertEqual(new.assignment.execution_number, 2)
        self.assertEqual(new.assignment.assigned_to_id, self.other.pk)
        self.assertIsNone(new.started_at)
        self.assertTrue(new.is_released)
        self.assertFalse(new.is_completed)

    def test_archived_checkpoint_can_be_selected_while_editing_is_open(self):
        first = A.objects.create(text=self.text, role='verifier_1', assigned_to=self.member)
        verified = S.objects.create(text=self.text, stage_type='first_verification', assignment=first,
                    started_at=self.today - timedelta(days=5), ended_at=self.today - timedelta(days=4),
                    is_completed=True, is_current=False, is_released=False)
        run = self.change(['first_verification'], {'verifier_1': self.other})
        self.editing.refresh_from_db()
        verified.refresh_from_db()
        self.assertTrue(self.editing.is_completed)
        self.assertFalse(self.editing.is_current)
        self.assertEqual(verified.ended_at, self.today - timedelta(days=4))
        self.assertEqual(run.stages.get().assignment.assigned_to_id, self.other.pk)
        self.assertEqual(run.stages.get().execution_number, 2)

    def test_unused_reservation_is_retired_without_fake_completed_verification(self):
        reserved = A.objects.create(text=self.text, role='verifier_1', assigned_to=self.admin)
        pending = S.objects.create(text=self.text, stage_type='first_verification', assignment=reserved)
        self.change()
        pending.refresh_from_db()
        self.assertFalse(pending.is_completed)
        self.assertFalse(pending.is_current)
        self.assertFalse(pending.is_released)
        self.assertIsNone(pending.ended_at)

    def test_future_booking_keeps_dates_in_history_without_fake_completion(self):
        self.editing.started_at = self.today + timedelta(days=2)
        self.editing.save()
        self.change()
        self.editing.refresh_from_db()
        self.assertFalse(self.editing.is_current)
        self.assertFalse(self.editing.is_completed)
        self.assertIsNone(self.editing.ended_at)
        self.assertEqual(self.editing.started_at, self.today + timedelta(days=2))

    def test_same_person_is_rejected_before_closing_current_work(self):
        with self.assertRaises(ValidationError):
            self.change(assignees={'editor': self.member})
        self.editing.refresh_from_db()
        self.assertTrue(self.editing.is_current)
        self.assertFalse(self.editing.is_completed)
        self.assertEqual(A.objects.filter(text=self.text).count(), 1)

    def test_unreached_stage_cannot_be_repeated_and_data_is_preserved(self):
        before = list(S.objects.filter(text=self.text).values())
        with self.assertRaises(ValidationError):
            repeat_stages(self.text, ['first_proofreading'], self.admin)
        self.assertEqual(before, list(S.objects.filter(text=self.text).values()))

    def test_stale_preview_and_second_open_queue_do_not_change_data(self):
        old_version = version_of(self.text)
        self.editing.save()
        with self.assertRaises(ValidationError):
            self.change(expected_version=old_version)
        self.change()
        before = list(S.objects.filter(text=self.text).values())
        with self.assertRaises(ValidationError):
            self.change(assignees={'editor': self.admin})
        self.assertEqual(before, list(S.objects.filter(text=self.text).values()))

    def test_form_requires_new_person_and_exposes_searchable_active_stage(self):
        form = RestartWorkflowForm(text=self.text)
        self.assertIn(('editing', 'Redakcja'), form.fields['stages'].choices)
        self.assertEqual(form.fields['performer_editor'].widget.attrs['data-searchable-person'], 'true')
        self.assertFalse(form.fields['performer_editor'].queryset.filter(pk=self.member.pk).exists())
        self.assertTrue(form.fields['performer_editor'].queryset.filter(pk=self.other.pk).exists())
        invalid = RestartWorkflowForm({'stages': ['editing']}, text=self.text)
        self.assertFalse(invalid.is_valid())
        self.assertIn('performer_editor', invalid.errors)

    def test_signed_preview_preserves_people_and_rejects_changed_person(self):
        self.client.force_login(self.admin)
        url = reverse('core:restart_text_workflow', args=[self.text.pk])
        data = {'stages': ['editing'], 'performer_editor': self.other.pk}
        preview = self.client.post(url, data)
        self.assertEqual(preview.status_code, 200)
        self.assertContains(preview, 'Anna Test')
        self.editing.refresh_from_db()
        self.assertFalse(self.editing.is_completed)
        token = preview.context['token']
        changed = dict(data, token=token, confirm_restart='yes', performer_editor=self.admin.pk)
        self.assertEqual(self.client.post(url, changed).status_code, 302)
        self.assertFalse(self.text.repetitions.exists())
        self.assertEqual(self.client.post(url, dict(data, token=token, confirm_restart='yes')).status_code, 302)
        self.assertEqual(self.text.repetitions.get().assignments.get().assigned_to_id, self.other.pk)

    def test_repeat_workflow_has_admin_entry(self):
        url = reverse("admin:texts_text_repeat", args=[self.text.pk])
        self.client.force_login(self.admin)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, reverse("core:restart_text_workflow", args=[self.text.pk]))
        self.assertContains(response, "_edit_version")
        self.client.force_login(self.member)
        self.assertEqual(self.client.get(url).status_code, 302)

    def test_ready_anthology_is_reopened_and_new_performer_can_work(self):
        self.editing.ended_at = self.today
        self.editing.is_completed = True
        self.editing.save()
        S.objects.create(text=self.text, stage_type='ready')
        self.book.status = 'ready'
        self.book.save()
        self.client.force_login(self.admin)
        response = self.client.get(reverse('core:assigned_text_detail', args=[self.text.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'Zarządzanie etapami')
        self.assertNotContains(response, 'Pokaż kolejkę powtórzeń')
        self.assertContains(response, reverse('admin:texts_text_change', args=[self.text.pk]))
        run = self.change()
        self.book.refresh_from_db()
        self.assertEqual(self.book.status, 'in_preparation')
        new = run.stages.get()
        start_assigned_stage(user=self.other, stage_id=new.pk, started_at=self.today)
        new.refresh_from_db()
        self.assertEqual(new.started_at, self.today)
        complete_stage(new, self.other, self.today)
        run.refresh_from_db()
        self.assertIsNotNone(run.completed_at)

    def test_unselected_old_editor_history_keeps_dates_and_person(self):
        old = S.objects.create(text=self.text, stage_type='author_editing', assignment=self.editor,
                    started_at=self.today - timedelta(days=5), ended_at=self.today - timedelta(days=4),
                    is_completed=True, is_current=False)
        self.change()
        old.refresh_from_db()
        self.assertEqual(old.assignment_id, self.editor.pk)
        self.assertEqual(old.ended_at, self.today - timedelta(days=4))

    def completed(self, kind, role=None, user=None):
        """Zakończony, zarchiwizowany etap; praca z autorem korzysta z przypisania redaktora."""
        assignment = (self.editor if role == 'editor' else
                      A.objects.create(text=self.text, role=role, assigned_to=user) if role else None)
        return S.objects.create(text=self.text, stage_type=kind, assignment=assignment, started_at=self.today,
                                ended_at=self.today, is_completed=True, is_current=False)

    def test_finished_editing_execution_continues_with_first_missing_checkpoint(self):
        for done, expected in (((), 'first_verification'),
                               (('first_verification',), 'second_verification'),
                               (('first_verification', 'second_verification'), 'editing_control')):
            with self.subTest(done=done), transaction.atomic():
                savepoint = transaction.savepoint()
                for kind in done:
                    self.completed(kind)
                stage = self.change().stages.get()
                start_assigned_stage(user=self.other, stage_id=stage.pk, started_at=self.today)
                complete_stage(stage, self.other, self.today)
                self.assertFalse(S.objects.current_cycle().filter(text=self.text, stage_type='ready').exists())
                self.assertTrue(S.objects.current_cycle().filter(text=self.text, stage_type=expected,
                                                               is_completed=False).exists())
                transaction.savepoint_rollback(savepoint)

    def test_invalid_selection_or_people_change_nothing(self):
        stranger = get_user_model().objects.create_user('stranger', 'stranger@example.com')
        self.completed('author_editing', 'editor', self.member)
        cases = (
            ([], {'editor': self.other}, 'Wybierz poprawne etapy'),
            (['ready_for_editing'], {'editor': self.other}, 'Wybierz poprawne etapy'),
            (['author_editing'], {'editor': self.other}, 'wymaga także wybrania redakcji'),
            (['editing'], None, 'wybierz nowych wykonawców'),
            (['editing'], {}, 'Wybierz nową osobę'),
            (['editing'], {'editor': None}, 'Wybierz nową osobę'),
            (['editing'], {'editor': stranger}, ''),
        )
        before = list(S.objects.filter(text=self.text).values())
        for selected, assignees, message in cases:
            with self.subTest(selected=selected, assignees=assignees), self.assertRaisesMessage(ValidationError, message):
                repeat_stages(self.text, selected, self.admin, assignees=assignees)
        A.objects.filter(pk=self.editor.pk).update(assigned_to=None)
        with self.assertRaisesMessage(ValidationError, 'nie ma wykonawcy'):
            self.change()
        S.objects.create(text=self.text, stage_type='withdrawn')
        with self.assertRaisesMessage(ValidationError, 'Wycofanego tekstu'):
            self.change()
        self.assertEqual(before, list(S.objects.filter(text=self.text).exclude(stage_type='withdrawn').values()))
        self.assertFalse(self.text.repetitions.exists())

    def test_proofreading_repeat_keeps_first_proofreader_away_from_later_rounds(self):
        add_roles(self.other, 'Koordynator korekty')
        add_roles(self.member, 'Koordynator korekty')
        self.completed('first_proofreading', 'proofreader_1', self.member)
        self.completed('second_proofreading', 'proofreader_2', self.admin)
        self.assertEqual(list(eligible_repeat_users(self.text, 'proofreader_2')), [self.other])
        for assignees, message in (
                ({'proofreader_1': self.other, 'proofreader_2': self.other}, 'muszą wykonywać różne osoby'),
                ({'proofreader_1': self.admin, 'proofreader_2': self.member}, 'pierwszą korektę nie może')):
            with self.subTest(assignees=assignees), self.assertRaisesMessage(ValidationError, message):
                repeat_stages(self.text, ['first_proofreading', 'second_proofreading'], self.admin, assignees=assignees)

    def test_author_exchange_queue_waits_for_each_previous_step(self):
        self.completed('author_editing', 'editor', self.member)
        run = self.change(['editing', 'author_editing'])
        queue = list(run.stages.order_by('queue_position'))
        self.assertEqual([s.stage_type for s in queue], ['editing', 'author_editing', 'editing'])
        self.assertEqual([s.is_released for s in queue], [True, False, False])
        with self.assertRaisesMessage(ValidationError, 'czeka na zakończenie poprzedniego'):
            start_assigned_stage(user=self.other, stage_id=queue[1].pk, started_at=self.today)
        start_assigned_stage(user=self.other, stage_id=queue[0].pk, started_at=self.today)
        with self.assertRaises(PermissionDenied):
            complete_stage(queue[0], self.member, self.today)
        # Inconsistent data with two released steps still keeps the queue order.
        S.objects.filter(pk=queue[1].pk).update(is_released=True)
        with self.assertRaisesMessage(ValidationError, 'Najpierw zakończ wcześniejsze etapy kolejki'):
            start_assigned_stage(user=self.other, stage_id=queue[1].pk, started_at=self.today)

    def test_author_exchange_closing_corrected_queue_returns_to_editing(self):
        """Po usunięciu w adminie końcowej redakcji kolejki i cofnięciu zakończenia przekazania autorowi
        kolejka kończy się na przekazaniu autorowi – tekst wraca do redakcji."""
        from workflow.admin_stage_edit import edit_stage
        self.completed('author_editing', 'editor', self.member)
        run = self.change(['editing', 'author_editing'])
        for stage in run.stages.order_by('queue_position'):
            stage.refresh_from_db()
            start_assigned_stage(user=self.other, stage_id=stage.pk, started_at=self.today)
            stage.refresh_from_db()
            complete_stage(stage, self.other, self.today)
        author, last = run.stages.order_by('queue_position')[1:]
        edit_stage(last.pk, self.admin, version_of(self.text), action='delete')
        edit_stage(author.pk, self.admin, version_of(self.text), action='reopen')
        author.refresh_from_db()
        complete_stage(author, self.other, self.today)
        run.refresh_from_db()
        self.assertIsNotNone(run.completed_at)
        pending = S.objects.current_cycle().get(text=self.text, is_completed=False)
        self.assertEqual(pending.stage_type, 'editing')
        self.assertIsNone(pending.repetition_id)

    def test_finished_repeat_returns_to_first_stage_not_done_yet(self):
        add_roles(self.member, 'Koordynator korekty')
        S.objects.filter(pk=self.editing.pk).update(ended_at=self.today, is_completed=True)
        self.completed('first_proofreading', 'proofreader_1', self.member)
        self.completed('second_proofreading', 'proofreader_2', self.admin)
        third = S.objects.create(text=self.text, stage_type='third_verification')
        run = self.change(['first_proofreading'], {'proofreader_1': self.other})
        stage = run.stages.get()
        start_assigned_stage(user=self.other, stage_id=stage.pk, started_at=self.today)
        complete_stage(stage, self.other, self.today)
        third.refresh_from_db()
        self.assertFalse(third.is_current)
        pending = S.objects.current_cycle().get(text=self.text, is_completed=False)
        self.assertEqual(pending.stage_type, 'third_verification')
        self.assertNotEqual(pending.pk, third.pk)
        self.assertEqual(pending.queued_at, self.today)

    def test_coordinator_approval_inside_repeat_adds_first_proofreading(self):
        self.completed('editing_control', 'editing_coordinator', self.member)
        run = self.change(['editing_control'], {'editing_coordinator': self.admin})
        control = run.stages.get()
        start_assigned_stage(user=self.admin, stage_id=control.pk, started_at=self.today)
        complete_stage(control, self.admin, self.today, send_to_proofreading=True)
        proof = run.stages.get(stage_type='first_proofreading')
        self.assertTrue(proof.is_released)
        self.assertEqual(proof.queued_at, self.today)
        run.refresh_from_db()
        self.assertIsNone(run.completed_at)

    def test_cancel_needs_superuser_snapshot_and_repeat_of_ready_text(self):
        run = self.change()
        for user, run_id, error, message in (
                (self.member, run.pk, PermissionDenied, ''),
                (self.admin, run.pk, ValidationError, 'tylko powtórzenie gotowego tekstu'),
                (self.admin, WorkflowRepetition.objects.create(text=self.text).pk, ValidationError, 'Starsza kolejka'),
                (self.admin, WorkflowRepetition.objects.create(text=self.text, completed_at=timezone.now()).pk,
                 ValidationError, 'już zamknięta')):
            with self.subTest(user=user.username, run_id=run_id), self.assertRaisesMessage(error, message):
                cancel_repetition(self.text, user, repetition_id=run_id)
        run.refresh_from_db()
        self.assertIsNone(run.canceled_at)

    def test_finishing_repeated_first_verification_returns_to_editor_and_offers_second(self):
        from core.selectors.texts import text_detail_context
        first = A.objects.create(text=self.text, role='verifier_1', assigned_to=self.member)
        S.objects.create(text=self.text, stage_type='first_verification', assignment=first,
                         started_at=self.today, ended_at=self.today, is_completed=True, is_current=False)
        run = self.change(['first_verification'], {'verifier_1': self.other})
        stage = run.stages.get()
        start_assigned_stage(user=self.other, stage_id=stage.pk, started_at=self.today)
        complete_stage(stage, self.other, self.today)
        editing = S.objects.current_cycle().get(text=self.text, stage_type='editing', is_completed=False)
        start_assigned_stage(user=self.member, stage_id=editing.pk, started_at=self.today)
        context = text_detail_context(user=self.member, text=self.text)
        self.assertFalse(context['can_send_to_first_verification'])
        self.assertTrue(context['can_send_to_second_verification'])

    def test_new_executions_can_swap_verifiers_without_overwriting_old_people(self):
        old = {}
        for kind, role, person in (('first_verification', 'verifier_1', self.member),
                                   ('second_verification', 'verifier_2', self.other)):
            old[role] = A.objects.create(text=self.text, role=role, assigned_to=person)
            S.objects.create(text=self.text, stage_type=kind, assignment=old[role],
                             started_at=self.today, ended_at=self.today, is_completed=True, is_current=False)
        run = self.change(['first_verification', 'second_verification'],
                          {'verifier_1': self.other, 'verifier_2': self.member})
        self.assertEqual(run.assignments.get(role='verifier_1').assigned_to_id, self.other.pk)
        self.assertEqual(run.assignments.get(role='verifier_2').assigned_to_id, self.member.pk)
        old['verifier_1'].refresh_from_db()
        self.assertEqual(old['verifier_1'].assigned_to_id, self.member.pk)


class RepetitionQueueTests(WorkflowTestDataMixin, TestCase):
    """Kolejka powtórzeń czwartej korekty i stylowania."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.next_coordinator = create_member('kolejny_koordynator_korekty', 'Koordynator korekty')
        cls.next_admin = create_superuser('kolejny_superuser')

    def setUp(self):
        super().setUp()
        S.objects.filter(text=self.text).delete()
        previous = self.today
        self.fourth = A.objects.create(text=self.text, role=Role.PROOFREADER_4,
                                       assigned_to=self.proofreading_coordinator)
        self.styling = A.objects.create(text=self.text, role=Role.STYLING, assigned_to=self.superuser)
        for kind, assignment in ((StageType.FOURTH_PROOFREADING, self.fourth),
                                 (StageType.STYLING, self.styling), (StageType.READY, None)):
            S.objects.create(text=self.text, stage_type=kind, assignment=assignment,
                             started_at=previous, ended_at=previous, is_completed=True)

    def repeat(self, assignees=None):
        return repeat_stages(self.text, [StageType.FOURTH_PROOFREADING, StageType.STYLING],
                             self.superuser, assignees=assignees)

    def test_ineligible_repeat_performer_is_reported_as_form_error(self):
        with self.assertRaisesMessage(ValidationError, 'Stylowanie można przypisać tylko superuserowi'):
            self.repeat({Role.PROOFREADER_4: self.next_coordinator, Role.STYLING: self.editor})
        self.assertFalse(self.text.repetitions.exists())

    def test_skipping_fourth_in_queue_releases_styling(self):
        run = self.repeat()
        fourth = run.stages.get(stage_type=StageType.FOURTH_PROOFREADING)
        styling = run.stages.get(stage_type=StageType.STYLING)
        self.assertFalse(styling.is_released)
        skip_fourth_proofreading(fourth, self.superuser)
        fourth.refresh_from_db()
        styling.refresh_from_db()
        self.assertTrue(fourth.is_skipped)
        self.assertTrue(fourth.is_completed)
        self.assertTrue(styling.is_released)
        run.refresh_from_db()
        self.assertIsNone(run.completed_at)

    def test_assigned_repeat_performer_starts_once(self):
        """Osoba wskazana przy powtórzeniu rozpoczyna etap; drugie rozpoczęcie jest odrzucane."""
        self.repeat({Role.PROOFREADER_4: self.next_coordinator, Role.STYLING: self.next_admin})
        stage = claim_stage(self.text, StageType.FOURTH_PROOFREADING, self.next_coordinator)
        self.assertEqual(stage.started_at, self.today)
        self.assertEqual(stage.assignment.assigned_to, self.next_coordinator)
        with self.assertRaisesMessage(ValidationError, 'nie oczekuje na rozpoczęcie'):
            claim_stage(self.text, StageType.FOURTH_PROOFREADING, self.next_coordinator)
