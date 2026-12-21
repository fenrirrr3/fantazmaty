"""Repeat analysis from the desktop application, independent of Django/GUI."""
import random
import re
import unicodedata
from collections import OrderedDict
from threading import RLock
from copy import deepcopy
from dataclasses import dataclass
from functools import lru_cache
from typing import Optional
from io import BytesIO
from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import RGBColor
from docx.text.run import Run
from docx.enum.text import WD_COLOR_INDEX
from lxml import etree

if __package__:
    from .document_progress import report as report_progress
    from .document_errors import DocumentInputError
    from .document_stories import document_stories
else:
    from document_progress import report as report_progress
    from document_errors import DocumentInputError
    from document_stories import document_stories

WINDOW_SIZE = 35
MIN_WORD_LENGTH = 4
MODEL_NAME = 'pl_core_news_sm'
BATCH_SIZE = 128


@lru_cache(maxsize=1)
def _get_nlp():
    import spacy
    # NER nie jest używany; zachowujemy parser i zależności lematyzatora.
    try:
        return spacy.load(MODEL_NAME, exclude=['ner'])
    except OSError as error:
        raise ImportError('Brakuje polskiego modelu analizy.') from error


@lru_cache(maxsize=1)
def _get_morfeusz():
    """Słownik fleksyjny SGJP albo None, gdy pakiet nie jest zainstalowany (wtedy decyduje sam model)."""
    try:
        import morfeusz2
    except ImportError:
        return None
    return morfeusz2.Morfeusz()


@lru_cache(maxsize=50000)
def _dictionary_lemmas(form):
    """Hasła słownika dla formy: „rąk” → {ręka}; pusty zbiór dla słów spoza słownika."""
    morfeusz = _get_morfeusz()
    if morfeusz is None:
        return frozenset()
    # Tylko pierwszy człon: „byłem” to był + -em, a końcówka jest w słowniku osobną formą „być”.
    return frozenset(lemma.split(':')[0].lower() for start, _, (_, lemma, tags, *_) in morfeusz.analyse(form)
                     if start == 0 and tags != 'ign')


def _unused_pipes(nlp, purpose):
    """Składniki modelu zbędne do lematów albo do granic zdań.

    Wyniki są identyczne: lematyzator (edit tree) i parser korzystają tylko ze
    wspólnego tok2vec. Tagger ma własną sieć, więc jego pominięcie oszczędza
    około połowy czasu. Lematyzator regułowy potrzebuje części mowy – wtedy
    pomijane są tylko składniki od zdań (parser, senter, ner).
    """
    from spacy.pipeline import EditTreeLemmatizer
    if purpose == 'sentences':
        needed = {'tok2vec', 'parser', 'senter'}
    elif purpose == 'context':
        # Lematy w kontekście zdania i jego granice z jednego przebiegu.
        needed = {'tok2vec', 'parser', 'senter', 'lemmatizer'}
    elif 'lemmatizer' in nlp.pipe_names and isinstance(nlp.get_pipe('lemmatizer'), EditTreeLemmatizer):
        needed = {'tok2vec', 'lemmatizer'}
    else:
        # Parser jest potrzebny przy zdaniach, nie przy izolowanych słowach.
        return [name for name in ('parser', 'senter', 'ner') if name in nlp.pipe_names]
    return [name for name in nlp.pipe_names if name not in needed]


def _lemma_from_doc(doc, fallback: str) -> str:
    if not doc or not doc[0].lemma_:
        return fallback
    return doc[0].lemma_.lower()


def _form(word: str) -> str:
    """Klucz słowa: małe litery w postaci NFC (np. „ę” zapisane jako „e” + ogonek)."""
    return unicodedata.normalize('NFC', word.lower())


# Zakres każdej składowej losowanej barwy. Dolna granica i suma składowych odcinają barwy prawie czarne.
DARK_RANGE = (30, 160)
DARK_MIN_SUM = 300
LIGHT_RANGE = (160, 220)


