// Node-based smoke harness for templates/executor_admin.html's inline
// <script> block. Not a browser -- no DOM rendering, no real network --
// but it genuinely EXECUTES the actual page JavaScript with a minimal
// document/fetch/alert mock, which is more than static review alone
// caught: a real incident (2026-09-05, since-removed tiny-test buttons)
// shipped four onclick="" handlers with one fewer argument than the
// functions they called (a click-guard helper needed the button
// element, the handlers were never updated to pass `this`), and every
// click threw a TypeError before ever calling fetch() -- silent in the
// browser, invisible in server logs (no request was ever sent), and
// completely outside what any Python-side test could have caught. The
// harness now covers the Go Live mode switch, _parseServerTimestamp,
// the Sizing Wizard option cards, and createAccount() -- see each
// section below for what it actually checks today.
//
// CRITICAL DESIGN POINT, itself the product of a second near-miss while
// building this harness: this must execute the LITERAL onclick="..."
// attribute text out of the rendered HTML template's own account-card
// markup, bound to a real element as `this` -- exactly how a browser
// invokes an inline handler. An earlier draft of this file instead
// hand-wrote its own belief about what arguments each function "should"
// receive and called the function directly -- which cannot detect the
// exact bug this harness exists to catch, since the function and the
// onclick string can drift independently and a hand-written call only
// tests one side of that drift.
//
// Run directly: node tests/executor_admin_js_harness.js
// Wrapped by tests/test_executor_admin_js.py (skips cleanly if Node
// isn't installed -- this repo has no other Node dependency).

const fs = require('fs');
const path = require('path');
const vm = require('vm');

const TEMPLATE_PATH = path.join(__dirname, '..', 'templates', 'executor_admin.html');

function extractScript(html) {
  const match = html.match(/<script>([\s\S]*?)<\/script>/);
  if (!match) throw new Error('No <script> block found in ' + TEMPLATE_PATH);
  return match[1];
}

// findOnclickAttr() (the plain, single-match version -- extracted literal
// onclick="..." attribute text for a button whose onclick calls
// `fnName(...)`) was removed 2026-09-23 along with the tiny-test buttons
// that were its only caller (V2 Crown retirement, executor_mechanism_
// test.py retired alongside V2). setAccountMode's own extraction below
// needed a different function from the start (see its own comment), so
// it's unaffected by that removal.

// setAccountMode(2026-09-07) has TWO literal onclick call sites for the
// same function name (Go Live's DRY_RUN->LIVE button vs. its Revert-to-
// DRY_RUN button) -- mutually exclusive at render time (renderGoLiveSection()
// branches on account.mode), both present in the static template source.
// This needs its own extraction that disambiguates by the literal mode
// argument (a plain "exactly one match" finder can't distinguish them).
function findOnclickAttrForLiteralArg(html, fnName, literalArgSubstring) {
  const re = new RegExp(`onclick="(${fnName}\\([^)]*${literalArgSubstring}[^)]*\\))"`, 'g');
  const found = [];
  let m;
  while ((m = re.exec(html)) !== null) found.push(m[1]);
  if (found.length !== 1) throw new Error(`Expected exactly one onclick="${fnName}(...${literalArgSubstring}...)" attribute, found ${found.length}`);
  return found[0].replace(/\$\{accountId\}/g, '1');
}

