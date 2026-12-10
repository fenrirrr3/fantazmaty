from core.translation_scope import frontend_scope
from workflow.catalog import active_stage_choices
from django.contrib.auth.decorators import login_required
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from core.pagination import paginate_items
from core.permissions import can_view_author_data, coordinator_required
from core.selectors.reports import (
    reviewer_activity_context,
    workflow_activity_context,
    workflow_inactivity_context,
)
from people.roles import EDITOR, PROOFREADER, VERIFIER
from texts.models import Review
from workflow.models import WorkflowRoleAssignment, WorkflowStage


PROOFREADER_STAGE_ROLES = {
    WorkflowStage.StageType.FIRST_PROOFREADING: (
        WorkflowRoleAssignment.Role.PROOFREADER_1
    ),
    WorkflowStage.StageType.SECOND_PROOFREADING: (
        WorkflowRoleAssignment.Role.PROOFREADER_2
    ),
    WorkflowStage.StageType.THIRD_PROOFREADING: (
        WorkflowRoleAssignment.Role.PROOFREADER_3
    ),
    WorkflowStage.StageType.FOURTH_PROOFREADING: (
        WorkflowRoleAssignment.Role.PROOFREADER_4
    ),
}

VERIFIER_STAGE_ROLES = {
    WorkflowStage.StageType.FIRST_VERIFICATION: (
        WorkflowRoleAssignment.Role.VERIFIER_1
    ),
    WorkflowStage.StageType.SECOND_VERIFICATION: (
        WorkflowRoleAssignment.Role.VERIFIER_2
    ),
    WorkflowStage.StageType.THIRD_VERIFICATION: (
        WorkflowRoleAssignment.Role.VERIFIER_3
    ),
}

ACTIVE_INACTIVITY_DAYS = 28
WAITING_INACTIVITY_DAYS = 7


# Selektory raportów odpowiadają za:
# - walidację filtrów, zakresów dat i sortowania;
# - dopasowanie przydziału do roli etapu i tego samego cyklu;
# - wykluczenie old_reviews ze wszystkich statystyk recenzji;
# - przygotowanie bezpiecznych danych do wyświetlenia.
#
# Dane autorów nie mogą trafiać do kontekstu koordynatora, również
# przez zagnieżdżone obiekty ORM. Wyszukiwanie po danych autora
# jest dostępne wyłącznie dla superusera.
#
# Filtry osób obejmują aktywnych członków zespołu. Historyczne wyniki
# nie powinny znikać wyłącznie wskutek późniejszej zmiany roli osoby.


def _render_report(
    request,
    *,
    template_name,
    report_context,
    rows_key,
):
    context = dict(report_context)
    rows = context.pop(rows_key)
    if template_name == 'core/workflow_inactivity.html':
        from core.table_sorting import DisplayTable, _get
        columns = {
            'Antologia': ('anthology', lambda row: _get(row, 'text.anthology.title')),
            'Tytuł': ('title', lambda row: _get(row, 'text.title')),
            'Etap': ('status', lambda row: _get(row, 'stage.get_stage_type_display')),
            'Rodzaj przestoju': ('inactivity_type', lambda row: row['inactivity_type']),
            'Od': ('since', lambda row: row['since']),
            'Liczba dni': ('days', lambda row: row['days']),
        }
        if can_view_author_data(request.user):
            columns['Autorzy'] = ('authors', lambda row: row['authors'])
        rows = DisplayTable(rows, columns)
    page_obj = paginate_items(request, rows)
    can_view_authors = can_view_author_data(request.user)

    context.update(
        {
            rows_key: page_obj,
            "page_obj": page_obj,
            "can_view_authors": can_view_authors,
            "can_view_author_data": can_view_authors,
        }
    )

    return render(request, template_name, context)


@never_cache
@login_required
@require_GET
@coordinator_required
def proofreader_activity(request):
    context = workflow_activity_context(
        user=request.user,
        params=request.GET,
        stage_roles=dict(PROOFREADER_STAGE_ROLES),
        people_role_name=PROOFREADER,
        people_context_name="proofreaders",
    )

    return _render_report(
        request,
        template_name="core/proofreader_activity.html",
        report_context=context,
        rows_key="activity_rows",
    )


@never_cache
@login_required
@require_GET
@coordinator_required
def verifier_activity(request):
    context = workflow_activity_context(
        user=request.user,
        params=request.GET,
        stage_roles=dict(VERIFIER_STAGE_ROLES),
        people_role_name=VERIFIER,
        people_context_name="verifiers",
    )

    return _render_report(
        request,
        template_name="core/verifier_activity.html",
        report_context=context,
        rows_key="activity_rows",
    )


@never_cache
@login_required
@require_GET
@coordinator_required
def reviewer_activity(request):
    # Selektor korzysta z ReviewAssignment, bez dawnych kolumn
    # reviewer_1...reviewer_6. Każdy przydział jest osobnym rekordem.
    context = dict(
        reviewer_activity_context(
            user=request.user,
            params=request.GET,
        )
    )
    context.setdefault("status_choices", Review.Status.choices)

    return _render_report(
        request,
        template_name="core/reviewer_activity.html",
        report_context=context,
        rows_key="activity_rows",
    )


