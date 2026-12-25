{
  description = "Python and uv for the Govee H601E integration";

  inputs.nixpkgs.url = "github:nixos/nixpkgs/nixos-unstable";

  outputs = {nixpkgs, ...}: let
    pkgs = nixpkgs.legacyPackages.x86_64-linux;
  in {
    devShells.x86_64-linux.default = pkgs.mkShellNoCC {
      packages = [pkgs.python314 pkgs.uv];
      env = {
        UV_PYTHON = pkgs.python314.interpreter;
        UV_PYTHON_DOWNLOADS = "never";
        # Prebuilt wheels, which Home Assistant's test environment installs, look for these.
        LD_LIBRARY_PATH = pkgs.lib.makeLibraryPath [pkgs.stdenv.cc.cc.lib pkgs.zlib];
      };
    };
  };
}
