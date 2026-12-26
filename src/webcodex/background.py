"""Run one background desktop request from UTF-8 JSON on stdin."""

import json
import sys

from .computer import Computer
from .semantic import OBSERVE_ACTIONS


def main():
    request = json.load(sys.stdin.buffer)
    desktop = Computer()
    if request.get("action", "windows") in OBSERVE_ACTIONS:
        result = desktop.observe_ui(**request)
    else:
        request["background"] = True
        result = desktop.control_ui(**request)
    print(json.dumps(result))


if __name__ == "__main__":
    main()
