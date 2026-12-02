from core.translation_scope import frontend_scope, non_abandoned
from django.contrib.auth.decorators import login_required
from django.shortcuts import render
from django.http import JsonResponse
from django.template.loader import render_to_string
from django.urls import reverse
from django.core.paginator import Paginator
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from core.forms import GlobalSearchForm
from people import roles
from core.permissions import (
    can_view_author_data,
    coordinates_everything,
    has_role,
    is_coordinator,
    team_member_required,
)
from core.selectors.people import user_leave_information
from core.selectors.reviews import reviewer_workload
from core.selectors.texts import user_workflow_summary
from texts.models import Review


@never_cache
@login_required
@require_GET
@team_member_required
def home(request):
    today = timezone.localdate()
    from core.selectors.recruitment import pending_by_role
    coordinator = is_coordinator(request.user)
    from core.permissions import is_reviewer_only
    reviewer_only = is_reviewer_only(request.user)
    workflow_summary = {"active_stages": [], "reserved_assignments": [],
                        "active_stage_count": 0, "reserved_assignment_count": 0}
    review_reading, review_reserved = [], []
    if reviewer_only:
        reading, reserved = _review_tasks(request.user)
        workflow_summary["active_stage_count"] = reading.count()
        workflow_summary["reserved_assignment_count"] = reserved.count()
        review_reading, review_reserved = list(reading[:6]), list(reserved[:6])
    else:
        workflow_summary = user_workflow_summary(request.user, today=today, limit=6)

    pending_reviews = _pending_reviews(request.user)
    overdue = _overdue_work(request.user, today) if coordinator else None
    post_layout_active, post_layout_reserved = _post_layout_tasks(request.user)
    return render(
        request,
        "core/home.html",
        {
            "pending_reviews": list(pending_reviews[:6]),
            "pending_review_count": pending_reviews.count(),
            "now": timezone.localtime(),
            "reviewer_only": reviewer_only,
            "review_reading": review_reading,
            "review_reserved": review_reserved,
            "active_stages": workflow_summary["active_stages"],
            "reserved_assignments": workflow_summary["reserved_assignments"],
            "active_stage_count": workflow_summary["active_stage_count"],
            "reserved_assignment_count": (
                workflow_summary["reserved_assignment_count"]
            ),
            # Korekta poskładowa w tych samych licznikach i listach: „W trakcie” – w toku, „Przydzielony” – rezerwacja.
            "post_layout_active": post_layout_active,
            "post_layout_reserved": post_layout_reserved,
            "active_total_count": workflow_summary["active_stage_count"] + len(post_layout_active),
            "reserved_total_count": workflow_summary["reserved_assignment_count"] + len(post_layout_reserved),
            "reviewer_load": reviewer_workload(request.user),
            "leave_information": user_leave_information(request.user),
            "search_form": GlobalSearchForm(user=request.user),
            "can_view_authors": can_view_author_data(request.user),
            "today": today,
            "dashboard_coordinator": coordinator,
            "overdue": overdue,
            "pending_recruitment": pending_by_role() if coordinator else [],
            "pending_publication_reviews": (
                frontend_scope(Review.objects).accessible_to(request.user).filter(status=Review.Status.ACCEPTED,
                    author_notified_at__isnull=False, copied_text__isnull=True, publication_detached=False)
                    .exclude(anthology__status='ready')
                    .select_related('anthology', 'author').prefetch_related('coauthors').order_by('author_notified_at', 'pk')
                if request.user.is_superuser else []
            ),
            "pending_notification_count": frontend_scope(Review.objects).awaiting_notification().count() if request.user.is_superuser else 0,
        },
    )


def _post_layout_tasks(user):
    """Własne przydziały korekty poskładowej: (w trakcie, przydzielone); zakończone, usunięte i historyczne pomijamy.

    Jedno zapytanie; przydziałów jest kilka, więc listy na Pulpicie pokazują je w całości (bez „Pokaż kolejne”)."""
    from core.models import PostLayoutAssignment
    Status = PostLayoutAssignment.Status
    rows = list(PostLayoutAssignment.objects.present().filter(
        proofreader=user, historical=False, status__in=(Status.IN_PROGRESS, Status.ASSIGNED))
        .select_related("anthology").order_by("assigned_start", "pk"))
    return ([row for row in rows if row.status == Status.IN_PROGRESS],
            [row for row in rows if row.status == Status.ASSIGNED])


OVERDUE_VISIBLE = 3  # widoczne od razu; reszta do OVERDUE_ON_DASHBOARD po rozwinięciu
OVERDUE_ON_DASHBOARD = 10

