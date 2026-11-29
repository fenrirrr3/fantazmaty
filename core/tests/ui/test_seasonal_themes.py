"""Motywy sezonowe (jesienny i świąteczne): przyciski w stopce CMS-u i nagłówku panelu, ich widoczność ustawiana
w panelu (Ustawienia → Motywy kolorystyczne) oraz kompletne i czytelne kolory w CSS także dla wyłączonych motywów.
Zachowanie przycisków w przeglądarce sprawdza core/js_tests/email_theme.cjs."""
import re
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from lxml import html

from core.models import OptionalModules, ThemeSettings
from core.themes import SEASONAL_THEMES, enabled_seasonal_themes
from fantazmaty.testing import create_member, create_superuser, edit_token

STATIC = Path(settings.BASE_DIR) / 'core' / 'static' / 'core'
SLUGS = [theme.slug for theme in SEASONAL_THEMES]


def css_block(css, selector):
    """Zmienne z bloku `selector { ... }` jako słownik nazwa → wartość."""
    body = css.split(selector + ' {', 1)[1].split('}', 1)[0]
    return dict(re.findall(r'(--[\w-]+):\s*([^;]+);', body))


def contrast(first, second):
    def luminance(color):
        channels = [int(color.lstrip('#')[i:i + 2], 16) / 255 for i in (0, 2, 4)]
        channels = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
        return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]
    light, dark = sorted((luminance(first), luminance(second)), reverse=True)
    return (light + 0.05) / (dark + 0.05)


