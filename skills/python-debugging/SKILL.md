---
name: python-debugging
description: Systematic workflow for finding and fixing bugs in a Python project with a failing test suite.
tools: run_tests, grep, outline_python, find_symbol
tags: python, tests, bugfix
---
1. Run the full test suite once (`run_tests`) and list every failing test id.
2. Fix ONE failure at a time: run just that test (`run_tests(target="tests/test_x.py::test_y")`).
3. Read the assertion message: expected vs actual tells you which function is wrong.
4. Locate the code with `find_symbol` / `outline_python`; read only the relevant lines (`read_file` with offset/limit).
5. Make the minimal fix with `edit_file`; do not rewrite whole files.
6. Re-run that test, then the whole suite, to catch regressions.
7. Never change a test to make it pass unless the task explicitly says the test is wrong.
