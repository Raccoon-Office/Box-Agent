# Workbook verification details

Use `verify_excel` directly on the saved file. For CSV/TSV models, compare to the original rows with rules independently derived from the request. For example, with formulas for net quantity and amount due by region

```json
{"path":"output/sales.xlsx","source":"orders.csv","sheet":"Orders","key":"id","text_sheet":"Notes",
 "rules":{"net":"quantity - returns","due":"max(0, net) * price"},
 "summary":{"sheet":"Regions","by":"region","sum":["net","due"],"chart":"due"}}
```

On a successful row comparison, `business.rule_bounds` reports explicit lower or upper bounds of the supplied rules. Compare them with the notes. A match on the current rows does not prove the saved formulas for other inputs.

If a header was renamed, keep the original CSV, `key`, expressions and grouping fields. Map only renamed fields to their exact saved labels. For example, add `"header_map":{"id":"编号","due":"金额"}` to the request for the detail sheet and `"header_map":{"region":"区域","due":"合计金额"}` inside `summary` for the summary sheet. Each label must identify one distinct column. Unchanged headers need no mapping.

The tool checks every original row by ID, every named formula, grouped sums and the requested chart links. It supports numeric expressions with + - * /, parentheses, ceil, floor, abs, round, min and max. Even with only `path`, it checks structure and attempts formula recalculation on a copy. Read `formula_check` for the result. Supply the rules you can express and independently check only the remaining requirements. Add `preserve` with the original .xlsx for append-only edits.

Compare `acceptance.verified` with the user’s request. For an append-only edit inspect `added_formulas` for saved formulas, formats and results. For grouped models, use `group_totals` when present. Compare `text_review` to records in `text_key_facts`. Resolve `compare` hints against the cited row. A pass covers the listed checks only. For an incorrect optional example, remove it or regenerate it from that row. Do not rewrite correct formulas. Review omitted text only when necessary.

Treat `unverified_chart_links` as unresolved references. Named ranges can be valid even when a static check cannot resolve them. If active content or external dependencies prevent recalculation, report that limitation and keep the original workbook intact.

For a grouped sum mismatch, check `issues[].reference_hint` when present. It compares the grouping and sum columns of a simple single-condition SUMIF or SUMIFS with the declared detail fields. Confirm the sheet and headers before editing. A missing hint gives no assurance that a formula is correct.

For chart errors, compare the actual and expected references on the same series and repair only the incorrect range. An image cannot establish which cells the chart uses. For other discrepancies, correct the identified cell or rule and check the new version with the same scope. A path-only pass cannot resolve a failed row check. Use `refresh` for volatile formulas.

Wait for the report before scheduling other checks. Use `acceptance.chart_series` for the saved native ranges and group count. Compare the returned notes with the rules. When another check disagrees, verify its assumptions against the saved file first. Once all requested items have evidence, deliver. For a separate visual requirement use the [whole-sheet preview](preview.md). A truncated print page does not establish a workbook error. Check print layout only for print or PDF deliverables.

## Checks outside the tool's scope

Only when the tool is unavailable or a distinct requirement needs it, use `"$BOX_AGENT_PYTHON" "<Skill Root Directory>/scripts/validate_xlsx.py" <excel_file>` with optional `--preserve original.xlsx` and `--expect checks.json`. Derive expected values from the input. Example for a specific edit on a temporary copy

```json
{"change":{"set_inputs":[["Sales","B2",2],["Sales","C2",5]],"cells":["Sales","D2"],"expected":[[10]]}}
```

Use `cells` with a matching 2D array for individual values, `ranges` for a single same-unit sum and `header` for an ordered row. Group adjacent checks sharing the same edits. If recalculation is unavailable, check references and source calculations once and disclose the gap. Do not launch desktop apps, install a calculator or report unchecked values as verified. Only if cached results are requested, use `<Skill Root Directory>/recalc.py` on a working copy and verify the final file.
