# The Qt binding's runtime library (#1325): the exact PyPI
# wheels uv.lock pins (hash and all), fetched directly, one per
# supported arch — the pattern nix/litellm-pkg.nix set for a
# wheel the channel's own package set cannot serve the msks
# wheel's exact pin. shiboken6 carries libshiboken, the C++
# runtime every PySide6 extension module links; the wheel has
# no Python dependencies of its own, so the closure adds
# nothing beside the binary and the libstdc++ it links.
#
# The pin is the nix side of pyproject's PySide6-Essentials
# floor (>=6.8): the wheel and the binding wheel are the pair
# uv.lock vets, both 6.12.0. Bump workflow: swap the two src
# wheels' url/hash for the pair a uv.lock bump pins (nix prints
# the real hash on mismatch), and keep the versions equal —
# PySide6 requires the same shiboken6 minor.
{
  lib,
  autoPatchelfHook,
  buildPythonPackage,
  fetchurl,
  stdenv,
}:

buildPythonPackage {
  pname = "shiboken6";
  version = "6.12.0";
  format = "wheel";

  # The exact wheels uv.lock pins per architecture (hash and
  # all) — x86_64 and aarch64, the two systems the flake keys
  # over (#1273); every other arch lands in the throw below.
  src =
    if stdenv.hostPlatform.isx86_64 then
      fetchurl {
        url = "https://files.pythonhosted.org/packages/49/c2/a04fa003b4360e99d8e3fc2829abacf37396ace63ea1cd616402209ec7c6/shiboken6-6.12.0-cp310-abi3-manylinux_2_34_x86_64.whl";
        hash = "sha256-O95WW7CJAES1x/Y4CK3d7eWrwkHpOVor/tYZGYhNYkA=";
      }
    else if stdenv.hostPlatform.isAarch64 then
      fetchurl {
        url = "https://files.pythonhosted.org/packages/97/ca/a4415e6218e0dff764fe2b2d30db2fc8f499a08ace07634232ade3f73adc/shiboken6-6.12.0-cp310-abi3-manylinux_2_39_aarch64.whl";
        hash = "sha256-/3KnKzJ3tBiQLVYrmHszpvaBi+2f5ApJ1jTQm8Z/Yg4=";
      }
    else
      throw "shiboken6: uv.lock pins no wheel for ${stdenv.hostPlatform.system} — the pin carries x86_64 and aarch64 alone";

  nativeBuildInputs = [ autoPatchelfHook ];

  # libshiboken links libstdc++ (the C++ runtime); autoPatchelf
  # lands the interpreter and the rpath for it.
  buildInputs = [ stdenv.cc.cc.lib ];

  pythonImportsCheck = [ "shiboken6" ];

  meta = {
    description = "The binding runtime the PySide6 extensions link";
    homepage = "https://wiki.qt.io/Qt_for_Python";
    license = lib.licenses.lgpl3Only;
  };
}
