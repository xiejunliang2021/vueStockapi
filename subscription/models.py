import uuid
from django.db import models


class SubscriptionProfile(models.Model):
    token = models.UUIDField(
        default=uuid.uuid4,
        unique=True,
        db_index=True,
        editable=False,
        verbose_name="订阅Token"
    )
    name = models.CharField(
        max_length=100,
        verbose_name="配置备注",
        help_text="如：家庭订阅、手机专用等"
    )
    raw_nodes = models.TextField(
        blank=True,
        default="",
        verbose_name="原始节点列表",
        help_text="支持多行，vless://, vmess:// 等"
    )
    preferred_domains = models.TextField(
        blank=True,
        default="",
        verbose_name="优选域名列表",
        help_text="支持多行，支持带端口，如 cf.example.com:8443"
    )
    preferred_ips = models.TextField(
        blank=True,
        default="",
        verbose_name="优选IP列表",
        help_text="支持多行，支持带端口，如 104.16.1.1:443"
    )
    is_active = models.BooleanField(
        default=True,
        verbose_name="是否启用"
    )
    created_at = models.DateTimeField(
        auto_now_add=True,
        verbose_name="创建时间"
    )
    updated_at = models.DateTimeField(
        auto_now=True,
        verbose_name="更新时间"
    )

    class Meta:
        db_table = "subscription_profile"
        verbose_name = "订阅配置"
        verbose_name_plural = "订阅配置"
        ordering = ["-created_at"]

    def __str__(self):
        status = "启用" if self.is_active else "禁用"
        return f"{self.name} ({status}) - {self.token}"
