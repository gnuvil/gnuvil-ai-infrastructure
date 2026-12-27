import re
import runpy
import tempfile
import unittest
from pathlib import Path

import yaml
from jinja2 import Environment, FileSystemLoader, StrictUndefined


ROOT = Path(__file__).resolve().parents[1]
# The installed ansible package can shadow the repository's ansible/ directory.
official_routes = runpy.run_path(
    str(ROOT / "ansible/roles/portal/filter_plugins/official_routes.py")
)["official_routes"]
DOMAIN = "ai.gnuvil.org"


def render(root):
    env = Environment(loader=FileSystemLoader(ROOT / "ansible/roles/portal/templates"),
                      trim_blocks=True, undefined=StrictUndefined)
    env.filters.update(official_routes=official_routes, bool=bool, regex_escape=re.escape)
    return env.get_template("member-gateway.conf.j2").render(
        member_gateway_bind="192.168.50.14", member_gateway_npm_ip="192.168.50.8",
        member_gateway_portal_host=DOMAIN, member_gateway_builtin_gpu=True,
        member_gateway_domain="members.gnuvil.org", member_gateway_official=True,
        playbook_dir=str(root / "ansible"))


class OfficialGatewayTests(unittest.TestCase):
    def test_llm_services_are_portal_only(self):
        config = render(ROOT)
        for service in ("llamacpp", "strata", "polystrata"):
            self.assertNotIn(f"{service}.{DOMAIN}", config)
        self.assertNotIn("llamacpp.gnuvil.org", config)
        self.assertNotIn("127.0.0.1:8081", config)

    def test_alias_policy(self):
        config = render(ROOT).split("# Official services only.")[1]
        self.assertIn('if ($official_service = "") { return 404; }', config)
        self.assertIn("map $official_service $official_identity_token", config)
        self.assertIn("default $official_legacy_token;", config)
        self.assertIn("studio ai-studio.gnuvil.org;", config)
        self.assertIn("studio 127.0.0.1:8190;", config)
        self.assertIn("auth_request /_builtin_lease_auth;", config)
        self.assertIn("X-Member-Service $official_service;", config)
        self.assertIn("X-Identity-Token $official_identity_token;", config)
        self.assertIn("server_name live2d.ai.gnuvil.org;", config)
        self.assertIn("limit_except GET HEAD", config)
        self.assertNotIn("member-web-route", config)
        self.assertNotIn("proxy_pass http://$host", config)

    def test_new_service_requires_explicit_url_and_unique_loopback_port(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "ansible").mkdir()
            (root / "configs").mkdir()
            spec = {"gpu_service": "demo", "url": None}
            portal = root / "configs/portal.yaml"
            portal.write_text(yaml.safe_dump({"services": {"demo": spec}}))
            self.assertEqual(official_routes(root, DOMAIN), {})
            spec["url"] = "https://demo.ai.gnuvil.org"
            portal.write_text(yaml.safe_dump({"services": {"demo": spec}}))
            compose = root / "services/demo/compose.yaml"
            compose.parent.mkdir(parents=True)
            for ports in [["0.0.0.0:8200:80"], ["127.0.0.1:8080:80"],
                          ["127.0.0.1:8200:80", "127.0.0.1:8201:81"]]:
                compose.write_text(yaml.safe_dump({"services": {"demo": {"ports": ports}}}))
                with self.assertRaises(ValueError):
                    render(root)
            compose.write_text('services: {demo: {ports: ["127.0.0.1:8200:80"]}}')
            self.assertIn("demo 127.0.0.1:8200;", render(root))
            for key in ("auth", "default", "nested.name"):
                portal.write_text(yaml.safe_dump({"services": {key: {
                    "gpu_service": key, "url": f"https://{key}.{DOMAIN}"}}}))
                with self.assertRaises(ValueError):
                    official_routes(root, DOMAIN)