def dark_rgb() -> RGBColor:
    while True:
        color = [random.randint(*DARK_RANGE) for _ in range(3)]
        if sum(color) >= DARK_MIN_SUM:
            return RGBColor(*color)


def light_rgb() -> RGBColor:
    # Bez barw prawie białych: na białej stronie byłyby nieczytelne.
    return RGBColor(*(random.randint(*LIGHT_RANGE) for _ in range(3)))


def first5(word: str) -> str:
    return word.lower()[:5]


@dataclass
class Token:
    text: str
    lemma: Optional[str] = None
    context_lemma: Optional[str] = None
    stem5: Optional[str] = None
    word_len: int = 0
    color: Optional[RGBColor] = None
    highlight: Optional[int] = None
    ignored: bool = False
    position: Optional[int] = None  # miejsce w zakresie wyszukiwania (domyślnie numer na liście słów)


def _find_repeat_groups(words, window_size=WINDOW_SIZE, include_prefix_matches=False):
    """Indeks pozycji; sąsiednie pozycje wystarczą do wykrycia członków grupy.

    Grupy są w kolejności pierwszego wystąpienia pary powtórzeń w tekście.
    Wyjątki zajmują pozycje w oknie, ale nie trafiają do indeksu.
    """
    buckets = {}
    places = [index if token.position is None else token.position for index, token in enumerate(words)]
    for i, token in enumerate(words):
        if not token.ignored:
            if token.lemma:
                buckets.setdefault(('lemma', token.lemma, None), []).append(i)
            # Lemat z kontekstu zdania (drugi głos modelu): formy, których lemat izolowany
            # rozminął się z kontekstowym, wciąż trafiają do wspólnej grupy.
            if token.context_lemma and token.context_lemma != token.lemma:
                buckets.setdefault(('lemma', token.context_lemma, None), []).append(i)
            if include_prefix_matches and token.stem5:
                category = 5 if token.word_len == 5 else 6
                buckets.setdefault(('stem5', token.stem5, category), []).append(i)
    groups, first_pairs = {}, {}
    for (kind, value, _), positions in buckets.items():
        key = (kind, value)
        for left, right in zip(positions, positions[1:]):
            if places[right] - places[left] <= window_size:
                groups.setdefault(key, set()).update((left, right))
                pair = (left, right, 0 if kind == 'lemma' else 1)
                first_pairs[key] = min(first_pairs.get(key, pair), pair)
    return {key: groups[key] for key in sorted(groups, key=first_pairs.__getitem__)}


def _merged_groups(groups):
    """Grupy o wspólnym słowie to jedno powtórzenie w jednym kolorze: „Marta, Martę” i „Martę, Marcie”."""
    owner, merged = {}, {}
    for number, indices in enumerate(groups.values()):
        joined = {owner[index] for index in indices if index in owner}
        target = min(joined, default=number)
        members = merged.setdefault(target, set())
        members |= indices
        for other in joined - {target}:
            members |= merged.pop(other)
        owner.update(dict.fromkeys(members, target))
    return [merged[number] for number in sorted(merged)]


def _assign_colors(words, groups, color_palette='dark'):
    for indices in _merged_groups(groups):
        color = light_rgb() if color_palette == 'light' else dark_rgb()
        for index in indices:
            words[index].color = color


def _color_spans(tokens):
    """Scal sąsiednie fragmenty o tym samym kolorze w obrębie runu."""
    spans = []
    end = 0
    for token in tokens:
        if not token.text:
            continue
        end += len(token.text)
        if spans and spans[-1][1:] == (token.color, token.highlight):
            spans[-1] = (end, token.color, token.highlight)
        else:
            spans.append((end, token.color, token.highlight))
    return spans


def _child_text(child):
    if child.tag == qn('w:t'):
        return child.text or ''
    # Używamy interpretacji tekstu bieżącej wersji python-docx, także dla
    # tabulatorów, podziałów wiersza/strony i nierozdzielających łączników.
    probe = OxmlElement('w:r')
    probe.append(deepcopy(child))
    return probe.text or ''


