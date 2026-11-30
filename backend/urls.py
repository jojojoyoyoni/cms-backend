from django.contrib import admin
from django.conf import settings
from django.urls import path, include
from rest_framework_simplejwt.views import TokenObtainPairView, TokenRefreshView
from django.conf.urls.static import static
from apps.cases.sla_views import (CaseEscalateView, CaseSlaView,
                                  EscalationListView, EscalationResolveView,
                                  EscalationSummaryView, SlaPolicyListCreateView)

from apps.cases.transfer_views import (CaseRequestTransferView, TransferApproveView,
                                       TransferListView, TransferPendingView,
                                       TransferRejectView, TransferTargetsView)
from apps.cases.dashboard_views import ExecutiveDashboardView

from apps.cases.task_extras import (TaskActivityFeedView, TaskBulkActionView,
                                     TaskCommentListCreateView)



urlpatterns = [
    path('admin/', admin.site.urls),
    
    # JWT Auth
    path('api/auth/login/', TokenObtainPairView.as_view(), name='token_obtain_pair'),
    path('api/auth/refresh/', TokenRefreshView.as_view(), name='token_refresh'),
    
    # App Routes
    path('api/users/', include('apps.users.urls')),
    path('api/cases/', include('apps.cases.urls')),
    path('api/audits/', include('apps.audits.urls')),
    path('api/reports/', include('apps.reports.urls')),
    path('api/notifications/', include('apps.notifications.urls')),

    path("api/tasks/<int:task_id>/comments/", TaskCommentListCreateView.as_view()),
    path("api/tasks/bulk/", TaskBulkActionView.as_view()),
    path("api/tasks/activity/", TaskActivityFeedView.as_view()),

    path("api/dashboard/executive/", ExecutiveDashboardView.as_view()),


    path("api/cases/<int:pk>/sla/", CaseSlaView.as_view()),
    path("api/cases/<int:pk>/escalate/", CaseEscalateView.as_view()),
    path("api/sla-policies/", SlaPolicyListCreateView.as_view()),
    path("api/escalations/summary/", EscalationSummaryView.as_view()),
    path("api/escalations/<int:pk>/resolve/", EscalationResolveView.as_view()),
    path("api/escalations/", EscalationListView.as_view()),

    path("api/cases/<int:pk>/request_transfer/", CaseRequestTransferView.as_view()),
    path("api/cases/transfers/targets/", TransferTargetsView.as_view()),
    path("api/cases/transfers/pending/", TransferPendingView.as_view()),
    path("api/cases/transfers/<int:pk>/approve/", TransferApproveView.as_view()),
    path("api/cases/transfers/<int:pk>/reject/", TransferRejectView.as_view()),
    path("api/cases/transfers/", TransferListView.as_view()),
    
    # Placeholder routes for apps we will build next
    # path('api/audits/', include('apps.audits.urls')),
    # path('api/notifications/', include('apps.notifications.urls')),
    # path('api/reports/', include('apps.reports.urls')),
]+ static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)