"""Focused smoke for the macOS business-operations identity census."""

from __future__ import annotations

import hashlib
import re
import sys
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Protocol, cast
from unittest.mock import patch

_REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO_ROOT))

from quality_gates import candidate_tree  # noqa: E402
from quality_gates.macos_bizops_identity_gate import (  # noqa: E402
    CLASSIFICATIONS,
    Occurrence,
    classify_occurrence,
    evaluate_repository,
    scan_paths,
)

identity_gate = sys.modules[classify_occurrence.__module__]


class _Context(Protocol):
    source: str
    start_line: int


def _direct_path_classifications(path: str, source: str) -> tuple[str | None, ...]:
    bare = "biz" + "ops"
    source = source.replace("BIZOPS", bare)
    pattern = re.compile(rf"(?<![A-Za-z0-9_]){bare}(?![A-Za-z0-9_])")
    lines = source.splitlines()
    context_builder = cast(
        Callable[[str, list[str]], tuple[_Context, ...]],
        identity_gate._logical_contexts,
    )
    contexts = context_builder(path, lines)
    return tuple(
        classify_occurrence(
            path,
            "biz" + "ops",
            line,
            contexts[line_number - 1].source,
            column=match.start(),
            context_line=line_number - contexts[line_number - 1].start_line + 1,
        )
        for line_number, line in enumerate(lines, start=1)
        for match in pattern.finditer(line)
    )


def _direct_classifications(source: str) -> tuple[str | None, ...]:
    return _direct_path_classifications("fixture.py", source)


def _scanner_path_classifications(path: str, source: str) -> tuple[str | None, ...]:
    source = source.replace("BIZOPS", "biz" + "ops")
    with TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        fixture = root / path
        fixture.parent.mkdir(parents=True, exist_ok=True)
        fixture.write_text(f"{source}\n", encoding="utf-8")
        return tuple(
            occurrence.classification
            for occurrence in scan_paths(root, (path,))
        )


def _scanner_classifications(source: str) -> tuple[str | None, ...]:
    return _scanner_path_classifications("fixture.py", source)


def _check_folded_literal_values() -> int:
    cases = (
        ('value = "biz" + "ops"', (None,)),
        ('value = "biz" "ops"', (None,)),
        ('value = f"BIZOPS"', (None,)),
        ('value = f"{\'biz\'}{\'ops\'}"', (None,)),
        ('profile_name = "biz" + "ops"', (None,)),
        ('name = "biz" + "ops"  # user-created instance name', ("instance_name",)),
        ('value = f"biz{suffix}"', ()),
    )
    for source, expected in cases:
        assert _scanner_classifications(source) == expected, (source, expected)
    return len(cases)


def _classification_cases() -> dict[str, tuple[str, str, str, str]]:
    return {
        "live_contract": (
            "config.yaml",
            "biz" + "ops",
            "profile_name: macos-bizops",
            "profile_name: macos-bizops",
        ),
        "instance_name": (
            "example.md",
            "biz" + "ops",
            "solet create bizops",
            "user-created instance name: solet create bizops",
        ),
        "canonical_url": (
            "release.json",
            "bizops",
            "https://github.com/solet-public/macos-bizops.git",
            "canonical repository https://github.com/solet-public/macos-bizops.git",
        ),
        "dated_artifact": (
            "audit.md",
            "bizops",
            "2026-07-20_local_branch_bizops_7d6e3d3e",
            "dated artifact 2026-07-20_local_branch_bizops_7d6e3d3e",
        ),
        "generic_business_prose": (
            "article.md",
            "bizops",
            "bizops tooling remains useful",
            "generic business operations prose: bizops tooling remains useful",
        ),
        "historical_evidence": (
            "quality_gates/shipped_doc_baseline.txt",
            "bizops_standard",
            "# occurrence per key. -12 bizops_standard/macos_samantha, -6",
            "# occurrence per key. -12 bizops_standard/macos_samantha, -6",
        ),
        "negative_test_fixture": (
            "plugins/github_midwife_plugin/tests/genesis_integration_smoke.py",
            "macos-bizops-solet",
            'resolve_profile_name(clone, "macos-bizops-solet")',
            'resolve_profile_name(clone, "macos-bizops-solet")',
        ),
    }


def _check_classification_cases() -> int:
    cases = _classification_cases()
    observed = {
        classify_occurrence(path, token, line, context)
        for path, token, line, context in cases.values()
    }
    definition_line = '_BARE_BIZOPS = "biz" + "ops"'
    observed.add(
        classify_occurrence(
            identity_gate._NEGATIVE_SELF_PATH_FIXTURES[0],
            identity_gate._BARE_BIZOPS,
            definition_line,
            definition_line,
            resolved_value=identity_gate._BARE_BIZOPS,
        )
    )
    assert observed == CLASSIFICATIONS, (observed, CLASSIFICATIONS)
    return len(cases) + 1


