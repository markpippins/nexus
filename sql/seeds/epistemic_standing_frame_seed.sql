-- Additive data seed for the opt-in SOLScript epistemic-standing frame.
-- IDs are uuid5-derived from the namespace documented in solscript.epistemic;
-- this file creates no schema objects and is safe to run repeatedly.
BEGIN;

INSERT INTO resolution.frame_dimension
    (id, name, description, value_kind, scalar_type)
VALUES
    ('037586d9-abb9-5c43-b889-4ce3b4d05087',
     'epistemic_standing',
     'Open epistemic standing of a proposition.',
     'governed_reference', NULL)
ON CONFLICT (name) DO NOTHING;

INSERT INTO resolution.frame_dimension_value
    (id, dimension_id, value, description)
VALUES
    ('990e2f5d-3fad-53a4-b9f0-51250f920a08', '037586d9-abb9-5c43-b889-4ce3b4d05087', 'asserted', 'Epistemic standing: asserted.'),
    ('2cc69488-fb08-5926-8220-6448b7c78c8e', '037586d9-abb9-5c43-b889-4ce3b4d05087', 'inferred', 'Epistemic standing: inferred.'),
    ('d3593957-3c64-5951-8610-4594e6bdb573', '037586d9-abb9-5c43-b889-4ce3b4d05087', 'contested', 'Epistemic standing: contested.'),
    ('1bf906fa-9c5e-59b9-8efc-118b176b96ac', '037586d9-abb9-5c43-b889-4ce3b4d05087', 'speculative', 'Epistemic standing: speculative.'),
    ('010212ac-738b-5c5c-9e0d-c181e8df8fb0', '037586d9-abb9-5c43-b889-4ce3b4d05087', 'retracted', 'Epistemic standing: retracted.')
ON CONFLICT (dimension_id, value) DO NOTHING;

COMMIT;
