#!/bin/bash
# Double-click in Finder: opens Terminal with the training settings page; press Enter there to save and
# start training (or, when a run is already going, its live view).
# First time: right-click → Open (macOS asks once because the file came from the internet).
exec bash "$(dirname "$0")/train.sh" menu "$@"
