# Předvýběr poruch z katalogu Gravity Spy

Čtyři skripty, které z veřejného katalogu Gravity Spy na [Zenodu](https://doi.org/10.5281/zenodo.5649212) vyberou skupinu poruch (glitchů) podle vlastní podmínky a k jedné z nich najdou podobné.

1. `raw_gravity_spy_import`: stáhne katalog do databáze PostgreSQL
2. `stg_glitch_metrics`: dopočítá, jak moc si neuronová síť není jistá
3. `mart_glitch_kandidati`: vybere skupinu podle podmínky
4. `similarity_search_candidate`: najde podobné poruchy a na přání založí kolekci na Zooniverse

Repozitář je export projektu z platformy Datarity. Postup, jak skripty spustit i bez ní, je v seriálu Otevřená data v astronomii na [blog.robozor.cz](https://blog.robozor.cz/).
