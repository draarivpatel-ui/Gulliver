"""gulliver completion: the generated scripts know every command and its long options."""

from __future__ import annotations

from gulliver.cli import build_parser
from gulliver.cli_extra import completion_script

SHELLS = ("bash", "zsh", "fish")


def _commands():
    parser = build_parser()
    for action in parser._actions:
        if hasattr(action, "choices") and isinstance(action.choices, dict) and "lint" in action.choices:
            return list(action.choices)
    raise AssertionError("no subcommands found")


def test_every_command_is_in_every_script():
    parser = build_parser()
    commands = _commands()
    assert "completion" in commands and "receipt" in commands
    for shell in SHELLS:
        script = completion_script(parser, shell)
        for name in commands:
            assert name in script, f"{name} missing from {shell} completion"


def test_bash_script_lists_long_options_and_registers_completion():
    script = completion_script(build_parser(), "bash")
    assert "complete -F _gulliver_complete gulliver" in script
    assert "--format" in script and "receipt)" in script


def test_completion_command_parses_and_runs(capsys):
    from gulliver.cli import main

    assert main(["completion", "bash"]) == 0
    out = capsys.readouterr().out
    assert "complete -F _gulliver_complete gulliver" in out and "health" in out
