"""PII and credential redaction tests for run-request.py (0.6.0, 0.8.0).

The patterns one by one (hits, exemptions, and the numbers in code they must
leave alone), then end-to-end runs in both modes against the local server.
Every value here is a reserved or published test value: 555-01xx phone
numbers, the 4111/3782 test cards, the documentation SSN.
"""
import json
import os
import unittest
from unittest import mock

from test_run_request import mod, run_main_io, _RunnerFixture, _Handler
from test_build_mode import _BuildFixture


def redact(text):
    counts = {}
    return mod.redact_pii(text, (counts, {})), counts


class PatternTests(unittest.TestCase):
    def assertRedacted(self, text, kind, placeholder):
        out, counts = redact(text)
        self.assertEqual(counts, {kind: 1}, text)
        self.assertIn(placeholder, out)

    def assertUntouched(self, text):
        out, counts = redact(text)
        self.assertEqual((out, counts), (text, {}), text)

    def test_email(self):
        self.assertRedacted("mail jane.roe@university.edu today", "email",
                            "[REDACTED-EMAIL-1]")
        self.assertRedacted('email = "j.roe+lists@mail.co.uk"', "email",
                            "[REDACTED-EMAIL-1]")

    def test_email_exemptions(self):
        for text in ("user@example.com", "a@b.example.org", "x@host.test",
                     "x@foo.invalid", "root@localhost.localhost",
                     "git@github.com:org/repo.git",
                     "noreply@anthropic.com", "no-reply@service.io",
                     "icon@2x.png", "logo@3x.webp", "@property", "react@18.3.1",
                     "npm i pkg@latest"):
            self.assertUntouched(text)

    def test_phone(self):
        for text in ("call (315) 555-0142", "315-555-0142", "315.555.0142",
                     "+1 315 555 0142", "+44 20 7946 0958",
                     "+44 (0)20 7946 0958", "+49 30 901820",
                     "+1(315) 555-0142", "+82-55-540-6441",
                     "+13155550142", "1-315-555-0142", "1.315.555.0142"):
            self.assertRedacted(text, "phone", "[REDACTED-PHONE-1]")

    def test_phone_extension_stays_outside(self):
        out, counts = redact("call 315-555-0142x89")
        self.assertEqual((out, counts),
                         ("call [REDACTED-PHONE-1]x89", {"phone": 1}))

    def test_phone_digit_bounds(self):
        for text in ("+44 20", "+1 2345 6789 0123 4567",  # 4 and 17 digits
                     "+1792741541", "+1792741541000"):  # timestamps
            self.assertUntouched(text)

    def test_placeholders_pass_through(self):
        self.assertUntouched("[REDACTED-EMAIL-1] and [REDACTED-PHONE-2]")

    def test_numbering_continues_past_existing_placeholders(self):
        out, obj_counts = mod.redact_request(
            {"messages": [{"content": "round one: [REDACTED-EMAIL-1]; "
                                      "new: bob@uni.edu"}]})
        self.assertEqual(out["messages"][0]["content"],
                         "round one: [REDACTED-EMAIL-1]; "
                         "new: [REDACTED-EMAIL-2]")
        self.assertEqual(obj_counts, {"email": 1})

    def test_ssn(self):
        self.assertRedacted("SSN 123-45-6789.", "ssn", "[REDACTED-SSN-1]")

    def test_ssn_invalid_areas_untouched(self):
        for text in ("000-12-3456", "666-12-3456", "912-34-5678",
                     "123-00-4567", "123-45-0000"):
            self.assertUntouched(text)

    def test_card(self):
        for text in ("4111 1111 1111 1111", "4111-1111-1111-1111",
                     "4111111111111111", "3782 822463 10005",
                     "378282246310005", "6011 1111 1111 1117",
                     "2221 0000 0000 0009"):
            self.assertRedacted(text, "card", "[REDACTED-CARD-1]")

    def test_card_needs_luhn_and_prefix(self):
        for text in ("4111 1111 1111 1112",   # fails Luhn
                     "1111 1111 1111 1117",   # Luhn-valid, no card prefix
                     "411111111111111",       # 15 digits but not Amex
                     "4111-1111 1111 1111",   # mixed separators
                     "2800 0000 0000 0006"):  # Luhn-valid, past 2720
            self.assertUntouched(text)

    def test_numbers_in_code_untouched(self):
        for text in ("created 1792741541", "ts_ms = 1792741541000",
                     "ts_us = 1792741541000000", "2026-10-23",
                     "DOI 10.1177/2515245918817284",
                     "DOI 10.1093/mind/110.440.1027", "x = 0.4111111111111111",
                     "version 1.2.3", "host 192.168.100.200",
                     "Vols. 270-273 2339", "a + 1 2 3",
                     "+1 192.168.100.200", "at +1 2026-10-23 12:00",
                     "hex 4242424242424242abc"):
            self.assertUntouched(text)

    def test_two_x_domain_is_a_real_address(self):
        self.assertRedacted("staff@2x.edu", "email", "[REDACTED-EMAIL-1]")

    def test_same_value_same_number_counts_every_replacement(self):
        out, counts = redact("a@uni.edu, b@uni.edu, A@uni.edu, "
                             "315-555-0142, (315) 555-0142")
        self.assertEqual(counts, {"email": 3, "phone": 2})
        self.assertEqual(out, "[REDACTED-EMAIL-1], [REDACTED-EMAIL-2], "
                              "[REDACTED-EMAIL-1], [REDACTED-PHONE-1], "
                              "[REDACTED-PHONE-1]")

    def test_redact_obj_walks_keys_and_values(self):
        counts = {}
        obj = {"model": "m", "jane@uni.edu": 1,
               "messages": [{"content": "from jane@uni.edu"}, 7, None]}
        out = mod.redact_obj(obj, (counts, {}))
        self.assertEqual(out["messages"][0]["content"],
                         "from [REDACTED-EMAIL-1]")
        self.assertIn("[REDACTED-EMAIL-1]", out)
        self.assertNotIn("jane@uni.edu", out)
        self.assertEqual(out["messages"][1:], [7, None])
        self.assertEqual(counts, {"email": 2})

    def test_colliding_keys_raise(self):
        with self.assertRaises(ValueError):
            mod.redact_obj({"a@uni.edu": 1, "[REDACTED-EMAIL-1]": 2}, ({}, {}))


