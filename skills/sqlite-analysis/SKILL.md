---
name: sqlite-analysis
description: How to answer questions about data stored in a SQLite database safely and precisely.
tools: sqlite_schema, sqlite_query
tags: database, sql, data
---
1. Inspect the schema first (`sqlite_schema`) - never guess column names.
2. Look at a few rows (`SELECT * FROM t LIMIT 5`) to understand units and NULLs.
3. Compute answers with SQL aggregation (COUNT/SUM/GROUP BY) instead of reading rows by hand.
4. Double-check edge cases: NULL values, duplicates, inclusive vs exclusive comparisons (`<` vs `<=`).
5. Report the exact query you used together with the answer.
