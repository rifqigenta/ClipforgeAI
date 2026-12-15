import {Ajv2020, type ValidateFunction} from 'ajv/dist/2020.js';
import contract from './generated/editing-contract.json' with {type: 'json'};

export type EditingConfiguration = {
  schema_version: 1;
  style_family_id: string;
  style_variant_id: string;
  aspect_ratio: string;
  captions: {
    enabled: boolean;
    animation_preset: string;
    keyword_highlighting: boolean;
    position: string;
    typography_preset: string;
  };
  camera: {movement_preset: string; intensity: number};
  motion_graphics: {preset: string; enabled: boolean};
  transition_preset: string;
  sound_design: {preset: string; enabled: boolean};
  b_roll_strategy: string;
};

const ajv = new Ajv2020({allErrors: true, strict: false, useDefaults: true});
const validateSchema: ValidateFunction = ajv.compile(contract.schema);
const registeredStyles = new Map(contract.styles.map((family) => [family.family_id, new Set(family.variant_ids)]));

const applyDefaults = (value: unknown, defaults: unknown): unknown => {
  if (!defaults || typeof defaults !== 'object' || Array.isArray(defaults)) return value ?? defaults;
  const source = value && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : {};
  const defaultObject = defaults as Record<string, unknown>;
  const result: Record<string, unknown> = {...source};
  for (const [key, fallback] of Object.entries(defaultObject)) {
    result[key] = applyDefaults(source[key], fallback);
  }
  return result;
};

export const validateEditingConfiguration = (value: unknown): EditingConfiguration => {
  if (!value || typeof value !== 'object' || Array.isArray(value)) {
    throw new Error('Configuration must be a JSON object.');
  }
  const candidate = applyDefaults(value, contract.defaults) as Record<string, unknown>;
  if (!validateSchema(candidate)) {
    throw new Error(`Invalid editing configuration: ${ajv.errorsText(validateSchema.errors, {separator: '; '})}`);
  }
  const familyId = candidate.style_family_id;
  const variantId = candidate.style_variant_id;
  if (typeof familyId !== 'string' || typeof variantId !== 'string' || !registeredStyles.get(familyId)?.has(variantId)) {
    throw new Error('Style family and variant must match a registered Batch 2 style.');
  }
  return candidate as EditingConfiguration;
};

export const registeredStyleIds = contract.styles;
