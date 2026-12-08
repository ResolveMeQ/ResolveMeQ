import os
import uuid
from datetime import timedelta
from io import BytesIO

from PIL import Image
from django.conf import settings
from django.contrib.auth.models import AbstractBaseUser, PermissionsMixin
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.validators import FileExtensionValidator
from django.core.validators import RegexValidator
from django.db import models
from django.utils import timezone
from django.utils.crypto import constant_time_compare
from django.utils.translation import gettext_lazy as _

from .manager import UserManager
from .utils import generate_secure_code


def profile_image_path(instance, filename):
    """Generate upload path for profile images"""
    try:
        user_id = instance.user.id if instance.user else 'unknown'
        return f"profiles/{user_id}/{filename}"
    except (AttributeError, Profile.user.RelatedObjectDoesNotExist):
        return f"profiles/temp/{filename}"


def validate_image_size(image):
    """
    Validate image file size (max 5MB).
    """
    max_size = 5 * 1024 * 1024  # 5MB
    if image.size > max_size:
        raise ValidationError(_('Image file size cannot exceed 5MB.'))


class User(AbstractBaseUser, PermissionsMixin):
    """
    Custom User model that extends AbstractBaseUser and PermissionsMixin.
    Uses email as the unique identifier instead of username.
    """

    id = models.UUIDField(
        primary_key=True,
        default=uuid.uuid4,
        editable=False,
        help_text=_("Unique identifier for the user")
    )

    email = models.EmailField(
        _("email address"),
        unique=True,
        error_messages={
            'unique': _("A user with that email already exists."),
        },
        help_text=_("Required. Enter a valid email address.")
    )

    username = models.CharField(
        _("username"),
        max_length=150,
        unique=True,
        validators=[
            RegexValidator(
                regex=r'^[\w.@+-]+$',
                message=_(
                    'Enter a valid username. This value may contain only letters, numbers, and @/./+/-/_ characters.')
            )
        ],
        help_text=_("Required. 150 characters or fewer. Letters, digits and @/./+/-/_ only."),
        error_messages={
            'unique': _("A user with that username already exists."),
        }
    )

    first_name = models.CharField(
        _("first name"),
        max_length=150,
        blank=True,
        help_text=_("User's first name")
    )

    last_name = models.CharField(
        _("last name"),
        max_length=150,
        blank=True,
        help_text=_("User's last name")
    )

    secure_code = models.CharField(
        _("secure code"),
        max_length=6,
        null=True,
        blank=True,
        help_text=_("Auto-generated secure code for user verification")
    )

    secure_code_expiry = models.DateTimeField(verbose_name=_("secure code expiry"),
                                              help_text=_("The date and time when the secure code expires"), blank=True,
                                              null=True)

    is_active = models.BooleanField(
        _("active"),
        default=False,
        help_text=_(
            "Designates whether this user should be treated as active. "
            "Unselect this instead of deleting accounts."
        ),
    )

    is_staff = models.BooleanField(
        _("staff status"),
        default=False,
        help_text=_("Designates whether the user can log into this admin site."),
    )

    is_verified = models.BooleanField(
        _("verified"),
        default=False,
        help_text=_("Designates whether the user has verified their email address."),
    )

    is_platform_agent = models.BooleanField(
        _("platform support agent"),
        default=False,
        help_text=_(
            "ResolveMeQ support staff who can claim/reply to escalated tickets across any "
            "customer's team -- independent of is_staff (Django admin access)."
        ),
    )

    date_joined = models.DateTimeField(
        _("date joined"),
        default=timezone.now,
        help_text=_("The date and time when the user account was created")
    )

    last_login = models.DateTimeField(
        _("last login"),
        blank=True,
        null=True,
        help_text=_("The date and time of the user's last login")
    )

    google_sub = models.CharField(
        _("Google subject"),
        max_length=255,
        null=True,
        blank=True,
        unique=True,
        db_index=True,
        help_text=_("Stable Google account id (sub claim) when the user signs in with Google"),
    )

    objects = UserManager()

    USERNAME_FIELD = 'email'
    REQUIRED_FIELDS = ['username']

    class Meta:
        verbose_name = _("User")
        verbose_name_plural = _("Users")
        indexes = [
            models.Index(fields=['email']),
            models.Index(fields=['secure_code']),
            models.Index(fields=['is_active', 'is_staff']),
        ]

    def __str__(self):
        return self.email

    def clean(self):
        super().clean()
        self.email = self.__class__.objects.normalize_email(self.email)

    def save(self, *args, **kwargs):
        if not self.pk and not self.secure_code:
            self.secure_code = generate_secure_code()
            self.secure_code_expiry = timezone.now() + timedelta(minutes=10)

        self.email = self.__class__.objects.normalize_email(self.email)

        super().save(*args, **kwargs)

    @property
    def full_name(self):
        """Return the user's full name."""
        return f"{self.first_name} {self.last_name}".strip()

    def get_short_name(self):
        """Return the user's first name."""
        return self.first_name

    def get_full_name(self):
        """Return the user's full name."""
        return self.full_name

    def activate(self):
        """Activate the user account."""
        self.is_active = True
        self.is_verified = True
        self.save(update_fields=['is_active', 'is_verified'])

    def deactivate(self):
        """Deactivate the user account."""
        self.is_active = False
        self.save(update_fields=['is_active'])

    def verify_user(self, secure_code=None):
        """Verify the user account."""
        if self.is_verified:
            raise ValueError(_("User is already verified."))
        if secure_code is None:
            raise ValueError(_("Secure code is required for verification."))
        if not constant_time_compare(str(self.secure_code), str(secure_code)):
            raise ValueError(_("Invalid secure code."))
        if self.secure_code_expiry < timezone.now():
            self.secure_code = None
            self.secure_code_expiry = None
            self.save(update_fields=['secure_code', 'secure_code_expiry'])
            raise ValueError(_("Secure code has expired."))

        self.is_verified = True
        self.is_active = True
        self.secure_code = None
        self.secure_code_expiry = None
        self.save(update_fields=['is_verified', 'is_active', 'secure_code', 'secure_code_expiry'])
        self.refresh_from_db()

    def check_user_is_verified(self, secure_code=None) -> bool:
        """
        Check if the user is verified, attempting verification if needed.
        :param secure_code: The secure code for verification (required if not already verified)
        :return: True if the user is verified, False otherwise.
        """
        if self.is_verified:
            return True

        if secure_code is None:
            return False

        try:
            self.verify_user(secure_code)
            return True
        except ValueError:
            self.secure_code = generate_secure_code()
            self.secure_code_expiry = timezone.now() + timedelta(minutes=15)
            self.save(update_fields=['secure_code', 'secure_code_expiry'])
            return False

    def generate_new_secure_code(self):
        """Generate a new secure code for the user."""
        self.secure_code = generate_secure_code()
        self.secure_code_expiry = timezone.now() + timedelta(minutes=5)
        self.save(update_fields=['secure_code', 'secure_code_expiry'])
        return  self.secure_code


