import json
import unittest
from experiments.flag_demo import LESSON, learn, preview, teach


class FlagExperiment(unittest.TestCase):
    def setUp(self):
        self.data = json.loads(LESSON.read_text(encoding="utf-8"))
        self.base = self.data["after"]
        self.v1 = learn(self.data)
        self.v2 = teach(self.v1, self.data["teaching"])
        self.request = dict(project="demo", layout="flags-v1",
                            intent="add_boolean_flag", key="mobile.share")

    def propose(self, **overrides):
        return preview(self.v2, self.request | overrides, self.base)

    def test_no_default_from_single_observation(self):
        self.assertIsNone(self.v1.default)
        self.assertEqual(preview(self.v1, self.request, self.base)["state"], "needs_input")

    def test_user_rule_and_new_key(self):
        self.assertEqual(self.propose(), {"state":"preview",
                         "add":{"mobile.share":False}, "source":"lesson-2"})

    def test_explicit_value_wins(self):
        self.assertIs(self.propose(default=True)["add"]["mobile.share"], True)
        self.assertIs(self.propose(default=False)["add"]["mobile.share"], False)

    def test_other_modules_do_not_inherit(self):
        for key in ("mobilex.share", "web.share"):
            self.assertEqual(self.propose(key=key)["state"], "needs_input")

    def test_existing_key(self):
        self.assertEqual(self.propose(key="mobile.speed")["reason"], "existing_key")

    def test_other_scope(self):
        for changes in (dict(project="other"), dict(layout="v2"), dict(intent="edit")):
            self.assertEqual(self.propose(**changes)["state"], "no_match")

    def test_bad_keys_rejected(self):
        for key in (None, "../a", "a.b.c", "mobile.", "x.a\n"):
            self.assertEqual(self.propose(key=key)["state"], "no_match")

    def test_bad_values_never_take_default(self):
        for value in (None, 0, 1, "true"):
            self.assertEqual(self.propose(default=value)["state"], "needs_input")

    def test_missing_check(self):
        for check in ({"passed":False,"source":"test"}, {"passed":True}):
            with self.assertRaises(ValueError):
                learn(self.data | {"check":check})

    def test_reject_mixed_changes(self):
        for after in ({"home.tip":False, "a.one":True}, self.base | {"b.two":True},
                      self.data["before"], {"home.tip":1, "a.one":True}):
            with self.assertRaises(ValueError):
                learn(self.data | {"after":after})

    def test_reject_ungrounded_teaching(self):
        with self.assertRaises(ValueError):
            teach(self.v1, {"default":False, "module":"mobile"})

    def test_versions_and_rollback(self):
        self.assertEqual((self.v1.version, self.v2.version), (1, 2))
        states = [preview(v, self.request, self.base)["state"]
                  for v in (self.v1, self.v2, self.v1)]
        self.assertEqual(states, ["needs_input", "preview", "needs_input"])

    def test_preview_leaves_input_alone(self):
        registry = self.base.copy()
        result = self.propose()
        self.assertEqual(self.base, registry)
        self.assertEqual(self.propose(), result)
        applied = registry | result["add"]
        self.assertEqual(preview(self.v2, self.request, applied)["reason"], "existing_key")
