#!/usr/bin/env python3
"""Guard: no live credentials in the public workflow exports.

The repo is public. Workflow JSONs must reference secrets via $env.* (n8n env
vars from the n8n-secrets SealedSecret) instead of literal values, and the
Resend webhook path (not expression-able in a Webhook node) must stay a
placeholder. Run this after re-exporting a workflow from live.
"""
import re
import unittest
from pathlib import Path

DIR = Path(__file__).parent
PATTERNS = {
    "Turnstile secret": re.compile(r"0x4AAAAA[A-Za-z0-9_-]{10,}"),
    "Telegram secret-token": re.compile(
        r"x-telegram-bot-api-secret-token'\][^\n]{0,60}!==\s*'[A-Za-z0-9_-]+'"
    ),
    "Resend webhook path": re.compile(r"resend-events-[0-9a-f]{16,}"),
}


class NoSecretsTest(unittest.TestCase):
    def test_no_literal_secrets(self):
        found = []
        for path in sorted(DIR.glob("*.json")):
            text = path.read_text()
            for label, rx in PATTERNS.items():
                if rx.search(text):
                    found.append(f"{path.name}: {label}")
            for m in re.finditer(r'"name":\s*"X-Admin-Token"', text):
                chunk = text[m.end():m.end() + 240]
                if "$env." not in chunk:
                    found.append(f"{path.name}: X-Admin-Token literal")
            for m in re.finditer(r'"name":\s*"x-msp-internal"', text, re.I):
                chunk = text[m.end():m.end() + 260]
                if "$env." not in chunk:
                    found.append(f"{path.name}: x-msp-internal header literal")
        self.assertEqual([], found)

    def test_env_refs_present(self):
        expected = {
            "Request Sweet Pea Access.json": ["$env.MSP_TURNSTILE_SECRET"],
            "Donation Request.json": ["$env.MSP_TURNSTILE_SECRET"],
            "Invite Code Redemption.json": ["$env.MSP_TURNSTILE_SECRET", "$env.MSP_MOONBASE_ADMIN_TOKEN"],
            "SweetPea Telegram Bot (Complete).json": ["$env.MSP_TG_WEBHOOK_SECRET", "$env.MSP_REFERRAL_FEED_TOKEN", "$env.MSP_BOT_ADMIN_TOKEN"],
            "Service Suggestion.json": ["$env.MSP_SUGGEST_TOKEN"],
        }
        for name, refs in expected.items():
            text = (DIR / name).read_text()
            for ref in refs:
                self.assertIn(ref, text, f"{name}: {ref}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
