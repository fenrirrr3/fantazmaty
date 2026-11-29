from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator, MaxLengthValidator
from django.db import models, router, transaction
from django.db.models.functions import Lower, Trim
from django.utils import timezone

from authors.models import Author
from people.models import Person
from core.normalization import NormalizedModelMixin, REVIEW_FIELDS, TEXT_FIELDS, email as email_normalizer
from core.edit_versions import VersionedQuerySet


MAX_REVIEWERS = 6


class ReviewOpinion(models.TextChoices):
    READING = "reading", "W CZYTANIU"
    YES = "yes", "TAK"
    YES_MAYBE = "yes_maybe", "TAK/MOŻE"
    MAYBE = "maybe", "MOŻE"
    MAYBE_NO = "maybe_no", "MOŻE/NIE"
    NO = "no", "NIE"
    # Recenzent przerwał lekturę: bez treści recenzji, nie liczy się jako głos
    # za ani przeciw i blokuje pobieranie zgłoszenia przez kolejnych recenzentów.
    NOT_READ = "not_read", "NIE DOCZYTAŁEM"


class Anthology(models.Model):
    objects = VersionedQuerySet.as_manager()
    is_novel = models.BooleanField('powieść', default=False, db_index=True)
    is_extracts = models.BooleanField('Ekstrakty', default=False, db_index=True,
        help_text='Antologia zbiorcza Ekstraktów: jeden wspólny tekst całego tomu z jednym workflow, '
                  'miniatury tylko w rejestrze Ekstraktów.')
    class Status(models.TextChoices):
        IN_PREPARATION = "in_preparation", "W przygotowaniu"
        ABANDONED = "abandoned", "Porzucona"
        READY = "ready", "Gotowa"

    class PrintStatus(models.TextChoices):
        NO = "no", "Nie"
        PLANNED = "planned", "Planowane"
        YES = "yes", "Tak"

    class CoverStatus(models.TextChoices):
        NOT_STARTED = "not_started", "Niezlecone"
        IN_PROGRESS = "in_progress", "Zlecone"
        READY = "ready", "Gotowe"

    class DiscordNotifications(models.TextChoices):
        ALL = "all", "Włączone"
        OFF = "off", "Wyłączone"
        STAGES = "stages", "Tylko rozpoczęcia i zakończenia etapów"

    title = models.CharField(
        "tytuł antologii",
        max_length=255,
    )

    status = models.CharField(
        "status",
        max_length=20,
        choices=Status.choices,
        default=Status.IN_PREPARATION,
    )

    has_illustrations = models.BooleanField(
        "ilustracje",
        default=False,
    )

    is_translated = models.BooleanField("tłumaczone", default=False, db_index=True,
        help_text="Antologia i jej teksty są widoczne w sekcji Tłumaczenia oraz w panelu admina.")

    print_status = models.CharField(
        "wydanie drukowane",
        max_length=20,
        choices=PrintStatus.choices,
        default=PrintStatus.NO,
    )

    cover_status = models.CharField(
        "stan okładki",
        max_length=20,
        choices=CoverStatus.choices,
        default=CoverStatus.NOT_STARTED,
    )

    cover_commissioned_at = models.DateField("data zlecenia okładki", null=True, blank=True, editable=False)

    cover_author = models.CharField(
        "autor okładki",
        max_length=255,
        blank=True,
    )

    cover_illustrator = models.ForeignKey(
        "illustrations.Illustrator", on_delete=models.PROTECT, null=True, blank=True,
        related_name="anthology_covers", verbose_name="wykonawca okładki",
    )

    @property
    def cover_artist_name(self):
        return self.cover_illustrator.display_name if self.cover_illustrator_id else self.cover_author

    cover_notes = models.TextField(
        "informacje o okładce",
        blank=True,
    )

    discord_notifications = models.CharField(
        "powiadomienia Discord",
        max_length=10,
        choices=DiscordNotifications.choices,
        default=DiscordNotifications.ALL,
        help_text="Wiadomości o tekstach tej antologii: do wzięcia, rozpoczęcia i zakończenia etapów, przypomnienia "
                  "i produkcja audiobooków. Zgłoszeń do recenzji to nie dotyczy.",
    )

    class Meta:
        verbose_name = "antologia"
        verbose_name_plural = "antologie"
        ordering = ("title", "pk")

    def __str__(self):
        return self.title

    def _validate_ready_transition(self, using):
        if self.status != self.Status.READY:
            return
        if not self.pk:
            if self.is_novel:
                raise ValidationError({'status': 'Nową powieść dodaj jako „W przygotowaniu”. Gotowość wymaga ukończonych rozdziałów.'})
            return
        previous = type(self).objects.using(using).filter(pk=self.pk).values_list('status', flat=True).first()
        if previous == self.Status.READY:
            return
        if self.is_novel:
            from texts.novels import validate_ready_novel
            validate_ready_novel(self)
        unfinished = unfinished_texts(using).filter(anthology_id=self.pk)
        examples = list(unfinished.order_by('pk').values_list('title', 'pk')[:10])
        if examples:
            raise ValidationError({'status': 'Nie można oznaczyć antologii jako gotowej. Niezakończone teksty: '
                + ', '.join(f'{title} (#{pk})' for title, pk in examples)
                + '. Zakończ lub wycofaj ich workflow.'})

    def clean(self):
        super().clean()
        self._validate_novel_kind()
        self._validate_ready_transition(self._state.db or router.db_for_write(type(self), instance=self))
        if self._turns_off_translation(self._state.db or router.db_for_write(type(self), instance=self)):
            from .translations import ordinary_author_links
            ordinary_author_links(self, self._state.db or router.db_for_write(type(self), instance=self))

    def _turns_off_translation(self, using):
        return bool(self.pk and not self.is_translated and type(self).objects.using(using).filter(
            pk=self.pk, is_translated=True,
        ).exists())

    def _validate_novel_kind(self):
        if self.is_extracts and self.is_novel:
            raise ValidationError({'is_novel': 'Ekstrakty są antologią zbiorczą, bez trybu powieści.'})
        if self.is_extracts and self.is_translated:
            raise ValidationError({'is_translated': 'Ekstrakty nie obsługują tłumaczeń.'})
        if self.pk and not self.is_extracts and hasattr(self, 'extract_volume'):
            raise ValidationError({'is_extracts': 'Tom Ekstraktów z importu musi pozostać oznaczony jako Ekstrakty.'})
        if self.pk and self.is_extracts:
            was_extracts = type(self).objects.filter(pk=self.pk, is_extracts=True).exists()
            if not was_extracts and self.texts.exclude(import_source='extract-volume-v2').exists():
                raise ValidationError({'is_extracts': 'Antologia ma już zwykłe teksty. Ekstrakty mają jeden wspólny tekst – '
                                                      'najpierw przenieś teksty do innej antologii.'})
        if self.is_novel and self.is_translated:
            raise ValidationError({'is_translated': 'Powieści nie obsługują tłumaczeń. Wyłącz „Tłumaczone”.'})
        if self.pk:
            previous = type(self).objects.filter(pk=self.pk).values_list('is_novel', flat=True).first()
            if previous != self.is_novel and (self.texts.exists() or self.reviews.exists()):
                raise ValidationError({'is_novel': 'Rodzaj publikacji można zmienić tylko przed dodaniem tekstów, rozdziałów lub zgłoszeń.'})

    def save(self, *args, **kwargs):
        using = kwargs.get('using') or router.db_for_write(type(self), instance=self)
        fields = kwargs.get('update_fields')
        if fields is None or {'cover_status', 'cover_illustrator', 'cover_illustrator_id', 'cover_author'} & set(fields):
            previous = type(self).objects.using(using).filter(pk=self.pk).values(
                'cover_status', 'cover_illustrator_id', 'cover_author').first() if self.pk else None
            effective = dict(previous or {})
            for field in ('cover_status', 'cover_illustrator_id', 'cover_author'):
                if fields is None or field in fields or (field == 'cover_illustrator_id' and 'cover_illustrator' in fields):
                    effective[field] = getattr(self, field)
            changed = False
            if effective.get('cover_status') == 'not_started':
                changed = self.cover_commissioned_at is not None
                self.cover_commissioned_at = None
            elif effective.get('cover_status') == 'in_progress':
                # A commission starts when the cover leaves "Niezlecone" or goes to another
                # artist. Correcting the spelling of the same artist keeps the date.
                new_commission = (previous is None or previous.get('cover_status') == 'not_started'
                                  or (effective.get('cover_illustrator_id') and previous.get('cover_illustrator_id')
                                      and effective['cover_illustrator_id'] != previous['cover_illustrator_id']))
                if new_commission or self.cover_commissioned_at is None:
                    self.cover_commissioned_at = timezone.localdate()
                    changed = True
            if changed and fields is not None:
                kwargs['update_fields'] = fields = set(fields) | {'cover_commissioned_at'}
        if self.cover_illustrator_id and (fields is None or {'cover_illustrator', 'cover_illustrator_id', 'cover_author'} & set(fields)):
            self.cover_author = str(self.cover_illustrator)
            if fields is not None:
                kwargs['update_fields'] = fields = set(fields) | {'cover_author'}
        if fields is None or {'is_novel', 'is_translated', 'is_extracts'} & set(fields):
            self._validate_novel_kind()
        if not self.pk:
            self._validate_ready_transition(using)
        if (fields is None or 'is_translated' in fields) and self._turns_off_translation(using):
            from .translations import ordinary_author_links, restore_ordinary_authors
            with transaction.atomic(using=using):
                ordinary_author_links(self, using)
                self._validate_ready_transition(using)
                result = super().save(*args, **kwargs)
                restore_ordinary_authors(self, using)
                return result
        if self.pk and self.status == self.Status.READY and (fields is None or 'status' in fields):
            with transaction.atomic(using=using):
                type(self).objects.using(using).select_for_update().get(pk=self.pk)
                self._validate_ready_transition(using)
                return super().save(*args, **kwargs)
        with transaction.atomic(using=using):
            return super().save(*args, **kwargs)

    @property
    def typesetting_task(self):
        # Korzysta z prefetch_related("production_tasks"), jeśli wykonano.
        return next(
            (
                task
                for task in self.production_tasks.all()
                if task.task_type == AnthologyTask.TaskType.TYPESETTING
            ),
            None,
        )


