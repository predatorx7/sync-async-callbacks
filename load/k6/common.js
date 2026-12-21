// Shared setup for sync.js and async.js: configuration, load shapes, counters
// and the end-of-test summary.
import { Counter } from 'k6/metrics';
import http from 'k6/http';

const SCENARIO = __ENV.SCENARIO || 'steady';

const DEFAULTS = {
  steady: { rate: 20, duration: '30s' },
  ramp: { rate: 40, duration: '60s' },
  spike: { rate: 100, duration: '90s' },
  soak: { rate: 10, duration: '30m' },
};

if (!DEFAULTS[SCENARIO]) {
  throw new Error(`SCENARIO must be one of ${Object.keys(DEFAULTS).join(', ')}; got "${SCENARIO}"`);
}

export const config = {
  scenario: SCENARIO,
  baseUrl: __ENV.BASE_URL || 'http://localhost:8000',
  apiKey: __ENV.API_KEY || 'demo-key-1',
  rate: Number(__ENV.RATE || DEFAULTS[SCENARIO].rate),
  duration: __ENV.DURATION || DEFAULTS[SCENARIO].duration,
  iterations: Number(__ENV.ITERATIONS || 20000),
  callbackUrl: __ENV.CALLBACK_URL || 'http://receiver:9000/cb',
  resultsDir: __ENV.RESULTS_DIR || 'load/results',
};

// Outcome counters. Every request increments exactly one of them.
export const accepted = new Counter('accepted');
export const refused = new Counter('refused');
export const errors = new Counter('errors');

// Only 200 and 202 count as success, so `expected_response:true` on k6's
// built-in metrics selects accepted requests.
http.setResponseCallback(http.expectedStatuses(200, 202));

const RUN_ID = `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 8)}`;

/** Returns a `text` value that no earlier request has used. */
export function uniqueText(vu, iteration) {
  return `${RUN_ID}-${vu}-${iteration}-${Math.random().toString(36).slice(2)}`;
}

/** Returns the request headers shared by both scripts. */
export function headers(extra) {
  return Object.assign(
    { 'Content-Type': 'application/json', Authorization: `Bearer ${config.apiKey}` },
    extra,
  );
}

/** Counts one response as accepted, refused on purpose, or an error. */
export function recordOutcome(res) {
  if (res.status === 200 || res.status === 202) {
    accepted.add(1);
  } else if (res.status === 429 || res.status === 503) {
    refused.add(1);
  } else {
    errors.add(1); // Includes network failures, which have status 0.
  }
}

function toSeconds(text) {
  const units = { ms: 0.001, s: 1, m: 60, h: 3600 };
  const parts = [...text.matchAll(/(\d+(?:\.\d+)?)(ms|s|m|h)/g)];
  if (parts.length === 0) {
    throw new Error(`DURATION must look like 30s, 2m or 1h30m; got "${text}"`);
  }
  return parts.reduce((sum, [, n, unit]) => sum + Number(n) * units[unit], 0);
}

function seconds(n) {
  return `${Math.max(1, Math.round(n))}s`;
}

function stagesFor(scenario, rate, totalSeconds) {
  if (scenario === 'ramp') {
    return [{ target: rate, duration: seconds(totalSeconds) }];
  }
  // spike: 30% low, jump, 30% at full rate, drop, low for the rest.
  const low = Math.max(1, Math.round(rate / 10));
  const quiet = totalSeconds * 0.3;
  return [
    { target: low, duration: seconds(quiet) },
    { target: rate, duration: '1s' },
    { target: rate, duration: seconds(totalSeconds * 0.3) },
    { target: low, duration: '1s' },
    { target: low, duration: seconds(totalSeconds - quiet * 2 - 2) },
  ];
}

/**
 * Builds k6 `options`. Arrival-rate executors start iterations on a timetable,
 * so a slow response does not slow the arrival rate. If `maxVUs` runs out, k6
 * reports `dropped_iterations` instead of sending fewer requests quietly.
 */
export function buildOptions(endpoint) {
  const { scenario, rate, duration } = config;
  const common = {
    timeUnit: '1s',
    preAllocatedVUs: Math.max(20, rate * 2),
    maxVUs: Number(__ENV.MAX_VUS || Math.max(200, rate * 30)),
  };
  const executor =
    scenario === 'steady' || scenario === 'soak'
      ? { executor: 'constant-arrival-rate', rate, duration, ...common }
      : {
          executor: 'ramping-arrival-rate',
          startRate: scenario === 'ramp' ? 0 : Math.max(1, Math.round(rate / 10)),
          stages: stagesFor(scenario, rate, toSeconds(duration)),
          ...common,
        };
  return {
    scenarios: { [endpoint]: executor },
    summaryTrendStats: ['avg', 'min', 'med', 'p(50)', 'p(95)', 'p(99)', 'max'],
    // These thresholds never fail. They make k6 report the sub-metrics the
    // report reads: latency of accepted requests for this endpoint.
    thresholds: {
      [`http_req_duration{endpoint:${endpoint},expected_response:true}`]: ['max>=0'],
      [`http_req_duration{endpoint:${endpoint}}`]: ['max>=0'],
    },
  };
}

function metricLine(name, metric) {
  const v = metric.values;
  if (v.count !== undefined && v.avg === undefined) {
    return `  ${name.padEnd(28)} ${v.count}`;
  }
  const f = (x) => (x === undefined ? '-' : x.toFixed(1));
  return (
    `  ${name.padEnd(28)} avg=${f(v.avg)} p50=${f(v['p(50)'])} ` +
    `p95=${f(v['p(95)'])} p99=${f(v['p(99)'])} max=${f(v.max)}`
  );
}

/** Writes the full summary as JSON and prints the main metrics as text. */
export function summaryFor(endpoint, data) {
  const wanted = [
    'accepted',
    'refused',
    'errors',
    'dropped_iterations',
    `http_req_duration{endpoint:${endpoint},expected_response:true}`,
    `http_req_duration{endpoint:${endpoint}}`,
  ];
  const lines = [`\n${endpoint} load test (${config.scenario}, rate ${config.rate}/s, ${config.duration})`];
  for (const name of wanted) {
    if (data.metrics[name]) lines.push(metricLine(name, data.metrics[name]));
  }
  return {
    [`${config.resultsDir}/k6-${endpoint}.json`]: JSON.stringify(data, null, 2),
    stdout: `${lines.join('\n')}\n\nFull summary: ${config.resultsDir}/k6-${endpoint}.json\n`,
  };
}
