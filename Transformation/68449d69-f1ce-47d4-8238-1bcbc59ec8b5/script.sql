-- stg_glitch_metrics
-- Z pravdepodobnostniho vektoru 22 trid glitchu Gravity Spy spocita:
--   * normalizovanou entropii (Shannon / ln(22)) v rozsahu 0..1
--   * odstup top1 - top2 (jak moc je model jisty prvni volbou)
-- Zdroj: raw_gravity_spy_classifications (CSV ze Zenodo DOI 10.5281/zenodo.5649212)
-- Pokud raw_ tabulka jeste neni, nahraj CSV do "@{DATABASE_SCHEMA}".raw_gravity_spy_classifications.

DROP TABLE IF EXISTS "@{DATABASE_SCHEMA}".stg_glitch_metrics;

CREATE TABLE "@{DATABASE_SCHEMA}".stg_glitch_metrics AS
WITH probs AS (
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
        -- 22 trid Gravity Spy (sloupce v CSV ze Zenoda)
        ARRAY[
            "1080Lines", "1400Ripples", "Air_Compressor", "Blip", "Chirp",
            "Extremely_Loud", "Helix", "Koi_Fish", "Light_Modulation",
            "Low_Frequency_Burst", "Low_Frequency_Lines", "No_Glitch",
            "None_of_the_Above", "Paired_Doves", "Power_Line", "Repeating_Blips",
            "Scattered_Light", "Scratchy", "Tomte", "Violin_Mode",
            "Wandering_Line", "Whistle"
        ]::double precision[] AS p
    FROM "@{DATABASE_SCHEMA}".raw_gravity_spy_classifications
),
metrics AS (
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
        -- Normalizovana Shannonova entropie, base 22 (= / ln(22)).
        -- 0 = model naprosto jisty, 1 = plne rovnomerne rozdeleni.
        (
            SELECT -SUM( CASE WHEN x > 0 THEN x * ln(x) ELSE 0 END ) / ln(22.0)
            FROM unnest(p) AS x
        ) AS entropie_norm,
        -- top1 a top2 ze serazeneho pravdepodobnostniho vektoru (DESC)
        (
            SELECT x FROM unnest(p) AS x ORDER BY x DESC LIMIT 1 OFFSET 0
        ) AS top1,
        (
            SELECT x FROM unnest(p) AS x ORDER BY x DESC LIMIT 1 OFFSET 1
        ) AS top2
    FROM probs
)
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
    (top1 - top2) AS top1_top2_odstup
FROM metrics;

CREATE INDEX IF NOT EXISTS stg_glitch_metrics_snr_idx
    ON "@{DATABASE_SCHEMA}".stg_glitch_metrics (snr);
CREATE INDEX IF NOT EXISTS stg_glitch_metrics_entropie_idx
    ON "@{DATABASE_SCHEMA}".stg_glitch_metrics (entropie_norm);
