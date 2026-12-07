from __future__ import annotations

from pathlib import Path

from rezerv_agents.domain.repo_config import RepoConfig, load_repo_config, parse_repo_config
from rezerv_agents.rules import areas_for_paths, load_rules, parse_rules, render_rules

SAMPLE = """# Reservations rules

Intro text is ignored.

## Always compare booking times in the venue's time zone
- Use VenueClock.ToVenueTime(); never DateTime.Now.
- Why: R-0142, production incident.
- Applies to: src/Reservations/**, src/Waitlist/**
- Status: active

## Old rule
- Do the old thing.
- Status: retired

## No status line
- This rule has no status.

## Proposed rule
- Something new.
- Status: Proposed
"""


def test_parse_rules_fields() -> None:
    rules = parse_rules(SAMPLE, "reservations")
    assert [r.title for r in rules] == [
        "Always compare booking times in the venue's time zone",
        "Old rule",
        "No status line",
        "Proposed rule",
    ]
    first = rules[0]
    assert first.status == "active"
    assert first.applies_to == ("src/Reservations/**", "src/Waitlist/**")
    assert first.ref == "rules/reservations.md#always-compare-booking-times-in-the-venues-time-zone"
    assert [r.status for r in rules[1:]] == ["retired", "missing", "proposed"]


def test_render_keeps_title_and_bullets() -> None:
    text = render_rules(parse_rules(SAMPLE, "reservations")[:1])
    assert text.startswith("## Always compare booking times")
    assert "VenueClock.ToVenueTime()" in text
    assert "Intro text" not in text


def test_areas_for_paths() -> None:
    cfg = parse_repo_config({"areas": {"reservations": ["src/Reservations/**"], "api": ["src/Api/**"]}})
    assert areas_for_paths(["src/Api/Controllers/X.cs"], cfg) == ["api"]
    assert areas_for_paths(["src/Reservations/A.cs", "src/Api/B.cs"], cfg) == ["reservations", "api"]
    assert areas_for_paths(["README.md"], cfg) == []


def test_load_rules_from_fixture_only_active(sample_repo: Path) -> None:
    cfg = load_repo_config(sample_repo)
    rules = load_rules(sample_repo, cfg, ["reservations"])
    titles = [r.title for r in rules]
    assert "Keep changes small and focused" in titles  # general.md always
    assert "Always compare booking times in the venue's time zone" in titles
    assert "Treat reservation windows as half-open intervals" not in titles  # Status: proposed


def test_area_rules_not_loaded_when_area_not_touched(sample_repo: Path) -> None:
    cfg = load_repo_config(sample_repo)
    rules = load_rules(sample_repo, cfg, [])
    assert {r.area for r in rules} == {"general"}


def test_unknown_area_and_missing_file_are_ignored(tmp_path: Path) -> None:
    cfg = parse_repo_config({"areas": {"api": ["src/Api/**"]}})
    assert load_rules(tmp_path, cfg, ["api", "nonexistent"]) == []


def test_area_name_cannot_escape_rules_dir(tmp_path: Path) -> None:
    # area names are validated by the config schema, and unknown names are ignored here
    cfg = RepoConfig()
    assert load_rules(tmp_path, cfg, ["../../etc/passwd"]) == []
