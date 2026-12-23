"""The Django side of `hub-contract.json`, the messages between Django and hub-io (hubio/, card P4-0).

The image is built from ./backend, so the app keeps a copy (backend/hub/hub-contract.json) of the file at the repository
root, which the hub-io image is built with. docker-compose-test.yml mounts the root file read-only so that the two can be
compared here: change one, copy it over the other.
"""

import os
import stat
from pathlib import Path

from django.apps import apps
from django.test import SimpleTestCase

from hub import contract

ROOT = Path(__file__).resolve().parents[3]  # <repo> (in the test container: /usr/src)

KEY = "0123456789ab4def8123456789abcdef"
INSPECT = {"job_id": 1, "job_key": KEY, "repo_id": "HuggingFaceFW/fineweb-2"}


class ContractFileTests(SimpleTestCase):
    def test_the_hub_app_is_installed(self):
        self.assertTrue(apps.is_installed("hub"))

    def test_the_copy_is_identical_to_the_file_hubio_is_built_with(self):
        shared = ROOT / "hub-contract.json"
        self.assertTrue(shared.is_file(), f"{shared} is not mounted in the test container (docker-compose-test.yml)")
        self.assertEqual(
            contract.PATH.read_bytes(),
            shared.read_bytes(),
            "backend/hub/hub-contract.json differs from hub-contract.json: cp hub-contract.json backend/hub/",
        )

    def test_the_contract_parses(self):
        data = contract.load()
        self.assertEqual(data["version"], contract.VERSION)
        self.assertEqual(contract.QUEUES, {"to_hubio": "hubio", "to_django": "default"})
        self.assertEqual(contract.REDIS_KEYS["heartbeat"], "hubio:heartbeat")

    def test_task_names_fit_the_django_side(self):
        self.assertEqual(contract.TO_HUBIO["hubio.ping"], {"args": []})
        self.assertTrue(contract.TO_DJANGO)
        for name in contract.TO_DJANGO:
            app, module, _ = name.split(".")
            self.assertEqual((app, module), ("hub", "tasks"), name)

    def test_django_runs_the_queue_hubio_answers_to(self):
        from shoonya_backend.celery import celery_app

        self.assertEqual(celery_app.conf.task_default_queue, contract.QUEUES["to_django"])


class ValidateTests(SimpleTestCase):
    def test_accepted_messages(self):
        contract.validate("hubio.ping", [])
        contract.validate("hubio.inspect", [INSPECT])
        contract.validate("hub.tasks.heartbeat", [1])

    def test_refused_messages(self):
        for name, args in [
            ("hubio.unknown", []),
            ("hubio.ping", [1]),
            ("hubio.inspect", [{**INSPECT, "token": "x"}]),
            ("hubio.inspect", [{**INSPECT, "job_key": "../x"}]),
            ("hubio.inspect", [{**INSPECT, "repo_id": "a/b\n"}]),
            ("hubio.inspect", [{**INSPECT, "job_id": 0}]),
            ("hub.tasks.heartbeat", [True]),
        ]:
            with self.subTest(name=name, args=args), self.assertRaises(contract.ContractError):
                contract.validate(name, args)

    def test_the_error_names_the_place_but_not_the_value(self):
        with self.assertRaises(contract.ContractError) as caught:
            contract.validate("hubio.inspect", [{**INSPECT, "repo_id": "SECRET-VALUE"}])
        self.assertIn("repo_id", str(caught.exception))
        self.assertNotIn("SECRET-VALUE", str(caught.exception))

    def test_every_schema_keyword_is_one_the_django_validator_applies(self):
        """hub-io validates with JSON Schema 2020-12; this side has jsonschema 3.2 (draft 7), which silently ignores a
        keyword it does not know, and everything beside a `$ref`. A contract that used either would be checked on one
        side only."""
        applied = {
            "$ref", "additionalProperties", "anyOf", "enum", "items", "maxItems", "maxLength", "maxProperties",
            "maximum", "minItems", "minProperties", "minimum", "pattern", "properties", "propertyNames", "required", "type",
        }  # fmt: skip

        def walk(schema, place):
            if isinstance(schema, list):
                for each in schema:
                    walk(each, place)
            elif isinstance(schema, dict):
                self.assertEqual(set(schema) - applied, set(), place)
                if "$ref" in schema:
                    self.assertEqual(list(schema), ["$ref"], place)
                for key, value in schema.items():
                    if key == "properties":
                        for name, each in value.items():
                            walk(each, f"{place}.{name}")
                    elif key not in ("enum", "required"):
                        walk(value, f"{place}.{key}")

        data = contract.load()
        for name, schema in data["$defs"].items():
            walk(schema, name)
        for direction in ("to_hubio", "to_django"):
            for name, task in data[direction].items():
                for argument in task["args"]:
                    walk(argument["schema"], name)


class JobFolderTests(SimpleTestCase):
    def test_the_image_has_the_job_folder_of_the_shared_volume(self):
        """Docker copies the mount point's owner into an empty named volume, whichever container mounts it first: both
        images must have it owned by uid 10001."""
        info = os.stat("/var/lib/shoonya-hub")
        self.assertEqual((info.st_uid, info.st_gid), (10001, 10001))
        self.assertEqual(stat.S_IMODE(info.st_mode), 0o750)