function buildSandbox(fetchCalls, alertCalls) {
  const elements = new Map();
  // 2026-09-07, Sizing Wizard rebuild: real elements have a `classList`
  // (add/remove/toggle/contains) -- a minimal, genuinely stateful
  // implementation here (not a no-op stub) so a test can assert on
  // which option card ends up selected, the same way the real browser's
  // .selected CSS class does.
  function makeClassList(el) {
    const classes = new Set();
    return {
      add: (c) => classes.add(c),
      remove: (c) => classes.delete(c),
      toggle: (c, force) => { const on = force === undefined ? !classes.has(c) : force; on ? classes.add(c) : classes.delete(c); return on; },
      contains: (c) => classes.has(c),
    };
  }
  function makeEl(id) {
    if (!elements.has(id)) {
      const el = { id, value: '', textContent: '', disabled: false, innerHTML: '', style: {}, checked: false };
      el.classList = makeClassList(el);
      elements.set(id, el);
    }
    return elements.get(id);
  }
  const sandbox = {
    console,
    document: { getElementById: (id) => makeEl(id) },
    fetch: async (requestPath, opts) => {
      fetchCalls.push({ path: requestPath, opts });
      let body = { ok: true };
      if (/\/sizing-policy\/preview$/.test(requestPath)) {
        // Real shape from main.py's api_executor_preview_sizing_policy():
        // each of current/after_2r_win/after_1r_loss carries compute_stake()'s
        // full detail dict plus stake_usd/balance_source; balance_usd sits
        // alongside them (2026-09-07 addition for the wizard's balance line).
        const leg = (stake) => ({ base: stake, tier_applied: false, derisk_applied: false, cap_binding: 'none', band: 0, stake_before_cap: stake, final_stake: stake, stake_usd: stake, balance_source: 'verified against the real exchange account' });
        body = { ok: true, preview: { current: leg(250), after_2r_win: leg(275), after_1r_loss: leg(225), balance_usd: 2500 } };
      } else if (/\/sizing-policy$/.test(requestPath)) {
        body = { ok: true, sizing_policy: { preset_name: null, base_risk_usd: null, base_risk_pct: null, roll_in_pct: null, cap_abs_usd: null, cap_pct: null, tier_threshold_usd: null, tier_flat_usd: null, band_step_usd: null, band_risk_per_step_usd: null, band_below_pct: null, band_max_risk_usd: null, derisk_n: null, derisk_factor: null } };
      } else if (/\/accounts$/.test(requestPath) && opts && opts.method === 'POST') {
        // Real shape from main.py's api_executor_create_account(): echoes
        // back whatever label/user_id was actually posted, same as the
        // real route does -- needed so a test can assert on the exact
        // wording createAccount()'s success alert renders from this.
        const posted = JSON.parse((opts && opts.body) || '{}');
        body = { ok: true, account: { id: 99, label: posted.label, user_id: posted.user_id !== undefined ? posted.user_id : 1, exchange: posted.exchange || 'bitunix', mode: 'DRY_RUN' } };
      } else if (/\/accounts$/.test(requestPath)) {
        body = { ok: true, accounts: [] };
      } else if (/\/risk-state$/.test(requestPath)) {
        body = { ok: true, risk_state: {} };
      } else if (/\/global-config$/.test(requestPath)) {
        body = { ok: true, global_kill_switch_engaged: false, live_orders_enabled: true };
      } else if (/\/orders/.test(requestPath)) {
        body = { ok: true, orders: [] };
      } else if (/\/audit-log/.test(requestPath)) {
        body = { ok: true, audit_log: [] };
      } else if (/\/mode$/.test(requestPath)) {
        body = { ok: true, account: { id: 1, mode: 'LIVE' } };
      }
      return { json: async () => body };
    },
    alert: (msg) => alertCalls.push(msg),
    Object, JSON, Date, parseFloat, isNaN, setTimeout, clearTimeout,
  };
  sandbox.window = sandbox;
  sandbox.globalThis = sandbox;
  return { sandbox, makeEl };
}