def _check_counterexamples() -> int:
    assert (
        classify_occurrence(
            "source.py",
            "bizops_standard",
            'bundle = "bizops_standard"',
            'bundle = "bizops_standard"',
        )
        is None
    ), "an unmatched retired live contract must remain blocking"
    assert (
        classify_occurrence(
            "workbench/2026-08-21_future.md",
            "bizops_standard",
            'bundle = "bizops_standard"',
            'bundle = "bizops_standard"',
        )
        is None
    ), "a dated workbench path must not exempt a retired live assignment"
    for stale_prose in ("the bizops profile", "publish the bizops seed"):
        assert (
            classify_occurrence(
                "current.md",
                "bizops",
                stale_prose,
                stale_prose,
            )
            is None
        ), f"stale current prose must not be generic: {stale_prose}"
    retired_bundle = "bizops" + "_standard"
    broad_exemption_cases = (
        (
            "plugins/seed_factory_plugin/knowledge_base/02_seed_publish_runbook.md",
            'bundle = "' + retired_bundle + '"',
            "publish runbook current assignment",
        ),
        (
            "current.py",
            'bundle = "' + retired_bundle + '"',
            "historical 2026-08 context beside a current assignment",
        ),
        (
            "quality_gates/shipped_doc_baseline.txt",
            '# current_bundle = "' + retired_bundle + '"',
            "baseline comment current assignment",
        ),
    )
    for path, line, context in broad_exemption_cases:
        assert classify_occurrence(path, retired_bundle, line, context) is None, (
            path,
            line,
        )
    return 7


def _check_required_false_greens() -> int:
    retired_bundle = "bizops" + "_standard"
    retired_profile = "macos-bizops" + "-solet"
    persisted_profile = "macos" + "_bizops"
    cases = (
        (
            "config.yaml",
            "bizops",
            "profile_name: bizops",
            "profile_name: bizops\nsolet create bizops",
        ),
        (
            "config.yaml",
            "bizops",
            'profile: "bizops"',
            'profile: "bizops"\nbizops tooling',
        ),
        (
            "config.json",
            "bizops",
            '"bundle_name": "bizops"',
            '"bundle_name": "bizops"\nuser-created instance name',
        ),
        (
            "current.md",
            retired_bundle,
            f'bundle="{retired_bundle}" {"https://github.com/solet-public/macos-bizops.git"}',
            f'bundle="{retired_bundle}" {"https://github.com/solet-public/macos-bizops.git"}',
        ),
        (
            "current.md",
            retired_profile,
            f'profile="{retired_profile}" branch_bizops',
            f'profile="{retired_profile}" branch_bizops',
        ),
        (
            "current.md",
            persisted_profile,
            f'profile="{persisted_profile}" {"https://github.com/solet-public/macos-bizops.git"}',
            f'profile="{persisted_profile}" {"https://github.com/solet-public/macos-bizops.git"}',
        ),
    )
    for path, token, line, context in cases:
        assert classify_occurrence(path, token, line, context) is None, (
            path,
            line,
        )
    return len(cases)


def _check_bare_bizops_positive_cases() -> int:
    bare = "biz" + "ops"
    cases = (
        ("config.yaml", "name: bizops", "name: bizops"),
        ("config.py", f'solet_name = "{bare}"', f'solet_name = "{bare}"'),
        ("commands.md", "solet create bizops", "solet create bizops"),
        ("article.md", "bizops tooling remains useful", "bizops tooling remains useful"),
        (
            "article.md",
            "business operations teams call this bizops tooling",
            "business operations teams call this bizops tooling",
        ),
    )
    for path, line, context in cases:
        assert classify_occurrence(path, "biz" + "ops", line, context) in {
            "instance_name",
            "generic_business_prose",
        }, (path, line)
    return len(cases)


def _check_identity_assignment_syntaxes() -> int:
    bare = "biz" + "ops"
    lines = (
        f'profile: "{bare}"',
        f'profile_name = "{bare}"',
        f'profile_template: {bare}',
        f'bundle = "{bare}"',
        f'bundle.name = "{bare}"',
        f'"bundle_name": "{bare}"',
        f'seed_profile: {bare}',
        f"setup_profile = '{bare}'",
        f'export SOLET_PROFILE={bare}',
        f'provenance.bundle.name = "{bare}"',
        f'seed.profile: "{bare}"',
        f'seed_lock.profile = "{bare}"',
        f'bootstrap.py --profile {bare}',
        f'bootstrap.py --profile-name "{bare}"',
        f'bootstrap.py --profile-template {bare}',
        f'bootstrap.py --bundle "{bare}"',
        f'bootstrap.py --bundle-name {bare}',
        f'bootstrap.py --seed-profile "{bare}"',
        f'bootstrap.py --setup-profile {bare}',
        f'"provenance.bundle.name": "{bare}"',
    )
    for line in lines:
        assert classify_occurrence("current.config", bare, line, line) is None, line
    return len(lines)


