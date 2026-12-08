"""Kontrola koordynatora redakcji: jawna decyzja o korekcie, zwrot do redaktora i kontynuacja kolejki powtórzenia."""
from datetime import timedelta

from django.core.exceptions import PermissionDenied, ValidationError
from django.http import QueryDict
from django.test import TestCase
from django.urls import reverse
from lxml import html

from core.edit_versions import version_of
from core.forms import CompleteStageForm
from core.selectors.reports import workflow_inactivity_context
from core.selectors.texts import my_texts_context, text_detail_context, user_workflow_summary, workflow_list_context
from core.services.texts import start_assigned_stage
from workflow.admin_stage_dates import StageDatesForm, editing_transition_choices, set_stage_dates
from workflow.models import WorkflowStage as S, WorkflowRoleAssignment as A, WorkflowRepetition
from fantazmaty.testing.workflow import start_reserved_first_verification
from texts.models import Text
from workflow.handoffs import handoff_stage
from workflow.services import (
    claim_stage, complete_stage, current_stage_queryset, finish_editing_to_coordinator, resume_editing,
    send_text_to_author, send_to_first_verification, send_to_second_verification,
)

from .support import AnthologyWorkflowMixin


class CoordinatorControlTests(AnthologyWorkflowMixin, TestCase):
    """Decyzja koordynatora redakcji po zakończonej redakcji."""

    def control(self):
        self.initial_stage.delete()
        editor = A.objects.create(text=self.text, role="editor", assigned_to=self.editor)
        S.objects.create(
            text=self.text,
            stage_type="editing",
            assignment=editor,
            started_at=self.today - timedelta(days=3),
            ended_at=self.today - timedelta(days=2),
            is_completed=True,
        )
        assignment = A.objects.create(
            text=self.text, role="editing_coordinator", assigned_to=self.coordinator
        )
        return S.objects.create(
            text=self.text,
            stage_type="editing_control",
            assignment=assignment,
            started_at=self.today - timedelta(days=1),
        )

    def complete_post(self, stage, decision=None):
        self.client.force_login(self.coordinator)
        page = self.client.get(reverse("core:assigned_text_detail", args=[self.text.pk]))
        form = html.fromstring(page.content).xpath(
            "//form[@action=$url]", url=reverse("core:complete_workflow_stage", args=[stage.pk])
        )[0]
        data = {
            node.get("name"): node.get("value", "")
            for node in form.xpath('.//input[@type="hidden"]')
        }
        if decision is not None:
            data["send_to_proofreading"] = decision
        return self.client.post(form.get("action"), data)

    def test_coordinator_must_choose_and_cannot_silently_finish(self):
        stage = self.control()
        for choice in (None, "", "yes", 1):
            with self.subTest(choice=choice), self.assertRaises(ValidationError):
                complete_stage(stage, self.coordinator, self.today, send_to_proofreading=choice)
        stage.refresh_from_db()
        self.assertFalse(stage.is_completed)
        self.assertIsNone(stage.send_to_proofreading)
        self.assertFalse(S.objects.filter(text=self.text, stage_type="first_proofreading").exists())

    def test_http_form_requires_an_explicit_boolean(self):
        stage = self.control()
        for decision in (None, "invalid"):
            self.assertEqual(self.complete_post(stage, decision).status_code, 302)
            stage.refresh_from_db()
            self.assertFalse(stage.is_completed)
        self.assertEqual(self.complete_post(stage, "true").status_code, 302)
        stage.refresh_from_db()
        self.assertTrue(stage.is_completed and stage.send_to_proofreading)

    def test_approval_finishes_editorial_work_before_proofreader_starts(self):
        stage = self.control()
        self.assertTrue(self.work().work_waiting)
        complete_stage(stage, self.coordinator, self.today, send_to_proofreading=True)
        proof = self.stage("first_proofreading")
        self.assertIsNone(proof.started_at)
        self.assertTrue(self.work().work_completed)
        self.assertFalse(self.work().work_waiting)
        self.assertEqual(user_workflow_summary(self.editor)["active_stage_count"], 0)
        row = list(workflow_list_context(user=self.superuser, params={})["stages"])[0]
        self.assertEqual(
            next(cell for cell in row["role_cells"] if cell["role"] == "editor")["entries"][0][
                "state"
            ],
            "Zakończone",
        )

    def test_final_control_waits_for_an_active_editor_on_the_text_page(self):
        """Kontrola koordynatora (ostatnia) przechodzi do redaktora: bez aktywnego redaktora strona tekstu
        zamiast przycisku zakończenia wyjaśnia, co zrobić."""
        self.initial_stage.delete()
        A.objects.create(text=self.text, role="editor", assigned_to=self.editor)
        control = S.objects.create(text=self.text, stage_type="coordinator_control", started_at=self.today,
                                   assignment=A.objects.create(text=self.text, role="verification_coordinator",
                                                               assigned_to=self.coordinator))
        finish = reverse("core:complete_workflow_stage", args=[control.pk])
        blocker = "Kontrolę koordynatora można zakończyć dopiero po przypisaniu aktywnego redaktora"
        page = self.detail(self.coordinator).content.decode()
        self.assertIn(finish, page)
        self.assertNotIn(blocker, page)
        self.editor.person_profile.is_active = False
        self.editor.person_profile.save()
        page = self.detail(self.coordinator).content.decode()
        self.assertNotIn(finish, page)
        self.assertIn(blocker, page)

    def test_proofreading_alone_cannot_substitute_coordinator_approval(self):
        self.control()
        S.objects.create(text=self.text, stage_type="first_proofreading")
        self.assertFalse(self.work().work_completed)
        self.assertTrue(self.work().work_waiting)

    FLAGS = ("can_send_to_first_verification", "can_send_to_author", "can_send_to_second_verification",
             "can_finish_editing")

    CHOICE = {"can_send_to_first_verification": True, "can_send_to_author": True,
              "can_send_to_second_verification": False, "can_finish_editing": True}

    def flags(self, user):
        context = text_detail_context(user=user, text=self.text)
        return {key: context[key] for key in self.FLAGS}

    def test_rejection_opens_next_editorial_pass_and_can_return_for_approval(self):
        """Zwrot przez koordynatora redakcji z tekstu bez weryfikacji (np. z importu): redakcja oczekuje u tego
        samego redaktora, można ją wznowić; poprzednia kontrola zostaje w historii; dalsze etapy nie powstają;
        po wznowieniu redaktor wybiera: W1, autor albo kontrola (bez W2)."""
        stage = self.control()
        complete_stage(stage, self.coordinator, self.today, send_to_proofreading=False)
        stage.refresh_from_db()
        self.assertFalse(stage.send_to_proofreading)
        self.assertTrue(stage.is_completed)
        self.assertFalse(stage.is_current)
        editing = self.stage("editing")
        self.assertEqual(editing.iteration, 2)
        self.assertEqual(editing.assignment.assigned_to_id, self.editor.pk)
        self.assertIsNone(editing.started_at)
        self.assertTrue(text_detail_context(user=self.editor, text=self.text)["can_resume_editing"])
        self.assertTrue(self.work().work_waiting)
        self.assertFalse(S.objects.filter(text=self.text, stage_type="first_proofreading").exists())
        resume_editing(self.text, self.editor, self.today)
        self.assertEqual(self.flags(self.editor), self.CHOICE)
        page = self.detail(self.editor)
        for button in ("Wybierz dalszą drogę", "Przekaż do pierwszej weryfikacji", "Przekaż tekst autorowi",
                       "Przekaż redakcję do kontroli"):
            with self.subTest(button=button):
                self.assertContains(page, button)
        self.assertNotContains(page, "Przekaż do drugiej weryfikacji")

    def returned_text(self, name):
        """Nowy tekst po pełnej redakcji (W1, autor, W2) cofnięty przez koordynatora redakcji do redakcji."""
        self.text = Text.objects.create(title=f"Zwrot – {name}", length=1000, anthology=self.text.anthology)
        S.objects.create(text=self.text, stage_type="ready_for_editing")
        self.finish_second_verification()
        resume_editing(self.text, self.editor, self.today)
        finish_editing_to_coordinator(self.text, self.editor, self.today)
        control = claim_stage(self.text, S.StageType.EDITING_CONTROL, self.coordinator, self.today)
        complete_stage(control, self.coordinator, self.today, send_to_proofreading=False)

    def test_return_full_path_from_first_verification_for_any_editor(self):
        """Tabela (redakcję po zwrocie prowadzi: ten sam redaktor, inny redaktor, koordynator): zwrot po pełnej
        redakcji przenosi wcześniejsze etapy redakcyjne do historii; po wznowieniu wybór (W1, autor, kontrola);
        wybranie W1 to pełna ścieżka od zera – po niej autor, druga weryfikacja i dopiero wtedy kontrola;
        weryfikatorzy zostają ci sami; zatwierdzenie kontroli otwiera korektę."""
        for name, taker in (("ten sam redaktor", self.editor), ("inny redaktor", self.other_editor),
                            ("koordynator", self.coordinator)):
            with self.subTest(name):
                self.returned_text(name)
                self.assertEqual(
                    sorted(S.objects.filter(text=self.text, is_current=False, is_completed=True)
                           .values_list("stage_type", flat=True)),
                    sorted(["editing", "editing", "editing", "editing_control", "first_verification",
                            "second_verification"]))
                self.assertEqual([item.stage_type for item in current_stage_queryset(self.text)], ["editing"])
                if taker != self.editor:
                    editing = self.stage("editing")
                    handoff_stage(self.text, self.superuser, stage_id=editing.pk, assigned_to_id=taker.pk,
                                  expected_assignment_id=editing.assignment_id)
                self.assertTrue(text_detail_context(user=taker, text=self.text)["can_resume_editing"])
                resume_editing(self.text, taker, self.today)
                self.assertEqual(self.flags(taker), self.CHOICE)
                with self.assertRaisesMessage(ValidationError, "Najpierw należy zakończyć pierwszą"):
                    send_to_second_verification(self.text, taker, self.today)
                send_to_first_verification(self.text, taker, self.today)
                first = start_reserved_first_verification(self.text, self.verifier_1, started_at=self.today)
                complete_stage(first, self.verifier_1, self.today)
                resume_editing(self.text, taker, self.today)
                self.assertEqual(self.flags(taker), {
                    "can_send_to_first_verification": False, "can_send_to_author": True,
                    "can_send_to_second_verification": True, "can_finish_editing": False})
                with self.assertRaisesMessage(ValidationError, "dopiero po zakończeniu drugiej"):
                    finish_editing_to_coordinator(self.text, taker, self.today)
                author = send_text_to_author(self.text, taker, self.today)
                self.assertEqual(author.stage_type, "author_editing")
                resume_editing(self.text, taker, self.today)
                send_to_second_verification(self.text, taker, self.today)
                second = self.stage("second_verification")
                self.assertEqual(second.assignment.assigned_to_id, self.verifier_2.pk)
                start_assigned_stage(user=self.verifier_2, stage_id=second.pk, started_at=self.today)
                complete_stage(self.stage("second_verification"), self.verifier_2, self.today)
                resume_editing(self.text, taker, self.today)
                self.assertTrue(self.flags(taker)["can_finish_editing"])
                again = finish_editing_to_coordinator(self.text, taker, self.today)
                self.assertEqual(again.iteration, 2)
                self.assertEqual(again.assignment.assigned_to_id, self.coordinator.pk)
                start_assigned_stage(user=self.coordinator, stage_id=again.pk, started_at=self.today)
                complete_stage(self.stage("editing_control"), self.coordinator, self.today, send_to_proofreading=True)
                self.assertTrue(current_stage_queryset(self.text).filter(stage_type="first_proofreading").exists())
                self.assertEqual(
                    list(S.objects.filter(text=self.text, stage_type__in=("first_verification", "second_verification"))
                         .order_by("pk").values_list("stage_type", "assignment__assigned_to", "is_current")),
                    [("first_verification", self.verifier_1.pk, False),
                     ("second_verification", self.verifier_2.pk, False),
                     ("first_verification", self.verifier_1.pk, True),
                     ("second_verification", self.verifier_2.pk, True)])

    def test_return_short_path_to_author_or_straight_to_control(self):
        """Tabela: po zwrocie i wznowieniu redaktor przekazuje tekst od razu do kontroli albo autorowi – po powrocie
        od autora znów wybór (W1, autor, kontrola); kontrola bez nowych weryfikacji, panel „Daty i przekazanie”
        pokazuje te same możliwości; po zatwierdzeniu kontroli – pierwsza korekta."""
        cases = (
            ("od razu do kontroli", []),
            ("autor, potem kontrola", [send_text_to_author]),
            ("dwa razy autor", [send_text_to_author, send_text_to_author]),
        )
        for name, author_rounds in cases:
            with self.subTest(name):
                self.returned_text(name)
                resume_editing(self.text, self.editor, self.today)
                self.assertEqual([kind for kind, _ in editing_transition_choices(self.text)],
                                 ["first_verification", "author_editing", "editing_control"])
                for send in author_rounds:
                    self.assertEqual(send(self.text, self.editor, self.today).stage_type, "author_editing")
                    self.assertFalse(self.flags(self.editor)["can_finish_editing"])
                    resume_editing(self.text, self.editor, self.today)
                    self.assertEqual(self.flags(self.editor), self.CHOICE)
                again = finish_editing_to_coordinator(self.text, self.editor, self.today)
                self.assertEqual((again.stage_type, again.iteration), ("editing_control", 2))
                self.assertFalse(current_stage_queryset(self.text).filter(
                    stage_type__in=("first_verification", "second_verification")).exists())
                start_assigned_stage(user=self.coordinator, stage_id=again.pk, started_at=self.today)
                complete_stage(self.stage("editing_control"), self.coordinator, self.today, send_to_proofreading=True)
                self.assertTrue(current_stage_queryset(self.text).filter(stage_type="first_proofreading").exists())

    def test_rejection_without_editor_is_atomic(self):
        stage = self.control()
        A.objects.filter(text=self.text, role="editor").update(assigned_to=None)
        with self.assertRaises(ValidationError):
            complete_stage(stage, self.coordinator, self.today, send_to_proofreading=False)
        stage.refresh_from_db()
        self.assertFalse(stage.is_completed)

    def test_unassigned_user_cannot_make_coordinator_decision(self):
        stage = self.control()
        with self.assertRaises(PermissionDenied):
            complete_stage(stage, self.other_editor, self.today, send_to_proofreading=True)
        stage.refresh_from_db()
        self.assertFalse(stage.is_completed)

    def test_ready_text_rejects_control_transition_without_repair(self):
        stage = self.control()
        S.objects.create(text=self.text, stage_type="ready")
        before = list(S.objects.filter(text=self.text).order_by("pk").values())
        with self.assertRaises(ValidationError):
            complete_stage(stage, self.coordinator, self.today, send_to_proofreading=True)
        self.assertEqual(list(S.objects.filter(text=self.text).order_by("pk").values()), before)

    def test_return_to_editor_retires_unstarted_downstream_reservation(self):
        stage = self.control()
        proof = S.objects.create(text=self.text, stage_type="first_proofreading")
        complete_stage(stage, self.coordinator, self.today, send_to_proofreading=False)
        proof.refresh_from_db()
        self.assertFalse(proof.is_current or proof.is_completed)
        self.assertTrue(text_detail_context(user=self.editor, text=self.text)["can_resume_editing"])

    def test_return_cannot_rewrite_already_started_downstream_work(self):
        stage = self.control()
        proof = S.objects.create(
            text=self.text, stage_type="first_proofreading", started_at=self.today
        )
        with self.assertRaises(ValidationError):
            complete_stage(stage, self.coordinator, self.today, send_to_proofreading=False)
        stage.refresh_from_db()
        proof.refresh_from_db()
        self.assertFalse(stage.is_completed)
        self.assertTrue(proof.is_current)

    def test_repeated_submission_does_not_create_two_continuations(self):
        stage = self.control()
        complete_stage(stage, self.coordinator, self.today, send_to_proofreading=True)
        with self.assertRaises(ValidationError):
            complete_stage(stage, self.coordinator, self.today, send_to_proofreading=True)
        self.assertEqual(
            S.objects.filter(text=self.text, stage_type="first_proofreading").count(), 1
        )

    def test_admin_date_form_requires_choice_only_when_finishing(self):
        stage = self.control()
        data = {
            "version": version_of(self.text),
            "started_at": stage.started_at,
            "ended_at": self.today,
            "finish": "on",
        }
        form = StageDatesForm(data, stage=stage)
        self.assertFalse(form.is_valid())
        self.assertIn("send_to_proofreading", form.errors)
        data["send_to_proofreading"] = "false"
        form = StageDatesForm(data, stage=stage)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertIs(form.cleaned_data["send_to_proofreading"], False)
        set_stage_dates(
            stage.pk,
            self.superuser,
            version_of(self.text),
            started_at=stage.started_at,
            ended_at=self.today,
            finish=True,
            send_to_proofreading=False,
        )
        self.assertEqual(self.stage("editing").assignment.assigned_to_id, self.editor.pk)

    def test_other_stage_forms_do_not_require_coordinator_decision(self):
        stage = self.begin_editing()
        form = CompleteStageForm({"ended_at": self.today}, stage=stage)
        self.assertTrue(form.is_valid())
        self.assertNotIn("send_to_proofreading", form.fields)

    def test_editor_returns_only_when_own_control_is_available(self):
        """Po korekcie redaktor wraca na pulpit i do „Moich tekstów” dopiero przy własnej kontroli."""
        control = self.control()
        complete_stage(control, self.coordinator, self.today, send_to_proofreading=True)
        proof = self.stage("first_proofreading")
        S.objects.filter(pk=proof.pk).update(
            started_at=self.today, ended_at=self.today, is_completed=True
        )
        coordinator_assignment = A.objects.create(
            text=self.text, role="verification_coordinator", assigned_to=self.coordinator
        )
        later = S.objects.create(
            text=self.text,
            stage_type="coordinator_control",
            assignment=coordinator_assignment,
            started_at=self.today,
        )
        self.assertEqual(user_workflow_summary(self.editor)["active_stage_count"], 0)
        complete_stage(later, self.coordinator, self.today)
        summary = user_workflow_summary(self.editor)
        self.assertEqual(summary["active_stage_count"], 1)
        self.assertEqual(summary["active_stages"][0]["stage_type"], "editor_control")
        self.assertIn(self.text.pk, [r["pk"] for r in my_texts_context(user=self.editor)["texts"]])

    def test_ready_text_is_not_repaired_or_reclassified(self):
        """Gotowy tekst bez korekty zachowuje dawną klasyfikację; odczyty stron niczego nie naprawiają."""
        stage = self.begin_editing()
        S.objects.filter(pk=stage.pk).update(ended_at=self.today, is_completed=True)
        self.stage("first_verification").delete()
        S.objects.create(text=self.text, stage_type="ready")
        before = list(S.objects.filter(text=self.text).order_by("pk").values())
        self.assertFalse(self.work().work_completed)
        self.assertFalse(self.work().work_active or self.work().work_waiting)
        text_detail_context(user=self.editor, text=self.text)
        workflow_inactivity_context(user=self.superuser, params=QueryDict(""))
        self.assertEqual(list(S.objects.filter(text=self.text).order_by("pk").values()), before)
        S.objects.create(text=self.text, stage_type="editing_control", started_at=self.today,
                         ended_at=self.today, is_completed=True)
        self.assertFalse(self.work().work_completed)

    def test_coordinator_rejection_inside_repeat_preserves_following_queue(self):
        stage = self.control()
        run = WorkflowRepetition.objects.create(
            text=self.text,
            created_by=self.superuser,
            selected_stages=["editing_control", "first_proofreading"],
        )
        S.objects.filter(pk=stage.pk).update(repetition=run, queue_position=0)
        stage.refresh_from_db()
        proof = S.objects.create(
            text=self.text,
            stage_type="first_proofreading",
            repetition=run,
            queue_position=1,
            is_released=False,
        )
        complete_stage(stage, self.coordinator, self.today, send_to_proofreading=False)
        remaining = list(run.stages.filter(is_completed=False).order_by("queue_position"))
        self.assertEqual(
            [s.stage_type for s in remaining], ["editing", "editing_control", "first_proofreading"]
        )
        self.assertEqual([s.is_released for s in remaining], [True, False, False])
        editing, second_control, _ = remaining
        start_assigned_stage(user=self.editor, stage_id=editing.pk, started_at=self.today)
        complete_stage(editing, self.editor, self.today)
        start_assigned_stage(
            user=self.coordinator, stage_id=second_control.pk, started_at=self.today
        )
        complete_stage(second_control, self.coordinator, self.today, send_to_proofreading=True)
        proof.refresh_from_db()
        self.assertTrue(proof.is_released)
        self.assertEqual(run.stages.filter(stage_type="first_proofreading").count(), 1)

    def test_repeated_editing_after_rejection_goes_to_first_verification(self):
        """Powtórzona redakcja po zwrocie przez koordynatora: jak redakcja od zera – dalej pierwsza weryfikacja,
        nie kontrola (weryfikacje sprzed zwrotu się nie liczą)."""
        complete_stage(self.control(), self.coordinator, self.today, send_to_proofreading=False)
        run = WorkflowRepetition.objects.create(text=self.text, created_by=self.superuser, selected_stages=["editing"])
        editing = self.stage("editing")
        S.objects.filter(pk=editing.pk).update(repetition=run, queue_position=0)
        start_assigned_stage(user=self.editor, stage_id=editing.pk, started_at=self.today)
        complete_stage(editing, self.editor, self.today)
        pending = S.objects.filter(text=self.text, is_completed=False).values_list("stage_type", flat=True)
        self.assertEqual(list(pending), ["first_verification"])
