#!/usr/bin/env python3
"""Structural regression checks for Invite Code Redemption media failures."""

import json
import shutil
import subprocess
import unittest
from pathlib import Path

WF = Path(__file__).with_name("Invite Code Redemption.json")


class RedemptionWorkflowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        data = json.loads(WF.read_text())
        cls.nodes = {node["name"]: node for node in data["nodes"]}
        cls.connections = data["connections"]

    def targets(self, name, branch=0):
        return [
            item["node"]
            for item in self.connections.get(name, {}).get("main", [])[branch]
        ]

    def test_media_gate_and_failure_branch_exist(self):
        for name in (
            "Media OK?",
            "Delete Authentik User",
            "Gotify Alert",
            "Media Failed",
        ):
            self.assertTrue(name in self.nodes, f"missing node: {name}")

        self.assertEqual(self.targets("Extract PIN"), ["Media OK?"])
        self.assertEqual(self.targets("Media OK?", 0), ["Update Donor"])
        self.assertEqual(self.targets("Media OK?", 1), ["Delete Authentik User"])
        self.assertEqual(self.targets("Delete Authentik User"), ["Release Code Media Fail"])
        self.assertEqual(self.targets("Release Code Media Fail"), ["Gotify Alert"])
        self.assertEqual(self.targets("Gotify Alert"), ["Media Failed"])

    def test_atomic_claim_before_user_creation(self):
        self.assertNotIn("Mark Code Used", self.nodes)
        self.assertEqual(self.targets("Password Clean?", 0), ["Claim Code"])
        self.assertEqual(self.targets("Claim Code"), ["Code Claimed?"])
        self.assertEqual(self.targets("Code Claimed?", 0), ["Create Authentik User"])
        self.assertEqual(self.targets("Code Claimed?", 1), ["Code Already Used"])
        self.assertEqual(self.targets("Create Authentik User", 1), ["Release Code Create Fail"])
        self.assertEqual(self.targets("Release Code Create Fail"), ["Creation Failed"])
        claim_q = self.nodes["Claim Code"]["parameters"]["query"]
        self.assertIn("coalesce(used, false) = false", claim_q)
        self.assertIn("RETURNING", claim_q)
        claim_rep = self.nodes["Claim Code"]["parameters"]["options"]["queryReplacement"]
        self.assertTrue(claim_rep.startswith("={{ ["), claim_rep)

    def test_media_failure_cannot_reach_success(self):
        seen = set()
        stack = self.targets("Media OK?", 1)
        while stack:
            name = stack.pop()
            if name in seen:
                continue
            seen.add(name)
            for branch in range(len(self.connections.get(name, {}).get("main", []))):
                stack.extend(self.targets(name, branch))
        self.assertNotIn("Success Response", seen)
        self.assertNotIn("Welcome Email", seen)
        self.assertNotIn("Mark Code Used", seen)
        self.assertNotIn("Update Donor", seen)

    def test_media_failure_response_and_cleanup(self):
        response = self.nodes["Media Failed"]["parameters"]
        self.assertEqual(response["options"]["responseCode"], 502)
        self.assertIn("couldn't finish", response["responseBody"])

        delete = self.nodes["Delete Authentik User"]
        self.assertEqual(delete["parameters"]["method"], "DELETE")
        self.assertIn("Create Authentik User", delete["parameters"]["url"])
        self.assertIn(".pk", delete["parameters"]["url"])
        self.assertNotIn("/={{", delete["parameters"]["url"])

    def test_provision_media_errors_are_data(self):
        self.assertEqual(
            self.nodes["Provision Media"].get("onError"),
            "continueRegularOutput",
        )

    @unittest.skipUnless(shutil.which("node"), "node is required")
    def test_extract_pin_accepts_pin_or_intentional_skip(self):
        code = self.nodes["Extract PIN"]["parameters"]["jsCode"]
        harness = r"""
const code = process.argv[1];
const input = JSON.parse(process.argv[2]);
const fn = new Function('$input', code);
const out = fn({first: () => ({json: input})});
process.stdout.write(JSON.stringify(out[0].json));
"""
        cases = [
            ({"success": True, "pin": "123456"}, True, "123456"),
            ({"success": True, "skipped": "tier", "tier": "seedling"}, True, ""),
            ({"success": True}, False, ""),
            ({"success": False, "error": "write failed"}, False, ""),
            ({"error": "timeout"}, False, ""),
        ]
        for payload, expected_ok, expected_pin in cases:
            with self.subTest(payload=payload):
                raw = subprocess.check_output(
                    ["node", "-e", harness, code, json.dumps(payload)],
                    text=True,
                )
                result = json.loads(raw)
                self.assertEqual(result["media_ok"], expected_ok)
                self.assertEqual(result["media_pin"], expected_pin)


if __name__ == "__main__":
    unittest.main()
