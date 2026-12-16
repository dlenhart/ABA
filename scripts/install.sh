#!/bin/sh
# Sets this Mac up for ABA: installs the `aba` command with uv, then runs `aba doctor`, whose result
# is this script's result. Safe to run again (after an update, or once a missing piece is fixed).
#
# It installs ABA only. uv, Docker Desktop, and Claude Code are checked, and when one is missing it
# says how to install it, rather than installing apps on your Mac itself.
#
# Usage: scripts/install.sh [--build-image | --no-build-image] [--replace-editable]
#   --build-image       also build the workbench image now (several minutes, about 4 GB)
#   --no-build-image    don't, and don't ask
#   --replace-editable  from a copy (the plugin's), replace an editable install from a checkout
set -eu

build_image=ask
replace_editable=no
for argument in "$@"; do
  case "$argument" in
    --build-image) build_image=yes ;;
    --no-build-image) build_image=no ;;
    --replace-editable) replace_editable=yes ;;
    *) echo "unknown option: $argument (use --build-image, --no-build-image, or --replace-editable)" >&2; exit 2 ;;
  esac
done

repo_root=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd -P)

if [ "$(uname -s)" != "Darwin" ]; then
  echo "ABA runs on macOS only for now." >&2
  exit 1
fi

if ! command -v uv >/dev/null 2>&1; then
  echo "Install uv first: brew install uv (or see https://docs.astral.sh/uv/), then run this script again." >&2
  exit 1
fi

# From a git checkout, install editable so changes to ABA take effect (and re-running never swaps an
# editable install for a copy). Otherwise (the plugin's copy) install a fixed copy.
if [ -d "$repo_root/.git" ]; then
  uv tool install --quiet --editable --reinstall "$repo_root"
  echo "Installed aba from this checkout (editable: your changes take effect)."
else
  # Don't silently swap someone's editable install (their checkout) for this copy.
  receipt="$(uv tool dir)/aba/uv-receipt.toml"
  editable_from=$(sed -n 's/.*editable = "\([^"]*\)".*/\1/p' "$receipt" 2>/dev/null | head -n 1)
  if [ -n "$editable_from" ] && [ "$replace_editable" = no ]; then
    echo "aba is installed editable from $editable_from. Run that checkout's scripts/install.sh instead," >&2
    echo "or run this one with --replace-editable to use this copy." >&2
    exit 1
  fi
  uv tool install --quiet --reinstall "$repo_root"
  echo "Installed aba (a fixed copy; run this script again after updating the plugin)."
fi

if ! command -v aba >/dev/null 2>&1; then
  echo "aba is installed but not on your PATH: run uv tool update-shell, open a new terminal, and run this script again." >&2
  exit 1
fi

if [ "$build_image" = ask ]; then
  build_image=no
  if [ -t 0 ]; then
    printf "Build the workbench image now? It takes several minutes and about 4 GB. [y/N] "
    read -r answer || answer=""
    case "$answer" in y|Y|yes|YES) build_image=yes ;; esac
  fi
fi

if [ "$build_image" = yes ]; then
  exec aba doctor --build-image
fi
exec aba doctor
