from django.contrib import admin

from .models import UserProfile


@admin.register(UserProfile)
class UserProfileAdmin(admin.ModelAdmin):
    """Provide controlled administrative access to profile data."""

    list_display = ("user", "full_name", "phone", "active", "created_at", "updated_at")
    list_filter = ("active",)
    search_fields = ("user__username", "user__email", "full_name", "phone")
    readonly_fields = ("created_at", "updated_at")