class AnthologyTask(models.Model):
    objects = VersionedQuerySet.as_manager()
    class TaskType(models.TextChoices):
        TYPESETTING = "typesetting", "Skład"
        BLURB = "blurb", "Blurb"
        BANNERS = "banners", "Banery"
        COVER_TYPOGRAPHY = "cover_typography", "Typografia okładki"
        AUDIO_DESCRIPTION = "audio_description", "Audiodeskrypcja"

    class Status(models.TextChoices):
        NOT_COMMISSIONED = "not_commissioned", "Niezlecone"
        COMMISSIONED = "commissioned", "Zlecone"
        READY = "ready", "Gotowe"
        # Zadanie nie jest potrzebne w tej antologii: liczy się jak wykonane, bez wykonawcy.
        NOT_APPLICABLE = "not_applicable", "Nie dotyczy"

    DONE_STATUSES = (Status.READY, Status.NOT_APPLICABLE)

    anthology = models.ForeignKey(
        Anthology,
        on_delete=models.CASCADE,
        related_name="production_tasks",
        verbose_name="antologia",
    )

    task_type = models.CharField(
        "rodzaj zadania",
        max_length=20,
        choices=TaskType.choices,
    )

    assigned_to = models.ForeignKey(
        Person,
        on_delete=models.PROTECT,
        related_name="anthology_tasks",
        verbose_name="przypisana osoba",
        null=True,
        blank=True,
    )

    status = models.CharField(
        "status",
        max_length=20,
        choices=Status.choices,
        default=Status.NOT_COMMISSIONED,
        db_index=True,
    )

    commissioned_at = models.DateField(
        "data zlecenia",
        null=True,
        blank=True,
        editable=False,
    )

    class Meta:
        verbose_name = "zadanie antologii"
        verbose_name_plural = "zadania antologii"
        ordering = (
            "anthology__title",
            "task_type",
            "pk",
        )
        constraints = [
            models.UniqueConstraint(
                fields=("anthology", "task_type"),
                name="unique_task_type_per_anthology",
            ),
        ]

    def __str__(self):
        return f"{self.anthology.title} – {self.get_task_type_display()}"

    def clean(self):
        super().clean()

        errors = {}

        if (
            self.status in (self.Status.COMMISSIONED, self.Status.READY)
            and not self.assigned_to_id
        ):
            errors["assigned_to"] = (
                "Status „Zlecone” lub „Gotowe” wymaga "
                "wybrania osoby odpowiedzialnej."
            )

        if (
            self.status == self.Status.NOT_COMMISSIONED
            and self.assigned_to_id
        ):
            errors["status"] = (
                "Jeżeli wybrano osobę odpowiedzialną, "
                "zmień status na „Zlecone”."
            )

        if errors:
            raise ValidationError(errors)

    def save(
        self,
        *,
        force_insert=False,
        force_update=False,
        using=None,
        update_fields=None,
    ):
        using = using or router.db_for_write(type(self), instance=self)

        if update_fields is not None:
            update_fields = set(update_fields)

            if not update_fields:
                return

        if self.status == self.Status.NOT_APPLICABLE:
            # „Nie dotyczy” nie ma wykonawcy ani daty zlecenia.
            self.assigned_to = None
            self.commissioned_at = None
            if update_fields is not None and "status" in update_fields:
                update_fields.update({"assigned_to", "commissioned_at"})

        relevant_fields = {"status", "assigned_to", "assigned_to_id"}
        update_commission_date = (
            update_fields is None
            or bool(relevant_fields.intersection(update_fields))
        )

        if update_commission_date:
            previous = None

            if self.pk is not None and not self._state.adding:
                previous = (
                    type(self).objects.using(using)
                    .filter(pk=self.pk)
                    .values("status", "assigned_to_id")
                    .first()
                )

            effective_status = self.status
            effective_assigned_to_id = self.assigned_to_id

            # Przy częściowym zapisie uwzględniaj wyłącznie pola,
            # które rzeczywiście zostaną zapisane.
            if previous is not None and update_fields is not None:
                if "status" not in update_fields:
                    effective_status = previous["status"]

                if not {"assigned_to", "assigned_to_id"}.intersection(
                    update_fields
                ):
                    effective_assigned_to_id = previous["assigned_to_id"]

            newly_commissioned = (
                effective_status == self.Status.COMMISSIONED
                and (
                    previous is None
                    or previous["status"] != self.Status.COMMISSIONED
                    or previous["assigned_to_id"]
                    != effective_assigned_to_id
                )
            )

            date_changed = False

            if newly_commissioned:
                self.commissioned_at = timezone.localdate()
                date_changed = True
            elif effective_status in (self.Status.NOT_COMMISSIONED, self.Status.NOT_APPLICABLE):
                self.commissioned_at = None
                date_changed = True

            if date_changed and update_fields is not None:
                update_fields.add("commissioned_at")

        super().save(
            force_insert=force_insert,
            force_update=force_update,
            using=using,
            update_fields=update_fields,
        )


