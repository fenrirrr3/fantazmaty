"""Tagi i gatunki opowiadań antologii „nanoFantazje 4.0” – jednorazowy zapis do bazy CMS-u.

Gatunki: z listy „Informacje o opowiadaniach” na końcu publikacji. Tagi: przygotowane na podstawie treści
opowiadań, a po nich content warningi z tej samej listy.

Uruchomienie na serwerze (z katalogu projektu, w środowisku fantazmaty-venv):
    python tools/dane/tagi_nanofantazje_4.py            – podgląd zmian, nic nie zapisuje
    python tools/dane/tagi_nanofantazje_4.py --zapisz   – zapis (cała antologia w jednej transakcji)

Zapis działa jak formularz tagów na karcie tekstu: hasła są ujednolicane ze słownikiem tagów i gatunków,
a nowe trafiają do słownika. Istniejące tagi i gatunek tekstu są zastępowane. Po użyciu plik można usunąć.
"""
import os
import sys
from pathlib import Path

ANTHOLOGY = 'nanoFantazje 4.0'

# tytuł: (gatunki, tagi)
STORIES = {
    'Chowaniec': (
        'fantasy, dramat',
        'wiedźmy, zielarstwo, smoki, wieś, samotność, uprzedzenia, inność, książki'),
    'Bajka dla Yuari': (
        'bajka, przypowieść fantasy',
        'ojciec i córka, poezja, wiedźmy, bogowie, wędrówka, odkupienie, moc opowieści, las'),
    'Danse macabre': (
        'czarna komedia, weird fiction, horror',
        'czarny humor, życie po śmierci, nieumarli, samotność, rodzina, pogrzeb, inspiracje literackie'),
    'Dzieci Jutra': (
        'science fiction, postapokalipsa, dystopia',
        'Święty Mikołaj, Boże Narodzenie, cyborgi, roboty, renifery, zima, dzieci, nadzieja'),
    'Symulacja wstępna': (
        'science fiction, cyberpunk',
        'androidy, sztuczna inteligencja, symulacja, tożsamość, ucieczka, łowcy androidów, Księżyc, '
        'nawiązania popkulturowe'),
    'Eyoale': (
        'dark fantasy, horror',
        'bogowie, wiara, pakt, zemsta, wampiryzm, poświęcenie, wolność, ciemność'),
    'Bajki przyszłości: Dzieci Smuna': (
        'science fiction',
        'roboty, górnictwo, przyjaźń, sens życia, daleka przyszłość, umierająca gwiazda, ewakuacja, '
        'podróże kosmiczne'),
    'Piąty jeździec': (
        'apokaliptyczna satyra, dark fantasy, komedia',
        'jeźdźcy Apokalipsy, personifikacje, koniec świata, media społecznościowe, smartfony, internet, '
        'konie, humor'),
    'I szli całą noc': (
        'postapokalipsa, dramat egzystencjalny, dystopia',
        'Boże Narodzenie, Wigilia, wędrówka, ucieczka, upał, susza, ciąża, wspomnienia, nawiązania literackie'),
    'Zawsze tak było i tak już pozostanie': (
        'urban fantasy, dramat obyczajowy',
        'fae, wróżki, niepewna rzeczywistość, przyjaźń, las, rośliny, miasto, strach przed zmianą'),
    'Miasto Ptaków': (
        'science fiction, cyberpunk, dramat',
        'wirtualna rzeczywistość, terapia, wspomnienia, modyfikacja pamięci, ojciec i syn, rodzina, ptaki, '
        'wyobraźnia'),
    'Same dobre rzeczy': (
        'postapokalipsa, dystopia, survival',
        'wieczna zima, wulkan, Yellowstone, Święty Mikołaj, książki, tradycja, wędrówka, nadzieja, dorastanie'),
    'Ludożerca': (
        'weird fiction, body horror',
        'zbiorowa świadomość, tożsamość, przemiana, potwory, pożądanie, ironia'),
    'Najsłodsza': (
        'urban fantasy, dark fantasy',
        'smoki, elfy, metro, magia, księżniczka, dziewice, przyjaźń, miasto'),
    'Strażnicy wybrzeża': (
        'science fiction, fantastyka katastroficzna',
        'tsunami, ocean, giganty, technologia, matka i córka, dzieciństwo, biblioteka, nadzieja'),
    'Better Life': (
        'science fiction, cyberpunk, melodramat',
        'androidy, symulacja, wirtualna rzeczywistość, miłość, małżeństwo, wspomnienia, ruiny, '
        'daleka przyszłość'),
    'Żabie udka': (
        'cyberpunk, body horror, thriller',
        'implanty, przyjaźń, gangi, hybrydy, regeneracja, megamiasto, zdrada, czarny humor'),
}

