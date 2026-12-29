-- mart_glitch_kandidati
-- Prefiltr zajimavych kandidatu pro rucni / vizualni kontrolu.
--   * SNR > 10 (aby se neresil jen sum)
--   * normalizovana entropie > 0.4 (model si NENI jisty)
-- Prototyp na H1_O1: 15 305 -> 122 (0.8 %).

DROP TABLE IF EXISTS "@{DATABASE_SCHEMA}".mart_glitch_kandidati;

CREATE TABLE "@{DATABASE_SCHEMA}".mart_glitch_kandidati AS
SELECT
    gravityspy_id,
    event_time,
    ifo,
    peak_time,
    snr,
    peak_frequency,
    q_value,
    ml_label,
    ml_confidence,
    entropie_norm,
    top1,
    top2,
    top1_top2_odstup
FROM "@{DATABASE_SCHEMA}".stg_glitch_metrics
WHERE snr > 10
  AND entropie_norm > 0.4
ORDER BY entropie_norm DESC, snr DESC;
