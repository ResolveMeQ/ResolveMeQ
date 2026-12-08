from django.urls import path

from . import views

urlpatterns = [
    path("capabilities/", views.capabilities, name="policy-capabilities"),
    path("settings/", views.team_autonomy_settings, name="policy-settings"),
    path("", views.list_policies, name="policy-list"),
    path("<uuid:policy_id>/", views.update_policy, name="policy-update"),
    path("<uuid:policy_id>/demote/", views.demote_policy, name="policy-demote"),
    path("verify/start/", views.start_verification, name="policy-verify-start"),
    path("verify/complete/", views.complete_verification, name="policy-verify-complete"),
]
