import logging
import uuid
from django.http import HttpResponse, HttpResponseNotFound
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import SubscriptionProfile
from .serializers import NodeConvertPreviewSerializer, SubscriptionProfileSerializer
from .services.node_transformer import NodeTransformer

logger = logging.getLogger(__name__)


class SubscriptionProfileViewSet(viewsets.ModelViewSet):
    """
    订阅配置管理 RESTful API (供 Vue3 后台管理)
    - GET /api/profiles/：获取配置列表
    - POST /api/profiles/：创建新配置
    - GET /api/profiles/<id>/：获取单项配置详情
    - PUT/PATCH /api/profiles/<id>/：更新配置
    - DELETE /api/profiles/<id>/：删除配置
    """
    queryset = SubscriptionProfile.objects.all()
    serializer_class = SubscriptionProfileSerializer
    permission_classes = [IsAuthenticated]
    @action(detail=True, methods=['post'], permission_classes=[IsAuthenticated])
    def refresh_token(self, request, pk=None):
        """后端自动生成新的 UUID4，并更新更新时间"""
        profile = self.get_object()
        profile.token = uuid.uuid4()
        profile.save(update_fields=['token', 'updated_at'])
        serializer = self.get_serializer(profile)
        return Response(serializer.data)



class ConvertNodesPreviewView(APIView):
    """
    即时预览转换结果 (供 Vue3 后台管理 / 调试)
    - POST /api/convert/
    传入 raw_nodes 和 targets/preferred_domains/preferred_ips，
    直接返回组合后的节点数组及 Base64 字符串，不强制入库。
    """
    permission_classes = [AllowAny]

    def post(self, request):
        serializer = NodeConvertPreviewSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        raw_nodes = data.get("raw_nodes", "")
        targets = data.get("targets", [])
        preferred_domains = data.get("preferred_domains", "")
        preferred_ips = data.get("preferred_ips", "")

        try:
            nodes = NodeTransformer.transform_matrix(
                raw_nodes=raw_nodes,
                preferred_domains=preferred_domains,
                preferred_ips=preferred_ips,
                targets=targets
            )
            base64_str = NodeTransformer.to_subscription_base64(nodes)
            return Response(
                {
                    "count": len(nodes),
                    "nodes": nodes,
                    "subscription_base64": base64_str,
                },
                status=status.HTTP_200_OK
            )
        except Exception as e:
            logger.error("Convert preview error: %s", e, exc_info=True)
            return Response(
                {"error": f"节点转换失败: {str(e)}"},
                status=status.HTTP_400_BAD_REQUEST
            )


class PublicSubscriptionView(APIView):
    """
    公共订阅接口 (供客户端如 v2rayN、Clash、Shadowrocket 拉取)
    - GET /api/sub/<uuid:token>/
    公开可访问，读取该 Profile 数据，实时调用 NodeTransformer 生成节点，
    以 utf-8 编码为 Base64 字符串后，作为纯文本 (text/plain) 返回给客户端；
    若 Profile 不存在或被禁用，返回 404。
    """
    permission_classes = [AllowAny]
    authentication_classes = []  # 客户端订阅拉取无需 Bearer / JWT 认证

    def get(self, request, token):
        try:
            profile = SubscriptionProfile.objects.get(token=token, is_active=True)
        except SubscriptionProfile.DoesNotExist:
            return HttpResponseNotFound(
                "Subscription profile not found or is currently inactive.",
                content_type="text/plain; charset=utf-8"
            )

        try:
            nodes = NodeTransformer.transform_matrix(
                raw_nodes=profile.raw_nodes,
                preferred_domains=profile.preferred_domains,
                preferred_ips=profile.preferred_ips
            )
            base64_str = NodeTransformer.to_subscription_base64(nodes)

            response = HttpResponse(
                base64_str,
                content_type="text/plain; charset=utf-8"
            )
            # 设置通用订阅响应头
            response["Subscription-Userinfo"] = "upload=0; download=0; total=1073741824000; expire=0"
            response["Profile-Update-Interval"] = "24"
            response["Content-Disposition"] = f'inline; filename="{profile.token}.txt"'
            return response
        except Exception as e:
            logger.error("Public subscription generation error for token %s: %s", token, e, exc_info=True)
            return HttpResponse(
                f"Error generating subscription: {str(e)}",
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
                content_type="text/plain; charset=utf-8"
            )