class Text(NormalizedModelMixin, models.Model):
    @property
    def is_extract_volume(self):
        return self.import_source == "extract-volume-v2"

    objects = VersionedQuerySet.as_manager()
    chapter_number = models.PositiveIntegerField('numer rozdziału', null=True, blank=True,
                                                  validators=[MinValueValidator(1)])
    for_recording = models.BooleanField("Do nagrywania", default=True, db_index=True)
    audiobook_blacklisted = models.BooleanField("Czarna lista audiobooków", default=False, db_index=True)
    genre = models.CharField("gatunek", max_length=100, blank=True, default="")
    tags = models.TextField("tagi", blank=True, default="", max_length=5000)

    file_url = models.URLField("folder Dropbox", max_length=1000, blank=True)

    import_source = models.CharField("źródło importu", max_length=100, blank=True, default="", editable=False)
    import_source_row = models.PositiveIntegerField("LP importu", null=True, blank=True, editable=False)
    normalization_fields = {**TEXT_FIELDS, "genre": REVIEW_FIELDS["genre"]}
    title = models.CharField(
        "tytuł",
        max_length=255,
    )

    authors = models.ManyToManyField(
        Author,
        related_name="texts",
        verbose_name="autorzy",
    )

    anthology = models.ForeignKey(
        Anthology,
        on_delete=models.PROTECT,
        related_name="texts",
        verbose_name="antologia",
        null=True,
        blank=True,
    )

    length = models.PositiveIntegerField(
        "długość",
        null=True,
        blank=True,
        validators=[MinValueValidator(1)],
    )

    content_warnings = models.TextField(
        "trigger warningi",
        blank=True,
    )

    coordinator_note = models.TextField(
        "notatka koordynatora",
        blank=True,
    )

    coordinator_note_updated_at = models.DateTimeField("data zapisania notatki koordynatora", null=True, blank=True, editable=False)

    current_workflow_cycle = models.PositiveIntegerField(
        "aktualny przebieg workflow",
        default=1,
        editable=False,
        validators=[MinValueValidator(1)],
    )

    # Blokada superusera: dopóki trwa, nikt poza superuserem nie pobiera tekstu do żadnego etapu.
    # Zmienia się wyłącznie przyciskiem w podglądzie tekstu (wpis w dzienniku zmian workflow).
    take_locked_at = models.DateTimeField("zablokowano pobieranie do etapów", null=True, blank=True, editable=False)
    take_locked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, verbose_name="blokadę pobierania ustawił", null=True, blank=True,
        on_delete=models.SET_NULL, related_name="+", editable=False,
    )

    @property
    def take_locked(self):
        return self.take_locked_at is not None

    class Meta:
        verbose_name = "tekst"
        verbose_name_plural = "teksty"
        constraints = [models.UniqueConstraint(fields=("import_source", "import_source_row"), name="unique_text_import_source"),
                       models.UniqueConstraint(fields=('anthology', 'chapter_number'), name='unique_novel_chapter_number'),
                       models.CheckConstraint(condition=models.Q(chapter_number__isnull=False) | models.Q(length__isnull=False) | models.Q(import_source='extract-volume-v2'),
                                              name='ordinary_text_requires_length')]

        ordering = ("title", "pk")

    def __str__(self):
        return self.title

    def _validate_anthology_move(self, using):
        if not self.anthology_id:
            return
        previous = type(self).objects.using(using).filter(pk=self.pk).values_list('anthology_id', flat=True).first() if self.pk else None
        if self.pk and previous == self.anthology_id:
            return
        self._require_finished_for_ready_anthology(using)

    def _require_finished_for_ready_anthology(self, using):
        """Do gotowej antologii trafia tylko tekst z zakończonym workflow."""
        if not Anthology.objects.using(using).filter(pk=self.anthology_id, status=Anthology.Status.READY).exists():
            return
        # Ta sama reguła co przy oznaczaniu antologii jako gotowej (unfinished_texts); nowy tekst
        # nie ma jeszcze zakończonego workflow.
        if (not self.pk or self._state.adding
                or unfinished_texts(using, cycle=self.current_workflow_cycle).filter(pk=self.pk).exists()):
            raise ValidationError({'anthology': 'Nie można przenieść niedokończonego tekstu do gotowej antologii. Najpierw zakończ jego workflow albo wybierz antologię w przygotowaniu.'})

    def clean(self):
        super().clean()
        self._validate_anthology_move(self._state.db or router.db_for_write(type(self), instance=self))
        self._validate_extract_volume()
        self._validate_chapter()

    def _apply_chapter_title(self):
        """Rozdział powieści ma tytuł „Rozdział N”; zwraca True, gdy tytuł został ustawiony."""
        if self.chapter_number and self.anthology_id and self.anthology.is_novel:
            self.title = f'Rozdział {self.chapter_number}'
            return True
        return False

    def clean_fields(self, exclude=None):
        self._apply_chapter_title()
        super().clean_fields(exclude=exclude)
        if self.length is None and not self.chapter_number and self.import_source != 'extract-volume-v2' and 'length' not in (exclude or ()):
            raise ValidationError({'length': 'Podaj długość tekstu.'})

    def _validate_extract_volume(self):
        if self.import_source == 'extract-volume-v2' and self.pk and self.anthology_id != self.import_source_row:
            raise ValidationError({'anthology': 'Tekst całego tomu musi pozostać w swojej antologii.'})
        if not self.anthology_id:
            return
        from .extract_whole import SOURCE, is_extract_anthology
        if is_extract_anthology(self.anthology):
            if self.import_source != SOURCE or self.import_source_row != self.anthology_id:
                raise ValidationError({'anthology': 'Ekstrakty mają jeden wspólny tekst. Miniatury zapisuj w zakładce Ekstrakty.'})

    def _validate_chapter(self):
        novel = bool(self.anthology_id and self.anthology.is_novel)
        if novel and not self.chapter_number:
            raise ValidationError({'chapter_number': 'Rozdział powieści wymaga numeru.'})
        if not novel and self.chapter_number is not None:
            raise ValidationError({'chapter_number': 'Numer rozdziału dotyczy wyłącznie powieści.'})

    def save(self, *args, **kwargs):
        using = kwargs.get('using') or router.db_for_write(type(self), instance=self)
        fields = kwargs.get('update_fields')
        if self._apply_chapter_title():
            if fields is not None and {'title', 'chapter_number'} & set(fields):
                fields = set(fields) | {'title'}
                kwargs['update_fields'] = fields
        if fields is None or {'anthology', 'anthology_id', 'chapter_number'} & set(fields):
            self._validate_extract_volume()
            self._validate_chapter()
        if self.audiobook_blacklisted and (fields is None or {'for_recording', 'audiobook_blacklisted'} & set(fields)):
            self.for_recording = False
            if fields is not None:
                fields = set(fields) | {'for_recording'}
                kwargs['update_fields'] = fields
        if (fields is None or {'for_recording', 'anthology', 'anthology_id'} & set(fields)) and \
                self.anthology_id and self.anthology.is_novel:
            # Powieści nie są nagrywane: rozdział nigdy nie trafia do audiobooków.
            self.for_recording = False
            if fields is not None:
                fields = set(fields) | {'for_recording'}
                kwargs['update_fields'] = fields
        note_saved = fields is None or 'coordinator_note' in fields
        moving = bool(self.pk) and (fields is None or 'anthology' in fields or 'anthology_id' in fields)
        if not moving:
            if note_saved:
                self._track_coordinator_note(
                    type(self).objects.using(using).filter(pk=self.pk).values('coordinator_note').first()
                    if self.pk else {'coordinator_note': ''}, kwargs)
            return super().save(*args, **kwargs)
        with transaction.atomic(using=using):
            # Poprzedni stan czytamy raz, pod blokadą: notatka koordynatora i antologia.
            previous = type(self).objects.using(using).select_for_update().filter(pk=self.pk).values(
                'anthology_id', 'coordinator_note').first()
            if note_saved:
                self._track_coordinator_note(previous, kwargs)
            if (previous or {}).get('anthology_id') != self.anthology_id and self.anthology_id:
                Anthology.objects.using(using).select_for_update().get(pk=self.anthology_id)
                self._require_finished_for_ready_anthology(using)
            return super().save(*args, **kwargs)

    def _track_coordinator_note(self, previous, kwargs):
        """Data zmiany notatki koordynatora: tylko gdy treść różni się od zapisanej (previous)."""
        if (previous['coordinator_note'] if previous else None) != self.coordinator_note:
            self.coordinator_note_updated_at = timezone.now() if self.coordinator_note.strip() else None
            if kwargs.get('update_fields') is not None:
                kwargs['update_fields'] = set(kwargs['update_fields']) | {'coordinator_note_updated_at'}

    @property
    def authors_display(self):
        # Dostęp do danych autorów kontrolują widoki i uprawnienia.
        return ", ".join(author.display_name for author in self.authors.all())

    def source_authors(self):
        """Autorzy z podpisu tekstu; w antologii tłumaczeń – autorzy zagraniczni (jak na stronie tekstu)."""
        if self.pk is None:
            return []
        if self.anthology_id and self.anthology.is_translated:
            record = getattr(self, 'translation', None)
            return list(record.foreign_authors.all()) if record else []
        return list(self.authors.all())

    @property
    def source_authors_display(self):
        """Podpis autorów jak w stopce (pseudonim albo imię i nazwisko), po przecinku, bez powtórzeń."""
        return authors_signature(self.source_authors())


