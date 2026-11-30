"""Set up and run the local RedFlag backend and PostgreSQL demo database."""

import getpass
import http.client
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote, urlparse


_DATABASE_STARTUP_TIMEOUT_SECONDS = 120
_DATABASE_POLL_INTERVAL_SECONDS = 2
_BACKEND_STARTUP_TIMEOUT_SECONDS = 30

_LEGACY_TABLES = ("claim", "keyword", "source", "verdict")
_CURRENT_TABLES = ("claims", "sources")
_EXPECTED_COLUMNS = {
    "claims": {
        "id": ("integer", None, 32, 0, "NO"),
        "claim": ("character varying", 1000, None, None, "NO"),
        "label": ("character varying", 120, None, None, "YES"),
        "correctness": ("numeric", None, 3, 2, "YES"),
        "reason": ("character varying", 600, None, None, "YES"),
        "text_hash": ("character", 64, None, None, "NO"),
        "flagtype": ("character varying", 20, None, None, "YES"),
    },
    "sources": {
        "id": ("integer", None, 32, 0, "NO"),
        "claim_id": ("integer", None, 32, 0, "NO"),
        "source_data": ("jsonb", None, None, None, "NO"),
    },
}
_EXPECTED_CONSTRAINTS = {
    "claims": {
        "claims_pkey": ("p", ("primarykeyid",)),
        "ck_claims_correctness": (
            "c",
            ("correctnessisnull", "correctness>=0", "correctness<=1"),
        ),
    },
    "sources": {
        "sources_pkey": ("p", ("primarykeyid",)),
        "sources_claim_id_fkey": (
            "f",
            ("foreignkeyclaim_idreferencesclaimsidondeletecascade",),
        ),
        "uq_sources_claim_data": ("u", ("uniqueclaim_idsource_data",)),
    },
}
_EXPECTED_INDEXES = {
    "claims": {"idx_claims_text_hash": "text_hash"},
    "sources": {"idx_sources_claim_id": "claim_id"},
}

_SCHEMA_INSPECTION_CODE = """
import json
import os
import psycopg2

connection = psycopg2.connect(os.environ["DATABASE_URL"], connect_timeout=10)
try:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'public' AND table_type = 'BASE TABLE'"
        )
        tables = [row[0] for row in cursor.fetchall()]

        cursor.execute(
            "SELECT table_name, column_name, data_type, "
            "character_maximum_length, numeric_precision, numeric_scale, is_nullable, "
            "column_default, is_identity "
            "FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name IN ('claims', 'sources')"
        )
        columns = {}
        for row in cursor.fetchall():
            columns.setdefault(row[0], []).append(row[1:])

        cursor.execute(
            "SELECT table_rel.relname, constraint_row.conname, "
            "constraint_row.contype, pg_get_constraintdef(constraint_row.oid) "
            "FROM pg_constraint AS constraint_row "
            "JOIN pg_class AS table_rel ON table_rel.oid = constraint_row.conrelid "
            "JOIN pg_namespace AS schema_row ON schema_row.oid = table_rel.relnamespace "
            "WHERE schema_row.nspname = 'public' "
            "AND table_rel.relname IN ('claims', 'sources')"
        )
        constraints = {}
        for table_name, constraint_name, constraint_type, definition in cursor.fetchall():
            constraints.setdefault(table_name, {})[constraint_name] = {
                "type": constraint_type,
                "definition": definition,
            }

        cursor.execute(
            "SELECT tablename, indexname, indexdef FROM pg_indexes "
            "WHERE schemaname = 'public' AND tablename IN ('claims', 'sources')"
        )
        indexes = {}
        for table_name, index_name, index_definition in cursor.fetchall():
            indexes.setdefault(table_name, {})[index_name] = index_definition

    print(json.dumps({
        "tables": tables,
        "columns": columns,
        "constraints": constraints,
        "indexes": indexes,
    }))
finally:
    connection.close()
"""

_DROP_TABLES_CODE = """
import json
import os
import psycopg2
from psycopg2 import sql

table_names = json.loads(os.environ["REDFLAG_OUTDATED_TABLES"])
connection = psycopg2.connect(os.environ["DATABASE_URL"], connect_timeout=10)
try:
    with connection:
        with connection.cursor() as cursor:
            identifiers = [sql.Identifier(name) for name in table_names]
            cursor.execute(
                sql.SQL("DROP TABLE IF EXISTS {}").format(
                    sql.SQL(", ").join(identifiers)
                )
            )
    print("Dropped outdated RedFlag tables: {}".format(", ".join(table_names)))
finally:
    connection.close()
"""


