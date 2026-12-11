#!/usr/bin/env python3
"""Check that a transition updates the assignment to the new stage."""

from process_execution_smoke_support import scenario

if __name__ == "__main__":
    scenario("updates_assignment_stage")
    print("PASS: work transition updates assignment stage")