class Profile(models.Model):
    """
Profile model that extends the User model with additional fields.
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False, unique=True,
                          help_text=_("Unique identifier for the user")
                          )

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='profile', verbose_name='User',
                                help_text="The user associated with this profile")

    bio = models.TextField(null=True, blank=True, verbose_name='About yourself',
                           help_text="A brief biography or description of the user")

    profile_image = models.ImageField(
        _('profile image'),
        upload_to=profile_image_path,
        blank=True,
        null=True,
        validators=[
            FileExtensionValidator(
                allowed_extensions=['jpg', 'jpeg', 'png', 'webp']
            ),
            validate_image_size
        ],
        help_text=_('Upload a profile image (JPG, PNG, WebP). Max size: 5MB.')
    )

    thumbnail = models.ImageField(
        _('thumbnail'),
        upload_to=profile_image_path,
        blank=True,
        null=True,
        editable=False
    )

    location = models.CharField(max_length=300, verbose_name='Location', blank=True, default='',
                                help_text="The location of the user, e.g., country or city")

    city = models.CharField(max_length=300, verbose_name='City', blank=True, default='',
                            help_text="The city where the user resides")

    # Optional Slack identity for users who connect Slack.
    # Stored on Profile (not User) to avoid polluting auth fields and to support multiple identity providers later.
    slack_user_id = models.CharField(
        max_length=32,
        blank=True,
        default="",
        db_index=True,
        help_text=_("Slack member ID (e.g. U123...) for DM and attribution; optional"),
    )
    slack_team_id = models.CharField(
        max_length=32,
        blank=True,
        default="",
        db_index=True,
        help_text=_("Slack workspace ID (T123...) this user is linked to; optional"),
    )

    # Optional Microsoft Teams identity, same rationale as the Slack fields above.
    teams_aad_object_id = models.CharField(
        max_length=64,
        blank=True,
        default="",
        db_index=True,
        help_text=_("Teams/AAD object id for proactive messaging; optional"),
    )
    teams_tenant_id = models.CharField(
        max_length=64,
        blank=True,
        default="",
        db_index=True,
        help_text=_("AAD tenant id this user is linked to; optional"),
    )
    teams_conversation_id = models.CharField(
        max_length=256,
        blank=True,
        default="",
        help_text=_("Cached 1:1 conversation id for this user, avoids re-creating it on every notify"),
    )

    OPS_ROLE_CHOICES = [
        ("", "General"),
        ("it", "IT Support"),
        ("hr", "HR"),
        ("facilities", "Facilities"),
        ("security", "Security"),
    ]
    ops_role = models.CharField(
        max_length=20,
        choices=OPS_ROLE_CHOICES,
        blank=True,
        default="",
        help_text=_("Workflow step claim routing — which playbook steps this user can claim."),
    )

    def __str__(self):
        return self.user.username

    def save(self, *args, **kwargs):
        if self.pk:
            try:
                old_profile = Profile.objects.get(pk=self.pk)
                if old_profile.profile_image != self.profile_image:
                    self.delete_old_images(old_profile)
            except Profile.DoesNotExist:
                pass

        super().save(*args, **kwargs)

        # Generate thumbnail after saving
        if self.profile_image:
            self.create_thumbnail()

    def delete_old_images(self, old_profile):
        """Delete old profile images and thumbnails."""
        if old_profile.profile_image:
            if default_storage.exists(old_profile.profile_image.name):
                default_storage.delete(old_profile.profile_image.name)

        if old_profile.thumbnail:
            if default_storage.exists(old_profile.thumbnail.name):
                default_storage.delete(old_profile.thumbnail.name)

    def create_thumbnail(self, size=(150, 150)):
        """
        Create a thumbnail from the profile image.
        """
        if not self.profile_image:
            return

        try:
            image = Image.open(self.profile_image.path)

            if image.mode in ('RGBA', 'LA', 'P'):
                background = Image.new('RGB', image.size, (255, 255, 255))
                if image.mode == 'P':
                    image = image.convert('RGBA')
                background.paste(image, mask=image.split()[-1] if image.mode == 'RGBA' else None)
                image = background

            image.thumbnail(size, Image.Resampling.LANCZOS)

            thumb_io = BytesIO()
            image.save(thumb_io, format='JPEG', quality=85, optimize=True)
            thumb_io.seek(0)

            thumb_name = f"thumb_{os.path.basename(self.profile_image.name)}"
            thumb_path = f"profiles/{self.user.id}/{thumb_name}"

            self.thumbnail.save(
                thumb_path,
                ContentFile(thumb_io.read()),
                save=False
            )

            Profile.objects.filter(pk=self.pk).update(thumbnail=self.thumbnail)

        except Exception as e:
            import logging
            logger = logging.getLogger(__name__)
            logger.error(f"Error creating thumbnail for user {self.user.id}: {str(e)}")

    def get_profile_image_url(self):
        """Get profile image URL with fallback to default."""
        if self.profile_image:
            return self.profile_image.url
        return self.get_default_image_url()

    def get_thumbnail_url(self):
        """Get thumbnail URL with fallback to default."""
        if self.thumbnail:
            return self.thumbnail.url
        return self.get_default_image_url()

    def get_default_image_url(self):
        """Return default profile image URL."""
        return f"{settings.STATIC_URL}images/default-profile.png"

    def delete_images(self):
        """Delete all associated images."""
        if self.profile_image:
            if default_storage.exists(self.profile_image.name):
                default_storage.delete(self.profile_image.name)

        if self.thumbnail:
            if default_storage.exists(self.thumbnail.name):
                default_storage.delete(self.thumbnail.name)

    def delete(self, *args, **kwargs):
        """Override delete to clean up image files."""
        self.delete_images()
        super().delete(*args, **kwargs)


class Team(models.Model):
    """
    Team model for organizing users into groups.
    """
    id = models.UUIDField(
        primary_key=True,
        default=uuid.uuid4,
        editable=False,
        help_text=_("Unique identifier for the team")
    )

    name = models.CharField(
        _("team name"),
        max_length=200,
        unique=True,
        help_text=_("Name of the team")
    )

    description = models.TextField(
        _("description"),
        blank=True,
        help_text=_("Description of the team's purpose and responsibilities")
    )

    department = models.CharField(
        _("department"),
        max_length=100,
        blank=True,
        help_text=_("Department the team belongs to")
    )

    location = models.CharField(
        _("location"),
        max_length=200,
        blank=True,
        help_text=_("Physical or virtual location of the team")
    )

    owner = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='owned_teams',
        verbose_name=_("team owner"),
        help_text=_("User who owns this team and can invite/remove members")
    )

    lead = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='led_teams',
        verbose_name=_("team lead"),
        help_text=_("User who leads this team")
    )

    members = models.ManyToManyField(
        User,
        related_name='teams',
        blank=True,
        verbose_name=_("team members"),
        help_text=_("Users who are members of this team")
    )

    is_active = models.BooleanField(
        _("active"),
        default=True,
        help_text=_("Whether this team is currently active")
    )

    TEAM_KIND_WORKSPACE = "workspace"
    TEAM_KIND_MSP = "msp"
    TEAM_KIND_MSP_CLIENT = "msp_client"
    TEAM_KIND_CHOICES = [
        (TEAM_KIND_WORKSPACE, _("Workspace")),
        (TEAM_KIND_MSP, _("MSP hub")),
        (TEAM_KIND_MSP_CLIENT, _("MSP client")),
    ]
    team_kind = models.CharField(
        max_length=16,
        choices=TEAM_KIND_CHOICES,
        default=TEAM_KIND_WORKSPACE,
        help_text=_("MSP hub manages linked client workspaces (P3-5)."),
    )
    msp_parent = models.ForeignKey(
        "self",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="msp_clients",
        help_text=_("MSP hub team when team_kind is msp_client."),
    )

    verification_window_hours = models.PositiveIntegerField(
        default=48,
        help_text=_(
            "Hours to wait for an explicit “did this fix it?” reply before "
            "auto_confirmed_by_silence (Phase 2). Silence is not confirmation."
        ),
    )

    created_at = models.DateTimeField(
        _("created at"),
        auto_now_add=True,
        help_text=_("When the team was created")
    )

    updated_at = models.DateTimeField(
        _("updated at"),
        auto_now=True,
        help_text=_("When the team was last updated")
    )

    class Meta:
        verbose_name = _("Team")
        verbose_name_plural = _("Teams")
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['name']),
            models.Index(fields=['department']),
            models.Index(fields=['is_active']),
            models.Index(fields=['team_kind', 'msp_parent']),
        ]

    def __str__(self):
        return self.name

    @property
    def member_count(self):
        """Get the number of members in the team."""
        return self.members.count()

    @property
    def active_member_count(self):
        """Get the number of active members in the team."""
        return self.members.filter(is_active=True).count()


class TeamWorkspaceAdmin(models.Model):
    """
    Scoped workspace delegation granted by the owner.
    Each flag controls a distinct admin surface; billing and ownership stay with the owner.
    """
    team = models.ForeignKey(
        Team,
        on_delete=models.CASCADE,
        related_name="workspace_admin_grants",
    )
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="workspace_admin_grants",
    )
    granted_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="workspace_admins_granted",
    )
    can_manage_playbooks = models.BooleanField(
        default=True,
        help_text=_("Workflow templates and automation rules"),
    )
    can_manage_members = models.BooleanField(
        default=True,
        help_text=_("Invite/remove members and set ops roles"),
    )
    can_manage_integrations = models.BooleanField(
        default=False,
        help_text=_("Connect and disconnect integrations"),
    )
    can_manage_webhooks = models.BooleanField(
        default=False,
        help_text=_("Outbound webhook endpoints"),
    )
    can_manage_partner_api = models.BooleanField(
        default=False,
        help_text=_("Partner API keys"),
    )
    can_view_audit_log = models.BooleanField(
        default=False,
        help_text=_("Compliance audit log view and export"),
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = _("workspace admin")
        verbose_name_plural = _("workspace admins")
        constraints = [
            models.UniqueConstraint(fields=["team", "user"], name="uniq_team_workspace_admin"),
        ]
        indexes = [
            models.Index(fields=["team", "user"]),
        ]

    def __str__(self):
        return f"{self.user_id} admin of {self.team_id}"


class TeamInvitation(models.Model):
    """
    Invitation to join a team. Owner invites by email; invitee accepts or declines.
    """
    class Status(models.TextChoices):
        PENDING = 'pending', _('Pending')
        ACCEPTED = 'accepted', _('Accepted')
        DECLINED = 'declined', _('Declined')

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    team = models.ForeignKey(
        Team,
        on_delete=models.CASCADE,
        related_name='invitations',
        verbose_name=_("team"),
    )
    email = models.EmailField(_("invitee email"), max_length=254)
    invited_by = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='sent_team_invitations',
        verbose_name=_("invited by"),
    )
    status = models.CharField(
        _("status"),
        max_length=20,
        choices=Status.choices,
        default=Status.PENDING,
    )
    created_at = models.DateTimeField(_("created at"), auto_now_add=True)

    class Meta:
        verbose_name = _("Team invitation")
        verbose_name_plural = _("Team invitations")
        ordering = ['-created_at']
        constraints = [
            models.UniqueConstraint(
                fields=['team', 'email'],
                condition=models.Q(status='pending'),
                name='unique_pending_invitation_per_team_email',
            )
        ]

    def __str__(self):
        return f"{self.email} → {self.team.name} ({self.status})"


class UserPreferences(models.Model):
    """
    User preferences and settings model.
    """
    id = models.UUIDField(
        primary_key=True,
        default=uuid.uuid4,
        editable=False,
        help_text=_("Unique identifier")
    )

    user = models.OneToOneField(
        User,
        on_delete=models.CASCADE,
        related_name='preferences',
        verbose_name=_("user"),
        help_text=_("User associated with these preferences")
    )

    # Notification preferences
    email_notifications = models.BooleanField(
        _("email notifications"),
        default=True,
        help_text=_("Receive email notifications")
    )

    push_notifications = models.BooleanField(
        _("push notifications"),
        default=True,
        help_text=_("Receive push notifications")
    )

    ticket_updates = models.BooleanField(
        _("ticket updates"),
        default=True,
        help_text=_("Notify on ticket updates")
    )

    system_alerts = models.BooleanField(
        _("system alerts"),
        default=True,
        help_text=_("Receive system alerts")
    )

    daily_digest = models.BooleanField(
        _("daily digest"),
        default=False,
        help_text=_("Receive daily digest emails")
    )

    community_new_questions = models.BooleanField(
        _("community new questions"),
        default=True,
        help_text=_("Notify when new community questions are posted in your workspace")
    )

    community_answers = models.BooleanField(
        _("community answers"),
        default=True,
        help_text=_("Notify when your community questions or answers receive new answers/acceptance updates")
    )

    community_comments = models.BooleanField(
        _("community comments"),
        default=True,
        help_text=_("Notify when your community threads receive new comments")
    )

    community_mentions = models.BooleanField(
        _("community mentions"),
        default=True,
        help_text=_("Notify when someone @mentions you in community Q&A")
    )

    # General preferences
    timezone = models.CharField(
        _("timezone"),
        max_length=50,
        default='UTC',
        help_text=_("User's timezone")
    )

    language = models.CharField(
        _("language"),
        max_length=10,
        default='en',
        help_text=_("Preferred language")
    )

    theme = models.CharField(
        _("theme"),
        max_length=20,
        default='light',
        choices=[
            ('light', 'Light'),
            ('dark', 'Dark'),
            ('auto', 'Auto'),
        ],
        help_text=_("UI theme preference")
    )

    # Which team's plan/context the user is currently using (one active team at a time)
    active_team = models.ForeignKey(
        Team,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='users_with_active',
        verbose_name=_("active team"),
        help_text=_("Team context for usage and billing; user must be a member")
    )

    created_at = models.DateTimeField(
        _("created at"),
        auto_now_add=True,
        help_text=_("When preferences were created")
    )

    updated_at = models.DateTimeField(
        _("updated at"),
        auto_now=True,
        help_text=_("When preferences were last updated")
    )

    class Meta:
        verbose_name = _("User Preferences")
        verbose_name_plural = _("User Preferences")

    def __str__(self):
        return f"Preferences for {self.user.username}"


class Plan(models.Model):
    """
    Billing plan (Trial, Starter, Pro, Enterprise).
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False, unique=True)
    name = models.CharField(_("plan name"), max_length=50, unique=True)
    slug = models.SlugField(max_length=50, unique=True)
    is_trial = models.BooleanField(
        default=False,
        help_text=_('Free trial plan. No payment required.')
    )
    max_teams = models.PositiveIntegerField(_("max teams"), default=10)
    max_members = models.PositiveIntegerField(_("max members per plan"), default=50, help_text=_("Total seats"))
    max_agent_operations_per_month = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text=_(
            "Maximum AI agent operations (analyze, chat turn, etc.) per billing period. "
            "Null means unlimited (e.g. Enterprise)."
        ),
    )
    price_monthly = models.DecimalField(_("price monthly"), max_digits=10, decimal_places=2, default=0)
    price_yearly = models.DecimalField(_("price yearly"), max_digits=10, decimal_places=2, default=0)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['price_monthly']

    def __str__(self):
        return self.name


