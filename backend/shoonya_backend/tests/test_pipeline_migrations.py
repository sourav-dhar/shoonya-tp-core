"""The two new migrations are additive and safe for a live database that already holds rows (design spec B.15).

* ``sqlmigrate`` shows only statements on the new tables (CREATE TABLE, CREATE INDEX, ADD CONSTRAINT), and the reverse
  only drops them;
* ``makemigrations --check`` is clean;
* a database that already has organisations, datasets, items and projects is migrated forward and back, twice:
  every existing row survives, no existing table is rewritten (its file node in ``pg_class`` is unchanged), and the
  new tables appear and disappear.
"""

import io
import re

from django.core.management import call_command
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase

DATASET_BEFORE = ("dataset", "0055_dataset_upload_log")
DATASET_NEW = ("dataset", "0056_documentrecord")
PROJECTS_BEFORE = ("projects", "0061_add_bengali_dialects")
PROJECTS_NEW = ("projects", "0062_projectschemaversion")

NEW_TABLES = {"dataset_documentrecord", "projects_projectschemaversion"}
#: tables that hold the live data and must never be touched by these migrations
EXISTING_TABLES = [
    "dataset_datasetbase",
    "dataset_instance",
    "dataset_sentencetext",
    "dataset_translationpair",
    "projects_project",
    "tasks_task",
    "tasks_annotation",
    "organizations_organization",
]


def sql_of(app, name, backwards=False):
    out = io.StringIO()
    call_command("sqlmigrate", app, name.split("_")[0], backwards=backwards, stdout=out)
    return out.getvalue()


def statements(sql):
    """The SQL statements of a ``sqlmigrate`` listing, without comments, BEGIN and COMMIT."""
    lines = [line for line in sql.splitlines() if not line.strip().startswith("--")]
    text = "\n".join(lines)
    found = [s.strip() for s in text.split(";") if s.strip()]
    return [s for s in found if s.upper() not in ("BEGIN", "COMMIT")]


def target_table(statement):
    """The table a statement changes (not the ones it only points to with REFERENCES)."""
    match = re.match(
        r'^(?:CREATE TABLE|ALTER TABLE|DROP TABLE|CREATE (?:UNIQUE )?INDEX "[^"]+" ON|DROP INDEX)\s+(?:IF EXISTS\s+)?"([^"]+)"',
        statement,
    )
    return match.group(1) if match else None


