from django.core.management.base import BaseCommand, CommandError

from projects.annotation_schema import presets
from projects.annotation_schema.generator import generate_label_config
from projects.annotation_schema.spec import canonical_json


class Command(BaseCommand):
    """Print the Label Studio config (or the canonical schema) of a preset.

    For reviewers and for frontend fixtures: ``python manage.py pipeline_render_preset web_text_keep_drop``.
    Reads the preset files only; touches no database."""

    help = "Print the generated label config of a configurable-annotation preset"

    def add_arguments(self, parser):
        parser.add_argument("preset_id", nargs="?", help="the preset to render")
        parser.add_argument("--list", action="store_true", help="list the preset ids")
        parser.add_argument(
            "--json",
            action="store_true",
            help="print the canonical schema JSON instead of the XML",
        )

    def handle(self, *args, **options):
        if options["list"]:
            self.stdout.write("\n".join(presets.preset_ids()) + "\n", ending="")
            return
        preset_id = options["preset_id"]
        if not preset_id:
            raise CommandError(
                "Give a preset id, or --list. Presets: "
                + ", ".join(presets.preset_ids())
            )
        try:
            schema = presets.preset_schema(preset_id)
        except KeyError:
            raise CommandError(
                "There is no preset with this id. Presets: "
                + ", ".join(presets.preset_ids())
            )
        if options["json"]:
            self.stdout.write(canonical_json(schema) + "\n", ending="")
        else:
            self.stdout.write(generate_label_config(schema), ending="")