def authors_signature(people):
    """Podpisy osób (``display_name``) po przecinku, w podanej kolejności, bez pustych i powtórzonych."""
    return ', '.join(dict.fromkeys(name for name in (person.display_name.strip() for person in people) if name))


def unfinished_texts(using, *, cycle=None):
    """Teksty z niezakończonym workflow: niewycofane, bez etapu „Gotowe” albo z otwartą pracą.

    Sprawdza bieżący przebieg każdego tekstu albo – gdy podano `cycle` – wskazany przebieg.
    """
    from django.db.models import Exists, OuterRef
    from workflow.models import WorkflowStage
    stages = WorkflowStage.objects.using(using).filter(
        text_id=OuterRef('pk'), workflow_cycle=OuterRef('current_workflow_cycle') if cycle is None else cycle,
        is_current=True,
    )
    return Text.objects.using(using).annotate(
        closed=Exists(stages.filter(stage_type='ready', is_released=True)),
        withdrawn=Exists(stages.filter(stage_type='withdrawn', is_released=True)),
        pending=Exists(stages.exclude(stage_type__in=('ready', 'withdrawn')).filter(is_completed=False)),
    ).filter(withdrawn=False).filter(models.Q(closed=False) | models.Q(pending=True))


class TranslationPerson(models.Model):
    objects = VersionedQuerySet.as_manager()
    first_name = models.CharField('imię', max_length=100)
    last_name = models.CharField('nazwisko', max_length=100)
    pseudonym = models.CharField('pseudonim', max_length=100, blank=True)
    email = models.EmailField('adres e-mail', blank=True)
    phone_number = models.CharField('numer telefonu', max_length=50, blank=True)
    notes = models.TextField('notatki', blank=True)
    legacy_author_id = models.PositiveBigIntegerField(null=True, unique=True, editable=False)

    class Meta:
        abstract = True
        ordering = ('last_name', 'first_name', 'pk')

    @property
    def display_name(self):
        """Podpis poza panelem admina; nie zmienia danych osobowych."""
        return self.pseudonym.strip() or str(self)

    def __str__(self):
        return f'{self.first_name} {self.last_name}'.strip()


