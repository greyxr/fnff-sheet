"""FNFF API behind an API Gateway HTTP API. The gateway checks the Google ID token; this checks the email is on the
player list (allowed.json). Anyone else gets 403.
  GET    /me               200 {"email"}
  GET    /characters       200 [{"id", "data"}]
  PUT    /characters/{id}  204; {id} is a client-chosen lowercase UUID; body: object with charName (1-60 chars) and string charCampaign ("" = none)
  DELETE /characters/{id}  204
  GET    /campaigns        200 ["name", ...]
  POST   /campaigns        {"name"} appends; 200 with the list, 409 if it exists
  PUT    /campaigns        body is the whole list (unique names, 1-60 chars); 200 with it
  GET    /ruleset          200 ruleset.json (404 if missing)
  GET    /dnd/bootstrap    private catalog and the signed-in account's D&D roster
  PUT    /dnd/character    versioned roster saved under the Google account subject
S3: allowed.json ({"emails": [...]}, missing = nobody), characters/{id}.json, campaigns.json (missing = []), ruleset.json (uploaded separately).
"""
import json
import os
import re
from urllib.parse import unquote

import boto3
from botocore.exceptions import ClientError

BUCKET = os.environ["BUCKET"]
s3 = boto3.client("s3")

PREFIX = "characters/"
CAMPAIGNS = "campaigns.json"
ALLOWED = "allowed.json"
ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
MAX_NAME = 60
MAX_BODY = 100_000
LIMIT = f"of at most {MAX_NAME} characters"


def respond(status, body=None):
    out = {"statusCode": status, "headers": {"Content-Type": "application/json"}}
    if body is not None:
        out["body"] = body if isinstance(body, str) else json.dumps(body)
    return out


def error(status, message):
    return respond(status, {"error": message})


def valid_name(name):
    return isinstance(name, str) and 0 < len(name) <= MAX_NAME


def is_character(parts):
    return len(parts) == 2 and parts[0] == "characters" and ID.fullmatch(parts[1])


def list_characters():
    chars = []
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=BUCKET, Prefix=PREFIX):
        for obj in page.get("Contents", []):
            data = json.loads(s3.get_object(Bucket=BUCKET, Key=obj["Key"])["Body"].read())
            chars.append({"id": obj["Key"][len(PREFIX):-len(".json")], "data": data})
    return respond(200, chars)


def read_json(key, default):
    try:
        return json.loads(s3.get_object(Bucket=BUCKET, Key=key)["Body"].read())
    except s3.exceptions.NoSuchKey:
        return default


def read_campaigns():
    return read_json(CAMPAIGNS, [])


def write_campaigns(names):
    s3.put_object(Bucket=BUCKET, Key=CAMPAIGNS, Body=json.dumps(names))
    return respond(200, names)


def get_ruleset():
    try:
        return respond(200, s3.get_object(Bucket=BUCKET, Key="ruleset.json")["Body"].read().decode())
    except s3.exceptions.NoSuchKey:
        return error(404, "ruleset.json not found in the bucket")


def read_dnd_save(key):
    try:
        saved = s3.get_object(Bucket=BUCKET, Key=key)
    except s3.exceptions.NoSuchKey:
        return None, None
    return json.loads(saved["Body"].read()), saved["ETag"]


def is_dnd_roster(record):
    if not isinstance(record, dict) or type(record.get("version")) is not int or record["version"] != 2:
        return False
    entries = record.get("characters")
    if not isinstance(entries, list) or not 1 <= len(entries) <= 12:
        return False
    ids = set()
    for entry in entries:
        if not isinstance(entry, dict):
            return False
        character_id = entry.get("id")
        if not isinstance(character_id, str) or not ID.fullmatch(character_id) or character_id in ids:
            return False
        character = entry.get("record")
        if (not isinstance(character, dict) or type(character.get("version")) is not int
                or character["version"] != 1 or not isinstance(character.get("fields"), dict)):
            return False
        ids.add(character_id)
    return isinstance(record.get("active"), str) and record["active"] in ids


