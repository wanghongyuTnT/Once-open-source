#!/bin/sh
# Version-pinned bootstrap. Installs the local native plugin, never enables a project.
set -eu

version=v0.23.13
repository=https://github.com/wanghongyuTnT/Once-open-source.git

case "${1:-}" in
    install|update|doctor|uninstall) action=$1; shift ;;
    *) action=install ;;
esac
if ! command -v python3 >/dev/null 2>&1 || ! python3 -c 'import sys; raise SystemExit(sys.version_info < (3, 11))'; then
    echo 'Once requires Python 3.11 or newer on PATH.' >&2
    exit 1
fi
if ! command -v git >/dev/null 2>&1; then
    echo 'Install Git and retry the Once bootstrap.' >&2
    exit 1
fi
checkout=$(mktemp -d)
trap 'rm -rf "$checkout"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

git clone --quiet --depth 1 --single-branch --branch "$version" "$repository" "$checkout/source"
cd "$checkout/source"
# Use the versioned source directly; the native bundle keeps its own runtime.
python3 -B -m once "$action" "$@"
