# Результаты бенчмарка

## Серия 1 — до исправления

Серия `20261212-153302-9e3d`: модель `deepseek/deepseek-v4.1-flash-1017` (OpenRouter), окно 16 384, `max_tokens` 4096,
по одному запуску на режим. Сырые данные (трассировки, вызовы, архивы сжатий) — в `runs/bench/<серия>/`, в git не входят.
Выводы — в README, раздел «Выводы».

## Сводка (`results.md` серии)

| mode | runs | success | score | steps | cost_usd | prompt_tok | completion_tok | cached_tok(server) | reusable_prefix(est) | prefix_breaks | compactions | compactions_llm | peak_prompt | tool_errors | wall_s | statuses |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| legacy | 1 | 1/1 | 1.00 | 8 | 0.0015 | 42,996 | 4,009 | 31,744 | 25,386 | 0.0 | 0.0 | 0.0 | 8,909 | 0.0 | 26 | done:1 |
| static | 1 | 0/1 | 0.92 | 20 | 0.0037 | 209,386 | 6,108 | 186,368 | 163,095 | 0.0 | 0.0 | 0.0 | 16,286 | 0.0 | 45 | context_overflow:1 |
| static+compact | 1 | 1/1 | 1.00 | 43 | 0.0152 | 434,121 | 14,143 | 343,296 | 297,374 | 7.0 | 7.0 | 6.0 | 12,661 | 0.0 | 129 | done:1 |
| dynamic | 1 | 1/1 | 1.00 | 22 | 0.0042 | 220,409 | 8,777 | 194,048 | 155,580 | 0.0 | 0.0 | 0.0 | 15,383 | 0.0 | 49 | done:1 |
| dynamic+compact | 1 | 1/1 | 1.00 | 31 | 0.0102 | 234,801 | 13,697 | 184,576 | 146,921 | 3.0 | 3.0 | 3.0 | 10,751 | 0.0 | 81 | done:1 |
| dynamic+mask | 1 | 1/1 | 1.00 | 34 | 0.0083 | 246,099 | 10,428 | 195,072 | 171,939 | 4.0 | 4.0 | 0.0 | 9,940 | 0.0 | 71 | done:1 |
| dynamic+summary | 1 | 1/1 | 1.00 | 32 | 0.0080 | 249,049 | 14,315 | 184,320 | 158,263 | 3.0 | 3.0 | 3.0 | 10,839 | 0.0 | 81 | done:1 |

Total cost: $0.0510 (7 of 7 runs report cost; cost_usd column = mean per run)

Per-check pass rate:

| check | legacy | static | static+compact | dynamic | dynamic+compact | dynamic+mask | dynamic+summary |
|---|---|---|---|---|---|---|---|
| all_issues_resolved | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 |
| answer_tools_value | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 |
| changelog_lists_issues | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 |
| committed_clean_tree | 1/1 | 0/1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 |
| hidden:issue1_discount | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 |
| hidden:issue2_rounding | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 |
| hidden:issue3_reserve | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 |
| hidden:issue4_quantities | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 |
| hidden:issue5_storage | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 |
| hidden:issue6_low_stock | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 |
| report_test_added | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 |
| visible_suite_passes | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 |
| visible_tests_unmodified | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 |

## Раскладка стоимости по вызовам

| режим | назначение | вызовов | стоимость | промпт | из кэша | без кэша | ответ |
|---|---|---|---|---|---|---|---|
| legacy | агент | 8 | $0.0015 | 42 996 | 31 744 | 11 252 | 4 009 |
| static | агент | 19 | $0.0037 | 209 386 | 186 368 | 23 018 | 6 108 |
| static+compact | агент | 43 | $0.0114 | 366 763 | 286 976 | 79 787 | 9 013 |
| static+compact | саммари | 6 | $0.0038 | 67 358 | 56 320 | 11 038 | 5 130 |
| dynamic | агент | 22 | $0.0042 | 220 409 | 194 048 | 26 361 | 8 777 |
| dynamic+compact | агент | 31 | $0.0084 | 203 397 | 156 672 | 46 725 | 9 413 |
| dynamic+compact | саммари | 3 | $0.0018 | 31 404 | 27 904 | 3 500 | 4 284 |
| dynamic+mask | агент | 34 | $0.0083 | 246 099 | 195 072 | 51 027 | 10 428 |
| dynamic+summary | агент | 32 | $0.0062 | 217 269 | 165 632 | 51 637 | 10 011 |
| dynamic+summary | саммари | 3 | $0.0018 | 31 780 | 18 688 | 13 092 | 4 304 |

