-- Raw trip durations for 2017, pulled so pandas can SUM / AVG them
-- independently of BigQuery's aggregation.
SELECT duration_minutes
FROM `bigquery-public-data.austin_bikeshare.bikeshare_trips`
WHERE EXTRACT(YEAR FROM start_time) = 2017
