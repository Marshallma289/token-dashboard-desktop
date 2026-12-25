'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { environment, settle } = require('./frontend_request_refresh_harness.js');

const root = path.resolve(__dirname, '..');

function createMockFetch() {
  const calls = [];
  const fetchFn = (url, options = {}) => {
    calls.push({ url, options });
    let body = {};
    if (url === '/api/pricing/sync/preview') {
      const changes = Array.from({ length: 65 }, (_, i) => ({
        kind: i === 0 ? 'updated' : 'added',
        model: `model-${i}`,
        provider: 'openai',
        old: i === 0 ? { input: 1, cached_input: 0.1, cache_write: 1, output: 2 } : null,
        new: { input: 1.5, cached_input: 0.15, cache_write: 1.5, output: 3 },
        local_unpriced: i === 0,
        custom_protected: i === 1,
      }));
      body = {
        preview_token: 'tok-sync-1',
        source: 'models.dev',
        fetched_count: 2638,
        stored_count: 2615,
        summary: {
          matched_unpriced: 1,
          added: 2614,
          updated: 1,
          overridden_by_custom: 1,
          builtin_skipped: 4,
        },
        changes,
        changes_total: 65,
      };
    } else if (url === '/api/pricing/sync/apply') {
      body = {
        rules: [],
        catalog: { models: [] },
        sync: {
          active: {
            source: 'models.dev',
            synced_at: '2026-12-25T10:00:00Z',
            overwrite_builtin: false,
            model_count: 2615,
          },
          sources: [{ id: 'models.dev', name: 'models.dev' }],
        },
        applied: {
          source: 'models.dev',
          model_count: 2615,
          summary: { matched_unpriced: 1 },
        },
      };
    } else if (url === '/api/pricing/sync/clear') {
      body = {
        rules: [],
        catalog: { models: [] },
        sync: { active: null, sources: [{ id: 'models.dev', name: 'models.dev' }] },
      };
    }
    return Promise.resolve({
      ok: true,
      status: 200,
      json: () => Promise.resolve(body),
    });
  };
  return { fetchFn, calls };
}

async function main() {
  const env = environment();
  const { fetchFn, calls } = createMockFetch();
  env.context.fetch = fetchFn;
  env.window.fetch = fetchFn;
  env.window.confirm = () => true;
  env.context.confirm = () => true;

  const app = fs.readFileSync(path.join(root, 'web', 'app.js'), 'utf8');
  vm.runInContext(app, env.context);

  const analytics = fs.readFileSync(path.join(root, 'web', 'analytics.js'), 'utf8')
    .replace(
      "document.addEventListener('DOMContentLoaded', initialize, { once: true });",
      'window.__pricingSync = { renderPricingSync, previewPricingSync, confirmPricingSync, clearPricingSync, state };'
    );
  vm.runInContext(analytics, env.context);

  const api = env.window.__pricingSync;
  env.node('#pricingSyncSource').value = 'models.dev';
  env.node('#pricingProvider').options = [];
  env.node('#providerFilter').options = [];
  env.node('#pricingSyncOverwriteBuiltin').checked = false;

  await api.previewPricingSync();
  await settle();
  assert.equal(env.node('#pricingStatus').textContent, '', 'preview should not report an error');
  assert.equal(env.node('#pricingSyncPreview').hidden, false);
  assert.match(env.node('#pricingSyncPreviewSummary').textContent, /2,638/);
  assert.match(env.node('#pricingSyncPreviewSummary').textContent, /2,615/);
  assert.match(env.node('#pricingSyncPreviewFacts').innerHTML, /2,614 个/);
  assert.match(env.node('#pricingSyncPreviewList').innerHTML, /共 65 项差异/);

  await api.confirmPricingSync();
  await settle();
  assert.match(env.node('#pricingSyncSummary').textContent, /已同步 models\.dev · 2,615 个模型/);
  assert.match(env.node('#pricingStatus').textContent, /已同步 models\.dev 参考价（2,615 个模型）/);
  assert.match(env.node('#pricingStatus').textContent, /检测到 1 个本机未计价模型/);
  assert.equal(env.node('#clearPricingSync').hidden, false);

  await api.clearPricingSync();
  await settle();
  assert.match(env.node('#pricingSyncSummary').textContent, /当前使用内置参考价/);
  assert.equal(env.node('#clearPricingSync').hidden, true);
  assert.ok(calls.some(c => c.url === '/api/pricing/sync/preview'));
  assert.ok(calls.some(c => c.url === '/api/pricing/sync/apply'));
  assert.ok(calls.some(c => c.url === '/api/pricing/sync/clear'));
  console.log('pricing sync frontend flow verified');
}

main().catch(error => {
  console.error(error);
  process.exitCode = 1;
});
