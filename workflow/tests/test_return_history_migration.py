"""Migracja workflow 0021: teksty cofnięte przez koordynatora redakcji przed zmianą „redakcja od zera” – zakończone
etapy redakcyjne sprzed zwrotu przechodzą do historii, gdy tekst po zwrocie nie wrócił jeszcze do kontroli.

Test zostaje do czasu wdrożenia migracji. Baza jest cofana do stanu sprzed migracji tylko dla tej klasy.
"""
import datetime

from django.test import TransactionTestCase, tag

from .test_additional_execution_migration import migrate, migrate_to_latest

BEFORE = [('workflow', '0020_polish_field_labels')]
AFTER = [('workflow', '0021_retire_editing_before_return')]
DAY = datetime.date(2026, 11, 1)
EARLIER = ('editing', 'first_verification', 'author_editing', 'second_verification')


@tag('migration', 'slow')
class ReturnHistoryMigrationTests(TransactionTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.addClassCleanup(migrate_to_latest)

    def test_only_texts_still_in_editing_after_return_are_retired(self):
        """Tabela: zwrot i redakcja w toku – wcześniejsze zakończone etapy redakcyjne do historii (oczekująca
        redakcja zostaje); zwrot, a potem zatwierdzona kontrola; zwrot w poprzednim przebiegu; zwrot w kolejce
        powtórzenia – bez zmian."""
        apps = migrate(BEFORE)
        Text = apps.get_model('texts', 'Text')
        S = apps.get_model('workflow', 'WorkflowStage')
        R = apps.get_model('workflow', 'WorkflowRepetition')
        User = apps.get_model('auth', 'User')
        admin = User.objects.create(username='admin')

        def text(name, *, cycle=1):
            item = Text.objects.create(title=name, length=100)
            Text.objects.filter(pk=item.pk).update(current_workflow_cycle=cycle)
            return item

        def stage(item, kind, *, cycle=1, completed=True, current=True, **fields):
            iteration = S.objects.filter(text=item, workflow_cycle=cycle, stage_type=kind).count() + 1
            return S.objects.create(text=item, stage_type=kind, workflow_cycle=cycle, iteration=iteration,
                                    is_completed=completed, is_current=current, started_at=DAY,
                                    ended_at=DAY if completed else None, **fields)

        def returned(item, *, cycle=1, **control):
            earlier = [stage(item, kind, cycle=cycle) for kind in EARLIER]
            stage(item, 'editing_control', cycle=cycle, current=False, send_to_proofreading=False, **control)
            pending = stage(item, 'editing', cycle=cycle, completed=False)
            return [row.pk for row in earlier], pending.pk

        in_editing = text('W redakcji po zwrocie')
        retired, pending = returned(in_editing)
        approved = text('Zatwierdzony po zwrocie')
        returned(approved)
        stage(approved, 'editing_control', send_to_proofreading=True)
        old_cycle = text('Zwrot w poprzednim przebiegu', cycle=2)
        returned(old_cycle)
        stage(old_cycle, 'ready_for_editing', cycle=2, completed=False)
        repeated = text('Zwrot w powtórzeniu')
        returned(repeated, repetition=R.objects.create(text=repeated, created_by=admin, selected_stages=['editing']))
        untouched = {item.pk: set(S.objects.filter(text=item).values_list('pk', 'is_current', 'is_released'))
                     for item in (approved, old_cycle, repeated)}

        apps = migrate(AFTER)
        S = apps.get_model('workflow', 'WorkflowStage')
        self.assertEqual(set(S.objects.filter(text_id=in_editing.pk, is_current=True).values_list('pk', flat=True)),
                         {pending})
        self.assertEqual(set(S.objects.filter(pk__in=retired).values_list('is_current', 'is_released')),
                         {(False, False)})
        for item_pk, before in untouched.items():
            with self.subTest(text=item_pk):
                self.assertEqual(set(S.objects.filter(text_id=item_pk).values_list('pk', 'is_current', 'is_released')),
                                 before)
