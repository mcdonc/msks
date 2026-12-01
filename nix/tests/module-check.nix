# The guard-table walker behind checks.module: the frames come
# from nix/tests/eval-guards.nix, and this derivation walks them
# at build time. Every frame prints its guard's name and message
# when it fails, and the exit is nonzero when any did. The frames
# carry the store paths they read (the generated settings files,
# the client files) and the strings they compare, so the
# derivation's inputs are those files plus the packages the
# strings point at. The helper is no longer among them (#1294):
# no frame carries its path, the host checks own its build, and
# checks.host's cross-owner share boot runs it.
{ pkgs, frames }:
pkgs.runCommand "msks-module-eval-check"
  {
    frames = builtins.toJSON frames;
    nativeBuildInputs = [ pkgs.jq ];
  }
  ''
    failures=0
    fail() {
      echo "fail: $1"
      failures=$((failures + 1))
    }

    yaml_value() {
      awk -v key="$1" '
        $0 == key ": " { getline; sub(/^[ ]+/, ""); print; exit }
        index($0, key ": ") == 1 { print substr($0, length(key) + 3); exit }
      ' "$2"
    }

    check_frame() {
      frame="$1"
      name=$(jq -r .name <<<"$frame")
      kind=$(jq -r .kind <<<"$frame")
      message=$(jq -r .message <<<"$frame")
      case "$kind" in
        assert)
          if [ "$(jq -r .ok <<<"$frame")" != "true" ]; then
            fail "$name: $message"
          fi
          ;;
        line)
          file=$(jq -r .file <<<"$frame")
          text=$(jq -r .text <<<"$frame")
          present=$(jq -r .present <<<"$frame")
          regex=$(jq -r .regex <<<"$frame")
          found=false
          if [ "$regex" = "true" ]; then
            if grep -qxE -- "$text" "$file"; then found=true; fi
          else
            if grep -qxF -- "$text" "$file"; then found=true; fi
          fi
          if [ "$found" != "$present" ]; then
            fail "$name: $message"
          fi
          ;;
        value)
          file=$(jq -r .file <<<"$frame")
          key=$(jq -r .key <<<"$frame")
          expected=$(jq -r .expected <<<"$frame")
          if [ "$(yaml_value "$key" "$file")" != "$expected" ]; then
            fail "$name: $message"
          fi
          ;;
        nonempty)
          file=$(jq -r .file <<<"$frame")
          if ! test -s "$file"; then
            fail "$name: $message"
          fi
          ;;
        *)
          # A kind the dispatcher does not know is a
          # frame that asserts nothing — fail it loud
          # instead of walking past it.
          fail "$name: unknown frame kind: $kind"
          ;;
      esac
    }

    # Zero frames walked would mean an empty table or a
    # broken read — both pass green without this check.
    walked=$(jq length <<<"$frames")
    if [ "$walked" -lt 1 ]; then
      echo "fail: no guard frames to walk"
      exit 1
    fi
    while IFS= read -r frame; do
      check_frame "$frame"
    done < <(jq -c '.[]' <<<"$frames")

    if [ "$failures" -gt 0 ]; then
      echo "$failures guard frame(s) failed"
      exit 1
    fi
    touch "$out"
  ''