class SeasonalThemeCssTests(SimpleTestCase):
    """Kolory zostają w CSS niezależnie od przełącznika w panelu – motyw da się włączyć za rok bez zmian w kodzie."""

    def test_every_theme_has_a_switch_and_complete_colours(self):
        """Każdy motyw sezonowy ma pole w ThemeSettings i bloki w themes.css oraz admin.css z tym samym zestawem
        zmiennych co motyw jesienny (wzorzec); kolor paska przeglądarki to kolor nagłówka motywu."""
        themes, admin = (STATIC / 'themes.css').read_text(encoding='utf-8'), (STATIC / 'admin.css').read_text(encoding='utf-8')
        model_fields = {field.name for field in ThemeSettings._meta.get_fields()}
        reference = {name: set(css_block(source, selector)) for name, source, selector in (
            ('themes.css', themes, ':root[data-theme="autumn"]'), ('admin.css', admin, 'html[data-theme="autumn"]'))}
        for theme in SEASONAL_THEMES:
            with self.subTest(theme.slug):
                self.assertIn(theme.slug, model_fields)
                site = css_block(themes, f':root[data-theme="{theme.slug}"]')
                # Ponad wzorzec wolno dodać tylko kolory ozdób (--ornament-*).
                self.assertEqual({name for name in set(site) ^ reference['themes.css'] if not name.startswith('--ornament-')}, set())
                self.assertEqual(set(css_block(admin, f'html[data-theme="{theme.slug}"]')), reference['admin.css'])
                self.assertEqual(site['--header'], theme.header_color)
        self.assertEqual(len(set(SLUGS)), len(SLUGS))
        self.assertNotIn('dark', SLUGS)

    def test_christmas_colours_are_readable(self):
        """Pary tekst/tło motywów świątecznych spełniają WCAG AA (≥ 4,5:1), tak jak w motywie jasnym."""
        themes = (STATIC / 'themes.css').read_text(encoding='utf-8')
        pairs = (('--text', '--surface'), ('--text', '--background'), ('--muted', '--surface'), ('--muted', '--background'),
                 ('--primary', '--surface'), ('--on-primary', '--primary'), ('--primary-dark', '--primary-light'),
                 ('--header-muted', '--header'), ('--header-accent', '--header'), ('--danger', '--surface'),
                 ('--danger-dark', '--danger-light'), ('--success', '--success-light'), ('--warning', '--warning-light'),
                 ('--on-accent', '--accent'), ('--table-header-fg', '--table-header'), ('--badge-neutral-fg', '--badge-neutral-bg'))
        for slug in ('christmas', 'frost'):
            colours = css_block(themes, f':root[data-theme="{slug}"]')
            colours.setdefault('--header-fg', '#ffffff')
            for text, background in pairs:
                with self.subTest(theme=slug, text=text, background=background):
                    self.assertGreaterEqual(contrast(colours[text], colours[background]), 4.5)

    def test_christmas_themes_keep_their_character(self):
        """Choinka jest zielona (pasek, przyciski i tło), a Szron niebieski – żaden nie przypomina ciepłej Jesieniary
        (brązowy pasek, kremowe tło)."""
        themes = (STATIC / 'themes.css').read_text(encoding='utf-8')

        def rgb(colour):
            return [int(colour.lstrip('#')[i:i + 2], 16) for i in (0, 2, 4)]
        dominant = {'christmas': 1, 'frost': 2}  # indeks kanału: zielony / niebieski
        for slug, channel in dominant.items():
            colours = css_block(themes, f':root[data-theme="{slug}"]')
            for name in ('--header', '--primary', '--background', '--surface-alt'):
                with self.subTest(theme=slug, colour=name):
                    values = rgb(colours[name])
                    self.assertEqual(values.index(max(values)), channel)
                    self.assertGreater(values[channel], values[0])

    def test_christmas_tree_has_ornaments_only_in_its_theme(self):
        """Choinka ma pięć różnych kolorów bombek (czerwony, złoty, niebieski, srebrny, fioletowy) w girlandzie pod
        paskiem CMS-u i panelu, w znaku „F” i nagłówkach menu; ozdoby działają tylko w tym motywie i nie drukują się."""
        themes, admin = (STATIC / 'themes.css').read_text(encoding='utf-8'), (STATIC / 'admin.css').read_text(encoding='utf-8')
        ornaments = {name: value for name, value in css_block(themes, ':root[data-theme="christmas"]').items()
                     if name.startswith('--ornament-')}
        self.assertEqual(sorted(ornaments), ['--ornament-blue', '--ornament-gold', '--ornament-purple',
                                             '--ornament-red', '--ornament-silver'])
        self.assertEqual(len(set(ornaments.values())), 5)
        garland = themes.split(':root[data-theme="christmas"] .site-header::after {', 1)[1].split('}', 1)[0]
        for name in ornaments:
            with self.subTest(name):
                self.assertIn(f'var({name})', garland)
                # Panel nie ładuje themes.css – girlanda ma tam te same kolory wpisane wprost.
                self.assertIn(ornaments[name], admin.split('html[data-theme="christmas"] #header::after {', 1)[1].split('}', 1)[0])
        self.assertIn('pointer-events: none', garland)
        rules = [line for line in themes.splitlines() if 'var(--ornament-' in line or '.site-header::after' in line]
        self.assertTrue(rules)
        for line in rules:
            with self.subTest(line=line.strip()):
                self.assertTrue(line.startswith((':root[data-theme="christmas"]', '    ', '        ')))
        self.assertIn(':root[data-theme] .site-header::after { display: none; }', themes.split('@media print', 1)[1])

    def test_main_and_danger_buttons_differ_in_christmas_themes(self):
        """Przyciski główne nie mają koloru przycisków usuwania ani „sukcesu” (Choinka: zieleń igliwia vs oliwka)."""
        themes = (STATIC / 'themes.css').read_text(encoding='utf-8')
        for slug in ('christmas', 'frost'):
            colours = {**css_block(themes, ':root'), **css_block(themes, f':root[data-theme="{slug}"]')}
            with self.subTest(slug):
                self.assertNotEqual(colours['--primary'], colours['--danger'])
                self.assertNotEqual(colours['--primary'], colours['--success'])


class SeasonalThemeButtonTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = create_superuser()
        cls.member = create_member('themes-member', 'Recenzent')

    def buttons(self, url, user=None):
        """(motywy z przyciskiem, lista z metki fantazmaty-themes) na stronie `url`."""
        if user:
            self.client.force_login(user)
        doc = html.fromstring(self.client.get(url).content)
        return (doc.xpath('//button/@data-theme-option'),
                doc.xpath('string(//meta[@name="fantazmaty-themes"]/@content)').split())

    def test_defaults_without_saved_record_show_only_autumn(self):
        """Bez zapisanego rekordu (świeże wdrożenie) widać tylko Jesieniarę, jak przed zmianą; ciemny zawsze."""
        self.assertFalse(ThemeSettings.objects.exists())
        self.assertEqual([theme.slug for theme in enabled_seasonal_themes()], ['autumn'])
        self.client.force_login(self.member)
        response = self.client.get(reverse('core:home'))
        self.assertContains(response, 'data-theme-toggle>Ciemny motyw</button>', html=False)
        self.assertEqual(self.buttons(reverse('core:home')), (['autumn'], ['autumn']))

    def test_switches_decide_which_buttons_every_page_shows(self):
        """Przełączniki z panelu decydują o przyciskach (kolejność jak w core/themes.py) i metce dla theme.js
        na stronach CMS-u, logowania, w panelu admina i na stronie Mikołajek."""
        OptionalModules.objects.update_or_create(pk=1, defaults={'secret_santa': True})
        cases = {
            'wszystkie wyłączone': {},
            'tylko świąteczne': {'christmas': True, 'frost': True},
            'jeden świąteczny': {'frost': True},
            'wszystkie': {'autumn': True, 'christmas': True, 'frost': True},
        }
        for label, enabled in cases.items():
            ThemeSettings.objects.update_or_create(pk=1, defaults={slug: enabled.get(slug, False) for slug in SLUGS})
            expected = [slug for slug in SLUGS if enabled.get(slug)]
            pages = {'CMS': (reverse('core:home'), self.member), 'logowanie': (reverse('login'), None),
                     'panel admina': (reverse('admin:index'), self.admin)}
            for page, (url, user) in pages.items():
                self.client.logout()
                with self.subTest(label, page=page):
                    self.assertEqual(self.buttons(url, user), (expected, expected))
            with self.subTest(label, page='Mikołajki'):
                self.client.logout()
                self.assertEqual(self.buttons(reverse('mikolajki:secret_santa'))[1], expected)

    def test_buttons_carry_label_and_browser_bar_colour(self):
        """Przycisk w stopce: napis z core/themes.py, kolor paska przeglądarki i stan „niewciśnięty” do czasu JS."""
        ThemeSettings.objects.create(autumn=False, christmas=True, frost=True)
        self.client.force_login(self.member)
        doc = html.fromstring(self.client.get(reverse('core:home')).content)
        rows = [(button.text, button.get('data-theme-color'), button.get('aria-pressed'))
                for button in doc.xpath('//footer//button[@data-theme-option]')]
        self.assertEqual(rows, [('Motyw Choinka', '#0f3d26', 'false'), ('Motyw Szron', '#2f5f86', 'false')])

    def test_theme_list_is_read_once_per_page(self):
        """Lista motywów to jedno zapytanie na stronę, choć szablon używa jej w nagłówku i stopce."""
        self.client.force_login(self.member)
        url = reverse('core:home')
        self.client.get(url)
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        with CaptureQueriesContext(connection) as queries:
            self.client.get(url)
        self.assertEqual(sum('core_themesettings' in query['sql'] for query in queries.captured_queries), 1)

    def test_admin_tab_opens_the_single_record_for_superuser_only(self):
        """Zakładka Ustawienia → Motywy kolorystyczne: lista otwiera edycję jedynego rekordu (powstaje przy pierwszym
        wejściu), zapis ukrywa przyciski, a kolory wyłączonych motywów zostają w CSS; bez superusera – brak dostępu."""
        self.client.force_login(self.admin)
        changelist = reverse('admin:core_themesettings_changelist')
        self.assertEqual(changelist, '/panel/organizacja/motywy/')
        self.assertRedirects(self.client.get(changelist), reverse('admin:core_themesettings_change', args=[1]))
        record = ThemeSettings.objects.get()
        self.assertEqual((record.autumn, record.christmas, record.frost), (True, False, False))
        page = self.client.get(reverse('admin:core_themesettings_change', args=[1]))
        for label in ('Motyw Jesieniara', 'Motyw Choinka', 'Motyw Szron'):
            self.assertContains(page, label)
        self.assertNotContains(page, 'deletelink')
        response = self.client.post(reverse('admin:core_themesettings_change', args=[1]),
                                    {'christmas': 'on', '_edit_version': edit_token(self.admin, record)})
        self.assertEqual(response.status_code, 302)
        record.refresh_from_db()
        self.assertEqual((record.autumn, record.christmas, record.frost), (False, True, False))
        self.assertEqual(self.buttons(reverse('core:home'), self.member)[0], ['christmas'])
        self.assertIn(':root[data-theme="autumn"]', (STATIC / 'themes.css').read_text(encoding='utf-8'))
        self.client.force_login(self.member)
        self.assertNotEqual(self.client.get(changelist).status_code, 200)