class AgentUsageMonthly(models.Model):
    """
    Counts billable AI agent operations per subscription billing period (or calendar month fallback).
    Scoped to the paying user (team owner / account holder).
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False, unique=True)
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='agent_usage_periods',
        verbose_name=_("billing account"),
    )
    period_start = models.DateTimeField()
    period_end = models.DateTimeField()
    operations_used = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = _("Agent usage (period)")
        verbose_name_plural = _("Agent usage (periods)")
        constraints = [
            models.UniqueConstraint(
                fields=['user', 'period_start'],
                name='unique_agent_usage_user_period',
            ),
        ]

    def __str__(self):
        return f"{self.user_id} {self.period_start.date()} — {self.operations_used} ops"


class Subscription(models.Model):
    """
    User/account subscription to a plan.
    """
    class Status(models.TextChoices):
        ACTIVE = 'active', _('Active')
        PAST_DUE = 'past_due', _('Past due')
        CANCELED = 'canceled', _('Canceled')
        TRIAL = 'trial', _('Trial')

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False, unique=True)
    user = models.OneToOneField(
        User,
        on_delete=models.CASCADE,
        related_name='subscription',
        verbose_name=_("user"),
    )
    plan = models.ForeignKey(
        Plan,
        on_delete=models.PROTECT,
        related_name='subscriptions',
        null=True,
        blank=True,
    )
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.ACTIVE,
    )
    current_period_start = models.DateTimeField(null=True, blank=True)
    current_period_end = models.DateTimeField(null=True, blank=True)
    gateway = models.CharField(
        max_length=32,
        blank=True,
        default='',
        help_text=_("Active payment provider code (e.g. dodo); empty if not linked"),
    )
    gateway_customer_id = models.CharField(max_length=255, blank=True, default='')
    gateway_subscription_id = models.CharField(max_length=255, blank=True, default='')
    trial_ends_at = models.DateTimeField(
        null=True, blank=True,
        help_text=_('When the free trial expires. Trial plan only.')
    )
    subscription_expired_notified_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=_('When we sent the subscription expired email/in-app notice (at most once).'),
    )
    subscription_welcome_notified_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=_('When we sent the subscription confirmed (welcome) notice.'),
    )
    subscription_renewed_notified_period_end = models.DateTimeField(
        null=True,
        blank=True,
        help_text=_('Period end we last sent a renewal notice for (dedupes webhooks/payments).'),
    )
    subscription_expiring_notified_for_end = models.DateTimeField(
        null=True,
        blank=True,
        help_text=_('Trial or period end date we sent an expiring-soon reminder for.'),
    )
    subscription_trial_started_notified_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=_('When we sent the free-trial-started notice (signup trial only).'),
    )
    subscription_past_due_notified_for_period_end = models.DateTimeField(
        null=True,
        blank=True,
        help_text=_('Billing period end we last sent a payment-failed / past-due notice for.'),
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = _("Subscription")
        verbose_name_plural = _("Subscriptions")

    def __str__(self):
        return f"{self.user.email} - {self.plan_id or 'No plan'}"

    @property
    def max_teams(self):
        return self.plan.max_teams if self.plan else getattr(settings, 'PLAN_MAX_TEAMS', 20)


class SubscriptionGrantLog(models.Model):
    """
    Audit trail when staff grant or extend a subscription outside self-serve checkout (comp, pilot, support).
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False, unique=True)
    recipient = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='subscription_grant_logs',
        verbose_name=_('recipient'),
    )
    granted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='subscription_grants_made',
        verbose_name=_('granted by'),
    )
    subscription = models.ForeignKey(
        Subscription,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='grant_logs',
    )
    plan = models.ForeignKey(
        Plan,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='grant_logs',
    )
    status_after = models.CharField(max_length=20, blank=True, default='')
    period_start = models.DateTimeField(null=True, blank=True)
    period_end = models.DateTimeField(null=True, blank=True)
    trial_ends_at = models.DateTimeField(null=True, blank=True)
    cleared_gateway = models.BooleanField(default=False)
    months_applied = models.PositiveSmallIntegerField(default=0)
    note = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = _('Subscription grant log')
        verbose_name_plural = _('Subscription grant logs')

    def __str__(self):
        return f'{self.recipient_id} ← {self.plan_id} @ {self.created_at}'