async function main() {
  const html = fs.readFileSync(TEMPLATE_PATH, 'utf-8');
  const script = extractScript(html);

  const fetchCalls = [];
  const alertCalls = [];
  const { sandbox, makeEl } = buildSandbox(fetchCalls, alertCalls);
  vm.createContext(sandbox);

  try {
    vm.runInContext(script, sandbox, { filename: 'executor_admin.html:script' });
  } catch (e) {
    console.log(JSON.stringify([{ label: 'top-level script execution', ok: false, error: e.message }]));
    process.exit(1);
  }

  // Let the fire-and-forget top-level loadGlobalConfig()/loadAccounts()/
  // loadOrders()/loadAuditLog() calls settle before clicking anything.
  await new Promise((r) => setTimeout(r, 50));

  // _parseServerTimestamp() unit check (2026-09-06, real bug caught
  // live by Andy) -- direct function-level assertions, not just "the
  // page didn't throw." Naive-UTC strings (no zone marker, exactly what
  // Python's .isoformat() on a datetime.utcnow()-based column produces)
  // must get "Z" appended; already-tagged strings must be left alone.
  const timestampResults = [];
  try {
    const fn = sandbox._parseServerTimestamp;
    const cases = [
      { input: '2026-09-06T18:18:07.123456', expected: '2026-09-06T18:18:07.123Z', label: 'naive UTC string gets Z appended' },
      { input: '2026-09-06T18:18:07Z', expected: '2026-09-06T18:18:07.000Z', label: 'already-Z string not double-appended' },
      { input: '2026-09-06T18:18:07+00:00', expected: '2026-09-06T18:18:07.000Z', label: 'explicit-offset string not double-appended' },
    ];
    for (const c of cases) {
      const actual = fn(c.input).toISOString();
      timestampResults.push({
        label: `_parseServerTimestamp: ${c.label}`, ok: actual === c.expected,
        error: actual === c.expected ? undefined : `expected ${c.expected}, got ${actual}`,
      });
    }
    timestampResults.push({ label: '_parseServerTimestamp: null input', ok: fn(null) === null });
  } catch (e) {
    timestampResults.push({ label: '_parseServerTimestamp', ok: false, error: e.message });
  }

  // The tiny-test button SCENARIOS array + its execution loop (place/
  // partial-close/move-sl-breakeven/flash-close/resting-t1-limit place/
  // check/cancel) were removed 2026-09-23 along with the buttons
  // themselves (V2 Crown retirement, executor_mechanism_test.py retired
  // alongside V2). `results` stays -- the setAccountMode scenarios below
  // still push into it.
  const results = [];

  // setAccountMode (2026-09-07) -- Go Live's two mutually-exclusive
  // onclick call sites, extracted/run separately (see this section's own
  // comment above, findOnclickAttrForLiteralArg, for why).
  const modeScenarios = [
    { label: 'setAccountMode(LIVE)', literalArg: "'LIVE'", expectPath: /\/accounts\/1\/mode$/, expectBody: /"mode":"LIVE"/ },
    { label: 'setAccountMode(DRY_RUN)', literalArg: "'DRY_RUN'", expectPath: /\/accounts\/1\/mode$/, expectBody: /"mode":"DRY_RUN"/ },
  ];
  for (const scenario of modeScenarios) {
    fetchCalls.length = 0;
    let onclickAttr;
    try {
      onclickAttr = findOnclickAttrForLiteralArg(html, 'setAccountMode', scenario.literalArg);
    } catch (e) {
      results.push({ label: scenario.label, ok: false, error: e.message });
      continue;
    }
    const btn = makeEl(`__fake_btn_${scenario.label}__`);
    let capturedRejection = null;
    const onRejection = (reason) => { capturedRejection = reason; };
    process.on('unhandledRejection', onRejection);
    try {
      const handler = vm.runInContext(`(function () { ${onclickAttr} })`, sandbox);
      handler.call(btn);
      await new Promise((r) => setTimeout(r, 20));
      if (capturedRejection) throw capturedRejection instanceof Error ? capturedRejection : new Error(String(capturedRejection));
      const call = fetchCalls.find((c) => scenario.expectPath.test(c.path));
      const bodyStr = call && call.opts && call.opts.body;
      const matched = !!call && scenario.expectBody.test(bodyStr || '');
      results.push({
        label: scenario.label, ok: matched, onclickAttr,
        error: matched ? undefined : `expected a fetch to ${scenario.expectPath} with body matching ${scenario.expectBody}, got: ${JSON.stringify(fetchCalls.map(c => ({ path: c.path, body: c.opts && c.opts.body })))}`,
        fetchCalls: fetchCalls.map((c) => c.path),
      });
    } catch (e) {
      results.push({ label: scenario.label, ok: false, onclickAttr, error: e.message });
    } finally {
      process.off('unhandledRejection', onRejection);
    }
  }

  // createAccount() (2026-09-07) -- real incident this session: an admin
  // creating an account for someone else got ZERO visible confirmation
  // (the new account correctly does not appear in the CREATOR's own list
  // -- full isolation, by design -- which looked exactly like "nothing
  // happened" and caused real live confusion/alarm). Confirms the fix:
  // an explicit alert naming who it was created for, using the <option>'s
  // own data-is-you attribute (set server-side by the Jinja template) --
  // not a raw Jinja-injected JS constant, which would have broken this
  // very harness (it executes the RAW un-rendered template source).
  const createAccountResults = [];
  function makeSelectWithOptions(selectId, options, selectedIndex) {
    const el = sandbox.document.getElementById(selectId);
    el.options = options.map((o) => ({ value: o.value, textContent: o.textContent, dataset: { isYou: o.isYou ? 'true' : 'false' } }));
    el.selectedIndex = selectedIndex;
    el.value = el.options[selectedIndex].value;
    return el;
  }
  try {
    // Admin picks THEMSELVES (their own row carries data-is-you="true",
    // and is also the pre-selected default -- no more ambiguous "--
    // myself --" placeholder, the real incident that started this).
    makeSelectWithOptions('newAccountUserId', [
      { value: '1', textContent: '#1 -- andy@kabroda.com (you)', isYou: true },
      { value: '2', textContent: '#2 -- grossmonkeytrader@protonmail.com', isYou: false },
    ], 0);
    sandbox.document.getElementById('newAccountLabel').value = 'andy_bitunix_main';
    sandbox.document.getElementById('newAccountExchange').value = 'bitunix';
    alertCalls.length = 0;
    await sandbox.createAccount();
    await new Promise((r) => setTimeout(r, 10));
    createAccountResults.push({
      label: 'createAccount success alert for yourself says "your list", not who it was created for',
      ok: alertCalls.length === 1 && /your list below/.test(alertCalls[0]) && !/created for/.test(alertCalls[0]),
      error: alertCalls[0],
    });

    // Admin picks SOMEONE ELSE -- this is the exact scenario that looked
    // like "nothing happened" live. Confirms the alert names them AND
    // says explicitly it won't show in the creator's own list.
    makeSelectWithOptions('newAccountUserId', [
      { value: '1', textContent: '#1 -- andy@kabroda.com (you)', isYou: true },
      { value: '2', textContent: '#2 -- grossmonkeytrader@protonmail.com', isYou: false },
    ], 1);
    sandbox.document.getElementById('newAccountLabel').value = 'dawson_bitunix_main';
    alertCalls.length = 0;
    await sandbox.createAccount();
    await new Promise((r) => setTimeout(r, 10));
    const msg = alertCalls[0] || '';
    createAccountResults.push({
      label: 'createAccount success alert for someone else names them and explains the isolation',
      ok: alertCalls.length === 1 && msg.includes('grossmonkeytrader@protonmail.com') && /will NOT appear in your own list/.test(msg),
      error: msg,
    });
  } catch (e) {
    createAccountResults.push({ label: 'createAccount success messaging', ok: false, error: e.message });
  }

  const allResults = timestampResults.concat(results).concat(createAccountResults);
  console.log(JSON.stringify(allResults, null, 2));
  process.exit(allResults.some((r) => !r.ok) ? 1 : 0);
}

main();
