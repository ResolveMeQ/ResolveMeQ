from django.contrib import admin
from django.urls import path, include, re_path
from core.views import health_check
from rest_framework import permissions
from drf_yasg.views import get_schema_view
from drf_yasg import openapi
from django.conf import settings
from django.conf.urls.static import static
from django.views.static import serve
from base.views import NewsletterSubscribeView, ContactRequestView
from base.blog_views import BlogPostListView, BlogPostDetailView
from base.public_seo_views import public_sitemap_xml, public_blog_rss_xml, public_robots_txt

schema_view = get_schema_view(
   openapi.Info(
      title="ResolveMeQ API",
      default_version='v1',
      description=(
         "ResolveMeQ REST API. Click **Authorize**, enter `Bearer ` plus your access token "
         "(from `/api/auth/login/` or token refresh), then **Try it out** on each operation."
      ),
   ),
   public=True,
   # Anyone could browse/enumerate the full schema and use "Try it out" against live
   # endpoints with no login at all (this view is mounted at the site root). Keep it
   # open for local development; require auth once deployed.
   permission_classes=(permissions.AllowAny,) if settings.DEBUG else (permissions.IsAuthenticated,),
   url='https://api.resolvemeq.net/' if not settings.DEBUG else None,
)

urlpatterns = [
   path("admin/", admin.site.urls),
   path("health/", health_check, name="health_check"),
   
   # Marketing endpoints (public, no auth required)
   path("api/subscribe", NewsletterSubscribeView.as_view(), name="newsletter_subscribe"),
   path("api/contact", ContactRequestView.as_view(), name="contact_request"),
   path("api/blog/", BlogPostListView.as_view(), name="blog_list"),
   path("api/blog/<slug:slug>/", BlogPostDetailView.as_view(), name="blog_detail"),
   
   # Application endpoints
   path("api/monitoring/", include("monitoring.urls")),
   path("api/tickets/", include("tickets.urls")),
   path("api/solutions/", include("solutions.urls")),
   path("api/knowledge_base/", include("knowledge_base.urls")),
   path("api/automation/", include("automation.urls")),
   path("api/core/", include("core.urls")),
   path("api/auth/", include("base.urls")),
   path("api/users/", include("base.api_urls")),
   path("api/teams/", include("base.teams_urls")),
   path("api/msp/", include("base.msp_urls")),
   path("api/audit/", include("monitoring.audit_urls")),
   path("api/public/v1/", include("public_api.urls")),
   path("api/public/", include("public_api.management_urls")),
   path("api/billing/", include("base.billing_urls")),
   path("api/integrations/", include("integrations.urls")),
   path("api/workflows/", include("workflows.urls")),
   path("api/policies/", include("policies.urls")),
   path("api/email/", include("email_intake.urls")),
   path("api/psa/", include("psa.urls")),
   path("sitemap.xml", public_sitemap_xml, name="public-sitemap-xml"),
   path("rss.xml", public_blog_rss_xml, name="public-blog-rss-xml"),
   path("robots.txt", public_robots_txt, name="public-robots-txt"),
   path('', schema_view.with_ui('swagger', cache_timeout=0), name='schema-swagger-ui'),
   path('redoc/', schema_view.with_ui('redoc', cache_timeout=0), name='schema-redoc'),
   re_path(
      r'^swagger(?P<format>\.json|\.yaml)$',
      schema_view.without_ui(cache_timeout=0),
      name='schema-json',
   ),
]

# Production nginx proxies all paths (including /media/) to Gunicorn — serve uploads here.
if not settings.DEBUG:
    urlpatterns = [
        re_path(
            r"^media/(?P<path>.*)$",
            serve,
            {"document_root": settings.MEDIA_ROOT},
        ),
    ] + urlpatterns

# Serve static / media during development (production: reverse proxy serves /media/ from MEDIA_ROOT)
if settings.DEBUG:
    urlpatterns += static(settings.STATIC_URL, document_root=settings.STATIC_ROOT)
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
