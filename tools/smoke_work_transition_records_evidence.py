#!/usr/bin/env python3
"""Check that Work transitions record evidence for the completed stage."""

from process_execution_smoke_support import scenario

if __name__ == "__main__":
    scenario("records_evidence")
    print("PASS: work transition records evidence")