class ForeignAuthor(TranslationPerson):
    class Meta(TranslationPerson.Meta):
        abstract = False
        verbose_name = 'autor zagraniczny'
        verbose_name_plural = 'autorzy zagraniczni'


class Translator(TranslationPerson):
    language = models.CharField('język / języki pracy', max_length=255, blank=True,
                                help_text='Np. angielski, niemiecki.')

    class Meta(TranslationPerson.Meta):
        abstract = False
        verbose_name = 'tłumacz'
        verbose_name_plural = 'tłumacze'


class TextTranslation(models.Model):
    objects = VersionedQuerySet.as_manager()
    original_verifier = models.CharField("Weryfikacja z oryginałem", max_length=255, blank=True, help_text="Imię i nazwisko osoby weryfikującej przekład z oryginałem.")
    text = models.OneToOneField(Text, on_delete=models.CASCADE, related_name='translation', verbose_name='tekst')
    foreign_authors = models.ManyToManyField(ForeignAuthor, blank=True, related_name='translations', verbose_name='autor zagraniczny')
    translators = models.ManyToManyField(Translator, blank=True, related_name='translations', verbose_name='tłumacz')

    class Meta:
        verbose_name = 'tłumaczenie'
        verbose_name_plural = 'tłumaczenia'
        ordering = ('text__anthology__title', 'text__title', 'pk')

    def __str__(self):
        return self.text.title


class TextNote(models.Model):
    objects = VersionedQuerySet.as_manager()
    text = models.ForeignKey(
        Text,
        on_delete=models.CASCADE,
        related_name="notes",
        verbose_name="tekst",
    )

    author = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name="text_notes",
        verbose_name="autor notatki",
        null=True,
        blank=True,
    )

    content = models.TextField(
        "treść notatki",
    )

    is_important = models.BooleanField(
        "ważne",
        default=False,
    )

    created_at = models.DateTimeField(
        "data dodania",
        auto_now_add=True,
        db_index=True,
    )

    class Meta:
        verbose_name = "notatka do tekstu"
        verbose_name_plural = "notatki do tekstów"
        ordering = ("-created_at", "-pk")

    def __str__(self):
        author_name = "nieznany autor"

        if self.author_id is not None:
            author_name = (
                self.author.get_full_name()
                or self.author.get_username()
            )

        if self.created_at is None:
            formatted_date = "bez daty"
        else:
            created_at = self.created_at

            if timezone.is_aware(created_at):
                created_at = timezone.localtime(created_at)

            formatted_date = created_at.strftime("%d.%m.%Y %H:%M")

        return f"{self.text.title} – {author_name} – {formatted_date}"


