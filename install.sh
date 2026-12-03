#!/bin/sh
# Link the agent-keys executables into a bin directory (default: ~/.local/bin). No root access required.
set -eu

prefix="${1:-$HOME/.local/bin}"
here="$(cd "$(dirname "$0")" && pwd -P)"

command -v python3 >/dev/null 2>&1 || { echo "install.sh: python3 is required" >&2; exit 1; }
python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' \
  || { echo "install.sh: Python 3.11 or later is required" >&2; exit 1; }

mkdir -p "$prefix"
for exe in agent-keys runas; do
  ln -sf "$here/bin/$exe" "$prefix/$exe"
  echo "linked $prefix/$exe -> $here/bin/$exe"
done

command -v age >/dev/null 2>&1 && command -v age-keygen >/dev/null 2>&1 \
  || echo "install.sh: warning: age and age-keygen are not on PATH; install age before use" >&2

case ":$PATH:" in
  *":$prefix:"*) ;;
  *) echo "install.sh: note: $prefix is not on PATH" >&2 ;;
esac
