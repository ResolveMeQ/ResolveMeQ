import logging
import os
from datetime import timedelta
from urllib.parse import quote

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.conf import settings as django_settings
from django.db import transaction, close_old_connections
from django.db.utils import OperationalError, InterfaceError
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils import timezone
from drf_yasg import openapi
from drf_yasg.utils import swagger_auto_schema
from rest_framework import status, permissions, generics, serializers
from rest_framework.generics import GenericAPIView
from rest_framework.parsers import JSONParser, MultiPartParser, FormParser
from rest_framework.response import Response
from rest_framework_simplejwt.tokens import RefreshToken

from base.models import Profile
from base.google_auth import username_from_email, verify_google_id_token
from base.serializers import RegisterSerializer, LoginSerializer, GoogleAuthSerializer, UserProfileSerializer, VerifyUserSerializer, \
    ChangePasswordSerializer, ResetPasswordSerializer, ForgotPasswordRequestSerializer, ResendVerificationCodeSerializer, UserManagementSerializer, \
    TeamSerializer, UserPreferencesSerializer, InAppNotificationSerializer, NewsletterSubscribeSerializer, ContactRequestSerializer
from base.tasks import dispatch_send_email_with_template
from base.utils import generate_secure_code

User = get_user_model()
logger = logging.getLogger(__name__)


def _marketing_contact_notify_recipients():
    """Same routing as billing support: SUPPORT_CONTACT_NOTIFY_EMAILS or SUPPORT_EMAIL."""
    raw = os.getenv("SUPPORT_CONTACT_NOTIFY_EMAILS", "").strip()
    if raw:
        return [e.strip() for e in raw.split(",") if e.strip()]
    single = (getattr(settings, "SUPPORT_EMAIL", None) or "").strip()
    return [single] if single else []


def _email_marketing_contact_request(contact):
    """Email operators when the landing page contact/demo form is submitted."""
    recipients = _marketing_contact_notify_recipients()
    if not recipients:
        logger.warning(
            "ContactRequest id=%s saved but no notify list (set SUPPORT_CONTACT_NOTIFY_EMAILS or SUPPORT_EMAIL).",
            getattr(contact, "pk", contact),
        )
        return
    app_name = getattr(settings, "APP_NAME", "ResolveMeQ")
    data = {"subject": f"[{app_name}] Demo request — {contact.email}"}
    context = {
        "app_name": app_name,
        "email": contact.email,
        "company_size": contact.company_size,
        "ip_address": contact.ip_address or "—",
    }
    try:
        dispatch_send_email_with_template(
            data,
            "marketing_contact_request.html",
            context,
            recipients,
        )
    except Exception as exc:
        logger.exception("Marketing contact request email failed: %s", exc)


def _send_team_invitation_email(invitation, team, invited_by):
    """Email the invitee with link to Teams (sign in with invited email to accept)."""
    frontend = getattr(settings, 'FRONTEND_URL', 'http://localhost:5173').rstrip('/')
    inviter_name = invited_by.get_full_name() or invited_by.email
    context = {
        'app_name': getattr(settings, 'APP_NAME', 'ResolveMeQ'),
        'team_name': team.name,
        'inviter_name': inviter_name,
        'inviter_email': invited_by.email,
        'invitee_email': invitation.email,
        'teams_url': f'{frontend}/teams',
        'signup_url': f'{frontend}/signup',
    }
    data = {
        'subject': f'{inviter_name} invited you to join {team.name} on {context["app_name"]}',
    }
    try:
        dispatch_send_email_with_template(data, 'team_invitation.html', context, [invitation.email])
    except Exception as exc:
        logger.exception('Team invitation email failed: %s', exc)


def _unique_team_name(base_name: str, user) -> str:
    """Pick a unique team name; append email local-part or counter on collision."""
    from base.models import Team

    name = (base_name or "").strip()[:200]
    if not name:
        name = f"{user.get_full_name() or user.username}'s workspace"[:200]
    if not Team.objects.filter(name=name).exists():
        return name
    local = (user.email or "").split("@")[0] or str(user.pk)[:8]
    candidate = f"{name} ({local})"[:200]
    if not Team.objects.filter(name=candidate).exists():
        return candidate
    counter = 2
    while True:
        suffix = f" ({counter})"
        candidate = f"{name[: 200 - len(suffix)]}{suffix}"
        if not Team.objects.filter(name=candidate).exists():
            return candidate
        counter += 1


def _provision_workspace_for_signup(user, company_name: str):
    """Create the user's first workspace from signup company name and set it active."""
    from automation.workspace_starter import seed_starter_rules_for_team
    from base.models import Team, UserPreferences

    name = _unique_team_name(company_name, user)
    team = Team.objects.create(name=name, owner=user)
    team.members.add(user)
    prefs, _ = UserPreferences.objects.get_or_create(user=user)
    prefs.active_team = team
    prefs.save(update_fields=["active_team"])
    seed_starter_rules_for_team(team)
    return team


def _notify_existing_user_team_invitation(invitation, team, invited_by):
    """Bell notification when the invitee already has an account."""
    from base.models import InAppNotification

    invitee = User.objects.filter(email__iexact=invitation.email).first()
    if not invitee:
        return
    inviter_name = invited_by.get_full_name() or invited_by.email
    try:
        InAppNotification.objects.create(
            user=invitee,
            type=InAppNotification.Type.INFO,
            title=f'Team invitation: {team.name}',
            message=f'{inviter_name} invited you to join this team. Open Teams to accept or decline.',
            link='/teams',
        )
    except Exception as exc:
        logger.warning('Team invitation in-app notification failed: %s', exc)