def _check_assignment_grammar_regressions() -> int:
    bare = "biz" + "ops"
    canonical_repository = "https://github.com/solet-public/macos-" + bare + ".git"
    lines = (
        f'profile_name = ("{bare}")  # user-created instance name',
        f'profile_name: str = "{bare}"  # {bare} tooling',
        f'profile_name = r"{bare}"  # user-created instance name',
        f'profile_name = f"{bare}"  # {bare} tooling',
        f'if (profile_name := "{bare}"):  # user-created instance name',
        f'resolve(profile_name=("{bare}"))  # {canonical_repository}',
        f'resolve(profile_name=["{bare}"])  # user-created instance name',
        f'tool --profile-name="{bare}" # {bare} tooling',
        f'tool --profile-template={bare} # branch_{bare}',
        f'tool --bundle-name={bare} # user-created instance name',
    )
    for line in lines:
        assert classify_occurrence("current.py", bare, line, line) is None, line
    return len(lines)


def _check_anchor_staleness() -> int:
    checks = (
        ("_HISTORICAL_LINE_ANCHORS", "stale historical occurrence anchor"),
        ("_NEGATIVE_LINE_ANCHORS", "stale negative-fixture occurrence anchor"),
        (
            "_DETECTOR_DEFINITION_LINE_ANCHORS",
            "stale detector-definition occurrence anchor",
        ),
    )
    for attribute, expected in checks:
        original = getattr(identity_gate, attribute)
        sentinel = "f" * 64
        setattr(identity_gate, attribute, original | {sentinel})
        try:
            _, violations = evaluate_repository(_REPO_ROOT)
        finally:
            setattr(identity_gate, attribute, original)
        assert violations == (f"{expected}: {sentinel}",), violations
    return len(checks)


def _check_clean_candidate_precondition() -> tuple[Occurrence, ...]:
    occurrences, violations = evaluate_repository(_REPO_ROOT)
    assert not violations, (
        "clean-candidate precondition is already red; sentinel delta checks are "
        f"not diagnostic until the baseline is closed: {violations}"
    )
    return occurrences


def _check_closed_anchor_census(occurrences: tuple[Occurrence, ...]) -> int:
    historical = cast(frozenset[str], identity_gate._HISTORICAL_LINE_ANCHORS)
    negative = cast(frozenset[str], identity_gate._NEGATIVE_LINE_ANCHORS)
    detector_definition = cast(
        frozenset[str], identity_gate._DETECTOR_DEFINITION_LINE_ANCHORS
    )
    observed = {
        hashlib.sha256(f"{item.path}\0{item.line.strip()}".encode()).hexdigest()
        for item in occurrences
    }
    counts = Counter(item.classification for item in occurrences)
    assert len(occurrences) == 1_266
    assert counts == {
        "canonical_url": 60,
        "dated_artifact": 5,
        "detector_definition": 29,
        "generic_business_prose": 16,
        "historical_evidence": 712,
        "instance_name": 105,
        "live_contract": 295,
        "negative_test_fixture": 44,
    }, counts
    assert len(historical) == len(historical & observed) == 629
    assert len(negative) == len(negative & observed) == 33
    assert len(detector_definition) == len(detector_definition & observed) == 18
    assert not historical & negative
    assert not historical & detector_definition
    return 11


def _check_python_closing_delimiter_precedence() -> int:
    bare = "biz" + "ops"
    canonical_repository = "https://github.com/solet-public/macos-" + bare + ".git"
    lines = (
        f'resolve(profile_name="{bare}")  # user-created instance name',
        f'resolve(profile="{bare}")  # {canonical_repository}',
        f'settings(profile_template="{bare}")  # {bare} tooling',
        f'load(bundle_name="{bare}")  # branch_{bare}',
        f'profiles = [dict(setup_profile="{bare}")]  # user-created instance name',
        f'resolve(profile_name="{bare}", other=True)  # user-created instance name',
    )
    for line in lines:
        assert classify_occurrence("current.py", bare, line, line) is None, line
    return len(lines)


def _logical_assignment_cases() -> tuple[tuple[str, str], ...]:
    bare = "biz" + "ops"
    continuation = "\\"
    return (
        (
            "quoted annotation",
            f'profile_name: "str" = "{bare}"  # user-created instance name',
        ),
        (
            "literal annotation",
            f'profile_name: Literal["{bare}"] = "{bare}"  # {bare} tooling',
        ),
        (
            "parenthesized multiline value",
            f'profile_name = (\n    "{bare}")  # user-created instance name',
        ),
        (
            "backslash-continued value",
            f'profile_name = {continuation}\n    "{bare}"  # {bare} tooling',
        ),
        (
            "chained assignment",
            f'profile_name = selected = "{bare}"  # user-created instance name',
        ),
        (
            "tuple-unpacked assignment",
            f'profile_name, selected = "{bare}", other  # {bare} tooling',
        ),
        (
            "malformed arrow operator",
            f'profile_name => "{bare}"  # user-created instance name',
        ),
        (
            "malformed double-colon operator",
            f'profile_name :: "{bare}"  # {bare} tooling',
        ),
    )