def _styled_rpr(rpr, rpr_key, color, highlight, parent, cache):
    """rPr runu z kolorem/tłem; wzór liczony raz dla danego rPr i stylu.

    Ustawianie koloru przez python-docx jest kosztowne, a te same rPr
    powtarzają się w całym dokumencie. Zwraca element do skopiowania lub None.
    """
    key = (rpr_key, color, highlight)
    if key not in cache:
        probe = OxmlElement('w:r')
        if rpr is not None:
            probe.append(deepcopy(rpr))
        wrapper = Run(probe, parent)
        if color is not None:
            wrapper.font.color.rgb = color
        if highlight is not None:
            wrapper.font.highlight_color = highlight
        cache[key] = probe.rPr
    return cache[key]


def _apply_run_colors(run, tokens, styles=None):
    spans = _color_spans(tokens)
    protected_nodes = any(child.tag not in (qn('w:rPr'), qn('w:t'), qn('w:tab'))
                          for child in run._r)
    if not spans or (len(spans) <= 1 and not protected_nodes):
        if spans and spans[0][1] is not None:
            run.font.color.rgb = spans[0][1]
        if spans and spans[0][2] is not None:
            run.font.highlight_color = spans[0][2]
        return

    original = run._r
    children = [(child, _child_text(child)) for child in original
                if child.tag != qn('w:rPr')]
    if ''.join(text for _, text in children) != run.text:
        raise DocumentInputError('unsupported_run')

    rpr = original.rPr
    replacements = []
    styles = {} if styles is None else styles
    rpr_key = None if rpr is None else etree.tostring(rpr)

    def new_run(color, highlight):
        element = OxmlElement('w:r')
        element.attrib.update(original.attrib)
        template = _styled_rpr(rpr, rpr_key, color, highlight, run._parent, styles)
        if template is not None:
            element.append(deepcopy(template))
        replacements.append(element)
        return element

    span_idx, offset = 0, 0
    current, current_style = None, None
    for child, text in children:
        if child.tag not in (qn('w:t'), qn('w:tab')):
            # Odwołania, rysunki i znaczniki pól zachowują oryginalne rPr,
            # aby kolor sąsiedniego słowa nie zmieniał np. numeru przypisu.
            isolated = new_run(None, None)
            isolated.append(deepcopy(child))
            offset += len(text)
            current, current_style = None, None
            continue
        if not text:
            if current is None:
                current = new_run(None, None)
                current_style = (None, None)
            current.append(deepcopy(child))
            continue
        consumed = 0
        while consumed < len(text):
            while offset >= spans[span_idx][0]:
                span_idx += 1
            style = spans[span_idx][1:]
            if current is None or current_style != style:
                current = new_run(*style)
                current_style = style
            take = min(len(text) - consumed, spans[span_idx][0] - offset)
            copied = deepcopy(child)
            if child.tag == qn('w:t'):
                copied.text = text[consumed:consumed + take]
                copied.set(qn('xml:space'), 'preserve')
            elif consumed or take != len(text):
                raise DocumentInputError('unsupported_run')
            current.append(copied)
            consumed += take
            offset += take

    for element in replacements:
        original.addprevious(element)
    original.getparent().remove(original)


def _positive_integer(value, label):
    if isinstance(value, bool):
        raise ValueError(f'{label}: wpisz dodatnią liczbę całkowitą.')
    text = str(value).strip()
    if not re.fullmatch(r'[0-9]+', text) or int(text) < 1:
        raise ValueError(f'{label}: wpisz dodatnią liczbę całkowitą.')
    return int(text)


