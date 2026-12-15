"""Odkurzacz: czyszczenie DOCX we wszystkich częściach dokumentu (także nietypowe przebiegi i śledzone zmiany),
kontrola wzorców słownika zamian oraz strona programu z pobraniem wyniku."""
import threading
from io import BytesIO
from unittest.mock import patch
from zipfile import ZipFile

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, SimpleTestCase, TestCase, tag
from django.urls import reverse
from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_BREAK
from docx.oxml import OxmlElement, parse_xml
from docx.oxml.ns import nsdecls, qn
from docx.shared import RGBColor
from lxml import etree, html

from core.services import odkurzacz
from core.services import program_jobs as jobs
from core.services.document_images import linked_images_note
from core.services.document_preparation import prepare_docx
from core.services.odkurzacz import (
    ALL_EDITORIAL_RULES, DEFAULT_EDITORIAL_RULES, EDITORIAL_RULES, FORM_DEFAULT_EDITORIAL_RULES,
    ORTHOGRAPHY_2026_KEYS, CompiledReplacements, _compile_pattern, clean_docx, correct_editorial_text,
)
from fantazmaty.testing import create_member

from .support import (
    IMAGE_NAMESPACES, IMAGE_REL, LINKED_IMAGE, NOTE_PARTS, NUMBERING_OFF, PICTURE_DRAWING, IsolatedProgramDirsMixin,
    add_internal_link, add_page_break, add_simple_field, add_text_box, docx_bytes, docx_with_paragraph_xml,
    downloaded, downloaded_document, external_images, footnote_text, formatted_docx, noted_document, noted_text,
    run_program, saved, set_default_language, set_language, text_run, tracked_changes_document, upload,
    whole_document, with_footnote,
)


def soft_whitespace_document():
    """Twarde spacje, miękki enter i podział strony w akapicie, tabeli i nagłówku."""
    doc = Document()
    paragraph = doc.add_paragraph()
    run = paragraph.add_run('Ala\u00a0ma')
    run.bold = True
    run.add_break()
    run.add_text('kota\u202f!')
    paragraph.add_run().add_break(WD_BREAK.PAGE)
    doc.add_paragraph('Drugi akapit')
    doc.add_table(rows=1, cols=1).cell(0, 0).text = 'Tabela\u00a0A\nB'
    doc.sections[0].header.paragraphs[0].text = 'Nagłówek\u00a0A\nB'
    return saved(doc).getvalue()


@tag('docx')
class CleanDocxTests(SimpleTestCase):
    def test_correction_across_runs_also_covers_tables_and_headers(self):
        document = Document()
        para = document.add_paragraph()
        para.add_run('Ala ').bold = True
        para.add_run(' ma kota...').underline = True
        document.add_table(rows=1, cols=1).cell(0, 0).text = 'Bez  zmian...'
        document.sections[0].header.paragraphs[0].text = 'Nagłówek  bez zmian...'
        result = Document(clean_docx(saved(document), ['spaces', 'ellipsis']))
        self.assertEqual(result.paragraphs[0].text, 'Ala ma kota…')
        self.assertTrue(result.paragraphs[0].runs[0].bold)
        self.assertTrue(result.paragraphs[0].runs[1].underline)
        self.assertEqual(result.tables[0].cell(0, 0).text, 'Bez zmian…')
        self.assertEqual(result.sections[0].header.paragraphs[0].text, 'Nagłówek bez zmian…')
        self.assertFalse(result.paragraphs[0]._p.xpath('.//w:color | .//w:highlight'))

    def test_default_rules_cover_tables_headers_and_footnotes(self):
        result = clean_docx(whole_document(), sorted(DEFAULT_EDITORIAL_RULES))
        document = Document(BytesIO(result.getvalue()))
        self.assertEqual(document.paragraphs[0].text, 'Akapit główny.')
        self.assertEqual(document.tables[0].cell(0, 0).text, 'Lampa świeciła, lampa gasła.')
        self.assertEqual(document.sections[0].header.paragraphs[0].text, 'Nagłówek strony')
        self.assertIn('Przypis z lampą i lampą.', footnote_text(BytesIO(result.getvalue())))

    def test_all_rules_run(self):
        result = Document(clean_docx(BytesIO(docx_bytes('  Ala  ma kota...  ')), [key for key, _ in EDITORIAL_RULES]))
        self.assertEqual(result.paragraphs[0].text, 'Ala ma kota…')

    def test_oversize_text_is_rejected(self):
        with self.assertRaises(ValueError):
            clean_docx(BytesIO(docx_bytes('a' * 20001)), ['spaces'])

    def test_tabs_are_replaced_with_single_spaces(self):
        """Tabulatory w akapicie → spacja; tabulator na początku akapitu zawsze daje wcięcie akapitowe."""
        text = '\tAla\tma \t kota\t\t'
        result = Document(clean_docx(BytesIO(docx_bytes(text)), ['tabs']))
        self.assertEqual(result.paragraphs[0].text, 'Ala ma kota ')
        self.assertFalse(result.paragraphs[0]._p.xpath('.//w:tab'))
        unchanged = Document(clean_docx(BytesIO(docx_bytes(text)), []))
        self.assertEqual(unchanged.paragraphs[0].text, text[1:])
        for document in (result, unchanged):
            self.assertGreater(document.paragraphs[0].paragraph_format.first_line_indent, 0)

    def test_dialogue_spaces_survive_internal_docx_markers(self):
        """Regresja: znaczniki proofErr/bookmark między przebiegami gubiły spację przed półpauzą."""
        cases = (
            ('viraptorka', ' – pochwalił.'),
            ('rozumiemy.', ' – W jej głos'),
            ('pszczół.', ' – Roześmiała się'),
            ('viraptorka – ', 'pochwalił.'),
        )
        rules = ['hyphen_dash', 'dash_spaces', 'trim', 'before_punct', 'after_punct']
        for marker in ('proofErr', 'bookmarkStart', 'bookmarkEnd'):
            for left, right in cases:
                with self.subTest(marker=marker, left=left):
                    document = Document()
                    paragraph = document.add_paragraph()
                    paragraph.add_run(left).bold = True
                    paragraph._p.append(OxmlElement('w:' + marker))
                    paragraph.add_run(right).italic = True
                    result = Document(clean_docx(saved(document), rules))
                    self.assertEqual(result.paragraphs[0].text, left + right)
                    self.assertTrue(result.paragraphs[0].runs[0].bold)
                    self.assertTrue(result.paragraphs[0].runs[-1].italic)

    def test_soft_whitespace_keeps_paragraphs_page_breaks_formatting_and_cleans_tables(self):
        with prepare_docx(BytesIO(soft_whitespace_document()), use_cleaner=True, cleaner_rules=['spaces'],
                          remove_soft_whitespace=True) as stream:
            doc = Document(stream)
        self.assertEqual([p.text for p in doc.paragraphs[:2]], ['Ala ma', 'kota !'])
        self.assertEqual(len(doc.paragraphs), 3)
        self.assertTrue(doc.paragraphs[0].runs[0].bold)
        self.assertEqual(len(doc.element.xpath('//w:br[@w:type="page"]')), 1)
        self.assertEqual(len(doc.element.xpath('//w:br[not(@w:type) or @w:type="textWrapping"]')), 0)
        self.assertEqual([p.text for p in doc.tables[0].cell(0, 0).paragraphs], ['Tabela A', 'B'])
        self.assertEqual([p.text for p in doc.sections[0].header.paragraphs], ['Nagłówek A', 'B'])


@tag('docx')
class CleanDocxMarkerAndOrderTests(SimpleTestCase):
    """Znaczniki Worda bez treści nie dzielą zdania, a Odkurzacz działa po usunięciu miękkich spacji."""

    def test_zero_width_word_markers_do_not_split_the_sentence(self):
        """Regresja: proofErr/zakładka/lastRenderedPageBreak przerywały korektę („domu  .Potem”)."""
        for marker, inside_run in (('proofErr', False), ('bookmarkStart', False), ('commentRangeStart', False),
                                   ('lastRenderedPageBreak', True)):
            with self.subTest(marker=marker):
                document = Document()
                paragraph = document.add_paragraph()
                paragraph.add_run('Wrócił do domu ').bold = True
                element = OxmlElement('w:' + marker)
                if inside_run:
                    run = paragraph.add_run()
                    run._r.append(element)
                    run.add_text(' .potem')
                else:
                    paragraph._p.append(element)
                    paragraph.add_run(' .potem')
                result = Document(clean_docx(saved(document), FORM_DEFAULT_EDITORIAL_RULES))
                self.assertEqual(result.paragraphs[0].text, 'Wrócił do domu. Potem')
                self.assertTrue(result.paragraphs[0].runs[0].bold)
                self.assertEqual(len(result.paragraphs[0]._p.xpath('.//w:' + marker)), 1)

    def test_cleaner_after_soft_whitespace_removal_uses_only_plain_spaces(self):
        """Decyzja właściciela: także po zamianie miękkich enterów nigdzie nie ma spacji nierozdzielających."""
        document = Document()
        run = document.add_paragraph().add_run('Był w\u00a0domu i ogrodzie,')
        run.add_break()
        run.add_text('miał\u00a012345 zł.')
        with prepare_docx(saved(document), use_cleaner=True, cleaner_rules=list(FORM_DEFAULT_EDITORIAL_RULES),
                          remove_soft_whitespace=True) as stream:
            result = Document(stream)
        self.assertEqual([p.text for p in result.paragraphs],
                         ['Był w domu i ogrodzie,', 'miał 12 345 zł.'])


@tag('docx')
class CleanDocxStructureTests(SimpleTestCase):
    """Odkurzacz nie zmienia pól Worda ani pustych akapitów, które niosą układ dokumentu."""

    def test_field_code_and_result_are_left_alone(self):
        document = Document()
        paragraph = document.add_paragraph()
        paragraph.add_run('Przed  polem ')
        for kind, text in (('begin', None), (None, ' HYPERLINK  "x" '), ('separate', None), (None, 'Wynik  pola'),
                           ('end', None)):
            run = paragraph.add_run()
            if kind:
                marker = OxmlElement('w:fldChar')
                marker.set(qn('w:fldCharType'), kind)
                run._r.append(marker)
            else:
                code = OxmlElement('w:instrText' if 'HYPERLINK' in text else 'w:t')
                code.text = text
                code.set(qn('xml:space'), 'preserve')
                run._r.append(code)
        paragraph.add_run(' i  po nim')
        result = Document(clean_docx(saved(document), ['spaces']))
        self.assertEqual(result.paragraphs[0].text, 'Przed polem Wynik  pola i po nim')
        self.assertEqual(result.paragraphs[0]._p.xpath('.//w:instrText/text()'), [' HYPERLINK  "x" '])

    def test_empty_paragraphs_with_layout_are_kept(self):
        document = Document()
        document.add_paragraph('A')
        document.add_paragraph(' \u00a0').add_run().add_tab()
        document.add_paragraph()                                            # usuwany: drugi pusty z rzędu
        document.add_paragraph().paragraph_format.page_break_before = True  # podział strony
        document.add_paragraph('', style='List Number')                      # numeracja
        document.add_paragraph().add_run().add_break(WD_BREAK.PAGE)          # treść inna niż tekst
        bookmarked = document.add_paragraph()
        bookmarked._p.append(OxmlElement('w:bookmarkStart'))
        document.add_paragraph()
        document.add_table(rows=1, cols=1)
        document.add_paragraph()
        document.add_paragraph('B')
        result = Document(clean_docx(saved(document), ['empty_paragraphs']))
        self.assertEqual(len(result.paragraphs), len(document.paragraphs) - 1)
        self.assertEqual(result.paragraphs[2].paragraph_format.page_break_before, True)

    def test_empty_list_items_follow_the_outline_rule(self):
        """Drugi pusty akapit z rzędu zostaje, gdy jest punktem listy według reguły list (document_styles) – także
        z numeracją ze stylu; z wyłączoną numeracją (numId 0) albo numPr bez numId to zwykły pusty akapit."""
        for label, style, own, kept in (('numeracja ze stylu', 'List Number', '', True),
                                        ('numId 0', None, NUMBERING_OFF, False),
                                        ('numPr bez numId', None, '<w:numPr><w:ilvl w:val="0"/></w:numPr>', False)):
            with self.subTest(label):
                document = Document()
                document.add_paragraph('A')
                document.add_paragraph()
                empty = document.add_paragraph(style=style)
                if own:
                    empty._p.get_or_add_pPr().append(parse_xml(own.replace('<w:numPr>', f'<w:numPr {nsdecls("w")}>')))
                document.add_paragraph('B')
                result = Document(clean_docx(saved(document), ['empty_paragraphs']))
                self.assertEqual(len(result.paragraphs), 4 if kept else 3)

    def test_unknown_rule_is_refused(self):
        with self.assertRaisesMessage(ValueError, 'Nieznana reguła'):
            clean_docx(BytesIO(docx_bytes()), ['nieznana'])


