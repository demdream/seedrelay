"""Image manifest generated only from the files actually packaged."""

import hashlib
import json
import sys
from pathlib import Path

root = Path(sys.argv[1])
files = {
    str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
    for p in sorted(root.rglob("*"))
    if p.is_file() and p.name != "image-manifest.json"
}
(root / "v2/image-manifest.json").write_text(json.dumps(files, sort_keys=True, indent=2) + "\n")
