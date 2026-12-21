from m2_support import NOW
from m3_support import M3Fixture
from once.adapters.codex.plugin import build_plugin
from once.bridge.reuse import ReuseService


class HostReuseTest(M3Fixture):
    def request(self, key="mobile.share", **overrides):
        return {"intent": "add_boolean_flag", "key": key} | overrides

    def discover(self, request, **options):
        return ReuseService(self.store).discover(**({"project_id": "demo", "workspace": self.workspace,
                                                   "request": request, "now": NOW} | options))

    def test_no_draft_or_unreviewed_version_matches(self):
        self.assertEqual(self.discover(self.request())["reason"], "no_enabled_capability")
        self.freeze()
        self.assertEqual(self.discover(self.request())["reason"], "no_enabled_capability")

    def test_approved_version_matches_and_missing_parameter_is_visible(self):
        draft = self.freeze()
        self.activate(draft)
        self.assertEqual(self.discover(self.request())["state"], "needs_input")
        result = self.discover(self.request(default=True))
        self.assertEqual(result["state"], "matched")
        self.assertEqual(result["match"]["manifest_digest"], draft["manifest_digest"])
        self.assertEqual(result["preview"]["add"], {"mobile.share": True})

    def test_wrong_intent_scope_existing_key_and_reentry(self):
        draft, _ = self.taught_version()
        before = self.path.read_bytes()
        self.assertEqual(self.discover(self.request(intent="delete_flag"))["reason"], "intent_mismatch")
        self.assertEqual(self.discover(self.request("home.tip"))["reason"], "existing_key")
        outside = self.root / "outside"
        outside.mkdir()
        self.assertEqual(self.discover(self.request(), workspace=outside), {"error": "not_authorized"})
        self.assertEqual(self.discover(self.request()), self.discover(self.request()))
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.discover(self.request())["match"]["version"], draft["version"])

    def test_native_skill_is_packaged_for_natural_requests(self):
        plugin = build_plugin(self.root / "plugin")
        text = (plugin / "skills" / "once-add-boolean-flag" / "SKILL.md").read_text()
        self.assertIn("name: once-add-boolean-flag", text)
        self.assertIn("discover", text)
        self.assertIn("plan-run", text)

    def test_nested_project_never_uses_parent_capability(self):
        self.taught_version()
        child = self.workspace / "child"
        child.mkdir()
        self.store.authorize_project("child", child, mode="evidence")
        self.assertEqual(self.discover(self.request(), workspace=child), {"error": "not_authorized"})
        self.store.revoke_project("child")
        self.assertEqual(self.discover(self.request(), workspace=child), {"error": "not_authorized"})
        self.assertEqual(self.discover(self.request())["state"], "matched")

    def test_invalid_registry_pauses_discovery_until_review(self):
        draft, _ = self.taught_version()
        original = self.path.read_bytes()
        self.path.write_text('{"layout":"flags-v1","flags":')
        self.assertEqual(self.discover(self.request())["reason"], "invalid_registry")
        self.path.write_bytes(original)
        self.assertEqual(self.discover(self.request())["reason"], "no_enabled_capability")
        info = self.registry.get_version(**self.version_args(draft))
        result = self.publication.activate(**self.version_args(draft), manifest_digest=draft["manifest_digest"],
                                           expected_revision=info["revision"], now=NOW)
        self.assertEqual(result["state"], "enabled")
        self.assertEqual(self.discover(self.request())["state"], "matched")