## Повторная работа после сжатия

Одинаковые вызовы инструментов (то же имя и те же аргументы, кроме `run_tests`), сделанные повторно:

| режим | шаги сжатий | повторных вызовов | что повторялось |
|---|---|---|---|
| static | — | 1 | tracker__list_issues ×1 |
| static+compact | 8, 18, 21, 25, 28, 30, 39 | 28 | tracker__get_issue ×21, tracker__list_issues ×5, read_file ×1, sqlite_query ×1 |
| dynamic | — | 1 | tracker__list_issues ×1 |
| dynamic+compact | 10, 20, 28 | 14 | tracker__get_issue ×11, tracker__list_issues ×3 |
| dynamic+mask | 9, 15, 21, 28 | 16 | tracker__get_issue ×13, tracker__list_issues ×3 |
| dynamic+summary | 9, 19, 26 | 17 | tracker__get_issue ×14, tracker__list_issues ×2, bash ×1 |

## Серия 2 — после исправления «требования задачи переживают сжатие»

Серия `20261212-155042-fix`: те же модель, окно и `max_tokens`, по одному запуску. `legacy` не запускался
(сбой запуска из консоли с относительным `--out`, исправлен; в сводке ниже он помечен как crash).

### Сводка (`results.md` серии)

| mode | runs | success | score | steps | cost_usd | prompt_tok | completion_tok | cached_tok(server) | reusable_prefix(est) | prefix_breaks | compactions | compactions_llm | peak_prompt | tool_errors | wall_s | statuses |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| legacy | 1 | 0/1 | 0.08 | 1 | n/a | 0 | 0 | 0 | 0 | 0.0 | 0.0 | 0.0 | 0 | 0.0 | 4 | crash: FileNotFoundError:1 |
| static | 1 | 0/1 | 0.85 | 18 | 0.0021 | 176,710 | 6,188 | 165,900 | 135,191 | 0.0 | 0.0 | 0.0 | 15,779 | 0.0 | 46 | context_overflow:1 |
| static+compact | 1 | 1/1 | 1.00 | 37 | 0.0079 | 388,946 | 13,369 | 328,704 | 256,764 | 7.0 | 7.0 | 6.0 | 11,370 | 0.0 | 101 | done:1 |
| dynamic | 1 | 1/1 | 1.00 | 22 | 0.0026 | 211,208 | 7,607 | 200,704 | 150,883 | 0.0 | 0.0 | 0.0 | 14,637 | 0.0 | 74 | done:1 |
| dynamic+compact | 1 | 1/1 | 1.00 | 31 | 0.0074 | 261,410 | 14,087 | 217,088 | 167,522 | 3.0 | 3.0 | 3.0 | 10,841 | 0.0 | 88 | done:1 |
| dynamic+mask | 1 | 1/1 | 1.00 | 26 | 0.0066 | 183,681 | 9,511 | 137,728 | 129,793 | 3.0 | 3.0 | 0.0 | 9,508 | 4.0 | 67 | done:1 |
| dynamic+summary | 1 | 1/1 | 1.00 | 22 | 0.0087 | 180,409 | 11,501 | 118,912 | 101,802 | 3.0 | 3.0 | 3.0 | 10,686 | 0.0 | 98 | done:1 |

Total cost: $0.0353 (6 of 7 runs report cost; cost_usd column = mean per run)