# Zakres obowiązków koordynatora działu: które etapy widzi w belce zaległości (rola → etapy, nazwa zakresu).
OVERDUE_SCOPES = {
    roles.EDITING_COORDINATOR: (("ready_for_editing", "editing", "author_editing", "editing_control", "editor_control"),
                             "redakcja"),
    roles.VERIFICATION_COORDINATOR: (("first_verification", "second_verification", "third_verification",
                                 "coordinator_control"), "weryfikacja"),
    roles.PROOFREADING_COORDINATOR: (("first_proofreading", "second_proofreading", "third_proofreading", "fourth_proofreading"),
                            "korekta"),
}


def overdue_scope(user):
    """(etapy do pokazania albo None = wszystkie, czy pokazać recenzje, etykieta zakresu) wg ról koordynatora."""
    if coordinates_everything(user):
        return None, True, ""
    stages, labels = [], []
    for role, (role_stages, label) in OVERDUE_SCOPES.items():
        if has_role(user, role):
            stages.extend(role_stages)
            labels.append(label)
    reviews = has_role(user, roles.REVIEW_COORDINATOR)
    if reviews:
        labels.append("recenzje")
    return stages, reviews, ", ".join(labels)


def _overdue_work(user, today):
    """Belka koordynatora: najdłużej zalegające etapy (jak w raporcie „Przestoje”) i recenzje bez opinii,
    ograniczone do zakresu obowiązków koordynatora (koordynator redakcji widzi zaległe redakcje itd.)."""
    from django.http import QueryDict
    from core.selectors.reports import inactivity_overview, overdue_review_count
    from core.views.reports import ACTIVE_INACTIVITY_DAYS, WAITING_INACTIVITY_DAYS
    stages, reviews, scope_label = overdue_scope(user)
    params = QueryDict(mutable=True)
    if stages is not None:
        params.setlist("stage", stages)
    # Tylko wiersze pokazywane na pulpicie i liczba wszystkich – reszta jest w raporcie „Przestoje”.
    rows, count = ([], 0) if stages == [] else inactivity_overview(
        user=user, params=params, today=today, active_days=ACTIVE_INACTIVITY_DAYS,
        waiting_days=WAITING_INACTIVITY_DAYS, limit=OVERDUE_ON_DASHBOARD)
    return {
        "scope_label": scope_label,
        "stage_params": params.urlencode(),
        "rows": rows[:OVERDUE_VISIBLE],
        "extra_rows": rows[OVERDUE_VISIBLE:OVERDUE_ON_DASHBOARD],
        "count": count,
        "more": max(0, count - OVERDUE_ON_DASHBOARD),
        "active_days": ACTIVE_INACTIVITY_DAYS,
        "waiting_days": WAITING_INACTIVITY_DAYS,
        "review_count": overdue_review_count(today=today) if reviews else 0,
    }


def _pending_reviews(user):
    reading, reserved = _review_tasks(user)
    return (reading | reserved).distinct()


def _review_tasks(user):
    from texts.models import ReviewAssignment
    rows = frontend_scope(ReviewAssignment.objects).filter(user=user, review__is_hidden=False,
        review__old_reviews=False, review__status__in=("new", "in_review", "to_decide")).select_related(
            "review__anthology").order_by("assigned_at", "pk")
    return rows.filter(opinion="reading"), rows.filter(opinion="")


@never_cache
@login_required
@require_GET
@team_member_required
def dashboard_tasks(request):
    from core.permissions import is_reviewer_only
    from workflow.read_queries import dashboard_querysets
    kind = request.GET.get("kind", "active")
    if kind not in {"active", "reserved", "reviews"}:
        return JsonResponse({"error": "Nieprawidłowy rodzaj zadań."}, status=400)
    reviewer = is_reviewer_only(request.user)
    if kind == "reviews":
        active = reserved = _pending_reviews(request.user)
        reviewer = True
    elif reviewer:
        active, reserved = _review_tasks(request.user)
    else:
        active, reserved = dashboard_querysets(request.user, timezone.localdate())
        active, reserved = non_abandoned(active), non_abandoned(reserved)
        active = active.select_related("text__anthology")
        reserved = reserved.select_related("text__anthology")
    rows = active if kind == "active" else reserved
    page = Paginator(rows, 6).get_page(request.GET.get("page", "1"))
    template = "core/includes/dashboard_review_items.html" if reviewer else "core/includes/dashboard_work_items.html"
    html = render_to_string(template, {"rows": page, "kind": kind}, request=request)
    next_url = (reverse("core:dashboard_tasks") + f"?kind={kind}&page={page.next_page_number()}") if page.has_next() else None
    return JsonResponse({"html": html, "next_url": next_url})
