#!/usr/bin/env python3
"""Check that transitions follow the outcomes declared by the process."""

from process_execution_smoke_support import scenario

if __name__ == "__main__":
    scenario("branching")
    print("PASS: declarative branching")
