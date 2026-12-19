"""Assertions on CLI meaning, independent of terminal styling and line wrapping."""
from click import unstyle
from typer.main import get_command


def cli_text(result):
    return " ".join(unstyle(result.output).split())


def command_options(app, *path):
    command = get_command(app)
    for segment in path:
        command = command.commands[segment]
    return {flag: parameter for parameter in command.params for flag in (*parameter.opts, *getattr(parameter, "secondary_opts", ())) }
