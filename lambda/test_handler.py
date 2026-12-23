import json
import os
import sys
import types
import unittest


class ClientError(Exception):
    def __init__(self, status):
        self.response = {"ResponseMetadata": {"HTTPStatusCode": status}}


class NoSuchKey(Exception):
    pass


class Body:
    def __init__(self, data):
        self.data = data

    def read(self):
        return self.data


class FakeS3:
    exceptions = types.SimpleNamespace(NoSuchKey=NoSuchKey)

    def __init__(self):
        self.objects = {}
        self.revisions = {}

    def get_object(self, Bucket, Key):
        if Key not in self.objects:
            raise NoSuchKey()
        return {"Body": Body(self.objects[Key].encode()), "ETag": self.etag(Key)}

    def etag(self, key):
        return f'"{self.revisions.get(key, 0)}"'

    def put_object(self, Bucket, Key, Body, IfMatch=None, IfNoneMatch=None, **kwargs):
        if IfMatch is not None and (Key not in self.objects or IfMatch != self.etag(Key)):
            raise ClientError(412)
        if IfNoneMatch == "*" and Key in self.objects:
            raise ClientError(412)
        self.objects[Key] = Body.decode() if isinstance(Body, bytes) else Body
        self.revisions[Key] = self.revisions.get(Key, 0) + 1
        return {"ETag": self.etag(Key)}


fake = FakeS3()
sys.modules["boto3"] = types.SimpleNamespace(client=lambda name: fake)
sys.modules["botocore.exceptions"] = types.SimpleNamespace(ClientError=ClientError)
os.environ.update(BUCKET="bucket")
import handler  # noqa: E402

GM = {"sub": "1", "email": "GM@example.com", "email_verified": "true"}
KAI = {"sub": "2", "email": "kai@example.com", "email_verified": "true"}


def call(claims, method, path, body=None):
    event = {
        "requestContext": {"authorizer": {"jwt": {"claims": claims}}, "http": {"method": method}},
        "rawPath": path,
        "body": None if body is None else json.dumps(body, ensure_ascii=False),
    }
    out = handler.handler(event, None)
    return out["statusCode"], json.loads(out["body"]) if "body" in out else None