W_DEL, W_INS = qn('w:del'), qn('w:ins')
DELETIONS, INSERTIONS = (W_DEL, qn('w:moveFrom')), (W_INS, qn('w:moveTo'))


def _resolve_revisions(root, accept, authors=None):
    """Programowe „Zaakceptuj wszystkie” / „Odrzuć wszystkie” zmiany w drzewie XML jednej części.

    authors – tylko zmiany tych autorów (np. odrzucenie samych poprawek Odkurzacza). Obsługuje wstawki,
    usunięcia i przeniesienia tekstu oraz wstawione i usunięte znaki akapitu.
    """
    def chosen(element):
        return authors is None or element.get(qn('w:author')) in authors

    for paragraph in list(root.iter(qn('w:p'))):
        mark = paragraph.find(f"{qn('w:pPr')}/{qn('w:rPr')}")
        changes = [] if mark is None else [
            change for change in mark if change.tag in DELETIONS + INSERTIONS and chosen(change)]
        for change in changes:
            mark.remove(change)
        following = paragraph.getnext()
        # Usunięty znak akapitu po przyjęciu (wstawiony – po odrzuceniu): treść łączy się z następnym akapitem.
        if any((change.tag in DELETIONS) == accept for change in changes) \
                and following is not None and following.tag == qn('w:p'):
            position = 1 if following.find(qn('w:pPr')) is not None else 0
            for child in [child for child in paragraph if child.tag != qn('w:pPr')]:
                following.insert(position, child)
                position += 1
            paragraph.getparent().remove(paragraph)
    remove, unwrap = (DELETIONS, INSERTIONS) if accept else (INSERTIONS, DELETIONS)
    for element in [element for element in root.iter(*remove) if chosen(element)]:
        if element.getparent() is not None:
            element.getparent().remove(element)
    for element in [element for element in root.iter(*unwrap) if chosen(element)]:
        for child in list(element):
            element.addprevious(child)
        element.getparent().remove(element)
    for node in root.iter(qn('w:delText')):
        if not any(ancestor.tag in DELETIONS for ancestor in node.iterancestors()):
            node.tag = qn('w:t')


def _story_texts(stream, resolve=None):
    """Teksty akapitów wszystkich części (treść, tabele, pola tekstowe, nagłówki, stopki, przypisy)."""
    from docx.text.paragraph import Paragraph

    from core.services.document_stories import document_stories
    stream.seek(0)
    stories, _ = document_stories(Document(stream))
    texts = []
    for story in stories:
        if resolve is not None:
            _resolve_revisions(story.root, accept=resolve == 'accept')
        texts.append([Paragraph(element, None).text for element in story.root.iter(qn('w:p'))])
    return texts


def _revisions(stream):
    stream.seek(0)
    with ZipFile(stream) as archive:
        parts = {name: archive.read(name) for name in archive.namelist() if name.endswith('.xml')}
    from lxml import etree
    found = []
    for name, data in parts.items():
        root = etree.fromstring(data)
        found.extend((name, element) for element in root.iter(W_DEL, W_INS))
    return found