class SetupError(Exception):
    """Describe a setup problem with instructions the user can act on."""


def _find_project_root() -> Path:
    """Find the repository root using this script's location, not the cwd."""
    script_directory = Path(__file__).resolve().parent

    # Walk upward so invocation works regardless of the shell's working directory.
    for candidate in (script_directory, *script_directory.parents):
        if (
            (candidate / "docker" / "docker-compose.yml").is_file()
            and (candidate / "RedFlag-Extension-Demo" / "backend" / "app.py").is_file()
        ):
            return candidate

    raise SetupError(
        "Could not locate the project root. Run this script from a RedFlag "
        "checkout and keep it in RedFlag-Extension-Demo/backend."
    )


def _run_command(
    command: List[str],
    *,
    cwd: Optional[Path] = None,
    capture_output: bool = False,
    timeout: Optional[int] = None,
    check: bool = True,
    env: Optional[Dict[str, str]] = None,
) -> subprocess.CompletedProcess:
    """Run a command without a shell and turn OS or nonzero-exit errors into setup errors."""
    try:
        result = subprocess.run(
            command,
            cwd=str(cwd) if cwd is not None else None,
            capture_output=capture_output,
            text=True,
            timeout=timeout,
            check=False,
            env=env,
        )
    except FileNotFoundError as error:
        raise SetupError("Could not run command: {}".format(command[0])) from error
    except subprocess.TimeoutExpired as error:
        raise SetupError(
            "Command timed out: {}".format(" ".join(command))
        ) from error

    if check and result.returncode != 0:
        details = ""
        if capture_output:
            details = (result.stderr or result.stdout or "").strip()
        message = "Command failed with exit code {}: {}".format(
            result.returncode, " ".join(command)
        )
        if details:
            message = "{}\n{}".format(message, details)
        raise SetupError(message)

    return result


def _get_docker_compose_command() -> List[str]:
    """Return an installed Docker Compose command, preferring the v2 plugin."""
    docker_compose = _run_command(
        ["docker", "compose", "version"], capture_output=True, check=False
    )
    if docker_compose.returncode == 0:
        return ["docker", "compose"]

    legacy_compose = shutil.which("docker-compose")
    if legacy_compose:
        legacy_version = _run_command(
            [legacy_compose, "version"], capture_output=True, check=False
        )
        if legacy_version.returncode == 0:
            return [legacy_compose]

    raise SetupError(
        "Docker Compose is not available. Install Docker Desktop (which includes "
        "Compose) or install the Docker Compose plugin, then run this script again."
    )


def _check_prerequisites() -> List[str]:
    """Check Python, Docker, the Docker daemon, and Docker Compose."""
    if sys.version_info < (3, 9):
        raise SetupError(
            "Python 3.9 or newer is required. Install a supported Python version "
            "and run this script with it."
        )

    if not shutil.which("docker"):
        raise SetupError(
            "Docker was not found. Install Docker Desktop on Windows or macOS, "
            "or install Docker Engine on Linux, then rerun this script."
        )

    # Docker being installed is not enough; its engine must also be running.
    docker_status = _run_command(
        ["docker", "info"], capture_output=True, check=False, timeout=15
    )
    if docker_status.returncode != 0:
        if sys.platform == "win32" or sys.platform == "darwin":
            advice = "Start Docker Desktop and wait for it to finish starting."
        else:
            advice = (
                "Start the Docker service (for example, `sudo systemctl start "
                "docker`) and ensure your user can access it."
            )
        raise SetupError(
            "The Docker engine is not available. {}".format(advice)
        )

    return _get_docker_compose_command()


def _read_env_value(env_file: Path, key: str) -> Optional[str]:
    """Read one simple KEY=value entry without displaying its value."""
    if not env_file.is_file():
        return None

    for line in env_file.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("export "):
            stripped = stripped[len("export "):].lstrip()

        name, separator, value = stripped.partition("=")
        if not separator or name.strip() != key:
            continue

        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            if value[0] == '"':
                try:
                    return json.loads(value)
                except json.JSONDecodeError:
                    return value[1:-1]
            return value[1:-1]
        return value.split(" #", 1)[0].strip()

    return None