class Invoice(models.Model):
    """
    Transaction/payment record for a subscription period. Tracks user payments
    for audit, history, and receipts. Created from Dodo payment.succeeded
    webhooks or by syncing from Dodo when loading the Billing page.
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False, unique=True)
    subscription = models.ForeignKey(
        Subscription,
        on_delete=models.CASCADE,
        related_name='invoices',
    )
    amount = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    currency = models.CharField(max_length=3, default='USD')
    status = models.CharField(
        max_length=20,
        choices=[
            ('draft', _('Draft')),
            ('open', _('Open')),
            ('paid', _('Paid')),
            ('void', _('Void')),
        ],
        default='draft',
    )
    period_start = models.DateTimeField(null=True, blank=True)
    period_end = models.DateTimeField(null=True, blank=True)
    # unique=True enforces idempotency at the DB level (payment_sync.py previously relied on a
    # racy check-then-create). NOTE: verify no duplicate gateway_payment_id rows exist in prod
    # before deploying this migration, since the prior TOCTOU logic could have created some.
    gateway_payment_id = models.CharField(max_length=255, blank=True, null=True, unique=True)
    invoice_url = models.URLField(max_length=512, blank=True, null=True)
    pricing_type = models.CharField(max_length=32, default='subscription')  # subscription, one_time, etc.
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"Invoice {self.id} - {self.amount} {self.currency}"


class PlanGatewayProduct(models.Model):
    """
    Maps a local Plan to a subscription product created via a payment provider API.
    """
    class Gateway(models.TextChoices):
        DODO = 'dodo', _('Dodo Payments')

    class Interval(models.TextChoices):
        MONTHLY = 'monthly', _('Monthly')
        YEARLY = 'yearly', _('Yearly')

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False, unique=True)
    plan = models.ForeignKey(
        Plan,
        on_delete=models.CASCADE,
        related_name='gateway_products',
    )
    gateway = models.CharField(max_length=32, choices=Gateway.choices)
    interval = models.CharField(max_length=16, choices=Interval.choices)
    external_product_id = models.CharField(max_length=128)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['plan', 'gateway', 'interval'],
                name='uniq_base_plangatewayproduct_plan_gateway_interval',
            ),
        ]
        verbose_name = _('Plan gateway product')
        verbose_name_plural = _('Plan gateway products')

    def __str__(self):
        return f"{self.plan.slug} / {self.gateway} / {self.interval}"


class BillingWebhookDelivery(models.Model):
    """
    Idempotency record for processed webhook deliveries (e.g. Standard Webhooks webhook-id).
    """
    class Provider(models.TextChoices):
        DODO = 'dodo', _('Dodo Payments')

    id = models.BigAutoField(primary_key=True)
    delivery_id = models.CharField(max_length=255, unique=True)
    provider = models.CharField(max_length=32, choices=Provider.choices)
    event_type = models.CharField(max_length=128)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = _('Billing webhook delivery')
        verbose_name_plural = _('Billing webhook deliveries')

    def __str__(self):
        return f"{self.provider} {self.delivery_id[:16]}…"


class InAppNotification(models.Model):
    """
    In-app notification for the bell dropdown (ticket updates, assignments, etc.).
    """
    class Type(models.TextChoices):
        INFO = 'info', _('Info')
        SUCCESS = 'success', _('Success')
        WARNING = 'warning', _('Warning')
        ERROR = 'error', _('Error')

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False, unique=True)
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='in_app_notifications',
        verbose_name=_("user"),
    )
    type = models.CharField(
        max_length=20,
        choices=Type.choices,
        default=Type.INFO,
    )
    title = models.CharField(_("title"), max_length=255)
    message = models.TextField(_("message"), blank=True)
    link = models.CharField(_("link"), max_length=500, blank=True, help_text=_("Optional URL or path to open on click"))
    is_read = models.BooleanField(_("read"), default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = _("In-app notification")
        verbose_name_plural = _("In-app notifications")

    def __str__(self):
        return f"{self.title} ({self.user_id})"


class NewsletterSubscription(models.Model):
    """
    Newsletter subscription from marketing site.
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    email = models.EmailField(_("email"), unique=True, max_length=254)
    subscribed_at = models.DateTimeField(auto_now_add=True)
    is_active = models.BooleanField(_("active"), default=True)
    ip_address = models.GenericIPAddressField(_("IP address"), null=True, blank=True)

    class Meta:
        ordering = ['-subscribed_at']
        verbose_name = _("Newsletter subscription")
        verbose_name_plural = _("Newsletter subscriptions")

    def __str__(self):
        return self.email


