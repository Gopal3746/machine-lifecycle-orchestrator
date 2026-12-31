"""A stand-in for qemu-img create: writes its arguments where the disk goes."""

import json
import sys

args = sys.argv[1:]
with open(args[-2], "w") as f:
    json.dump(args, f)
