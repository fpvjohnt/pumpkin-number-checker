# Checking a Looker Studio report

The report built from these steps on 2026-11-27 is
<https://lookerstudio.google.com/reporting/5440bb67-65d1-4e43-85c7-cf267aa3920f>
(private to the Pumpkin Labs Google account). Its four scorecards gave the
claims now in `looker_studio_2017.json`, and all four matched the raw data.

**Finding from the first build:** Looker Studio auto-typed `duration_minutes`
as a date part ("Minute"), so a scorecard on it silently became a Count
Distinct and showed **889** instead of the sum of minutes (6,053,804). The
checker flags it as a 680,000% mismatch; it is kept in the config as
`total_minutes_2017_as_first_built`. The fix was Resource > Manage added data
sources > Edit, and changing the field type to Number.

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

Add a control > **Date range control**, place it on the page, and set its
default date range to **Fixed**, Jan 1, 2017 to Dec 31, 2017. It filters every
chart on the page by `start_time`, the data source's default date field.

Before adding charts, check the field types: Resource > Manage added data
sources > Edit. `duration_minutes` must be **Number**, not "Minute".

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