def _write_env_value(env_file: Path, key: str, value: str) -> None:
    """Set one environment entry while preserving other lines in the file."""
    lines = env_file.read_text(encoding="utf-8").splitlines()
    encoded_value = json.dumps(value)
    replacement = "{}={}".format(key, encoded_value)
    updated = []
    replaced = False

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("export "):
            stripped = stripped[len("export "):].lstrip()
        name, separator, _ = stripped.partition("=")
        if separator and name.strip() == key:
            if not replaced:
                updated.append(replacement)
                replaced = True
        else:
            updated.append(line)

    if not replaced:
        updated.append(replacement)

    env_file.write_text("\n".join(updated) + "\n", encoding="utf-8")


def _ensure_env_file(env_file: Path, example_file: Path) -> None:
    """Create a missing local environment file from its checked-in example."""
    if env_file.is_file():
        return
    if not example_file.is_file():
        raise SetupError("Required environment template is missing: {}".format(example_file))

    # The .env files are ignored by Git; copy the template without printing its contents.
    shutil.copyfile(str(example_file), str(env_file))
    print("Created configuration file: {}".format(env_file))


def _merge_missing_env_values(
    env_file: Path, example_file: Path, keys: List[str]
) -> None:
    """Fill absent or blank local configuration entries from the example file."""
    for key in keys:
        value = _read_env_value(env_file, key)
        if value:
            continue

        example_value = _read_env_value(example_file, key)
        if not example_value:
            raise SetupError(
                "The configuration key {} is missing from {} and {}."
                .format(key, env_file, example_file)
            )
        _write_env_value(env_file, key, example_value)
        print("Added missing local database setting: {}".format(key))


def _is_placeholder_api_key(value: Optional[str]) -> bool:
    """Identify missing or obvious sample API-key values."""
    if value is None or not value.strip():
        return True

    normalized = value.strip().lower()
    return normalized in {
        "your_api_key",
        "your-api-key",
        "replace_me",
        "changeme",
        "<your_api_key>",
    }


def _prompt_for_api_configuration(backend_env: Path, backend_example: Path) -> None:
    """Validate the LLM endpoint and prompt for an absent example API key."""
    api_url = _read_env_value(backend_env, "LLM_API_URL")
    if not api_url:
        api_url = _read_env_value(backend_example, "LLM_API_URL")
    if not api_url:
        raise SetupError(
            "LLM_API_URL is missing. Add your LLM endpoint to {}."
            .format(backend_env)
        )

    parsed_url = urlparse(api_url)
    if parsed_url.scheme not in ("http", "https") or not parsed_url.netloc:
        raise SetupError(
            "LLM_API_URL in {} must be a complete http:// or https:// URL."
            .format(backend_env)
        )

    configured_url = _read_env_value(backend_env, "LLM_API_URL")
    if not configured_url:
        _write_env_value(backend_env, "LLM_API_URL", api_url)

    api_key = _read_env_value(backend_env, "LLM_API_KEY")
    if not _is_placeholder_api_key(api_key) and api_key.strip().lower() != "empty":
        return

    if not sys.stdin.isatty():
        raise SetupError(
            "LLM_API_KEY is missing or still has the example value in {}. "
            "Set it there, then rerun this script."
            .format(backend_env)
        )

    print(
        "LLM_API_KEY is missing or set to the example value. "
        "The key will not be displayed."
    )
    if api_key and api_key.strip().lower() == "empty":
        prompt = (
            "Enter your API key (press Enter only if this endpoint accepts "
            "the example value EMPTY): "
        )
    else:
        prompt = "Enter your LLM API key: "

    entered_key = getpass.getpass(prompt).strip()
    if entered_key:
        _write_env_value(backend_env, "LLM_API_KEY", entered_key)
    elif not api_key or api_key.strip().lower() != "empty":
        raise SetupError(
            "An LLM API key is required. Add LLM_API_KEY to {} and rerun."
            .format(backend_env)
        )


