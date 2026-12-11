#!/usr/bin/env python3
"""Check that completing the final stage completes the process run."""

from process_execution_smoke_support import scenario

if __name__ == "__main__":
    scenario("final_completes_run")
    print("PASS: final stage completes run")