class RegisterAPIView(GenericAPIView):
    """
    API view for user registration.
    """
    serializer_class = RegisterSerializer

    @swagger_auto_schema(
        operation_description="Register a new user",
        responses={
            200: openapi.Response("Account created successfully"),
            400: openapi.Response("Invalid token or email"),
        }
    )
    def post(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            with transaction.atomic():
                password = serializer.validated_data['password']
                user = serializer.save()
                user.set_password(password)

                if not user.secure_code:
                    user.generate_new_secure_code()

                user.save()

                company = (serializer.validated_data.get("company") or "").strip()
                if not company:
                    company = (request.data.get("company") or request.data.get("department") or "").strip()
                if company:
                    _provision_workspace_for_signup(user, company)

            # Email sending outside transaction since it's an external operation
            data = {
                "subject": "Verify your email",
            }
            context = {
                "email": user.email,
                "token": user.secure_code,
                "username": user.username,
                "expiration": user.secure_code_expiry,
                "app_name": "ResolveMeQ",
                "verification_link": f"{settings.FRONTEND_URL}/verify?token={quote(str(user.secure_code))}&email={quote(user.email)}",
                "is_resend": False,
                "support_email": getattr(settings, "SUPPORT_EMAIL", "") or "",
                "frontend_url": getattr(settings, "FRONTEND_URL", "").rstrip("/"),
            }
            dispatch_send_email_with_template(data, 'welcome.html', context, [user.email])

            return Response({
                "Message": "Successfully registered"
            }, status=status.HTTP_201_CREATED)

        except Exception as e:
            return Response({
                "error": str(e)
            }, status=status.HTTP_400_BAD_REQUEST)


class VerifyUserAPIView(GenericAPIView):
    """
    API view for verifying user email using a verification token.
    """
    serializer_class = VerifyUserSerializer

    @swagger_auto_schema(
        operation_description="Verify user email using verification token",
        responses={
            200: openapi.Response("User verified successfully"),
            400: openapi.Response("Invalid token or email"),
        }
    )
    def post(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        return Response({
            "message": "User verified successfully"
        }, status=status.HTTP_200_OK)


class LoginAPIView(GenericAPIView):
    """
    API view for user login.
    """
    serializer_class = LoginSerializer

    @swagger_auto_schema(
        operation_description="Login a user",
        responses={
            200: openapi.Response("User login successfully"),
            400: openapi.Response("Invalid credentials or user not verified"),
        }
    )
    def post(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        email = serializer.validated_data['email']
        user = User.objects.get(email=email)

        if not user.is_verified:
            return Response({
                "message": "User is not verified. Please verify your email first.",
            }, status=status.HTTP_403_FORBIDDEN)

        token = RefreshToken.for_user(user)
        access_token = token.access_token
        return Response({
            "message": "Successfully logged in",
            "email": email,
            "access_token": str(access_token),
            "refresh_token": str(token),
        }, status=status.HTTP_200_OK)


class GoogleAuthAPIView(GenericAPIView):
    """Exchange a Google ID token (credential JWT) for ResolveMeQ JWTs."""

    permission_classes = [permissions.AllowAny]
    serializer_class = GoogleAuthSerializer

    @swagger_auto_schema(
        operation_description="Sign in or register with a Google ID token",
        responses={
            200: openapi.Response("JWTs issued"),
            400: openapi.Response("Invalid token or email"),
            409: openapi.Response("Email linked to another Google account"),
            503: openapi.Response("Google OAuth not configured"),
        },
    )
    def post(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        credential = serializer.validated_data["credential"]

        try:
            idinfo = verify_google_id_token(credential)
        except RuntimeError:
            return Response(
                {
                    "error": (
                        "Google sign-in is not configured on the server. "
                        "Set environment variable GOOGLE_OAUTH_CLIENT_ID to your OAuth Web client ID "
                        "(same value as VITE_GOOGLE_CLIENT_ID on the frontend)."
                    ),
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        except ValueError:
            return Response(
                {"error": "Invalid or expired Google sign-in token."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not idinfo.get("email_verified", False):
            return Response(
                {"error": "Google email is not verified."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        email = User.objects.normalize_email((idinfo.get("email") or "").strip())
        if not email:
            return Response(
                {"error": "Google did not return an email address."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        sub = idinfo.get("sub")
        if not sub:
            return Response(
                {"error": "Invalid Google token payload."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        first = (idinfo.get("given_name") or "")[:150]
        last = (idinfo.get("family_name") or "")[:150]

        with transaction.atomic():
            user = User.objects.filter(google_sub=sub).first()
            if user is None:
                user = User.objects.filter(email__iexact=email).first()
                if user:
                    if user.google_sub and user.google_sub != sub:
                        return Response(
                            {
                                "error": "This email is already linked to another Google account.",
                            },
                            status=status.HTTP_409_CONFLICT,
                        )
                    user.google_sub = sub
                    user.is_verified = True
                    user.is_active = True
                    update_fields = ["google_sub", "is_verified", "is_active"]
                    if first and not user.first_name:
                        user.first_name = first
                        update_fields.append("first_name")
                    if last and not user.last_name:
                        user.last_name = last
                        update_fields.append("last_name")
                    user.save(update_fields=update_fields)
                else:
                    user = User.objects.create_user(
                        email=email,
                        password=None,
                        username=username_from_email(User, email),
                        first_name=first,
                        last_name=last,
                    )
                    User.objects.filter(pk=user.pk).update(
                        google_sub=sub,
                        is_verified=True,
                        is_active=True,
                        secure_code=None,
                        secure_code_expiry=None,
                    )
                    user.refresh_from_db()

        token = RefreshToken.for_user(user)
        access_token = token.access_token
        return Response(
            {
                "message": "Successfully signed in with Google",
                "email": user.email,
                "access_token": str(access_token),
                "refresh_token": str(token),
            },
            status=status.HTTP_200_OK,
        )


class ChangePasswordAPIView(GenericAPIView):
    """
    API view for requesting a password reset.
    """
    serializer_class = ChangePasswordSerializer
    permission_classes = [permissions.IsAuthenticated]

    @swagger_auto_schema(
        operation_description="Forgot password request",
        responses={
            200: openapi.Response("New code or token send successfully"),
            400: openapi.Response("Invalid  email"),
        }
    )
    def post(self, request, *args, **kwargs):
        """
          Handle password change request  and the user must be login to carry out this request.
        :param request:
        :param args:
        :param kwargs:
        :return: updated user password in the system
        """
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = request.user
        new_password = serializer.validated_data['new_password']
        user.set_password(new_password)
        user.save()
        return Response({
            "message": "Password changed successfully",
            "email": user.email
        }, status=status.HTTP_200_OK)


class ResetPasswordAPIView(GenericAPIView):
    """
    API view for resetting the user's password using a reset token.
    """
    serializer_class = ResetPasswordSerializer
    permission_classes = [permissions.AllowAny]

    @swagger_auto_schema(
        operation_description="Reset user password with token",
        responses={
            200: openapi.Response("Password reset successfully"),
            400: openapi.Response("Invalid token or password validation failed"),
        }
    )
    def post(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        serializer.save()

        return Response({
            "message": "Password reset successfully"
        }, status=status.HTTP_200_OK)


class ForgotPasswordRequestAPIView(GenericAPIView):
    """
    Request a password reset email. Sends reset link to verified users only.
    Always returns success to prevent email enumeration.
    """
    serializer_class = ForgotPasswordRequestSerializer
    permission_classes = [permissions.AllowAny]

    def post(self, request, *args, **kwargs):
        ip_address = request.META.get('REMOTE_ADDR')
        cache_key = f"forgot_password_{ip_address}"
        if cache.get(cache_key):
            return Response({"message": "If this email is registered, you will receive reset instructions."}, status=status.HTTP_200_OK)
        cache.set(cache_key, True, timeout=60)

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        email = serializer.validated_data['email']

        try:
            user = User.objects.get(email=email)
            if not user.is_verified:
                # Don't send; return success anyway for security
                return Response({"message": "If this email is registered, you will receive reset instructions."}, status=status.HTTP_200_OK)
            user.secure_code = generate_secure_code()
            user.secure_code_expiry = timezone.now() + timedelta(minutes=60)
            user.save(update_fields=['secure_code', 'secure_code_expiry'])
            reset_url = f"{settings.FRONTEND_URL}/reset-password?token={quote(str(user.secure_code))}&email={quote(user.email)}"
            app_name = getattr(settings, 'APP_NAME', 'ResolveMeQ')
            support = getattr(settings, 'SUPPORT_EMAIL', '') or ''
            data = {'subject': f'Reset your {app_name} password'}
            context = {
                'user': user,
                'reset_url': reset_url,
                'token': user.secure_code,
                'app_name': app_name,
                'support_email': support,
                'frontend_url': getattr(settings, 'FRONTEND_URL', '').rstrip('/'),
                'validity_minutes': 60,
            }
            dispatch_send_email_with_template(data, 'reset_password.html', context, [user.email])
        except User.DoesNotExist:
            pass  # Don't reveal; return success anyway
        return Response({"message": "If this email is registered, you will receive reset instructions."}, status=status.HTTP_200_OK)


class ResendVerificationCodeAPIView(GenericAPIView):
    """
    API view for resending the verification code to the user's email.
    """
    serializer_class = ResendVerificationCodeSerializer

    @swagger_auto_schema(
        operation_description="Resend verification code to user's email",
        responses={
            200: openapi.Response("Verification code resent successfully"),
            400: openapi.Response("Invalid email or user not found"),
        }
    )
    def post(self, request, *args, **kwargs):
        """
        Resend verification code to the user's email.
        :param request: The HTTP request containing the email.
        :return: A response indicating the success or failure of the operation.
        200: openapi.Response("Verification code resent successfully"),
        400: openapi.Response("Invalid email or user not found"),
        """
        ip_address = request.META.get('REMOTE_ADDR')
        cache_key = f"resend_verification_{ip_address}"

        if cache.get(cache_key):
            return Response({
                "error": "Too many requests. Please try again later."
            }, status=status.HTTP_429_TOO_MANY_REQUESTS)

        cache.set(cache_key, True, timeout=60)

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        email = serializer.validated_data['email']
        user = User.objects.get(email=email)
        user.secure_code = generate_secure_code()
        user.secure_code_expiry = timezone.now() + timedelta(minutes=10)
        user.save(update_fields=['secure_code', 'secure_code_expiry'])
        data = {
            "subject": "Resend verification code",

        }
        context = {
            "email": user.email,
            "token": user.secure_code,
            "username": user.username,
            "expiration": user.secure_code_expiry,
            "app_name": "ResolveMeQ",
            "verification_link": f"{settings.FRONTEND_URL}/verify?token={quote(str(user.secure_code))}&email={quote(user.email)}",
            "is_resend": True,
            "support_email": getattr(settings, "SUPPORT_EMAIL", "") or "",
            "frontend_url": getattr(settings, "FRONTEND_URL", "").rstrip("/"),
        }
        dispatch_send_email_with_template(data, 'welcome.html', context, [user.email])
        return Response({
            "message": "Verification code resent successfully."
        }, status=status.HTTP_200_OK)


class CurrentUserProfileView(GenericAPIView):
    """
    Manage the current user's profile at a fixed endpoint.
    Accepts JSON (for bio, location, city) or multipart/form-data (for profile image).
    """
    permission_classes = [permissions.IsAuthenticated]
    parser_classes = [JSONParser, MultiPartParser, FormParser]
    serializer_class = UserProfileSerializer

    def get_object(self):
        return get_object_or_404(Profile, user=self.request.user)

    def get(self, request):
        profile = self.get_object()
        serializer = self.get_serializer(profile)
        return Response(serializer.data)

    def patch(self, request):
        profile = self.get_object()
        serializer = self.get_serializer(profile, data=request.data, partial=True)
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    def delete(self, request):
        profile = self.get_object()
        profile.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class CurrentUserPreferencesView(GenericAPIView):
    """
    Manage the current user's preferences.
    """
    permission_classes = [permissions.IsAuthenticated]
    serializer_class = UserPreferencesSerializer

    def get_object(self):
        from base.models import UserPreferences
        # Get or create preferences for the current user
        preferences, created = UserPreferences.objects.get_or_create(user=self.request.user)
        return preferences

    def get(self, request):
        from tickets.active_team import maybe_auto_select_active_team

        preferences = maybe_auto_select_active_team(request.user)
        serializer = self.get_serializer(preferences)
        return Response(serializer.data)

    def patch(self, request):
        preferences = self.get_object()
        serializer = self.get_serializer(preferences, data=request.data, partial=True)
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    def put(self, request):
        preferences = self.get_object()
        serializer = self.get_serializer(preferences, data=request.data)
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


# In-app notifications (header bell)
class InAppNotificationListView(GenericAPIView):
    """List in-app notifications for the current user."""
    permission_classes = [permissions.IsAuthenticated]
    serializer_class = InAppNotificationSerializer

    def get_queryset(self):
        from base.models import InAppNotification
        return InAppNotification.objects.filter(user=self.request.user)

    def get(self, request):
        from base.models import InAppNotification
        try:
            notifications = InAppNotification.objects.filter(user=request.user).order_by('-created_at')[:50]
            serializer = InAppNotificationSerializer(notifications, many=True)
            return Response(serializer.data)
        except (OperationalError, InterfaceError) as exc:
            # Transient pooler restarts/connection recycling should not crash the bell API.
            logger.warning("Notification list DB error (first attempt): %s", exc)
            close_old_connections()
            try:
                notifications = InAppNotification.objects.filter(user=request.user).order_by('-created_at')[:50]
                serializer = InAppNotificationSerializer(notifications, many=True)
                return Response(serializer.data)
            except (OperationalError, InterfaceError) as retry_exc:
                logger.warning("Notification list DB error (retry failed): %s", retry_exc)
                return Response([], status=status.HTTP_200_OK)


class InAppNotificationMarkReadView(GenericAPIView):
    """Mark a single notification as read."""
    permission_classes = [permissions.IsAuthenticated]
    serializer_class = serializers.Serializer

    def get_queryset(self):
        from base.models import InAppNotification
        return InAppNotification.objects.none()

    def patch(self, request, notification_id):
        from base.models import InAppNotification
        try:
            notification = get_object_or_404(
                InAppNotification,
                id=notification_id,
                user=request.user
            )
            notification.is_read = True
            notification.save(update_fields=['is_read'])
            return Response({'status': 'ok'})
        except (OperationalError, InterfaceError) as exc:
            logger.warning("Notification mark-read DB error: %s", exc)
            close_old_connections()
            return Response(
                {"detail": "Notifications are temporarily unavailable. Please try again."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )


class InAppNotificationMarkAllReadView(GenericAPIView):
    """Mark all notifications as read for the current user."""
    permission_classes = [permissions.IsAuthenticated]
    serializer_class = serializers.Serializer

    def get_queryset(self):
        from base.models import InAppNotification
        return InAppNotification.objects.none()

    def post(self, request):
        from base.models import InAppNotification
        try:
            updated = InAppNotification.objects.filter(user=request.user, is_read=False).update(is_read=True)
            return Response({'marked_read': updated})
        except (OperationalError, InterfaceError) as exc:
            logger.warning("Notification mark-all-read DB error: %s", exc)
            close_old_connections()
            return Response(
                {"detail": "Notifications are temporarily unavailable. Please try again."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )


# User Management Views
_PRIVILEGED_USER_FIELDS = ("is_staff", "is_superuser", "is_platform_agent")


def _users_for_request(request):
    """Colleagues, narrowed to team_id when the client names a workspace they belong to."""
    from rest_framework.exceptions import PermissionDenied
    from tickets.scoping import explicit_team_id_from_request, user_belongs_to_team

    qs = _users_sharing_a_team(request.user)
    explicit = explicit_team_id_from_request(request)
    if not explicit:
        return qs.order_by("email")
    if not user_belongs_to_team(request.user, explicit):
        raise PermissionDenied("You are not a member of this workspace.")
    return qs.filter(Q(teams__pk=explicit) | Q(owned_teams__pk=explicit)).distinct().order_by("email")


def _users_sharing_a_team(user):
    """The caller plus people who share a team they own or belong to. Never every account."""
    from base.models import Team

    if not user or not user.is_authenticated:
        return User.objects.none()
    my_teams = Team.objects.filter(Q(owner=user) | Q(members=user)).values_list("pk", flat=True)
    return User.objects.filter(
        Q(pk=user.pk) | Q(owned_teams__pk__in=my_teams) | Q(teams__pk__in=my_teams)
    ).distinct()


def _strip_privileged_user_fields(serializer):
    for field in _PRIVILEGED_USER_FIELDS:
        serializer.validated_data.pop(field, None)


class UserListView(generics.ListAPIView):
    """People in the caller's workspaces. Not a global directory."""
    serializer_class = UserManagementSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return User.objects.none()
        return _users_for_request(self.request)


class TeamMembersListView(generics.ListAPIView):
    """List users who are in at least one team with the current user (team colleagues)."""
    serializer_class = UserManagementSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        return _users_for_request(self.request)


class MentionSuggestionsView(GenericAPIView):
    """
    Lightweight endpoint for @mention autocomplete.
    Returns team colleagues (same teams as current user) filtered by `q`.
    """

    permission_classes = [permissions.IsAuthenticated]
    serializer_class = serializers.Serializer

    def get_queryset(self):
        return User.objects.none()

    def get(self, request):
        q = (request.query_params.get("q") or "").strip()
        from base.models import Team
        user = request.user
        my_teams = Team.objects.filter(Q(owner=user) | Q(members=user)).values_list("pk", flat=True)
        qs = (
            User.objects.filter(Q(owned_teams__pk__in=my_teams) | Q(teams__pk__in=my_teams))
            .distinct()
            .order_by("email")
        )
        if q:
            low = q.lower()
            qs = qs.filter(
                Q(username__icontains=low)
                | Q(email__icontains=low)
                | Q(first_name__icontains=low)
                | Q(last_name__icontains=low)
            )
        items = list(qs[:20])
        out = []
        for u in items:
            out.append(
                {
                    "id": str(u.id),
                    "username": u.username,
                    "email": u.email,
                    "full_name": (u.get_full_name() or "").strip(),
                }
            )
        return Response(out)


class UserDetailView(generics.RetrieveUpdateAPIView):
    """Get or update user details (team owner may set member ops_role)."""
    serializer_class = UserManagementSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return User.objects.none()
        return _users_sharing_a_team(self.request.user)

    def perform_update(self, serializer):
        _strip_privileged_user_fields(serializer)
        target = self.get_object()
        actor = self.request.user
        if target.pk != actor.pk:
            from base.models import Team
            from base.team_permissions import user_can_manage_team_members
            from rest_framework.exceptions import PermissionDenied

            shared = Team.objects.filter(Q(members=target) | Q(owner=target)).filter(
                Q(members=actor) | Q(owner=actor)
            )
            if not any(user_can_manage_team_members(actor, team) for team in shared):
                raise PermissionDenied("Only a workspace owner or admin can edit another person.")
        serializer.save()


class UserCreateView(generics.CreateAPIView):
    """Create new user (Django staff only). MSP owners invite teammates instead."""
    queryset = User.objects.none()
    serializer_class = RegisterSerializer
    permission_classes = [permissions.IsAdminUser]


class UserUpdateView(generics.UpdateAPIView):
    """Update a user who shares a workspace. Cannot grant staff or platform-agent."""
    serializer_class = UserManagementSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return User.objects.none()
        return _users_sharing_a_team(self.request.user)

    def perform_update(self, serializer):
        _strip_privileged_user_fields(serializer)
        target = self.get_object()
        actor = self.request.user
        if target.pk != actor.pk:
            from base.models import Team
            from base.team_permissions import user_can_manage_team_members
            from rest_framework.exceptions import PermissionDenied

            shared = Team.objects.filter(Q(members=target) | Q(owner=target)).filter(
                Q(members=actor) | Q(owner=actor)
            )
            if not any(user_can_manage_team_members(actor, team) for team in shared):
                raise PermissionDenied("Only a workspace owner or admin can edit another person.")
        serializer.save()


class UserDeleteView(generics.DestroyAPIView):
    """Delete a user account. Django staff only."""
    queryset = User.objects.all()
    permission_classes = [permissions.IsAdminUser]


# ============= Team Management Views =============

class TeamListView(generics.ListAPIView):
    """List teams the current user owns or is a member of."""
    from base.models import Team
    serializer_class = TeamSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        from base.models import Team
        if getattr(self, 'swagger_fake_view', False):
            return Team.objects.none()
        user = self.request.user
        return Team.objects.filter(
            Q(owner=user) | Q(members=user)
        ).distinct()


class TeamDetailView(generics.RetrieveAPIView):
    """Get team details (only if user is owner or member)."""
    from base.models import Team
    serializer_class = TeamSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        from base.models import Team
        if getattr(self, 'swagger_fake_view', False):
            return Team.objects.none()
        user = self.request.user
        return Team.objects.filter(
            Q(owner=user) | Q(members=user)
        ).distinct()


class TeamLimitsView(GenericAPIView):
    """Return team creation limits for the current plan (teams owned by user)."""
    permission_classes = [permissions.IsAuthenticated]
    serializer_class = serializers.Serializer

    def get_queryset(self):
        from base.models import Team
        return Team.objects.none()

    def get(self, request):
        from base.models import Team
        from base.billing_views import get_max_teams_for_user
        max_teams = get_max_teams_for_user(request.user)
        current_count = Team.objects.filter(owner=request.user).count()
        return Response({
            'max_teams': max_teams,
            'current_count': current_count,
            'can_create': current_count < max_teams,
        })


class TeamCreateView(generics.CreateAPIView):
    """Create new team (respects plan limit). Caller becomes owner and is added as member."""
    from base.models import Team
    queryset = Team.objects.all()
    serializer_class = TeamSerializer
    permission_classes = [permissions.IsAuthenticated]

    def perform_create(self, serializer):
        from automation.workspace_starter import seed_starter_rules_for_team
        from base.models import Team, UserPreferences
        from base.billing_views import get_max_teams_for_user
        max_teams = get_max_teams_for_user(self.request.user)
        current_count = Team.objects.filter(owner=self.request.user).count()
        if current_count >= max_teams:
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied(
                detail=f'Team limit reached ({max_teams} teams). Upgrade your plan to create more teams.'
            )
        team = serializer.save(owner=self.request.user)
        team.members.add(self.request.user)
        prefs, _ = UserPreferences.objects.get_or_create(user=self.request.user)
        prefs.active_team = team
        prefs.save(update_fields=["active_team"])
        seed_starter_rules_for_team(team)


class TeamUpdateView(generics.UpdateAPIView):
    """Update team (owner only)."""
    from base.models import Team
    serializer_class = TeamSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        from base.models import Team
        if getattr(self, 'swagger_fake_view', False):
            return Team.objects.none()
        return Team.objects.filter(owner=self.request.user)


class TeamDeleteView(generics.DestroyAPIView):
    """Delete team (owner only)."""
    from base.models import Team
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        from base.models import Team
        if getattr(self, 'swagger_fake_view', False):
            return Team.objects.none()
        return Team.objects.filter(owner=self.request.user)


# ---------- Team invitations (owner invites by email; invitee accepts/declines) ----------

class TeamInviteView(GenericAPIView):
    """Invite a user to the team by email (owner or workspace admin). Respects plan max_members."""
    permission_classes = [permissions.IsAuthenticated]
    serializer_class = serializers.Serializer

    def get_queryset(self):
        from base.models import Team
        return Team.objects.none()

    def post(self, request, pk):
        from base.models import Team, TeamInvitation
        from base.billing_views import get_max_members_for_user
        from base.team_permissions import user_can_manage_team_members

        team = get_object_or_404(Team, pk=pk)
        if not user_can_manage_team_members(request.user, team):
            return Response({'error': 'Only the workspace owner or admin can invite members.'}, status=status.HTTP_403_FORBIDDEN)
        email = (request.data.get('email') or '').strip().lower()
        if not email:
            return Response({'error': 'email is required.'}, status=status.HTTP_400_BAD_REQUEST)
        max_members = get_max_members_for_user(team.owner)
        current = team.members.count()
        pending = TeamInvitation.objects.filter(team=team, status=TeamInvitation.Status.PENDING).count()
        if current + pending >= max_members:
            return Response(
                {'error': f'Team member limit reached ({max_members} per team). Upgrade your plan for more.'},
                status=status.HTTP_400_BAD_REQUEST
            )
        if team.members.filter(email__iexact=email).exists():
            return Response({'error': 'This user is already a member.'}, status=status.HTTP_400_BAD_REQUEST)
        inv, created = TeamInvitation.objects.get_or_create(
            team=team,
            email=email,
            defaults={'invited_by': request.user, 'status': TeamInvitation.Status.PENDING}
        )
        if not created:
            if inv.status != TeamInvitation.Status.PENDING:
                return Response({'error': 'An invitation was already sent and processed.'}, status=status.HTTP_400_BAD_REQUEST)
        if created:
            _send_team_invitation_email(inv, team, request.user)
            _notify_existing_user_team_invitation(inv, team, request.user)
        return Response({
            'id': str(inv.id),
            'team_id': str(team.id),
            'email': inv.email,
            'status': inv.status,
        }, status=status.HTTP_201_CREATED)


class TeamSentInvitationsListView(GenericAPIView):
    """List pending invitations the owner or admin sent for this team."""
    permission_classes = [permissions.IsAuthenticated]
    serializer_class = serializers.Serializer

    def get_queryset(self):
        from base.models import Team
        return Team.objects.none()

    def get(self, request, team_id):
        from base.models import Team, TeamInvitation
        from base.team_permissions import user_can_manage_team_members

        team = get_object_or_404(Team, pk=team_id)
        if not user_can_manage_team_members(request.user, team):
            return Response({'error': 'Only the workspace owner or admin can view sent invitations.'}, status=status.HTTP_403_FORBIDDEN)
        qs = TeamInvitation.objects.filter(
            team=team,
            status=TeamInvitation.Status.PENDING,
        ).select_related('invited_by').order_by('-created_at')
        out = [
            {
                'id': str(inv.id),
                'email': inv.email,
                'created_at': inv.created_at.isoformat(),
                'invited_by_email': inv.invited_by.email,
            }
            for inv in qs
        ]
        return Response(out)


class TeamInvitationResendView(GenericAPIView):
    """Resend invitation email (owner or workspace admin). Does not duplicate in-app notifications."""
    permission_classes = [permissions.IsAuthenticated]
    serializer_class = serializers.Serializer

    def get_queryset(self):
        from base.models import TeamInvitation
        return TeamInvitation.objects.none()

    def post(self, request, invitation_id):
        from base.models import TeamInvitation
        from base.team_permissions import user_can_manage_team_members

        inv = get_object_or_404(TeamInvitation, id=invitation_id)
        if not user_can_manage_team_members(request.user, inv.team):
            return Response({'error': 'Only the workspace owner or admin can resend invitations.'}, status=status.HTTP_403_FORBIDDEN)
        if inv.status != TeamInvitation.Status.PENDING:
            return Response({'error': 'This invitation is no longer pending.'}, status=status.HTTP_400_BAD_REQUEST)
        _send_team_invitation_email(inv, inv.team, inv.invited_by)
        return Response({'message': 'Invitation email sent again.'})


class TeamInvitationOwnerCancelView(GenericAPIView):
    """Revoke a pending invitation (owner or workspace admin)."""
    permission_classes = [permissions.IsAuthenticated]
    serializer_class = serializers.Serializer

    def get_queryset(self):
        from base.models import TeamInvitation
        return TeamInvitation.objects.none()

    def post(self, request, invitation_id):
        from base.models import TeamInvitation
        from base.team_permissions import user_can_manage_team_members

        inv = get_object_or_404(TeamInvitation, id=invitation_id)
        if not user_can_manage_team_members(request.user, inv.team):
            return Response({'error': 'Only the workspace owner or admin can cancel invitations.'}, status=status.HTTP_403_FORBIDDEN)
        if inv.status != TeamInvitation.Status.PENDING:
            return Response({'error': 'This invitation is no longer pending.'}, status=status.HTTP_400_BAD_REQUEST)
        inv.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class TeamInvitationListView(GenericAPIView):
    """List pending invitations for the current user (where invitee email matches)."""
    permission_classes = [permissions.IsAuthenticated]
    serializer_class = serializers.Serializer

    def get_queryset(self):
        from base.models import TeamInvitation
        return TeamInvitation.objects.none()

    def get(self, request):
        from base.models import TeamInvitation
        email = request.user.email.lower()
        invitations = TeamInvitation.objects.filter(
            email=email,
            status=TeamInvitation.Status.PENDING
        ).select_related('team', 'invited_by').order_by('-created_at')
        out = [
            {
                'id': str(inv.id),
                'team_id': str(inv.team_id),
                'team_name': inv.team.name,
                'invited_by_email': inv.invited_by.email,
                'invited_by_name': inv.invited_by.get_full_name() or inv.invited_by.email,
                'created_at': inv.created_at.isoformat(),
            }
            for inv in invitations
        ]
        return Response(out)


class TeamInvitationAcceptView(GenericAPIView):
    """Accept an invitation (invitee only)."""
    permission_classes = [permissions.IsAuthenticated]
    serializer_class = serializers.Serializer

    def get_queryset(self):
        from base.models import TeamInvitation
        return TeamInvitation.objects.none()

    def post(self, request, invitation_id):
        from base.models import TeamInvitation
        from base.billing_views import get_max_members_for_user
        inv = get_object_or_404(TeamInvitation, id=invitation_id)
        if inv.status != TeamInvitation.Status.PENDING:
            return Response({'error': 'This invitation is no longer valid.'}, status=status.HTTP_400_BAD_REQUEST)
        if inv.email.lower() != request.user.email.lower():
            return Response({'error': 'This invitation was sent to another email.'}, status=status.HTTP_403_FORBIDDEN)
        max_members = get_max_members_for_user(inv.team.owner)
        if inv.team.members.count() >= max_members:
            return Response({'error': 'Team is full.'}, status=status.HTTP_400_BAD_REQUEST)
        inv.team.members.add(request.user)
        inv.status = TeamInvitation.Status.ACCEPTED
        inv.save(update_fields=['status'])
        from tickets.active_team import set_active_team_if_unset

        set_active_team_if_unset(request.user, inv.team)
        return Response({'message': f'You joined {inv.team.name}.'})


class TeamInvitationDeclineView(GenericAPIView):
    """Decline an invitation (invitee only)."""
    permission_classes = [permissions.IsAuthenticated]
    serializer_class = serializers.Serializer

    def get_queryset(self):
        from base.models import TeamInvitation
        return TeamInvitation.objects.none()

    def post(self, request, invitation_id):
        from base.models import TeamInvitation
        inv = get_object_or_404(TeamInvitation, id=invitation_id)
        if inv.status != TeamInvitation.Status.PENDING:
            return Response({'error': 'This invitation is no longer valid.'}, status=status.HTTP_400_BAD_REQUEST)
        if inv.email.lower() != request.user.email.lower():
            return Response({'error': 'This invitation was sent to another email.'}, status=status.HTTP_403_FORBIDDEN)
        inv.status = TeamInvitation.Status.DECLINED
        inv.save(update_fields=['status'])
        return Response({'message': 'Invitation declined.'})


class TeamLeaveView(GenericAPIView):
    """Leave a team (member only; owner cannot leave)."""
    permission_classes = [permissions.IsAuthenticated]
    serializer_class = serializers.Serializer

    def get_queryset(self):
        from base.models import Team
        return Team.objects.none()

    def post(self, request, pk):
        from base.models import Team
        from base.team_permissions import revoke_workspace_admin

        team = get_object_or_404(Team, pk=pk)
        if team.owner_id == request.user.id:
            return Response({'error': 'Owner cannot leave. Transfer ownership or delete the team.'}, status=status.HTTP_400_BAD_REQUEST)
        if not team.members.filter(pk=request.user.id).exists():
            return Response({'error': 'You are not a member of this team.'}, status=status.HTTP_400_BAD_REQUEST)
        revoke_workspace_admin(team, request.user)
        team.members.remove(request.user)
        return Response({'message': 'You left the team.'})


class TeamRemoveMemberView(GenericAPIView):
    """Remove a member from the team (owner or workspace admin)."""
    permission_classes = [permissions.IsAuthenticated]
    serializer_class = serializers.Serializer

    def get_queryset(self):
        from base.models import Team
        return Team.objects.none()

    def post(self, request, pk):
        from base.models import Team
        from base.team_permissions import revoke_workspace_admin, user_can_manage_team_members

        team = get_object_or_404(Team, pk=pk)
        if not user_can_manage_team_members(request.user, team):
            return Response({'error': 'Only the workspace owner or admin can remove members.'}, status=status.HTTP_403_FORBIDDEN)
        user_id = request.data.get('user_id')
        if not user_id:
            return Response({'error': 'user_id is required.'}, status=status.HTTP_400_BAD_REQUEST)
        if str(team.owner_id) == str(user_id):
            return Response({'error': 'Cannot remove the owner.'}, status=status.HTTP_400_BAD_REQUEST)
        member = team.members.filter(pk=user_id).first()
        if not member:
            return Response({'error': 'User is not a member of this team.'}, status=status.HTTP_400_BAD_REQUEST)
        revoke_workspace_admin(team, member)
        team.members.remove(member)
        return Response({'message': 'Member removed.'})


class TeamWorkspaceAdminGrantView(GenericAPIView):
    """Grant or update scoped workspace permissions for a member (owner only)."""
    permission_classes = [permissions.IsAuthenticated]
    serializer_class = serializers.Serializer

    def get_queryset(self):
        from base.models import Team
        return Team.objects.none()

    def post(self, request, pk):
        from base.models import Team
        from base.team_permissions import upsert_delegation, user_is_team_owner
        from monitoring.audit import audit_from_request

        team = get_object_or_404(Team, pk=pk)
        if not user_is_team_owner(request.user, team):
            return Response({'error': 'Only the workspace owner can manage delegated permissions.'}, status=status.HTTP_403_FORBIDDEN)
        user_id = request.data.get('user_id')
        if not user_id:
            return Response({'error': 'user_id is required.'}, status=status.HTTP_400_BAD_REQUEST)
        if str(team.owner_id) == str(user_id):
            return Response({'error': 'The workspace owner already has full access.'}, status=status.HTTP_400_BAD_REQUEST)
        member = team.members.filter(pk=user_id).first()
        if not member:
            return Response({'error': 'User must be a workspace member first.'}, status=status.HTTP_400_BAD_REQUEST)
        permissions_raw = request.data.get('permissions')
        grant, created, permissions = upsert_delegation(
            team=team,
            user=member,
            granted_by=request.user,
            permissions_raw=permissions_raw,
        )
        if grant is None:
            audit_from_request(
                request,
                event_type="workspace.admin.revoked",
                summary=f"Revoked all delegated permissions from {member.email}",
                team=team,
                resource_type="user",
                resource_id=str(member.pk),
                metadata={"revoked_user_email": member.email, "permissions": permissions},
            )
            return Response({'message': 'Delegated permissions removed.', 'permissions': permissions})
        event_type = "workspace.admin.granted" if created else "workspace.permissions.updated"
        audit_from_request(
            request,
            event_type=event_type,
            summary=f"{'Granted' if created else 'Updated'} workspace permissions for {member.email}",
            team=team,
            resource_type="user",
            resource_id=str(member.pk),
            metadata={"user_email": member.email, "permissions": permissions},
        )
        return Response({
            'message': f"Permissions {'granted' if created else 'updated'} for {member.get_full_name() or member.email}.",
            'user_id': str(member.pk),
            'permissions': permissions,
        }, status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)


class TeamWorkspaceAdminRevokeView(GenericAPIView):
    """Revoke workspace admin from a member (owner only)."""
    permission_classes = [permissions.IsAuthenticated]
    serializer_class = serializers.Serializer

    def get_queryset(self):
        from base.models import Team
        return Team.objects.none()

    def post(self, request, pk):
        from base.models import Team
        from base.team_permissions import revoke_workspace_admin, user_is_team_owner
        from monitoring.audit import audit_from_request

        team = get_object_or_404(Team, pk=pk)
        if not user_is_team_owner(request.user, team):
            return Response({'error': 'Only the workspace owner can revoke admin access.'}, status=status.HTTP_403_FORBIDDEN)
        user_id = request.data.get('user_id')
        if not user_id:
            return Response({'error': 'user_id is required.'}, status=status.HTTP_400_BAD_REQUEST)
        member = team.members.filter(pk=user_id).first()
        if not member:
            return Response({'error': 'User is not a member of this team.'}, status=status.HTTP_400_BAD_REQUEST)
        if not revoke_workspace_admin(team, member):
            return Response({'error': 'User is not a workspace admin.'}, status=status.HTTP_400_BAD_REQUEST)
        audit_from_request(
            request,
            event_type="workspace.admin.revoked",
            summary=f"Revoked workspace admin from {member.email}",
            team=team,
            resource_type="user",
            resource_id=str(member.pk),
            metadata={"revoked_user_email": member.email},
        )
        return Response({'message': 'Workspace admin access revoked.'})


class TeamPermissionScopesView(GenericAPIView):
    """List available scoped delegation permissions (for owner UI)."""
    permission_classes = [permissions.IsAuthenticated]
    serializer_class = serializers.Serializer

    def get_queryset(self):
        from base.models import Team
        return Team.objects.none()

    def get(self, request):
        from base.workspace_permissions import OWNER_ONLY_NOTE, permission_scopes_metadata
        return Response({
            "scopes": permission_scopes_metadata(),
            "owner_only_note": OWNER_ONLY_NOTE,
        })


class NewsletterSubscribeView(GenericAPIView):
    """
    Public endpoint for newsletter subscription from marketing site.
    No authentication required.
    """
    permission_classes = [permissions.AllowAny]
    serializer_class = NewsletterSubscribeSerializer

    def get_client_ip(self, request):
        """Extract client IP address from request"""
        x_forwarded_for = request.META.get('HTTP_X_FORWARDED_FOR')
        if x_forwarded_for:
            ip = x_forwarded_for.split(',')[0]
        else:
            ip = request.META.get('REMOTE_ADDR')
        return ip

    @swagger_auto_schema(
        operation_description="Subscribe to newsletter",
        request_body=openapi.Schema(
            type=openapi.TYPE_OBJECT,
            required=['email'],
            properties={
                'email': openapi.Schema(type=openapi.TYPE_STRING, format='email', description='Email address'),
            },
        ),
        responses={
            201: openapi.Response(
                description="Subscribed successfully",
                schema=openapi.Schema(
                    type=openapi.TYPE_OBJECT,
                    properties={
                        'ok': openapi.Schema(type=openapi.TYPE_BOOLEAN),
                        'message': openapi.Schema(type=openapi.TYPE_STRING),
                    }
                )
            ),
            400: openapi.Response(description="Invalid email or already subscribed"),
        }
    )
    def post(self, request):
        from base.models import NewsletterSubscription

        serializer = self.get_serializer(data=request.data)
        
        if not serializer.is_valid():
            return Response({
                'ok': False,
                'error': serializer.errors.get('email', ['Invalid email'])[0]
            }, status=status.HTTP_400_BAD_REQUEST)
        
        email = serializer.validated_data['email']
        
        # Check if already exists and is active
        existing = NewsletterSubscription.objects.filter(email=email).first()
        if existing and existing.is_active:
            return Response({
                'ok': False,
                'error': 'Already subscribed'
            }, status=status.HTTP_400_BAD_REQUEST)
        
        # Create or reactivate subscription
        validated_data = serializer.validated_data.copy()
        validated_data['ip_address'] = self.get_client_ip(request)
        serializer.create(validated_data)
        
        return Response({
            'ok': True,
            'message': 'Subscribed successfully'
        }, status=status.HTTP_201_CREATED)


class ContactRequestView(GenericAPIView):
    """
    Public endpoint for demo/contact requests from marketing site.
    No authentication required.
    """
    permission_classes = [permissions.AllowAny]
    serializer_class = ContactRequestSerializer

    def get_client_ip(self, request):
        """Extract client IP address from request"""
        x_forwarded_for = request.META.get('HTTP_X_FORWARDED_FOR')
        if x_forwarded_for:
            ip = x_forwarded_for.split(',')[0]
        else:
            ip = request.META.get('REMOTE_ADDR')
        return ip

    @swagger_auto_schema(
        operation_description="Submit contact/demo request",
        request_body=openapi.Schema(
            type=openapi.TYPE_OBJECT,
            required=['email', 'company_size'],
            properties={
                'email': openapi.Schema(type=openapi.TYPE_STRING, format='email', description='Work email'),
                'company_size': openapi.Schema(
                    type=openapi.TYPE_STRING,
                    enum=['1-50', '51-200', '201-500', '501+'],
                    description='Company size range'
                ),
            },
        ),
        responses={
            201: openapi.Response(
                description="Request received",
                schema=openapi.Schema(
                    type=openapi.TYPE_OBJECT,
                    properties={
                        'ok': openapi.Schema(type=openapi.TYPE_BOOLEAN),
                        'message': openapi.Schema(type=openapi.TYPE_STRING),
                    }
                )
            ),
            400: openapi.Response(description="Invalid data"),
        }
    )
    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        
        if not serializer.is_valid():
            # Extract first error message
            errors = serializer.errors
            if 'email' in errors:
                error_msg = errors['email'][0]
            elif 'company_size' in errors:
                error_msg = errors['company_size'][0]
            else:
                error_msg = 'Invalid data'
            
            return Response({
                'ok': False,
                'error': error_msg
            }, status=status.HTTP_400_BAD_REQUEST)
        
        # Create contact request
        validated_data = serializer.validated_data.copy()
        validated_data['ip_address'] = self.get_client_ip(request)
        contact = serializer.create(validated_data)
        _email_marketing_contact_request(contact)

        return Response({
            'ok': True,
            'message': 'Request received'
        }, status=status.HTTP_201_CREATED)
