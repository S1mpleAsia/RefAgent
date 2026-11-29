#!/bin/bash
# Clone a project tag and run RefAgent on it.
# Usage: ./run_refAgent.sh <org/repo> <tag> [options of refAgent.main]
set -eu

if [ "$#" -lt 2 ]; then
    echo "Usage: $0 <org/repo> <tag> [options of refAgent.main]"
    echo "Example: $0 apache/apex-core v3.7.0 --max-classes 30"
    exit 1
fi

ORG_REPO="$1"
TAG="$2"
shift 2
REPO="${ORG_REPO#*/}"
BEFORE_PATH="projects/before/$REPO"
AFTER_PATH="projects/after/$REPO"

cd "$(dirname "$0")"

if [ ! -d "$BEFORE_PATH" ]; then
    mkdir -p projects/before
    git clone --branch "$TAG" --depth 1 "https://github.com/$ORG_REPO.git" "$BEFORE_PATH"
fi

rm -rf "$AFTER_PATH"
mkdir -p projects/after
cp -r "$BEFORE_PATH" "$AFTER_PATH"

python3 -m refAgent.main "$REPO" "$@"
