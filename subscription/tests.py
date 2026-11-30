import base64
import json
import urllib.parse
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from .models import SubscriptionProfile
from .services.node_transformer import NodeTransformer

User = get_user_model()


class NodeTransformerTestCase(TestCase):
    """
    节点转换与矩阵组合核心服务单测
    """
    def setUp(self):
        self.raw_vless = (
            "vless://a1b2c3d4-e5f6-7890-abcd-ef1234567890@cf-worker.pages.dev:443"
            "?encryption=none&security=tls&type=ws&path=%2Fvless-ws#香港节点"
        )
        vmess_dict = {
            "v": "2",
            "ps": "日本节点",
            "add": "jp-worker.workers.dev",
            "port": 443,
            "id": "11112222-3333-4444-5555-666677778888",
            "aid": "0",
            "net": "ws",
            "type": "none",
            "host": "",
            "path": "/ws",
            "tls": "tls",
            "sni": ""
        }
        b64_json = base64.b64encode(json.dumps(vmess_dict).encode("utf-8")).decode("utf-8")
        self.raw_vmess = f"vmess://{b64_json}"

    def test_parse_target(self):
        # 1. 域名带端口
        t1 = NodeTransformer.parse_target("cf.example.com:8443")
        self.assertEqual(t1["host"], "cf.example.com")
        self.assertEqual(t1["port"], 8443)

        # 2. IPv4 带端口
        t2 = NodeTransformer.parse_target("104.16.1.1:2053")
        self.assertEqual(t2["host"], "104.16.1.1")
        self.assertEqual(t2["port"], 2053)

        # 3. 仅 IP 无端口
        t3 = NodeTransformer.parse_target("104.16.1.2")
        self.assertEqual(t3["host"], "104.16.1.2")
        self.assertIsNone(t3["port"])

        # 4. IPv6 带括号与端口
        t4 = NodeTransformer.parse_target("[2606:4700::1]:443")
        self.assertEqual(t4["host"], "2606:4700::1")
        self.assertEqual(t4["port"], 443)

        # 5. 带注释行
        t5 = NodeTransformer.parse_target("104.16.1.1:443 # 移动优选")
        self.assertEqual(t5["host"], "104.16.1.1")
        self.assertEqual(t5["port"], 443)

        # 6. 注释整行
        t6 = NodeTransformer.parse_target("# 这一行是注释")
        self.assertIsNone(t6)

    def test_vless_penetration_and_rename(self):
        target = NodeTransformer.parse_target("104.16.1.1:8443")
        new_node = NodeTransformer.transform_vless_node(self.raw_vless, target)

        parsed = urllib.parse.urlsplit(new_node)
        self.assertEqual(parsed.scheme, "vless")
        self.assertEqual(parsed.netloc, "a1b2c3d4-e5f6-7890-abcd-ef1234567890@104.16.1.1:8443")

        qs = dict(urllib.parse.parse_qsl(parsed.query))
        # 验证穿透备份规则：原地址备份至 host 和 sni
        self.assertEqual(qs.get("host"), "cf-worker.pages.dev")
        self.assertEqual(qs.get("sni"), "cf-worker.pages.dev")

        # 验证重命名：国家旗帜 + 原名称 + 优选标识
        fragment = urllib.parse.unquote(parsed.fragment)
        self.assertTrue(fragment.endswith(" 香港节点 [104.16.1.1:8443]"), fragment)
        self.assertNotIn("🇭🇰", fragment)  # 104.16.1.1 的真实归属不是香港

    def test_vmess_penetration_and_rename(self):
        target = NodeTransformer.parse_target("cf.speed.com:2096")
        new_node = NodeTransformer.transform_vmess_node(self.raw_vmess, target)

        self.assertTrue(new_node.startswith("vmess://"))
        b64_payload = new_node[len("vmess://"):]
        raw_json = base64.b64decode(b64_payload.encode("utf-8")).decode("utf-8")
        data = json.loads(raw_json)

        # 验证连接地址与端口已替换
        self.assertEqual(data["add"], "cf.speed.com")
        self.assertEqual(data["port"], 2096)

        # 验证穿透备份：原 add 写入 host 与 sni
        self.assertEqual(data["host"], "jp-worker.workers.dev")
        self.assertEqual(data["sni"], "jp-worker.workers.dev")

        # 验证名称追加：旗帜 + 原名称 + 优选标识
        self.assertTrue(data["ps"].endswith(" 日本节点 [cf.speed.com:2096]"), data["ps"])

    def test_cartesian_matrix_multiplication(self):
        raw_nodes = f"{self.raw_vless}\n{self.raw_vmess}"
        preferred_domains = "cf.example.com:8443"
        preferred_ips = "104.16.1.1:443\n104.16.1.2"

        # 2 个节点 x 3 个优选目标 = 6 个节点
        nodes = NodeTransformer.transform_matrix(
            raw_nodes=raw_nodes,
            preferred_domains=preferred_domains,
            preferred_ips=preferred_ips
        )
        self.assertEqual(len(nodes), 6)

        # 测试 Base64 输出与还原
        sub_b64 = NodeTransformer.to_subscription_base64(nodes)
        decoded = base64.b64decode(sub_b64.encode("utf-8")).decode("utf-8")
        lines = [line for line in decoded.splitlines() if line.strip()]
        self.assertEqual(len(lines), 6)


