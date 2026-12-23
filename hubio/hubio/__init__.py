"""hub-io: the only process of the platform that talks to Hugging Face (see hubio/README.md).

Importing the package sets the Hub library's switches (it reads them when it is first imported) and puts the egress
guard in front of every request huggingface_hub makes.
"""

import os

# hf_xet is native code with its own connections, so it would pass by the guard: off, whatever the environment says.
os.environ["HF_HUB_DISABLE_XET"] = "1"
os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
# a token is only ever sent where the code passes it explicitly
os.environ["HF_HUB_DISABLE_IMPLICIT_TOKEN"] = "1"
# no progress bars in the worker's log
os.environ["HF_HUB_DISABLE_PROGRESS_BARS"] = "1"

from hubio import redact  # noqa: E402  (after the switches)
from hubio.egress import install_guard  # noqa: E402

redact.install()
install_guard()