def _prepare_environment(project_root: Path) -> Tuple[Path, Path]:
    """Create and validate Docker and backend configuration files."""
    docker_directory = project_root / "docker"
    backend_directory = project_root / "RedFlag-Extension-Demo" / "backend"
    docker_env = docker_directory / ".env"
    backend_env = backend_directory / ".env"

    _ensure_env_file(docker_env, docker_directory / ".env.example")
    _merge_missing_env_values(
        docker_env,
        docker_directory / ".env.example",
        ["POSTGRES_USER", "POSTGRES_PASSWORD", "POSTGRES_DB"],
    )

    _ensure_env_file(backend_env, backend_directory / ".env.example")
    _prompt_for_api_configuration(
        backend_env, backend_directory / ".env.example"
    )
    return backend_env, docker_env


def _venv_python(virtual_environment: Path) -> Path:
    """Return the platform-specific Python executable inside a virtual environment."""
    if sys.platform == "win32":
        return virtual_environment / "Scripts" / "python.exe"
    return virtual_environment / "bin" / "python"


def _install_backend_dependencies(project_root: Path) -> Path:
    """Create a private virtual environment and install backend requirements."""
    backend_directory = project_root / "RedFlag-Extension-Demo" / "backend"
    virtual_environment = backend_directory / ".venv"
    python_executable = _venv_python(virtual_environment)

    if not python_executable.is_file():
        print("Creating a project-local Python virtual environment...")
        try:
            _run_command(
                [sys.executable, "-m", "venv", str(virtual_environment)],
                cwd=backend_directory,
            )
        except SetupError as error:
            raise SetupError(
                "Could not create the virtual environment. Install Python with "
                "its venv component (and pip), then rerun. Details: {}"
                .format(error)
            ) from error

    # Some Python distributions create virtual environments without pip.
    pip_check = _run_command(
        [str(python_executable), "-m", "pip", "--version"],
        cwd=backend_directory,
        capture_output=True,
        check=False,
    )
    if pip_check.returncode != 0:
        print("pip is missing from the virtual environment; trying ensurepip...")
        ensure_pip = _run_command(
            [str(python_executable), "-m", "ensurepip", "--upgrade"],
            cwd=backend_directory,
            capture_output=True,
            check=False,
        )
        if ensure_pip.returncode != 0:
            raise SetupError(
                "pip could not be bootstrapped. Install Python with its pip and "
                "venv components, then remove {} and rerun this script."
                .format(virtual_environment)
            )

    print("Installing backend Python dependencies...")
    _run_command(
        [
            str(python_executable),
            "-m",
            "pip",
            "install",
            "-r",
            str(backend_directory / "requirements.txt"),
        ],
        cwd=backend_directory,
    )
    return python_executable


def _database_url(docker_env: Path) -> str:
    """Build the host-side PostgreSQL URL from the Compose environment settings."""
    user = _read_env_value(docker_env, "POSTGRES_USER")
    password = _read_env_value(docker_env, "POSTGRES_PASSWORD")
    database = _read_env_value(docker_env, "POSTGRES_DB")
    if not user or not password or not database:
        raise SetupError(
            "POSTGRES_USER, POSTGRES_PASSWORD, and POSTGRES_DB must be set in {}."
            .format(docker_env)
        )

    return "postgresql://{}:{}@127.0.0.1:5432/{}".format(
        quote(user, safe=""),
        quote(password, safe=""),
        quote(database, safe=""),
    )


def _resolve_database_url(backend_env: Path, docker_env: Path) -> str:
    """Resolve the same database URL that the backend process will use."""
    if "DATABASE_URL" in os.environ:
        database_url = os.environ["DATABASE_URL"]
        if not database_url:
            raise SetupError("DATABASE_URL is set but empty in the process environment.")
    else:
        database_url = _read_env_value(backend_env, "DATABASE_URL")
        if database_url is None:
            database_url = _database_url(docker_env)
        elif not database_url:
            raise SetupError("DATABASE_URL is set but empty in {}.".format(backend_env))

    try:
        parsed_url = urlparse(database_url)
    except ValueError as error:
        raise SetupError("DATABASE_URL is not a valid PostgreSQL URL.") from error

    if (
        parsed_url.scheme not in ("postgres", "postgresql")
        or not parsed_url.hostname
        or not parsed_url.path.strip("/")
    ):
        raise SetupError(
            "DATABASE_URL must be a PostgreSQL URL with a host and database name."
        )

    return database_url


def _database_environment(
    backend_env: Path, docker_env: Path
) -> Tuple[str, Dict[str, str]]:
    """Build child-process environment with the backend's effective database URL."""
    database_url = _resolve_database_url(backend_env, docker_env)
    process_environment = os.environ.copy()
    process_environment["DATABASE_URL"] = database_url
    return database_url, process_environment


