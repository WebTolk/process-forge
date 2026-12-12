#!/usr/bin/env python3
"""Check how a process run enters its declared initial stage."""

from process_execution_smoke_support import scenario

if __name__ == "__main__":
    scenario("initial_stage")
    print("PASS: declarative initial stage")
