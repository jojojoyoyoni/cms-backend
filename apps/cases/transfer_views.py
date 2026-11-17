"""Case transfer endpoints: request / approve / reject / list / pending."""
from __future__ import annotations
from django.contrib.auth import get_user_model
from django.db.models import Q
from django.utils import timezone
from rest_framework import status
from rest_framework.generics import get_object_or_404
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import Case, CaseTransfer
from .escalation import _notify_users, auto_resolve_for_case

User = get_user_model()

# Resolve Department/Organization model classes from CaseTransfer's own FKs
# (robust to wherever those models actually live in your project)
DeptModel = CaseTransfer._meta.get_field("target_department").remote_field.model
OrgModel = CaseTransfer._meta.get_field("target_organization").remote_field.model


def _forbidden():
    return Response({"detail": "Not allowed for your role."}, status=status.HTTP_403_FORBIDDEN)


def _same_org(user, case) -> bool:
    return user.organization_id is not None and user.organization_id == case.organization_id


def _dept_leader_ids_for(dept) -> list[int]:
    """Best-effort: works with team_leader/leader FKs or membership through-models."""
    if dept is None:
        return []
    for attr in ("team_leader", "leader", "head"):
        u = getattr(dept, attr, None)
        if u is not None and getattr(u, "pk", None):
            return [u.pk]
    for attr in ("memberships", "department_memberships"):
        mgr = getattr(dept, attr, None)
        if mgr is not None:
            try:
                return [m.user_id for m in mgr.all()
                        if str(getattr(m, "role", "")).upper()
                        in ("TEAM_LEADER", "TEAM_LEAD", "LEADER", "MANAGER")]
            except Exception:
                pass
    return []


def _approver_ids(transfer: CaseTransfer) -> list[int]:
    """Who can approve this transfer."""
    ids = set()
    if transfer.transfer_type == "DEPARTMENT":
        ids.update(_dept_leader_ids_for(transfer.target_department))
        ids.update(User.objects.filter(
            organization_id=transfer.target_organization_id,
            role__in=["ORG_ADMIN", "HIGHER_OFFICIAL"], is_active=True,
        ).values_list("id", flat=True))
    else:  # ORGANIZATION
        ids.update(User.objects.filter(
            organization_id=transfer.target_organization_id,
            role__in=["ORG_ADMIN", "HIGHER_OFFICIAL"], is_active=True,
        ).values_list("id", flat=True))
    return list(ids)


def _name(o):
    return getattr(o, "name", None) if o else None


def _case_brief(case):
    return {
        "id": case.id,
        "case_number": case.case_number,
        "title": case.title,
        "status": case.status,
        "priority": case.priority,
        "department": _name(getattr(case, "department", None)),
        "organization": _name(getattr(case, "organization", None)),
    }


def _transfer_dict(t: CaseTransfer) -> dict:
    return {
        "id": t.id,
        "transfer_type": t.transfer_type,
        "status": t.status,
        "case": _case_brief(t.case),
        "source_organization": _name(t.source_organization),
        "target_organization": _name(t.target_organization),
        "source_department": _name(t.source_department),
        "target_department": _name(t.target_department),
        "initiated_by": getattr(t.initiated_by, "get_full_name", lambda: None)() or getattr(t.initiated_by, "username", None),
        "approved_by": getattr(t.approved_by, "get_full_name", lambda: None)() or getattr(t.approved_by, "username", None),
        "reason": t.reason,
        "rejection_reason": t.rejection_reason,
        "created_at": t.created_at,
        "decided_at": t.decided_at,
        "completed_at": t.completed_at,
        "can_approve": False,  # set per-request in list/pending views
    }