class SqlTests(TestCase):
    def check_forward(self, app, name):
        listing = statements(sql_of(app, name))
        self.assertTrue(listing, "the migration has no SQL")
        for statement in listing:
            table = target_table(statement)
            with self.subTest(statement=statement[:90]):
                self.assertIn(table, NEW_TABLES, statement[:200])
                self.assertRegex(
                    statement,
                    r"^(CREATE TABLE|CREATE (UNIQUE )?INDEX|ALTER TABLE \"%s\" ADD CONSTRAINT)"
                    % table,
                )
                for word in (
                    "DROP",
                    "TRUNCATE",
                    "UPDATE ",
                    "DELETE",
                    "INSERT",
                    "ADD COLUMN",
                    "ALTER COLUMN",
                    "SET DEFAULT",
                    "CONCURRENTLY",
                ):
                    self.assertNotIn(
                        word,
                        statement.upper()
                        .replace("ON DELETE", "")
                        .replace("DEFERRABLE", ""),
                    )
        return listing

    def test_migrations_are_additive(self):
        dataset_sql = self.check_forward(*DATASET_NEW)
        projects_sql = self.check_forward(*PROJECTS_NEW)
        self.assertTrue(
            any(
                s.startswith('CREATE TABLE "dataset_documentrecord"')
                for s in dataset_sql
            )
        )
        self.assertTrue(
            any(
                s.startswith('CREATE TABLE "projects_projectschemaversion"')
                for s in projects_sql
            )
        )
        # the choices change of DatasetInstance.dataset_type produces no SQL at all
        for statement in dataset_sql + projects_sql:
            for table in EXISTING_TABLES:
                self.assertIsNone(
                    re.match(
                        r'^(ALTER|CREATE|DROP)\b.*?"%s"' % table,
                        statement.split("REFERENCES")[0],
                    ),
                    statement[:200],
                )

    def test_the_new_tables_have_the_indexes_the_design_asks_for(self):
        sql = "\n".join(statements(sql_of(*DATASET_NEW)))
        self.assertRegex(
            sql, r'CREATE INDEX "[^"]*" ON "dataset_documentrecord" \("content_hash"\)'
        )
        self.assertRegex(
            sql, r'CREATE INDEX "[^"]*" ON "dataset_documentrecord" \("external_id"\)'
        )
        self.assertRegex(sql, r'"source_key" varchar\(64\) NULL UNIQUE')

    def test_the_reverse_only_drops_the_new_tables(self):
        for app, name in (DATASET_NEW, PROJECTS_NEW):
            listing = statements(sql_of(app, name, backwards=True))
            self.assertTrue(listing)
            for statement in listing:
                with self.subTest(statement=statement[:90]):
                    if statement.startswith("DROP INDEX"):
                        self.assertRegex(
                            statement, r'^DROP INDEX IF EXISTS "dataset_doc_'
                        )
                    elif statement.startswith("DROP TABLE"):
                        self.assertIn(target_table(statement), NEW_TABLES)
                    else:
                        self.assertRegex(
                            statement,
                            r'^ALTER TABLE "(%s)" DROP CONSTRAINT'
                            % "|".join(NEW_TABLES),
                        )

    def test_no_model_change_is_missing_a_migration(self):
        out = io.StringIO()
        call_command("makemigrations", check=True, dry_run=True, stdout=out, stderr=out)

    def test_the_new_migrations_come_straight_after_the_dialect_ones(self):
        loader = MigrationExecutor(connection).loader
        self.assertEqual(
            [
                key
                for key in loader.graph.node_map[DATASET_NEW].parents
                if key[0] == "dataset"
            ],
            [DATASET_BEFORE],
        )
        self.assertEqual(
            [
                key
                for key in loader.graph.node_map[PROJECTS_NEW].parents
                if key[0] == "projects"
            ],
            [PROJECTS_BEFORE],
        )

    def test_the_migrations_do_not_touch_data_or_other_apps(self):
        """Schema only: the one RunPython does nothing going forward and only refuses going back."""
        from django.db.migrations import RunPython

        loader = MigrationExecutor(connection).loader
        for key in (DATASET_NEW, PROJECTS_NEW):
            migration = loader.get_migration(*key)
            kinds = {type(op).__name__ for op in migration.operations}
            self.assertLessEqual(
                kinds,
                {
                    "CreateModel",
                    "AlterField",
                    "AddIndex",
                    "AddConstraint",
                    "AlterUniqueTogether",
                    "RunPython",
                },
                (key, kinds),
            )
            for op in migration.operations:
                if type(op).__name__ == "AlterField":
                    # the only change to an existing table is the choices of DatasetInstance.dataset_type (no SQL)
                    self.assertEqual(
                        (op.model_name, op.name), ("datasetinstance", "dataset_type")
                    )
                if type(op).__name__ == "RunPython":
                    self.assertIs(op.code, RunPython.noop)
                    self.assertIsNot(op.reverse_code, RunPython.noop)


