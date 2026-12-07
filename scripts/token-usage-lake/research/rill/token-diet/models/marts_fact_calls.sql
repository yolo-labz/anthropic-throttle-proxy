SELECT *
FROM read_parquet('data/marts/fact_calls.parquet')
CROSS JOIN marts_publication
