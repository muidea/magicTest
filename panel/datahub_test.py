import json
import os
from pathlib import Path
import time
import unittest

from panel_test_support import PanelE2EBase


CODESPACE_ROOT = Path(__file__).resolve().parents[2]
PLATFORM_ROOT = Path(
    os.getenv("MAGICPLATFORM_ROOT", str(Path.home() / "dataspace" / "magicPlatform"))
)


def _extract_error(response):
    if response is None:
        return {"code": 100, "message": "无响应"}
    return response.get("error")


def _extract_status_code(response) -> int:
    err = _extract_error(response)
    if not isinstance(err, dict):
        return 0
    return int(err.get("status_code") or err.get("code") or 0)


class DataHubContractOfflineTest(unittest.TestCase):
    """Offline source & contract assertions aligned with WP-11 / DataHub v5."""

    def test_runner_binding_external_and_internal_address_fields(self):
        path = (
            CODESPACE_ROOT
            / "magicRunner"
            / "internal"
            / "modules"
            / "kernel"
            / "panel"
            / "pkg"
            / "common"
            / "datahub.go"
        )
        content = path.read_text(encoding="utf-8")
        for expected in (
            "pgwireExternalAddress",
            "pgwireTLSEnabled",
            "pgwireInternalAddress",
            "mqttExternalTcpAddress",
            "mqttInternalAddress",
            "PanelDataHubSQLTemplatesRoute",
            "PanelDataHubSQLTemplateDetailRoute",
        ):
            self.assertIn(expected, content, f"{path} missing {expected}")
        service_src = (
            CODESPACE_ROOT
            / "magicRunner"
            / "internal"
            / "modules"
            / "kernel"
            / "panel"
            / "service"
            / "datahub.go"
        ).read_text(encoding="utf-8")
        binding_src = (
            CODESPACE_ROOT
            / "magicRunner"
            / "internal"
            / "modules"
            / "kernel"
            / "panel"
            / "biz"
            / "datahub_binding.go"
        ).read_text(encoding="utf-8")
        self.assertIn("requestscope.BFFPublicRequestHostname", service_src)
        self.assertIn("isExternalDataHubHost", binding_src)

    def test_runner_sql_template_d4_scope_split_and_readonly_validation(self):
        service_path = (
            CODESPACE_ROOT
            / "magicRunner"
            / "internal"
            / "modules"
            / "kernel"
            / "panel"
            / "service"
            / "datahub.go"
        )
        service_src = service_path.read_text(encoding="utf-8")
        self.assertIn(
            "s.addDataHubPrivilegeHandler(casaccess.ScopeDataHubSQLQuery, common.PanelDataHubSQLTemplatesRoute, engine.GET",
            service_src,
        )
        self.assertIn(
            "s.addDataHubPrivilegeHandler(casaccess.ScopeDataHubSourcesManage, common.PanelDataHubSQLTemplatesRoute, engine.POST",
            service_src,
        )
        self.assertIn(
            "s.addDataHubPrivilegeHandler(casaccess.ScopeDataHubSourcesManage, common.PanelDataHubSQLTemplateDetailRoute, engine.PUT",
            service_src,
        )
        self.assertIn(
            "s.addDataHubPrivilegeHandler(casaccess.ScopeDataHubSourcesManage, common.PanelDataHubSQLTemplateDetailRoute, engine.DELETE",
            service_src,
        )

        biz_path = (
            CODESPACE_ROOT
            / "magicRunner"
            / "internal"
            / "modules"
            / "kernel"
            / "panel"
            / "biz"
            / "datahub_sql_template.go"
        )
        biz_src = biz_path.read_text(encoding="utf-8")
        for keyword in ('"SELECT"', '"WITH"', '"SHOW"', '"DESCRIBE"', '"EXPLAIN"', '"VALUES"'):
            self.assertIn(keyword, biz_src, f"{biz_path} missing keyword {keyword}")

    def test_platform_sql_template_entity_manifests_valid(self):
        for rel in (
            "services/platform/deployments/magicPanel/entity/tenantDataHubSqlTemplate.json",
            "services/runtime/platform/deployments/magicPanel/entity/tenantDataHubSqlTemplate.json",
        ):
            manifest = PLATFORM_ROOT / rel
            if not manifest.exists() and "runtime" in rel:
                continue
            self.assertTrue(manifest.exists(), f"missing entity manifest: {manifest}")
            payload = json.loads(manifest.read_text(encoding="utf-8"))
            self.assertIsInstance(payload, dict)
            body = json.dumps(payload, ensure_ascii=False)
            for field_name in ("namespace", "name", "sql"):
                self.assertIn(field_name, body, f"{manifest} missing field {field_name}")

    def test_datahub_mqtt_p2_routes_and_d1_publish_disabled(self):
        web_rs = (
            CODESPACE_ROOT / "magicDataHub" / "crates" / "datahub-mqtt" / "src" / "web.rs"
        )
        src = web_rs.read_text(encoding="utf-8")
        for route in (
            "/api/v1/namespaces/{ns}/mqtt/topics/match",
            "/api/v1/namespaces/{ns}/mqtt/retained/detail",
            "/api/v1/namespaces/{ns}/mqtt/retained",
            "/api/v1/namespaces/{ns}/mqtt/events",
            "/api/v1/namespaces/{ns}/mqtt/publish",
        ):
            self.assertIn(route, src, f"{web_rs} missing route {route}")
        publish_idx = src.index('"/api/v1/namespaces/{ns}/mqtt/publish"')
        publish_block = src[publish_idx : publish_idx + 400]
        self.assertIn("StatusCode::NOT_FOUND", publish_block)

    def test_datahub_fedengine_plaintext_credential_hosting_and_no_password_echo(self):
        proxy_rs = (
            CODESPACE_ROOT
            / "magicDataHub"
            / "crates"
            / "datahub-fedengine"
            / "src"
            / "credentials_proxy.rs"
        )
        src = proxy_rs.read_text(encoding="utf-8")
        self.assertIn("0o600", src)
        self.assertIn("connection_summary", src)
        self.assertIn('obj.remove("connection")', src)
        self.assertIn("cleanup_expired_discovery_secrets", src)
        self.assertIn("remove_discovery_secret_if_exists", src)

    def test_runner_sql_template_rejects_writable_cte_keywords(self):
        biz_path = (
            CODESPACE_ROOT
            / "magicRunner"
            / "internal"
            / "modules"
            / "kernel"
            / "panel"
            / "biz"
            / "datahub_sql_template.go"
        )
        biz_src = biz_path.read_text(encoding="utf-8")
        self.assertIn("isWriteOrDDLSQLKeyword", biz_src)

    def test_webportal_menu_and_mqtt_page_follow_v5_conventions(self):
        menu_ts = CODESPACE_ROOT / "magicWebPortal" / "src" / "utils" / "panelMenu.ts"
        mqtt_index = (
            CODESPACE_ROOT
            / "magicWebPortal"
            / "src"
            / "pages"
            / "panel"
            / "datahub"
            / "mqtt"
            / "index.tsx"
        )
        mqtt_tab = (
            CODESPACE_ROOT
            / "magicWebPortal"
            / "src"
            / "pages"
            / "panel"
            / "datahub"
            / "components"
            / "MqttTab.tsx"
        )
        sources_tab = (
            CODESPACE_ROOT
            / "magicWebPortal"
            / "src"
            / "pages"
            / "panel"
            / "datahub"
            / "components"
            / "SourcesTab.tsx"
        )
        menu_src = menu_ts.read_text(encoding="utf-8")
        mqtt_index_src = mqtt_index.read_text(encoding="utf-8")
        mqtt_tab_src = mqtt_tab.read_text(encoding="utf-8")
        sources_tab_src = sources_tab.read_text(encoding="utf-8")
        self.assertIn("消息代理", menu_src)
        self.assertNotIn("MQTT Broker", menu_src)
        self.assertIn("消息代理", mqtt_index_src)
        self.assertNotIn("MQTT Broker", mqtt_index_src)
        self.assertNotIn("在线测试发布", mqtt_tab_src)
        self.assertIn("discoveryJob.candidates", sources_tab_src)
        self.assertIn("s === 'succeeded'", sources_tab_src)

    def test_datahub_mqtt_single_layer_cas_auth_no_local_credentials(self):
        web_rs = (
            CODESPACE_ROOT / "magicDataHub" / "crates" / "datahub-mqtt" / "src" / "web.rs"
        ).read_text(encoding="utf-8")
        auth_rs = (
            CODESPACE_ROOT / "magicDataHub" / "crates" / "datahub-mqtt" / "src" / "auth.rs"
        ).read_text(encoding="utf-8")
        panel_datahub_go = (
            CODESPACE_ROOT
            / "magicRunner"
            / "internal"
            / "modules"
            / "kernel"
            / "panel"
            / "service"
            / "datahub.go"
        ).read_text(encoding="utf-8")
        gateway_mqtt_auth_go = (
            CODESPACE_ROOT
            / "magicRunner"
            / "internal"
            / "modules"
            / "kernel"
            / "gateway"
            / "service"
            / "mqtt_auth.go"
        ).read_text(encoding="utf-8")
        gateway_identity_go = (
            CODESPACE_ROOT
            / "magicRunner"
            / "internal"
            / "modules"
            / "kernel"
            / "gateway"
            / "mqttbridge"
            / "identity.go"
        ).read_text(encoding="utf-8")
        mqtt_index_src = (
            CODESPACE_ROOT
            / "magicWebPortal"
            / "src"
            / "pages"
            / "panel"
            / "datahub"
            / "mqtt"
            / "index.tsx"
        ).read_text(encoding="utf-8")
        mqtt_tab_src = (
            CODESPACE_ROOT
            / "magicWebPortal"
            / "src"
            / "pages"
            / "panel"
            / "datahub"
            / "components"
            / "MqttTab.tsx"
        ).read_text(encoding="utf-8")
        service_ts = (
            CODESPACE_ROOT
            / "magicWebPortal"
            / "src"
            / "pages"
            / "panel"
            / "datahub"
            / "service.ts"
        ).read_text(encoding="utf-8")
        helpers_tsx = (
            CODESPACE_ROOT
            / "magicWebPortal"
            / "src"
            / "pages"
            / "panel"
            / "datahub"
            / "components"
            / "datahubHelpers.tsx"
        ).read_text(encoding="utf-8")

        self.assertNotIn("/mqtt/credentials", web_rs)
        self.assertNotIn("TenantMqttCredential", auth_rs)
        self.assertNotIn("CredentialRole", auth_rs)
        self.assertIn("mqtt_auth_endpoint", auth_rs)
        self.assertIn("endpoint_id", auth_rs)
        self.assertIn('segments[1] == "credentials"', panel_datahub_go)
        self.assertIn("body.Username != clientID", gateway_mqtt_auth_go)
        self.assertIn("Subject:       clientID", gateway_mqtt_auth_go)
        self.assertNotIn('casCommon.EndpointType+":"', gateway_mqtt_auth_go)
        self.assertIn("func (id *VerifiedIdentity) CASSubject()", gateway_identity_go)
        self.assertIn("validVerifiedSubject(subject)", gateway_identity_go)
        for src in (mqtt_index_src, mqtt_tab_src, service_ts):
            self.assertNotIn("凭据管理", src)
            self.assertNotIn("listMQTTCredentials", src)
        self.assertIn("订阅管理凭据", helpers_tsx)
        self.assertNotIn("CAS Endpoint", helpers_tsx)
        self.assertNotIn("endpoint:<endpointId>", helpers_tsx)
        self.assertNotIn("单层统一认证", helpers_tsx)
        self.assertNotIn("禁止匿名访问", helpers_tsx)

        binding_go = (
            CODESPACE_ROOT
            / "magicRunner"
            / "internal"
            / "modules"
            / "kernel"
            / "panel"
            / "biz"
            / "datahub_binding.go"
        ).read_text(encoding="utf-8")
        self.assertIn("defaultDataHubMQTTHost", binding_go)
        self.assertIn("publishAndSyncDataHubRouting", binding_go)
        self.assertIn("开放外部 WSS", mqtt_index_src)
        self.assertIn("配置外部 WSS", mqtt_index_src)


