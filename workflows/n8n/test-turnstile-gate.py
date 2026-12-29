#!/usr/bin/env python3
"""Structural guard for the Turnstile gate on the public access forms.

The public n8n webhooks (sweetpea-request, donation-request, redeem-code) must
verify a Cloudflare Turnstile token before any downstream work: Input Valid? ->
Verify Turnstile -> Turnstile OK? -> (true) original next node / (false) Human
Check Failed (400). If a future re-export drops one of those nodes or re-wires
around them, these tests fail.

Usage: python3 test-turnstile-gate.py
"""
import json
import unittest
from pathlib import Path

HERE = Path(__file__).parent
WORKFLOWS = {
    "Request Sweet Pea Access.json": "MX Lookup",
    "Donation Request.json": "Check Email",
    "Invite Code Redemption.json": "Check Code",
}


def targets(connections, name, branch=0):
    return [item["node"] for item in connections.get(name, {}).get("main", [])[branch]]


class TurnstileGateTest(unittest.TestCase):
    def check(self, path, after):
        data = json.loads((HERE / path).read_text())
        nodes = {n["name"]: n for n in data["nodes"]}
        conns = data["connections"]

        for name in ("Verify Turnstile", "Turnstile OK?", "Human Check Failed"):
            self.assertIn(name, nodes, f"{path}: missing node {name}")

        self.assertEqual(targets(conns, "Input Valid?", 0), ["Verify Turnstile"], path)
        self.assertEqual(targets(conns, "Verify Turnstile"), ["Turnstile OK?"], path)
        self.assertEqual(targets(conns, "Turnstile OK?", 0), [after], path)
        self.assertEqual(targets(conns, "Turnstile OK?", 1), ["Human Check Failed"], path)

        verify = nodes["Verify Turnstile"]
        self.assertEqual(verify["type"], "n8n-nodes-base.httpRequest")
        self.assertEqual(
            verify["parameters"]["url"],
            "https://challenges.cloudflare.com/turnstile/v0/siteverify",
        )
        self.assertIn("cf-turnstile-response", verify["parameters"]["jsonBody"])

        cond = nodes["Turnstile OK?"]["parameters"]["conditions"]["conditions"][0]
        self.assertIn("success", cond["leftValue"])

        failed = nodes["Human Check Failed"]
        self.assertEqual(failed["type"], "n8n-nodes-base.respondToWebhook")
        self.assertEqual(failed["parameters"]["options"]["responseCode"], 400)

    def test_all_workflows(self):
        for path, after in WORKFLOWS.items():
            with self.subTest(path=path):
                self.check(path, after)


if __name__ == "__main__":
    unittest.main(verbosity=2)