def _describe_database(database_url: str) -> str:
    """Describe the configured database target without exposing its credentials."""
    parsed_url = urlparse(database_url)
    host = parsed_url.hostname or "unknown host"
    if parsed_url.port is not None:
        host = "{}:{}".format(host, parsed_url.port)
    database_name = parsed_url.path.strip("/") or "unknown database"
    return "{} on {}".format(database_name, host)


def _inspect_database_schema(
    project_root: Path,
    python_executable: Path,
    process_environment: Dict[str, str],
) -> Dict[str, Any]:
    """Read the current schema metadata without altering the database."""
    backend_directory = project_root / "RedFlag-Extension-Demo" / "backend"
    result = _run_command(
        [str(python_executable), "-c", _SCHEMA_INSPECTION_CODE],
        cwd=backend_directory,
        capture_output=True,
        timeout=20,
        env=process_environment,
    )
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise SetupError(
            "Could not read the database schema inspection result."
        ) from error


def _database_schema_issues(schema: Dict[str, Any]) -> List[str]:
    """List missing or incompatible RedFlag schema objects in the inspected database."""
    issues = []
    existing_tables = set(schema.get("tables", []))
    legacy_tables = sorted(existing_tables.intersection(_LEGACY_TABLES))
    current_tables = existing_tables.intersection(_CURRENT_TABLES)

    if legacy_tables:
        issues.append(
            "obsolete demo tables are present: {}".format(", ".join(legacy_tables))
        )

    # An empty database is a normal first-run state; init_db will create both tables.
    if not current_tables:
        return issues

    for table_name, expected_columns in _EXPECTED_COLUMNS.items():
        if table_name not in existing_tables:
            issues.append("required table '{}' is missing".format(table_name))
            continue

        actual_columns = {
            column[0]: tuple(column[1:])
            for column in schema.get("columns", {}).get(table_name, [])
        }
        for column_name, expected_definition in expected_columns.items():
            actual_definition = actual_columns.get(column_name)
            if actual_definition is None or actual_definition[:5] != expected_definition:
                issues.append(
                    "column '{}.{}' is missing or differs from the current schema"
                    .format(table_name, column_name)
                )
            elif column_name == "id":
                default_value, is_identity = actual_definition[5:7]
                if not (
                    is_identity == "YES"
                    or (default_value and default_value.startswith("nextval("))
                ):
                    issues.append(
                        "column '{}.id' is missing its generated ID sequence"
                        .format(table_name)
                    )

        actual_constraints = schema.get("constraints", {}).get(table_name, {})
        for constraint_name, expected in _EXPECTED_CONSTRAINTS[table_name].items():
            actual_constraint = actual_constraints.get(constraint_name, {})
            definition = actual_constraint.get("definition", "").lower()
            normalized_definition = "".join(
                character
                for character in definition
                if character.isalnum() or character in "<>=:_"
            ).replace("::numeric", "")
            if (
                actual_constraint.get("type") != expected[0]
                or not all(
                    term in normalized_definition for term in expected[1]
                )
            ):
                issues.append(
                    "required constraint '{}' is missing or incompatible"
                    .format(constraint_name)
                )

        actual_indexes = schema.get("indexes", {}).get(table_name, {})
        for index_name, indexed_column in _EXPECTED_INDEXES[table_name].items():
            index_definition = actual_indexes.get(index_name, "")
            normalized_definition = "".join(
                index_definition.lower().replace('"', "").split()
            )
            if "({})".format(indexed_column) not in normalized_definition:
                issues.append(
                    "required index '{}' is missing or incompatible".format(index_name)
                )

    return issues


def _outdated_tables_to_drop(schema: Dict[str, Any], issues: List[str]) -> List[str]:
    """Select only recognized RedFlag tables implicated by the schema problems."""
    existing_tables = set(schema.get("tables", []))
    tables_to_drop = set(existing_tables.intersection(_LEGACY_TABLES))

    if any(issue.startswith(("required table", "column", "required constraint", "required index"))
           for issue in issues):
        tables_to_drop.update(existing_tables.intersection(_CURRENT_TABLES))

    return sorted(tables_to_drop)


