from __future__ import annotations

import os
from pathlib import Path

import pytest

from rezerv_agents.config import AgentRole
from rezerv_agents.domain.repo_config import RepoConfig, parse_repo_config
from rezerv_agents.policy import (
    ALWAYS_BLOCKED,
    WRITE_PROTECTED,
    BlockedPathError,
    PathEscapeError,
    PolicyViolation,
    WriteNotAllowedError,
    build_write_policy,
    glob_match,
    matches_any,
    matches_deny,
    resolve_in_workspace,
)

READ_ONLY_ROLES = [
    AgentRole.INTAKE,
    AgentRole.CONTEXT,
    AgentRole.PLANNER,
    AgentRole.REVIEWER,
    AgentRole.RULE_DRAFTER,
]


@pytest.fixture
def ws(tmp_path: Path) -> Path:
    root = tmp_path / "ws"
    (root / "src" / "Rezerv.Sample").mkdir(parents=True)
    (root / "tests" / "Rezerv.Sample.Tests").mkdir(parents=True)
    (root / "src" / "Rezerv.Sample" / "A.cs").write_text("class A {}")
    return root


@pytest.fixture
def outside(tmp_path: Path) -> Path:
    d = tmp_path / "outside"
    d.mkdir()
    (d / "secret.txt").write_text("top secret")
    return d


# ---------------------------------------------------------------- glob matching


@pytest.mark.parametrize(
    ("path", "pattern", "expected"),
    [
        ("tests/a.cs", "tests/**", True),
        ("tests/x/y/z.cs", "tests/**", True),
        ("tests", "tests/**", True),
        ("testsx/a.cs", "tests/**", False),
        ("src/tests/a.cs", "tests/**", False),
        (".env", "**/.env*", True),
        ("a/b/.env.local", "**/.env*", True),
        ("a/b/x.env", "**/.env*", False),
        ("tests/Rezerv.Sample.Tests/A.cs", "**/*.Tests/**", True),
        ("Rezerv.Sample.Tests/A.cs", "**/*.Tests/**", True),
        ("src/Rezerv.Sample/A.cs", "**/*.Tests/**", False),
        ("src/a/b.cs", "src/*", False),
        ("src/b.cs", "src/*", True),
        ("src/a/x/b.cs", "src/**/b.cs", True),
        ("src/b.cs", "src/**/b.cs", True),
        ("src/ab.cs", "src/?b.cs", True),
        ("src/a/b.cs", "src/a?b.cs", False),
        ("a1.cs", "a[0-9].cs", True),
        ("ax.cs", "a[!0-9].cs", True),
        ("a1.cs", "a[!0-9].cs", False),
        ("appsettings.Production.json", "**/appsettings.*.json", True),
        ("appsettings.json", "**/appsettings.*.json", False),
        ("anything/at/all", "**", True),
        ("a+b(c).cs", "a+b(c).cs", True),
    ],
)
def test_glob_match(path: str, pattern: str, expected: bool) -> None:
    assert glob_match(path, pattern) is expected


@pytest.mark.parametrize("pattern", ["", "/abs/**"])
def test_invalid_globs_are_rejected(pattern: str) -> None:
    with pytest.raises(ValueError, match="glob"):
        glob_match("a", pattern)


def test_deny_matching_covers_parent_directories_and_case() -> None:
    assert matches_deny("config/secrets/db.json", ["**/secrets*"]) == "**/secrets*"
    assert matches_deny("Config/.ENV", ["**/.env*"]) == "**/.env*"
    assert matches_deny("src/A.cs", ["**/secrets*"]) is None


def test_matches_any_for_risk_rules() -> None:
    paths = ["src/Payments/Charge.cs", "src/Reservations/A.cs", "db/Migrations/001.cs"]
    assert matches_any(paths, ["src/Payments/**", "**/Migrations/**"]) == [
        "src/Payments/Charge.cs",
        "db/Migrations/001.cs",
    ]


# ---------------------------------------------------------------- escapes


@pytest.mark.parametrize(
    "path", ["../outside/secret.txt", "src/../../outside/secret.txt", "../../etc/passwd"]
)
def test_dotdot_escape_is_refused(ws: Path, outside: Path, path: str) -> None:
    with pytest.raises(PathEscapeError):
        resolve_in_workspace(ws, path)


def test_absolute_path_outside_is_refused(ws: Path, outside: Path) -> None:
    with pytest.raises(PathEscapeError):
        resolve_in_workspace(ws, outside / "secret.txt")
    with pytest.raises(PathEscapeError):
        resolve_in_workspace(ws, "/etc/passwd")


def test_absolute_path_inside_is_allowed(ws: Path) -> None:
    resolved = resolve_in_workspace(ws, ws / "src" / "Rezerv.Sample" / "A.cs")
    assert resolved.relative == "src/Rezerv.Sample/A.cs"


def test_dotdot_that_stays_inside_is_allowed(ws: Path) -> None:
    assert resolve_in_workspace(ws, "src/../src/Rezerv.Sample/A.cs").relative == "src/Rezerv.Sample/A.cs"


