"""Which hosts does the real huggingface_hub client contact to download one small public Parquet file (260 KB)?

Run it so that no token can reach the output: the client's debug log contains a short-lived anonymous Xet access token, so this
script prints host names only, and the Rust Xet client's own log (RUST_LOG) must be reduced to host names by the caller:

    docker run --rm -e RUST_LOG=debug -v "$PWD:/s:ro" p0-2-spike:local sh -c \
      "python -I /s/m10b_hosts.py 2>&1 | grep -aoE 'https?://[A-Za-z0-9.-]+' | sort | uniq -c"
"""

import os

os.environ["HF_HUB_DISABLE_IMPLICIT_TOKEN"] = (
    "1"  # never pick up a token from the environment or a file
)

import logging
import re
import sys
import tempfile

HOSTS = set()


class HostCollector(logging.Handler):
    """Keeps only the scheme and host of 'HTTP Request:' records; nothing else is ever printed."""

    def emit(self, record):
        for m in re.finditer(r"(https?://[A-Za-z0-9.-]+)", record.getMessage()):
            HOSTS.add(m.group(1))


logging.getLogger().setLevel(logging.DEBUG)
logging.getLogger().addHandler(HostCollector())

from huggingface_hub import hf_hub_download

p = hf_hub_download(
    "HuggingFaceFW/fineweb-2",
    "data/trp_Latn/train/000_00000.parquet",
    repo_type="dataset",
    revision="af9c13333eb981300149d5ca60a8e9d659b276b9",
    cache_dir=tempfile.mkdtemp(),
    token=False,
)
print("downloaded", os.path.getsize(p), "bytes")
print("hosts seen by the Python client:", sorted(HOSTS))
