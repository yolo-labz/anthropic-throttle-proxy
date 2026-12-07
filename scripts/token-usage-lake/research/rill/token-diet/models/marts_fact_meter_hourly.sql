SELECT *
FROM read_parquet('data/marts/fact_meter_hourly.parquet')
CROSS JOIN marts_publication
