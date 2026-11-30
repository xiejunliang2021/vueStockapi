from django.urls import include, path
from rest_framework.routers import DefaultRouter

from .views import (
    ConvertNodesPreviewView,
    PublicSubscriptionView,
    SubscriptionProfileViewSet,
)

router = DefaultRouter()
router.register(r"profiles", SubscriptionProfileViewSet, basename="profile")

urlpatterns = [
    # 后台管理 API: /api/profiles/ & /api/profiles/<id>/
    path("", include(router.urls)),

    # 即时预览转换 API: POST /api/convert/
    path("convert/", ConvertNodesPreviewView.as_view(), name="nodes-convert"),

    # 公共订阅接口: GET /api/sub/<uuid:token>/
    path("sub/<uuid:token>/", PublicSubscriptionView.as_view(), name="subscription-sub"),
    path("sub/<uuid:token>", PublicSubscriptionView.as_view()),
]