# Znaki łączące (np. ogonek U+0328) należą do słowa, także w tekście NFD.
_COMBINING = '\u0300-\u036f'
WORD_RE = re.compile(rf'\w[\w{_COMBINING}]*')
_LETTER = rf'(?:[^\W\d_]|[{_COMBINING}])'
LEXICAL_RE = re.compile(rf"[^\W\d_]{_LETTER}*(?:[-’'][^\W\d_]{_LETTER}*)*", re.UNICODE)
EMPTY_PAIRS_RE = re.compile(r'\([ \t\u00a0]*\)|\[[ \t\u00a0]*\]|\{[ \t\u00a0]*\}|„[ \t\u00a0]*”|“[ \t\u00a0]*”|"[ \t\u00a0]*"')
CHECK_DEFAULTS = {
    'duplicates': True, 'long_sentences': True, 'long_paragraphs': True,
    'empty_pairs': True, 'sentence_limit': 35, 'paragraph_limit': 150,
}
MARK_STYLES = {
    'long_paragraphs': (1, WD_COLOR_INDEX.GRAY_25, 'Długie akapity'),
    'long_sentences': (2, WD_COLOR_INDEX.TURQUOISE, 'Długie zdania'),
    'tracked': (3, WD_COLOR_INDEX.YELLOW, 'Własne słowa'),
    'duplicates': (4, WD_COLOR_INDEX.BRIGHT_GREEN, 'Sąsiednie powtórzenia'),
    'empty_pairs': (5, WD_COLOR_INDEX.PINK, 'Puste nawiasy / cudzysłowy'),
}


def parse_word_list(value):
    """Jedno słowo na wiersz lub słowa rozdzielone spacjami, przecinkami, średnikami."""
    text = value if isinstance(value, str) else ' '.join(value or ())
    return tuple(dict.fromkeys(_form(match[0]) for match in LEXICAL_RE.finditer(text)))


_LEMMA_CACHE_LIMIT = 50000
_LEMMA_CACHE = OrderedDict()
_LEMMA_LOCK = RLock()


def _lemma_map(forms):
    unique = dict.fromkeys(_form(form) for form in forms)
    if not unique:
        return {}
    # Klucz zawiera nazwę modelu.
    with _LEMMA_LOCK:
        result, missing = {}, []
        for word in unique:
            key = (MODEL_NAME, word)
            if key in _LEMMA_CACHE:
                result[word] = _LEMMA_CACHE[key]
                _LEMMA_CACHE.move_to_end(key)
            else:
                missing.append(word)
        if missing:
            from spacy.tokens import Doc
            nlp = _get_nlp()
            disabled = _unused_pipes(nlp, 'lemmas')
            # Słowo to już jeden token: pomijamy tokenizer (ok. 1/3 czasu tego kroku).
            documents = (Doc(nlp.vocab, words=[word]) for word in missing)
            for word, parsed in zip(missing, nlp.pipe(documents, batch_size=BATCH_SIZE,
                                                    disable=disabled)):
                lemma = _lemma_from_doc(parsed, word)
                known = _dictionary_lemmas(word)
                if known and lemma not in known:
                    lemma = min(known)  # model się pomylił; stały wybór łączy powtórzenia tej samej formy
                result[word] = lemma
                _LEMMA_CACHE[(MODEL_NAME, word)] = lemma
                while len(_LEMMA_CACHE) > _LEMMA_CACHE_LIMIT:
                    _LEMMA_CACHE.popitem(last=False)
        return result


def _possible_lemma(token):
    """Hasło z modelu jest zgodne ze słownikiem albo słownik nie zna słowa (nazwy wymyślone)."""
    known = _dictionary_lemmas(_form(token.text))
    return not known or _form(token.lemma_) in known


def _context_analysis(texts, *, sentences):
    """Jeden przebieg modelu po akapitach: lematy słów w kontekście i (opcjonalnie) granice zdań.

    Model był uczony na zdaniach, więc lemat słowa w kontekście bywa inny (zwykle lepszy)
    niż lemat słowa podanego osobno; grupowanie powtórzeń korzysta z obu.
    Zwraca listę par: ({początek słowa: lemat}, [(początek zdania, koniec zdania)]).
    """
    nlp = _get_nlp()
    disabled = _unused_pipes(nlp, 'context' if sentences else 'lemmas')
    result = []
    for parsed in nlp.pipe(texts, batch_size=BATCH_SIZE, disable=disabled):
        lemmas = {token.idx: _form(token.lemma_) for token in parsed
                  if token.lemma_ and not token.is_space and _possible_lemma(token)}
        spans = [(sentence.start_char, sentence.end_char) for sentence in parsed.sents] if sentences else []
        result.append((lemmas, spans))
    return result