class SubscriptionAPITestCase(TestCase):
    """
    RESTful 管理接口与公开订阅分发接口测试
    """
    databases = {"default", "mysql"}

    def setUp(self):
        self.client = APIClient()
        self.user = User.objects.create_user(
            username="testadmin",
            password="testpassword123"
        )
        self.client.force_authenticate(user=self.user)

        self.sample_vless = (
            "vless://uuid-test@origin.example.com:443"
            "?encryption=none&security=tls&type=ws#Node1"
        )
        self.profile = SubscriptionProfile.objects.create(
            name="家庭优选订阅",
            raw_nodes=self.sample_vless,
            preferred_domains="cf.example.com:8443",
            preferred_ips="104.16.1.1:443",
            is_active=True
        )

    def test_profile_crud_endpoints(self):
        # 1. List
        res = self.client.get("/api/profiles/")
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        # 支持分页或直接列表
        results = res.data.get("results") if isinstance(res.data, dict) and "results" in res.data else res.data
        self.assertGreaterEqual(len(results), 1)

        # 2. Retrieve
        detail_res = self.client.get(f"/api/profiles/{self.profile.id}/")
        self.assertEqual(detail_res.status_code, status.HTTP_200_OK)
        self.assertEqual(detail_res.data["name"], "家庭优选订阅")
        self.assertIn("subscription_url", detail_res.data)
        self.assertEqual(detail_res.data["node_count"], 2)

        # 3. Create
        create_res = self.client.post("/api/profiles/", {
            "name": "公司订阅",
            "raw_nodes": self.sample_vless,
            "preferred_domains": "domain.com",
            "preferred_ips": "1.1.1.1",
            "is_active": True
        }, format="json")
        self.assertEqual(create_res.status_code, status.HTTP_201_CREATED)
        self.assertIn("token", create_res.data)
        new_id = create_res.data["id"]

        # 4. Update
        update_res = self.client.patch(f"/api/profiles/{new_id}/", {
            "name": "公司订阅-更新"
        }, format="json")
        self.assertEqual(update_res.status_code, status.HTTP_200_OK)
        self.assertEqual(update_res.data["name"], "公司订阅-更新")

        # 5. Delete
        del_res = self.client.delete(f"/api/profiles/{new_id}/")
        self.assertEqual(del_res.status_code, status.HTTP_204_NO_CONTENT)

    def test_instant_convert_preview_endpoint(self):
        payload = {
            "raw_nodes": self.sample_vless,
            "targets": ["104.16.1.1:443", "cf.example.com:8443"]
        }
        res = self.client.post("/api/convert/", payload, format="json")
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data["count"], 2)
        self.assertEqual(len(res.data["nodes"]), 2)
        self.assertTrue("subscription_base64" in res.data)

        # 解码验证
        decoded = base64.b64decode(res.data["subscription_base64"]).decode("utf-8")
        self.assertIn("104.16.1.1:443", decoded)
        self.assertIn("cf.example.com:8443", decoded)

    def test_public_subscription_endpoint(self):
        # 客户端拉取无需任何登录认证
        anon_client = APIClient()
        sub_url = f"/api/sub/{self.profile.token}/"

        res = anon_client.get(sub_url)
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertTrue(res.headers["Content-Type"].startswith("text/plain"))
        self.assertIn("Subscription-Userinfo", res.headers)

        # 解码内容并验证
        decoded = base64.b64decode(res.content).decode("utf-8")
        lines = [line.strip() for line in decoded.splitlines() if line.strip()]
        self.assertEqual(len(lines), 2)
        self.assertTrue(any("104.16.1.1:443" in line for line in lines))
        self.assertTrue(any("cf.example.com:8443" in line for line in lines))

    def test_inactive_subscription_returns_404(self):
        anon_client = APIClient()
        self.profile.is_active = False
        self.profile.save()

        sub_url = f"/api/sub/{self.profile.token}/"
        res = anon_client.get(sub_url)
        self.assertEqual(res.status_code, status.HTTP_404_NOT_FOUND)

    def test_nonexistent_token_returns_404(self):
        anon_client = APIClient()
        import uuid
        random_token = uuid.uuid4()
        res = anon_client.get(f"/api/sub/{random_token}/")
        self.assertEqual(res.status_code, status.HTTP_404_NOT_FOUND)

    @override_settings(SUB_BASE_URL="https://sub.huabenwuxin.com:9443")
    def test_dynamic_subscription_url_with_sub_base_url(self):
        detail_res = self.client.get(f"/api/profiles/{self.profile.id}/")
        self.assertEqual(detail_res.status_code, status.HTTP_200_OK)
        sub_url = detail_res.data["subscription_url"]
        self.assertTrue(sub_url.startswith("https://sub.huabenwuxin.com:9443/api/sub/"))