def _check_logical_assignment_regressions() -> int:
    bare = "biz" + "ops"
    cases = _logical_assignment_cases()
    for name, statement in cases:
        value_line = next(
            line for line in statement.splitlines() if f'"{bare}"' in line
        )
        assert (
            classify_occurrence("current.py", bare, value_line, statement) is None
        ), name
    return len(cases)


def _check_real_scanner_logical_assignments() -> int:
    cases = _logical_assignment_cases()
    with TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        for name, statement in cases:
            (root / "fixture.py").write_text(f"{statement}\n", encoding="utf-8")
            occurrences = scan_paths(root, ("fixture.py",))
            assert occurrences, name
            assert any(item.classification is None for item in occurrences), (
                name,
                occurrences,
            )
    return len(cases)


def _check_statement_boundaries() -> int:
    bare = "biz" + "ops"
    instance_lines = (f'name = "{bare}"', f'solet_name = "{bare}"')
    check_count = 0
    with TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        for instance_line in instance_lines:
            source = f'profile_name = "macos-{bare}"\n{instance_line}\n'
            assert (
                classify_occurrence("current.py", bare, instance_line, source)
                == "instance_name"
            ), instance_line
            check_count += 1
            (root / "fixture.py").write_text(source, encoding="utf-8")
            occurrences = scan_paths(root, ("fixture.py",))
            instance_occurrences = [
                item for item in occurrences if item.line_number == 2
            ]
            assert len(instance_occurrences) == 1, instance_occurrences
            assert instance_occurrences[0].classification == "instance_name", (
                instance_occurrences[0]
            )
            check_count += 1
    return check_count


def _check_logical_assignment_controls() -> int:
    bare = "biz" + "ops"
    cases = (
        (
            "https://github.com/solet-public/macos-bizops.git",
            "canonical_url",
        ),
        ("profile_name = \"macos-bizops\"", "live_contract"),
        (f'name = "{bare}"', "instance_name"),
        (f'solet_name = "{bare}"', "instance_name"),
        (f"solet create {bare}", "instance_name"),
        (f"{bare}_connector_enabled = True  # {bare} tooling", "generic_business_prose"),
        (f'profile_name = "{bare}-enterprise"  # instance name', "instance_name"),
    )
    for line, expected in cases:
        assert classify_occurrence("current.py", bare, line, line) == expected, line
    return len(cases)