@never_cache
@login_required
@require_GET
@coordinator_required
def workflow_inactivity(request):
    today = timezone.localdate()

    # Selektor uwzględnia wyłącznie bieżące cykle i pomija teksty
    # gotowe oraz wycofane. Przyszła data rozpoczęcia nie jest
    # przestojem aktywnego etapu. Brak wiarygodnej daty początku
    # oczekiwania nie może być zastępowany datą wymyśloną.
    context = dict(
        workflow_inactivity_context(
            user=request.user,
            params=request.GET,
            today=today,
            active_days=ACTIVE_INACTIVITY_DAYS,
            waiting_days=WAITING_INACTIVITY_DAYS,
        )
    )
    from core.selectors.reports import OVERDUE_REVIEW_DAYS, overdue_review_rows
    requested_mode = request.GET.get("mode", "all").strip()
    if requested_mode == "reviews":
        context["mode"] = "reviews"
    show_reviews = context.get("mode", "all") in ("all", "reviews")
    context.update(
        {
            "overdue_reviews": overdue_review_rows(today=today) if show_reviews else [],
            "show_review_section": show_reviews,
            "show_workflow_rows": context.get("mode") != "reviews",
            "overdue_review_days": OVERDUE_REVIEW_DAYS,
            "today": today,
            "stage_choices": active_stage_choices(),
            "active_inactivity_days": ACTIVE_INACTIVITY_DAYS,
            "waiting_inactivity_days": WAITING_INACTIVITY_DAYS,
        }
    )

    return _render_report(
        request,
        template_name="core/workflow_inactivity.html",
        report_context=context,
        rows_key="rows",
    )

@never_cache
@login_required
@require_GET
@coordinator_required
def editor_activity(request):
    stages = WorkflowStage.StageType
    from workflow.models import WorkflowRoleAssignment
    context = workflow_activity_context(
        user=request.user, params=request.GET,
        stage_roles={value: WorkflowRoleAssignment.Role.EDITOR for value in (
            stages.EDITING, stages.AUTHOR_EDITING, stages.EDITOR_CONTROL)},
        people_role_name=EDITOR, people_context_name="editors",
    )
    return _render_report(request, template_name="core/editor_activity.html",
                          report_context=context, rows_key="activity_rows")


@never_cache
@login_required
@require_GET
@coordinator_required
def last_activity(request):
    from datetime import timedelta
    from django.db.models import OuterRef, Subquery, Q, F, Value, CharField
    from core.models import UserActivity, WorkflowEvent
    from people.models import Person
    try:
        days = max(0, min(36500, int(request.GET.get('days', '28'))))
    except (ValueError, TypeError):
        days = 28
    mode = request.GET.get('mode', 'work')
    if mode not in {'work', 'login', 'visit'}:
        mode = 'work'
    from django.db.models import Exists
    from people.models import Vacation
    from people.role_ordering import ordered_team_roles
    roles = list(ordered_team_roles())
    # Kilka ról naraz (?role=1&role=2): osoba z co najmniej jedną z wybranych ról; nieznane wartości są pomijane.
    known = {str(item.pk) for item in roles}
    selected_roles = sorted({value for value in request.GET.getlist('role') if value in known}, key=int)
    on_leave = Vacation.objects.filter(person_id=OuterRef('pk')).active()
    people = Person.objects.active().annotate(on_leave=Exists(on_leave))
    if selected_roles:
        # Podzapytanie zamiast złączenia: osoba z kilkoma wybranymi rolami pojawia się raz.
        people = people.filter(pk__in=Person.objects.filter(roles__in=selected_roles).values('pk'))
    # Ostatnia wizyta: najnowszy wpis dziennika aktywności (każda strona CMS-u, najwyżej co 5 minut, i każdy formularz).
    visits = UserActivity.objects.filter(user_id=OuterRef('user_id')).order_by('-created_at', '-pk')
    if mode == 'login':
        people = people.annotate(last_activity_at=F('user__last_login'), last_action=Value('Logowanie', output_field=CharField()),
                                 last_visit_at=Subquery(visits.values('created_at')[:1]))
    elif mode == 'visit':
        people = people.annotate(last_activity_at=Subquery(visits.values('created_at')[:1]),
                                 last_action=Subquery(visits.values('action')[:1]),
                                 last_target=Subquery(visits.values('target')[:1]))
    else:
        history = frontend_scope(WorkflowEvent.objects).filter(actor_id=OuterRef('user_id'), personal_work=True).order_by('-created_at', '-pk')
        people = people.annotate(last_activity_at=Subquery(history.values('created_at')[:1]),
                                 last_action=Subquery(history.values('personal_work_description')[:1]))
    if days:
        people = people.filter(Q(last_activity_at__lte=timezone.now()-timedelta(days=days)) | Q(last_activity_at__isnull=True))
    people = people.order_by(F('last_activity_at').asc(nulls_first=True), 'last_name', 'first_name', 'pk')
    page = paginate_items(request, people)
    return render(request, 'core/last_activity.html', {'people': page, 'page_obj': page, 'days': days, 'mode': mode,
                                                       'roles': roles, 'selected_roles': selected_roles})
