"""Reusable test strategies for integration and end-to-end pipeline testing.

These are real BaseStrategy implementations with parameter_space definitions,
suitable for running against actual Parquet data. They are NOT placed in
src/strategy/implementations/ because they are test fixtures, not production
strategies — placing them there would bind 'implementations' onto the
src.strategy package namespace and break test_init.py.
"""
