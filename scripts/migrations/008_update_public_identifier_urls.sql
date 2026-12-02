-- Make existing identifier-type rows match ERIC's current public resolvers.
-- ark_legacy remains a resolver alias but is intentionally omitted from the
-- human-facing lookup report.

UPDATE identifier_type
SET
    description = 'ArchivesSpace record ID',
    url_construct = 'https://id.collections.ed.ac.uk/archives-space/<id>'
WHERE shortcode = 'archives_space';

UPDATE identifier_type
SET
    description = 'Alma record ID',
    url_construct = 'https://discovered.ed.ac.uk/permalink/44UOE_INST/1lk19of/alma<id>'
WHERE shortcode = 'alma';

UPDATE identifier_type
SET
    description = 'Vernon system ID',
    url_construct = 'https://vernonapi.is.ed.ac.uk/vcms-api/oecgi4.exe/datafiles/object/<id>'
WHERE shortcode = 'vernon';

UPDATE identifier_type
SET
    description = 'Vernon accession number',
    url_construct = NULL
WHERE shortcode = 'vernon_accession';

UPDATE identifier_type
SET
    description = 'LUNA book-reader ID',
    url_construct = 'https://images.is.ed.ac.uk/luna/servlet/detail/<id>'
WHERE shortcode = 'luna_book';
