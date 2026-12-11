#!/usr/bin/env python3
"""Check that Work state reports the active stage and its requirements."""

from process_execution_smoke_support import scenario

if __name__ == "__main__":
    scenario("state_current_stage")
    print("PASS: work state current stage")
