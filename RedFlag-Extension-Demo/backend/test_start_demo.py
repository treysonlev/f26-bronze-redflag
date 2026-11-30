"""Focused tests for the cross-platform demo launcher helpers."""

import ast
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import start_demo


class StartDemoTests(unittest.TestCase):
    """Verify path discovery and environment-file handling."""

    @staticmethod
    def current_schema():
        """Build synthetic metadata matching the current backend schema."""
        columns = {
            table: [
                [
                    column_name,
                    *definition,
                    (
                        "nextval('{}_id_seq'::regclass)".format(table)
                        if column_name == "id"
                        else None
                    ),
                    "NO",
                ]
                for column_name, definition in definitions.items()
            ]
            for table, definitions in start_demo._EXPECTED_COLUMNS.items()
        }
        indexes = {
            table: {
                index_name: "CREATE INDEX {} ON public.{} USING btree ({})".format(
                    index_name, table, column_name
                )
                for index_name, column_name in definitions.items()
            }
            for table, definitions in start_demo._EXPECTED_INDEXES.items()
        }
        constraint_definitions = {
            "claims": {
                "claims_pkey": "PRIMARY KEY (id)",
                "ck_claims_correctness": (
                    "CHECK (((correctness IS NULL) OR ((correctness >= "
                    "(0)::numeric) AND (correctness <= (1)::numeric))))"
                ),
            },
            "sources": {
                "sources_pkey": "PRIMARY KEY (id)",
                "sources_claim_id_fkey": (
                    "FOREIGN KEY (claim_id) REFERENCES claims(id) ON DELETE CASCADE"
                ),
                "uq_sources_claim_data": "UNIQUE (claim_id, source_data)",
            },
        }
        constraints = {
            table: {
                name: {
                    "type": start_demo._EXPECTED_CONSTRAINTS[table][name][0],
                    "definition": definition,
                }
                for name, definition in definitions.items()
            }
            for table, definitions in constraint_definitions.items()
        }
        return {
            "tables": ["claims", "sources"],
            "columns": columns,
            "constraints": constraints,
            "indexes": indexes,
        }

    def test_project_root_is_found_from_script_path(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            script = root / "RedFlag-Extension-Demo" / "backend" / "start_demo.py"
            (root / "docker").mkdir()
            script.parent.mkdir(parents=True)
            (root / "docker" / "docker-compose.yml").touch()
            (script.parent / "app.py").touch()

            other_working_directory = root / "somewhere-else"
            other_working_directory.mkdir()
            original_working_directory = Path.cwd()
            try:
                os.chdir(other_working_directory)
                with patch.object(start_demo, "__file__", str(script)):
                    self.assertEqual(
                        start_demo._find_project_root(), root.resolve()
                    )
            finally:
                os.chdir(original_working_directory)

    def test_env_value_update_preserves_other_settings_and_quotes_values(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            env_file = Path(temporary_directory) / ".env"
            env_file.write_text("# Keep this comment\nOTHER=value\n", encoding="utf-8")

            start_demo._write_env_value(env_file, "LLM_API_KEY", 'key with "# symbols')

            self.assertEqual(
                start_demo._read_env_value(env_file, "LLM_API_KEY"),
                'key with "# symbols',
            )
            contents = env_file.read_text(encoding="utf-8")
            self.assertIn("# Keep this comment", contents)
            self.assertIn("OTHER=value", contents)

    def test_database_url_escapes_credentials(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            env_file = Path(temporary_directory) / ".env"
            env_file.write_text(
                "POSTGRES_USER=red flag\n"
                "POSTGRES_PASSWORD=p@ss/word\n"
                "POSTGRES_DB=redflag\n",
                encoding="utf-8",
            )

            self.assertEqual(
                start_demo._database_url(env_file),
                "postgresql://red%20flag:p%40ss%2Fword@127.0.0.1:5432/redflag",
            )

    def test_example_empty_api_key_is_recognized_for_confirmation(self):
        self.assertTrue(start_demo._is_placeholder_api_key(None))
        self.assertFalse(start_demo._is_placeholder_api_key("EMPTY"))
        self.assertTrue(start_demo._is_placeholder_api_key("your_api_key"))

    def test_empty_database_is_not_treated_as_outdated(self):
        self.assertEqual(start_demo._database_schema_issues({"tables": []}), [])

    def test_database_probe_helpers_are_valid_python(self):
        ast.parse(start_demo._SCHEMA_INSPECTION_CODE)
        ast.parse(start_demo._DROP_TABLES_CODE)

    def test_current_schema_is_accepted(self):
        self.assertEqual(
            start_demo._database_schema_issues(self.current_schema()), []
        )

    def test_incomplete_schema_requires_confirmation_to_drop_cache_tables(self):
        schema = self.current_schema()
        del schema["indexes"]["claims"]["idx_claims_text_hash"]

        issues = start_demo._database_schema_issues(schema)

        self.assertTrue(any("idx_claims_text_hash" in issue for issue in issues))
        self.assertEqual(
            start_demo._outdated_tables_to_drop(schema, issues),
            ["claims", "sources"],
        )

    def test_declining_schema_reset_does_not_drop_tables(self):
        schema = self.current_schema()
        del schema["indexes"]["claims"]["idx_claims_text_hash"]
        stdin = Mock(isatty=Mock(return_value=True))

        with patch.object(
            start_demo,
            "_database_environment",
            return_value=("postgresql://user:secret@localhost/redflag", {}),
        ):
            with patch.object(
                start_demo, "_inspect_database_schema", return_value=schema
            ):
                with patch.object(
                    start_demo, "_drop_outdated_tables"
                ) as drop_tables:
                    with patch.object(start_demo.sys, "stdin", stdin):
                        with patch("builtins.input", return_value="n"):
                            with self.assertRaises(start_demo.SetupError):
                                start_demo._check_database_schema(
                                    Path("project"),
                                    Path("python"),
                                    Path("backend.env"),
                                    Path("docker.env"),
                                )

        drop_tables.assert_not_called()

    def test_legacy_tables_are_flagged_without_dropping_current_cache_tables(self):
        schema = self.current_schema()
        schema["tables"].append("claim")
        issues = start_demo._database_schema_issues(schema)

        self.assertTrue(any("obsolete demo tables" in issue for issue in issues))
        self.assertEqual(
            start_demo._outdated_tables_to_drop(schema, issues),
            ["claim"],
        )

    def test_database_target_display_does_not_expose_credentials(self):
        self.assertEqual(
            start_demo._describe_database(
                "postgresql://demo-user:secret@db.example:5433/redflag"
            ),
            "redflag on db.example:5433",
        )

    def test_virtual_environment_python_path_is_platform_specific(self):
        virtual_environment = Path("backend") / ".venv"
        with patch.object(start_demo.sys, "platform", "win32"):
            self.assertEqual(
                start_demo._venv_python(virtual_environment),
                virtual_environment / "Scripts" / "python.exe",
            )
        with patch.object(start_demo.sys, "platform", "linux"):
            self.assertEqual(
                start_demo._venv_python(virtual_environment),
                virtual_environment / "bin" / "python",
            )

    @patch.object(start_demo.time, "monotonic", return_value=0)
    @patch.object(start_demo.http.client, "HTTPConnection")
    def test_backend_readiness_uses_the_root_status_response(
        self, http_connection, _monotonic
    ):
        process = Mock()
        process.poll.return_value = None
        response = Mock(status=200)
        response.read.return_value = b"RedFlag backend is running!"
        connection = http_connection.return_value
        connection.getresponse.return_value = response

        start_demo._wait_for_backend(process)

        connection.request.assert_called_once_with("GET", "/")
        connection.close.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