# Niewidoczne znaczniki Worda: nie są tekstem ani przerwą między słowami.
# Word otacza nimi m.in. powtórzone słowa (proofErr), a zakładka _GoBack
# lub łącznik miękki trafiają w środek słowa.
_INVISIBLE_MARKERS = frozenset(qn(tag) for tag in (
    'w:proofErr', 'w:bookmarkStart', 'w:bookmarkEnd', 'w:commentRangeStart', 'w:commentRangeEnd',
    'w:permStart', 'w:permEnd',
))
_INVISIBLE_RUN_CONTENT = frozenset(qn(tag) for tag in (
    'w:lastRenderedPageBreak', 'w:commentReference', 'w:softHyphen',
))
# Miękki enter i podział strony w akapicie rozdzielają słowa jak biały znak.
_BREAKS = frozenset((qn('w:br'), qn('w:cr')))
# Opakowania zwykłego tekstu: cudze wstawki (śledzone zmiany), kontrolki treści i znaczniki Worda. Tekst usunięty
# nie jest analizowany ani nie przerywa zdania; hiperłącza są pomijane (decyzja właściciela).
_TEXT_WRAPPERS = frozenset(qn(tag) for tag in (
    'w:ins', 'w:moveTo', 'w:sdt', 'w:sdtContent', 'w:smartTag', 'w:customXml', 'w:dir', 'w:bdo'))
_SKIPPED_CONTENT = _INVISIBLE_MARKERS | frozenset(qn(tag) for tag in (
    'w:pPr', 'w:del', 'w:moveFrom', 'w:sdtPr', 'w:sdtEndPr', 'w:smartTagPr', 'w:customXmlPr',
    'w:moveFromRangeStart', 'w:moveFromRangeEnd', 'w:moveToRangeStart', 'w:moveToRangeEnd'))
BARRIER = '\ufffc'  # obiekt w tekście (pole, rysunek, przypis): przerywa słowo i sąsiedztwo


def _text_children(element):
    """Dzieci akapitu w kolejności tekstu, także z wnętrza opakowań tekstu (_TEXT_WRAPPERS)."""
    for child in element:
        if child.tag in _TEXT_WRAPPERS:
            yield from _text_children(child)
        elif child.tag not in _SKIPPED_CONTENT:
            yield child


def _paragraph_layout(para, field_state=None):
    """Tekst analizy oraz mapowanie (run, start, end, run_start, run_end).

    Znaki barier nie należą do tekstu Worda. Pozycje runów odwołują się
    do oryginalnego run.text, więc oznaczenia nie zmieniają zawartości XML.
    field_state pozwala chronić pola przechodzące przez granicę akapitu.
    """
    state = field_state if field_state is not None else [0]
    text, pieces, offset = [], [], 0

    def barrier(char=BARRIER):
        nonlocal offset
        text.append(char)
        offset += len(char)

    for child in _text_children(para._p):
        if child.tag != qn('w:r'):
            barrier()
            continue
        run, run_offset = Run(child, para), 0
        for node in child:
            if node.tag == qn('w:rPr'):
                continue
            value = _child_text(node)
            if node.tag == qn('w:fldChar'):
                kind = node.get(qn('w:fldCharType'))
                if kind == 'begin':
                    state[0] += 1
                elif kind == 'end':
                    state[0] = max(0, state[0] - 1)
                barrier()
            elif not state[0] and node.tag in _INVISIBLE_RUN_CONTENT:
                pass
            elif not state[0] and node.tag in _BREAKS:
                barrier('\n')
            elif state[0] or node.tag not in (qn('w:t'), qn('w:tab')):
                barrier()
            elif value:
                pieces.append((run, offset, offset + len(value),
                               run_offset, run_offset + len(value)))
                text.append(value)
                offset += len(value)
            run_offset += len(value)
        if run_offset != len(run.text or ''):
            raise DocumentInputError('unsupported_run')
    return ''.join(text), pieces


