from django.conf import settings
from django.db import models
from django.utils import timezone
from core.edit_versions import VersionedQuerySet
from core.audiobook_validators import validate_mega_url
from core.public_guidelines import guidelines_field
from core.audiobook_models import Audiobook as Audiobook
from core.audiobook_models import AudiobookStage as AudiobookStage
from core.audiobook_models import AudioContributor as AudioContributor
from core.post_layout_models import PostLayoutAssignment as PostLayoutAssignment
from core.social_models import SocialMediaEntry as SocialMediaEntry
from core.social_models import SocialMediaQuote as SocialMediaQuote
from core.social_models import TextSocialMedia as TextSocialMedia
from core.social_models import SocialCalendarEntry as SocialCalendarEntry
from core.cyclic_recruitment import CyclicRecruitment as CyclicRecruitment
from core.notification_models import DiscordRole as DiscordRole
from core.notification_models import NotificationRule as NotificationRule
from core.notification_models import NotificationTemplate as NotificationTemplate
from core.notification_models import DiscordNotification as DiscordNotification
from core.site_models import SiteTeamGroup as SiteTeamGroup
from core.site_models import SiteTeamSection as SiteTeamSection
from core.site_models import SiteTeamSettings as SiteTeamSettings


class PublicAudiobookSettings(models.Model):
    objects = VersionedQuerySet.as_manager()
    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    mega_url = models.URLField(
        'wspólny link MegaNZ', max_length=1000, default='https://mega.nz/',
        validators=[validate_mega_url],
        help_text='Publiczny link wspólny dla opowiadań na stronie zewnętrznej.',
    )
    guidelines = guidelines_field()

    class Meta:
        verbose_name = 'ustawienia zewnętrznych audiobooków'
        verbose_name_plural = 'Zewnętrzne audiobooki – ustawienia'
        constraints = [models.CheckConstraint(condition=models.Q(id=1), name='single_public_audiobook_settings')]

    def __str__(self):
        return 'Zewnętrzne audiobooki – MegaNZ i wytyczne'


class OptionalModules(models.Model):
    """Moduły opcjonalne (jeden rekord, pk=1): wyłączony moduł nie ma strony ani sekcji w panelu admina."""
    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    secret_santa = models.BooleanField(
        'Mikołajki', default=False,
        help_text='Strona zapisów /mikolajki i sekcja „Mikołajki” w panelu admina. Wyłączone – strona zwraca '
                  '404, a sekcja jest ukryta (zgłoszenia zostają w bazie).')

    class Meta:
        verbose_name = 'moduły opcjonalne'
        verbose_name_plural = 'Moduły opcjonalne'
        constraints = [models.CheckConstraint(condition=models.Q(id=1), name='single_optional_modules')]

    def __str__(self):
        return 'Moduły opcjonalne'

    @classmethod
    def enabled(cls, name):
        """Czy moduł `name` (nazwa pola) jest włączony."""
        return bool(cls.objects.filter(pk=1).values_list(name, flat=True).first())


class ThemeSettings(models.Model):
    """Przyciski motywów sezonowych w stopce (jeden rekord, pk=1); lista motywów: core/themes.py.

    Wyłączenie usuwa tylko przycisk – kolory motywu zostają w themes.css i admin.css na kolejny sezon,
    a kto miał wybrany wyłączony motyw, widzi motyw jasny (jego wybór wraca po ponownym włączeniu).
    """
    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    autumn = models.BooleanField('Motyw Jesieniara', default=True, help_text='Ciepły, jesienny motyw jasny.')
    christmas = models.BooleanField(
        'Motyw Choinka', default=False,
        help_text='Świąteczny: zielony jak choinka – pasek i przyciski, złote akcenty, czerwone przyciski zewnętrzne.')
    frost = models.BooleanField(
        'Motyw Szron', default=False,
        help_text='Świąteczny: lodowy błękit – jasnoniebieski pasek i przyciski, chłodne, oszronione tło.')

    class Meta:
        verbose_name = 'motywy kolorystyczne'
        verbose_name_plural = 'Motywy kolorystyczne'
        constraints = [models.CheckConstraint(condition=models.Q(id=1), name='single_theme_settings')]

    def __str__(self):
        return 'Motywy kolorystyczne'


