import assert from 'node:assert/strict';
import {describe, it} from 'node:test';
import {registeredStyleIds, validateEditingConfiguration} from '../src/contract.js';

const base = {
  schema_version: 1,
  style_family_id: 'minimal_editorial',
  style_variant_id: 'editorial_classic',
  aspect_ratio: '9:16',
  captions: {enabled: true, animation_preset: 'gentle_fade', keyword_highlighting: false, position: 'lower_third', typography_preset: 'clean_sans'},
  camera: {movement_preset: 'static', intensity: 0},
  motion_graphics: {preset: 'none', enabled: false},
  transition_preset: 'clean_cut',
  sound_design: {preset: 'minimal_natural', enabled: true},
  b_roll_strategy: 'none',
};

describe('renderer editing contract', () => {
  it('loads every registered family and variant from the generated Batch 2 snapshot', () => {
    assert.equal(registeredStyleIds.length, 6);
    assert.equal(registeredStyleIds.reduce((sum, family) => sum + family.variant_ids.length, 0), 12);
    for (const family of registeredStyleIds) {
      for (const variant of family.variant_ids) {
        assert.doesNotThrow(() => validateEditingConfiguration({...base, style_family_id: family.family_id, style_variant_id: variant}));
      }
    }
  });

  it('rejects unsupported schema, mismatched styles, paths, and non-finite intensity', () => {
    assert.throws(() => validateEditingConfiguration({...base, schema_version: 2}));
    assert.throws(() => validateEditingConfiguration({...base, style_family_id: 'dynamic_social'}));
    assert.throws(() => validateEditingConfiguration({...base, input_path: 'C:/user/video.mp4'}));
    assert.throws(() => validateEditingConfiguration({...base, camera: {...base.camera, intensity: Number.NaN}}));
  });

  it('applies backend-defined defaults and preserves a JSON round trip', () => {
    const minimal = validateEditingConfiguration({schema_version: 1, style_family_id: 'minimal_editorial', style_variant_id: 'editorial_classic'});
    assert.equal(minimal.aspect_ratio, '9:16');
    assert.equal(minimal.camera.intensity, 0);
    assert.deepEqual(JSON.parse(JSON.stringify(validateEditingConfiguration(base))), validateEditingConfiguration(base));
  });
});