@tag('docx')
class TrackChangesTests(SimpleTestCase):
    """track_changes=True: poprawki jako śledzone zmiany Worda we wszystkich częściach dokumentu."""

    rules = sorted(ALL_EDITORIAL_RULES)

    def test_accept_all_gives_the_untracked_result_and_reject_all_the_original(self):
        source = tracked_changes_document().getvalue()
        untracked = clean_docx(BytesIO(source), self.rules)
        tracked = clean_docx(BytesIO(source), self.rules, track_changes=True)
        Document(BytesIO(tracked.getvalue()))  # wynik otwiera się ponownie
        expected = _story_texts(untracked, 'accept')
        self.assertEqual(_story_texts(BytesIO(tracked.getvalue()), 'accept'), expected)
        self.assertEqual(_story_texts(BytesIO(tracked.getvalue()), 'reject'),
                         _story_texts(BytesIO(source), 'reject'))
        # Zmieniły się wszystkie części: treść, tabela, pole tekstowe, nagłówek, stopka, przypis.
        changed_parts = {name for name, element in _revisions(BytesIO(tracked.getvalue()))
                         if element.get(qn('w:author')) == 'Odkurzacz'}
        self.assertTrue({'word/document.xml', 'word/footnotes.xml'} <= changed_parts)
        self.assertTrue(any('header' in name for name in changed_parts))
        self.assertTrue(any('footer' in name for name in changed_parts))
        self.assertIn('Tabela z kropkami…', expected[0])
        self.assertIn('Pole tekstowe…', expected[0])

    def test_revision_ids_are_unique_and_attributes_complete(self):
        tracked = clean_docx(tracked_changes_document(), self.rules, track_changes=True)
        revisions = _revisions(tracked)
        ours = [element for _, element in revisions if element.get(qn('w:author')) == 'Odkurzacz']
        self.assertGreater(len(ours), 10)
        ids = [element.get(qn('w:id')) for _, element in revisions]
        self.assertEqual(len(ids), len(set(ids)))
        # Także względem innych identyfikatorów (zakładki, przypisy, istniejąca wstawka w:id=9).
        self.assertTrue(all(int(element.get(qn('w:id'))) > 9 for element in ours))
        for element in ours:
            self.assertRegex(element.get(qn('w:date')), r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$')
        self.assertTrue(any(element.get(qn('w:author')) == 'Redakcja' for _, element in revisions))
        with ZipFile(tracked) as archive:
            self.assertNotIn('word/comments.xml', archive.namelist())

    def test_changes_keep_run_formatting_and_are_word_granular(self):
        document = Document()
        paragraph = document.add_paragraph()
        paragraph.add_run('Ala  ma ').bold = True
        paragraph.add_run('kota... Potem karnistrami.').italic = True
        result = Document(clean_docx(saved(document), ['spaces', 'ellipsis', 'user_word_corrections'],
                                     track_changes=True))
        p = result.paragraphs[0]._p
        deleted = [(node.text, node.getparent().find(qn('w:rPr'))) for node in p.iter(qn('w:delText'))]
        inserted = [(node.text, node.getparent().find(qn('w:rPr'))) for node in p.xpath('./w:ins//w:t')]
        self.assertEqual([text for text, _ in deleted], [' ', '...', 'karnistrami'])
        self.assertEqual([text for text, _ in inserted], ['…', 'kanistrami'])
        self.assertIsNotNone(deleted[0][1].find(qn('w:b')))
        self.assertTrue(all(props.find(qn('w:i')) is not None for _, props in deleted[1:] + inserted))
        # Niezmieniony tekst zostaje w zwykłych przebiegach z formatowaniem źródła.
        self.assertEqual(result.paragraphs[0].text, 'Ala ma kota Potem .')
        self.assertTrue(result.paragraphs[0].runs[0].bold)

    def test_single_character_change_marks_only_that_word(self):
        result = Document(clean_docx(BytesIO(docx_bytes('Długi akapit, w którym Ona coś robi.')), ['pronouns_lower'],
                                     track_changes=True))
        p = result.paragraphs[0]._p
        self.assertEqual(p.xpath('.//w:delText/text()'), ['Ona'])
        self.assertEqual(p.xpath('./w:ins//w:t/text()'), ['ona'])

    def test_tabs_and_text_in_one_run_are_tracked(self):
        result = clean_docx(BytesIO(docx_bytes('\tAla\t \tma')), ['tabs', 'trim'], track_changes=True)
        self.assertEqual(_story_texts(result, 'accept')[0], ['Ala ma'])
        self.assertEqual(_story_texts(result, 'reject')[0], ['\tAla\t \tma'])
        self.assertTrue(Document(BytesIO(result.getvalue())).paragraphs[0]._p.xpath('./w:del/w:r/w:tab'))

    def test_empty_paragraph_merge_is_a_tracked_paragraph_deletion(self):
        document = Document()
        for text in ('A', '', '  ', '', 'B', '', 'C'):
            document.add_paragraph(text)
        source = saved(document).getvalue()
        rules = ['empty_paragraphs', 'trim']
        untracked = clean_docx(BytesIO(source), rules)
        tracked = clean_docx(BytesIO(source), rules, track_changes=True)
        self.assertEqual(_story_texts(tracked, 'accept'), _story_texts(untracked))
        self.assertEqual(_story_texts(tracked, 'accept')[0], ['A', '', 'B', '', 'C'])
        self.assertEqual(_story_texts(tracked, 'reject')[0], ['A', '', '  ', '', 'B', '', 'C'])
        paragraphs = Document(BytesIO(tracked.getvalue())).paragraphs
        self.assertEqual(len(paragraphs), 7)
        self.assertEqual([bool(p._p.xpath('./w:pPr/w:rPr/w:del')) for p in paragraphs],
                         [False, True, True, False, False, False, False])

    def test_without_changes_the_document_has_no_revisions(self):
        tracked = clean_docx(BytesIO(docx_bytes('Tekst bez zmian.')), self.rules, track_changes=True)
        self.assertEqual(_revisions(tracked), [])


@tag('docx')
class CleanerSummaryTests(SimpleTestCase):
    def test_summary_counts_changes_per_rule_without_changing_the_result(self):
        source = tracked_changes_document().getvalue()
        rules = sorted(ALL_EDITORIAL_RULES)
        summary = {'stare': 1}
        counted = clean_docx(BytesIO(source), rules, summary=summary)
        plain = clean_docx(BytesIO(source), rules)
        self.assertEqual(_story_texts(counted), _story_texts(plain))
        # Słownik jest uzupełniany (inne kroki mogą dopisać swoje klucze).
        self.assertEqual(summary.pop('stare'), 1)
        self.assertEqual(summary['empty_paragraphs'], 3)
        self.assertEqual(summary['user_word_corrections'], 1)
        self.assertEqual(summary['dates_times'], 1)
        self.assertEqual(summary['ellipsis'], 5)  # akapit, tabela, pole tekstowe (kopia zapasowa liczona raz), stopka, przypis
        self.assertEqual(summary.pop('replacements'), [{'source': 'karnistrami', 'target': 'kanistrami', 'count': 1}])
        self.assertTrue(all(value > 0 for value in summary.values()))
        # Poza regułami: cichy krok wcięcia akapitowego zamiast tabulatora na początku akapitu.
        self.assertLessEqual(set(summary), set(rules) | {'tab_indents'})

    def test_counts_for_simple_text(self):
        summary = {}
        clean_docx(BytesIO(docx_bytes('Ala  ma  kota... i psa.')), ['spaces', 'ellipsis', 'quotes'],
                   summary=summary)
        self.assertEqual(summary, {'spaces': 2, 'ellipsis': 1})
        summary = {}
        clean_docx(BytesIO(docx_bytes('Bez zmian.')), ['spaces'], summary=summary)
        self.assertEqual(summary, {})

    def test_summary_also_counts_tracked_changes(self):
        summary = {}
        clean_docx(BytesIO(docx_bytes('Dnia 1.2.2025 o 9:5 wrócił.')), ['dates_times'], track_changes=True,
                   summary=summary)
        self.assertEqual(summary, {'dates_times': 1})


@tag('docx')
class LanguageTests(SimpleTestCase):
    """Decyzja właściciela: cały dokument jest polski – oznaczenia innego języka niczego nie wyłączają."""

    rules = ['spaces', 'ellipsis', 'user_word_corrections', 'pronouns_lower']

    def test_text_marked_with_another_language_is_cleaned_too(self):
        document = Document()
        set_default_language(document, 'pl-PL')
        set_language(document.styles['Quote'].element, 'en-GB')
        paragraph = document.add_paragraph()
        paragraph.add_run('Mówił  wtedy... ')
        set_language(paragraph.add_run('Tonic  water...'), 'en-US')
        paragraph.add_run(' i  tonicem...')
        document.add_paragraph('To  be...', style='Quote')
        header = document.sections[0].header.paragraphs[0]
        set_language(header.add_run('Running  head...'), 'en-US')
        for track_changes in (False, True):
            with self.subTest(track_changes=track_changes):
                stream = clean_docx(saved(document), self.rules, track_changes=track_changes)
                texts = _story_texts(stream, 'accept')
                self.assertEqual(texts[0], ['Mówił wtedy… Tonik water… i tonikiem…', 'To be…'])
                self.assertIn('Running head…', [text for story in texts[1:] for text in story])


@tag('docx')
class CleanerR7Tests(SimpleTestCase):
    """Poprawki po przeglądzie r6: spacje nierozdzielające, podsumowanie zamian, śledzone zmiany, podział strony."""

    @staticmethod
    def nbsp_document():
        document = Document()
        paragraph = document.add_paragraph('Był\u00a0w\u202fdomu\u2007i ')
        add_internal_link(paragraph, 'x', 'w\u00a0łączu')
        document.add_table(rows=1, cols=1).cell(0, 0).text = 'Tabela\u00a0z'
        add_text_box(document.add_paragraph('Przed.'), 'Pole\u00a0z')
        document.sections[0].header.paragraphs[0].text = 'Nagłówek\u00a0a'
        document.sections[0].footer.paragraphs[0].text = 'Stopka\u202fo'
        return with_footnote(document, 'Przypis\u00a0w')

    def test_existing_nonbreaking_spaces_become_plain_spaces_in_every_part(self):
        source = self.nbsp_document().getvalue()
        for rules, track_changes in ((['spaces'], False), (['spaces'], True), ([], False),
                                     (sorted(ALL_EDITORIAL_RULES), True)):
            with self.subTest(rules=rules[:1], track_changes=track_changes):
                summary = {}
                result = clean_docx(BytesIO(source), rules, track_changes=track_changes, summary=summary)
                with ZipFile(result) as archive:
                    xml = ''.join(archive.read(name).decode() for name in archive.namelist() if name.endswith('.xml'))
                for character in '\u00a0\u202f\u2007':
                    self.assertNotIn(character, xml)
                texts = [text for story in _story_texts(result, 'accept') for text in story]
                for expected in ('Był w domu i w łączu', 'Tabela z', 'Pole z', 'Nagłówek a', 'Stopka o', 'Przypis w'):
                    self.assertIn(expected, texts)
                # Zamiana jest cicha (bez tysięcy niewidocznych zmian) i liczona raz, bez kopii zapasowej pola.
                self.assertFalse(_revisions(result))
                self.assertEqual(summary.get('nonbreaking_spaces'), 9)

    def test_special_spaces_dashes_and_hyphens_in_docx(self):
        """Zadanie 15: w wyniku nie zostaje żaden znak specjalny; spacje zamieniane cicho i liczone
        w nonbreaking_spaces (także wąska, półfiretowa itd.), kreski jako zmiany dash_style."""
        spaces = '\u00a0\u202f\u2009\u2002\u2003\u2008\u200a\u205f'
        document = Document()
        document.add_paragraph('\u2014 Mróz\u2009\u22125\u202f°C \u2015 rzekł, lata 1990\u20121995.')
        document.add_paragraph('Biało\u2010czerwony i\u2002PRL\u2011u, 5\u00a0kg,\u2003J.\u2008Kowalski\u200a'
                               'i\u205f2025 r., odku\u00adrza\u200bcz.')
        source = saved(document).getvalue()
        expected = ['– Mróz –5 °C – rzekł, lata 1990–1995.',
                    'Biało-czerwony i PRL-u, 5 kg, J. Kowalski i 2025 r., odkurzacz.']
        for track_changes in (False, True):
            with self.subTest(track_changes=track_changes):
                summary = {}
                result = clean_docx(BytesIO(source), FORM_DEFAULT_EDITORIAL_RULES, track_changes=track_changes,
                                    summary=summary)
                self.assertEqual(_story_texts(result, 'accept')[0], expected)
                self.assertEqual(summary['nonbreaking_spaces'], 8)
                self.assertEqual(summary['dash_style'], 6)
                self.assertEqual(summary['invisible_chars'], 2)
                revised = ''.join(node.text or '' for _, element in _revisions(result)
                                  for node in element.iter(qn('w:delText'), qn('w:t')))
                # Śledzone zmiany obejmują kreski i niewidoczne znaki, ale nie spacje (te są zamieniane cicho).
                self.assertEqual(bool(revised), track_changes)
                self.assertFalse(set(revised) & set(spaces))
        # Bez reguł spacje i tak stają się zwykłe (decyzja właściciela); kreski zostają.
        summary = {}
        texts = _story_texts(clean_docx(BytesIO(source), [], summary=summary))[0]
        self.assertEqual(texts[0], '\u2014 Mróz \u22125 °C \u2015 rzekł, lata 1990\u20121995.')
        self.assertEqual(summary, {'nonbreaking_spaces': 8})

    def test_summary_lists_dictionary_replacements(self):
        document = Document()
        document.add_paragraph('Mentlikiem jechał, Mentlikiem wrócił, mentlikiem też. Niechcąco.')
        add_text_box(document.add_paragraph('Pole'), 'Mentlikiem w polu.')
        summary = {}
        clean_docx(saved(document), ['user_word_corrections'], summary=summary)
        self.assertEqual(summary['replacements'], [
            {'source': 'Mentlikiem', 'target': 'Mętlikiem', 'count': 3},
            {'source': 'mentlikiem', 'target': 'mętlikiem', 'count': 1},
            {'source': 'Niechcąco', 'target': 'Niechcący', 'count': 1},
        ])
        self.assertEqual(summary['user_word_corrections'], 5)
        summary = {}
        clean_docx(saved(document), ['spaces'], summary=summary)
        self.assertNotIn('replacements', summary)

    def test_paragraph_mark_deleted_earlier_is_not_deleted_twice(self):
        document = Document()
        for text in ('A', '', '', 'B'):
            document.add_paragraph(text)
        mark = document.paragraphs[1]._p.get_or_add_pPr()
        properties = OxmlElement('w:rPr')
        properties.append(OxmlElement('w:del', {qn('w:id'): '3', qn('w:author'): 'Redakcja',
                                                qn('w:date'): '2026-01-01T00:00:00Z'}))
        mark.append(properties)
        result = clean_docx(saved(document), ['empty_paragraphs'], track_changes=True)
        paragraphs = Document(result).paragraphs
        self.assertEqual([len(p._p.xpath('./w:pPr/w:rPr/w:del')) for p in paragraphs], [0, 1, 0, 0])

    def test_split_runs_get_unique_formatting_revision_ids(self):
        document = Document()
        run = document.add_paragraph().add_run('Ala  ma  kota...')
        change = OxmlElement('w:rPrChange', {qn('w:id'): '5', qn('w:author'): 'Redakcja',
                                              qn('w:date'): '2026-01-01T00:00:00Z'})
        change.append(OxmlElement('w:rPr'))
        run._r.get_or_add_rPr().append(change)
        result = clean_docx(saved(document), ['spaces', 'ellipsis'], track_changes=True)
        with ZipFile(result) as archive:
            root = etree.fromstring(archive.read('word/document.xml'))
        ids = [node.get(qn('w:id')) for node in root.iter() if node.get(qn('w:id')) is not None]
        self.assertGreater(len(root.findall('.//' + qn('w:rPrChange'))), 1)
        self.assertEqual(len(ids), len(set(ids)))

    def test_text_after_a_page_break_at_paragraph_start_is_trimmed_like_a_paragraph_start(self):
        for track_changes in (False, True):
            with self.subTest(track_changes=track_changes):
                document = Document()
                paragraph = document.add_paragraph()
                paragraph.add_run().add_break(WD_BREAK.PAGE)
                paragraph.add_run('  - Wiem  tak. ')
                add_page_break(document.add_paragraph('Koniec. '))
                result = clean_docx(saved(document), FORM_DEFAULT_EDITORIAL_RULES, track_changes=track_changes)
                texts = _story_texts(result, 'accept')[0]
                self.assertEqual([text.strip('\n') for text in texts], ['– Wiem tak.', 'Koniec.'])
                self.assertEqual(len(Document(result).element.xpath('//w:br[@w:type="page"]')), 2)


@tag('docx')
class OdkurzaczPageTests(IsolatedProgramDirsMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.member = create_member('member', 'Redaktor')
        cls.outsider = get_user_model().objects.create_user('outsider', 'outsider@example.com')

    def setUp(self):
        super().setUp()
        self.url = reverse('core:programs')
        self.client.force_login(self.member)

    def test_page_has_all_rules_and_submit_above_them(self):
        response = self.client.get(self.url)
        self.assertContains(response, 'Odkurzacz')
        self.assertContains(response, 'name="rules"', count=len(EDITORIAL_RULES))
        checked = sum(' checked' in str(checkbox.tag()) for checkbox in response.context['form']['rules'])
        self.assertEqual(checked, len(FORM_DEFAULT_EDITORIAL_RULES))
        self.assertNotContains(response, 'gifrific')
        page = response.content.decode()
        self.assertLess(page.index('Odkurz i pobierz DOCX'), page.index('<legend>Opcje korekty'))
        self.assertIn('odkurzacz-upload', page)

    def test_access_and_csrf(self):
        self.client.logout()
        self.assertEqual(self.client.get(self.url).status_code, 302)
        self.assertEqual(self.client.post(self.url, {'document': upload()}).status_code, 302)
        self.client.force_login(self.outsider)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.client.post(self.url, {'document': upload()}).status_code, 403)
        secure_client = Client(enforce_csrf_checks=True)
        secure_client.force_login(self.member)
        self.assertEqual(secure_client.post(self.url, {'document': upload()}).status_code, 403)

    def test_invalid_uploads_and_rules(self):
        for data in ({}, {'document': upload(b'bad')}, {'document': upload(name='tekst.txt')},
                     {'document': upload(), 'rules': ['unknown']}):
            with self.subTest(keys=list(data)):
                response = self.client.post(self.url, data)
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.context['form'].errors)
                self.assertFalse(response.streaming)

    def test_download_uses_selected_rules(self):
        response = run_program(self.client, {'document': upload(), 'rules': ['spaces']})
        self.assertEqual(response.status_code, 200)
        self.assertIn('tekst_odkurzony.docx', response['Content-Disposition'])
        self.assertIn('private', response['Cache-Control'])
        self.assertIn('no-store', response['Cache-Control'])
        self.assertEqual(downloaded_document(response).paragraphs[0].text, 'Ala ma kota...')

    def test_no_rules_preserves_text_and_formatting(self):
        document = Document()
        run = document.add_paragraph().add_run('Ala  ma kota...')
        run.bold = True
        run.underline = True
        run.font.color.rgb = RGBColor(12, 34, 56)
        response = run_program(self.client, {'document': upload(saved(document).getvalue())})
        run = downloaded_document(response).paragraphs[0].runs[0]
        self.assertEqual(run.text, 'Ala  ma kota...')
        self.assertTrue(run.bold)
        self.assertTrue(run.underline)
        self.assertEqual(run.font.color.rgb, RGBColor(12, 34, 56))

    def test_without_formatting_option_font_and_alignment_stay(self):
        response = run_program(self.client, {'document': upload(formatted_docx()), 'rules': ['spaces']})
        doc = downloaded_document(response)
        self.assertEqual(doc.paragraphs[0].runs[0].font.size.pt, 17)
        self.assertEqual(doc.paragraphs[0].alignment, WD_ALIGN_PARAGRAPH.LEFT)

    def test_formatting_option_applies_mailbox_typography_with_and_without_rebuild(self):
        for rebuild in (False, True):
            with self.subTest(rebuild=rebuild):
                data = {'document': upload(formatted_docx()), 'normalize_formatting': 'on', 'rules': ['spaces']}
                if rebuild:
                    data['rebuild'] = 'on'
                response = run_program(self.client, data)
                self.assertEqual(response.status_code, 200)
                first, center = downloaded_document(response).paragraphs
                self.assertEqual(first.text, 'Ala ma kota.')
                self.assertEqual(first.runs[0].font.name, 'Times New Roman')
                self.assertEqual(first.runs[0].font.size.pt, 12)
                self.assertTrue(first.runs[0].italic)
                self.assertEqual(first.alignment, WD_ALIGN_PARAGRAPH.JUSTIFY)
                self.assertEqual(first.paragraph_format.line_spacing, 1.5)
                self.assertEqual(center.alignment, WD_ALIGN_PARAGRAPH.CENTER)
                self.assertEqual(center.paragraph_format.first_line_indent, 0)

    def test_failure_is_reported_on_the_job_page(self):
        with patch('core.services.program_jobs.convert_document', side_effect=ValueError('bad package')):
            response = run_program(self.client, {'document': upload(), 'rules': ['spaces']})
        self.assertContains(response, 'Nie udało się przetworzyć dokumentu')
        self.assertContains(response, 'Wróć do programów')
        self.assertNotIn('bad package', response.content.decode())

    def test_soft_whitespace_checkbox_reaches_cleaner_and_conversion_worker(self):
        response = run_program(self.client, {
            'document': SimpleUploadedFile('tekst.docx', soft_whitespace_document()),
            'remove_soft_whitespace': 'on',
        })
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('\u00a0', downloaded_document(response).paragraphs[0].text)
        response = run_program(self.client, {
            'program_action': 'convert',
            'convert-document': SimpleUploadedFile('tekst.docx', soft_whitespace_document()),
            'convert-formats': ['epub'],
            'convert-use_cleaner': 'on',
            'convert-remove_soft_whitespace': 'on',
        })
        self.assertEqual(response.status_code, 200)
        with ZipFile(BytesIO(downloaded(response))) as archive:
            content = archive.read('EPUB/content.xhtml')
        self.assertEqual(
            [p.text_content().strip() for p in html.fromstring(content).xpath('//p')][:2],
            ['Ala ma', 'kota!'],  # Odkurzacz usuwa też spację przed wykrzyknikiem.
        )

    def test_linked_image_is_unlinked_instead_of_refusing_the_file(self):
        """Regresja: plik z obrazem połączonym z plikiem zewnętrznym był odrzucany („Osadź go w DOCX”). Odkurzacz
        (także z przebudową) i konwersja usuwają link razem z obrazem, a strona wyniku podaje osobną uwagę."""
        from docx.oxml import parse_xml
        document = Document()
        paragraph = document.add_paragraph('Tekst  z obrazem ')
        rid = document.part.relate_to(LINKED_IMAGE, IMAGE_REL, is_external=True)
        paragraph._p.append(parse_xml(
            f'<w:r {IMAGE_NAMESPACES}>{PICTURE_DRAWING.format(id=7, rid=rid).replace("r:embed=", "r:link=")}</w:r>'))
        data = saved(document).getvalue()
        for label, fields in (
                ('Odkurzacz', {'program_action': 'clean', 'document': 'tekst.docx', 'rules': ['spaces']}),
                ('Odkurzacz z przebudową', {'program_action': 'clean', 'document': 'tekst.docx', 'rules': ['spaces'],
                                            'rebuild': 'on'}),
                ('konwersja', {'program_action': 'convert', 'convert-document': 'tekst.docx',
                               'convert-formats': ['epub']})):
            with self.subTest(label):
                fields = {key: SimpleUploadedFile(value, data) if key.endswith('document') else value
                          for key, value in fields.items()}
                with patch.object(jobs, 'launch'):
                    response = self.client.post(self.url, fields, HTTP_X_PROGRAM_JOB='1')
                self.assertEqual(response.status_code, 202, response.content)
                url = response.json()['url']
                jobs.execute(next(jobs.root().iterdir()))
                state = self.client.get(url).json()
                self.assertEqual((state['state'], state['removed_images']), ('done', 0), state)
                self.assertEqual(state['warnings'][0], linked_images_note(1))
                result = BytesIO(downloaded(self.client.get(url + '?download=1')))
                if label == 'konwersja':
                    self.assertIn('Tekst  z obrazem', ZipFile(result).read('EPUB/content.xhtml').decode())
                    continue
                self.assertEqual(external_images(result), [])
                self.assertEqual(Document(result).paragraphs[0].text.strip(), 'Tekst z obrazem')


