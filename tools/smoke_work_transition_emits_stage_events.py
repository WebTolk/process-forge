#!/usr/bin/env python3
"""Check stage events emitted by a successful Work transition."""

from process_execution_smoke_support import scenario

if __name__ == "__main__":
    scenario("emits_events")
    print("PASS: work transition emits stage events")