class ForwardAndBackTests(TransactionTestCase):
    """A database that is already in use: old rows first, then forward, back, forward."""

    TARGET_OLD = [DATASET_BEFORE, PROJECTS_BEFORE]
    TARGET_NEW = [DATASET_NEW, PROJECTS_NEW]

    def migrate(self, targets):
        executor = MigrationExecutor(connection)
        executor.migrate(targets)
        return MigrationExecutor(connection).loader.project_state(targets).apps

    def tearDown(self):
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(executor.loader.graph.leaf_nodes())
        super().tearDown()

    def table_names(self):
        with connection.cursor() as cursor:
            return set(connection.introspection.table_names(cursor))

    def file_nodes(self):
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT relname, relfilenode FROM pg_class WHERE relname = ANY(%s)",
                [EXISTING_TABLES],
            )
            return dict(cursor.fetchall())

    def seed(self, apps):
        Organization = apps.get_model("organizations", "Organization")
        Instance = apps.get_model("dataset", "DatasetInstance")
        Sentence = apps.get_model("dataset", "SentenceText")
        Project = apps.get_model("projects", "Project")
        org = Organization.objects.create(title="Old org")
        instance = Instance.objects.create(
            instance_name="old data", organisation_id=org, dataset_type="SentenceText"
        )
        for number in range(250):
            Sentence.objects.create(
                instance_id=instance,
                language="Bengali",
                text="old sentence %d" % number,
            )
        for number in range(3):
            Project.objects.create(
                title="Old project %d" % number,
                organization_id=org,
                project_type="MonolingualTranslation",
                label_config="<View><Text name='t' value='$text'/></View>",
            )
        return {"org": org.pk, "instance": instance.pk}

    def snapshot(self):
        with connection.cursor() as cursor:
            counts = {}
            for table in (
                "organizations_organization",
                "dataset_instance",
                "dataset_datasetbase",
                "dataset_sentencetext",
                "projects_project",
            ):
                cursor.execute('SELECT count(*) FROM "%s"' % table)
                counts[table] = cursor.fetchone()[0]
            cursor.execute("SELECT text FROM dataset_sentencetext ORDER BY text")
            texts = [row[0] for row in cursor.fetchall()]
            cursor.execute(
                "SELECT title, label_config FROM projects_project ORDER BY title"
            )
            projects = cursor.fetchall()
        return counts, texts, projects

    def test_forward_and_back_on_a_database_with_existing_projects(self):
        old_apps = self.migrate(self.TARGET_OLD)
        self.assertFalse(NEW_TABLES & self.table_names())
        self.seed(old_apps)
        before = self.snapshot()
        self.assertEqual(before[0]["projects_project"], 3)
        self.assertEqual(before[0]["dataset_sentencetext"], 250)
        nodes_before = self.file_nodes()
        self.assertEqual(set(nodes_before), set(EXISTING_TABLES))

        for round_number in (1, 2):
            with self.subTest(round=round_number, direction="forward"):
                self.migrate(self.TARGET_NEW)
                self.assertTrue(NEW_TABLES <= self.table_names())
                self.assertEqual(self.snapshot(), before)
                self.assertEqual(
                    self.file_nodes(), nodes_before, "an existing table was rewritten"
                )
                self.use_the_new_tables()
                self.going_back_is_refused_while_the_tables_hold_rows()
                self.empty_the_new_tables()
            with self.subTest(round=round_number, direction="back"):
                self.migrate(self.TARGET_OLD)
                self.assertFalse(NEW_TABLES & self.table_names())
                self.assertEqual(self.snapshot(), before)
                self.assertEqual(
                    self.file_nodes(), nodes_before, "an existing table was rewritten"
                )

    def going_back_is_refused_while_the_tables_hold_rows(self):
        """Rows in the new tables are never dropped or orphaned: the reverse says no and changes nothing."""
        from dataset.models import DocumentRecord
        from projects.models import ProjectSchemaVersion

        for targets, expected in (
            ([DATASET_BEFORE], "document records exist"),
            ([PROJECTS_BEFORE], "schema versions exist"),
        ):
            with self.assertRaises(RuntimeError) as caught:
                MigrationExecutor(connection).migrate(targets)
            self.assertIn(expected, str(caught.exception))
            self.assertTrue(NEW_TABLES <= self.table_names())
        self.assertEqual(DocumentRecord.objects.count(), 1)
        self.assertEqual(ProjectSchemaVersion.objects.count(), 1)

    def empty_the_new_tables(self):
        from dataset.models import DocumentRecord
        from projects.models import Project

        DocumentRecord.objects.all().delete()  # also removes the parent rows in dataset_datasetbase
        Project.objects.get(title="Old project 0").schema_versions.all()._raw_delete(
            using="default"
        )

    def use_the_new_tables(self):
        """After going forward, the real models work and old rows are usable with the new ones."""
        from dataset.models import DatasetInstance, DocumentRecord
        from projects.annotation_schema.spec import (
            canonical_dict,
            parse_schema,
            schema_sha256,
        )
        from projects.models import Project, ProjectSchemaVersion

        from .pipeline_payloads import SPEC_EXAMPLE

        instance = DatasetInstance.objects.get(instance_name="old data")
        DocumentRecord.objects.create(
            instance_id=instance,
            language="English",
            fields_json={"text": "a new record in an old dataset"},
        )
        self.assertEqual(DocumentRecord.objects.count(), 1)
        project = Project.objects.order_by("title").first()
        schema = parse_schema(SPEC_EXAMPLE)
        ProjectSchemaVersion.objects.create(
            project=project,
            version=1,
            schema_json=canonical_dict(schema),
            schema_sha256=schema_sha256(schema),
            label_config="<View></View>",
        )
        self.assertEqual(project.schema_versions.count(), 1)

    def test_going_back_is_refused_while_an_empty_document_record_dataset_exists(self):
        """No records, but a dataset of the type: old code cannot load its model and answers 500 for it."""
        from dataset.models import DatasetInstance
        from organizations.models import Organization

        self.migrate(self.TARGET_OLD)
        self.migrate(self.TARGET_NEW)
        org = Organization.objects.create(title="Back test")
        instance = DatasetInstance.objects.create(
            instance_name="empty record dataset",
            organisation_id=org,
            dataset_type="DocumentRecord",
        )
        with self.assertRaises(RuntimeError) as caught:
            MigrationExecutor(connection).migrate([DATASET_BEFORE])
        self.assertIn("datasets", str(caught.exception))
        self.assertTrue(NEW_TABLES <= self.table_names())
        self.assertTrue(DatasetInstance.objects.filter(pk=instance.pk).exists())
        instance.delete()
        self.migrate(self.TARGET_OLD)
        self.assertFalse(NEW_TABLES & self.table_names())

    def test_going_forward_from_a_database_with_no_rows(self):
        self.migrate(self.TARGET_OLD)
        self.migrate(self.TARGET_NEW)
        self.assertTrue(NEW_TABLES <= self.table_names())