@tag('docx')
class CleanerR9Tests(SimpleTestCase):
    """Runda 9: korekta widzi tekst w cudzych wstawkach, hiperłączach i kontrolkach; usunięty tekst
    nie przerywa zdania; miękki enter to brzeg linii."""

    W = ('xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
         'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"')

    @staticmethod
    def text_run(text):
        return f'<w:r><w:t xml:space="preserve">{text}</w:t></w:r>'

    def document(self, inner):
        from docx.oxml import parse_xml
        document = Document()
        body = document.element.body
        body.insert(len(body) - 1, parse_xml(f'<w:p {self.W}>{inner}</w:p>'))
        return document

    @staticmethod
    def visible_text(document):
        parts = []
        for node in document.element.body.iter():
            if node.tag == qn('w:t'):
                parts.append(node.text or '')
            elif node.tag in (qn('w:br'), qn('w:cr')):
                parts.append('\n')
        return ''.join(parts)

    def test_insertions_links_controls_and_deleted_text_are_part_of_the_sentence(self):
        revision = 'w:id="9" w:author="X" w:date="2020-01-01T00:00:00Z"'
        cases = {
            'insertion': (self.text_run('Powiedział ,,tak') + f'<w:ins {revision}>{self.text_run(" i nie")}</w:ins>'
                          + self.text_run('" .potem wyszedł'), 'Powiedział „tak i nie”. Potem wyszedł'),
            'whole paragraph inserted': (f'<w:ins {revision}>{self.text_run("Cały akapit ,tak .")}</w:ins>',
                                         'Cały akapit, tak.'),
            'deleted text': (self.text_run('Powiedział "tak') + f'<w:del {revision}><w:r><w:delText> stare</w:delText>'
                             '</w:r></w:del>' + self.text_run('" i poszedł .'), 'Powiedział „tak” i poszedł.'),
            'hyperlink': (self.text_run('Zobacz "') + f'<w:hyperlink r:id="rId99">{self.text_run("stronę")}</w:hyperlink>'
                          + self.text_run('" ,tak.'), 'Zobacz „stronę”, tak.'),
            'content control': (self.text_run('Przed ') + f'<w:sdt><w:sdtPr><w:id w:val="5"/></w:sdtPr><w:sdtContent>'
                                f'{self.text_run("w kontrolce ,tak")}</w:sdtContent></w:sdt>' + self.text_run(' po .koniec'),
                                'Przed w kontrolce, tak po. Koniec'),
            'soft break': (self.text_run('Pierwsza linia ') + '<w:r><w:br/></w:r>' + self.text_run('  - Druga linia  '),
                           'Pierwsza linia\n– Druga linia'),
        }
        for name, (inner, expected) in cases.items():
            with self.subTest(name):
                document = self.document(inner)
                result = Document(clean_docx(saved(document), FORM_DEFAULT_EDITORIAL_RULES))
                self.assertEqual(self.visible_text(result), expected)
                # Cudze zmiany i hiperłącza zostają w dokumencie.
                for element in ('w:ins', 'w:del', 'w:hyperlink', 'w:sdt'):
                    self.assertEqual(len(list(result.element.body.iter(qn(element)))),
                                     len(list(document.element.body.iter(qn(element)))))

    def test_tracked_mode_inside_a_foreign_insertion(self):
        revision = 'w:id="9" w:author="X" w:date="2020-01-01T00:00:00Z"'
        document = self.document(self.text_run('Tekst ') + f'<w:ins {revision}>{self.text_run("z ,,cytatem"  "\"")}</w:ins>')
        result = Document(clean_docx(saved(document), FORM_DEFAULT_EDITORIAL_RULES, track_changes=True))
        insertion = next(result.element.body.iter(qn('w:ins')))
        self.assertTrue(any(node.tag == qn('w:del') for node in insertion.iter()))
        self.assertEqual(self.visible_text(result).replace('cytatem"', ''), 'Tekst z „cytatem”')


def _noted_texts(stream, part='word/document.xml'):
    """Tekst części po przyjęciu zmian; odsyłacz jako [w:id], odsyłacz wewnątrz przypisu jako [ref]."""
    with ZipFile(BytesIO(stream.getvalue())) as archive:
        root = etree.fromstring(archive.read(part))
    _resolve_revisions(root, accept=True)
    return noted_text(root)


