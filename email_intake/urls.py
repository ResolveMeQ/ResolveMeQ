from django.urls import path

from email_intake import management_views, views

urlpatterns = [
    path("status/", management_views.email_inbox_status, name="email-inbox-status"),
    path("configure/", management_views.email_inbox_configure, name="email-inbox-configure"),
    path("update/", management_views.email_inbox_update, name="email-inbox-update"),
    path("disable/", management_views.email_inbox_disable, name="email-inbox-disable"),
    path(
        "inbound/postmark/",
        views.postmark_inbound_webhook,
        name="email-inbound-postmark",
    ),
    path(
        "inbound/mailgun/",
        views.mailgun_inbound_webhook,
        name="email-inbound-mailgun",
    ),
]