# Content warningi z końca publikacji – dopisywane na końcu tagów.
CONTENT_WARNINGS = {
    'Chowaniec': 'śmierć zwierzęcia, wykluczenie i ostracyzm społeczny, agresja tłumu, przemoc',
    'Bajka dla Yuari': 'śmierć dziecka, przemoc, ciężka choroba, porzucenie i zaniedbanie rodziny',
    'Danse macabre': 'morderstwo, rozkład zwłok, motywy funeralne, alkoholizm',
    'Dzieci Jutra': 'handel dziećmi, deformacje i mutacje genetyczne ciał, przymusowe eksperymenty, kanibalizm',
    'Symulacja wstępna': 'kryzys tożsamości, uwięzienie, przymusowa modyfikacja oprogramowania i umysłu',
    'Eyoale': 'drastyczna przemoc, brutalność, zdrada, opętanie, więzienie i tortury',
    'Bajki przyszłości: Dzieci Smuna': 'katastrofa, wypadki, lęk przed uwięzieniem',
    'Piąty jeździec': 'plagi i śmiertelne choroby, wojna, przemoc wobec zwierząt, zaburzenia odżywiania, samotność i obłęd społeczny w sieci',
    'I szli całą noc': 'katastrofa klimatyczna, śmierć dziecka i bliskich, samobójstwo',
    'Zawsze tak było i tak już pozostanie': 'choroba psychiczna, samotność, alienacja społeczna, przemoc',
    'Miasto Ptaków': 'samobójstwo, przemoc domowa, eutanazja, depresja i trauma, uzależnienie od alkoholu',
    'Same dobre rzeczy': 'skrajny głód, kanibalizm, śmierć bliskich, choroba',
    'Ludożerca': 'horror cielesny, morderstwo, prostytucja',
    'Najsłodsza': 'samobójstwo i samookaleczenie, przemoc i brutalna zemsta, kanibalizm, uwięzienie, gwałt',
    'Strażnicy wybrzeża': 'klęska żywiołowa, lęk i panika tłumu',
    'Better Life': 'przymusowe wymazanie pamięci, ucieczka od rzeczywistości, upadek cywilizacji',
    'Żabie udka': 'drastyczna przemoc i tortury, brutalne okaleczenie, porwanie i uwięzienie, morderstwo, narkomania i bezdomność',
}

QUOTES = str.maketrans({'’': "'", '‘': "'", '„': '"', '”': '"', '“': '"', '–': '-', '—': '-'})


def key(title):
    return ' '.join(title.translate(QUOTES).casefold().split())


def main(save):
    from django.db import transaction
    from texts.models import Anthology, Text
    from texts.vocabulary import canonicalize

    anthologies = list(Anthology.objects.filter(title__icontains=ANTHOLOGY))
    if len(anthologies) != 1:
        sys.exit(f'Szukano antologii „{ANTHOLOGY}”, znaleziono: {[a.title for a in anthologies] or "brak"}.')
    anthology = anthologies[0]
    with transaction.atomic():
        texts = {key(text.title): text for text in Text.objects.select_for_update().filter(anthology=anthology)}
        missing, changed = [], 0
        for title, (genre, tags) in STORIES.items():
            tags = f'{tags}, {CONTENT_WARNINGS[title]}'
            text = texts.pop(key(title), None)
            if text is None:
                missing.append(title)
                continue
            new_genre, new_tags = canonicalize(genre, 'genre', register=save), canonicalize(tags, 'tag', register=save)
            if (text.genre, text.tags) == (new_genre, new_tags):
                print(f'= {text.title} – bez zmian')
                continue
            changed += 1
            print(f'* {text.title} (#{text.pk})')
            print(f'    gatunki: {text.genre or "–"}  →  {new_genre}')
            print(f'    tagi:    {text.tags or "–"}  →  {new_tags}')
            if save:
                text.genre, text.tags = new_genre, new_tags
                text.save(update_fields=['genre', 'tags'])
        print(f'\nAntologia: {anthology.title} (#{anthology.pk}). Do zmiany: {changed} z {len(STORIES)}.')
        if missing:
            print('Nie znaleziono w CMS-ie: ' + '; '.join(missing))
        if texts:
            print('Teksty antologii bez wpisu w pliku: ' + '; '.join(text.title for text in texts.values()))
        print('ZAPISANO.' if save else 'Tylko podgląd – nic nie zapisano. Zapis: dopisz --zapisz.')


if __name__ == '__main__':
    root = Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(root))
    os.chdir(root)
    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'fantazmaty.settings')
    import django

    django.setup()
    main(save='--zapisz' in sys.argv[1:])
