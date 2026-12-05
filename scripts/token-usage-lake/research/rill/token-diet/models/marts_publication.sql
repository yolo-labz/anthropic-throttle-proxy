SELECT
    'lake-' || left(provenance.lake_run_id, 8) AS generation,
    provenance.lake_run_id AS lake_run_id,
    CASE WHEN provenance.lake_accepted THEN 'Accepted'
         WHEN provenance.lake_accepted IS FALSE THEN 'Rejected'
         ELSE 'Unknown' END AS quality_verdict,
    strftime(timezone('America/Recife', to_timestamp(provenance.lake_observed_through_epoch)),
             '%d/%m/%Y %H:%M') AS observed_through_recife
FROM read_json_auto('data/marts/manifest.json')
