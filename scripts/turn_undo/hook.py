#!/usr/bin/env python3
"""What the hook settings of `agentops undo` start. Small, because it is compiled every time."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from turn_undo import touch  # noqa: E402

if __name__ == "__main__":
    sys.exit(touch.main())
