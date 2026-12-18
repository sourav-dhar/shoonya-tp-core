"""Wave 5, I2 (backend part): the label config is never taken from a request and what is stored or shipped
is checked against a policy (no HyperText, Style, script, event handlers, inline markup)."""
from unittest import mock

from projects.label_config_policy import LabelConfigRefused, check_label_config, is_acceptable
from projects.registry_helper import ProjectRegistry

from .helpers import TenantTestCase

PAYLOADS = {
    "inline HyperText": '<View><HyperText name="p" value="&lt;img src=x onerror=alert(1)&gt;"/></View>',
    "HyperText of a field": '<View><HyperText name="p" value="$text"/></View>',
    "hypertext lower case": '<View><hypertext name="p" value="$text"/></View>',
    "Style": "<View><Style>body{background:url(http://evil/x)}</Style></View>",
    "Style with other rule": "<View><Style>.a{color:red}</Style></View>",
    "script": '<View><script>alert(1)</script></View>',
    "iframe": '<View><iframe src="http://evil"/></View>',
    "event handler": '<View><Text name="t" value="$text" onclick="alert(1)"/></View>',
    "event handler upper case": '<View><Text name="t" value="$text" onMouseOver="alert(1)"/></View>',
    "javascript url": '<View><Text name="t" value="javascript:alert(1)"/></View>',
    "markup in a value": '<View><Header value="&lt;b&gt;x&lt;/b&gt;"/></View>',
    "css url in style attribute": '<View style="background:url(http://evil/x)"><Text name="t" value="$t"/></View>',
    "entity": '<!DOCTYPE v [<!ENTITY x "y">]><View><Text name="t" value="&x;"/></View>',
    "not xml": "<View><Text",
    "comment": "<View><!-- x --></View>",
}


class PolicyTests(TenantTestCase):
    def test_dangerous_configs_are_refused(self):
        for name, payload in PAYLOADS.items():
            with self.assertRaises(LabelConfigRefused, msg=name):
                check_label_config(payload)

    def test_ordinary_configs_pass(self):
        for ok in (
            "",
            None,
            '<View><Header value="$language Sentence"/><Text name="t" value="$text"/>'
            '<TextArea name="a" toName="t" rows="3"/><Choices name="c" toName="t"><Choice value="Yes"/></Choices></View>',
            "<View><Style>.ant-input { font-size: large; }</Style><Text name='t' value='$t'/></View>",
            '<View style="font-size: large; display: grid; column-gap: 1em"><Audio name="a" value="$audio"/></View>',
        ):
            self.assertTrue(is_acceptable(ok), ok)

    def test_every_template_of_the_registry_passes(self):
        registry = ProjectRegistry.get_instance()
        n = 0
        for name, data in registry.project_types.items():
            payload = data.get("label_studio_jsx_payload")
            if payload:
                n += 1
                check_label_config(payload)
        self.assertGreater(n, 20)


class LabelConfigWritesTests(TenantTestCase):
    GOOD = '<View><Text name="text" value="$text"/></View>'

    def setUp(self):
        super().setUp()
        self.project_a.label_config = self.GOOD
        self.project_a.project_type = "MonolingualTranslation"
        self.project_a.project_mode = "Annotation"
        self.project_a.save()

    def stored(self):
        self.project_a.refresh_from_db()
        return self.project_a.label_config

    def test_a_manager_cannot_write_the_label_config(self):
        evil = PAYLOADS["inline HyperText"]
        full = self.client_for(self.manager).get(f"/projects/{self.project_a.id}/").json()
        for method, body in (
            ("patch", {"title": "Project A", "label_config": evil}),
            ("put", dict(full, label_config=evil)),  # the frontend sends the whole form
        ):
            r = getattr(self.client_for(self.manager), method)(
                f"/projects/{self.project_a.id}/", body, format="json"
            )
            self.assertEqual(r.status_code, 200, (method, r.content[:300]))
            self.assertEqual(self.stored(), self.GOOD, method)
            self.assertNotIn("HyperText", r.content.decode())
        owner_view = self.client_for(self.owner).get(f"/projects/{self.project_a.id}/").json()
        self.assertEqual(owner_view["label_config"], self.GOOD)

    def test_the_label_config_of_a_new_project_comes_from_the_project_type(self):
        from projects.models import Project

        evil = PAYLOADS["Style"]
        with mock.patch("projects.views.create_parameters_for_task_creation.delay"):
            r = self.client_for(self.manager).post(
                "/projects/",
                {
                    "title": "new one",
                    "organization_id": self.org.pk,
                    "workspace_id": self.ws_a.pk,
                    "project_type": "MonolingualTranslation",
                    "project_mode": "Annotation",
                    "dataset_id": [],
                    "required_annotators_per_task": 1,
                    "label_config": evil,
                    "sampling_mode": "f",
                    "sampling_parameters_json": {},
                    "variable_parameters": {},
                    "filter_string": "",
                    "tgt_language": "Hindi",
                    "src_language": "English",
                },
                format="json",
            )
        self.assertEqual(r.status_code, 201, r.content[:300])
        project = Project.objects.get(pk=r.json()["id"])
        registry = ProjectRegistry.get_instance()
        self.assertEqual(
            project.label_config,
            registry.get_label_studio_jsx_payload("MonolingualTranslation"),
        )
        self.assertNotIn("evil", project.label_config)

    def test_a_collection_project_gets_an_empty_config_not_the_request_value(self):
        from projects.models import Project

        r = self.client_for(self.manager).post(
            "/projects/",
            {
                "title": "collection",
                "organization_id": self.org.pk,
                "workspace_id": self.ws_a.pk,
                "project_type": "MonolingualCollection",
                "project_mode": "Collection",
                "dataset_id": [],
                "required_annotators_per_task": 1,
                "label_config": PAYLOADS["script"],
            },
            format="json",
        )
        self.assertIn(r.status_code, (200, 201), r.content[:300])
        project = Project.objects.get(pk=r.json()["id"])
        self.assertNotIn("script", project.label_config or "")

    def test_a_leftover_dangerous_value_is_not_served(self):
        from projects.models import Project

        Project.objects.filter(pk=self.project_a.pk).update(label_config=PAYLOADS["HyperText of a field"])
        registry = ProjectRegistry.get_instance()
        expected = registry.get_label_studio_jsx_payload("MonolingualTranslation")
        for client in (self.client_for(self.annotator), self.client_for(self.manager)):
            data = client.get(f"/projects/{self.project_a.id}/").json()
            self.assertEqual(data["label_config"], expected)
            listing = client.get("/projects/projects_list/optimized/").json()
            self.assertNotIn("HyperText", str(listing))
