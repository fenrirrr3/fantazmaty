"""Dodaj do recenzji → pliki DOCX z wiadomości: podgląd samej treści dokumentu oraz dane autora z formularza
(imię i nazwisko, e-mail) w pliku – ostrzeżenie przed pobraniem; plik z danymi nie jest pobierany, przetwarzany ani
zapisywany (Pobrano: Nie), pozostałe pobierają się normalnie, a po akceptacji ostrzeżenia także on."""
from email.message import EmailMessage
from io import BytesIO
from unittest.mock import patch
from zipfile import ZipFile

from django.contrib.messages import get_messages
from django.test import SimpleTestCase, TestCase, tag
from docx import Document
from lxml import html

from core.models import MailboxDownload
from core.services import docx_preview as module
from core.services.docx_preview import author_patterns, docx_file, find_author_data, message_docx, read_docx
from core.services.mailbox_import import parse_message
from texts.models import Review

from .support import CSV_LINE, SubmissionMailboxMixin

AUTHOR = {'author': 'Julia Moskalik', 'email': 'girl@example.com'}
OTHER_LINE = 'Ola Zięba;Inny tekst;fantasy;12000;ola@example.com;600100200;Na pokład, psubraty'


def docx(body=('Tytuł opowiadania', 'Pierwszy akapit.'), *, creator='', header='', footer='', comment=None):
    document = Document()
    for text in body:
        document.add_paragraph(text)
    document.core_properties.author = creator
    document.core_properties.comments = ''
    section = document.sections[0]
    if header:
        section.header.paragraphs[0].text = header
    if footer:
        section.footer.paragraphs[0].text = footer
    if comment:
        document.add_comment(document.paragraphs[0].runs[0], text=comment, author='Ktoś', initials='K')
    stream = BytesIO()
    document.save(stream)
    return stream.getvalue()


class AuthorDataTests(SimpleTestCase):
    def found(self, text, message=AUTHOR):
        return [(item['label'], item['text']) for item in find_author_data({'treść': [text]}, message)]

    def test_full_name_in_any_order_and_inflection_or_email(self):
        """Imię i nazwisko obok siebie (w odmianie, wersalikami, odwrotnie) albo e-mail; samo imię lub nazwisko,
        inne imię z tym nazwiskiem i fragment innego adresu – nie."""
        cases = [
            ('Julia Moskalik', [('imię i nazwisko', 'Julia Moskalik')]),
            ('opowiadanie Julii Moskalik', [('imię i nazwisko', 'Julii Moskalik')]),
            ('MOSKALIK JULIA', [('imię i nazwisko', 'MOSKALIK JULIA')]),
            ('Moskalik\tJulia', [('imię i nazwisko', 'Moskalik\tJulia')]),
            ('Pisz: GIRL@Example.com', [('e-mail', 'GIRL@Example.com')]),
            ('Julia napisała. Moskalik poprawił.', []),
            ('Juliusz Moskalik', []),
            ('Julia Moskalikowska', []),
            ('mygirl@example.com, girl@example.community', []),
        ]
        for text, expected in cases:
            with self.subTest(text):
                self.assertEqual(self.found(text), expected)

    def test_missing_or_single_word_author_checks_only_email(self):
        self.assertEqual(author_patterns({}), [])
        self.assertEqual([label for label, _ in author_patterns({'author': 'Julia', 'email': 'a@b.pl'})], ['e-mail'])
        self.assertEqual(self.found('Maria Nowak-Kowalska',
                                    {'author': 'Maria Anna Nowak-Kowalska'}), [('imię i nazwisko', 'Maria Nowak-Kowalska')])


def with_text_box(text):
    """DOCX z polem tekstowym w akapicie; Word zapisuje je dwa razy (mc:Choice i mc:Fallback dla starszych wersji)."""
    from docx.oxml import parse_xml
    document = Document()
    paragraph = document.add_paragraph('Akapit z polem')
    box = ('<w:txbxContent xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
           f'<w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:txbxContent>')
    paragraph.runs[0]._r.append(parse_xml(
        '<mc:AlternateContent xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006">'
        f'<mc:Choice Requires="wps">{box}</mc:Choice><mc:Fallback>{box}</mc:Fallback></mc:AlternateContent>'))
    stream = BytesIO()
    document.save(stream)
    return stream.getvalue()


