-- Total trips in 2017 from the raw trips table.
-- Referenced from austin_bikeshare.json as "@sql/total_trips_2017.sql"
-- (paths are relative to the config file).
SELECT COUNT(*)
FROM `bigquery-public-data.austin_bikeshare.bikeshare_trips`
WHERE EXTRACT(YEAR FROM start_time) = 2017