class DataHubPanelLiveTest(PanelE2EBase):
    """Live Panel DataHub API checks (skips cleanly when environment/binding unavailable)."""

    @staticmethod
    def _allow_mutation() -> bool:
        return os.getenv("MAGICTEST_DATAHUB_ALLOW_MUTATION", "").strip().lower() == "true"

    def _require_active_binding(self):
        resp = self.work_session.get("/panel/datahub/binding")
        err = _extract_error(resp)
        if err is not None:
            status = _extract_status_code(resp)
            code = err.get("code") if isinstance(err, dict) else None
            if status in (404, 503) or code == 2:
                raise unittest.SkipTest(f"当前空间未绑定或未就绪 DataHub: {err}")
            self.fail(f"查询 /panel/datahub/binding 失败: {resp}")
        value = (resp or {}).get("value")
        if not isinstance(value, dict) or value.get("status") != "active":
            raise unittest.SkipTest(f"当前空间 DataHub 未激活，跳过 Live 检查: {resp}")
        return value

    def test_binding_projects_external_and_internal_addresses(self):
        binding = self._require_active_binding()
        for key in (
            "pgwireInternalAddress",
            "mqttInternalAddress",
        ):
            self.assertIn(key, binding, f"binding 缺少地址投影字段 {key}: {binding}")
        for key in ("pgwireExternalAddress", "mqttExternalTcpAddress"):
            addr = binding.get(key)
            if not addr:
                continue
            host = addr.rsplit(":", 1)[0].strip("[]")
            self.assertNotIn(
                host,
                ("magicpanel", "magicdatahub"),
                f"{key} 不应泄漏内部容器主机名: {addr}",
            )
            self.assertTrue(
                "." in host or host == "localhost",
                f"{key} 应投影真实外部主机名或域名: {addr}",
            )

    def test_mqtt_tenant_online_publish_endpoint_is_disabled(self):
        self._require_active_binding()
        resp = self.work_session.post(
            "/panel/datahub/mqtt/publish",
            {"topic": "test/blocked", "payload": "{}"},
        )
        err = _extract_error(resp)
        self.assertIsNotNone(err, f"D1 约定租户在线测试发布应被禁用，但返回成功: {resp}")
        status = _extract_status_code(resp)
        if status:
            self.assertEqual(status, 404, f"租户在线发布应返回 404: {resp}")

    def test_mqtt_local_credentials_endpoint_is_disabled(self):
        self._require_active_binding()
        resp = self.work_session.get("/panel/datahub/mqtt/credentials")
        err = _extract_error(resp)
        self.assertIsNotNone(err, f"单层 CAS 认证下本地 MQTT 凭据端点应禁用，但返回成功: {resp}")
        status = _extract_status_code(resp)
        if status:
            self.assertIn(status, (400, 404), f"本地 MQTT 凭据端点应返回 400/404: {resp}")

    def test_sql_templates_list_and_optional_mutation_roundtrip(self):
        self._require_active_binding()
        list_resp = self.work_session.get("/panel/datahub/sql-templates")
        err = _extract_error(list_resp)
        self.assertIsNone(err, f"查询空间 SQL 模板列表失败: {list_resp}")
        values = (list_resp or {}).get("values") or []
        self.assertIsInstance(values, list)

        if not self._allow_mutation():
            return

        tpl_name = f"magictest_tpl_{int(time.time())}"
        created_id = None
        try:
            dml_resp = self.work_session.post(
                "/panel/datahub/sql-templates",
                {"name": f"{tpl_name}_bad", "sql": "DELETE FROM demo"},
            )
            self.assertIsNotNone(
                _extract_error(dml_resp),
                f"SQL 模板应拒绝非只读语句: {dml_resp}",
            )

            create_resp = self.work_session.post(
                "/panel/datahub/sql-templates",
                {
                    "name": tpl_name,
                    "description": "magicTest offline-safe template",
                    "sql": "SELECT 1 AS ok",
                    "tags": ["smoke"],
                },
            )
            self.assertIsNone(_extract_error(create_resp), f"创建 SQL 模板失败: {create_resp}")
            created = (create_resp or {}).get("value") or {}
            created_id = created.get("id")
            self.assertTrue(created_id, f"创建返回缺少 id: {create_resp}")

            update_resp = self.work_session.put(
                f"/panel/datahub/sql-templates/{created_id}",
                {
                    "name": f"{tpl_name}_updated",
                    "description": "updated by magicTest",
                    "sql": "SELECT 2 AS ok",
                    "tags": ["smoke", "updated"],
                },
            )
            self.assertIsNone(_extract_error(update_resp), f"更新 SQL 模板失败: {update_resp}")
        finally:
            if created_id is not None:
                self.work_session.delete(f"/panel/datahub/sql-templates/{created_id}")


if __name__ == "__main__":
    unittest.main()
