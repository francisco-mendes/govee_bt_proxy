# Dev commands, run with `dev <command> [args]` (see github.com/JRMurr/nargs).
{
  command,
  pkgs,
  ...
}:
{
  # Run from the project root, and stop at the first failing line.
  _wrapper = { script, ... }: ''
    while [ ! -e commands.nix ] && [ "$PWD" != / ]; do cd ..; done
    exec ${pkgs.bash}/bin/bash -euo pipefail ${script} "$@"
  '';

  test = command "test" { description = "Offline test suite"; } ''uv run python -m unittest discover -s tests "$@"'';
}
