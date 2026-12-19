#!/usr/bin/env bash
cd "$(dirname "$0")" || exit 1
./present.sh --rehearsal --port 8766 "$@"
