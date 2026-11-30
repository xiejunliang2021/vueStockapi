import os
from django.conf import settings
from django.urls import reverse
from rest_framework import serializers

from .models import SubscriptionProfile
from .services.node_transformer import NodeTransformer
from .services.dedup_service import clean_profile_fields


class SubscriptionProfileSerializer(serializers.ModelSerializer):
    """
    订阅配置序列化器
    自动动态拼接客户端拉取所需的完整公网订阅 URL
    """
    subscription_url = serializers.SerializerMethodField(help_text="客户端拉取的完整订阅地址")
    node_count = serializers.SerializerMethodField(help_text="当前配置生成的组合节点预估数量")

    class Meta:
        model = SubscriptionProfile
        fields = [
            "id",
            "token",
            "name",
            "raw_nodes",
            "preferred_domains",
            "preferred_ips",
            "is_active",
            "subscription_url",
            "node_count",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "token", "created_at", "updated_at"]

    def validate(self, attrs):
        attrs.update(clean_profile_fields(
            raw_nodes=attrs.get("raw_nodes", ""),
            preferred_domains=attrs.get("preferred_domains", ""),
            preferred_ips=attrs.get("preferred_ips", ""),
        ))
        return attrs

    def get_subscription_url(self, obj) -> str:
        request = self.context.get("request")
        sub_base_url = (
            getattr(settings, "SUB_BASE_URL", "")
            or os.getenv("SUB_BASE_URL", "")
        ).strip()

        try:
            sub_path = reverse("subscription-sub", kwargs={"token": str(obj.token)})
        except Exception:
            sub_path = f"/api/sub/{obj.token}/"

        if sub_base_url:
            return f"{sub_base_url.rstrip('/')}{sub_path}"
        if request is not None:
            return request.build_absolute_uri(sub_path)
        return sub_path

    def get_node_count(self, obj) -> int:
        nodes = NodeTransformer.extract_raw_nodes(obj.raw_nodes or "")
        targets = NodeTransformer.extract_targets(
            preferred_domains=obj.preferred_domains or "",
            preferred_ips=obj.preferred_ips or ""
        )
        if not nodes:
            return 0
        if not targets:
            return len(nodes)
        return len(nodes) * len(targets)


class NodeConvertPreviewSerializer(serializers.Serializer):
    """
    即时转换预览请求参数验证器
    """
    raw_nodes = serializers.CharField(
        required=True,
        allow_blank=False,
        help_text="原始节点列表，多行文本（支持 vless://, vmess:// 等）"
    )
    targets = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        default=list,
        help_text="优选 IP / 域名数组"
    )
    preferred_domains = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        help_text="优选域名列表（多行文本）"
    )
    preferred_ips = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        help_text="优选 IP 列表（多行文本）"
    )