# ─────────────────────────────────────────────────────────────────────
class CaseRequestTransferView(APIView):
    """POST /api/cases/<id>/request_transfer/
    body: {transfer_type, target_department?, target_organization?, reason}
    """
    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        case = get_object_or_404(Case, pk=pk)
        u = request.user
      
        if u.role in ("SUPERADMIN", "ANALYST") or not _same_org(u, case) :
            return _forbidden()

        transfer_type = (request.data.get("transfer_type") or "DEPARTMENT").upper()
        if transfer_type not in ("DEPARTMENT", "ORGANIZATION"):
            return Response({"detail": "transfer_type must be DEPARTMENT or ORGANIZATION"},
                            status=status.HTTP_400_BAD_REQUEST)

        if transfer_type == "DEPARTMENT":
            if u.role not in ("TEAM_LEADER", "ORG_ADMIN", "HIGHER_OFFICIAL"):
                return _forbidden()
        else:
            if u.role not in ("ORG_ADMIN", "HIGHER_OFFICIAL"):
                return _forbidden()

        reason = (request.data.get("reason") or "").strip()
        if not reason:
            return Response({"detail": "reason is required"}, status=status.HTTP_400_BAD_REQUEST)

        src_org = case.organization
        src_dept = getattr(case, "department", None)

        if CaseTransfer.objects.filter(case=case, status=CaseTransfer.Status.PENDING).exists():
            return Response({"detail": "Case already has a pending transfer. Resolve it first."},
                            status=status.HTTP_400_BAD_REQUEST)

        if transfer_type == "DEPARTMENT":
            target_dept_id = request.data.get("target_department")
            if not target_dept_id:
                return Response({"detail": "target_department is required for DEPARTMENT transfer"},
                                status=status.HTTP_400_BAD_REQUEST)
            target_dept = get_object_or_404(DeptModel, pk=target_dept_id)
            if getattr(target_dept, "organization_id", None) != src_org.pk:
                return Response({"detail": "target department must be in the same organization"},
                                status=status.HTTP_400_BAD_REQUEST)
            if src_dept and target_dept.pk == src_dept.pk:
                return Response({"detail": "target department is the same as source"},
                                status=status.HTTP_400_BAD_REQUEST)
            target_org = src_org
        else:  # ORGANIZATION
            target_org_id = request.data.get("target_organization")
            if not target_org_id:
                return Response({"detail": "target_organization is required for ORGANIZATION transfer"},
                                status=status.HTTP_400_BAD_REQUEST)
            target_org = get_object_or_404(OrgModel, pk=target_org_id)
            if target_org.pk == src_org.pk:
                return Response({"detail": "target organization is the same as source"},
                                status=status.HTTP_400_BAD_REQUEST)
            target_dept_id = request.data.get("target_department")  # optional
            target_dept = get_object_or_404(DeptModel, pk=target_dept_id) if target_dept_id else None
            if target_dept and getattr(target_dept, "organization_id", None) != target_org.pk:
                return Response({"detail": "target department must belong to target organization"},
                                status=status.HTTP_400_BAD_REQUEST)

        transfer = CaseTransfer.objects.create(
            case=case,
            transfer_type=transfer_type,
            status=CaseTransfer.Status.PENDING,
            source_organization=src_org,
            target_organization=target_org,
            source_department=src_dept,
            target_department=target_dept,
            initiated_by=u,
            reason=reason,
        )

        # notify approvers
        approver_ids = _approver_ids(transfer)
        if approver_ids:
            _notify_users(
                User.objects.filter(id__in=approver_ids),
                f"📥 Transfer request: {case.case_number}",
                f"{u.get_full_name() or u.username} requested to transfer this case to "
                f"{_name(target_dept) or _name(target_org)}. Reason: {reason}",
                case_id=case.id, 
            )

        return Response(_transfer_dict(transfer), status=status.HTTP_201_CREATED)