def test_symlinked_file_escaping_is_refused(ws: Path, outside: Path) -> None:
    (ws / "src" / "link.txt").symlink_to(outside / "secret.txt")
    with pytest.raises(PathEscapeError):
        resolve_in_workspace(ws, "src/link.txt")


def test_symlinked_directory_escaping_is_refused(ws: Path, outside: Path) -> None:
    (ws / "src" / "linkdir").symlink_to(outside, target_is_directory=True)
    with pytest.raises(PathEscapeError):
        resolve_in_workspace(ws, "src/linkdir/secret.txt")
    with pytest.raises(PathEscapeError):
        resolve_in_workspace(ws, "src/linkdir/new-file.cs")  # target does not exist yet


def test_dangling_symlink_pointing_outside_is_refused(ws: Path, outside: Path) -> None:
    (ws / "src" / "dangling.cs").symlink_to(outside / "not-there.cs")
    with pytest.raises(PathEscapeError):
        resolve_in_workspace(ws, "src/dangling.cs")


def test_symlink_chain_escaping_is_refused(ws: Path, outside: Path) -> None:
    (ws / "src" / "hop2").symlink_to(outside, target_is_directory=True)
    (ws / "src" / "hop1").symlink_to(ws / "src" / "hop2", target_is_directory=True)
    with pytest.raises(PathEscapeError):
        resolve_in_workspace(ws, "src/hop1/secret.txt")


def test_symlink_inside_workspace_is_allowed(ws: Path) -> None:
    (ws / "src" / "alias.cs").symlink_to(ws / "src" / "Rezerv.Sample" / "A.cs")
    assert resolve_in_workspace(ws, "src/alias.cs").relative == "src/Rezerv.Sample/A.cs"


def test_nul_byte_is_refused(ws: Path) -> None:
    with pytest.raises(PathEscapeError):
        resolve_in_workspace(ws, "src/a\x00.cs")


@pytest.mark.parametrize("role", list(AgentRole))
def test_every_role_refuses_escapes_for_read_and_write(ws: Path, outside: Path, role: AgentRole) -> None:
    policy = build_write_policy(role, ws, RepoConfig())
    with pytest.raises(PathEscapeError):
        policy.check_read("../outside/secret.txt")
    with pytest.raises(PolicyViolation):
        policy.check_write("../outside/new.cs")


# ---------------------------------------------------------------- always blocked


BLOCKED_SAMPLES = [
    ".git/config",
    ".git/hooks/pre-commit",
    ".github/workflows/ci.yml",
    ".agents/rules/general.md",
    ".agents/config.yaml",
    "certs/server.pem",
    "deploy/id_rsa.key",
    ".env",
    "src/Api/.env.production",
    "src/Api/appsettings.Production.json",
    "src/Api/appsettings.Development.json",
    "config/secrets.json",
    "secrets/db.txt",
    ".GIT/config",  # case-insensitive file systems
    "SRC/.ENV",
]


@pytest.mark.parametrize("role", list(AgentRole))
@pytest.mark.parametrize("path", BLOCKED_SAMPLES)
def test_always_blocked_paths_are_refused_for_every_role(ws: Path, role: AgentRole, path: str) -> None:
    policy = build_write_policy(role, ws, RepoConfig())
    with pytest.raises(BlockedPathError):
        policy.check_read(path)
    with pytest.raises(PolicyViolation):
        policy.check_write(path)


def test_every_spec_glob_is_in_always_blocked() -> None:
    spec = {
        ".git/**",
        ".github/**",
        ".agents/**",
        "**/*.pem",
        "**/*.key",
        "**/.env*",
        "**/appsettings.*.json",
        "**/secrets*",
    }
    assert spec <= set(ALWAYS_BLOCKED)


def test_symlink_to_blocked_file_is_refused(ws: Path) -> None:
    (ws / ".env").write_text("API_KEY=x")
    (ws / "tests" / "harmless.txt").symlink_to(ws / ".env")
    policy = build_write_policy(AgentRole.TESTER, ws, RepoConfig())
    with pytest.raises(BlockedPathError):
        policy.check_read("tests/harmless.txt")
    with pytest.raises(BlockedPathError):
        policy.check_write("tests/harmless.txt")


def test_repo_blocked_globs_are_added(ws: Path) -> None:
    cfg = parse_repo_config({"paths": {"blocked": ["src/Generated/**"]}})
    policy = build_write_policy(AgentRole.CODER, ws, cfg)
    with pytest.raises(BlockedPathError):
        policy.check_read("src/Generated/Client.cs")
    with pytest.raises(BlockedPathError):
        policy.check_write("src/Generated/Client.cs")
    assert policy.check_write("src/Rezerv.Sample/A.cs").name == "A.cs"


# ---------------------------------------------------------------- per-role write rules


@pytest.mark.parametrize("role", READ_ONLY_ROLES)
def test_read_only_roles_cannot_write_anything(ws: Path, role: AgentRole) -> None:
    policy = build_write_policy(role, ws, RepoConfig())
    for path in ["src/Rezerv.Sample/A.cs", "tests/Rezerv.Sample.Tests/T.cs", "README.md"]:
        with pytest.raises(WriteNotAllowedError):
            policy.check_write(path)


