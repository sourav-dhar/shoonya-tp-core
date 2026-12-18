# Which hosts does the real huggingface_hub client contact to download one small public Parquet file (260 KB)?
import logging, re, sys, os, tempfile
logging.basicConfig(level=logging.DEBUG, stream=sys.stdout, format="%(name)s %(message)s")
from huggingface_hub import hf_hub_download
import importlib.metadata as m
print("huggingface_hub", m.version("huggingface_hub"), "hf-xet", (m.version("hf-xet") if any(d.metadata["Name"] == "hf-xet" for d in m.distributions()) else "not installed"))
p = hf_hub_download("HuggingFaceFW/fineweb-2", "data/trp_Latn/train/000_00000.parquet", repo_type="dataset",
                    revision="af9c13333eb981300149d5ca60a8e9d659b276b9", cache_dir=tempfile.mkdtemp())
print("downloaded", os.path.getsize(p), "bytes")