class TextVisit(models.Model):
    """Ostatnie wejście osoby na kartę tekstu – do oznaczania nowych notatek zespołu.

    Zapis techniczny: nie podbija wersji edycji tekstu i nie trafia do dziennika zmian.
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="text_visits",
        verbose_name="użytkownik",
    )
    text = models.ForeignKey(
        Text,
        on_delete=models.CASCADE,
        related_name="visits",
        verbose_name="tekst",
    )
    last_seen_at = models.DateTimeField("ostatnio widziane")

    class Meta:
        verbose_name = "wizyta na karcie tekstu"
        verbose_name_plural = "wizyty na kartach tekstów"
        constraints = [
            models.UniqueConstraint(fields=("user", "text"), name="unique_text_visit_per_user"),
        ]

    def __str__(self):
        return f"{self.text_id} – {self.user_id}"


class ReviewQuerySet(VersionedQuerySet):
    def visible_to(self, user):
        return self if user.is_active and user.is_superuser else self.filter(is_hidden=False)

    def accessible_to(self, user):
        """Object visibility shared by detail views and edit-conflict responses."""
        from core.permissions import can_view_review_archive

        # Withdrawn submissions are kept only in the admin panel.
        reviews = self.visible_to(user).exclude(status="withdrawn")
        return reviews if can_view_review_archive(user) else reviews.filter(old_reviews=False)

    def awaiting_notification(self):
        return self.filter(
            models.Q(decision_at__lte=timezone.localdate()) | models.Q(decision_at__isnull=True),
            old_reviews=False, status__in=("accepted", "rejected"),
            author_notified_at__isnull=True,
        )

    def current(self):
        return self.exclude(status__in=("accepted", "rejected", "withdrawn"))

    def archived(self):
        return self.filter(status__in=("accepted", "rejected"))

    def for_statistics(self):
        return self.filter(models.Q(old_reviews=True) | models.Q(is_hidden=False))

    def reading_blocked(self):
        """Zgłoszenia z blokadą pobierania do recenzji (jak Review.reading_blocked)."""
        return self.filter(
            models.Q(reading_unblocked_at__isnull=True) | models.Q(reading_blocked_at__gt=models.F("reading_unblocked_at")),
            reading_blocked_at__isnull=False,
            assignments__opinion=ReviewOpinion.NOT_READ,
        ).distinct()

    def submitted_by(self, user):
        """Zgłoszenia nadesłane spod adresu e-mail konta CMS: loginu albo adresu powiązanej osoby.

        Porównujemy adres zgłoszenia, autora w bazie i współautorów (zapisywane małymi literami);
        adres osoby sprowadzamy do małych liter w zapytaniu, bo formularz osoby go nie normalizuje.
        """
        if user is None or not getattr(user, "pk", None):
            return self.none()
        person_emails = (
            Person.objects.filter(user_id=user.pk).exclude(email__isnull=True).exclude(email="")
            .annotate(normalized=Lower(Trim("email"))).values("normalized")
        )
        condition = (
            models.Q(email__in=person_emails)
            | models.Q(author__email__in=person_emails)
            | models.Q(coauthors__email__in=person_emails)
        )
        login = email_normalizer(user.email)
        if login:
            condition |= models.Q(email=login) | models.Q(author__email=login) | models.Q(coauthors__email=login)
        return self.filter(condition).distinct()


class Review(NormalizedModelMixin, models.Model):
    @property
    def is_archived(self):
        return self.status in (self.Status.ACCEPTED, self.Status.REJECTED)

    publication_detached = models.BooleanField("Świadomie odłączono od tekstu", default=False,
        help_text="Nie pokazuj jako nowego tekstu do przeniesienia. Odznacz wyłącznie, jeśli świadomie chcesz ponownie utworzyć tekst.")

    def save(self, *args, **kwargs):
        fields = kwargs.get('update_fields')
        if self.pk and (fields is None or 'copied_text' in fields or 'copied_text_id' in fields):
            previous = type(self).objects.filter(pk=self.pk).values_list('copied_text_id', flat=True).first()
            if previous and not self.copied_text_id:
                self.publication_detached = True
            elif self.copied_text_id:
                self.publication_detached = False
            if fields is not None:
                kwargs['update_fields'] = set(fields) | {'publication_detached'}
        return super().save(*args, **kwargs)

    author_pseudonym = models.CharField("pseudonim autora", max_length=100, blank=True, default="")

    author_message = models.TextField(
        "wiadomość od autora – tylko superuser", blank=True, default="",
        validators=[MaxLengthValidator(20000)],
    )

    normalization_fields = REVIEW_FIELDS
    is_hidden = models.BooleanField("ukryty", default=False, db_index=True)

    @property
    def display_status(self):
        if self.is_hidden and self.decision_at and self.decision_at > timezone.localdate():
            return f"Ukryty – odrzucenie zaplanowane na {self.decision_at:%d.%m.%Y}"
        return self.get_status_display()
    class Status(models.TextChoices):
        NEW = "new", "Do recenzji"
        IN_REVIEW = "in_review", "W trakcie"
        TO_DECIDE = "to_decide", "Do decyzji"
        ACCEPTED = "accepted", "Przyjęty"
        REJECTED = "rejected", "Odrzucony"
        WITHDRAWN = "withdrawn", "Wycofany"

    author = models.ForeignKey(
        Author,
        on_delete=models.PROTECT,
        related_name="review_submissions",
        verbose_name="autor w bazie",
        null=True,
        blank=True,
    )

    coauthors = models.ManyToManyField(
        Author, blank=True, related_name="coauthored_review_submissions",
        verbose_name="współautorzy", help_text="Dodatkowi autorzy, poza autorem głównym.",
    )

    file_url = models.URLField("folder Dropbox", max_length=1000, blank=True)

    # Dane zgłoszenia mogą istnieć przed powiązaniem z rekordem Author.
    # Wyłącznie superuser może je odczytywać w interfejsie.
    author_first_name = models.CharField(
        "imię autora",
        max_length=100,
    )

    author_last_name = models.CharField(
        "nazwisko autora",
        max_length=100,
    )

    title = models.CharField(
        "tytuł",
        max_length=255,
    )

    genre = models.CharField(
        "gatunek",
        max_length=100,
        blank=True,
    )

    length = models.PositiveIntegerField(
        "długość",
        null=True, blank=True,
        validators=[MinValueValidator(1)],
    )

    content_warnings = models.TextField(
        "trigger warningi",
        blank=True,
    )

    email = models.EmailField(
        "adres e-mail",
        blank=True,
    )

    phone_number = models.CharField(
        "numer telefonu",
        max_length=30,
        blank=True,
    )

    anthology = models.ForeignKey(
        Anthology,
        on_delete=models.PROTECT,
        related_name="reviews",
        verbose_name="nabór",
    )

    old_reviews = models.BooleanField(
        "stare recenzje",
        default=False,
        db_index=True,
        help_text=(
            "Oddane opinie archiwalne są liczone do dorobku, "
            "bez wpływu na bieżące obciążenie i przydzielanie pracy."
        ),
    )

    created_at = models.DateField(
        "data wpisania",
        auto_now_add=True,
    )

    status = models.CharField(
        "status",
        max_length=20,
        choices=Status.choices,
        default=Status.NEW,
        db_index=True,
    )

    decision_at = models.DateField(
        "data decyzji",
        null=True,
        blank=True,
    )

    author_notified_at = models.DateField(
        "data powiadomienia autora",
        null=True,
        blank=True,
    )

    copied_text = models.OneToOneField(
        Text,
        on_delete=models.SET_NULL,
        related_name="source_review",
        verbose_name="tekst utworzony z recenzji",
        null=True,
        blank=True,
    )

    # Ocena „Nie doczytałem” blokuje pobieranie do recenzji; koordynator recenzji
    # może je odblokować. Blokada działa, gdy ostatnia taka ocena jest późniejsza
    # niż ostatnie odblokowanie (patrz reading_blocked).
    reading_blocked_at = models.DateTimeField(
        "ostatnia ocena „Nie doczytałem”", null=True, blank=True, editable=False,
    )
    reading_unblocked_at = models.DateTimeField(
        "odblokowanie pobierania do recenzji", null=True, blank=True, editable=False,
    )
    reading_unblocked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="+", editable=False, verbose_name="odblokował(a) pobieranie",
    )

    # Domyślny manager zachowuje archiwum m.in. do wykrywania duplikatów.
    # Statystyki muszą korzystać z for_statistics().
    objects = ReviewQuerySet.as_manager()

    class Meta:
        verbose_name = "recenzja"
        verbose_name_plural = "recenzje"
        ordering = ("-created_at", "-pk")
        constraints = [models.CheckConstraint(
            condition=(models.Q(old_reviews=True, length__isnull=True) | models.Q(length__gte=1, length__isnull=False)),
            name="review_length_required_unless_old",
        )]

    def __str__(self):
        # Bez tożsamości autora w etykietach relacji, logach i adminie.
        return self.title

    @property
    def is_copied_to_text(self):
        return self.copied_text_id is not None

    @property
    def reading_blocked(self):
        return self.reading_block_active()

    def submitted_by(self, user):
        """Czy konto należy do autora zgłoszenia – po adresie e-mail konta i zgłoszenia (autor, współautorzy)."""
        return self.pk is not None and type(self).objects.filter(pk=self.pk).submitted_by(user).exists()

    def reading_block_active(self, opinions=None):
        """Pobieranie do recenzji zablokowane oceną „Nie doczytałem” późniejszą niż odblokowanie.

        Wymaga też istniejącej oceny „Nie doczytałem” – zmiana tej oceny na inną
        przez recenzenta zdejmuje blokadę. ``opinions`` – oceny już pobranych przydziałów.
        """
        if self.reading_blocked_at is None:
            return False
        if self.reading_unblocked_at is not None and self.reading_unblocked_at >= self.reading_blocked_at:
            return False
        if opinions is not None:
            return ReviewOpinion.NOT_READ in opinions
        return self.assignments.filter(opinion=ReviewOpinion.NOT_READ).exists()

    def clean(self):
        super().clean()
        if not self.old_reviews:
            errors = {}
            for field in ("length", "genre", "email"):
                if not getattr(self, field):
                    errors[field] = "Pole wymagane dla bieżącego zgłoszenia."
            if errors:
                raise ValidationError(errors)

    @property
    def display_authors(self):
        authors = [self.author] if self.author_id else []
        if self.pk:
            authors.extend(a for a in self.coauthors.all() if a.pk != self.author_id)
        return authors

    @property
    def author_display_name(self):
        return ", ".join(a.display_name for a in self.display_authors) or self.author_pseudonym.strip() or f"{self.author_first_name} {self.author_last_name}".strip()


class Reviewers(models.Model):
    """Uwagi ogólne do ocen; przydziały przechowuje ReviewAssignment."""
    objects = VersionedQuerySet.as_manager()

    Opinion = ReviewOpinion

    review = models.OneToOneField(
        Review,
        on_delete=models.CASCADE,
        related_name="reviewers",
        verbose_name="recenzja",
    )

    general_notes = models.TextField(
        "uwagi ogólne",
        blank=True,
    )

    class Meta:
        verbose_name = "oceny recenzentów"
        verbose_name_plural = "oceny recenzentów"
        ordering = ("review__title", "pk")

    def __str__(self):
        return f"Oceny: {self.review.title}"


class ReviewAssignmentQuerySet(VersionedQuerySet):
    def submitted(self):
        return self.exclude(opinion__in=("", "reading"))

    def for_statistics(self):
        return self.filter(
            models.Q(review__old_reviews=False, review__is_hidden=False)
            | (models.Q(review__old_reviews=True) & ~models.Q(opinion__in=("", "reading")))
        )


class ReviewAssignment(models.Model):
    """Jeden rekord odpowiada jednemu miejscu recenzenta w zgłoszeniu."""

    MAX_REVIEWERS = MAX_REVIEWERS
    Opinion = ReviewOpinion

    review = models.ForeignKey(
        Review,
        on_delete=models.CASCADE,
        related_name="assignments",
        verbose_name="recenzja",
    )

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name="review_assignments",
        verbose_name="recenzent",
        null=True,
        blank=True,
    )

    historical_person = models.ForeignKey(
        Person, on_delete=models.PROTECT, null=True, blank=True,
        related_name="historical_review_assignments", verbose_name="recenzent historyczny",
        help_text="Profil osoby bez wymogu posiadania konta; tylko dla archiwum.",
    )

    @property
    def reviewer_display_name(self):
        if self.historical_person_id:
            return str(self.historical_person)
        if self.user_id:
            return self.user.get_full_name() or "Nieuzupełnione dane"
        return "Usunięte konto"

    def clean(self):
        super().clean()
        if self.review_id and self.review.old_reviews:
            from texts.archive_dates import validate_archive_dates
            validate_archive_dates(self.assigned_at, self.opinion_changed_at)
        if self.historical_person_id:
            if self.review_id and not self.review.old_reviews:
                raise ValidationError({"historical_person": "Profil historyczny jest dostępny tylko w archiwum."})
            if self.user_id and self.historical_person.user_id != self.user_id:
                raise ValidationError({"historical_person": "Profil nie należy do wskazanego konta."})

    position = models.PositiveSmallIntegerField(
        "numer miejsca",
        validators=[
            MinValueValidator(1),
            MaxValueValidator(MAX_REVIEWERS),
        ],
    )

    opinion = models.CharField(
        "opinia",
        max_length=10,
        choices=Opinion.choices,
        default=Opinion.READING,
    )

    notes = models.TextField(
        "uwagi recenzenta",
        blank=True,
    )

    assigned_at = models.DateTimeField(
        "data przydzielenia",
        default=timezone.now, editable=False, null=True, blank=True,
    )

    opinion_changed_at = models.DateField(
        "data zmiany opinii",
        default=timezone.localdate,
        editable=False, null=True, blank=True,
    )

    objects = ReviewAssignmentQuerySet.as_manager()

    class Meta:
        verbose_name = "przydział recenzenta"
        verbose_name_plural = "przydziały recenzentów"
        ordering = ("position", "pk")
        constraints = [
            models.UniqueConstraint(fields=("review", "historical_person"), name="unique_historical_reviewer"),
            models.UniqueConstraint(
                fields=("review", "user"),
                name="unique_reviewer_per_review",
            ),
            models.UniqueConstraint(
                fields=("review", "position"),
                name="unique_reviewer_position",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    position__gte=1,
                    position__lte=MAX_REVIEWERS,
                ),
                name="review_position_valid_range",
            ),
            models.CheckConstraint(
                condition=models.Q(opinion__in=ReviewOpinion.values),
                name="review_opinion_valid",
            ),
        ]

    def __str__(self):
        return (
            f"{self.review.title} – recenzent {self.position} "
            f"– {self.get_opinion_display()}"
        )

    def save(
        self,
        *,
        force_insert=False,
        force_update=False,
        using=None,
        update_fields=None,
    ):
        using = using or router.db_for_write(type(self), instance=self)

        if update_fields is not None:
            update_fields = set(update_fields)

            if not update_fields:
                return

        opinion_is_saved = (
            update_fields is None or "opinion" in update_fields
        )

        if (
            opinion_is_saved
            and not (self.review_id and self.review.old_reviews)
            and self.pk is not None
            and not self._state.adding
        ):
            previous = (
                type(self).objects.using(using)
                .filter(pk=self.pk)
                .values("opinion")
                .first()
            )

            if previous is not None and previous["opinion"] != self.opinion:
                self.opinion_changed_at = timezone.localdate()

                if update_fields is not None:
                    update_fields.add("opinion_changed_at")

        # Przydzielanie, zwalnianie miejsc i zapis ocen muszą odbywać się
        # przez serwis z kontrolą uprawnień oraz blokadą rekordu recenzji.
        # QuerySet.update() i bulk_update() omijają tę metodę.
        super().save(
            force_insert=force_insert,
            force_update=force_update,
            using=using,
            update_fields=update_fields,
        )


class Extract(NormalizedModelMixin, models.Model):
    """Jeden autor w jednym naborze; tytuły pozostają listami w rekordzie."""
    objects = VersionedQuerySet.as_manager()
    normalization_fields = {"email": REVIEW_FIELDS["email"], "phone_number": REVIEW_FIELDS["phone_number"]}
    author = models.ForeignKey(Author, on_delete=models.PROTECT, related_name='extracts', verbose_name='autor')
    full_name = models.CharField('imię i nazwisko', max_length=255)
    email = models.EmailField('adres e-mail')
    phone_number = models.CharField('numer telefonu', max_length=50, blank=True)
    title = models.TextField('nadesłane tytuły', help_text='Jeden tytuł w wierszu lub tytuły rozdzielone średnikami.')
    submitted_at = models.DateField('pierwsza data nadesłania', default=timezone.localdate)
    submission_dates = models.TextField('daty nadesłania', blank=True, help_text='Daty RRRR-MM-DD, osobno w wierszach lub rozdzielone średnikami.')
    recruitment = models.CharField('antologia / nabór', max_length=255)
    accepted_titles = models.TextField('przyjęte teksty', blank=True)
    rejected_titles = models.TextField('odrzucone teksty', blank=True)

    class Status(models.TextChoices):
        NEW = 'new', 'Bez decyzji'
        ACCEPTED = 'accepted', 'Tylko przyjęte'
        REJECTED = 'rejected', 'Tylko odrzucone'
        MIXED = 'mixed', 'Przyjęte i odrzucone'

    status = models.CharField('rodzaj decyzji', max_length=20, choices=Status.choices, default=Status.NEW, editable=False)
    updated_at = models.DateTimeField(auto_now=True, verbose_name='ostatnia zmiana')

    class Meta:
        verbose_name = 'udział autora w Ekstraktach'
        verbose_name_plural = 'ekstrakty'
        ordering = ('recruitment', 'full_name', 'pk')
        constraints = [models.UniqueConstraint(fields=('author', 'recruitment'), name='unique_extract_author_recruitment')]

    def prepare_lists(self):
        from .extract_data import split_list, normalize_key, parse_dates
        from django.core.exceptions import ValidationError
        self.recruitment = ' '.join(self.recruitment.split())
        for field in ('title', 'accepted_titles', 'rejected_titles'):
            setattr(self, field, '\n'.join(split_list(getattr(self, field))))
        submitted = {normalize_key(v) for v in split_list(self.title)}
        accepted = {normalize_key(v) for v in split_list(self.accepted_titles)}
        rejected = {normalize_key(v) for v in split_list(self.rejected_titles)}
        errors = {}
        if accepted & rejected:
            errors['rejected_titles'] = 'Ten sam tytuł nie może być przyjęty i odrzucony.'
        if accepted - submitted:
            errors['accepted_titles'] = 'Przyjęte tytuły muszą występować na liście nadesłanych.'
        if rejected - submitted:
            errors['rejected_titles'] = 'Odrzucone tytuły muszą występować na liście nadesłanych.'
        try:
            dates = parse_dates(self.submission_dates or self.submitted_at.isoformat())
            self.submission_dates = '\n'.join(dates)
            from datetime import date
            self.submitted_at = date.fromisoformat(dates[0])
        except (ValueError, AttributeError) as error:
            errors['submission_dates'] = str(error)
        self.status = self.Status.MIXED if accepted and rejected else self.Status.ACCEPTED if accepted else self.Status.REJECTED if rejected else self.Status.NEW
        if errors:
            raise ValidationError(errors)

    def clean(self):
        super().clean()
        self.prepare_lists()

    def save(self, *args, **kwargs):
        self.prepare_lists()
        if kwargs.get('update_fields') is not None:
            kwargs['update_fields'] = set(kwargs['update_fields']) | {'title', 'accepted_titles', 'rejected_titles', 'submission_dates', 'submitted_at', 'status', 'recruitment'}
        return super().save(*args, **kwargs)

    def __str__(self):
        return f'{self.recruitment} – {self.full_name}'


from .catalog_models import NovelProfile, VocabularyTerm  # noqa: E402,F401

from .extract_volume_models import ExtractVolume, ExtractVolumeCredit  # noqa: E402,F401
