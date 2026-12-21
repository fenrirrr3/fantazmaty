"""Pliki DOCX z wiadomości zgłoszenia (Dodaj do recenzji → pobieranie ze skrzynki).

Dwie rzeczy przed zapisem: podgląd samej treści dokumentu (akapity, bez formatowania) i sprawdzenie, czy w pliku
nie zostały dane autora z formularza – imię i nazwisko (także w odmianie i w odwrotnej kolejności) albo adres
e-mail – w treści, nagłówkach i stopkach, przypisach i komentarzach. Właściwości pliku (nazwa konta w Wordzie)
pomijamy: są w niemal każdym pliku i nie trafiają do recenzentów jako treść. Plik z danymi autora jest
wstrzymywany w core/views/mailbox.py, dopóki koordynator nie zaakceptuje ostrzeżenia.

Plik jest tylko czytany; XML parsowany bez encji i sieci, części ponad limit rozmiaru są pomijane z komunikatem.
"""
import re
import zipfile
from io import BytesIO

from lxml import etree

W = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'
FALLBACK = '{http://schemas.openxmlformats.org/markup-compatibility/2006}Fallback'
PREVIEW_CHARS = 200_000
MAX_PART = 30 * 1024 * 1024
VOWELS = 'aeiouyąęó'
# Końcówki odmiany imion i nazwisk (Julia → Julii, Moskalik → Moskalikiem, Kowalska → Kowalskiej); dowolny dopisek
# dawałby fałszywe trafienia (Julia → Juliusz).
ENDINGS = ('iego', 'iemu', 'owie', 'ego', 'emu', 'owi', 'iem', 'iej', 'ami', 'ach', 'ów', 'om', 'ej', 'em', 'ie',
           'ii', 'ia', 'ią', 'ię', 'io', 'iu', 'im', 'a', 'e', 'i', 'o', 'u', 'y', 'ą', 'ę')
PLACES = (('treść', ('word/document.xml',)), ('nagłówek lub stopka', ()), ('przypisy', ('word/footnotes.xml', 'word/endnotes.xml')),
          ('komentarze', ('word/comments.xml',)))


class UnreadableDocx(Exception):
    pass


def _xml(archive, name):
    try:
        info = archive.getinfo(name)
    except KeyError:
        return None
    if info.file_size > MAX_PART:
        raise UnreadableDocx(f'część {name} jest zbyt duża do podglądu')
    try:
        return etree.fromstring(archive.read(name), etree.XMLParser(
            resolve_entities=False, no_network=True, huge_tree=False, remove_comments=True))
    except (etree.XMLSyntaxError, ValueError) as error:
        raise UnreadableDocx(f'nie można odczytać {name}') from error


def _own_nodes(paragraph):
    """Elementy akapitu bez akapitów zagnieżdżonych (pole tekstowe) – te są osobnymi akapitami."""
    for node in paragraph:
        if node.tag != f'{{{W}}}p':
            yield node
            yield from _own_nodes(node)


def _paragraphs(root):
    """Tekst akapitów z tabulatorami i podziałami wierszy (także tekst usunięty w śledzeniu zmian).

    Pole tekstowe jest w pliku zapisane dwa razy (``mc:AlternateContent`` – wersja dla starszych programów);
    czytamy tylko pierwszą."""
    if root is None:
        return []
    etree.strip_elements(root, FALLBACK, with_tail=False)
    result = []
    for paragraph in root.iter(f'{{{W}}}p'):
        pieces = []
        for node in _own_nodes(paragraph):
            if node.tag in (f'{{{W}}}t', f'{{{W}}}delText') and node.text:
                pieces.append(node.text)
            elif node.tag == f'{{{W}}}tab':
                pieces.append('\t')
            elif node.tag in (f'{{{W}}}br', f'{{{W}}}cr'):
                pieces.append('\n')
        text = ''.join(pieces).strip()
        if text:
            result.append(text)
    return result


def read_docx(data):
    """{miejsce: [akapity]} dla treści, nagłówków i stopek, przypisów i komentarzy; UnreadableDocx – plik uszkodzony."""
    try:
        with zipfile.ZipFile(BytesIO(data)) as archive:
            if 'word/document.xml' not in archive.namelist():
                raise UnreadableDocx('brak treści dokumentu (word/document.xml)')
            edges = sorted((item for item in archive.namelist() if re.fullmatch(r'word/(header|footer)\d*\.xml', item)),
                           key=lambda item: (not item.startswith('word/header'), item))
            parts = {}
            for place, names in PLACES:
                parts[place] = [text for name in (names or edges) for text in _paragraphs(_xml(archive, name))]
            return parts
    except (zipfile.BadZipFile, OSError, RuntimeError, NotImplementedError) as error:
        raise UnreadableDocx('to nie jest poprawny plik DOCX') from error


def _word(word):
    """Wzorzec słowa imienia albo nazwiska z odmianą, wielkość liter jak w formularzu albo wersalikami."""
    word = word.strip(".,'’-")
    if len(word) < 2:
        return None
    stem = word[:-1] if len(word) > 3 and word[-1].lower() in VOWELS else word
    variants = sorted({stem, stem.upper(), stem[:1].upper() + stem[1:]}, key=len, reverse=True)
    endings = sorted({*ENDINGS, *(item.upper() for item in ENDINGS)}, key=len, reverse=True)
    return rf'(?:{"|".join(re.escape(item) for item in variants)})(?:{"|".join(endings)})?'


def author_patterns(message):
    """[(etykieta, wyrażenie)] dla danych autora z formularza: imię i nazwisko (obok siebie, w dowolnej kolejności,
    także w odmianie) oraz e-mail. Samo imię albo samo nazwisko nie wystarcza."""
    patterns = []
    words = (message.get('author') or '').split()
    if len(words) >= 2 and (first := _word(words[0])) and (last := _word(words[-1])):
        patterns.append(('imię i nazwisko', rf'(?<!\w)(?:{first}\s+{last}|{last}\s+{first})(?!\w)'))
    email = (message.get('email') or '').strip()
    if '@' in email:
        patterns.append(('e-mail', rf'(?i)(?<![\w.+-]){re.escape(email)}(?![\w-])'))
    return patterns


def find_author_data(parts, message):
    """[{'label', 'where', 'text'}] – każde dane autora raz na miejsce (np. imię i nazwisko w treści)."""
    found = []
    for label, pattern in author_patterns(message):
        for where, paragraphs in parts.items():
            match = re.search(pattern, '\n'.join(paragraphs))
            if match:
                found.append({'label': label, 'where': where, 'text': match.group(0)})
    return found


def docx_file(name, data, message):
    """Podgląd jednego DOCX: akapity treści (najwyżej PREVIEW_CHARS znaków) i znalezione dane autora."""
    try:
        parts = read_docx(data)
    except UnreadableDocx as error:
        return {'name': name, 'paragraphs': [], 'truncated': False, 'author_data': [],
                'error': f'Nie udało się odczytać pliku: {error}.'}
    paragraphs, size, truncated = [], 0, False
    for paragraph in parts['treść']:
        if size + len(paragraph) > PREVIEW_CHARS:
            truncated = True
            break
        paragraphs.append(paragraph)
        size += len(paragraph)
    return {'name': name, 'paragraphs': paragraphs, 'truncated': truncated, 'error': '',
            'author_data': find_author_data(parts, message)}


def message_docx(message):
    """Podglądy wszystkich załączników .docx wiadomości (pozostałe pliki pomija)."""
    return [docx_file(name, data, message) for name, data in message.get('files', [])
            if str(name).lower().endswith('.docx')]
