#!/usr/bin/env python3
"""Regression checks for the update-sentinel rollback guards.

Run: python3 apps/monitoring/update-sentinel/test_sentinel.py
"""
import copy
import importlib.util
import tempfile
import unittest
from pathlib import Path

from ruamel.yaml import YAML

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
spec = importlib.util.spec_from_file_location("sentinel", HERE / "sentinel.py")
sentinel = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sentinel)
yaml = YAML(typ="safe")


def updater_refs(values_text):
    data = yaml.load(values_text)
    doc = yaml.load(data["extraObjects"][0])
    return {r["namePattern"]: r for r in doc["spec"]["applicationRefs"]}


class IgnoreTagsRegression(unittest.TestCase):
    def test_insert_stays_inside_requested_alias(self):
        fixture = """spec:
  applicationRefs:
    - namePattern: first
      images:
        - alias: first
          imageName: example/first
          commonUpdateSettings:
            updateStrategy: semver
            allowTags: "regexp:.*"
          manifestTargets:
            helm:
              name: image.repository
              tag: image.tag
    - namePattern: second
      images:
        - alias: second
          imageName: example/second
          commonUpdateSettings:
            updateStrategy: semver
            ignoreTags:
              - '9\\.9\\.9'
          manifestTargets:
            helm:
              name: image.repository
              tag: image.tag
"""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            target = root / "apps/infra/argocd-image-updater/values.yaml"
            target.parent.mkdir(parents=True)
            target.write_text(fixture)
            old = sentinel.REPO_DIR
            sentinel.REPO_DIR = root
            try:
                ok, _ = sentinel.add_ignore_tags_repo("first", "1.2.3")
            finally:
                sentinel.REPO_DIR = old
            self.assertTrue(ok)
            out = target.read_text()
            self.assertIn("            ignoreTags:\n              - '1\\.2\\.3'\n", out)
            self.assertIn("              - '9\\.9\\.9'", out)
            # The second alias must be untouched.
            self.assertEqual(out.count("ignoreTags:"), 2)
            self.assertLess(out.index("- '1\\.2\\.3'"), out.index("- alias: second"))

    def test_missing_alias_settings_never_falls_through(self):
        fixture = """spec:
  applicationRefs:
    - namePattern: first
      images:
        - alias: first
          imageName: example/first
          manifestTargets:
            helm:
              name: image.repository
              tag: image.tag
    - namePattern: second
      images:
        - alias: second
          imageName: example/second
          commonUpdateSettings:
            ignoreTags:
              - '9\\.9\\.9'
"""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            target = root / "apps/infra/argocd-image-updater/values.yaml"
            target.parent.mkdir(parents=True)
            target.write_text(fixture)
            old = sentinel.REPO_DIR
            sentinel.REPO_DIR = root
            try:
                ok, msg = sentinel.add_ignore_tags_repo("first", "1.2.3")
            finally:
                sentinel.REPO_DIR = old
            self.assertFalse(ok)
            self.assertIn("alias first", msg)
            self.assertEqual(target.read_text(), fixture)

    def test_real_values_are_cohort_1(self):
        # Cohort 1 is deliberately stateless-only. Stateful apps are restored to
        # the CR from git history as each is promoted; this test fails if one is
        # added without also updating the release doc and the promotion plan.
        refs = updater_refs((REPO / "apps/infra/argocd-image-updater/values.yaml").read_text())
        self.assertEqual(set(refs), {
            "homepage", "gotify", "flaresolverr",
            "element-web", "docling", "open-terminal",
        })
        for name, ref in refs.items():
            for image in ref.get("images", []):
                tags = image.get("commonUpdateSettings", {}).get("ignoreTags", [])
                self.assertIsInstance(tags, list, name)


class PlatformGuardRegression(unittest.TestCase):
    def test_db_classifier_ignores_unrelated_and_ready_pods(self):
        pods = [
            {"metadata": {"name": "web-1", "namespace": "private"},
             "status": {"phase": "Running", "containerStatuses": [{"ready": False}]}},
            {"metadata": {"name": "postgresql-0", "namespace": "private"},
             "status": {"phase": "Running", "containerStatuses": [{"ready": True}]}},
            {"metadata": {"name": "authentik-postgresql-0", "namespace": "dmz"},
             "status": {"phase": "Running", "containerStatuses": [{"ready": False}]}},
        ]
        self.assertEqual(sentinel.find_unhealthy_shared_dbs(pods),
                         ["dmz/authentik-postgresql-0"])

    def test_schema_migrating_apps_are_protected(self):
        self.assertIn("authentik", sentinel.SCHEMA_MIGRATING)
        self.assertIn("n8n", sentinel.SCHEMA_MIGRATING)


if __name__ == "__main__":
    unittest.main(verbosity=2)