def _drop_outdated_tables(
    project_root: Path,
    python_executable: Path,
    process_environment: Dict[str, str],
    tables: List[str],
) -> None:
    """Drop the explicitly confirmed RedFlag tables without cascading to other objects."""
    backend_directory = project_root / "RedFlag-Extension-Demo" / "backend"
    drop_environment = process_environment.copy()
    drop_environment["REDFLAG_OUTDATED_TABLES"] = json.dumps(tables)
    _run_command(
        [str(python_executable), "-c", _DROP_TABLES_CODE],
        cwd=backend_directory,
        capture_output=True,
        timeout=20,
        env=drop_environment,
    )
    print("Removed the confirmed outdated tables: {}".format(", ".join(tables)))


def _check_database_schema(
    project_root: Path,
    python_executable: Path,
    backend_env: Path,
    docker_env: Path,
) -> None:
    """Detect incompatible RedFlag tables and ask before deleting their data."""
    database_url, process_environment = _database_environment(backend_env, docker_env)
    schema = _inspect_database_schema(
        project_root, python_executable, process_environment
    )
    issues = _database_schema_issues(schema)
    if not issues:
        print("The database schema is ready for this version.")
        return

    tables_to_drop = _outdated_tables_to_drop(schema, issues)
    print()
    print("The database at {} has an outdated RedFlag schema:".format(
        _describe_database(database_url)
    ))
    for issue in issues:
        print("  - {}".format(issue))

    if not tables_to_drop:
        raise SetupError(
            "No recognized RedFlag tables can be safely reset. The database was "
            "not changed."
        )

    print(
        "Resetting will permanently delete every row in: {}."
        .format(", ".join(tables_to_drop))
    )
    print(
        "Only these named tables will be targeted. The launcher will not use "
        "CASCADE to remove unrelated database objects."
    )
    if not sys.stdin.isatty():
        raise SetupError(
            "The database was not changed. Rerun interactively to confirm the "
            "schema reset, or migrate the tables manually."
        )

    try:
        answer = input("Drop these outdated tables and recreate the current schema? [y/N]: ")
    except EOFError as error:
        raise SetupError(
            "The database was not changed because confirmation could not be read."
        ) from error

    if answer.strip().lower() not in ("y", "yes"):
        raise SetupError(
            "No tables were dropped. Startup cancelled to avoid using an "
            "incompatible schema."
        )

    _drop_outdated_tables(
        project_root,
        python_executable,
        process_environment,
        tables_to_drop,
    )


def _start_database(project_root: Path, compose_command: List[str]) -> None:
    """Start PostgreSQL in the background using the repository Compose file."""
    docker_directory = project_root / "docker"
    print("Starting the PostgreSQL Docker container...")
    _run_command(
        compose_command + ["up", "-d"],
        cwd=docker_directory,
    )


def _wait_for_database(project_root: Path, compose_command: List[str]) -> None:
    """Wait for PostgreSQL readiness and explain how to inspect a startup failure."""
    docker_directory = project_root / "docker"
    readiness_command = compose_command + [
        "exec",
        "-T",
        "db",
        "pg_isready",
        "-q",
    ]
    deadline = time.monotonic() + _DATABASE_STARTUP_TIMEOUT_SECONDS

    print("Waiting for PostgreSQL to accept connections...")
    while time.monotonic() < deadline:
        result = _run_command(
            readiness_command,
            cwd=docker_directory,
            capture_output=True,
            timeout=10,
            check=False,
        )
        if result.returncode == 0:
            print("PostgreSQL is ready.")
            return
        time.sleep(_DATABASE_POLL_INTERVAL_SECONDS)

    raise SetupError(
        "PostgreSQL did not become ready in {} seconds. Inspect it with "
        "`docker compose logs db` from {}."
        .format(_DATABASE_STARTUP_TIMEOUT_SECONDS, docker_directory)
    )


def _print_extension_instructions(project_root: Path) -> None:
    """Print the manual browser-extension setup steps without opening Chrome."""
    extension_directory = project_root / "RedFlag-Extension-Demo"
    print()
    print("The demo services are ready at http://127.0.0.1:5000.")
    print("To use the browser extension, load it manually in Chrome:")
    print("  1. Open chrome://extensions and enable Developer mode.")
    print("  2. Choose Load unpacked and select this folder:")
    print("     {}".format(extension_directory))
    print("Keep this terminal open while using the demo. Press Ctrl+C to stop the backend.")
    print("The PostgreSQL container will remain running; stop it with `docker compose down`.")
    print()