def _authoritative_structural_baseline() -> tuple[
    tuple[str, str, tuple[str | None, ...]], ...
]:
    return (
        ("tuple-instance-before-canonical-variable", 'name, profile_name = "BIZOPS", canonical_profile  # user-created instance name', ("instance_name",)),
        ("tuple-stale-second-position", 'selected, profile_name = other, "BIZOPS"  # business operations note', (None,)),
        ("nested-tuple-instance-before-canonical-variable", '(name, profile_name) = ("BIZOPS", canonical_profile)  # user-created instance name', ("instance_name",)),
        ("nested-tuple-stale-second-position", '(selected, profile_name) = (other, "BIZOPS")  # business operations note', (None,)),
        ("triple-double-quoted-identity", 'profile_name = """BIZOPS"""  # user-created instance name', (None,)),
        ("triple-single-raw-identity", "profile_name = r'''BIZOPS'''  # business operations note", (None,)),
        ("nested-call-generic-name-value", 'profile_name = choose(name="BIZOPS")  # user-created instance name', ("instance_name",)),
        ("nested-list-exact-identity", 'profile_name = [[u"BIZOPS"]]  # user-created instance name', (None,)),
        ("dict-sibling-generic-name", 'payload = {"profile_name": canonical_profile, "name": "BIZOPS"}  # user-created instance name', ("instance_name",)),
        ("keyword-canonical-then-instance", 'configure(profile_name=canonical_profile, name="BIZOPS")  # user-created instance name', ("instance_name",)),
        ("keyword-instance-then-canonical", 'configure(name="BIZOPS", profile_name=canonical_profile)  # user-created instance name', ("instance_name",)),
        ("keyword-stale-second", 'configure(name=instance_name, profile_name="BIZOPS")  # user-created instance name', (None,)),
        ("semicolon-canonical-then-instance", 'profile_name=canonical_profile; name="BIZOPS"  # user-created instance name', ("instance_name",)),
        ("semicolon-instance-then-canonical", 'name="BIZOPS"; profile_name=canonical_profile  # user-created instance name', ("instance_name",)),
        ("comment-only-instance-after-canonical", 'profile_name=canonical_profile  # user-created instance name BIZOPS', ("instance_name",)),
        ("stale-identity-with-comment-marker", 'profile_name="BIZOPS"  # user-created instance name', (None,)),
        ("multiline-keyword-sibling", 'configure(\n    profile_name=canonical_profile,\n    name="BIZOPS",  # user-created instance name\n)', ("instance_name",)),
        ("backslash-instance-after-semicolon", 'profile_name=canonical_profile; name = \\' + '\n    "BIZOPS"  # user-created instance name', ("instance_name",)),
        ("unicode-prefix-identity", 'setup_profile = u"BIZOPS"  # user-created instance name', (None,)),
        ("rf-prefix-identity", 'setup_profile = rf"BIZOPS"  # business operations note', (None,)),
        ("raw-superset-instance", 'profile_name = r"BIZOPS-enterprise"  # user-created instance name', ("instance_name",)),
        ("substring-no-occurrence", "notBIZOPS = True", ()),
        ("identifier-suffix-no-occurrence", "BIZOPS2 = True", ()),
        ("cli-space-stale", "tool --setup-profile BIZOPS  # user-created instance name", (None,)),
        ("cli-equals-stale", "tool --seed-profile=BIZOPS  # business operations note", (None,)),
        ("cli-canonical-variable-then-instance", 'tool --profile-name "$CANONICAL_PROFILE" --name BIZOPS  # user-created instance name', ("instance_name",)),
        ("cli-instance-then-canonical-variable", 'tool --name BIZOPS --profile "$CANONICAL_PROFILE"  # user-created instance name', ("instance_name",)),
        ("malformed-arrow-identity", "bundle_name => BIZOPS  # user-created instance name", (None,)),
        ("malformed-double-colon-identity", "seed_profile :: BIZOPS  # business operations note", (None,)),
        ("tokenizer-error-unclosed-paren", 'profile_template = ("BIZOPS"  # user-created instance name', (None,)),
        ("unrelated-malformed-name", 'name => "BIZOPS"  # user-created instance name', ("instance_name",)),
        ("generic-name", 'name = "BIZOPS"  # user-created instance name', ("instance_name",)),
        ("generic-solet-name", 'solet_name = "BIZOPS"  # user-created instance name', ("instance_name",)),
        ("generic-display-name", 'display_name = "BIZOPS"  # user-created instance name', ("instance_name",)),
        ("canonical-url", 'repository = "https://github.com/solet-public/macos-BIZOPS.git"', ("canonical_url",)),
        ("current-profile-prose-blocks", "select the BIZOPS profile for release", (None,)),
        ("generic-connector-prose", "the BIZOPS connectors serve business operations teams", ("generic_business_prose",)),
        ("adjacent-stale-identity-and-instance-variable", 'resolve(profile_name="BIZOPS", name=instance_name)  # user-created instance name', (None,)),
        ("adjacent-canonical-and-legitimate-instance", 'resolve(profile_name=canonical_profile, name="BIZOPS")  # user-created instance name', ("instance_name",)),
        ("nested-later-instance-call", 'configure(profile_name=canonical_profile, target=spawn(name="BIZOPS"))  # user-created instance name', ("instance_name",)),
        ("nested-instance-inside-identity-expression", 'profile_name = choose(name="BIZOPS")  # user-created instance name', ("instance_name",)),
        ("nested-tuple-exact-identity", 'profile_name = (("BIZOPS",),)  # user-created instance name', (None,)),
        ("dict-exact-identity-value", 'payload = {"profile_name": "BIZOPS"}  # user-created instance name', (None,)),
        ("newline-separated-canonical-and-instance", 'profile_name=canonical_profile\nname="BIZOPS"  # user-created instance name', ("instance_name",)),
    )


def _check_authoritative_structural_baseline() -> int:
    cases = _authoritative_structural_baseline()
    for name, source, expected in cases:
        assert _direct_classifications(source) == expected, (name, source)
        assert _scanner_classifications(source) == expected, (name, source)
    return len(cases) * 2


def _check_nested_generic_direct_probe() -> int:
    cases = (
        ('profile_name = choose(name="BIZOPS")  # user-created instance name', ("instance_name",)),
        ('profile_name = choose({"solet_name": "BIZOPS"})  # user-created instance name', ("instance_name",)),
    )
    for source, expected in cases:
        assert _direct_classifications(source) == expected, source
        assert _scanner_classifications(source) == expected, source
    return len(cases) * 2


