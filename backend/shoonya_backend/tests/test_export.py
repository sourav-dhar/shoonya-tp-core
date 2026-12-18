"""I6: JSON project exports are written to EXPORT_DIR, not to /usr."""
import json
import os
import tempfile
from types import SimpleNamespace
from unittest import mock

from django.test import SimpleTestCase
from label_studio_tools.core.label_config import parse_config

from tasks import models as task_models

CONFIG = (
    '<View><Text name="text" value="$text"/>'
    '<Choices name="c" toName="text"><Choice value="a"/></Choices></View>'
)


class JsonExportTests(SimpleTestCase):
    def test_json_export_end_to_end_in_a_configurable_directory(self):
        project = SimpleNamespace(
            id=424242,
            title="export check",
            label_config=CONFIG,
            tasks=SimpleNamespace(count=lambda: 1),
            get_parsed_config=lambda: parse_config(CONFIG),
        )
        tasks = [{"id": 1, "data": {"text": "namaste"}, "annotations": []}]
        with tempfile.TemporaryDirectory() as tmp:
            target = os.path.join(tmp, "exports")  # does not exist yet: must be created
            with mock.patch.object(
                task_models, "EXPORT_DIR", target
            ), mock.patch.object(task_models.Annotation, "objects") as annotations:
                annotations.filter.return_value.count.return_value = 0
                (
                    stream,
                    content_type,
                    filename,
                ) = task_models.DataExport.generate_export_file(
                    project, tasks, "JSON", False, {}
                )
            data = json.loads(stream.read())
            self.assertEqual(data[0]["data"]["text"], "namaste")
            self.assertTrue(filename.endswith(".json"))
            # the intermediate result and info files are cleaned up after conversion
            self.assertEqual(os.listdir(target), [])