def _wait_for_backend(process: subprocess.Popen) -> None:
    """Confirm the backend root endpoint responds before calling the demo ready."""
    deadline = time.monotonic() + _BACKEND_STARTUP_TIMEOUT_SECONDS
    last_error = "no successful response received"
    print("Waiting for the backend health endpoint...")

    while time.monotonic() < deadline:
        return_code = process.poll()
        if return_code is not None:
            raise SetupError(
                "The Flask backend exited during startup with status {}."
                .format(return_code)
            )

        connection = http.client.HTTPConnection("127.0.0.1", 5000, timeout=2)
        try:
            connection.request("GET", "/")
            response = connection.getresponse()
            body = response.read()
            if response.status == 200 and body == b"RedFlag backend is running!":
                print("The Flask backend is ready.")
                return
            last_error = "HTTP status {}".format(response.status)
        except (OSError, http.client.HTTPException) as error:
            last_error = str(error)
        finally:
            connection.close()

        time.sleep(1)

    raise SetupError(
        "The backend did not respond at http://127.0.0.1:5000 within {} seconds "
        "({})."
        .format(_BACKEND_STARTUP_TIMEOUT_SECONDS, last_error)
    )


def _stop_backend_process(process: subprocess.Popen) -> None:
    """Stop the backend process, escalating to a kill if graceful termination hangs."""
    if process.poll() is None:
        try:
            process.terminate()
        except ProcessLookupError:
            pass
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        if process.poll() is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        process.wait()


def _start_backend(
    project_root: Path, python_executable: Path, backend_env: Path, docker_env: Path
) -> None:
    """Run Flask in the foreground and stop it cleanly when interrupted."""
    backend_directory = project_root / "RedFlag-Extension-Demo" / "backend"
    process_environment = os.environ.copy()

    # Let an explicit backend or shell DATABASE_URL take precedence. Otherwise
    # connect to the database settings used by the local Compose service.
    if (
        "DATABASE_URL" not in process_environment
        and not _read_env_value(backend_env, "DATABASE_URL")
    ):
        process_environment["DATABASE_URL"] = _database_url(docker_env)

    print("Starting the Flask backend...")
    try:
        # Run without Flask's debug reloader so the launcher can stop one process cleanly.
        process = subprocess.Popen(
            [
                str(python_executable),
                "-c",
                "import app\napp.init_db()\napp.app.run(debug=False, use_reloader=False)\n",
            ],
            cwd=str(backend_directory),
            env=process_environment,
        )
    except OSError as error:
        raise SetupError("Could not start the Flask backend: {}".format(error)) from error

    try:
        # Check the documented root response instead of assuming the server started.
        _wait_for_backend(process)
        _print_extension_instructions(project_root)
        return_code = process.wait()
    except KeyboardInterrupt:
        print("\nStopping the Flask backend...")
        _stop_backend_process(process)
        return
    except SetupError:
        _stop_backend_process(process)
        raise

    if return_code != 0:
        raise SetupError(
            "The Flask backend exited with status {}.".format(return_code)
        )


def main() -> None:
    """Check prerequisites, prepare the project, and run the local demo."""
    try:
        # Step 1: Resolve paths relative to this script and check Python and Docker.
        project_root = _find_project_root()
        compose_command = _check_prerequisites()

        # Step 2: Create missing .env files and validate the LLM endpoint and key.
        backend_env, docker_env = _prepare_environment(project_root)

        # Step 3: Keep installed Python packages isolated in backend/.venv.
        python_executable = _install_backend_dependencies(project_root)

        # Step 4: Start PostgreSQL and wait until it is ready for backend requests.
        _start_database(project_root, compose_command)
        _wait_for_database(project_root, compose_command)

        # Step 5: Inspect the schema and ask before removing any outdated project tables.
        _check_database_schema(
            project_root, python_executable, backend_env, docker_env
        )

        # Step 6: Run Flask, confirm it is healthy, and leave the extension to the user.
        _start_backend(project_root, python_executable, backend_env, docker_env)
    except SetupError as error:
        print("Setup failed: {}".format(error), file=sys.stderr)
        raise SystemExit(1) from error
    except KeyboardInterrupt:
        print("\nSetup cancelled.", file=sys.stderr)
        raise SystemExit(130)


if __name__ == "__main__":
    main()
