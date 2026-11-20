"""Executive dashboard endpoint — org-wide metrics for Higher Officials / Org Admins."""
from __future__ import annotations

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import Case, CaseEscalation, CaseTransfer
from . import sla as sla_mod

User = get_user_model()

# Derive Department/Organization model classes from Case's own FKs
DeptModel = Case._meta.get_field("department").remote_field.model
OrgModel = Case._meta.get_field("organization").remote_field.model


class ExecutiveDashboardView(APIView):
    """GET /api/dashboard/executive/ — org-wide KPIs, dept comparison, trends."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        u = request.user
        if u.role not in ("HIGHER_OFFICIAL", "ORG_ADMIN"):
            return Response(
                {"detail": "Not allowed for your role."},
                status=status.HTTP_403_FORBIDDEN,
            )

        org_id = u.organization_id
        if not org_id:
            return Response({})

        # ── base querysets ──────────────────────────────────────────────
        org_cases = Case.objects.filter(organization_id=org_id)
        if sla_mod.HAS_IS_DELETED:
            org_cases = org_cases.filter(is_deleted=False)

        open_cases = org_cases.exclude(status__in=sla_mod.CLOSED_STATUSES)
        closed_cases = org_cases.filter(status__in=sla_mod.CLOSED_STATUSES)

        # ── KPIs ────────────────────────────────────────────────────────
        total_open = open_cases.count()
        total_closed = closed_cases.count()

        org_escalations = CaseEscalation.objects.filter(
            status=CaseEscalation.Status.OPEN,
            case__organization_id=org_id,
        )
        open_escalations = org_escalations.count()
        breached_cases = org_escalations.values("case_id").distinct().count()
        total_cases = total_open + total_closed
        compliance_pct = round(
            100 * (total_cases - breached_cases) / total_cases, 1
        ) if total_cases else 100.0

        pending_transfers = CaseTransfer.objects.filter(
            status=CaseTransfer.Status.PENDING,
            target_organization_id=org_id,
        ).count()

        # ── department comparison ───────────────────────────────────────
        departments = []
        for dept in DeptModel.objects.filter(organization_id=org_id):
            dept_open = open_cases.filter(department_id=dept.id).count()
            dept_closed = closed_cases.filter(department_id=dept.id).count()
            dept_esc = org_escalations.filter(case__department_id=dept.id).values(
                "case_id"
            ).distinct().count()
            dept_total = dept_open + dept_closed
            dept_compliance = round(
                100 * (dept_total - dept_esc) / dept_total, 1
            ) if dept_total else 100.0
            analysts = User.objects.filter(
                department_id=dept.id, role="ANALYST", is_active=True
            ).count()
            departments.append({
                "id": dept.id,
                "name": dept.name,
                "open_cases": dept_open,
                "closed_cases": dept_closed,
                "sla_compliance_pct": dept_compliance,
                "open_escalations": dept_esc,
                "analysts_count": analysts,
            })

        # ── closure trend (last 7 days) ─────────────────────────────────
        has_closed_at = sla_mod.HAS_CLOSED_AT
        trend = []
        today = timezone.now().date()
        for i in range(6, -1, -1):
            day = today - timedelta(days=i)
            qs = closed_cases.filter(updated_at__date=day)
            if has_closed_at:
                qs = closed_cases.filter(closed_at__date=day)
            trend.append({"date": day.isoformat(), "closed": qs.count()})

        # ── top breached cases ──────────────────────────────────────────
        top_breached = []
        for esc in org_escalations.order_by("-level", "-created_at")[:5]:
            top_breached.append({
                "id": esc.case_id,
                "case_number": esc.case.case_number,
                "title": esc.case.title,
                "priority": esc.case.priority,
                "escalation_level": esc.level,
            })

        # ── transfer metrics ────────────────────────────────────────────
        transfer_received = CaseTransfer.objects.filter(
            status=CaseTransfer.Status.COMPLETED,
            target_organization_id=org_id,
        ).count()
        transfer_sent = CaseTransfer.objects.filter(
            status=CaseTransfer.Status.COMPLETED,
            source_organization_id=org_id,
        ).count()

        return Response({
            "kpi": {
                "total_open_cases": total_open,
                "total_closed_cases": total_closed,
                "sla_compliance_pct": compliance_pct,
                "open_escalations": open_escalations,
                "pending_transfers": pending_transfers,
                "departments_count": len(departments),
            },
            "departments": departments,
            "closure_trend": trend,
            "top_breached_cases": top_breached,
            "transfer_metrics": {
                "received": transfer_received,
                "sent": transfer_sent,
                "pending": pending_transfers,
            },
        })