@tag('slow', 'docx')
class NoteReferenceTests(SimpleTestCase):
    """Odsyłacze przypisów: reguły widzą zdanie ciągłe, a reguła note_references stawia odsyłacz wg norm."""

    on = FORM_DEFAULT_EDITORIAL_RULES
    off = FORM_DEFAULT_EDITORIAL_RULES - {'note_references'}

    # nazwa: (przebiegi, wynik z regułą, wynik bez reguły, rodzaj przypisu)
    CASES = {
        'cudzysłów przez odsyłacz': (['Powiedział "cytat', 1, '" i wyszedł'],
                                     'Powiedział „cytat”[1] i wyszedł', 'Powiedział „cytat[1]” i wyszedł'),
        'wielka litera po odsyłaczu': (['To zdanie.', 1, ' następne zdanie.'],
                                       'To zdanie[1]. Następne zdanie.', 'To zdanie.[1] Następne zdanie.'),
        'spacja przed interpunkcją za odsyłaczem': (['Słowo', 1, ' , dalej.'], 'Słowo[1], dalej.', 'Słowo[1], dalej.'),
        'spacja przed odsyłaczem': (['Słowo ', 1, ' dalej.'], 'Słowo[1] dalej.', 'Słowo[1] dalej.'),
        'kropka': (['Tekst.', 1], 'Tekst[1].', 'Tekst.[1]'),
        'przecinek': (['Tekst,', 1, ' dalej.'], 'Tekst[1], dalej.', 'Tekst,[1] dalej.'),
        'kropka skrótu': (['I tak dalej itd.', 1], 'I tak dalej itd.[1]', 'I tak dalej itd.[1]'),
        'cudzysłów zamykający': (['„Cytat', 1, '”'], '„Cytat”[1]', '„Cytat[1]”'),
        'kropka w cudzysłowie': (['„Cytat.', 1, '”'], '„Cytat”[1].', '„Cytat”.[1]'),
        'nawias zamykający': (['(dopisek', 1, ')'], '(dopisek)[1]', '(dopisek[1])'),
        'kropka w nawiasie': (['(Całe zdanie.', 1, ')'], '(Całe zdanie.)[1]', '(Całe zdanie.[1])'),
        'za pytajnikiem': (['Naprawdę?', 1], 'Naprawdę?[1]', 'Naprawdę?[1]'),
        'przed pytajnikiem': (['Naprawdę', 1, '?'], 'Naprawdę[1]?', 'Naprawdę[1]?'),
        'dwa odsyłacze obok siebie': (['Tekst.', 1, 2], 'Tekst[1][2].', 'Tekst.[1][2]'),
        'początek akapitu': ([1, ' Tekst na początku.'], '[1] Tekst na początku.', '[1] Tekst na początku.'),
        'przypis końcowy': (['Koniec.', 1], 'Koniec[1].', 'Koniec.[1]', 'endnote'),
    }

    def test_note_references_keep_continuity_and_follow_polish_rules(self):
        """Każdy przypadek bez śledzenia i ze śledzeniem (po przyjęciu zmian), z regułą i bez niej."""
        for name, (parts, with_rule, without_rule, *kind) in self.CASES.items():
            kind = kind[0] if kind else 'footnote'
            source = noted_document(parts, kind).getvalue()
            ids = [str(part) for part in parts if isinstance(part, int)]
            for rules, expected in ((self.on, with_rule), (self.off, without_rule)):
                for track_changes in (False, True):
                    with self.subTest(name, rule='note_references' in rules, track_changes=track_changes):
                        summary = {}
                        result = clean_docx(BytesIO(source), rules, track_changes=track_changes, summary=summary)
                        self.assertEqual(_noted_texts(result), expected)
                        moved = 'note_references' in rules and with_rule != without_rule
                        self.assertEqual(summary.get('note_references'), 1 if moved else None)
                        # Odsyłacz zostaje tym samym przebiegiem: ten sam w:id i styl, poza śledzonymi zmianami.
                        body = Document(BytesIO(result.getvalue())).element.body
                        references = list(body.iter(qn(f'w:{kind}Reference')))
                        self.assertEqual([node.get(qn('w:id')) for node in references], ids)
                        for node in references:
                            run = node.getparent()
                            self.assertEqual([child.tag for child in run], [qn('w:rPr'), node.tag])
                            self.assertEqual(run.getparent().tag, qn('w:p'))

    def test_note_references_beside_existing_tracked_changes(self):
        """Istniejące w:ins/w:del i w:rPrChange wokół odsyłacza: usunięty tekst jest pomijany, przesunięta kropka
        nie dziedziczy w:rPrChange (nowy przebieg), identyfikatory zmian pozostają unikalne, a tekst przed
        odsyłaczem na początku akapitu (cudzysłów zamykający) dostaje nowy przebieg przed odsyłaczem."""
        def wrap(root, index, tag, delete=False):
            paragraph = root.find('.//' + qn('w:p'))
            run = [node for node in paragraph if node.tag == qn('w:r')][index]
            change = etree.Element(qn('w:' + tag), {qn('w:id'): '9', qn('w:author'): 'A'})
            run.addprevious(change)
            change.append(run)
            if delete:
                for node in run.findall(qn('w:t')):
                    node.tag = qn('w:delText')

        def property_change(root):
            run = root.find('.//' + qn('w:r'))
            properties = etree.Element(qn('w:rPr'))
            run.insert(0, properties)
            etree.SubElement(etree.SubElement(properties, qn('w:rPrChange'), {qn('w:id'): '5', qn('w:author'): 'A'}),
                             qn('w:rPr'))

        cases = (
            ('wstawiony tekst przed odsyłaczem', ['Tekst.', 1], lambda root: wrap(root, 0, 'ins'), 'Tekst[1].'),
            ('usunięty tekst przed odsyłaczem', ['Stare', 'Tekst.', 1], lambda root: wrap(root, 0, 'del', True),
             'Tekst[1].'),
            ('zmiana formatowania sąsiedniego przebiegu', ['Tekst.', 1], property_change, 'Tekst[1].'),
            ('cudzysłów za odsyłaczem na początku akapitu', [1, '”'], lambda root: None, '”[1]'),
        )
        for name, parts, change, expected in cases:
            for track_changes in (False, True):
                with self.subTest(name, track_changes=track_changes):
                    source = noted_document(parts)
                    output = BytesIO()
                    with ZipFile(source) as archive, ZipFile(output, 'w') as target:
                        for item in archive.infolist():
                            data = archive.read(item.filename)
                            if item.filename == 'word/document.xml':
                                root = etree.fromstring(data)
                                change(root)
                                data = etree.tostring(root)
                            target.writestr(item, data)
                    output.seek(0)
                    summary = {}
                    result = clean_docx(output, self.on, track_changes=track_changes, summary=summary)
                    self.assertEqual(_noted_texts(result), expected)
                    self.assertEqual(summary.get('note_references'), 1)
                    body = Document(BytesIO(result.getvalue())).element.body
                    ids = [node.get(qn('w:id')) for node in body.iter(qn('w:ins'), qn('w:del'), qn('w:rPrChange'))]
                    self.assertEqual(len(ids), len(set(ids)))
                    reference = body.find('.//' + qn('w:footnoteReference'))
                    self.assertEqual([child.tag for child in reference.getparent()], [qn('w:rPr'), reference.tag])
                    for run in body.iter(qn('w:r')):
                        if run.find(qn('w:t')) is not None and (run.find(qn('w:t')).text or '') in ('.', '”'):
                            self.assertIsNone(run.find(qn('w:rPr') + '/' + qn('w:rPrChange')))

    def test_custom_mark_reference_stays_with_its_mark(self):
        """Odsyłacz z własnym znakiem (customMarkFollows, znak „*” w osobnym przebiegu) jest barierą: reguła
        note_references nie oddziela go od znaku."""
        source = noted_document(['Tekst.', 1, '* dalej.'], reference='w:customMarkFollows="1"')
        self.assertEqual(_noted_texts(clean_docx(source, self.on)), 'Tekst.[1]* dalej.')

    def test_rule_alone_and_plain_text(self):
        """Odstęp przed odsyłaczem znika zawsze (bez reguły liczy go „spaces”); bez quote_punct odsyłacz idzie
        za cudzysłów zamykający razem z kropką w środku; w tekście bez odsyłaczy reguła nic nie robi."""
        for name, rules, parts, expected, counted in (
            ('sama reguła', ['note_references'], ['Słowo ', 1, ' dalej.'], 'Słowo[1] dalej.', {'note_references': 1}),
            ('bez reguły', ['ellipsis'], ['Słowo ', 1], 'Słowo[1]', {'spaces': 1}),
            ('bez quote_punct', self.on - {'quote_punct'}, ['„Cytat.', 1, '”'], '„Cytat.”[1]', {'note_references': 1}),
        ):
            with self.subTest(name):
                summary = {}
                result = clean_docx(noted_document(parts), rules, summary=summary)
                self.assertEqual(_noted_texts(result), expected)
                # Treść przypisu daje własne liczniki – odejmujemy je (ten sam dokument bez akapitu treści).
                baseline = {}
                clean_docx(noted_document([1]), rules, summary=baseline)
                self.assertEqual({key: summary.get(key, 0) - baseline.get(key, 0)
                                  for key in ('note_references', 'spaces')
                                  if summary.get(key, 0) != baseline.get(key, 0)}, counted)
        self.assertEqual(correct_editorial_text('Tekst. „Cytat.” (dopisek)', {'note_references'}),
                         'Tekst. „Cytat.” (dopisek)')
        self.assertIn('note_references', DEFAULT_EDITORIAL_RULES)

    def test_abbreviations_in_docx_keep_their_dots_and_the_note_after_them(self):
        """DOCX: skróty wielokropkowe (także rozcięte między przebiegi) bez spacji w środku, mała litera po
        skrócie, a odsyłacz za kropką skrótu „i in.” zostaje na miejscu – z regułą note_references i bez niej."""
        parts = ['Był p.', 'o. dyrektora firmy s.c. (Dz.U. z 2020 r.), m.st. Warszawy i wymienił świętych i in.', 1,
                 ' potem pw. św. Anny, popr. i uzup.']
        expected = ('Był p.o. dyrektora firmy s.c. (Dz.U. z 2020 r.), m.st. Warszawy i wymienił świętych i in.[1] '
                    'potem pw. św. Anny, popr. i uzup.')
        for rules in (self.on, self.off):
            for track_changes in (False, True):
                with self.subTest(rule='note_references' in rules, track_changes=track_changes):
                    result = clean_docx(noted_document(parts), rules, track_changes=track_changes)
                    self.assertEqual(_noted_texts(result), expected)

    def test_note_text_is_corrected_and_its_mark_is_untouched(self):
        """Treść przypisu nadal jest poprawiana, a w:footnoteRef / w:endnoteRef zostaje na początku."""
        for kind in NOTE_PARTS:
            for track_changes in (False, True):
                with self.subTest(kind, track_changes=track_changes):
                    result = clean_docx(noted_document(['Tekst.', 1], kind), self.on, track_changes=track_changes)
                    self.assertEqual(_noted_texts(result, f'word/{kind}s.xml'), '[ref] Treść przypisu…')


# --- Cudze zmiany śledzone i komentarze ---------------------------------------------------------------------------

REDAKCJA = 'w:author="Redakcja" w:date="2025-05-01T10:00:00Z"'
AUTOR = 'w:author="Autor" w:date="2025-06-02T11:00:00Z"'
NS_W = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'
W14 = 'http://schemas.microsoft.com/office/word/2010/wordml'
W15 = 'http://schemas.microsoft.com/office/word/2012/wordml'


def _deleted_run(text):
    return f'<w:r><w:delText xml:space="preserve">{text}</w:delText></w:r>'


def _change(tag, number, content, author=REDAKCJA):
    return f'<w:{tag} w:id="{number}" {author}>{content}</w:{tag}>'


def _comment_start(number):
    return f'<w:commentRangeStart w:id="{number}"/>'


def _comment_end(number):
    """Koniec zakresu komentarza i przebieg z odwołaniem (dymkiem) za nim – jak zapisuje Word."""
    return (f'<w:commentRangeEnd w:id="{number}"/><w:r><w:rPr><w:rStyle w:val="Odwoaniedokomentarza"/></w:rPr>'
            f'<w:commentReference w:id="{number}"/></w:r>')


def _mark(tag, number):
    """Właściwości akapitu ze śledzoną zmianą jego znaku (wstawiony albo usunięty znak akapitu)."""
    return f'<w:pPr><w:rPr><w:{tag} w:id="{number}" {REDAKCJA}/></w:rPr></w:pPr>'


