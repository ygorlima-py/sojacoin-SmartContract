from typing import Any

from django.conf import settings
from django.db import models


class UserProfile(models.Model):
    """Additional account data that belongs to one Django user."""

    # Django account that owns this profile.
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="profile",
    )
    # Optional name displayed in the SaaS interface.
    full_name = models.CharField(
        max_length=255,
        blank=True,
        help_text="The name displayed in the application.",
    )
    # Optional contact telephone number.
    phone = models.CharField(
        max_length=32,
        blank=True,
        help_text="An optional contact telephone number.",
    )
    # Profile status; access also requires the Django user to be active.
    active = models.BooleanField(
        default=True,
        help_text="Whether this profile may be used in the application.",
    )
    # Timestamp set when the profile is first created.
    created_at = models.DateTimeField(auto_now_add=True)
    # Timestamp refreshed whenever Django saves the profile.
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("user__username",)
        verbose_name = "user profile"
        verbose_name_plural = "user profiles"

    def __str__(self) -> str:
        """Return the display name or the linked username."""

        return self.full_name or self.user.get_username()
