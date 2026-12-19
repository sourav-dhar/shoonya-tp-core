#!/usr/bin/env bash
# Write the hostile-archive corpus (the security review's 69 archives) into <outdir>/arch, arch2, arch3, arch4.
#   make-corpus.sh <outdir>      (needs python3; the generators are the reviewer's craft*.py, copied unchanged)
set -euo pipefail
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
out=${1:?usage: make-corpus.sh <outdir>}
mkdir -p "$out"
cp "$here"/craft.py "$here"/craft2.py "$here"/craft3.py "$here"/craft4.py "$out"/
cd "$out"
python3 craft.py arch
python3 craft2.py
python3 craft3.py
python3 craft4.py
rm -f craft*.py