def revisions_docx(paragraphs, comments=(), footnote=None):
    """DOCX z akapitami z surowego OOXML [(właściwości akapitu, treść)] i komentarzami.

    comments: (id, autor, treść, paraId, paraId komentarza nadrzędnego albo None, rozwiązany) – części
    comments.xml i commentsExtended.xml (odpowiedzi i rozwiązanie jak w Wordzie 2013+); footnote – treść
    przypisu dolnego o w:id 1.
    """
    from docx.oxml import parse_xml
    from docx.oxml.ns import nsdecls
    document = Document()
    body = document.element.body
    for properties, content in paragraphs:
        body.insert(len(body) - 1, parse_xml(f'<w:p {nsdecls("w")}>{properties}{content}</w:p>'))
    raw = saved(document) if footnote is None else with_footnote(document, footnote)
    if not comments:
        return raw
    items = ''.join(
        f'<w:comment w:id="{number}" w:author="{author}" w:date="2025-05-01T10:00:00Z" w:initials="R">'
        f'<w:p w14:paraId="{para}" w14:textId="77777777"><w:r><w:annotationRef/></w:r>{text_run(text)}</w:p></w:comment>'
        for number, author, text, para, _, _ in comments)
    extended = ''.join(
        f'<w15:commentEx w15:paraId="{para}"' + (f' w15:paraIdParent="{parent}"' if parent else '')
        + f' w15:done="{int(done)}"/>' for _, _, _, para, parent, done in comments)
    output = BytesIO()
    with ZipFile(raw) as source, ZipFile(output, 'w') as target:
        for item in source.infolist():
            data = source.read(item.filename)
            if item.filename == '[Content_Types].xml':
                data = data.replace(b'</Types>', b''.join(
                    f'<Override PartName="/word/{name}.xml" ContentType="application/vnd.openxmlformats-officedocument.'
                    f'wordprocessingml.{name}+xml"/>'.encode() for name in ('comments', 'commentsExtended')) + b'</Types>')
            if item.filename == 'word/_rels/document.xml.rels':
                data = data.replace(b'</Relationships>', (
                    '<Relationship Id="rIdComments" Type="http://schemas.openxmlformats.org/officeDocument/2006/'
                    'relationships/comments" Target="comments.xml"/><Relationship Id="rIdCommentsEx" Type="http://'
                    'schemas.microsoft.com/office/2011/relationships/commentsExtended" Target="commentsExtended.xml"/>'
                    '</Relationships>').encode())
            target.writestr(item, data)
        target.writestr('word/comments.xml', '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                        f'<w:comments {nsdecls("w")} xmlns:w14="{W14}">{items}</w:comments>')
        target.writestr('word/commentsExtended.xml', '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                        f'<w15:commentsEx xmlns:w15="{W15}">{extended}</w15:commentsEx>')
    output.seek(0)
    return output


def _part_root(stream, name='word/document.xml'):
    with ZipFile(BytesIO(stream.getvalue())) as archive:
        return etree.fromstring(archive.read(name))


def _paragraph_texts(root):
    """Widoczny tekst każdego akapitu części (także we wstawkach i przeniesieniach, bez usuniętego)."""
    return [''.join('\t' if node.tag == qn('w:tab') else node.text or ''
                    for node in paragraph.iter(qn('w:t'), qn('w:tab'))
                    if not any(ancestor.tag in DELETIONS for ancestor in node.iterancestors()))
            for paragraph in root.iter(qn('w:p'))]


def _resolved_texts(stream, accept, authors=None, then_accept=None):
    """Teksty akapitów treści po przyjęciu albo odrzuceniu zmian (then_accept – potem wszystkie pozostałe)."""
    root = _part_root(stream)
    _resolve_revisions(root, accept, authors)
    if then_accept is not None:
        _resolve_revisions(root, then_accept)
    return _paragraph_texts(root)


def _commented_texts(root):
    """Widoczny tekst w zakresie każdego komentarza (granice akapitów jako „¶”)."""
    opened, found = {}, {}
    for node in root.iter():
        if node.tag == qn('w:commentRangeStart'):
            opened[node.get(qn('w:id'))] = []
        elif node.tag == qn('w:commentRangeEnd'):
            found[node.get(qn('w:id'))] = ''.join(opened.pop(node.get(qn('w:id'))))
        elif node.tag == qn('w:t') and not any(ancestor.tag in DELETIONS for ancestor in node.iterancestors()):
            for pieces in opened.values():
                pieces.append(node.text or '')
        elif node.tag == qn('w:p'):
            for pieces in opened.values():
                if pieces:
                    pieces.append('¶')
    return found


def _foreign_revisions(root):
    """Cudze zmiany: zbiór (rodzic, znacznik, autor, data) i teksty kolejnych cudzych usunięć i przeniesień."""
    kinds, removed = set(), []
    for node in root.iter():
        author = node.get(qn('w:author'))
        if author is None or author == 'Odkurzacz':
            continue
        kinds.add((etree.QName(node.getparent()).localname, etree.QName(node).localname, author,
                   node.get(qn('w:date'))))
        if node.tag in DELETIONS:
            removed.append(''.join(node.itertext()))
    return kinds, removed


@tag('docx')
class ForeignRevisionsAndCommentsTests(SimpleTestCase):
    """Decyzja właściciela: komentarze i istniejące zmiany śledzone innych osób zostają po Odkurzaczu.

    Tekst usunięty (w:del, w:moveFrom) nie jest zmieniany ani liczony; tekst cudzej wstawki (w:ins, w:moveTo)
    jest poprawiany jak zwykły, a jej opakowanie z autorem i datą zostaje. Ze śledzeniem zmian Odkurzacz
    zapisuje się jak Word: usunięcie fragmentu cudzej wstawki to w:del wewnątrz niej, własna wstawka stoi obok
    (cudza wstawka dzieli się na dwie części). Treść comments.xml nie jest zmieniana (to uwagi redakcji, nie tekst).
    """

    on = FORM_DEFAULT_EDITORIAL_RULES
    rules = on | {'empty_paragraphs'}
    COMMENTS = (
        (0, 'Redakcja', 'Uwaga na kilka akapitów', '10000000', None, False),
        (1, 'Autor', 'Uwaga  punktowa...', '10000001', None, True),
        (2, 'Redakcja', 'Pusty akapit', '10000002', None, False),
        (3, 'Redakcja', 'Odpowiedź', '10000003', '10000001', False),
        (4, 'Autor', 'Cytat', '10000004', None, False),
    )
    MOVED = 'Przeniesione zdanie... '
    PARAGRAPHS = (
        # Spacja na granicy cudzej wstawki, wyraz rozcięty cudzym usunięciem, komentarz punktowy z odpowiedzią
        # (te same miejsca) i początek komentarza na kilka akapitów.
        ('', _comment_start(0) + text_run('Ala ') + _change('ins', 101, text_run(' ma  kota')) + text_run(' i Ment')
         + _change('del', 102, _deleted_run('stary')) + text_run('likiem jechał...') + text_run(' Zobacz ') + _comment_start(1)
         + _comment_start(3) + text_run('to  słowo') + _comment_end(1) + _comment_end(3) + text_run(' ,tak.')),
        # Cudza wstawka z poprawkami w środku i usunięcie cudzej wstawki przez drugiego autora.
        ('', text_run('Tekst ') + _change('ins', 103, text_run('dopisany  '))
         + _change('ins', 104, _change('del', 105, _deleted_run('i  skreślony... '), AUTOR))
         + _change('ins', 106, text_run('fragment... mentlikiem')) + text_run(' koniec.')),
        # Przeniesienie – źródło (w:moveFrom ma zwykłe w:t, także ze spacją nierozdzielającą).
        ('', f'<w:moveFromRangeStart w:id="107" {REDAKCJA} w:name="move1"/>' + _change('moveFrom', 108, text_run(MOVED))
         + '<w:moveFromRangeEnd w:id="107"/>' + text_run('Zostaje  tu.')),
        # Wstawiony znak akapitu i koniec komentarza na kilka akapitów.
        (_mark('ins', 109), text_run('Wstawiony  znak') + _comment_end(0) + text_run(' akapitu. ')),
        # Usunięty znak akapitu: po przyjęciu zmian akapit łączy się z następnym – spacja między nimi zostaje.
        (_mark('del', 110), text_run('Usunięty znak akapitu ')),
        ('', text_run('ciąg  dalszy.')),
        # Przeniesienie – cel.
        ('', f'<w:moveToRangeStart w:id="111" {REDAKCJA} w:name="move1"/>' + _change('moveTo', 112, text_run(MOVED))
         + '<w:moveToRangeEnd w:id="111"/>' + text_run('Po  przeniesieniu.')),
        # Zmiany formatowania akapitu i przebiegu.
        (f'<w:pPr><w:jc w:val="center"/><w:pPrChange w:id="113" {REDAKCJA}><w:pPr/></w:pPrChange></w:pPr>',
         f'<w:r><w:rPr><w:b/><w:rPrChange w:id="114" {REDAKCJA}><w:rPr/></w:rPrChange></w:rPr>'
         '<w:t xml:space="preserve">Pogrubiony  tekst...</w:t></w:r>'),
        # Poprawka na pierwszym i ostatnim znaku zakresu komentarza; wielokropek z kropką w cudzej wstawce.
        ('', text_run('Mówił ') + _comment_start(4) + text_run('"cytat"') + _comment_end(4) + text_run(' dalej.')),
        ('', text_run('Prawie koniec..') + _change('ins', 115, text_run('.'))),
        # Puste akapity: zwykłe, ze śledzonymi zmianami znaku akapitu i formatowania oraz z komentarzem.
        ('', ''), ('', ''), (_mark('ins', 116), ''), ('', _comment_start(2) + _comment_end(2)), (_mark('del', 117), ''),
        (f'<w:pPr><w:pPrChange w:id="118" {REDAKCJA}><w:pPr/></w:pPrChange></w:pPr>', ''), ('', ''),
        ('', text_run('Koniec.')),
    )
    ACCEPTED = ['Ala ma kota i Mętlikiem jechał… Zobacz to słowo, tak.', 'Tekst dopisany fragment… mętlikiem koniec.',
                'Zostaje tu.', 'Wstawiony znak akapitu.', 'Usunięty znak akapitu ciąg dalszy.',
                'Przeniesione zdanie… Po przeniesieniu.', 'Pogrubiony tekst…', 'Mówił „cytat” dalej.', 'Prawie koniec…',
                'Koniec.']
    COMMENTED = {'0': 'Ala ma kota i Mętlikiem jechał… Zobacz to słowo, tak.¶Tekst dopisany fragment… mętlikiem koniec.'
                      '¶Zostaje tu.¶Wstawiony znak', '1': 'to słowo', '3': 'to słowo', '2': '', '4': '„cytat”'}

    def test_foreign_revisions_and_comments_survive_with_and_without_tracking(self):
        """Po przyjęciu zmian tekst jest poprawiony, cudze zmiany (autor, data, usunięty tekst) i komentarze
        zostają na tych samych słowach; ze śledzeniem odrzucenie samych poprawek Odkurzacza przywraca oryginał,
        a podsumowanie nie liczy tekstu usuniętego ani źródła przeniesienia."""
        source = revisions_docx(self.PARAGRAPHS, self.COMMENTS)
        original = _part_root(source)
        expected_summary = {'nonbreaking_spaces': 1, 'user_word_corrections': 2, 'spaces': 9, 'ellipsis': 5,
                            'before_punct': 1, 'after_punct': 1, 'quotes': 2, 'trim': 1}
        # Bez śledzenia znika tylko zwykły pusty akapit, ze śledzeniem także ten z cudzą zmianą (jako śledzone
        # usunięcie znaku akapitu); akapit z usuniętym znakiem albo komentarzem zostaje zawsze.
        for track_changes, removed, empty_after in ((False, 1, 5), (True, 3, 3)):
            with self.subTest(track_changes=track_changes):
                summary = {}
                result = clean_docx(BytesIO(source.getvalue()), self.rules, track_changes=track_changes,
                                    summary=summary)
                Document(BytesIO(result.getvalue()))
                root = _part_root(result)
                accepted = _resolved_texts(result, True)
                self.assertEqual([text for text in accepted if text], self.ACCEPTED)
                self.assertEqual(accepted.count(''), empty_after)
                self.assertEqual(_foreign_revisions(root), _foreign_revisions(original))
                accepted_root = _part_root(result)
                _resolve_revisions(accepted_root, True)
                self.assertEqual(_commented_texts(accepted_root), self.COMMENTED)
                self.assertEqual([node.get(qn('w:id')) for node in root.iter(qn('w:commentReference'))],
                                 ['1', '3', '0', '4', '2'])
                for run in root.iter(qn('w:r')):
                    if run.find(qn('w:commentReference')) is not None:
                        self.assertEqual([child.tag for child in run], [qn('w:rPr'), qn('w:commentReference')])
                for name in ('word/comments.xml', 'word/commentsExtended.xml'):
                    self.assertEqual(etree.tostring(_part_root(result, name), method='c14n'),
                                     etree.tostring(_part_root(source, name), method='c14n'))
                self.assertEqual(summary.pop('replacements'),
                                 [{'source': 'Mentlikiem', 'target': 'Mętlikiem', 'count': 1},
                                  {'source': 'mentlikiem', 'target': 'mętlikiem', 'count': 1}])
                self.assertEqual(summary, {**expected_summary, 'empty_paragraphs': removed})
                if not track_changes:
                    self.assertFalse(root.xpath('//*[@w:author="Odkurzacz"]', namespaces={'w': NS_W}))
                    continue
                # Odrzucenie samych poprawek Odkurzacza: oryginał po przyjęciu i po odrzuceniu reszty zmian. W tekście
                # widocznym spacja nierozdzielająca staje się zwykła cicho, bez śledzenia (decyzja właściciela);
                # w źródle przeniesienia (tekst usunięty) zostaje.
                for accept in (True, False):
                    expected = _resolved_texts(source, accept)
                    if accept:
                        expected = [text.replace('\u00a0', ' ') for text in expected]
                    self.assertEqual(_resolved_texts(result, False, {'Odkurzacz'}, then_accept=accept), expected)
                # Jak Word: nasza wstawka nigdy w cudzej, nasze usunięcie fragmentu cudzej wstawki – w niej.
                ours = '[@w:author="Odkurzacz"]'
                foreign = '[@w:author!="Odkurzacz"]'
                self.assertFalse(root.xpath(f'//w:ins{foreign}//w:ins{ours} | //w:moveTo//w:ins{ours}',
                                            namespaces={'w': NS_W}))
                self.assertTrue(root.xpath(f'//w:ins{foreign}/w:del{ours} | //w:moveTo/w:del{ours}',
                                           namespaces={'w': NS_W}))
                ids = [node.get(qn('w:id')) for node in root.iter(*DELETIONS, *INSERTIONS, qn('w:rPrChange'),
                                                                  qn('w:pPrChange'))]
                self.assertEqual(len(ids), len(set(ids)))

    def test_comment_reference_does_not_split_the_sentence(self):
        """Regresja: przebieg z odwołaniem do komentarza przerywał zdanie – cudzysłów nie łączył się w parę,
        po kropce nie było wielkiej litery, a odsyłacz przypisu za dymkiem nie trafiał przed kropkę. Dymek
        i zakres komentarza zostają na miejscu (kropka przeniesiona za odsyłacz wychodzi z zakresu)."""
        footnote = '<w:r><w:rPr><w:rStyle w:val="FootnoteReference"/></w:rPr><w:footnoteReference w:id="1"/></w:r>'
        cases = (
            ('cudzysłów', text_run('Powiedział "') + _comment_start(5) + text_run('tak') + _comment_end(5)
             + text_run('" i wyszedł .'), 'Powiedział „tak” i wyszedł.', 'tak'),
            ('wielka litera', _comment_start(5) + text_run('Koniec zdania.') + _comment_end(5) + text_run(' następne.'),
             'Koniec zdania. Następne.', 'Koniec zdania.'),
            ('odsyłacz przypisu', _comment_start(5) + text_run('Tekst z uwagą.') + _comment_end(5) + footnote
             + text_run(' dalej.'), 'Tekst z uwagą[1]. Dalej.', 'Tekst z uwagą'),
        )
        comment = ((5, 'Redakcja', 'Uwaga', '10000005', None, False),)
        for name, content, expected, commented in cases:
            for track_changes in (False, True):
                with self.subTest(name, track_changes=track_changes):
                    source = revisions_docx([('', content)], comment, footnote='Przypis.')
                    result = clean_docx(source, self.on, track_changes=track_changes)
                    root = _part_root(result)
                    _resolve_revisions(root, True)
                    self.assertEqual(noted_text(root.find(f'.//{qn("w:p")}')), expected)
                    self.assertEqual(_commented_texts(root), {'5': commented})
                    reference = root.find(f'.//{qn("w:commentReference")}').getparent()
                    self.assertEqual([child.tag for child in reference], [qn('w:rPr'), qn('w:commentReference')])
                    self.assertEqual(reference.getparent().tag, qn('w:p'))

    def test_empty_paragraph_series_keeps_revision_marks_and_comment_anchors(self):
        """Regresja: bez śledzenia zmian reguła empty_paragraphs usuwała pusty akapit z cudzą zmianą (wstawiony
        znak akapitu, zmiana formatowania), a akapit z usuniętym znakiem liczyła jako usunięty, choć nic nie
        zmieniała. Seria: „A”, pusty, akapit sprawdzany, pusty, „B”; (bez śledzenia, ze śledzeniem) – liczba
        usuniętych pustych akapitów."""
        cases = (
            ('zwykły pusty akapit', ('', ''), (2, 2)),
            ('wstawiony znak akapitu', (_mark('ins', 120), ''), (0, 2)),
            ('usunięty znak akapitu', (_mark('del', 120), ''), (0, 0)),
            ('zmiana formatowania akapitu', (f'<w:pPr><w:pPrChange w:id="120" {REDAKCJA}><w:pPr/></w:pPrChange>'
                                             '</w:pPr>', ''), (0, 2)),
            ('zakotwiczony komentarz', ('', _comment_start(6) + _comment_end(6)), (0, 0)),
        )
        comment = ((6, 'Redakcja', 'Uwaga', '10000006', None, False),)
        for name, paragraph, counts in cases:
            source = revisions_docx([('', text_run('A')), ('', ''), paragraph, ('', ''), ('', text_run('B'))], comment)
            for track_changes, removed in zip((False, True), counts):
                with self.subTest(name, track_changes=track_changes):
                    summary = {}
                    result = clean_docx(BytesIO(source.getvalue()), ['empty_paragraphs'],
                                        track_changes=track_changes, summary=summary)
                    self.assertEqual(summary.get('empty_paragraphs', 0), removed)
                    root = _part_root(result)
                    self.assertEqual(_foreign_revisions(root), _foreign_revisions(_part_root(source)))
                    self.assertEqual(len(root.findall(f'.//{qn("w:commentReference")}')),
                                     len(_part_root(source).findall(f'.//{qn("w:commentReference")}')))
                    # Ze śledzeniem nasze usunięcie znaku akapitu stoi za cudzą wstawką znaku (jak w Wordzie).
                    for mark in root.iter(qn('w:rPr')):
                        tags = [etree.QName(child).localname for child in mark if child.tag in DELETIONS + INSERTIONS]
                        self.assertIn(tags, ([], ['ins'], ['del'], ['ins', 'del']))

    def test_spaces_beside_foreign_deletions_keep_words_apart(self):
        """Regresja (zgłoszenie A): reguły spacji zbijały odstępy po obu stronach cudzego usunięcia, więc po
        odrzuceniu zmian wyrazy się sklejały („i usuniętyoraz”). Odstęp stykający się z wyrazem usuniętego
        tekstu zostaje (granica w:del/w:moveFrom jest barierą dla reguł spacji); poprawki z dala od granicy
        i usunięcie z własnym odstępem (zapis Worda) działają jak dotąd. Sprawdzamy widok po przyjęciu
        wszystkiego i po odrzuceniu samych cudzych zmian (poprawki Odkurzacza przyjęte) – z i bez śledzenia."""
        footnote = '<w:r><w:rPr><w:rStyle w:val="FootnoteReference"/></w:rPr><w:footnoteReference w:id="1"/></w:r>'

        def deleted(text):
            return _change('del', 130, _deleted_run(text))

        cases = (
            ('podwójna spacja wokół usunięcia', text_run(' i ') + deleted('usunięty') + text_run(' oraz '),
             'i  oraz', 'i usunięty oraz'),
            ('spacja przed usunięciem na końcu akapitu', text_run('Tekst ') + deleted('usunięte'),
             'Tekst ', 'Tekst usunięte'),
            ('spacja przed przecinkiem za usunięciem', text_run('Słowo ') + deleted('x') + text_run(', dalej.'),
             'Słowo , dalej.', 'Słowo x, dalej.'),
            ('usunięcie z odstępem (zapis Worda)', text_run('Ala ma ') + deleted('bardzo ') + text_run('kota  i psa.'),
             'Ala ma kota i psa.', 'Ala ma bardzo kota i psa.'),
            ('źródło przeniesienia', text_run(' i ') + _change('moveFrom', 130, text_run('przeniesione'))
             + text_run(' oraz'), 'i  oraz', 'i przeniesione oraz'),
            ('grupa z odsyłaczem przypisu', text_run('Tekst  i ') + deleted('usunięty') + text_run(' koniec.')
             + footnote, 'Tekst i  koniec[1].', 'Tekst i usunięty koniec[1].'),
        )
        for name, content, accepted, rejected in cases:
            source = revisions_docx([('', content)], footnote='Przypis.')
            for track_changes in (False, True):
                with self.subTest(name, track_changes=track_changes):
                    result = clean_docx(BytesIO(source.getvalue()), self.on, track_changes=track_changes)
                    views = []
                    for authors, accept in ((None, True), ({'Redakcja'}, False)):
                        root = _part_root(result)
                        _resolve_revisions(root, accept, authors)
                        _resolve_revisions(root, True)
                        views.append(noted_text(root.find(f'.//{qn("w:p")}')))
                    self.assertEqual(views, [accepted, rejected])


@tag('docx')
class Orthography2026DocxTests(SimpleTestCase):
    """Reguły „Ortografia 2026” w DOCX: wyraz rozcięty na dwa przebiegi, treść przypisu, odsyłacz przypisu,
    śledzenie zmian (najmniejsza zmiana: spacja albo łącznik) i granica cudzego usunięcia."""

    rules = sorted(ORTHOGRAPHY_2026_KEYS)

    @staticmethod
    def views(stream, part):
        """Tekst części po przyjęciu i po odrzuceniu wszystkich zmian (odsyłacze jako [w:id], znak przypisu [ref])."""
        texts = []
        for accept in (True, False):
            root = _part_root(stream, part)
            _resolve_revisions(root, accept)
            texts.append(noted_text(root))
        return texts

    def test_rules_in_split_runs_and_footnotes_with_and_without_tracking(self):
        """Po przyjęciu zmian tekst poprawiony w treści i w przypisie, po odrzuceniu – oryginał; podsumowanie
        liczy każdą regułę; śledzone zmiany obejmują tylko usuniętą spację lub łącznik i wstawione znaki."""
        source = noted_document(['To nie ', 'najlepszy pomysł, czy', 'by nie wyjść z niby-artystami', 1, '.'],
                                note_text=' Był pół Polakiem, pół Szkotem, nie lepiej niż superPolak.')
        original = ('To nie najlepszy pomysł, czyby nie wyjść z niby-artystami[1].',
                    '[ref] Był pół Polakiem, pół Szkotem, nie lepiej niż superPolak.')
        expected = ('To nienajlepszy pomysł, czy by nie wyjść z nibyartystami[1].',
                    '[ref] Był pół-Polakiem, pół-Szkotem, nielepiej niż super-Polak.')
        for track_changes in (False, True):
            with self.subTest(track_changes=track_changes):
                summary = {}
                result = clean_docx(BytesIO(source.getvalue()), self.rules, track_changes=track_changes,
                                    summary=summary)
                for index, part in enumerate(('word/document.xml', 'word/footnotes.xml')):
                    self.assertEqual(self.views(result, part),
                                     [expected[index], original[index] if track_changes else expected[index]])
                self.assertEqual(summary, {'nie_comparative': 2, 'by_separate': 1, 'niby_quasi': 1,
                                           'pol_compounds': 2, 'prefix_hyphen': 1})
                if track_changes:
                    body, notes = _part_root(result), _part_root(result, 'word/footnotes.xml')
                    namespaces = {'w': NS_W}
                    self.assertEqual(body.xpath('//w:delText/text()', namespaces=namespaces), [' ', '-'])
                    self.assertEqual(body.xpath('//w:ins//w:t/text()', namespaces=namespaces), [' '])
                    self.assertEqual(notes.xpath('//w:delText/text()', namespaces=namespaces), [' ', ' ', ' '])
                    self.assertEqual(notes.xpath('//w:ins//w:t/text()', namespaces=namespaces), ['-', '-', '-'])

    def test_nie_is_not_joined_across_a_foreign_deletion(self):
        """„nie” i stopień wyższy rozdzielone cudzym usunięciem (z odstępem przy wyrazie) zostają osobno: po
        odrzuceniu cudzej zmiany wróciłby inny tekst („nie bardzo najlepiej”); ten sam zapis bez usunięcia –
        łącznie. Bez śledzenia i ze śledzeniem."""
        cases = (
            ('cudze usunięcie', text_run('Było nie ') + _change('del', 140, _deleted_run('bardzo')) + text_run(' najlepiej.'),
             'Było nie  najlepiej.', 'Było nie bardzo najlepiej.'),
            ('bez usunięcia', text_run('Było nie ') + text_run('najlepiej.'), 'Było nienajlepiej.', 'Było nienajlepiej.'),
        )
        for name, content, accepted, rejected in cases:
            source = revisions_docx([('', content)])
            for track_changes in (False, True):
                with self.subTest(name, track_changes=track_changes):
                    result = clean_docx(BytesIO(source.getvalue()), ['nie_comparative'], track_changes=track_changes)
                    views = []
                    for authors, accept in ((None, True), ({'Redakcja'}, False)):
                        root = _part_root(result)
                        _resolve_revisions(root, accept, authors)
                        _resolve_revisions(root, True)
                        views.append(noted_text(root.find(f'.//{qn("w:p")}')))
                    self.assertEqual(views, [accepted, rejected])


W = nsdecls('w')


class EndlessPattern:
    """Wzorzec, którego dopasowania nigdy się nie kończą (jak katastrofalne nawroty) – do pomiaru czasu."""

    def finditer(self, sample):
        while True:
            yield sample


class FinitePattern:
    def __init__(self):
        self.searched = []

    def finditer(self, sample):
        self.searched.append(sample)
        yield from sample[:3]


class EditorialTextTests(SimpleTestCase):
    def test_pronouns_far_from_the_line_start_and_after_addresses(self):
        cases = {
            # Ponad 80 znaków odstępu: kontekst sięga początku linii (przecinek – środek zdania).
            'Zdanie,' + ' ' * 90 + 'Jego dom': 'Zdanie,' + ' ' * 90 + 'jego dom',
            # Adres przed zaimkiem jest chroniony, ale nie blokuje dalszych poprawek.
            'Strona www.example.pl, a Jego dom': 'Strona www.example.pl, a jego dom',
        }
        for text, expected in cases.items():
            with self.subTest(text=text.strip()[:30]):
                self.assertEqual(correct_editorial_text(text, {'pronouns_lower'}), expected)

    def test_time_ranges_are_counted_per_rule(self):
        rules = {'dates_times', 'range_dash', 'range_spaces'}
        cases = {
            'Otwarte 8.00 - 16.00 codziennie.': ('Otwarte 08:00–16:00 codziennie.',
                                                 {'dates_times': 2, 'range_dash': 1, 'range_spaces': 2}),
            # Godziny już w dobrym zapisie: liczy się tylko półpauza.
            'Otwarte 08:00-16:00 codziennie.': ('Otwarte 08:00–16:00 codziennie.', {'range_dash': 1}),
        }
        for text, (expected, expected_counts) in cases.items():
            counts = {}
            with self.subTest(text=text):
                self.assertEqual(correct_editorial_text(text, rules, counts=counts), expected)
                self.assertEqual(counts, expected_counts)

    def test_capital_letter_after_exclamation_and_question_marks(self):
        self.assertEqual(correct_editorial_text('Hej! jak się masz? dobrze.', {'sentence_case'}),
                         'Hej! Jak się masz? Dobrze.')


class PatternCheckTests(SimpleTestCase):
    def test_nested_repetitions_in_every_construct_are_refused(self):
        for source in (r'x(?:a|(b+)+)', r'(?=(a+)+)x', r'(?>(a+)+)x', r'(a)?(?(1)(b+)+|c)'):
            with self.subTest(source=source):
                self.assertIsNone(_compile_pattern(source))
        # Asercje, grupy atomowe i warunki bez zagnieżdżonych powtórzeń są w porządku.
        for source in (r'(?=a)kot', r'(?>a)kot', r'(a)?(?(1)kot|pies)'):
            with self.subTest(source=source):
                self.assertIsNotNone(_compile_pattern(source))
        for source, target in ((123, ''), ('a' * 501, ''), ('kot', 'x' * 201), ('', '')):
            with self.subTest(source=str(source)[:10], target=target[:10]):
                self.assertIsNone(_compile_pattern(source, target))

    def test_timing_probe_is_interrupted_by_an_alarm(self):
        with self.assertRaises(odkurzacz._PatternTimeout):
            odkurzacz._exhaust(EndlessPattern(), 'aaaa', 0.01)
        self.assertTrue(odkurzacz._too_slow(EndlessPattern()))

    def test_timing_probe_outside_the_main_thread_only_measures(self):
        pattern, results = FinitePattern(), []
        worker = threading.Thread(target=lambda: results.append(odkurzacz._exhaust(pattern, 'abcdef', 0.01)))
        worker.start()
        worker.join()
        self.assertEqual((results, pattern.searched), ([None], ['abcdef']))
        # Wzorzec dopasowujący próbki (pętla po wynikach) przechodzi kontrolę także w głównym wątku.
        self.assertIsNotNone(_compile_pattern(r'\w+'))


class ReplacementDictionaryTests(SimpleTestCase):
    def test_first_entry_of_a_word_wins_and_unchanged_matches_are_not_counted(self):
        compiled = CompiledReplacements([
            {'kind': 'word', 'source': 'tonic', 'target': 'tonik'},
            {'kind': 'word', 'source': 'TONIC', 'target': 'napój'},
            {'kind': 'pattern', 'source': r'\bkot\b', 'target': 'kot', 'checked': True},
        ])
        record = {}
        self.assertEqual(compiled.apply('Tonic i kot.', record), 'Tonik i kot.')
        self.assertEqual(record, {('Tonic', 'Tonik'): 1})


@tag('docx')
class CleanDocxUnusualRunsTests(SimpleTestCase):
    def test_fields_and_empty_text_nodes_split_the_text(self):
        document = Document()
        paragraph = document.add_paragraph('Ala  ma ')
        add_simple_field(paragraph, 'AUTHOR', 'Jan  Nowak')
        paragraph._p.append(parse_xml(f'<w:r {W}><w:t/><w:t xml:space="preserve"> kota  i psa</w:t></w:r>'))
        with clean_docx(saved(document), {'spaces'}) as result:
            cleaned = Document(result).paragraphs[0]._p
        texts = [node.text for node in cleaned.iter(qn('w:t'))]
        self.assertEqual(texts, ['Ala ma ', 'Jan  Nowak', None, ' kota i psa'])

    def test_characters_inserted_beside_a_kept_tabulator(self):
        """Odstępy wokół półpauzy między tabulatorami: tabulatory zostają, nowe spacje trafiają obok nich."""
        source = docx_with_paragraph_xml('<w:r><w:t>Tekst</w:t><w:tab/><w:t>–</w:t><w:tab/><w:t>dalej</w:t></w:r>')
        with clean_docx(source, {'dash_spaces'}) as result:
            paragraph = Document(result).paragraphs[0]
        self.assertEqual(paragraph.text, 'Tekst\t – \tdalej')
        self.assertEqual(len(paragraph._p.findall('.//' + qn('w:tab'))), 2)

    def test_tracked_changes_keep_run_attributes_and_join_neighbouring_deletions(self):
        source = docx_with_paragraph_xml(
            '<w:r w:rsidR="00AB12CD"><w:t xml:space="preserve">Ala </w:t><w:t xml:space="preserve">ma </w:t>'
            '<w:t xml:space="preserve">kota  </w:t><w:tab/><w:t>psa</w:t></w:r>')
        with clean_docx(source, {'spaces', 'tabs'}, track_changes=True) as result:
            paragraph = Document(result).paragraphs[0]._p
        runs = paragraph.xpath('.//w:r')
        self.assertTrue(all(run.get(qn('w:rsidR')) == '00AB12CD' for run in runs))
        deletions = paragraph.xpath('./w:del')
        self.assertEqual(len(deletions), 1)  # spacja i tabulator w jednej śledzonej zmianie
        self.assertEqual([child.tag for run in deletions[0] for child in run], [qn('w:delText'), qn('w:tab')])
        accepted = ''.join(node.text for node in paragraph.xpath('./w:r/w:t | ./w:ins/w:r/w:t'))
        self.assertEqual(accepted, 'Ala ma kota psa')

    def test_tracked_removal_of_empty_paragraphs_with_earlier_revisions(self):
        """Seria pustych akapitów z wcześniejszymi poprawkami Odkurzacza: usuwany jest znak akapitu."""
        mark = 'w:id="1" w:author="Odkurzacz" w:date="2026-01-01T00:00:00Z"'
        document = Document()
        document.add_paragraph('Tekst')
        first = document.add_paragraph('  ')
        first._p.append(parse_xml(f'<w:ins {W} {mark}><w:r><w:t xml:space="preserve"> </w:t></w:r></w:ins>'))
        first._p.get_or_add_pPr().append(parse_xml(f'<w:pPrChange {W} w:id="2" w:author="Redakcja"><w:pPr/>'
                                                   '</w:pPrChange>'))
        second = document.add_paragraph()
        second._p.get_or_add_pPr().append(parse_xml(f'<w:rPr {W}><w:ins {mark.replace("1", "3", 1)}/></w:rPr>'))
        document.add_paragraph()
        inserted = document.add_paragraph()
        inserted._p.append(parse_xml(f'<w:ins {W} {mark.replace("1", "4", 1)}><w:r><w:t>Dopisane</w:t></w:r></w:ins>'))
        document.add_paragraph()
        summary = {}
        with clean_docx(saved(document), {'empty_paragraphs'}, track_changes=True, summary=summary) as result:
            paragraphs = Document(result).paragraphs
        self.assertEqual(summary, {'empty_paragraphs': 2})
        first, second = paragraphs[1]._p, paragraphs[2]._p
        # Tekst pustego akapitu trafia do w:del jako w:delText, a nasza wcześniejsza wstawka znika.
        self.assertEqual(first.xpath('./w:del/w:r/w:delText/text()'), ['  '])
        self.assertEqual(first.xpath('./w:ins'), [])
        properties = first.find(qn('w:pPr'))
        self.assertEqual([child.tag for child in properties], [qn('w:rPr'), qn('w:pPrChange')])
        self.assertIsNotNone(properties.find(f'{qn("w:rPr")}/{qn("w:del")}'))
        self.assertEqual([child.tag for child in second.find(qn('w:pPr')).find(qn('w:rPr'))],
                         [qn('w:ins'), qn('w:del')])
        # Akapit z dopisanym tekstem nie jest pusty i przerywa serię.
        self.assertEqual(paragraphs[4]._p.xpath('.//w:del'), [])
        self.assertEqual(len(paragraphs), 6)


@tag('docx')
class TabIndentTests(SimpleTestCase):
    """Tabulator na początku akapitu → wcięcie akapitowe (zawsze, także bez reguł i ze śledzeniem zmian)."""

    def indented(self, document, rules=DEFAULT_EDITORIAL_RULES, **options):
        summary = {}
        result = Document(clean_docx(saved(document), rules, summary=summary, **options))
        return result, summary

    @staticmethod
    def first_line(paragraph):
        node = paragraph._p.find(f'{qn("w:pPr")}/{qn("w:ind")}')
        return None if node is None else (node.get(qn('w:firstLine')), node.get(qn('w:hanging')))

    def test_leading_tab_becomes_first_line_indent(self):
        """Wcięcie najczęstsze w dokumencie (bez niego 1,25 cm); tabulatory i odstępy przed tekstem znikają,
        tabulator w środku akapitu zostaje dla reguły tabulatorów; akapit z własnym wcięciem je zachowuje,
        a wcięcie wiszące ustępuje zwykłemu."""
        for name, common, expected in (('wcięcie dokumentu', '720', '720'), ('bez wcięć w dokumencie', None, '709')):
            with self.subTest(name):
                document = Document()
                if common:
                    for text in ('Narracja.', 'Dalej.'):
                        document.add_paragraph(text).paragraph_format.first_line_indent = 457200
                tab = document.add_paragraph()
                tab.add_run().add_tab()
                tab.add_run('Strzepnął\tpopiół.')
                document.add_paragraph(' \t\t Odprowadzany wzrokiem.')
                own = document.add_paragraph('\tWłasne wcięcie.')
                if common:
                    own.paragraph_format.first_line_indent = 360045
                hanging = document.add_paragraph('\tWiszące.')
                hanging._p.get_or_add_pPr().append(parse_xml(f'<w:ind {nsdecls("w")} w:left="0" w:hanging="360"/>'))
                for rules in (DEFAULT_EDITORIAL_RULES, ()):
                    result, summary = self.indented(document, rules)
                    paragraphs = result.paragraphs[len(result.paragraphs) - 4:]
                    self.assertEqual([p.text for p in paragraphs][:2],
                                     ['Strzepnął popiół.' if rules else 'Strzepnął\tpopiół.',
                                      'Odprowadzany wzrokiem.'])
                    self.assertEqual([self.first_line(p) for p in paragraphs],
                                     [(expected, None), (expected, None), ('567' if common else expected, None),
                                      (expected, None)])
                    self.assertEqual(summary['tab_indents'], 4)

    def test_tables_and_text_boxes_too_but_not_headings_lists_or_centred_text(self):
        """Tabela i pole tekstowe (kopia zapasowa liczona raz) dostają wcięcie; nagłówek, punkt listy, akapit
        wyśrodkowany i początek w śledzonej zmianie zostają bez wcięcia."""
        document = Document()
        document.add_heading('\tRozdział', 1)
        document.add_paragraph('\tPunkt', style='List Bullet')
        document.add_paragraph('\tŚrodek').alignment = WD_ALIGN_PARAGRAPH.CENTER
        document.add_table(rows=1, cols=1).cell(0, 0).text = '\tKomórka'
        add_text_box(document.add_paragraph('Akapit z polem.'), '&#9;W polu')
        inserted = document.add_paragraph()
        inserted._p.append(parse_xml(f'<w:ins {nsdecls("w")} w:id="9" w:author="R" w:date="2026-11-05T00:00:00Z">'
                                     '<w:r><w:tab/><w:t>Wstawione</w:t></w:r></w:ins>'))
        result, summary = self.indented(document, ())
        self.assertEqual(summary['tab_indents'], 2)
        self.assertTrue(all(self.first_line(p) is None or self.first_line(p)[0] is None for p in result.paragraphs))
        self.assertTrue(result.paragraphs[-1]._p.xpath('./w:ins/w:r/w:tab'))
        cell = result.tables[0].cell(0, 0).paragraphs[0]
        self.assertEqual((cell.text, self.first_line(cell)), ('Komórka', ('709', None)))
        boxes = result.element.body.xpath('.//w:txbxContent/w:p')
        self.assertEqual(len(boxes), 2)
        for box in boxes:
            self.assertEqual((box.xpath('./w:r/w:t/text()'), box.xpath('./w:r/w:tab'),
                              box.find(f'{qn("w:pPr")}/{qn("w:ind")}').get(qn('w:firstLine'))), (['W polu'], [], '709'))

    def test_tracked_mode_marks_tab_removal_and_indent(self):
        """Ze śledzeniem zmian: usunięcie tabulatora i nowe wcięcie są zmianami – odrzucenie przywraca tabulator
        i dawny układ akapitu, przyjęcie daje wcięcie bez tabulatora."""
        document = Document()
        document.add_paragraph('\t \tTekst  z  odstępami.')
        result = clean_docx(saved(document), DEFAULT_EDITORIAL_RULES, track_changes=True)
        self.assertEqual(_story_texts(result, 'accept')[0], ['Tekst z odstępami.'])
        self.assertEqual(_story_texts(result, 'reject')[0], ['\t \tTekst  z  odstępami.'])
        paragraph = Document(BytesIO(result.getvalue())).paragraphs[0]
        self.assertEqual(self.first_line(paragraph), ('709', None))
        change = paragraph._p.find(f'{qn("w:pPr")}/{qn("w:pPrChange")}')
        self.assertEqual((change.get(qn('w:author')), change.find(f'{qn("w:pPr")}/{qn("w:ind")}')), ('Odkurzacz', None))

    def test_normalized_formatting_drops_leading_tab(self):
        """Ujednolicenie formatowania (konwerter, Odkurzacz z opcją) daje wcięcie 1,25 cm, więc tabulator na
        początku akapitu treści znika; w tabeli i w akapicie wyśrodkowanym zostaje."""
        from core.services.document_formatting import normalize_docx
        document = Document()
        paragraph = document.add_paragraph()
        paragraph.add_run().add_tab()
        paragraph.add_run('Strzepnął popiół.')
        document.add_paragraph('\tŚrodek').alignment = WD_ALIGN_PARAGRAPH.CENTER
        document.add_table(rows=1, cols=1).cell(0, 0).text = '\tKomórka'
        result = Document(normalize_docx(saved(document)))
        self.assertEqual([p.text for p in result.paragraphs], ['Strzepnął popiół.', '\tŚrodek'])
        self.assertEqual(self.first_line(result.paragraphs[0])[0], '709')
        self.assertEqual(result.tables[0].cell(0, 0).text, '\tKomórka')