def _composed_carrier_cases() -> tuple[
    tuple[str, str, str, tuple[str | None, ...]], ...
]:
    sentinel = "BIZ" + "OPS"
    return (
        (
            "mapping-sequence",
            "fixture.py",
            f'payload = {{"bundle": [{{"name": "{sentinel}"}}]}}  # user-created instance name',
            (None,),
        ),
        (
            "subscript-mapping",
            "fixture.py",
            f'payload["bundle"] = {{"name": "{sentinel}"}}  # user-created instance name',
            (None,),
        ),
        (
            "keyword-mapping",
            "fixture.py",
            f'configure(bundle={{"name": "{sentinel}"}})  # user-created instance name',
            (None,),
        ),
        (
            "deep-mapping-sequence",
            "fixture.py",
            f'payload = {{"provenance": {{"bundle": ({{"name": "{sentinel}"}},)}}}}  # user-created instance name',
            (None,),
        ),
        (
            "deep-subscript-sequences",
            "fixture.py",
            f'payload["provenance"]["bundle"] = [({{"name": "{sentinel}"}},)]  # user-created instance name',
            (None,),
        ),
        (
            "keyword-mapping-leaf-sequence",
            "fixture.py",
            f'configure(bundle=({{"name": ("{sentinel}",)}},))  # user-created instance name',
            (None,),
        ),
        (
            "generic-wrapper-sequence",
            "fixture.py",
            f'payload = {{"wrapper": [{{"name": "{sentinel}"}}]}}  # user-created instance name',
            ("instance_name",),
        ),
    )


def _check_nested_declared_carriers() -> int:
    composed = tuple(
        (path, source, expected)
        for _name, path, source, expected in _composed_carrier_cases()
    )
    cases = (
        (
            "fixture.py",
            'payload = {"bundle": {"name": "BIZOPS"}}  # user-created instance name',
            (None,),
        ),
        (
            "fixture.py",
            'payload["bundle"]["name"] = "BIZOPS"  # user-created instance name',
            (None,),
        ),
        (
            "fixture.py",
            'payload = {"provenance": {"bundle": {"name": "BIZOPS"}}}  # user-created instance name',
            (None,),
        ),
        (
            "fixture.yaml",
            "bundle:\n  name: BIZOPS  # user-created instance name",
            (None,),
        ),
        (
            "fixture.yaml",
            "profile_name:\n  BIZOPS  # business operations",
            (None,),
        ),
        (
            "fixture.json",
            '{"provenance": {"bundle": {"name": "BIZOPS"}}}',
            (None,),
        ),
        *composed,
        (
            "fixture.py",
            'payload = {"wrapper": {"name": "BIZOPS"}}  # user-created instance name',
            ("instance_name",),
        ),
        (
            "fixture.yaml",
            "wrapper:\n  name: BIZOPS  # user-created instance name",
            ("instance_name",),
        ),
    )
    for path, source, expected in cases:
        assert _direct_path_classifications(path, source) == expected, (path, source)
        assert _scanner_path_classifications(path, source) == expected, (path, source)
    return len(cases) * 2


def _check_composed_carrier_candidate() -> int:
    sentinel = "BIZ" + "OPS"
    cases = (
        *_composed_carrier_cases(),
        (
            "generic-yaml-mapping",
            "fixture.yaml",
            f"wrapper:\n  name: {sentinel}  # user-created instance name",
            ("instance_name",),
        ),
    )
    with TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        expected: dict[str, str | None] = {}
        for name, source_path, source, classifications in cases:
            relpath = f"{name}{Path(source_path).suffix}"
            rendered = source.replace("BIZOPS", "biz" + "ops")
            (root / relpath).write_text(f"{rendered}\n", encoding="utf-8")
            (classification,) = classifications
            expected[relpath] = classification
        with patch.object(candidate_tree, "_git_tree_blobs", return_value=()):
            with candidate_tree.build_candidate_tree(root, tuple(expected)) as candidate:
                observed = {
                    occurrence.path: occurrence.classification
                    for occurrence in scan_paths(candidate.root, candidate.paths)
                }
    assert observed == expected, (observed, expected)
    return len(cases) + 1


