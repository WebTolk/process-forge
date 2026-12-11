#!/usr/bin/env python3
"""Check sequential Work transitions through a linear process."""

from process_execution_smoke_support import scenario

if __name__ == "__main__":
    scenario("linear")
    print("PASS: linear work transition")