class Allowlist(unittest.TestCase):
    def setUp(self):
        fake.objects.clear()
        fake.revisions.clear()
        fake.objects["allowed.json"] = json.dumps({"emails": ["gm@EXAMPLE.com"]})

    def test_a_listed_email_gets_in_whatever_its_case(self):
        self.assertEqual(call(GM, "GET", "/me"), (200, {"email": "gm@example.com"}))
        self.assertEqual(call(GM, "GET", "/campaigns"), (200, []))

    def test_an_unlisted_email_is_refused_and_told_which_email_it_used(self):
        self.assertEqual(call(KAI, "GET", "/me"), (403, {"error": "kai@example.com is not on the player list; ask the GM"}))
        self.assertEqual(call(KAI, "GET", "/campaigns")[0], 403)

    def test_no_list_lets_nobody_in(self):
        del fake.objects["allowed.json"]
        self.assertEqual(call(GM, "GET", "/me")[0], 403)

    def test_an_unverified_email_is_refused(self):
        self.assertEqual(call({**GM, "email_verified": "false"}, "GET", "/me")[0], 403)

    def test_a_large_body_is_refused(self):
        self.assertEqual(call(GM, "PUT", "/campaigns", ["x" * handler.MAX_BODY])[0], 413)

    def test_dnd_save_is_per_subject_and_bootstrap_returns_saved_record(self):
        fake.objects["dnd/catalog.json"] = json.dumps({"catalog": {"spells": [], "known": []}, "colleges": {}})
        character_id = "00000000-0000-0000-0000-000000000001"
        roster = {"version": 2, "active": character_id, "characters": [
            {"id": character_id, "record": {"version": 1, "fields": {"name": "Kai"}}},
        ]}
        self.assertEqual(call(KAI, "PUT", "/dnd/character", roster)[0], 403)
        self.assertEqual(call(GM, "PUT", "/dnd/character", roster)[0], 200)
        self.assertEqual(json.loads(fake.objects["dnd/characters/1.json"]), roster)
        status, data = call(GM, "GET", "/dnd/bootstrap")
        self.assertEqual(status, 200)
        self.assertEqual(data["character"], roster)
        self.assertNotIn("email", data)
        self.assertEqual(data["subject"], GM["sub"])
        fake.objects["allowed.json"] = json.dumps({"emails": [GM["email"], KAI["email"]]})
        self.assertIsNone(call(KAI, "GET", "/dnd/bootstrap")[1]["character"])

    def test_dnd_roster_migrates_legacy_save_and_rejects_stale_writes(self):
        fake.objects["dnd/catalog.json"] = json.dumps({"catalog": {}, "colleges": {}})
        first_id = "00000000-0000-0000-0000-000000000001"
        second_id = "00000000-0000-0000-0000-000000000002"
        first = {"version": 1, "fields": {"profile": {"name": "Chad"}}}
        second = {"version": 1, "fields": {"profile": {"name": "Lyra"}}}
        fake.objects["dnd/characters/1.json"] = json.dumps(first)
        legacy = call(GM, "GET", "/dnd/bootstrap")[1]
        self.assertEqual(legacy["character"], first)
        roster = {"version": 2, "active": second_id, "characters": [
            {"id": first_id, "record": first},
            {"id": second_id, "record": second},
        ]}
        self.assertEqual(call(GM, "PUT", "/dnd/character", roster)[0], 409)
        status, saved = call(GM, "PUT", "/dnd/character", {**roster, "revision": legacy["revision"]})
        self.assertEqual(status, 200)
        after = call(GM, "GET", "/dnd/bootstrap")[1]
        self.assertEqual(after["character"], roster)
        self.assertEqual(after["revision"], saved["revision"])
        self.assertEqual(call(GM, "PUT", "/dnd/character", {**roster, "revision": legacy["revision"]})[0], 409)
        self.assertEqual(call(GM, "PUT", "/dnd/character", first)[0], 400)
        self.assertEqual(call(KAI, "PUT", "/dnd/character", {**roster, "revision": None})[0], 403)
        duplicate = {**roster, "characters": [roster["characters"][1]] * 2}
        self.assertEqual(call(GM, "PUT", "/dnd/character", duplicate)[0], 400)

    def test_dnd_accepts_a_full_roster(self):
        notes = dict.fromkeys(
            ("equipment", "proficiencies", "personality", "ideals", "bonds", "flaws", "features", "backstory"),
            "あ" * 3000,
        )
        entries = [
            {"id": f"00000000-0000-0000-0000-{index:012d}", "record": {"version": 1, "fields": {"notes": notes}}}
            for index in range(12)
        ]
        roster = {"version": 2, "active": entries[0]["id"], "characters": entries}
        status, _ = call(GM, "PUT", "/dnd/character", roster)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(fake.objects["dnd/characters/1.json"]), roster)

    def test_dnd_rejects_invalid_character_records_without_writing(self):
        character_id = "00000000-0000-0000-0000-000000000001"
        for entry in (
            {"id": character_id},
            {"id": character_id, "record": None},
            {"id": character_id, "record": {"fields": {}}},
            {"id": character_id, "record": {"version": True, "fields": {}}},
            {"id": character_id, "record": {"version": 2, "fields": {}}},
            {"id": character_id, "record": {"version": 1, "fields": []}},
        ):
            with self.subTest(entry=entry):
                roster = {"version": 2, "active": character_id, "characters": [entry]}
                self.assertEqual(call(GM, "PUT", "/dnd/character", roster)[0], 400)
                self.assertNotIn("dnd/characters/1.json", fake.objects)

    def test_dnd_rejects_invalid_subject_and_schema_and_reports_missing_catalog(self):
        status = handler.handler({"requestContext": {"authorizer": {"jwt": {"claims": {**GM, "sub": "../x"}}}, "http": {"method": "GET"}}, "rawPath": "/dnd/bootstrap"}, None)
        self.assertEqual(status["statusCode"], 403)
        self.assertEqual(status["headers"]["Cache-Control"], "no-store")
        self.assertEqual(call(GM, "PUT", "/dnd/character", {"version": True, "fields": {}})[0], 400)
        self.assertEqual(call(GM, "GET", "/dnd/bootstrap")[0], 503)


if __name__ == "__main__":
    unittest.main()