class AnthologyCorrection(models.Model):
    objects = VersionedQuerySet.as_manager()
    class Status(models.TextChoices):
        NEW = "new", "Nowa"
        CHECKING = "checking", "W sprawdzaniu"
        ACCEPTED = "accepted", "Przyjęta"
        REJECTED = "rejected", "Odrzucona"
        APPLIED = "applied", "Wprowadzona"

    anthology = models.ForeignKey("texts.Anthology", on_delete=models.PROTECT, verbose_name="antologia", related_name="corrections")
    text = models.ForeignKey("texts.Text", on_delete=models.SET_NULL, null=True, blank=True, verbose_name="opowiadanie", related_name="anthology_corrections")
    story_title = models.CharField("tytuł opowiadania", max_length=255)
    # Formularz w CMS wymaga wszystkich trzech pól; import historycznych zgłoszeń może mieć luki.
    fragment = models.TextField("fragment", blank=True)
    problem = models.TextField("co jest źle", blank=True)
    suggestion = models.TextField("propozycja poprawki", blank=True)
    status = models.CharField("status zmiany", max_length=20, choices=Status.choices, default=Status.NEW)
    submitted_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, verbose_name="zgłaszający")
    created_at = models.DateTimeField("zgłoszono", auto_now_add=True)
    updated_at = models.DateTimeField("zmieniono", auto_now=True)
    submission_key = models.UUIDField(null=True, unique=True, editable=False)

    class Meta:
        ordering = ("-created_at", "-pk")
        verbose_name = "uwaga do antologii"
        verbose_name_plural = "uwagi do antologii"

    @property
    def is_resolved(self):
        return self.status in (self.Status.APPLIED, self.Status.REJECTED)

    def __str__(self):
        return f"{self.anthology} – {self.story_title}"


class Recruitment(models.Model):
    objects = VersionedQuerySet.as_manager()
    class Status(models.TextChoices):
        NEW = 'new', 'Czeka na ocenę'
        ACCEPTED = 'accepted', 'Przyjęte'
        REJECTED = 'rejected', 'Odrzucone'
        MIXED = 'mixed', 'Różne decyzje'

    applicant_name = models.CharField('imię i nazwisko z formularza', max_length=300, blank=True)
    decision_reason = models.TextField('uzasadnienie decyzji', blank=True)
    mail_subject = models.CharField('temat wiadomości', max_length=2000, blank=True)
    mail_sender = models.CharField('nadawca wiadomości', max_length=2000, blank=True)
    mail_body = models.TextField('treść wiadomości', blank=True)
    mail_received_at = models.DateTimeField('data wiadomości', null=True, blank=True)
    mail_roles = models.JSONField('wybrane role', default=list, blank=True)
    mail_fingerprint = models.CharField(max_length=64, null=True, blank=True, unique=True, editable=False)

    first_name = models.CharField('imię', max_length=150, default='')
    last_name = models.CharField('nazwisko', max_length=150, default='')
    submitted_at = models.DateField('data nadesłania', default=timezone.localdate)
    notified = models.BooleanField('czy powiadomiono', default=False)
    notified_at = models.DateTimeField('data powiadomienia', null=True, blank=True, editable=False)
    unofficial_notes = models.TextField('uwagi nieoficjalne', blank=True)
    email = models.EmailField('adres e-mail')
    status = models.CharField('status', max_length=20, choices=Status.choices, default=Status.NEW)
    notes = models.TextField('uwagi', blank=True)
    updated_at = models.DateTimeField(auto_now=True, verbose_name='ostatnia zmiana')

    class Meta:
        verbose_name = 'zgłoszenie rekrutacyjne'
        verbose_name_plural = 'rekrutacja'
        ordering = ('-submitted_at', '-pk')

    def clean(self):
        self.email = self.email.strip().lower()
        self.first_name = " ".join(self.first_name.split())
        self.last_name = " ".join(self.last_name.split())

    def save(self, *args, **kwargs):
        from django.db import router, transaction
        using = kwargs.get('using') or router.db_for_write(type(self), instance=self)
        with transaction.atomic(using=using):
            previous = type(self).objects.using(using).select_for_update().filter(pk=self.pk).first() if self.pk else None
            update_fields = kwargs.get('update_fields')
            if update_fields is not None:
                update_fields = set(update_fields)
                if not update_fields:
                    return
                if previous and 'notified' not in update_fields:
                    self.notified = previous.notified
            if self.notified:
                self.notified_at = previous.notified_at if previous and previous.notified else timezone.now()
            else:
                self.notified_at = None
            if update_fields is not None:
                update_fields.add('notified_at')
                kwargs['update_fields'] = update_fields
            result = super().save(*args, **kwargs)
            from core.services.recruitment_decisions import ensure_decisions, refresh_summary
            ensure_decisions(self, using=using)
            if previous:
                from core.selectors.recruitment import record_roles
                changed_roles = record_roles(previous.mail_roles) ^ record_roles(self.mail_roles)
                if changed_roles:
                    RecruitmentRoleDecision.objects.using(using).filter(recruitment_id=self.pk, role__in=changed_roles).update(updated_at=timezone.now())
            refresh_summary(self, using=using)
            return result

    @property
    def full_name(self):
        return f"{self.first_name} {self.last_name}".strip() or self.applicant_name

    @property
    def accepted(self):
        return {self.Status.ACCEPTED: True, self.Status.REJECTED: False}.get(self.status)

    @property
    def subject_name(self):
        from core.recruitment_message import name_in_subject, form_fields
        return name_in_subject(self.mail_subject) or self.full_name or form_fields(self.mail_body).get('name') or ''

    @property
    def decision_display(self):
        if self.status == self.Status.NEW:
            from core.selectors.recruitment import record_roles
            return 'nie wszystkie decyzje' if len(record_roles(self.mail_roles)) > 1 else 'Bez decyzji'
        return {self.Status.ACCEPTED: 'Przyjęty', self.Status.REJECTED: 'Odrzucony', self.Status.MIXED: 'Różne decyzje'}.get(self.status, 'Bez decyzji')

    @property
    def mail_roles_display(self):
        from core.selectors.recruitment import record_roles, role_choices
        roles = record_roles(self.mail_roles)
        return ', '.join(label for key, label in role_choices() if key in roles)

    def __str__(self):
        return self.full_name or self.mail_subject or self.mail_sender