def _literal_fstring_key_cases() -> tuple[
    tuple[str, str, tuple[str | None, ...]], ...
]:
    return (
        (
            "static-dict-profile-key",
            'payload = {f"profile_name": "BIZOPS"}',
            (None,),
        ),
        (
            "raw-static-dict-profile-key",
            'payload = {rf"profile_name": r"BIZOPS"}',
            (None,),
        ),
        (
            "static-subscript-profile-key",
            'payload[f"profile_name"] = "BIZOPS"',
            (None,),
        ),
        (
            "raw-static-subscript-casefolded-key",
            'payload[rf"PROFILE_NAME"] = "BIZOPS"',
            (None,),
        ),
        (
            "static-dict-key-preempts-instance-comment",
            'payload = {f"profile_name": "BIZOPS"}  # user-created instance name',
            (None,),
        ),
        (
            "static-subscript-key-preempts-instance-comment",
            'payload[f"profile_name"] = "BIZOPS"  # user-created instance name',
            (None,),
        ),
        (
            "generic-dict-name-key",
            'payload = {f"name": "BIZOPS"}  # user-created instance name',
            ("instance_name",),
        ),
        (
            "generic-dict-solet-name-key",
            'payload = {f"solet_name": "BIZOPS"}  # user-created instance name',
            ("instance_name",),
        ),
        (
            "generic-subscript-name-key",
            'payload[f"name"] = "BIZOPS"  # user-created instance name',
            ("instance_name",),
        ),
        (
            "generic-subscript-solet-name-key",
            'payload[f"solet_name"] = "BIZOPS"  # user-created instance name',
            ("instance_name",),
        ),
        (
            "dynamic-prefix-key",
            'payload = {f"{prefix}profile_name": "BIZOPS"}  # instance name',
            ("instance_name",),
        ),
        (
            "dynamic-suffix-key",
            'payload[f"profile_{suffix}"] = "BIZOPS"  # instance name',
            ("instance_name",),
        ),
        (
            "dynamic-formatted-empty-string-key",
            'payload = {f"{\'\'}profile_name": "BIZOPS"}  # instance name',
            ("instance_name",),
        ),
        (
            "canonical-value-under-static-key",
            'payload = {f"profile_name": "macos-BIZOPS"}',
            ("live_contract",),
        ),
        (
            "superset-under-static-key",
            'payload[rf"PROFILE_NAME"] = "BIZOPS-enterprise"  # instance name',
            ("instance_name",),
        ),
        (
            "same-dict-static-and-generic-ownership",
            'payload = {f"profile_name": "BIZOPS", f"name": "BIZOPS"}  # instance name',
            (None, "instance_name"),
        ),
        (
            "same-statement-static-and-generic-subscripts",
            'payload[f"profile_name"] = "BIZOPS"; payload[f"name"] = "BIZOPS"  # instance name',
            (None, "instance_name"),
        ),
        (
            "utf8-prefix-preserves-byte-ranges",
            'café = {f"profile_name": "BIZOPS", f"name": "BIZOPS"}  # instance name',
            (None, "instance_name"),
        ),
        (
            "multiline-dict-preserves-occurrence-ranges",
            'payload = {\n    f"profile_name": "BIZOPS",\n    f"name": "BIZOPS",  # instance name\n}',
            (None, "instance_name"),
        ),
        (
            "multiline-subscript-key",
            'payload[\n    rf"PROFILE_NAME"\n] = (\n    "BIZOPS"\n)  # instance name',
            (None,),
        ),
    )


def _check_literal_fstring_keys() -> int:
    cases = _literal_fstring_key_cases()
    for name, source, expected in cases:
        assert _direct_classifications(source) == expected, (name, source)
        assert _scanner_classifications(source) == expected, (name, source)
    return len(cases) * 2


def _structural_control_cases() -> tuple[
    tuple[str, str, tuple[str | None, ...]], ...
]:
    return (
        ("starred-prefix-block", '*rest, profile_name = other, "BIZOPS"  # business operations note', (None,)),
        ("starred-prefix-instance", '*name, profile_name = "BIZOPS", canonical_profile  # user-created instance name', ("instance_name",)),
        ("starred-suffix-block", 'profile_name, *rest = "BIZOPS", other  # user-created instance name', (None,)),
        ("starred-suffix-instance", 'name, *profile_name = "BIZOPS", canonical_profile  # user-created instance name', ("instance_name",)),
        ("starred-middle-block", 'head, *profile_name, tail = first, "BIZOPS", last  # business operations note', (None,)),
        ("starred-middle-instance", 'head, *name, profile_name = first, "BIZOPS", canonical_profile  # user-created instance name', ("instance_name",)),
        ("different-nested-arity-block", '(left, (profile_name, right)) = (first, ("BIZOPS", last))  # business operations note', (None,)),
        ("different-nested-arity-instance", '((name, left), profile_name) = (("BIZOPS", first), canonical_profile)  # user-created instance name', ("instance_name",)),
        ("chained-bytes", 'selected = profile_name = b"BIZOPS"  # user-created instance name', (None,)),
        ("annotated-raw-bytes", 'profile_name: bytes = br"BIZOPS"  # business operations note', (None,)),
        ("annotation-only-name", 'profile_name: BIZOPS  # user-created instance name', (None,)),
        ("annotation-only-string", 'profile_name: "BIZOPS"  # business operations note', (None,)),
        ("walrus-literal-f-string", 'if (profile_name := f"BIZOPS"):  # user-created instance name\n    pass', (None,)),
        ("raw-bytes-reversed-prefix", 'bundle_name = rb"BIZOPS"  # business operations note', (None,)),
        ("nested-declared-keyword", 'outer = choose(profile_name="BIZOPS")  # user-created instance name', (None,)),
        ("nested-generic-keyword", 'outer = choose(name="BIZOPS")  # user-created instance name', ("instance_name",)),
        ("nested-declared-mapping", 'outer = choose({"profile_name": "BIZOPS"})  # user-created instance name', (None,)),
        ("unquoted-declared-mapping", '{profile_name: BIZOPS}  # user-created instance name', (None,)),
        ("nested-generic-mapping", 'outer = choose({"solet_name": "BIZOPS"})  # user-created instance name', ("instance_name",)),
        ("outer-identity-generic-mapping", 'profile_name = choose({"solet_name": "BIZOPS"})  # user-created instance name', ("instance_name",)),
        ("outer-identity-call-wrapper", 'profile_name = wrap(["BIZOPS"])  # user-created instance name', ("instance_name",)),
        ("outer-identity-lambda", 'profile_name = lambda: "BIZOPS"  # user-created instance name', ("instance_name",)),
        ("outer-identity-comprehension", 'profile_name = [item for item in ["BIZOPS"]]  # user-created instance name', ("instance_name",)),
        ("transparent-set", 'profile_name = {"BIZOPS"}  # user-created instance name', (None,)),
        ("f-string-superset", 'profile_name = f"BIZOPS-{suffix}"  # user-created instance name', ("instance_name",)),
        ("same-line-identity-then-instance", 'profile_name="BIZOPS"; name="BIZOPS"  # user-created instance name', (None, "instance_name")),
        ("same-line-instance-then-identity", 'name="BIZOPS"; profile_name="BIZOPS"  # user-created instance name', ("instance_name", None)),
        ("same-line-canonical-then-instance", 'profile_name="macos-BIZOPS"; name="BIZOPS"  # user-created instance name', ("instance_name", "instance_name")),
        ("newline-boundary", 'profile_name=canonical_profile\nname="BIZOPS"  # user-created instance name', ("instance_name",)),
        ("tokenizer-error-after-completed-multiline", 'profile_name = (\n    "BIZOPS"\n)  # user-created instance name\nbroken = (', (None,)),
        ("tokenizer-error-preserves-prior-instance", 'profile_name = (\n    "macos-BIZOPS"\n)\nname = "BIZOPS"  # user-created instance name\nbroken = (', ("live_contract", "instance_name")),
        ("unfinished-malformed-fails-closed", 'profile_name = (\n    "BIZOPS"', (None,)),
    )