# Token-shaped test values are assembled at import, so no file in this
# repository holds a string that a secret scanner would report.
_B = "a1B2c3D4e5F6g7H8i9J0"            # 20 characters, letters and digits
FAKE_TOKENS = (
    "AK" + "IA" + "IOSFODNN7EXAMPLE",                   # AWS's documentation id
    "gh" + "p_" + _B + _B[:16],
    "github" + "_pat_" + _B + "_" + _B,
    "gl" + "pat-" + _B,
    "xo" + "xb-" + "1234567890-" + _B,
    "s" + "k-" + "proj-" + _B,
    "s" + "k_live_" + _B,
    "AI" + "za" + _B + _B[:15],
    "ey" + "J" + _B + ".ey" + "J" + _B + "." + _B,      # JWT
    "np" + "m_" + _B + _B[:16],
    "h" + "f_" + _B + _B[:14],
    "xap" + "p-1-" + _B,
    "https://hooks.slack" + ".com/services/T0000/B0000/" + _B,
)
FAKE_KEY = ("-----BEGIN RSA PRIVATE" + " KEY-----\nMIIEow" + _B + "\n" + _B
            + "\n-----END RSA PRIVATE" + " KEY-----")


class SecretPatternTests(unittest.TestCase):
    def assertSecret(self, text, expected):
        out, counts = redact(text)
        self.assertEqual((out, counts), (expected, {"secret": 1}), text)

    def assertUntouched(self, text):
        out, counts = redact(text)
        self.assertEqual((out, counts), (text, {}), text)

    def test_prefixed_tokens(self):
        for token in FAKE_TOKENS:
            self.assertSecret("key: %s," % token, "key: [REDACTED-SECRET-1],")

    def test_private_key_block(self):
        self.assertSecret('KEY = """%s"""' % FAKE_KEY,
                          'KEY = """[REDACTED-SECRET-1]"""')
        # cat -n numbering between the lines, and a block with no END line
        numbered = FAKE_KEY.replace("\n", "\n     7\t")
        self.assertSecret("x\n" + numbered + "\ny", "x\n[REDACTED-SECRET-1]\ny")
        out, counts = redact(FAKE_KEY.rsplit("\n", 1)[0] + "\nA1E=\n\nNext line.")
        self.assertEqual((out, counts),
                         ("[REDACTED-SECRET-1]\n\nNext line.", {"secret": 1}))
        # a mention in prose loses the header only
        out, counts = redact("the -----BEGIN PRIVATE" + " KEY----- header is "
                             "required")
        self.assertEqual(out, "the [REDACTED-SECRET-1] header is required")

    def test_public_key_untouched(self):
        self.assertUntouched("-----BEGIN PUBLIC KEY-----\nMIIBIjAN\n"
                             "-----END PUBLIC KEY-----")

    def test_url_password_only(self):
        self.assertSecret(
            "postgresql://admin:Tr0ub4dor&3xK@db.internal.example:5432/sis",
            "postgresql://admin:[REDACTED-SECRET-1]@db.internal.example:5432/sis")
        self.assertSecret("https://u:p4ssw0rd@host.test/x",
                          "https://u:[REDACTED-SECRET-1]@host.test/x")
        self.assertSecret("amqp://svc:hunter@mq.host.test",   # no digit
                          "amqp://svc:[REDACTED-SECRET-1]@mq.host.test")

    def test_url_without_password_untouched(self):
        for text in ("https://example.com:8443/a@b", "ssh://git@github.com/o/r",
                     "git@github.com:org/repo.git", "http://localhost:8080/",
                     "postgres://user:${DB_PASS}@host.test/db",
                     "postgres://user:{{ db_pass }}@host.test/db",
                     "redis://:<password>@host.test:6379",
                     "mysql://root:****@host.test",
                     "https://host.test:8443?contact=x@host.test",
                     "https://host.test:8443#a@b"):
            self.assertUntouched(text)

    def test_url_stand_in_and_encoded_password_replaced(self):
        # Left in place, "password@db.uni.edu" would read as an address and
        # the host would go instead.
        out, counts = redact("postgres://user:password@db.uni.edu/sis")
        self.assertEqual((out, counts), (
            "postgres://user:[REDACTED-SECRET-1]@db.uni.edu/sis", {"secret": 1}))
        for pw in ("%21Autumn7", "%s", "$ecret", "p@ssw0rd"):
            self.assertSecret("https://u:%s@db.uni.edu/" % pw,
                              "https://u:[REDACTED-SECRET-1]@db.uni.edu/")

    def test_template_url_keeps_a_real_host(self):
        self.assertUntouched("postgres://user:${DB_PASS}@db.uni.edu/sis")

    def test_quoted_assignment(self):
        for text, expected in (
                ('API_KEY = "%s"' % _B, 'API_KEY = "[REDACTED-SECRET-1]"'),
                ("client_secret: 'Xy7!kd93-Qp'",
                 "client_secret: '[REDACTED-SECRET-1]'"),
                ('{"password": "hunter22b"}',
                 '{"password": "[REDACTED-SECRET-1]"}'),
                ('AWS_SECRET_ACCESS_KEY="wJa1rXUt/K7MDENG/bPxRfi"',
                 'AWS_SECRET_ACCESS_KEY="[REDACTED-SECRET-1]"'),
                ('db_passwd="Autumn!2026"', 'db_passwd="[REDACTED-SECRET-1]"'),
                ('{"password": "hunter2"}', '{"password": "[REDACTED-SECRET-1]"}'),
                ('password = "CorrectHorseBatteryStaple"',   # long, no digit
                 'password = "[REDACTED-SECRET-1]"')):
            self.assertSecret(text, expected)

    def test_env_assignment(self):
        self.assertSecret("export GITHUB_TOKEN=%s\nPORT=8080" % _B,
                          "export GITHUB_TOKEN=[REDACTED-SECRET-1]\nPORT=8080")
        self.assertSecret("DB_PASSWORD=Tr0ub4dor3xK",
                          "DB_PASSWORD=[REDACTED-SECRET-1]")
        self.assertSecret('docker run -e "DB_PASSWORD=hunter22z" app:latest',
                          'docker run -e "DB_PASSWORD=[REDACTED-SECRET-1]" '
                          'app:latest')

    def test_password_in_prose_and_bearer(self):
        self.assertSecret("ssh deploy (password: Autumn!2026)",
                          "ssh deploy (password: [REDACTED-SECRET-1])")
        self.assertSecret("  db_password: hunter22x",
                          "  db_password: [REDACTED-SECRET-1]")
        self.assertSecret("Authorization: Bearer %s%s" % (_B, _B),
                          "Authorization: Bearer [REDACTED-SECRET-1]")
        self.assertSecret("authorization: bearer %s" % _B,
                          "authorization: bearer [REDACTED-SECRET-1]")
        self.assertSecret('"Authorization": "Basic %s=="' % _B,
                          '"Authorization": "Basic [REDACTED-SECRET-1]"')

    def test_bare_assignment_to_a_telling_name(self):
        for text, expected in (
                ("X-API-Key: %s" % _B, "X-API-Key: [REDACTED-SECRET-1]"),
                ("client_secret: Xy7kd93Qp", "client_secret: [REDACTED-SECRET-1]"),
                ('curl "https://api.host.test/v1?api_key=Zk98sT2mQp4vR6&f=json"',
                 'curl "https://api.host.test/v1?api_key=[REDACTED-SECRET-1]'
                 '&f=json"'),
                ("run --password=hunter22z'", "run --password=[REDACTED-SECRET-1]'"),
                ("access_token = abc123def==\n",
                 "access_token = [REDACTED-SECRET-1]\n")):
            self.assertSecret(text, expected)

    def test_token_inside_a_longer_labelled_value_goes_whole(self):
        inner = FAKE_TOKENS[1]
        self.assertSecret('client_secret = "part7.%s.tail8"' % inner,
                          'client_secret = "[REDACTED-SECRET-1]"')
        self.assertSecret("Bearer %s.tail8tail8" % inner,
                          "Bearer [REDACTED-SECRET-1]")

    def test_jwt_with_a_short_payload(self):
        self.assertSecret("jwt " + "ey" + "J" + _B + ".e30." + _B,
                          "jwt [REDACTED-SECRET-1]")

    def test_many_distinct_values_number_in_order(self):
        text = "\n".join("DB_PASSWORD=Fixture%08d" % i for i in range(3000))
        out, counts = redact(text)
        self.assertEqual(counts, {"secret": 3000})
        self.assertTrue(out.endswith("DB_PASSWORD=[REDACTED-SECRET-3000]"))

    def test_chained_names_stay_fast(self):
        import time
        text = "a_password=" * 40000 + "make_password()"
        t0 = time.time()
        redact(text)
        self.assertLess(time.time() - t0, 5)

    def test_code_that_only_names_a_secret_untouched(self):
        for text in ('password = "changeme"', 'token = "placeholder"',
                     'api_key = os.environ["OPENAI_API_KEY"]',
                     "token = get_token(user1)", "password = args.password",
                     'password = config2.get("DB_PASSWORD")',
                     "api_key = load_key2(path)", "secret: abc12345",
                     'api_key = "${API_KEY_1}"', 'token = "{{ tok_v2 }}"',
                     "self.password = credentials.password",
                     "client(api_key=s2_api_key)",
                     "password = settings2.password",
                     '"eos_token": "<|end_of_sentence|>"',
                     'api_key = "<YOUR_API_KEY_HERE>"',
                     '"token": "--------------------"',
                     'password = "your-password"',
                     'api_key = "[REDACTED-SECRET-3]"',
                     'tokenizer = "gpt2-large"', 'token_type = "Bearer"',
                     '"token": "\\\\x20the1abc"',  # a tokenizer dump
                     "max_tokens = 16384", "MAX_TOKENS=128000",
                     'key = "sha256-abc123"', "API_KEY=${API_KEY}",
                     "API_KEY=$(cat key1.txt)", 'secret = "[SECRET-1]"',
                     'password: "{{ vault_pw1 }}"', "password: str",
                     "Bearer token required", "the sk-learn-style-estimator",
                     "sha 9f2c1e7a4b8d0c3e5f6a7b8c9d0e1f2a3b4c5d6e",
                     "id 3f2b8c1e-7a4d-4e9b-8c2f-1d5e6a7b8c9d",
                     "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61"
                     "f20015ad"):
            self.assertUntouched(text)

    def test_token_inside_an_assignment_is_replaced_once(self):
        out, counts = redact('GITHUB_TOKEN = "%s"' % FAKE_TOKENS[1])
        self.assertEqual((out, counts),
                         ('GITHUB_TOKEN = "[REDACTED-SECRET-1]"', {"secret": 1}))

    def test_url_password_leaves_no_fragment_for_the_email_shape(self):
        out, counts = redact("postgresql://sync:Tr0ub4dor&3xK@db-02.uni.edu/sis")
        self.assertEqual(counts, {"secret": 1})
        self.assertNotIn("Tr0ub4dor", out)
        self.assertIn("@db-02.uni.edu", out)

    def test_same_secret_same_number(self):
        out, counts = redact("a %s b %s c %s" % (FAKE_TOKENS[1], FAKE_TOKENS[3],
                                                 FAKE_TOKENS[1]))
        self.assertEqual(out, "a [REDACTED-SECRET-1] b [REDACTED-SECRET-2] "
                              "c [REDACTED-SECRET-1]")
        self.assertEqual(counts, {"secret": 3})


