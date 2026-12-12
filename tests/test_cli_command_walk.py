"""`_unknown_command` must never intercept a legitimate invocation.

It runs before ``parse_args`` on every call and walks private argparse internals,
so the failure that matters is a false positive: a valid command reported as a
typo. A false negative is harmless, because argparse's own message takes over.

These tests derive their inputs from the real parser tree rather than a hand-copied
list, so a command added later is covered without editing them.
"""

from __future__ import annotations

import argparse

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from qlix.cli import _parser, _subparsers, _unknown_command


def _nodes(node: argparse.ArgumentParser, prefix: tuple[str, ...] = ()):
    """Every reachable parser, with the command path that names it."""
    yield prefix, node
    for action in node._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, child in action.choices.items():
                yield from _nodes(child, (*prefix, name))


def _paths() -> list[tuple[tuple[str, ...], argparse.ArgumentParser]]:
    return list(_nodes(_parser()))


def _option_strings(node: argparse.ArgumentParser) -> list[str]:
    return [opt for action in node._actions for opt in action.option_strings]


# A leaf is reached by its full path; anything after it is a value, not a command.
_VALUE_TOKENS = ["x", "Qlikfile.toml", "0", "a.b", "ABC-123", "https://hub.invalid"]


def test_every_command_path_is_never_reported_as_a_typo():
    """A valid path must come back None, or the CLI would reject its own commands."""
    parser = _parser()
    paths = _paths()
    assert len(paths) > 30, "parser tree looks empty; the walk would prove nothing"
    hijacked = [path for path, _node in paths if _unknown_command(parser, list(path)) is not None]
    assert hijacked == []


def test_paths_followed_by_options_or_values_are_never_reported():
    """Options and positional values sit after the command name, not in its place."""
    parser = _parser()
    hijacked = []
    for path, leaf in _paths():
        for token in [*_option_strings(leaf), *_VALUE_TOKENS]:
            if _unknown_command(parser, [*path, token]) is not None:
                hijacked.append((path, token))
    assert hijacked == []


def test_every_parser_with_subcommands_has_no_required_positional():
    """The walk reads a non-option token as a command name while subcommands exist.

    A required positional on the same parser would put a *value* where the walk
    expects a command name, so its value could be reported as a typo. No parser is
    shaped that way today; this fails if one is added, which is the point.
    """
    offenders = []
    for path, node in _nodes(_parser()):
        if _subparsers(node) is None:
            continue
        for action in node._actions:
            if isinstance(action, argparse._SubParsersAction):
                continue
            if not action.option_strings and action.required:
                offenders.append((path, action.dest))
    assert offenders == []


def _token_alphabet() -> list[str]:
    tokens = {token for path, _node in _paths() for token in path}
    for _path, node in _paths():
        tokens.update(_option_strings(node))
    tokens.update(_VALUE_TOKENS)
    tokens.update(["", "scirpt", "chek", "no-such-thing", "--", "--json"])
    return sorted(tokens)


@given(raw=st.lists(st.sampled_from(_token_alphabet()), max_size=6))
@settings(
    max_examples=400, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
)
def test_any_token_stream_either_passes_through_or_reports_consistently(raw):
    """Whatever it decides, the report must describe this input and this parser.

    A wrong ``node`` or ``prefix`` would name a command that does not exist, so the
    printed next step would be unrunnable — the failure this pins.
    """
    parser = _parser()
    verdict = _unknown_command(parser, raw)
    if verdict is None:
        return
    node, prefix, bad, best = verdict
    assert bad in raw, f"{bad!r} was never an input token"
    # The prefix must be exactly the valid command path that precedes `bad`.
    assert _unknown_command(parser, list(prefix)) is None
    node_at_prefix = dict(_nodes(parser)).get(tuple(prefix))
    assert node_at_prefix is node, f"reported {prefix!r} but resolved a different parser"
    assert best in _subparsers(node).choices, f"{best!r} is not a command under {prefix!r}"
    # The token it stopped at is the last consumed one, so nothing valid was skipped.
    assert raw[len(prefix)] == bad
    # And it is genuinely a non-option: options are never treated as typos.
    assert not bad.startswith("-")


@pytest.mark.parametrize("path", [p for p, _n in _paths() if len(p) > 1])
def test_a_deep_typo_never_names_the_wrong_level(path):
    """Either say nothing or name the level that was mistyped.

    Some names have no close match at all (`ref fn` is two letters) and some are
    ambiguous; both must fall through to argparse. What must never happen is a
    suggestion computed against a different parser's choices.
    """
    parser = _parser()
    typo = [*path[:-1], path[-1] + "zz"]
    verdict = _unknown_command(parser, typo)
    if verdict is None:
        return
    node, prefix, bad, best = verdict
    assert prefix == list(path[:-1])
    assert bad == typo[-1]
    assert best in _subparsers(node).choices


@pytest.mark.parametrize("name", ["frontend-plan", "frontend-apply"])
def test_two_equally_close_names_are_never_guessed(name):
    """`frontend-planzz` matches both, so argparse's list is the honest answer.

    This pins the ambiguity branch: picking one of a tied pair would send the
    operator to the wrong command with confidence.
    """
    assert _unknown_command(_parser(), ["app", name + "zz"]) is None


def test_main_still_runs_a_real_command_whose_name_is_a_prefix_of_another(capsys):
    """`apps` must not be mistaken for a near miss of `app`, and vice versa."""
    from qlix.cli import main

    with pytest.raises(SystemExit) as raised:
        main(["apps", "--help"])
    assert raised.value.code == 0
    captured = capsys.readouterr()
    assert "did you mean" not in captured.err
    assert "usage: qlix apps" in captured.out


def test_the_walk_does_report_an_obvious_typo():
    """Every other positive assertion here is conditional by design, so the file must
    fail if the walk were replaced by `return None`."""
    verdict = _unknown_command(_parser(), ["scirpt"])
    assert verdict is not None
    assert verdict[3] == "script"
