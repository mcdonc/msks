# The embedded terminal's VT library (#1325): the exact
# pyghostty wheels uv.lock pins (hash and all), fetched
# directly, one per supported arch — the pattern
# nix/litellm-pkg.nix set. The wheel is the official
# libghostty-vt build bundled under pyghostty/_lib plus a thin
# cffi wrapper around it; the msks GUI never imports the wrapper
# (its own ctypes binding in client/gui/ghostty.py loads the
# library straight from the bundled path find_spec reports).
#
# The wheel pins a 0.1.0-dev snapshot the channel carries no
# package for, and pyproject pins it exactly (`==0.1.4`), so
# the closure builds the same wheel the base install does. When
# a 1.x wheel ships, pyproject re-pins and this file follows
# (the stable-ABI move pyproject's comment describes).
{
  lib,
  autoPatchelfHook,
  buildPythonPackage,
  cffi,
  fetchurl,
  stdenv,
}:

buildPythonPackage {
  pname = "pyghostty";
  version = "0.1.4";
  format = "wheel";

  # The exact wheels uv.lock pins per architecture (hash and
  # all) — x86_64 and aarch64, the two systems the flake keys
  # over (#1273); every other arch lands in the throw below.
  src =
    if stdenv.hostPlatform.isx86_64 then
      fetchurl {
        url = "https://files.pythonhosted.org/packages/4b/5b/4f23dd7d7c53950067c57514b083f0e70ed413a098b7964ad121439e88be/pyghostty-0.1.4-py3-none-manylinux_2_27_x86_64.manylinux_2_28_x86_64.whl";
        hash = "sha256-6iA1gNhCSnm7rXXhWUlFke89fT36Q2dagPcicbcjKdA=";
      }
    else if stdenv.hostPlatform.isAarch64 then
      fetchurl {
        url = "https://files.pythonhosted.org/packages/d4/7f/d724d1c5dadc5ce8e029c22a42028bf1161b418e2dcb9e66460b23f32d37/pyghostty-0.1.4-py3-none-manylinux_2_27_aarch64.manylinux_2_28_aarch64.whl";
        hash = "sha256-6k1jZrv7ANxEWsQMaEt6UVSJfckhnvlJpJCpVl6uLro=";
      }
    else
      throw "pyghostty: uv.lock pins no wheel for ${stdenv.hostPlatform.system} — the pin carries x86_64 and aarch64 alone";

  nativeBuildInputs = [ autoPatchelfHook ];

  # libghostty-vt is a Zig build; it links libc alone, and the
  # cffi wrapper needs nothing beyond it.
  propagatedBuildInputs = [ cffi ];

  pythonImportsCheck = [ "pyghostty" ];

  meta = {
    description = "The libghostty-vt build the msks GUI's terminal embeds";
    homepage = "https://github.com/ghostty-org/pyghostty";
    license = lib.licenses.mit;
  };
}
