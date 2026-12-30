-- Open starter vocabulary for Intellectual Capital Facet.
-- These are multi-valued, extensible aspects, not a closed enum: later
-- governed values may be added without changing this seed or its consumers.
BEGIN;

INSERT INTO aspects.governed_tag_vocabulary
    (id, name, normalized_name, member_kind, definition, applies_to,
     parent_id, ratified_by, notes, created_at)
VALUES
    ('8669aab1-b912-569e-8c06-abb9bb3a76ae', 'Intellectual Capital Facet', 'intellectual-capital-facet', 'category',
     'Open, extensible multi-valued intellectual-capital aspect axis; not a closed enum.', 'discourse_span', NULL, 'engineer', 'Open starter axis; multi-valued and extensible; seed: P1-8261682', now()),
    ('74f85fa5-d00d-5989-a05d-1803976f6e9f', 'distinction', 'distinction', 'value', 'A useful conceptual distinction identified in discourse.', 'discourse_span', '8669aab1-b912-569e-8c06-abb9bb3a76ae', 'engineer', 'Open starter value under Intellectual Capital Facet; multi-valued and extensible; seed: P1-8261682', now()),
    ('699ec680-5f0b-5cd5-86ee-920872cdd6e1', 'bridge', 'bridge', 'value', 'A bridge connecting concepts, domains, or lines of reasoning.', 'discourse_span', '8669aab1-b912-569e-8c06-abb9bb3a76ae', 'engineer', 'Open starter value under Intellectual Capital Facet; multi-valued and extensible; seed: P1-8261682', now()),
    ('171ca805-8e42-515c-9376-3a466907c4e5', 'counter_reading', 'counter_reading', 'value', 'A counter-reading or alternative interpretation in discourse.', 'discourse_span', '8669aab1-b912-569e-8c06-abb9bb3a76ae', 'engineer', 'Open starter value under Intellectual Capital Facet; multi-valued and extensible; seed: P1-8261682', now()),
    ('f95ed7ad-d65a-5e72-97ec-0e8459a9ca92', 'latent_condition', 'latent_condition', 'value', 'A latent condition relevant to the discourse or its interpretation.', 'discourse_span', '8669aab1-b912-569e-8c06-abb9bb3a76ae', 'engineer', 'Open starter value under Intellectual Capital Facet; multi-valued and extensible; seed: P1-8261682', now()),
    ('35ebfa26-55d3-5549-a07c-a6919c945123', 'hypothesis', 'hypothesis', 'value', 'A hypothesis offered for exploration without authority claim.', 'discourse_span', '8669aab1-b912-569e-8c06-abb9bb3a76ae', 'engineer', 'Open starter value under Intellectual Capital Facet; multi-valued and extensible; seed: P1-8261682', now())
ON CONFLICT DO NOTHING;

COMMIT;
