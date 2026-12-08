from django.urls import path

from psa import views

urlpatterns = [
    path("status/", views.psa_status, name="psa-status"),
    path("configure/", views.psa_configure, name="psa-configure"),
    path("update/", views.psa_update, name="psa-update"),
    path("disconnect/", views.psa_disconnect, name="psa-disconnect"),
    path("companies/", views.psa_search_companies, name="psa-search-companies"),
    path("map/company/", views.psa_map_company, name="psa-map-company"),
    path("map/status/", views.psa_map_status, name="psa-map-status"),
    path("sync-logs/", views.psa_sync_logs, name="psa-sync-logs"),
    path(
        "webhooks/<str:provider>/",
        views.psa_inbound_webhook,
        name="psa-inbound-webhook",
    ),
]
