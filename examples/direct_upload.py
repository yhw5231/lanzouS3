"""Set LANZOU_ENDPOINT, LANZOU_DIRECT_TOKEN and LANZOU_BUCKET before running."""
import os
import sys
from pathlib import Path

from app.uploader import LanzouSDK


if __name__ == "__main__":
    source = Path(sys.argv[1])
    with LanzouSDK(os.environ["LANZOU_ENDPOINT"], os.environ["LANZOU_DIRECT_TOKEN"]) as sdk:
        print(sdk.upload_file(source, os.environ["LANZOU_BUCKET"], source.name,
                              progress=lambda completed, total: print(f"{completed}/{total}")))
