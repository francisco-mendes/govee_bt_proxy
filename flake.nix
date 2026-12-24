{
  description = "Development tools for govee-h601e";

  inputs = {
    nixpkgs.url = "github:nixos/nixpkgs/nixos-unstable";
    nargs = {
      url = "github:JRMurr/nargs";
      inputs.nixpkgs.follows = "nixpkgs";
    };
  };

  outputs = {
    nixpkgs,
    nargs,
    ...
  }: let
    pkgs = nixpkgs.legacyPackages.x86_64-linux;
  in {
    devShells.x86_64-linux.default = pkgs.mkShellNoCC {
      packages = [
        pkgs.python314
        pkgs.uv
        (nargs.lib.mkCli pkgs {
          name = "dev";
          file = "commands.nix";
        })
      ];
      env = {
        UV_PYTHON = pkgs.python314.interpreter;
        UV_PYTHON_DOWNLOADS = "never";
        # Prebuilt wheels, which Home Assistant's test environment installs, look for these.
        LD_LIBRARY_PATH = pkgs.lib.makeLibraryPath [pkgs.stdenv.cc.cc.lib pkgs.zlib];
      };
    };
  };
}