class RecruitmentRoleDecision(models.Model):
    recruitment = models.ForeignKey(Recruitment, on_delete=models.CASCADE, related_name='role_decisions', verbose_name='zgłoszenie')
    role = models.CharField('rola', max_length=30)
    status = models.CharField('decyzja', max_length=20, default='new', choices=(('new', 'Bez decyzji'), ('accepted', 'Przyjęty'), ('rejected', 'Odrzucony')))
    decision_reason = models.TextField('uzasadnienie decyzji', blank=True)
    unofficial_notes = models.TextField('nieoficjalne notatki', blank=True)
    reason_author = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name='recruitment_reasons', verbose_name='autor uzasadnienia')
    reason_author_name = models.CharField('podpis autora uzasadnienia', max_length=255, blank=True)
    reason_updated_at = models.DateTimeField('data zmiany uzasadnienia', null=True, blank=True)
    notes_author = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name='recruitment_notes', verbose_name='autor nieoficjalnych notatek')
    notes_author_name = models.CharField('podpis autora nieoficjalnych notatek', max_length=255, blank=True)
    notes_updated_at = models.DateTimeField('data zmiany nieoficjalnych notatek', null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'decyzja dla roli'
        verbose_name_plural = 'decyzje dla ról'
        ordering = ('pk',)
        constraints = [models.UniqueConstraint(fields=('recruitment', 'role'), name='unique_recruitment_role')]

    @property
    def role_label(self):
        from core.selectors.recruitment import role_choices
        return dict(role_choices()).get(self.role, self.role)

    def __str__(self):
        return self.role_label


class UserActivity(models.Model):
    source_key = models.CharField(max_length=32, unique=True, null=True, blank=True, editable=False, verbose_name='klucz źródła wpisu')
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name='cms_activities', verbose_name='użytkownik')
    actor = models.CharField('konto', max_length=254)
    # Czas żądania; flush_activity przepisuje go z kolejki lokalnej.
    created_at = models.DateTimeField('czas', default=timezone.now, editable=False, db_index=True)
    method = models.CharField('metoda', max_length=10)
    action = models.CharField('działanie', max_length=255)
    target = models.CharField('obiekt', max_length=255, blank=True)
    path = models.CharField('ścieżka', max_length=1000)
    status_code = models.PositiveSmallIntegerField('wynik HTTP')

    class Meta:
        ordering = ('-created_at', '-pk')
        indexes = [models.Index(fields=['user', 'created_at', 'id'], name='activity_user_time_idx')]
        verbose_name = 'aktywność użytkownika'
        verbose_name_plural = 'aktywności użytkowników'

    def __str__(self):
        return f'{self.actor}: {self.action}'




