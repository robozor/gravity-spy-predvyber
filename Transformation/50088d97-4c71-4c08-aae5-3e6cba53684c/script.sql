-- Ověření tvrzení project:astro-literature-corpus/claim:glanzer23-site-distribution-differs:
-- rozdělení tříd glitchů (ml_label) se liší mezi observatořemi H1 a L1.
-- Kontingenční tabulka ifo × třída a chí-kvadrát test homogenity (třídy s očekávanou četností >= 5).
DROP TABLE IF EXISTS "@{DATABASE_SCHEMA}".kb_check_glitch_site_distribution;
CREATE TABLE "@{DATABASE_SCHEMA}".kb_check_glitch_site_distribution AS
WITH c AS (
  SELECT ifo, ml_label, count(*)::numeric AS n
  FROM (SELECT ifo, ml_label FROM "@{DATABASE_SCHEMA}".raw_gravity_spy_classifications
        UNION ALL
        SELECT ifo, ml_label FROM "@{DATABASE_SCHEMA}".raw_gravity_spy_classifications_l1_o1) src
  WHERE ifo IN ('H1', 'L1') AND ml_label IS NOT NULL
  GROUP BY ifo, ml_label
), r AS (SELECT ifo, sum(n) AS rn FROM c GROUP BY ifo),
   k AS (SELECT ml_label, sum(n) AS kn FROM c GROUP BY ml_label),
   t AS (SELECT sum(n) AS tn FROM c)
SELECT c.ifo, c.ml_label, c.n AS cnt,
       round(c.n / r.rn, 4) AS share_in_site,
       r.rn * k.kn / t.tn AS expected
FROM c JOIN r USING (ifo) JOIN k USING (ml_label) CROSS JOIN t;

DROP TABLE IF EXISTS "@{DATABASE_SCHEMA}".kb_check_glitch_site_chi2;
CREATE TABLE "@{DATABASE_SCHEMA}".kb_check_glitch_site_chi2 AS
WITH ok AS (
  SELECT ml_label FROM "@{DATABASE_SCHEMA}".kb_check_glitch_site_distribution
  GROUP BY ml_label HAVING min(expected) >= 5 AND count(*) = 2
)
SELECT round(sum((d.cnt - d.expected) ^ 2 / d.expected), 2) AS chi2,
       count(DISTINCT d.ml_label) - 1 AS df,
       sum(d.cnt) AS n_glitches,
       count(DISTINCT d.ml_label) AS classes_tested
FROM "@{DATABASE_SCHEMA}".kb_check_glitch_site_distribution d JOIN ok USING (ml_label);
COMMENT ON TABLE "@{DATABASE_SCHEMA}".kb_check_glitch_site_chi2 IS 'Chí-kvadrát test homogenity tříd glitchů H1 vs L1 (ověření tvrzení glanzer23-site-distribution-differs).';