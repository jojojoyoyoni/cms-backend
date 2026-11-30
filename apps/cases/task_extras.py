"""Task comments, bulk actions, and activity feed endpoints."""
from __future__ import annotations

from django.contrib.auth import get_user_model
from django.core.exceptions import FieldDoesNotExist
from django.db.models import Q
from django.utils import timezone
from rest_framework import status
from rest_framework.generics import get_object_or_404
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from .escalation import _notify_users
from .models import Task, TaskComment

User = get_user_model()


def _forbidden():
    return Response({"detail": "Not allowed for your role."}, status=status.HTTP_403_FORBIDDEN)


def _user_name(u):
    if u is None:
        return None
    return u.get_full_name() or u.username


# ─────────────────────────────────────────────────────────────────────
# Task Comments — list + create
# ─────────────────────────────────────────────────────────────────────
class TaskCommentListCreateView(APIView):
    """GET/POST /api/tasks/<task_id>/comments/"""
    permission_classes = [IsAuthenticated]

    def get(self, request, task_id):
        task = get_object_or_404(Task, pk=task_id)
        comments = task.comments.select_related("author").all()
        return Response([
            {
                "id": c.id,
                "author": _user_name(c.author),
                "content": c.content,
                "created_at": c.created_at,
            }
            for c in comments
        ])

    def post(self, request, task_id):
        task = get_object_or_404(Task, pk=task_id)
        content = (request.data.get("content") or "").strip()
        if not content:
            return Response(
                {"detail": "content is required"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        comment = TaskComment.objects.create(
            task=task, author=request.user, content=content,
        )
        # Notify the assignee if it's not the commenter
        if task.assigned_to and task.assigned_to_id != request.user.id:
            try:
                _notify_users(
                    [task.assigned_to],
                    f"💬 New comment on: {task.title}",
                    f"{_user_name(request.user)}: {content[:120]}",
                    case_id=getattr(task, "case_id", None),
                )
            except Exception:
                pass  # notification failure shouldn't block the comment
        return Response(
            {
                "id": comment.id,
                "author": _user_name(request.user),
                "content": comment.content,
                "created_at": comment.created_at,
            },
            status=status.HTTP_201_CREATED,
        )


# ─────────────────────────────────────────────────────────────────────
# Bulk Actions — change status or assign multiple tasks at once
# ─────────────────────────────────────────────────────────────────────
class TaskBulkActionView(APIView):
    """POST /api/tasks/bulk/
    body: {task_ids: [1,2,3], action: 'status'|'assign', value: str}
    """
    permission_classes = [IsAuthenticated]

    def post(self, request):
        u = request.user
        if u.role not in ("TEAM_LEADER", "ORG_ADMIN", "HIGHER_OFFICIAL"):
            return _forbidden()

        task_ids = request.data.get("task_ids", [])
        action = request.data.get("action")
        value = request.data.get("value")

        if not task_ids or not action or value is None:
            return Response(
                {"detail": "task_ids, action, and value are required"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        qs = Task.objects.filter(id__in=task_ids)

        if action == "status":
            valid = ("TO_DO", "IN_PROGRESS", "DONE", "BLOCKED")
            if value not in valid:
                return Response(
                    {"detail": f"status must be one of {valid}"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            update_kwargs = {"status": value}
            if value == "DONE":
                update_kwargs["completed_at"] = timezone.now()
            else:
                update_kwargs["completed_at"] = None
            updated = qs.update(**update_kwargs)

        elif action == "assign":
            try:
                target_user = User.objects.get(pk=int(value), is_active=True)
            except (User.DoesNotExist, ValueError, TypeError):
                return Response(
                    {"detail": "Invalid user ID"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            updated = qs.update(assigned_to=target_user)

        else:
            return Response(
                {"detail": "action must be 'status' or 'assign'"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        return Response({"updated": updated, "action": action, "value": value})


# ─────────────────────────────────────────────────────────────────────
# Activity Feed — recent comments + task updates for the user's scope
# ─────────────────────────────────────────────────────────────────────
class TaskActivityFeedView(APIView):
    """GET /api/tasks/activity/ — recent task activity (comments + updates)."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        u = request.user
        if u.role == "SUPERADMIN":
            return Response([])

        # Scope tasks to the user's visibility
        tasks = Task.objects.all()
        if u.role in ("ORG_ADMIN", "HIGHER_OFFICIAL"):
            tasks = tasks.filter(case__organization_id=u.organization_id)
        elif u.role == "TEAM_LEADER":
            tasks = tasks.filter(
                Q(case__department_id=getattr(u, "department_id", None))
                | Q(assigned_to=u)
                | Q(created_by=u)
            )
        else:  # ANALYST
            tasks = tasks.filter(Q(assigned_to=u) | Q(created_by=u))

        feed = []

        # Recent comments
        comments = (
            TaskComment.objects.filter(task__in=tasks)
            .select_related("author", "task")
            .order_by("-created_at")[:10]
        )
        for c in comments:
            feed.append({
                "type": "comment",
                "task_id": c.task_id,
                "task_title": c.task.title,
                "author": _user_name(c.author),
                "content": c.content[:120],
                "timestamp": c.created_at.isoformat(),
            })

        # Recently updated tasks (if the field exists)
        try:
            Task._meta.get_field("updated_at")
            recent = (
                tasks.select_related("assigned_to")
                .order_by("-updated_at")[:10]
            )
            for t in recent:
                feed.append({
                    "type": "update",
                    "task_id": t.id,
                    "task_title": t.title,
                    "status": t.status,
                    "assigned_to": _user_name(t.assigned_to),
                    "timestamp": t.updated_at.isoformat(),
                })
        except FieldDoesNotExist:
            pass  # no updated_at field — feed shows comments only

        # Sort by timestamp descending, take top 15
        feed.sort(key=lambda x: x["timestamp"], reverse=True)
        return Response(feed[:15])