@tag('docx')
class DocxFileTests(SimpleTestCase):
    def test_text_box_is_shown_once_and_checked_for_author_data(self):
        """Treść pola tekstowego jest w podglądzie jednym osobnym akapitem i też jest sprawdzana pod kątem autora."""
        preview = docx_file('pole.docx', with_text_box('Julia Moskalik'), AUTHOR)
        self.assertEqual(preview['paragraphs'], ['Akapit z polem', 'Julia Moskalik'])
        self.assertEqual([item['label'] for item in preview['author_data']], ['imię i nazwisko'])

    def test_preview_is_plain_document_text(self):
        """Podgląd to akapity treści w kolejności – bez nagłówków, stopek, komentarzy i właściwości."""
        data = docx(('Tytuł', 'Drugi akapit\tz tabulatorem'), creator='Julia Moskalik', header='Nagłówek',
                    footer='Stopka', comment='Komentarz')
        preview = docx_file('tekst.docx', data, {})
        self.assertEqual((preview['paragraphs'], preview['truncated'], preview['error']),
                         (['Tytuł', 'Drugi akapit\tz tabulatorem'], False, ''))

    def test_author_data_found_in_text_headers_footers_and_comments_not_in_properties(self):
        """Dane autora szukane w treści, nagłówku, stopce i komentarzach – raz na miejsce; autor pliku we
        właściwościach (nazwa konta w Wordzie) nie jest ostrzeżeniem."""
        data = docx(('Opowiadanie', 'Kontakt: girl@example.com, Julia Moskalik'), header='Moskalik Julia – szkic',
                    footer='Strona', comment='Uwagi dla Julii Moskalik', creator='Julia Moskalik')
        found = docx_file('tekst.docx', data, AUTHOR)['author_data']
        self.assertEqual([(item['label'], item['where']) for item in found],
                         [('imię i nazwisko', 'treść'), ('imię i nazwisko', 'nagłówek lub stopka'),
                          ('imię i nazwisko', 'komentarze'), ('e-mail', 'treść')])
        self.assertEqual(docx_file('czysty.docx', docx(creator='Julia Moskalik'), AUTHOR)['author_data'], [])

    def test_long_document_preview_is_shortened_but_checked_whole(self):
        body = ['Akapit ' * 50] * 10 + ['Julia Moskalik']
        with patch.object(module, 'PREVIEW_CHARS', 1000):
            preview = docx_file('dlugi.docx', docx(body), AUTHOR)
        self.assertTrue(preview['truncated'])
        self.assertLessEqual(sum(len(item) for item in preview['paragraphs']), 1000)
        self.assertEqual([item['where'] for item in preview['author_data']], ['treść'])

    def test_unreadable_files_report_error_without_author_check(self):
        def zipped(**parts):
            stream = BytesIO()
            with ZipFile(stream, 'w') as archive:
                for name, content in parts.items():
                    archive.writestr(name.replace('__', '/'), content)
            return stream.getvalue()
        cases = {'nie ZIP': (b'to nie docx', 'to nie jest poprawny plik DOCX'),
                 'bez treści': (zipped(**{'docProps__core.xml': '<x/>'}), 'brak treści dokumentu'),
                 'zły XML': (zipped(**{'word__document.xml': '<w:document'}), 'nie można odczytać word/document.xml')}
        for label, (data, message) in cases.items():
            with self.subTest(label):
                preview = docx_file('plik.docx', data, AUTHOR)
                self.assertIn(message, preview['error'])
                self.assertEqual((preview['paragraphs'], preview['author_data']), ([], []))
        with patch.object(module, 'MAX_PART', 10):
            self.assertIn('zbyt duża', docx_file('plik.docx', docx(), AUTHOR)['error'])

    def test_entities_are_not_expanded(self):
        evil = ('<?xml version="1.0"?><!DOCTYPE d [<!ENTITY x SYSTEM "file:///etc/passwd">]>'
                '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                '<w:body><w:p><w:r><w:t>&x;Tekst</w:t></w:r></w:p></w:body></w:document>')
        stream = BytesIO()
        with ZipFile(stream, 'w') as archive:
            archive.writestr('word/document.xml', evil)
        self.assertNotIn('root:', repr(read_docx(stream.getvalue())))

    def test_only_docx_attachments_are_previewed(self):
        message = {**AUTHOR, 'files': [('tekst.DOCX', docx()), ('opis.pdf', b'%PDF'), ('notatka.txt', b'Julia Moskalik')]}
        self.assertEqual([item['name'] for item in message_docx(message)], ['tekst.DOCX'])


def mail_with(data, line=CSV_LINE, subject='Julia Moskalik – Potworna Przystan'):
    msg = EmailMessage()
    msg['From'] = 'other@example.com'
    msg['Subject'] = subject
    msg.set_content(line)
    msg.add_attachment(data, maintype='application',
                       subtype='vnd.openxmlformats-officedocument.wordprocessingml.document', filename='tekst.docx')
    return msg.as_bytes()


@tag('docx', 'external')
class AuthorDataDownloadTests(SubmissionMailboxMixin, TestCase):
    """12 – plik z imieniem i nazwiskiem autora, 13 – czysty plik innej osoby."""

    def setUp(self):
        super().setUp()
        raws = {12: mail_with(docx(('Julia Moskalik', 'Potworna przystań – treść.'))),
                13: mail_with(docx(('Inny tekst', 'Czysta treść.')), OTHER_LINE, 'Ola Zięba – Inny tekst')}
        patcher = patch('core.views.mailbox.fetch_messages',
                        side_effect=lambda config, validity, uids, *args, **kwargs: [parse_message(uid, raws[uid]) for uid in uids])
        patcher.start()
        self.addCleanup(patcher.stop)

    def preview(self, uids=(12, 13), **extra):
        payload = {**self.payload(uids=uids), **extra}
        response = self.client.post(self.url, payload)
        self.assertEqual(response.status_code, 200)
        return payload, response, html.fromstring(response.content.decode())

    def confirm(self, payload, response, **extra):
        return self.client.post(self.url, {**payload, 'action': 'confirm', 'approve': 'on',
                                           'preview': response.context['preview_token'], **extra})

    def zip_names(self, response):
        with ZipFile(BytesIO(b''.join(response.streaming_content))) as archive:
            return archive.namelist()

    def test_preview_shows_document_text_and_warning_before_download(self):
        """Podgląd: treść każdego pliku jako akapity, ostrzeżenie z plikiem, rodzajem danych i miejscem, niezaznaczona
        akceptacja w formularzu zatwierdzenia, a w tabeli status „Wstrzymane”; nic nie zapisane."""
        _, response, doc = self.preview()
        texts = [[p.text for p in item.xpath('.//div[contains(@class,"docx-preview-body")]/p')]
                 for item in doc.xpath('//details[@data-docx-preview]')]
        self.assertEqual(texts, [['Julia Moskalik', 'Potworna przystań – treść.'], ['Inny tekst', 'Czysta treść.']])
        warning = doc.xpath('//fieldset[@data-author-data]')[0]
        self.assertEqual(warning.xpath('.//li/@data-author-data-uid'), ['12'])
        self.assertIn('tekst.docx – imię i nazwisko „Julia Moskalik” (treść)', warning.text_content())
        box = warning.xpath('.//input[@name="accept_author_data"]')[0]
        self.assertEqual((box.get('value'), box.get('form'), box.get('checked')), ('12', 'mailbox-confirm-form', None))
        statuses = [row.xpath('string(td[last()])') for row in doc.xpath('//h2[.="Podgląd zgłoszeń"]/following::table[1]//tbody/tr')]
        self.assertIn('Wstrzymane – dane autora w pliku (Pobrano: Nie)', statuses[0])
        self.assertEqual(statuses[1].strip(), 'Nowe zgłoszenie')
        self.assertEqual((Review.objects.count(), MailboxDownload.objects.count()), (0, 0))

    def test_confirm_downloads_clean_files_and_withholds_the_one_with_author_data(self):
        """Zatwierdzenie bez akceptacji: ZIP i zapis tylko dla czystego pliku; wiadomość z danymi autora bez
        zgłoszenia i bez znacznika pobrania (Pobrano: Nie), komunikat o wstrzymaniu."""
        payload, response, _ = self.preview()
        result = self.confirm(payload, response)
        self.assertTrue(result.streaming)
        self.assertEqual(len(self.zip_names(result)), 1)
        self.assertEqual(list(Review.objects.values_list('title', flat=True)), ['Inny tekst'])
        self.assertEqual(list(MailboxDownload.objects.values_list('uid', flat=True)), [13])
        self.assertIn('Wstrzymano wiadomości z danymi autora w pliku: 1', [str(m) for m in get_messages(result.wsgi_request)][-1])

    def test_accepting_warning_needs_new_preview_and_then_downloads_the_file(self):
        """Zaznaczenie akceptacji zmienia podgląd: pierwsze zatwierdzenie pokazuje nowy (z zaznaczonym polem
        i statusem „zaakceptowane”), drugie pobiera oba pliki i zapisuje oba zgłoszenia."""
        payload, response, _ = self.preview()
        again = self.confirm(payload, response, accept_author_data='12')
        self.assertEqual(again.status_code, 400)
        self.assertIn('Zmieniono akceptację plików z danymi autora', again.context['error'])
        doc = html.fromstring(again.content.decode())
        self.assertEqual(doc.xpath('//input[@name="accept_author_data"]/@checked'), ['checked'])
        self.assertIn('Dane autora w pliku zaakceptowane', doc.text_content())
        self.assertEqual(Review.objects.count(), 0)
        result = self.confirm(payload, again, accept_author_data='12')
        self.assertTrue(result.streaming)
        self.assertEqual(len(self.zip_names(result)), 2)
        self.assertEqual(sorted(Review.objects.values_list('title', flat=True)), ['Inny tekst', 'Potworna Przystan'])
        self.assertEqual(sorted(MailboxDownload.objects.values_list('uid', flat=True)), [12, 13])
        # Akceptacja dotyczy tylko wskazanej, oflagowanej wiadomości.
        self.assertEqual(again.context['preview_messages'][1]['author_data_accepted'], False)

    def test_only_withheld_message_saves_nothing(self):
        """Wybrana tylko wiadomość z danymi autora: zatwierdzenie bez akceptacji niczego nie zapisuje i mówi dlaczego."""
        payload, response, _ = self.preview(uids=(12,))
        result = self.confirm(payload, response)
        self.assertEqual(result.status_code, 400)
        self.assertIn('Niczego nie pobrano: wszystkie wybrane pliki zawierają dane autora', result.context['error'])
        self.assertEqual((Review.objects.count(), MailboxDownload.objects.count()), (0, 0))