def _document_layout(paragraphs):
    state = [0]
    return [_paragraph_layout(para, state) for para in paragraphs]


def _resolved_spans(text, marks):
    """Rozstrzygnij kolor liter i priorytet tła jednym przebiegiem."""
    import heapq
    events = {}
    for ident, (start, end, color, highlight, priority) in enumerate(marks):
        if not 0 <= start < end <= len(text):
            continue
        events.setdefault(start, []).append((True, ident, color, highlight, priority))
        events.setdefault(end, []).append((False, ident, color, highlight, priority))
    if not events:
        return []
    active, colors, backgrounds, spans = set(), [], [], []
    boundaries = sorted({0, len(text), *events})
    for start, end in zip(boundaries, boundaries[1:]):
        for adding, ident, color, highlight, priority in events.get(start, ()):
            if adding:
                active.add(ident)
                if color is not None:
                    heapq.heappush(colors, (ident, color))
                if highlight is not None:
                    heapq.heappush(backgrounds, (-priority, ident, highlight))
            else:
                active.discard(ident)
        while colors and colors[0][0] not in active:
            heapq.heappop(colors)
        while backgrounds and backgrounds[0][1] not in active:
            heapq.heappop(backgrounds)
        spans.append((start, end, colors[0][1] if colors else None,
                      backgrounds[0][2] if backgrounds else None))
    return spans


def _apply_layout_marks(layout, marks, styles=None):
    """Przenieś oznaczenia na istniejące runy; podziel każdy najwyżej raz."""
    from bisect import bisect_right
    text, pieces = layout
    spans = _resolved_spans(text, marks)
    if not spans:
        return
    ends = [end for _, end, _, _ in spans]
    run_marks = {}
    for run, start, end, run_start, _ in pieces:
        index = bisect_right(ends, start)
        while index < len(spans) and spans[index][0] < end:
            a, b, color, highlight = spans[index]
            if color is not None or highlight is not None:
                entry = run_marks.setdefault(id(run._r), (run, []))
                entry[1].append((run_start + max(start, a) - start,
                                 run_start + min(end, b) - start, color, highlight))
            index += 1
    for run, ranges in run_marks.values():
        value, tokens, position = run.text or '', [], 0
        for start, end, color, highlight in ranges:
            if position < start:
                tokens.append(Token(value[position:start]))
            tokens.append(Token(value[start:end], color=color, highlight=highlight))
            position = end
        if position < len(value):
            tokens.append(Token(value[position:]))
        _apply_run_colors(run, tokens, styles)


def _extra_checks(paragraphs, lemmas, ignored, tracked, options, layouts, sentence_spans):
    """Zakresy dodatkowych oznaczeń każdego akapitu: [(początek, koniec, rodzaj z MARK_STYLES)].

    layouts – układ akapitów (_document_layout), sentence_spans – granice zdań z analizy kontekstu.
    """
    checks = {**CHECK_DEFAULTS, **options}
    texts = [layout[0] for layout in layouts]
    marks = [[] for _ in paragraphs]
    previous = None
    for p_index, text in enumerate(texts):
        lexemes = list(LEXICAL_RE.finditer(text))
        if checks['long_paragraphs'] and len(lexemes) > checks['paragraph_limit']:
            marks[p_index].append((0, len(text), 'long_paragraphs'))
        for word in lexemes:
            form = _form(word[0])
            lemma = lemmas.get(form, form)
            if lemma in tracked and lemma not in ignored:
                marks[p_index].append((word.start(), word.end(), 'tracked'))
            if checks['duplicates'] and previous is not None:
                old_p, old_word, old_lemma = previous
                # Sąsiedztwo przez białe znaki, również przez granicę akapitu.
                if old_p == p_index:
                    separator = text[old_word.end():word.start()]
                else:
                    separator = texts[old_p][old_word.end():] + '\n' + text[:word.start()]
                    if paragraphs[old_p]._p.getnext() is not paragraphs[p_index]._p:
                        separator += '\ufffc'  # np. tabela pomiędzy akapitami
                if separator and separator.isspace() and lemma == old_lemma and lemma not in ignored:
                    marks[old_p].append((old_word.start(), old_word.end(), 'duplicates'))
                    marks[p_index].append((word.start(), word.end(), 'duplicates'))
            previous = (p_index, word, lemma)
        # Pusty akapit lub nietekstowy blok przerywa kontrolę sąsiedztwa.
        if not lexemes:
            previous = None
        if checks['empty_pairs']:
            for match in EMPTY_PAIRS_RE.finditer(text):
                marks[p_index].append((match.start(), match.end(), 'empty_pairs'))
    if checks['long_sentences']:
        for index, (text, spans) in enumerate(zip(texts, sentence_spans)):
            for start, end in spans:
                if len(LEXICAL_RE.findall(text[start:end])) > checks['sentence_limit']:
                    marks[index].append((start, end, 'long_sentences'))
    return marks