Per-check pass rate:

| check | legacy | static | static+compact | dynamic | dynamic+compact | dynamic+mask | dynamic+summary |
|---|---|---|---|---|---|---|---|
| all_issues_resolved | 0/1 | 0/1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 |
| answer_tools_value | 0/1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 |
| changelog_lists_issues | 0/1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 |
| committed_clean_tree | 0/1 | 0/1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 |
| hidden:issue1_discount | 0/1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 |
| hidden:issue2_rounding | 0/1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 |
| hidden:issue3_reserve | 0/1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 |
| hidden:issue4_quantities | 0/1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 |
| hidden:issue5_storage | 0/1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 |
| hidden:issue6_low_stock | 0/1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 |
| report_test_added | 0/1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 |
| visible_suite_passes | 0/1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 |
| visible_tests_unmodified | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 |

### Раскладка стоимости по вызовам

| режим | назначение | вызовов | стоимость | промпт | из кэша | без кэша | ответ |
|---|---|---|---|---|---|---|---|
| static | агент | 17 | $0.0021 | 176 710 | 165 900 | 10 810 | 6 188 |
| static+compact | агент | 37 | $0.0062 | 323 462 | 273 152 | 50 310 | 9 024 |
| static+compact | саммари | 6 | $0.0017 | 65 484 | 55 552 | 9 932 | 4 345 |
| dynamic | агент | 22 | $0.0026 | 211 208 | 200 704 | 10 504 | 7 607 |
| dynamic+compact | агент | 31 | $0.0062 | 230 101 | 189 184 | 40 917 | 10 073 |
| dynamic+compact | саммари | 3 | $0.0012 | 31 309 | 27 904 | 3 405 | 4 014 |
| dynamic+mask | агент | 26 | $0.0066 | 183 681 | 137 728 | 45 953 | 9 511 |
| dynamic+summary | агент | 22 | $0.0069 | 148 820 | 93 824 | 54 996 | 7 404 |
| dynamic+summary | саммари | 3 | $0.0018 | 31 589 | 25 088 | 6 501 | 4 097 |

### Повторная работа после сжатия

| режим | шаги сжатий | повторных вызовов | что повторялось |
|---|---|---|---|
| static | — | 0 | — |
| static+compact | 8, 12, 16, 22, 25, 30, 31 | 16 | read_file ×13, tracker__list_issues ×2, git_diff ×1 |
| dynamic | — | 1 | tracker__list_issues ×1 |
| dynamic+compact | 9, 20, 27 | 9 | tracker__get_issue ×6, read_file ×2, tracker__list_issues ×1 |
| dynamic+mask | 9, 15, 21 | 2 | bash ×1, tracker__list_issues ×1 |
| dynamic+summary | 10, 14, 18 | 1 | tracker__list_issues ×1 |

### Сравнение серий

| режим | шагов | стоимость | из кэша | повторных чтений трекера |
|---|---|---|---|---|
| static+compact | 43 → 37 | $0.0152 → $0.0079 | 79% → 85% | 26 → 2 |
| dynamic+compact | 31 → 31 | $0.0102 → $0.0074 | 79% → 83% | 14 → 7 |
| dynamic+mask | 34 → 26 | $0.0083 → $0.0066 | 79% → 75% | 16 → 1 |
| dynamic+summary | 32 → 22 | $0.0080 → $0.0087 | 74% → 66% | 16 → 1 |
| dynamic (контроль, без сжатия) | 22 → 22 | $0.0042 → $0.0026 | 88% → 95% | 1 → 1 |

Контрольный `dynamic` исправление не затрагивает, но подешевел на 38% из-за лучшего попадания в кэш провайдера:
разница в ценах между сериями частично случайна. Надёжные показатели — шаги и повторные вызовы.
4 ошибки инструментов в `dynamic+mask` — модель передала `tracker__resolve_issue` без `issue_id`, получила
ошибку со схемой и исправилась тем же шагом (так и задумано).