PII_PROMPT = ("Review this.\nauthor = jane.roe@university.edu\n"
              "phone = (315) 555-0142\nssn = 123-45-6789\n"
              "card = 4111 1111 1111 1111\n")
ORIGINALS = ("jane.roe", "555-0142", "123-45-6789", "4111 1111")
ALL_FOUR = {"email": 1, "phone": 1, "ssn": 1, "card": 1}


class BuildModeRedactionTests(_BuildFixture, unittest.TestCase):
    def run_build(self, text):
        url = self.json_server("the review")
        prompt = self.write_prompt(text)
        with self.patch_provider("openai", url):
            out, _err, code = run_main_io(
                ["--long", "--no-stream", "--prompt-file", prompt, "openai",
                 self.base], {"OPENAI_API_KEY": "k"})
        return json.loads(out), code

    def test_sent_body_and_artifacts_carry_placeholders_only(self):
        envelope, code = self.run_build(PII_PROMPT)
        self.assertEqual(code, 0)
        self.assertEqual(envelope["redactions"], ALL_FOUR)
        sent = json.dumps(self.sent())
        for placeholder in ("[REDACTED-EMAIL-1]", "[REDACTED-PHONE-1]",
                            "[REDACTED-SSN-1]", "[REDACTED-CARD-1]"):
            self.assertIn(placeholder, sent)
        for path in (self.base + "-request.json", self.base + "-log.txt",
                     self.base + "-envelope.json"):
            with open(path) as f:
                content = f.read()
            for original in ORIGINALS:
                self.assertNotIn(original, content, path)
        for original in ORIGINALS:
            self.assertNotIn(original, sent)
        with open(self.base + "-log.txt") as f:
            self.assertIn("redacted before sending: card=1, email=1, "
                          "phone=1, ssn=1", f.read())

    def test_model_field_is_scanned_too(self):
        url = self.json_server()
        prompt = self.write_prompt("clean")
        with self.patch_provider("openai", url):
            out, _err, code = run_main_io(
                ["--long", "--no-stream", "--prompt-file", prompt,
                 "--model", "jane@uni.edu", "openai", self.base],
                {"OPENAI_API_KEY": "k"})
        self.assertEqual(self.sent()["model"], "[REDACTED-EMAIL-1]")

    def test_gate_refusal_still_reports_redactions(self):
        prompt = self.write_prompt(PII_PROMPT)
        out, _err, code = run_main_io(
            ["--prompt-file", prompt, "openai", self.base],
            {"OPENAI_API_KEY": "k"})
        self.assertEqual(code, 2)
        envelope = json.loads(out)
        self.assertIn("long-path request refused", envelope["detail"])
        self.assertEqual(envelope["redactions"], ALL_FOUR)

    def test_clean_prompt_has_no_redactions_field(self):
        envelope, code = self.run_build("nothing personal here")
        self.assertEqual(code, 0)
        self.assertNotIn("redactions", envelope)

    def test_redaction_failure_fails_closed(self):
        url = self.json_server()
        prompt = self.write_prompt(PII_PROMPT)
        with self.patch_provider("openai", url), \
                mock.patch.object(mod, "redact_pii",
                                  side_effect=RuntimeError("jane@uni.edu")):
            out, _err, code = run_main_io(
                ["--long", "--prompt-file", prompt, "openai", self.base],
                {"OPENAI_API_KEY": "k"})
        self.assertEqual(code, 2)
        envelope = json.loads(out)
        self.assertEqual(envelope["status"], "usage_error")
        self.assertIn("nothing was sent (RuntimeError)", envelope["detail"])
        self.assertNotIn("jane", out)
        self.assertEqual(_Handler.requests, [])