class WorkflowEvent(models.Model):
    class Kind(models.TextChoices):
        WORKFLOW = 'workflow', 'Workflow tekstu'
        AUDIOBOOK = 'audiobook', 'Produkcja audiobooka'

    kind = models.CharField(max_length=16, choices=Kind.choices, default=Kind.WORKFLOW, db_index=True, editable=False, verbose_name='rodzaj zdarzenia')
    personal_work = models.BooleanField(default=False, db_index=True, editable=False, verbose_name='praca osobista')
    personal_work_description = models.CharField(max_length=255, blank=True, editable=False, verbose_name='opis pracy osobistej')
    text = models.ForeignKey('texts.Text', null=True, on_delete=models.SET_NULL, verbose_name='tekst')
    title = models.TextField(verbose_name='tytuł')
    authors = models.TextField(blank=True, verbose_name='autorzy')
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, verbose_name='kto')
    actor_name = models.CharField(max_length=300, verbose_name='kto (podpis)')
    previous_status = models.CharField(max_length=100, verbose_name='poprzedni status')
    next_status = models.CharField(max_length=100, verbose_name='nowy status')
    details = models.TextField(blank=True, verbose_name='szczegóły')
    created_at = models.DateTimeField(auto_now_add=True, verbose_name='data')

    class Meta:
        ordering = ('-created_at', '-pk')
        indexes = [models.Index(fields=['actor', 'created_at', 'id'], name='workflow_actor_time_idx'),
                   # Historia tekstu i podzapytanie „ostatnia zmiana statusu” (sortowanie listy tekstów).
                   models.Index(fields=['text', 'created_at', 'id'], name='workflow_text_time_idx')]
        verbose_name = 'zmiana workflow'
        verbose_name_plural = 'zmiany workflow'


class EditRevision(models.Model):
    """Internal optimistic-lock counter, independent of domain history."""
    model_label = models.CharField(max_length=100)
    object_id = models.PositiveBigIntegerField()
    version = models.PositiveBigIntegerField(default=1)

    class Meta:
        constraints = [models.UniqueConstraint(fields=('model_label', 'object_id'), name='unique_edit_revision')]


