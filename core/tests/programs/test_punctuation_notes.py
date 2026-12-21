"""Uwagi Odkurzacza do sprawdzenia: cudzysłowy i nawiasy bez pary, sprzeczne znaki, kropka przed atrybucją;
droga uwag przez proces roboczy do strony zadania."""
import json
from io import BytesIO
from unittest.mock import patch

from django.test import SimpleTestCase, tag
from docx import Document

from core.odkurzacz_forms import DocumentConversionForm, OdkurzaczForm
from core.services.document_conversion_worker import main
from core.services.document_preparation import prepare_docx
from core.services.document_punctuation import NOTE_EXAMPLES, _story_findings, punctuation_notes
from core.views.programs import job_options

from .test_conversion_worker import WorkerDirectoryMixin
from .support import docx_with_paragraph_xml, saved, text_run, upload


def document(*paragraphs):
    result = Document()
    for text in paragraphs:
        result.add_paragraph(text)
    return saved(result)


class FindingTests(SimpleTestCase):
    def test_suspicious_places_are_found(self):
        cases = {
            'cudzysłów': (['Rzekł: „Idź.', 'Wyszedł.'], [('open_quote', 0, 7)]),
            'cudzysłów prosty': (['Rzekł: "Idź.'], [('open_quote', 0, 7)]),
            'cytat w cytacie': (['Rzekł: „Mam «Lalkę”.'], [('open_quote', 0, 12)]),
            'zamykający bez pary': (['Tak” rzekł.'], [('close_quote', 0, 3)]),
            'nawias': (['Kot (czarny spał.'], [('open_bracket', 0, 4)]),
            'nawias zamykający': (['Kot czarny) spał.'], [('close_bracket', 0, 10)]),
            'nowy cytat przy otwartym': (['Rzekł: „Idź.', 'Dodał: „Już.'], [('open_quote', 0, 7), ('open_quote', 1, 7)]),
            'sprzeczne znaki': (['Co?. Nie,. Tak.,'], [('conflicting', 0, 2), ('conflicting', 0, 8), ('conflicting', 0, 14)]),
            'mała litera po „. –”': (['– Tak. – wstał.'], [('dash_dot', 0, 5)]),
        }
        for label, (texts, expected) in cases.items():
            with self.subTest(label):
                self.assertEqual(_story_findings(texts), expected)

    def test_correct_text_gives_no_notes(self):
        cases = {
            'cytat z kilku akapitów': ['„Pierwszy.', '„Drugi.', '„Trzeci”.'],
            'cytat zamknięty w następnym akapicie': ['Rzekł: „Idź.', 'Szybko”.'],
            'wyliczenia': ['a) punkt', '1) punkt b) drugi', '(a) trzeci'],
            'emotikony i adresy': ['Ok :) no ;(', 'https://przyklad.pl/a_(b),.c'],
            'skróty, inicjały i liczby': ['M.in., itd., Jan K., lat 30.', 'Czy itp.? W 5., 6. rzędzie.'],
            'cale': ['Rura 5" i dalej.'],
            'dialog': ['– Tak… – odparł. – Nie?! – Wstał. – Kupił itd. – dodał.'],
            'separator': ['* * *', '…'],
        }
        for label, texts in cases.items():
            with self.subTest(label):
                self.assertEqual(_story_findings(texts), [])


@tag('docx')
class NoteTests(WorkerDirectoryMixin, SimpleTestCase):
    def test_one_note_per_kind_with_a_limited_number_of_excerpts(self):
        count = NOTE_EXAMPLES + 2
        notes = punctuation_notes(document(*['Kot (czarny spał na bardzo długim i miękkim zielonym dywanie.'] * count))
        self.assertEqual(len(notes), 1)
        self.assertTrue(notes[0].startswith(
            f'Do sprawdzenia – Niezamknięty nawias ({count}): Kot (czarny spał na bardzo… | '), notes[0])
        self.assertTrue(notes[0].endswith('| i jeszcze 2'), notes[0])

    def test_deleted_text_is_not_checked(self):
        source = docx_with_paragraph_xml(
            text_run('Tekst'), '<w:del w:id="1" w:author="A"><w:r><w:delText> (usunięty</w:delText></w:r></w:del>',
            '<w:moveFrom w:id="2" w:author="A">' + text_run(' „przeniesiony') + '</w:moveFrom>', text_run('.'))
        self.assertEqual(punctuation_notes(source), [])

    def test_notes_describe_the_cleaned_document_and_need_the_cleaner(self):
        """Miejsca poprawione przez Odkurzacz nie trafiają do uwag; bez Odkurzacza uwag nie ma."""
        source = document('Zapytał:"Co?" i (wyszedł.')
        for rules, expected in ((['quotes', 'after_punct'], 1), ([], 0)):
            notes = []
            with self.subTest(rules=rules), prepare_docx(BytesIO(source.getvalue()), cleaner_rules=rules, notes=notes):
                self.assertEqual(len(notes), expected)

    def test_worker_writes_notes_only_when_asked(self):
        """Paczki zgłoszeń ze skrzynki nie proszą o uwagi, programy na stronie – tak."""
        for asked in (True, False):
            with self.subTest(asked=asked):
                directory = self.directory
                (directory / 'source.docx').write_bytes(document('Kot (czarny spał.').getvalue())
                (directory / 'job.json').write_text(json.dumps({
                    'formats': [], 'include_docx': True, 'prepare': True, 'clean': True, 'normalize': False, 'title': 'x',
                    'punctuation_notes': asked}), encoding='utf-8')
                with patch('sys.argv', ['worker', str(directory)]):
                    self.assertEqual(main(), 0)
                warnings = directory / 'warnings.json'
                self.assertEqual(warnings.is_file(), asked)
                if asked:
                    self.assertIn('Niezamknięty nawias (1)', json.loads(warnings.read_text(encoding='utf-8'))[0])
                    warnings.unlink()

    def test_programs_with_the_cleaner_ask_for_notes(self):
        cases = {
            'odkurzacz': ('clean', OdkurzaczForm, {'rules': ['spaces']}, True),
            'konwersja z odkurzaczem': ('convert', DocumentConversionForm, {'formats': ['pdf'], 'use_cleaner': 'on'}, True),
            'konwersja bez odkurzacza': ('convert', DocumentConversionForm, {'formats': ['pdf']}, False),
        }
        for label, (action, form_class, data, expected) in cases.items():
            form = form_class(data, {'document': upload()})
            with self.subTest(label), patch('core.views.programs.ReplacementEntry.active_replacements', return_value=[]):
                self.assertTrue(form.is_valid(), form.errors)
                self.assertEqual(job_options(action, form).get('punctuation_notes', False), expected)
