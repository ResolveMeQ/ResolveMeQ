from django.urls import path

from email_intake import views

urlpatterns = [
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
