"""„Ukryj na stronie »Ekipa«” (Person.hidden_on_site): domyślnie wyłączone dla wszystkich osób; włączone usuwa osobę
z listy członków ekipy pobieranej przez fantazmaty.pl (działy z ról i koordynacja), z ostrzeżeń podglądu, a podgląd
w zakładce „Ekipa WWW” wymienia ukryte osoby. Ustawienie jest na ekranie osoby w panelu admina."""
from django.test import TestCase, override_settings, tag
from django.urls import reverse
from lxml import html

from core.site_models import SiteTeamSection
from core.site_team import hidden_people, people_by_role, team_sections, team_warnings
from core.tests.people.support import admin_form_data
from fantazmaty.testing import create_superuser
from people import roles
from people.models import Person

from .test_site_team_api import person, role, roles_group, section

API = reverse('core:site_team_api')


@tag('external')
@override_settings(SITE_API_KEY='tajny-klucz')
class HiddenOnSiteTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = create_superuser('hidden-admin')
        SiteTeamSection.objects.all().delete()
        cls.editors = section('redakcja', 1, title='Redakcja')
        cls.editors.coordinator_roles.add(role(roles.EDITING_COORDINATOR))
        roles_group(cls.editors, roles.EDITOR)
        cls.visible = person('Anna', 'Widoczna', roles.EDITOR)
        cls.hidden = person('Ukryta', 'Koordynatorka', roles.EDITOR, roles.EDITING_COORDINATOR, hidden_on_site=True)
        cls.orphan = person('Bez', 'Działu', roles.VERIFIER, hidden_on_site=True)

    def payload(self):
        return self.client.get(API, HTTP_X_SITE_KEY='tajny-klucz').json()['dzialy'][0]

    def test_option_is_off_by_default(self):
        """Nowa osoba (i każda istniejąca po migracji) jest na stronie, dopóki ktoś nie zaznaczy opcji."""
        self.assertFalse(Person.objects.create(first_name='Nowa', last_name='Osoba').hidden_on_site)
        self.assertFalse(Person._meta.get_field('hidden_on_site').default)

    def test_hidden_person_leaves_groups_coordination_and_warnings(self):
        """Ukryta osoba znika z grup i koordynacji w JSON-ie oraz z ostrzeżenia „poza działami”; po odznaczeniu wraca."""
        section_data = self.payload()
        self.assertEqual(section_data['grupy'][0]['osoby'], ['Anna Widoczna'])
        self.assertEqual((section_data['koordynacja'], section_data['liczba']), ([], 1))
        by_role = people_by_role()
        self.assertEqual(team_warnings(team_sections(by_role=by_role), by_role)['missing_people'], [])
        self.assertEqual(hidden_people(), ['Bez Działu', 'Ukryta Koordynatorka'])  # według nazwiska
        Person.objects.filter(pk=self.hidden.pk).update(hidden_on_site=False)
        section_data = self.payload()
        self.assertEqual(section_data['grupy'][0]['osoby'], ['Ukryta Koordynatorka', 'Anna Widoczna'])
        self.assertEqual(section_data['koordynacja'], ['Ukryta Koordynatorka'])

    def test_preview_lists_hidden_people_and_skips_inactive(self):
        """Zakładka „Ekipa WWW” wymienia ukryte osoby z ekipy (bez nieaktywnych i zewnętrznych); bez ukrytych – brak notki."""
        person('Dawna', 'Ukryta', roles.EDITOR, is_active=False, hidden_on_site=True)
        person('Zewnętrzna', 'Ukryta', roles.EDITOR, is_external=True, hidden_on_site=True)
        self.client.force_login(self.admin)
        doc = html.fromstring(self.client.get(reverse('core:site_www')).content.decode())
        note = doc.xpath('string(//p[@data-hidden-people])')
        self.assertIn('Bez Działu, Ukryta Koordynatorka.', note)
        self.assertNotIn('Dawna', note)
        self.assertNotIn('Zewnętrzna', note)
        Person.objects.update(hidden_on_site=False)
        doc = html.fromstring(self.client.get(reverse('core:site_www')).content.decode())
        self.assertEqual(doc.xpath('//p[@data-hidden-people]'), [])

    def test_admin_person_screen_switches_option(self):
        """Pole na ekranie osoby w panelu (sekcja „Role i aktywność”): zaznaczenie ukrywa, odznaczenie przywraca;
        filtr listy osób pozwala znaleźć ukryte."""
        self.client.force_login(self.admin)
        url = reverse('admin:people_person_change', args=[self.visible.pk])
        page = self.client.get(url).content.decode()
        self.assertIn('Ukryj na stronie „Ekipa”', page)
        self.assertEqual(self.client.post(url, admin_form_data(self.client, url, 'person_form', hidden_on_site='on')).status_code, 302)
        self.visible.refresh_from_db()
        self.assertTrue(self.visible.hidden_on_site)
        self.assertNotIn('Anna Widoczna', str(self.payload()))
        data = admin_form_data(self.client, url, 'person_form')
        data.pop('hidden_on_site', None)
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.visible.refresh_from_db()
        self.assertFalse(self.visible.hidden_on_site)
        listing = self.client.get(reverse('admin:people_person_changelist'), {'hidden_on_site__exact': '1'})
        self.assertEqual({row.pk for row in listing.context['cl'].result_list}, {self.hidden.pk, self.orphan.pk})