class MailboxConnection(models.Model):
    objects = VersionedQuerySet.as_manager()
    class Purpose(models.TextChoices):
        SUBMISSIONS = 'submissions', 'Zgłoszenia tekstów'
        RECRUITMENT = 'recruitment', 'Rekrutacja do zespołu'
        SPLIT_MAILING = 'split_mailing', 'Wysyłka plików autorom'

    purpose = models.CharField('przeznaczenie', max_length=20, choices=Purpose.choices, default=Purpose.SUBMISSIONS)
    class Security(models.TextChoices):
        SSL = 'ssl', 'SSL/TLS (zwykle port 993)'
        STARTTLS = 'starttls', 'STARTTLS (zwykle port 143)'

    # Pola używane tylko przez skrzynki odbierające pocztę (IMAP) i tylko przez skrzynkę wysyłkową (SMTP).
    IMAP_FIELDS = ('host', 'port', 'security', 'folder', 'recruitment_subjects')
    SMTP_FIELDS = ('smtp_host', 'smtp_port', 'smtp_security')

    name = models.CharField('nazwa skrzynki', max_length=120)
    host = models.CharField('serwer IMAP', max_length=253, blank=True,
        help_text='Nazwa serwera, np. imap.example.com, bez https://. Niepotrzebny przy wysyłce plików autorom.')
    port = models.PositiveIntegerField('port', default=993)
    security = models.CharField('szyfrowanie połączenia', max_length=8, choices=Security.choices, default=Security.SSL)
    username = models.CharField('login', max_length=254)
    encrypted_password = models.TextField(editable=False)
    recruitment_subjects = models.TextField('nabory do filtrowania tematów', blank=True, default='',
        help_text='Każdy nabór w osobnym wierszu, bez cudzysłowów i bez prefiksu Nabór:, np. Na pokład, psubraty. Filtr dopasuje temat zawierający Nabór: „Na pokład, psubraty”.')
    folder = models.CharField('folder', max_length=255, default='INBOX', help_text='Nazwa folderu IMAP. Standardowa skrzynka odbiorcza: INBOX.')
    is_active = models.BooleanField('aktywna', default=True)
    smtp_host = models.CharField('serwer SMTP (wysyłka)', max_length=253, blank=True, default='',
        help_text='Np. smtp.example.com, bez https://. Tylko przy wysyłce plików autorom.')
    smtp_port = models.PositiveIntegerField('port SMTP', default=465)
    smtp_security = models.CharField('szyfrowanie SMTP', max_length=8, choices=Security.choices, default=Security.SSL,
        help_text='SSL/TLS – zwykle port 465; STARTTLS – zwykle port 587.')

    class Meta:
        verbose_name = 'skrzynka zgłoszeń'
        verbose_name_plural = 'skrzynki zgłoszeń'
        ordering = ('name', 'pk')

    def __str__(self):
        return self.name

    @property
    def is_sender(self):
        """Skrzynka tylko do wysyłki plików autorom (SMTP) – bez odbioru poczty."""
        return self.purpose == self.Purpose.SPLIT_MAILING

    def clean(self):
        import re
        from django.core.exceptions import ValidationError
        super().clean()
        # Pola niepasujące do przeznaczenia wracają do wartości domyślnych – nie są ani sprawdzane, ani używane.
        for name in self.SMTP_FIELDS if not self.is_sender else self.IMAP_FIELDS:
            field = self._meta.get_field(name)
            setattr(self, name, field.get_default())
        host_pattern = r'[a-zA-Z0-9](?:[a-zA-Z0-9.-]*[a-zA-Z0-9])?'
        if self.is_sender:
            self.clean_sender(host_pattern)
            return
        if not re.fullmatch(host_pattern, self.host or ''):
            raise ValidationError({'host': 'Podaj nazwę serwera IMAP bez protokołu, portu i ścieżki.'})
        if self.port is None or not 1 <= self.port <= 65535:
            raise ValidationError({'port': 'Port musi być liczbą od 1 do 65535.'})
        subjects = self.subject_choices()
        if len(subjects) > 200 or any(len(title) > 255 or any(ord(c) < 32 or ord(c) == 127 for c in title) for title in subjects):
            raise ValidationError({'recruitment_subjects': 'Maksymalnie 200 nazw, każda do 255 znaków, bez znaków sterujących.'})
        self.recruitment_subjects = '\n'.join(subjects)
        for field in ('folder', 'username'):
            if any(ord(c) < 32 or ord(c) == 127 for c in getattr(self, field, '')):
                raise ValidationError({field: 'Usuń znaki sterujące.'})

    def clean_sender(self, host_pattern):
        """Wysyłka plików autorom: poprawny serwer i port SMTP, login będący adresem nadawcy, jedna aktywna skrzynka."""
        import re
        from django.core.exceptions import ValidationError
        from django.core.validators import validate_email
        if not re.fullmatch(host_pattern, self.smtp_host or ''):
            raise ValidationError({'smtp_host': 'Podaj nazwę serwera SMTP bez protokołu, portu i ścieżki.'})
        if self.smtp_port is None or not 1 <= self.smtp_port <= 65535:
            raise ValidationError({'smtp_port': 'Port musi być liczbą od 1 do 65535.'})
        try:
            validate_email(self.username or '')
        except ValidationError:
            raise ValidationError({'username': 'Przy wysyłce plików autorom login musi być adresem e-mail – '
                                               'wiadomości wychodzą z tego adresu.'}) from None
        if self.is_active and type(self).objects.filter(purpose=self.Purpose.SPLIT_MAILING, is_active=True).exclude(pk=self.pk).exists():
            raise ValidationError({'is_active': 'Aktywna może być tylko jedna skrzynka „Wysyłka plików autorom”. '
                                                'Najpierw wyłącz poprzednią.'})

    def subject_choices(self):
        return list(dict.fromkeys(line.strip() for line in self.recruitment_subjects.splitlines() if line.strip()))

    def set_password(self, value):
        from core.mailbox_crypto import encrypt_password
        self.encrypted_password = encrypt_password(value)

    def get_password(self):
        from core.mailbox_crypto import decrypt_password
        return decrypt_password(self.encrypted_password)


