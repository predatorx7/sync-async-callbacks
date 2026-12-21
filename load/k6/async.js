// Open-model load against POST /async. See load/README.md for the env vars.
import http from 'k6/http';
import exec from 'k6/execution';
import { config, buildOptions, headers, uniqueText, recordOutcome, summaryFor } from './common.js';

export const options = buildOptions('async');

export default function () {
  const body = JSON.stringify({
    text: uniqueText(exec.vu.idInTest, exec.scenario.iterationInTest),
    salt: 'load-salt',
    iterations: config.iterations,
    callback_url: config.callbackUrl,
  });
  const res = http.post(`${config.baseUrl}/async`, body, {
    headers: headers(),
    tags: { endpoint: 'async' },
  });
  recordOutcome(res);
}

export function handleSummary(data) {
  return summaryFor('async', data);
}
