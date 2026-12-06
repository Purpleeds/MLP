#!/bin/bash
# Double-click in Finder: start training (or show the running one) in a Terminal window.
# First time: right-click → Open (macOS asks once because the file came from the internet).
exec bash "$(dirname "$0")/train.sh" "$@"
