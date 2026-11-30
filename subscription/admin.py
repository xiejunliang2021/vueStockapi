from django.contrib import admin
from .models import SubscriptionProfile


@admin.register(SubscriptionProfile)
class SubscriptionProfileAdmin(admin.ModelAdmin):
    list_display = ("name", "token", "is_active", "created_at", "updated_at")
    list_filter = ("is_active", "created_at")
    search_fields = ("name", "token", "raw_nodes", "preferred_domains", "preferred_ips")
    readonly_fields = ("token", "created_at", "updated_at")