def _check_structural_controls() -> int:
    cases = _structural_control_cases()
    for name, source, expected in cases:
        assert _direct_classifications(source) == expected, (name, source)
        assert _scanner_classifications(source) == expected, (name, source)
    return len(cases) * 2


def main() -> int:
    # A pruned seed clone (provenance stamp at the root) is not the tree the
    # absolute census pins and anchor sets were audited against; the gate
    # already scopes its anchor-staleness sweep the same way. Every synthetic
    # classifier check below still runs there in full.
    seed_clone = (_REPO_ROOT / "PROVENANCE.json").is_file()
    baseline_occurrences = _check_clean_candidate_precondition()
    if seed_clone:
        print(
            "SKIP  origin-calibrated absolute census pin and anchor-staleness "
            "probe: tree carries the factory provenance stamp (seed clone)"
        )
        anchor_census_count = 0
    else:
        anchor_census_count = _check_closed_anchor_census(baseline_occurrences)
    case_count = _check_classification_cases()
    counterexample_count = _check_counterexamples()
    required_false_green_count = _check_required_false_greens()
    positive_count = _check_bare_bizops_positive_cases()
    assignment_count = _check_identity_assignment_syntaxes()
    grammar_regression_count = _check_assignment_grammar_regressions()
    closing_delimiter_count = _check_python_closing_delimiter_precedence()
    stale_anchor_count = 0 if seed_clone else _check_anchor_staleness()
    logical_assignment_count = _check_logical_assignment_regressions()
    scanner_assignment_count = _check_real_scanner_logical_assignments()
    statement_boundary_count = _check_statement_boundaries()
    logical_control_count = _check_logical_assignment_controls()
    authoritative_structural_count = _check_authoritative_structural_baseline()
    nested_generic_count = _check_nested_generic_direct_probe()
    nested_declared_carrier_count = _check_nested_declared_carriers()
    composed_carrier_candidate_count = _check_composed_carrier_candidate()
    literal_fstring_key_count = _check_literal_fstring_keys()
    structural_control_count = _check_structural_controls()
    folded_literal_count = _check_folded_literal_values()

    occurrences, violations = evaluate_repository(_REPO_ROOT)
    assert occurrences, "repository census must be non-empty"
    assert not violations, "\n".join(violations)
    assert any(item.token == "bizops_standard" for item in occurrences), (
        "historical and negative former-token evidence must stay visible"
    )
    print(
        "macos_bizops_identity_gate_smoke OK: "
        f"{anchor_census_count + case_count + counterexample_count + required_false_green_count + positive_count + assignment_count + grammar_regression_count + closing_delimiter_count + stale_anchor_count + logical_assignment_count + scanner_assignment_count + statement_boundary_count + logical_control_count + authoritative_structural_count + nested_generic_count + nested_declared_carrier_count + composed_carrier_candidate_count + literal_fstring_key_count + structural_control_count + folded_literal_count} "
        f"checks passed; census={len(occurrences)}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
