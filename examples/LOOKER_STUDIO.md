# Checking a Looker Studio report

Looker Studio has no API that returns the numbers a chart displays, so for now
the dashboard values are copied by hand into `looker_studio_2017.json` and the
checker recomputes each one two ways from the raw BigQuery table.

## 1. Create the report

This link opens Looker Studio with the public table already attached as a
BigQuery data source, billed to the Pumpkin Labs project:

<https://lookerstudio.google.com/reporting/create?r.reportName=Pumpkin%20Labs%20-%20Austin%20Bikeshare%202017&ds.connector=bigQuery&ds.type=TABLE&ds.projectId=bigquery-public-data&ds.datasetId=austin_bikeshare&ds.tableId=bikeshare_trips&ds.billingProjectId=pumpkin-labs-516794>

Accept the data-source prompt if one appears. If Looker Studio asks you to
authorise BigQuery access, do so with the same Google account that ran
`gcloud auth application-default login`.

## 2. Restrict the report to 2017

- Select the page, then in the right panel open **Page settings** (or File >
  Report settings).
- Set the **Date range dimension** to `start_time`.
- Set **Default date range** to a fixed range: **Jan 1, 2017 to Dec 31, 2017**.

## 3. Add four scorecards

Insert > Scorecard, four times. Set each one's metric:

| Scorecard | Metric field | Aggregation | Matches check |
|---|---|---|---|
| Trips | Record Count | (automatic) | `total_trips_2017` |
| Bikes | `bike_id` | Count Distinct | `distinct_bikes_2017` |
| Total minutes | `duration_minutes` | Sum | `total_minutes_2017` |
| Average minutes | `duration_minutes` | Average | `avg_minutes_2017` |

For each scorecard, in the **Style** tab turn **Compact numbers** off and set
**Decimal precision** to 2 for the two duration cards. Otherwise Looker Studio
shows values like "2.6M", which can't be checked exactly.

## 4. Copy the displayed numbers into the config

Edit `examples/looker_studio_2017.json` and replace each `"claimed": 0` with
the number shown on the matching scorecard. Then run:

```powershell
python check_batch.py examples\looker_studio_2017.json
```

## What to expect

- The two counts have tolerance 0 and should match exactly.
- The sum and average carry small tolerances because Looker Studio rounds the
  display.
- If a count is off by a handful of trips, the likely cause is time zone:
  BigQuery's `EXTRACT(YEAR FROM start_time)` works in UTC, while Looker Studio
  applies the report's time zone to the date range. That is a real definitional
  difference between the dashboard and the SQL, which is exactly what the
  checker exists to surface. Fix it by agreeing on one definition, for example
  changing the SQL to `EXTRACT(YEAR FROM start_time AT TIME ZONE 'America/Chicago')`.