class ContactRequest(models.Model):
    """
    Demo/Contact request from marketing site.
    """
    COMPANY_SIZE_CHOICES = [
        ('1-50', '1-50 employees'),
        ('51-200', '51-200 employees'),
        ('201-500', '201-500 employees'),
        ('501+', '501+ employees'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    email = models.EmailField(_("email"), max_length=254)
    company_size = models.CharField(_("company size"), max_length=10, choices=COMPANY_SIZE_CHOICES)
    requested_at = models.DateTimeField(auto_now_add=True)
    is_contacted = models.BooleanField(_("contacted"), default=False)
    ip_address = models.GenericIPAddressField(_("IP address"), null=True, blank=True)
    notes = models.TextField(_("notes"), blank=True)

    class Meta:
        ordering = ['-requested_at']
        verbose_name = _("Contact request")
        verbose_name_plural = _("Contact requests")

    def __str__(self):
        return f"{self.email} ({self.company_size})"


class BlogPost(models.Model):
    """
    Public marketing journal articles (ResolveMeQ blog).
    AI-generated posts are created daily via Celery; legacy posts can be seeded from static data.
    """

    slug = models.SlugField(_("slug"), max_length=220, unique=True)
    title = models.CharField(_("title"), max_length=300)
    excerpt = models.TextField(_("excerpt"), max_length=2000)
    body = models.TextField(_("body"), help_text=_("Markdown-ish body with ## and ### headings."))
    category = models.CharField(_("category"), max_length=100)
    read_time_minutes = models.PositiveSmallIntegerField(_("read time (minutes)"), default=10)
    image_url = models.URLField(
        _("hero image URL"),
        max_length=500,
        blank=True,
        null=True,
        help_text=_("Optional public https URL for hero/OG image; leave empty when none."),
    )
    author_name = models.CharField(_("author name"), max_length=120, blank=True, default="")
    published_at = models.DateField(_("published date"))
    is_published = models.BooleanField(_("published"), default=True)
    is_ai_generated = models.BooleanField(_("AI generated"), default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-published_at", "-created_at"]
        verbose_name = _("Blog post")
        verbose_name_plural = _("Blog posts")

    def __str__(self):
        return self.title

    @property
    def read_time_label(self) -> str:
        minutes = max(1, int(self.read_time_minutes or 1))
        return f"{minutes} min read"


class SupportContactSubmission(models.Model):
    """
    Logged-in portal user reached out via Contact support (e.g. Billing page).
    Stored for audit; linked to an escalated ticket when created from the portal.
    """
    class Status(models.TextChoices):
        OPEN = 'open', _('Open')
        IN_PROGRESS = 'in_progress', _('In progress')
        RESOLVED = 'resolved', _('Resolved')
        CLOSED = 'closed', _('Closed')

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='support_contact_submissions',
    )
    ticket = models.ForeignKey(
        'tickets.Ticket',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='support_contact_submissions',
        help_text=_('Escalated ticket created from this enquiry (portal billing form).'),
    )
    assigned_to = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='assigned_support_contact_submissions',
        help_text=_('Mirrors the linked ticket assignee when set.'),
    )
    status = models.CharField(
        _('status'),
        max_length=20,
        choices=Status.choices,
        default=Status.OPEN,
    )
    email = models.EmailField(_("submitter email"), max_length=254)
    subject = models.CharField(_("subject"), max_length=200, blank=True)
    message = models.TextField(_("message"))
    page_context = models.CharField(_("page"), max_length=64, default='billing', blank=True)
    ip_address = models.GenericIPAddressField(_("IP address"), null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = _("Support contact submission")
        verbose_name_plural = _("Support contact submissions")

    def __str__(self):
        return f"{self.email} — {self.created_at:%Y-%m-%d %H:%M}"

    @classmethod
    def status_from_ticket(cls, ticket) -> str:
        """Map linked ticket state to submission workflow status."""
        if ticket is None:
            return cls.Status.OPEN
        if (ticket.status or "").lower() == "resolved":
            return cls.Status.RESOLVED
        if ticket.claimed_at or ticket.assigned_to_id:
            return cls.Status.IN_PROGRESS
        return cls.Status.OPEN
