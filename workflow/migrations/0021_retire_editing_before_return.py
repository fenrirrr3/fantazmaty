"""Teksty cofnięte przez koordynatora redakcji przed zmianą „redakcja od zera”: zakończone etapy redakcyjne sprzed
zwrotu (redakcja, W1, autor, W2) przechodzą do historii, tak jak przy nowym zwrocie. Dotyczy tylko tekstów, które
po zwrocie nie wróciły jeszcze do kontroli; historia etapów zostaje."""
from django.db import migrations

EDITING_PHASE = ('ready_for_editing', 'editing', 'first_verification', 'author_editing', 'second_verification')


def retire(apps, schema_editor):
    S = apps.get_model('workflow', 'WorkflowStage')
    db = schema_editor.connection.alias
    controls = (S.objects.using(db).filter(stage_type='editing_control', repetition__isnull=True)
                .order_by('text_id', 'workflow_cycle', '-pk')
                .values_list('pk', 'text_id', 'workflow_cycle', 'is_completed', 'send_to_proofreading',
                             'text__current_workflow_cycle'))
    seen = set()
    for pk, text_id, cycle, completed, approved, current_cycle in controls.iterator(chunk_size=500):
        if (text_id, cycle) in seen:
            continue
        seen.add((text_id, cycle))
        # Tylko ostatnia kontrola przebiegu, i tylko gdy była zwrotem do redakcji.
        if cycle != current_cycle or not completed or approved is not False:
            continue
        S.objects.using(db).filter(text_id=text_id, workflow_cycle=cycle, is_current=True, is_completed=True,
                                   stage_type__in=EDITING_PHASE, pk__lt=pk).update(is_current=False,
                                                                                     is_released=False)


class Migration(migrations.Migration):
    dependencies = [('workflow', '0020_polish_field_labels')]
    operations = [migrations.RunPython(retire, migrations.RunPython.noop)]
