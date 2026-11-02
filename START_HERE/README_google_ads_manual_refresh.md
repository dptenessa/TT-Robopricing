# Monthly Google Ads input

Use one consolidated Keyword Planner export for all source countries. The Intelligence pipeline imports it automatically.

1. Export the monthly keyword metrics with the columns `origin_country`, `original_keyword`, `google_normalized_keyword`, `extraction_date`, `avg_volume_last_12_months`, `year_month`, and `search_volume`.
2. Save the UTF-8, semicolon-delimited file at the project root in `inputs/google_adwords/google_adwords_YYYYMMDD.csv`, where the date is the extraction date.
3. Keep earlier deliveries in that folder. The pipeline selects the latest validly named date and checks that every row's `extraction_date` matches it.
4. Run the normal Intelligence refresh. A changed file triggers its import and downstream route/report recalculations immediately. To import without the pipeline, run `START_HERE/01_import_google_ads.py`.

Countries are discovered from the file; there is no one-file-per-country requirement. `UK` is normalized to `GB`. Destinations are resolved from `automation/intelligence/inputs/travel_demand/destination_aliases.csv`; unresolved or ambiguous keywords are logged. Add or correct aliases there rather than relying on guesses.

Monthly history is stored by extraction date, origin, destination, original keyword and month. Repeated annual averages are counted once per distinct normalized keyword. Zero search volumes are retained; blank values and absent months remain missing. A file with invalid structure or a conflicting duplicate observation is rejected before database updates. Preserve each delivered source file; use a new extraction date when issuing a revised delivery.

Ads uses monthly source age and is independent of weekly Trends freshness. No Google Ads API credentials are needed.
