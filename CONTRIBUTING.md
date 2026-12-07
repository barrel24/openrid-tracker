# Contributing

Use synthetic data and an isolated instance for tests. Avoid real operator
identifiers, serial numbers, MAC addresses, coordinates and screenshots in
commits. Test decoder changes with byte fixtures and a spare receiver.

Run `python -m unittest discover -s tests -v` and `node tests/test_map.cjs`.
For receiver changes, run the clean Arduino profile build in the README.
Describe which checks you executed and identify any hardware or integration
tests that were skipped.
