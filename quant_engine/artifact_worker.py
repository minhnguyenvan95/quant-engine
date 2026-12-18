"""Bounded subprocess for static AST previews. Uploaded code is never run."""

import json
import os
import sys

from .artifacts import MAX_SOURCE_BYTES, read_artifact


if __name__ == "__main__":
    if os.name == "posix":
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (128 * 1024**2, 128 * 1024**2))
        resource.setrlimit(resource.RLIMIT_CPU, (2, 2))
    artifact = read_artifact(sys.stdin.buffer.read(MAX_SOURCE_BYTES + 1))
    sys.stdout.buffer.write(json.dumps(artifact.metadata, ensure_ascii=False, allow_nan=False).encode("utf-8"))
