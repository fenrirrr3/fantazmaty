"""Motywy sezonowe: przyciski w stopce CMS-u i w nagłówku panelu admina.

Kolory każdego motywu są w themes.css (strony CMS) i admin.css (panel) pod ``data-theme="<slug>"``.
Widoczność przycisków ustawia superuser w panelu (Ustawienia → Motywy kolorystyczne, model ThemeSettings);
motyw ciemny jest zawsze dostępny. Nowy motyw: pole w ThemeSettings (z migracją), wpis tutaj i kolory w CSS.
"""
from dataclasses import dataclass

from django.utils.functional import SimpleLazyObject


@dataclass(frozen=True)
class SeasonalTheme:
    slug: str          # wartość data-theme i nazwa pola w ThemeSettings
    label: str         # napis na przycisku
    header_color: str  # <meta name="theme-color"> (pasek przeglądarki na telefonie)


SEASONAL_THEMES = (
    SeasonalTheme('autumn', 'Motyw Jesieniara', '#503322'),
    SeasonalTheme('christmas', 'Motyw Choinka', '#0f3d26'),
    SeasonalTheme('frost', 'Motyw Szron', '#2f5f86'),
)


def enabled_seasonal_themes():
    """Motywy sezonowe z widocznym przyciskiem; bez zapisanego rekordu obowiązują wartości domyślne pól."""
    from core.models import ThemeSettings
    settings = ThemeSettings.objects.filter(pk=1).first() or ThemeSettings()
    return [theme for theme in SEASONAL_THEMES if getattr(settings, theme.slug)]


def context(request):
    """Procesor kontekstu: lista pobierana z bazy dopiero przy pierwszym użyciu w szablonie."""
    return {'seasonal_themes': SimpleLazyObject(enabled_seasonal_themes)}