def dnd(parts, event, claims, method):
    sub = claims.get("sub")
    if not isinstance(sub, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,255}", sub):
        return error(403, "invalid subject")
    key = f"dnd/characters/{sub}.json"
    if (method, *parts) == ("GET", "dnd", "bootstrap"):
        try:
            seed = read_json("dnd/catalog.json", None)
        except ValueError:
            return error(503, "dnd/catalog.json is not valid JSON")
        if not isinstance(seed, dict) or not all(isinstance(seed.get(key), dict) for key in ("catalog", "colleges")):
            return error(503, "Upload a catalog with catalog and colleges objects to dnd/catalog.json")
        character, revision = read_dnd_save(key)
        return respond(200, {
            "catalog": seed.get("catalog"), "colleges": seed.get("colleges"), "races": seed.get("races", {}),
            "character": character, "revision": revision, "subject": sub,
        })
    if (method, *parts) != ("PUT", "dnd", "character"):
        return error(404, "no such route")
    roster, err = body_json(event)
    if err:
        return err
    if not is_dnd_roster(roster):
        return error(400, "invalid character roster")
    revision = roster.pop("revision", None)
    if revision is not None and (not isinstance(revision, str) or not re.fullmatch(r'"[A-Za-z0-9-]{1,128}"', revision)):
        return error(400, "invalid save revision")
    condition = {"IfMatch": revision} if revision is not None else {"IfNoneMatch": "*"}
    try:
        payload = json.dumps(roster, ensure_ascii=False, allow_nan=False).encode("utf-8")
        saved = s3.put_object(Bucket=BUCKET, Key=key, Body=payload, ContentType="application/json", **condition)
    except (ValueError, RecursionError):
        return error(400, "body is not valid JSON")
    except ClientError as exc:
        if exc.response["ResponseMetadata"]["HTTPStatusCode"] not in (409, 412):
            raise
        return error(409, "Character roster changed since it was loaded")
    return respond(200, {"revision": saved["ETag"]})


def get(parts, event):
    routes = {("characters",): list_characters, ("ruleset",): get_ruleset}
    if tuple(parts) in routes:
        return routes[tuple(parts)]()
    return respond(200, read_campaigns()) if parts == ["campaigns"] else error(404, "no such route")


def post(parts, event):
    if parts != ["campaigns"]:
        return error(404, "no such route")
    body, err = body_json(event)
    if err:
        return err
    name = body.get("name") if isinstance(body, dict) else None
    if not valid_name(name):
        return error(400, f"name must be a non-empty string {LIMIT}")
    names = read_campaigns()
    return error(409, "that campaign already exists") if name in names else write_campaigns(names + [name])


def body_json(event):
    try:
        return json.loads(event.get("body") or ""), None
    except (ValueError, RecursionError):
        return None, error(400, "body is not valid JSON")


def put(parts, event):
    if not is_character(parts) and parts != ["campaigns"]:
        return error(404, "no such route")
    body, err = body_json(event)
    if err:
        return err
    if parts == ["campaigns"]:
        if not isinstance(body, list) or not all(valid_name(n) for n in body) or len(set(body)) != len(body):
            return error(400, f"body must be a list of unique, non-empty strings {LIMIT}")
        return write_campaigns(body)
    if not isinstance(body, dict):
        return error(400, "body must be a JSON object")
    if not valid_name(body.get("charName")):
        return error(400, f"charName must be a non-empty string {LIMIT}")
    if not isinstance(body.get("charCampaign"), str):
        return error(400, "charCampaign must be a string (empty for no campaign)")
    s3.put_object(Bucket=BUCKET, Key=f"{PREFIX}{parts[1]}.json", Body=json.dumps(body))
    return respond(204)


def delete(parts, event):
    if not is_character(parts):
        return error(404, "no such route")
    s3.delete_object(Bucket=BUCKET, Key=f"{PREFIX}{parts[1]}.json")
    return respond(204)


METHODS = {"GET": get, "POST": post, "PUT": put, "DELETE": delete}


def handler(event, context):
    # Split before decoding so an encoded slash cannot add path segments.
    parts = [unquote(p) for p in event["rawPath"].strip("/").split("/")]
    response = dispatch(event, parts)
    if parts[0] == "dnd":
        response["headers"]["Cache-Control"] = "no-store"
    return response


def dispatch(event, parts):
    claims = event["requestContext"]["authorizer"]["jwt"]["claims"]
    if str(claims.get("email_verified")).lower() != "true":
        return error(403, "that Google account's email is not verified")
    email = claims["email"].lower()
    if email not in [e.lower() for e in read_json(ALLOWED, {}).get("emails", [])]:
        return error(403, f"{email} is not on the player list; ask the GM")
    name = event["requestContext"]["http"]["method"]
    if parts[0] == "dnd":
        return dnd(parts, event, claims, name)
    if len(event.get("body") or "") > MAX_BODY:
        return error(413, "body too large")
    method = METHODS.get(name)
    if not method:
        return error(405, "method not allowed")
    if (name, *parts) == ("GET", "me"):
        return respond(200, {"email": email})
    return method(parts, event)