class GeoIPFlagTestCase(TestCase):
    """国家识别、国旗生成与节点名称去重回归测试。"""

    def test_country_code_to_flag(self):
        from .services.node_transformer import country_code_to_flag

        self.assertEqual(country_code_to_flag("US"), "🇺🇸")
        self.assertEqual(country_code_to_flag("HK"), "🇭🇰")
        self.assertEqual(country_code_to_flag("jp"), "🇯🇵")
        self.assertEqual(country_code_to_flag("invalid"), "🌐")

    def test_real_ipv4_country_and_flagged_vless_name(self):
        from .services.node_transformer import NodeTransformer

        target = NodeTransformer.parse_target("visa")
        output = NodeTransformer.transform_vless_node(
            "vless://uuid@8.8.8.8:443?security=tls#🇨🇳 us-vless-tcp",
            target,
        )
        name = urllib.parse.unquote(urllib.parse.urlsplit(output).fragment)
        self.assertTrue(name.startswith("🇺🇸 us-vless-tcp [visa]"), name)

    def test_real_hk_ipv4_country_and_flagged_vless_name(self):
        from .services.node_transformer import NodeTransformer

        target = NodeTransformer.parse_target("146.1")
        output = NodeTransformer.transform_vless_node(
            "vless://uuid@203.198.0.1:443?security=tls#🇺🇸 hk-vless-tcp",
            target,
        )
        name = urllib.parse.unquote(urllib.parse.urlsplit(output).fragment)
        self.assertTrue(name.startswith("🇭🇰 hk-vless-tcp [146.1]"), name)


class DedupServiceTestCase(TestCase):
    def test_unique_list_and_semantic_node_dedup(self):
        from .services.dedup_service import unique_list_preserve_order, dedup_nodes

        self.assertEqual(unique_list_preserve_order([" a ", "", "a", "b"]), ["a", "b"])
        nodes = "\n".join([
            "vless://uuid@origin.example.com:443?security=tls#first",
            "  vless://uuid@origin.example.com:443?security=tls#second  ",
            "vless://other@origin.example.com:443?security=tls#third",
        ])
        self.assertEqual(len(dedup_nodes(nodes)), 2)
        self.assertTrue(dedup_nodes(nodes)[0].endswith("#first"))

    def test_target_normalization_and_dedup(self):
        from .services.dedup_service import dedup_targets

        result = dedup_targets("""https://CF.Example.COM/
cf.example.com:443
CF.EXAMPLE.COM
104.16.1.1
104.16.1.1:443
""")
        self.assertEqual(result, ["cf.example.com:443", "104.16.1.1:443"])


class CountryNamePriorityTestCase(TestCase):
    def test_name_first_country_detection_and_word_boundaries(self):
        from .services.node_transformer import _country_from_name, _country_flag

        self.assertEqual(_country_from_name("hk-vless-node"), "HK")
        self.assertEqual(_country_from_name("japan-01"), "JP")
        self.assertEqual(_country_from_name("sg-speed"), "SG")
        self.assertEqual(_country_from_name("my-user-node"), "")
        self.assertEqual(_country_flag("hk-vless-node", "cloudflare.example"), "🇭🇰")
        self.assertEqual(_country_flag("japan-01", "cloudflare.example"), "🇯🇵")
        self.assertEqual(_country_flag("sg-speed", "cloudflare.example"), "🇸🇬")
        self.assertNotEqual(_country_flag("my-user-node", "cloudflare.example"), "🇺🇸")


class OriginPortPreservationTestCase(TestCase):
    def test_vless_target_port_does_not_replace_origin_port(self):
        from .services.node_transformer import NodeTransformer
        uri = "vless://uuid@example.com:8443?security=tls&type=ws#node"
        result = NodeTransformer.transform_matrix(uri, preferred_domains="cdn.example.com:2096")
        self.assertEqual(len(result), 1)
        self.assertIn("@cdn.example.com:8443", result[0])

    def test_vmess_target_port_does_not_replace_origin_port(self):
        import base64, json
        from .services.node_transformer import NodeTransformer
        payload = {"v":"2","ps":"node","add":"example.com","port":"2053","tls":"tls","net":"ws"}
        uri = "vmess://" + base64.b64encode(json.dumps(payload).encode()).decode()
        result = NodeTransformer.transform_matrix(uri, preferred_ips="1.1.1.1:443")
        self.assertEqual(len(result), 1)
        decoded = json.loads(base64.b64decode(result[0].split("://", 1)[1] + "===").decode())
        self.assertEqual(str(decoded["port"]), "2053")