class MailboxHeaderSnapshot(models.Model):
    """Nagłówki pobrane automatycznie (zadanie nocne) – sama lista nagłówków, bez treści i załączników."""
    mailbox = models.OneToOneField(MailboxConnection, on_delete=models.CASCADE, related_name='header_snapshot', verbose_name='skrzynka')
    mailbox_key = models.CharField(max_length=64)
    sent_since = models.CharField(max_length=10, blank=True, default='', verbose_name='wysłane od')
    result = models.JSONField(default=dict)
    error = models.TextField(blank=True, default='', verbose_name='błąd')
    fetched_at = models.DateTimeField(verbose_name='pobrano')

    class Meta:
        verbose_name = 'automatycznie pobrane nagłówki'
        verbose_name_plural = 'automatycznie pobrane nagłówki'


class MailboxDownload(models.Model):
    """Local receipt only. Never changes IMAP flags or message contents."""
    mailbox_key = models.CharField(max_length=64)
    uid_validity = models.PositiveBigIntegerField()
    uid = models.PositiveBigIntegerField()
    downloaded_at = models.DateTimeField(auto_now_add=True)
    fingerprint = models.CharField(max_length=64, blank=True, db_index=True)
    message_id = models.CharField(max_length=998, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=('mailbox_key', 'uid_validity', 'uid'), name='unique_mailbox_download')]


class MailboxIgnoredMessage(models.Model):
    """Wiadomość oznaczona jako ignorowana: domyślnie pomijana przy pobieraniu nagłówków (zostaje w skrzynce)."""
    mailbox_key = models.CharField('klucz skrzynki', max_length=64)
    uid_validity = models.PositiveBigIntegerField('UIDVALIDITY folderu')
    uid = models.PositiveBigIntegerField('UID wiadomości')
    sender = models.CharField('nadawca', max_length=2000, blank=True)
    subject = models.CharField('temat', max_length=2000, blank=True)
    ignored_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name='+', verbose_name='oznaczył(a)')
    ignored_at = models.DateTimeField('data oznaczenia', auto_now_add=True)

    class Meta:
        verbose_name = 'ignorowana wiadomość'
        verbose_name_plural = 'ignorowane wiadomości'
        constraints = [models.UniqueConstraint(fields=('mailbox_key', 'uid_validity', 'uid'), name='unique_mailbox_ignored')]

    def __str__(self):
        return self.subject or self.sender or f'UID {self.uid}'


class RecruitmentMailSource(models.Model):
    """IMAP identity is independent of the candidate and its decision."""
    recruitment = models.ForeignKey(Recruitment, on_delete=models.CASCADE, related_name='mail_sources')
    mailbox_key = models.CharField(max_length=64)
    uid_validity = models.PositiveBigIntegerField()
    uid = models.PositiveBigIntegerField()
    downloaded_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=('mailbox_key', 'uid_validity', 'uid'), name='unique_recruitment_mail_source')]


class NewsletterConsent(models.Model):
    """Separate opt-in register; never joined to public author/team projections."""
    objects = VersionedQuerySet.as_manager()
    email = models.EmailField('adres e-mail', unique=True)
    premieres = models.BooleanField('newsletter ogólny', default=False)
    recruitment = models.BooleanField('tylko nabory', default=False)
    updated_at = models.DateTimeField('ostatnia aktualizacja', auto_now=True)

    class Meta:
        ordering = ('email', 'pk')
        verbose_name = 'zgoda newsletterowa'
        verbose_name_plural = 'zgody newsletterowe'

    def __str__(self):
        return f'Zgody newsletterowe #{self.pk}'


class AuthenticationAttempt(models.Model):
    """Short-lived HMAC keys; never store passwords, e-mails or raw IPs."""
    key = models.CharField(max_length=64, unique=True)
    attempts = models.PositiveIntegerField(default=0)
    expires_at = models.DateTimeField(db_index=True)

from .audio_description_models import AudioDescription, AudioDescriptionNote  # noqa: E402,F401
from .program_models import ProgramPreferences, ReplacementEntry  # noqa: E402,F401
