"""Słownik tagów i gatunków: scalenie ma być prawdziwe – dawne aliasy (pozostałe po wcześniejszych scaleniach)
zamieniamy w tekstach i powieściach na nazwę główną i usuwamy (texts.vocabulary.collapse_aliases)."""
from django.db import migrations


def collapse(apps, schema_editor):
    from texts.vocabulary import collapse_aliases
    removed = collapse_aliases(apps.get_model('texts', 'VocabularyTerm'), apps.get_model('texts', 'Text'),
                               apps.get_model('texts', 'NovelProfile'))
    if removed:
        print(f'\n  Słownik: usunięto dawne aliasy po scaleniach: {removed}.')


class Migration(migrations.Migration):
    dependencies = [
        ('texts', '0046_polish_field_labels'),
    ]

    operations = [
        migrations.RunPython(collapse, migrations.RunPython.noop),
    ]
