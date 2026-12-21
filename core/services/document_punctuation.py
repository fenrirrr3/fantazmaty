"""Uwagi po Odkurzaczu: miejsca, których program nie poprawia sam, bo wymagają decyzji korektora.

Niezamknięte cudzysłowy i nawiasy, sprzeczne znaki obok siebie („?.”, „,.”) oraz kropka przed myślnikiem,
po którym stoi mała litera bez czasownika mówienia. Tekst dokumentu nie jest zmieniany.
"""
import re

from docx import Document
from docx.oxml.ns import qn

if __package__:
    from .document_stories import document_stories
    from .odkurzacz import (ATTRIBUTION_DOT_RE, CAPITALIZATION_ABBREVIATION_RE, EMOTICON_RE, SEPARATOR_CHARS,
                            TECHNICAL_RE, _deleted)
else:
    from document_stories import document_stories
    from odkurzacz import (ATTRIBUTION_DOT_RE, CAPITALIZATION_ABBREVIATION_RE, EMOTICON_RE, SEPARATOR_CHARS,
                           TECHNICAL_RE, _deleted)

PAIRED_MARKS = {'”': '„', '»': '«', ')': '(', ']': '[', '}': '{'}
QUOTE_MARKS = '„«'
# Cytat z kilku akapitów: każdy zaczyna się cudzysłowem, zamyka dopiero ostatni.
QUOTE_PARAGRAPHS = 15
# „a)”, „1)”, „12)” na początku akapitu albo po odstępie to punkt wyliczenia, nie nawias bez pary.
LIST_POINT_RE = re.compile(r'(?<![^\s])\w{1,3}\)')
CONFLICTING_MARKS_RE = re.compile(r'[?!]\.(?!\.)|[,;:][.?!]|\.[,;?!]')
STRAIGHT_QUOTE_RE = re.compile(r'(?<!\d)"')
NOTE_TITLES = {
    'open_quote': 'Niezamknięty cudzysłów', 'close_quote': 'Cudzysłów zamykający bez otwierającego',
    'open_bracket': 'Niezamknięty nawias', 'close_bracket': 'Nawias zamykający bez otwierającego',
    'conflicting': 'Sprzeczne znaki obok siebie', 'dash_dot': 'Kropka przed myślnikiem i małą literą',
}
NOTE_EXAMPLES = 8
NOTE_CONTEXT = 28


def _visible_text(paragraph):
    """Tekst akapitu bez usunięć śledzonych; miękki enter jako odstęp, inne obiekty pominięte."""
    parts = []
    for node in paragraph._p.iter(qn('w:t'), qn('w:tab'), qn('w:br'), qn('w:cr')):
        if node.getparent().tag != qn('w:r') or _deleted(node):
            continue
        # Pole tekstowe wewnątrz akapitu ma własne akapity – sprawdzane osobno.
        if next(node.iterancestors(qn('w:p'))) is paragraph._p:
            parts.append(node.text or '' if node.tag == qn('w:t') else ' ')
    return ''.join(parts)


def _excerpt(text, position):
    """Fragment wokół miejsca: pełne słowa, wielokropek tam, gdzie tekst ucięto."""
    start, end = max(0, position - NOTE_CONTEXT), min(len(text), position + NOTE_CONTEXT)
    if start:
        start = text.find(' ', start, position) + 1 or start
    if end < len(text):
        end = max(text.rfind(' ', position + 1, end), position + 1) if ' ' in text[position + 1:end] else end
    return ('…' if start else '') + text[start:end].strip() + ('…' if end < len(text) else '')


def _hide(match):
    return ' ' * len(match[0])


def _story_findings(texts):
    """[(rodzaj, numer akapitu, pozycja)] dla akapitów jednej części dokumentu."""
    findings, waiting = [], None  # waiting: cudzysłów czekający na zamknięcie w dalszym akapicie
    for index, text in enumerate(texts):
        if waiting is not None and index - waiting[0] > QUOTE_PARAGRAPHS:
            findings.append(('open_quote', *waiting))
            waiting = None
        if not text.strip() or set(text) <= SEPARATOR_CHARS:
            continue
        plain = EMOTICON_RE.sub(_hide, TECHNICAL_RE.sub(_hide, text))
        if (waiting is not None and not texts[waiting[0]][:waiting[1]].strip()
                and plain.lstrip().startswith('„') and plain.rstrip(' .,;').endswith('”')):
            waiting = None  # ostatni akapit cytatu, w którym każdy akapit zaczyna się cudzysłowem
        opened = []
        points = {match.end() - 1 for match in LIST_POINT_RE.finditer(plain)}
        for position, char in enumerate(plain):
            if char in PAIRED_MARKS.values():
                opened.append((char, position))
                continue
            if char not in PAIRED_MARKS:
                continue
            wanted = PAIRED_MARKS[char]
            match = next((item for item in reversed(opened) if item[0] == wanted), None)
            if match:
                opened.remove(match)
            elif char == '”' and waiting is not None:
                waiting = None
            elif char == ')' and position in points:
                continue
            else:
                findings.append(('close_quote' if wanted in QUOTE_MARKS else 'close_bracket', index, position))
        straight = [match.start() for match in STRAIGHT_QUOTE_RE.finditer(plain)]
        if len(straight) % 2:
            findings.append(('open_quote', index, straight[-1]))
        for char, position in opened:
            if char != '„':
                findings.append(('open_quote' if char == '«' else 'open_bracket', index, position))
            elif waiting is None:
                waiting = (index, position)
            elif plain[:position].strip():  # nowy cytat w środku akapitu, a poprzedni nadal otwarty
                findings.append(('open_quote', *waiting))
                waiting = (index, position)
        abbreviations = {match.end() - 1 for match in CAPITALIZATION_ABBREVIATION_RE.finditer(plain)}
        findings.extend(('conflicting', index, match.start()) for match in CONFLICTING_MARKS_RE.finditer(plain)
                        if match.start() not in abbreviations and not _single_letter(plain, match.start()))
        findings.extend(('dash_dot', index, match.start()) for match in ATTRIBUTION_DOT_RE.finditer(plain)
                        if match.start() not in abbreviations)
    if waiting is not None:
        findings.append(('open_quote', *waiting))
    return findings


def _single_letter(text, dot):
    """Kropka po jednej literze lub cyfrze: inicjał („Jan K., lat 30”), liczba porządkowa („w 1.,”)."""
    return text[dot] == '.' and dot > 0 and (text[dot - 1].isdigit() or (
        text[dot - 1].isalpha() and not text[max(0, dot - 2):dot - 1].isalpha()))


def punctuation_notes(source):
    """Uwagi (po jednej na rodzaj, z przykładami) o znakach do sprawdzenia w dokumencie DOCX."""
    source.seek(0)
    stories, _ = document_stories(Document(source), include_fallback=False)
    examples = {}
    for story in stories:
        texts = [_visible_text(paragraph) for paragraph in story.paragraphs]
        for kind, index, position in _story_findings(texts):
            examples.setdefault(kind, []).append(_excerpt(texts[index], position))
    notes = []
    for kind, title in NOTE_TITLES.items():
        found = examples.get(kind)
        if found:
            shown = ' | '.join(found[:NOTE_EXAMPLES])
            rest = f' | i jeszcze {len(found) - NOTE_EXAMPLES}' if len(found) > NOTE_EXAMPLES else ''
            notes.append(f'Do sprawdzenia – {title} ({len(found)}): {shown}{rest}')
    return notes