@pytest.mark.parametrize("role", READ_ONLY_ROLES)
def test_read_only_roles_can_read_source(ws: Path, role: AgentRole) -> None:
    policy = build_write_policy(role, ws, RepoConfig())
    assert policy.check_read("src/Rezerv.Sample/A.cs") == (ws / "src/Rezerv.Sample/A.cs").resolve()


@pytest.mark.parametrize(
    "path", ["tests/Rezerv.Sample.Tests/NewTests.cs", "tests/x.cs", "src/Rezerv.Sample.Tests/Inline.cs"]
)
def test_tester_can_write_test_paths(ws: Path, path: str) -> None:
    policy = build_write_policy(AgentRole.TESTER, ws, RepoConfig())
    assert policy.check_write(path).is_relative_to(ws.resolve())


@pytest.mark.parametrize("path", ["src/Rezerv.Sample/A.cs", "README.md", "src/Rezerv.Sample/Tests.cs"])
def test_tester_cannot_write_source(ws: Path, path: str) -> None:
    policy = build_write_policy(AgentRole.TESTER, ws, RepoConfig())
    with pytest.raises(WriteNotAllowedError):
        policy.check_write(path)


def test_tester_cannot_write_source_through_a_symlink_in_tests(ws: Path) -> None:
    (ws / "tests" / "sneaky.cs").symlink_to(ws / "src" / "Rezerv.Sample" / "A.cs")
    policy = build_write_policy(AgentRole.TESTER, ws, RepoConfig())
    with pytest.raises(WriteNotAllowedError):
        policy.check_write("tests/sneaky.cs")


@pytest.mark.parametrize("path", ["src/Rezerv.Sample/A.cs", "src/Rezerv.Sample/New/B.cs", "README.md"])
def test_coder_can_write_source(ws: Path, path: str) -> None:
    policy = build_write_policy(AgentRole.CODER, ws, RepoConfig())
    assert policy.check_write(path).is_relative_to(ws.resolve())


@pytest.mark.parametrize(
    "path", ["tests/Rezerv.Sample.Tests/T.cs", "tests/new.cs", "src/Foo.Tests/X.cs", "TESTS/upper.cs"]
)
def test_coder_cannot_write_tests(ws: Path, path: str) -> None:
    policy = build_write_policy(AgentRole.CODER, ws, RepoConfig())
    with pytest.raises(WriteNotAllowedError):
        policy.check_write(path)


def test_coder_cannot_write_tests_through_a_symlink_in_src(ws: Path) -> None:
    (ws / "src" / "t.cs").symlink_to(ws / "tests" / "Rezerv.Sample.Tests" / "T.cs")
    policy = build_write_policy(AgentRole.CODER, ws, RepoConfig())
    with pytest.raises(WriteNotAllowedError):
        policy.check_write("src/t.cs")


@pytest.mark.parametrize("role", [AgentRole.TESTER, AgentRole.CODER])
@pytest.mark.parametrize(
    "path",
    [
        "global.json",
        "nuget.config",
        "NuGet.Config",
        "Directory.Build.props",
        "tests/Directory.Build.props",
        "Directory.Packages.props",
        "tests/Rezerv.Sample.Tests/test.runsettings",
        ".editorconfig",
        "azure-pipelines.yml",
        ".gitlab-ci.yml",
    ],
)
def test_build_and_ci_config_is_write_protected(ws: Path, role: AgentRole, path: str) -> None:
    policy = build_write_policy(role, ws, RepoConfig())
    with pytest.raises(WriteNotAllowedError):
        policy.check_write(path)
    assert policy.check_read(path)  # still readable


def test_write_protected_list_is_not_empty() -> None:
    assert "**/nuget.config" in WRITE_PROTECTED


def test_cannot_write_workspace_root(ws: Path) -> None:
    policy = build_write_policy(AgentRole.CODER, ws, RepoConfig())
    with pytest.raises(WriteNotAllowedError):
        policy.check_write(".")


def test_custom_tester_and_coder_paths_from_config(ws: Path) -> None:
    cfg = parse_repo_config(
        {"paths": {"tester_can_write": ["spec/**"], "coder_cannot_write": ["spec/**", "src/Legacy/**"]}}
    )
    tester = build_write_policy(AgentRole.TESTER, ws, cfg)
    coder = build_write_policy(AgentRole.CODER, ws, cfg)
    assert tester.check_write("spec/a_spec.cs")
    with pytest.raises(WriteNotAllowedError):
        tester.check_write("tests/a.cs")
    with pytest.raises(WriteNotAllowedError):
        coder.check_write("src/Legacy/Old.cs")
    assert coder.check_write("tests/now-allowed-for-coder.cs")


def test_policy_accepts_pathlike(ws: Path) -> None:
    policy = build_write_policy(AgentRole.CODER, ws, RepoConfig())
    assert policy.check_write(Path("src") / "B.cs") == Path(os.path.realpath(ws)) / "src" / "B.cs"
