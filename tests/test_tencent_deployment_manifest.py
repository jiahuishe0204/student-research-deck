import json
import unittest
from pathlib import Path


ROOT=Path(__file__).resolve().parents[1]


class TencentDeploymentManifestTests(unittest.TestCase):
    def test_cloud_credentials_are_separated_by_function_role(self):
        manifest=json.loads((ROOT/"deploy/tencent/functions.template.json").read_text())
        functions={item["name"]:item for item in manifest["functions"]}
        ses=functions["research-ses-outbox"]["environment"]
        retention=functions["research-cos-retention"]["environment"]
        monitor=functions["research-delivery-monitor"]["environment"]
        self.assertEqual(functions["research-ses-outbox"]["role"], "ResearchdeskSesOutboxScfRole")
        for name in ("research-download-api", "research-task-worker", "research-cos-retention"):
            self.assertEqual(functions[name]["role"], "ResearchdeskCosDeliveryScfRole")
        self.assertNotIn("SES_SECRET_ID",ses); self.assertNotIn("COS_SECRET_ID",retention)
        self.assertFalse(any("SES_SECRET_KEY" in item["environment"] or "COS_SECRET_KEY" in item["environment"]
                             for item in functions.values()))
        self.assertNotIn("SES_SECRET_ID",monitor); self.assertNotIn("COS_SECRET_ID",monitor)
        self.assertEqual(functions["research-ses-outbox"]["max_concurrency"],1)
        self.assertTrue(functions["research-auth-api"]["trigger"]["https_only"])
        self.assertNotIn("COS_SECRET_ID",functions["research-auth-api"]["environment"])
        self.assertIn("COS_REGION",functions["research-download-api"]["environment"])

    def test_control_plane_uses_https_function_urls_and_gateway_secret(self):
        manifest=json.loads((ROOT/"deploy/tencent/functions.template.json").read_text())
        functions={item["name"]:item for item in manifest["functions"]}
        for name in ("research-health-api","research-auth-api","research-intent-api","research-download-api","research-task-api"):
            function=functions[name]
            self.assertEqual(function["trigger"]["type"],"function-url")
            self.assertTrue(function["trigger"]["https_only"])
            self.assertIn("EDGEONE_GATEWAY_SECRET",function["environment"])
        worker=functions["research-task-worker"]
        self.assertEqual(worker["entrypoint"],"task_scf_entrypoint.main_handler")
        self.assertIn("PATSNAP_MCP_API_KEY",worker["environment"])
        self.assertNotIn("EDGEONE_GATEWAY_SECRET",worker["environment"])
        self.assertFalse(any(item.get("trigger",{}).get("type")=="api-gateway" for item in manifest["functions"]))

    def test_owner_allowlist_is_scoped_to_the_task_api(self):
        manifest=json.loads((ROOT/"deploy/tencent/functions.template.json").read_text())
        functions={item["name"]:item for item in manifest["functions"]}
        self.assertIn("OWNER_UNLIMITED_FAST_EMAILS",functions["research-task-api"]["environment"])
        for name,item in functions.items():
            if name != "research-task-api":
                self.assertNotIn("OWNER_UNLIMITED_FAST_EMAILS",item["environment"])

    def test_no_manifest_contains_secret_values(self):
        text=(ROOT/"deploy/tencent/functions.template.json").read_text()
        self.assertNotIn("SecretId",text)
        self.assertNotIn("postgresql://",text)


if __name__ == "__main__": unittest.main()
