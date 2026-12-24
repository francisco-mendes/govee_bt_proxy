# Dev commands, run with `dev <command> [args]` (see github.com/JRMurr/nargs).
{
  command,
  namespace,
  pkgs,
  ...
}:
let
  # Turns a record into a nargs command: `run` is what it runs and `commands` nests under it. A record with only
  # `commands` is a namespace.
  declare =
    name:
    {
      description ? null,
      flags ? { },
      run ? null,
      commands ? { },
    }:
    let
      children = builtins.mapAttrs (child: declare "${name}-${child}") commands;
      options =
        (if description == null then { } else { inherit description; })
        // (if flags == { } then { } else { inherit flags; });
    in
    if run == null then
      namespace ({ _description = description; } // children)
    else
      command name options run // children;
in
builtins.mapAttrs declare {
  test = {
    description = "Offline test suite";
    run = ''uv run python -m unittest discover -s tests "$@"'';
  };
}
// {
  # Run from the project root, and stop at the first failing line.
  _wrapper = { script, ... }: ''
    while [ ! -e commands.nix ] && [ "$PWD" != / ]; do cd ..; done
    exec ${pkgs.bash}/bin/bash -euo pipefail ${script} "$@"
  '';
}