class LegacyModeRedactionTests(_RunnerFixture, unittest.TestCase):
    def test_legacy_body_redacted_and_input_file_untouched(self):
        url = self.start_server(lambda h: h.send_json(200, {
            "choices": [{"message": {"content": "ok"},
                         "finish_reason": "stop"}]}))
        req = self.write_request({"model": "m", "reasoning_effort": "low",
                                  "messages": [{"role": "user",
                                                "content": PII_PROMPT}]})
        with open(req) as f:
            before = f.read()
        with self.patch_provider("openai", url):
            out, _err, code = run_main_io(["--no-stream", "openai", req,
                                           self.base],
                                          {"OPENAI_API_KEY": "k"})
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["redactions"], ALL_FOUR)
        sent = json.dumps(_Handler.requests[0][1])
        for original in ORIGINALS:
            self.assertNotIn(original, sent)
        with open(req) as f:
            self.assertEqual(f.read(), before)

    def test_duplicate_key_cannot_smuggle_a_value(self):
        # json.loads keeps the last "messages"; the raw bytes still hold the
        # first. Only the re-serialized scanned object may reach the wire.
        url = self.start_server(lambda h: h.send_json(200, {
            "choices": [{"message": {"content": "ok"},
                         "finish_reason": "stop"}]}))
        req = os.path.join(self.dir.name, "dup.json")
        with open(req, "w") as f:
            f.write('{"model": "m", "reasoning_effort": "low", '
                    '"messages": [{"role": "user", "content": "jane@uni.edu"}], '
                    '"messages": [{"role": "user", "content": "hello"}]}')
        with self.patch_provider("openai", url):
            out, _err, code = run_main_io(["--no-stream", "openai", req,
                                           self.base],
                                          {"OPENAI_API_KEY": "k"})
        self.assertEqual(code, 0)
        self.assertEqual(_Handler.raw_bodies[0].count(b"jane"), 0)

    def test_legacy_redaction_failure_fails_closed(self):
        url = self.start_server(lambda h: h.send_json(200, {}))
        req = self.write_request({"model": "m", "reasoning_effort": "low",
                                  "messages": [{"role": "user",
                                                "content": "x"}]})
        with self.patch_provider("openai", url), \
                mock.patch.object(mod, "redact_pii",
                                  side_effect=RuntimeError("boom")):
            out, _err, code = run_main_io(["openai", req, self.base],
                                          {"OPENAI_API_KEY": "k"})
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out)["status"], "usage_error")
        self.assertEqual(_Handler.requests, [])


if __name__ == "__main__":
    unittest.main()