class TransferTargetsView(APIView):
    """GET /api/cases/transfers/targets/ — departments + organizations available for transfer."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        u = request.user
        if u.role in ("SUPERADMIN", "ANALYST"):
            return Response({"departments": [], "organizations": []})
        # Departments in the user's org only
        depts = list(DeptModel.objects.filter(
            organization_id=u.organization_id
        ).values("id", "name"))

        # Organizations except current — only OA / HO can do org transfers
        orgs = []
        if u.role in ("ORG_ADMIN", "HIGHER_OFFICIAL"):
            orgs = list(OrgModel.objects.exclude(
                id=u.organization_id
            ).values("id", "name"))

        return Response({"departments": depts, "organizations": orgs})
# ─────────────────────────────────────────────────────────────────────
class TransferApproveView(APIView):
    """POST /api/cases/transfers/<id>/approve/"""
    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        transfer = get_object_or_404(CaseTransfer, pk=pk)
        u = request.user
        if u.role in ("SUPERADMIN", "ANAlYST"):
            return _forbidden()
        if transfer.status != CaseTransfer.Status.PENDING:
            return Response({"detail": f"Transfer is {transfer.status}, cannot approve."},
                            status=status.HTTP_400_BAD_REQUEST)
        if u.id not in _approver_ids(transfer):
            return _forbidden()

        case = transfer.case
        if transfer.transfer_type == "DEPARTMENT":
            case.department = transfer.target_department
        else:  # ORGANIZATION
            case.organization = transfer.target_organization
            case.department = transfer.target_department
        case.assigned_to = None  # clear — target side reassigns
        case.save()

        # auto-resolve any open escalations (fresh start for the new owner)
        auto_resolve_for_case(
            case,
            note=f"Auto-resolved: case transferred to {_name(transfer.target_department) or _name(transfer.target_organization)}",
        )

        transfer.status = CaseTransfer.Status.COMPLETED
        transfer.approved_by = u
        transfer.decided_at = timezone.now()
        transfer.completed_at = timezone.now()
        transfer.save()

        # --- existing: notify initiator ---
        if transfer.initiated_by:
            _notify_users(
                [transfer.initiated_by],
                f"✅ Transfer approved: {case.case_number}",
                f"Approved by {u.get_full_name() or u.username}. Case is now in "
                f"{_name(transfer.target_department) or _name(transfer.target_organization)}.",
                case_id=case.id, 
            )

         # notify the receiving side (target dept TL + target org admins) ---
        receiver_ids = set(_approver_ids(transfer))
        receiver_ids.discard(u.id)  # don't notify the approver — they just approved it
        if receiver_ids:
            side = "department" if transfer.transfer_type == "DEPARTMENT" else "organization"
            _notify_users(
                User.objects.filter(id__in=receiver_ids, is_active=True),
                f"📥 Case received: {case.case_number}",
                f"A case has been transferred to your {side}. "
                f"From: {_name(transfer.source_department) or _name(transfer.source_organization)}. "
                f"Now in: {_name(transfer.target_department) or _name(transfer.target_organization)}. "
                f"Please review and assign.",
            )


        return Response(_transfer_dict(transfer))


# ─────────────────────────────────────────────────────────────────────
class TransferRejectView(APIView):
    """POST /api/cases/transfers/<id>/reject/  body: {reason}"""
    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        transfer = get_object_or_404(CaseTransfer, pk=pk)
        u = request.user
        if u.role in ("SUPERADMIN", "ANAlYST"):
            return _forbidden()
        if transfer.status != CaseTransfer.Status.PENDING:
            return Response({"detail": f"Transfer is {transfer.status}, cannot reject."},
                            status=status.HTTP_400_BAD_REQUEST)
        if u.id not in _approver_ids(transfer):
            return _forbidden()

        transfer.status = CaseTransfer.Status.REJECTED
        transfer.approved_by = u
        transfer.decided_at = timezone.now()
        transfer.rejection_reason = request.data.get("reason", "")
        transfer.save()

        if transfer.initiated_by:
            _notify_users(
                [transfer.initiated_by],
                f"❌ Transfer rejected: {transfer.case.case_number}",
                f"Rejected by {u.get_full_name() or u.username}. "
                f"Reason: {transfer.rejection_reason or 'not provided'}",
                case_id=transfer.case_id, 
            )

        return Response(_transfer_dict(transfer))


class TransferListView(APIView):
    """GET /api/cases/transfers/?status=PENDING&type=DEPARTMENT&case=<id>&direction=received|sent|rejected"""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        u = request.user
        if u.role in ("SUPERADMIN", "ANAlYST"):
            return Response([])

        qs = CaseTransfer.objects.select_related(
            "case", "source_organization", "target_organization",
            "source_department", "target_department",
        ).filter(
            Q(source_organization_id=u.organization_id) |
            Q(target_organization_id=u.organization_id)
        )

        if u.role == "TEAM_LEADER":
            qs = qs.filter(
                Q(source_department_id=getattr(u, "department_id", None)) |
                Q(target_department_id=getattr(u, "department_id", None)) |
                Q(initiated_by=u)
            )
        elif u.role == "ANALYST":
            qs = qs.filter(Q(initiated_by=u) | Q(case__assigned_to=u) | Q(case__created_by=u))

        # optional filters
        st = request.query_params.get("status")
        if st:
            qs = qs.filter(status=st)
        tt = request.query_params.get("type")
        if tt:
            qs = qs.filter(transfer_type=tt)
        case_id = request.query_params.get("case")
        if case_id:
            qs = qs.filter(case_id=case_id)

        # direction filter (Received / Sent / Rejected tabs)
        direction = request.query_params.get("direction")
        if direction == "received":
            qs = qs.filter(target_organization_id=u.organization_id)
        elif direction == "sent":
            qs = qs.filter(source_organization_id=u.organization_id)
        elif direction == "rejected":
            qs = qs.filter(status=CaseTransfer.Status.REJECTED)

        out = []
        for t in qs[:100]:
            d = _transfer_dict(t)
            d["can_approve"] = (
                t.status == CaseTransfer.Status.PENDING
                and u.id in _approver_ids(t)
            )
            out.append(d)
        return Response(out)


# ─────────────────────────────────────────────────────────────────────
class TransferPendingView(APIView):
    """GET /api/cases/transfers/pending/ — transfers awaiting MY approval."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        u = request.user
        if u.role in ("SUPERADMIN", "ANAlYST"):
            return Response([])
        qs = CaseTransfer.objects.filter(status=CaseTransfer.Status.PENDING).select_related(
            "case", "source_organization", "target_organization",
            "source_department", "target_department",
        )
        out = []
        for t in qs:
            if u.id in _approver_ids(t):
                d = _transfer_dict(t)
                d["can_approve"] = True
                out.append(d)
        return Response(out[:50])