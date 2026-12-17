// @ts-nocheck — verbatim incumbent JS file; rename-only, typecheck disabled for strict TS compile
import { Router } from 'express';
import { healthRouter } from './health.js';
import { fieldTypesRouter } from './field-types.js';
import { fieldsRouter } from './fields.js';
import { objectsRouter } from './objects.js';
import { encodeRouter } from './encode.js';
import { stereotypesRouter } from './stereotypes.js';
import { sheetsRouter } from './sheets.js';

export const routes = Router();

routes.use('/health', healthRouter);
routes.use('/field-types', fieldTypesRouter);
routes.use('/fields', fieldsRouter);
routes.use('/objects', objectsRouter);
routes.use('/encode', encodeRouter);
routes.use('/stereotypes', stereotypesRouter);
// Sheet phase 1 (V166). 503 until the DBA applies the draft migration.
routes.use('/sheets', sheetsRouter);