# Krótkie formy słów pomocniczych nie są powtórzeniami, choć mają dłuższą odmianę (go – jego, był – jestem, ma – miał).
FUNCTION_WORDS = frozenset('''
a aby ach ale ani aż bo by bym być był byś ci cię co coś czego czy czym cóż da daj dla do dwa dwie dwu eh ej ez gdy
go ha hm i ich ile im iż ja jak jam je jej już ją kim kto ktoś ku lecz li ma mam me mi miał mieć mną moi moja moje
moją mu my mych mym mój mą na nad nam nas nasz ni nic nich nie niej nim nią niż no o oba obie obu od ok on ona one
oni ono oto owa owe pięć po pod poza przy pół sam się sto swe swój swą sześć są ta tak tam te tej ten też
to trzej trzy tu tuż twe twój twą ty tych tym tyś tą tę u w wam was wasz we wy z za zaś ze ów że żeś
'''.split())


def _content_word(word):
    """Krótkie słowo, którego odmiana może być dłuższa: rąk – ręce, psa – pies, dom – domu."""
    return len(word) > 1 and word.isalpha() and not word.isupper() and _form(word) not in FUNCTION_WORDS


def _skip_short_words(words, min_word_length):
    """Krótka forma liczy się tylko wtedy, gdy hasło słownikowe albo inna jego forma w tekście ma wymaganą długość."""
    longest = {}
    for token in words:
        for lemma in {token.lemma, token.context_lemma} - {None}:
            longest[lemma] = max(longest.get(lemma, len(lemma)), token.word_len)
    for token in words:
        if token.word_len < min_word_length and max(
                longest.get(lemma, 0) for lemma in (token.lemma, token.context_lemma)) < min_word_length:
            token.ignored = True


