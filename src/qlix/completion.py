"""Offline shell completion from the CLI's argparse tree."""

from __future__ import annotations

import argparse
from collections.abc import Iterable

SCRIPTS = {
    "bash": r"""# qlix completion for Bash
_qlix_complete() {
    local word candidate current i after_equals=0
    local -a tokens=()
    COMPREPLY=()
    # Bash can split --flag=value into three words at COMP_WORDBREAKS.
    for ((i=1; i<=COMP_CWORD; i++)); do
        word=${COMP_WORDS[i]-}
        if [[ $word == = && ${#tokens[@]} -gt 0 ]]; then
            tokens[${#tokens[@]}-1]+='='
            after_equals=1
        elif ((after_equals)); then
            tokens[${#tokens[@]}-1]+=$word
            after_equals=0
        else
            tokens+=("$word")
        fi
    done
    current=${tokens[${#tokens[@]}-1]}
    while IFS= read -r candidate; do
        if [[ $current == --*=* && $2 != --*=* ]]; then
            candidate=${candidate#*=}
        fi
        COMPREPLY+=("$candidate")
    done < <(command qlix completion --candidates -- "${tokens[@]}")
}
complete -o default -F _qlix_complete qlix
""",
    "zsh": r"""# qlix completion for Zsh (source after compinit)
_qlix_complete() {
    local -a candidates preceding
    local -i count=$((CURRENT - 2))
    if (( count > 0 )); then
        preceding=("${words[@]:1:$count}")
    fi
    candidates=("${(@f)$(command qlix completion --candidates -- "${preceding[@]}" "$PREFIX")}")
    if [[ -n ${candidates[1]} ]]; then
        compadd -a candidates
    else
        _files
    fi
}
compdef _qlix_complete qlix
""",
    "nushell": r"""# Import this module and call qlix-complete from your external completer.
export def qlix-complete [spans: list<string>] {
    if ($spans | get -o 0) not-in [qlix '^qlix'] { return null }
    let words = ($spans | skip 1)
    let result = (^qlix completion --candidates -- ...$words | complete)
    if $result.exit_code != 0 { return null }
    let candidates = ($result.stdout | lines)
    if ($candidates | is-empty) { null } else { $candidates }
}
""",
}


def candidates(parser: argparse.ArgumentParser, words: list[str]) -> list[str]:
    """Complete the final (possibly empty) word, without parsing or running it."""
    prefix = words[-1] if words else ""
    value_for: argparse.Action | None = None
    for word in words[:-1]:
        if value_for is not None:
            if word.startswith("--"):
                return []  # missing value; do not guess a route
            value_for = None
            continue
        if word == "--":
            return []  # no option or command suggestions after end of options
        if word.startswith("-"):
            option, equals, _ = word.partition("=")
            found = _options(parser).get(option)
            if found is None:
                return []
            if not equals and found.nargs != 0:
                value_for = found
        elif children := _children(parser):
            child = children.get(word)
            if child is None:
                return []
            parser = child

    if value_for is not None:
        return _matches(value_for.choices or (), prefix)
    if prefix.startswith("-"):
        option, equals, value = prefix.partition("=")
        options = _options(parser)
        if equals:
            found = options.get(option)
            if found is None or found.nargs == 0:
                return []
            return [f"{option}={item}" for item in _matches(found.choices or (), value)]
        return _matches(options, prefix)
    return _matches(_children(parser), prefix)


def _matches(values: Iterable[str], prefix: str) -> list[str]:
    return sorted(item for item in values if item.startswith(prefix))


def _options(parser: argparse.ArgumentParser) -> dict[str, argparse.Action]:
    # argparse does not expose a public action iterator. Keep introspection here.
    return {
        option: action
        for action in parser._actions
        if action.help != argparse.SUPPRESS
        for option in action.option_strings
    }


def _children(parser: argparse.ArgumentParser) -> dict[str, argparse.ArgumentParser]:
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return action.choices
    return {}