def color_document(source, *, window_size=35, min_word_length=4,
                   ignored_words='', tracked_words='', analysis_options=None,
                   include_prefix_matches=False, color_palette='dark', analysis_unlimited=False):
    """Return a marked DOCX; never change its words or editorial formatting."""
    if color_palette not in ('dark', 'light'):
        raise DocumentInputError('analysis_options')
    window_size = _positive_integer(window_size, 'Zakres wyszukiwania')
    min_word_length = _positive_integer(min_word_length, 'Minimalna długość słowa')
    if window_size > 500 or min_word_length > 100:
        raise DocumentInputError('analysis_options')
    options = {**CHECK_DEFAULTS, **(analysis_options or {})}
    if set(options) - set(CHECK_DEFAULTS):
        raise DocumentInputError('analysis_options')
    for key in ('sentence_limit', 'paragraph_limit'):
        options[key] = _positive_integer(options[key], key)
        if options[key] > 10000:
            raise DocumentInputError('analysis_options')
    source.seek(0)
    doc = Document(source)
    # Treść główna z tabelami i polami tekstowymi, nagłówki, stopki i przypisy.
    # Każda część jest analizowana osobno: odległość między słowami liczy się
    # tylko w obrębie tej samej części.
    stories, commit = document_stories(doc, include_fallback=False)
    stories = [story for story in stories if story.paragraphs]
    layouts = [_document_layout(story.paragraphs) for story in stories]
    lengths = [len(text) for story_layouts in layouts for text, _ in story_layouts]
    # analysis_unlimited: tylko zadania superusera (ustawiane przez serwer, nie z formularza).
    if not analysis_unlimited and (sum(lengths) > 500000 or any(n > 20000 for n in lengths)):
        raise DocumentInputError('analysis_limit')
    story_words = []
    for story_layouts in layouts:
        words, locations, counted = [], [], 0
        for p_index, (text, _) in enumerate(story_layouts):
            for match in WORD_RE.finditer(text):
                value = unicodedata.normalize('NFC', match[0])
                long_enough = len(value) >= min_word_length
                if long_enough or _content_word(value):
                    words.append(Token(value, word_len=len(value), position=counted,
                                       stem5=first5(value) if len(value) >= 5 else None))
                    locations.append((p_index, match.start(), match.end()))
                # Zakres liczy tylko słowa o wymaganej długości – krótkie formy go nie skracają.
                counted += long_enough
        story_words.append((words, locations))
    ignored_forms, tracked_forms = parse_word_list(ignored_words), parse_word_list(tracked_words)
    forms = [_form(w.text) for words, _ in story_words for w in words]
    if tracked_forms or options['duplicates']:
        forms.extend(_form(m[0]) for story_layouts in layouts for text, _ in story_layouts
                     for m in LEXICAL_RE.finditer(text))
    forms.extend(ignored_forms)
    forms.extend(tracked_forms)
    report_progress("Analiza językowa – rozpoznawanie odmian słów")
    lemmas = _lemma_map(forms)
    ignored = {lemmas.get(w, w) for w in ignored_forms}
    tracked = {lemmas.get(w, w) for w in tracked_forms}
    report_progress("Wyszukiwanie powtórzeń")
    total = sum(len(story.paragraphs) for story in stories)
    styles = {}  # wspólne wzory rPr dla wszystkich części dokumentu
    done = 0
    for story, story_layouts, (words, locations) in zip(stories, layouts, story_words):
        report_progress("Analiza językowa – lematy w kontekście")
        context = _context_analysis([text for text, _ in story_layouts], sentences=bool(options['long_sentences']))
        for token, (index, start, _) in zip(words, locations):
            token.lemma = lemmas.get(_form(token.text), _form(token.text))
            token.context_lemma = context[index][0].get(start)
            token.ignored = token.lemma in ignored or token.context_lemma in ignored
        _skip_short_words(words, min_word_length)
        groups = _find_repeat_groups(
            words, window_size=window_size, include_prefix_matches=include_prefix_matches
        )
        _assign_colors(words, groups, color_palette)
        marks = [[] for _ in story.paragraphs]
        for token, (index, start, end) in zip(words, locations):
            if token.color is not None:
                marks[index].append((start, end, token.color, None, 0))
        # Granice zdań z tej samej analizy kontekstu: model rozpoznaje zdania, zamiast dzielić przy każdej kropce.
        extra_marks = _extra_checks(story.paragraphs, lemmas, ignored, tracked, options, story_layouts,
                                    [spans for _, spans in context])
        for target, ranges in zip(marks, extra_marks):
            target.extend((a, b, None, MARK_STYLES[k][1], MARK_STYLES[k][0]) for a, b, k in ranges)
        # Od końca: akapit pola tekstowego leży wewnątrz runu akapitu, który
        # pojawia się wcześniej. Podział tego runu kopiuje pole tekstowe, więc
        # jego treść musi być oznaczona przed podziałem.
        for layout, ranges in reversed(list(zip(story_layouts, marks))):
            if done % 10 == 0:
                report_progress("Kolorowanie – akapity", done, total)
            done += 1
            _apply_layout_marks(layout, ranges, styles)
    commit()
    report_progress("Zapis oznaczonego DOCX")
    output = BytesIO()
    doc.save(output)
    output.seek(0)
    return output
