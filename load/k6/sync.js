// Open-model load against POST /sync. See load/README.md for the env vars.
import http from 'k6/http';
import exec from 'k6/execution';
import { config, buildOptions, headers, uniqueText, recordOutcome, summaryFor } from './common.js';

export const options = buildOptions('sync');

export default function () {
  const body = JSON.stringify({
    text: uniqueText(exec.vu.idInTest, exec.scenario.iterationInTest),
    salt: 'load-salt',
    iterations: config.iterations,
  });
  const res = http.post(`${config.baseUrl}/sync`, body, {
    headers: headers(),
    tags: { endpoint: 'sync' },
  });
  recordOutcome(res);
}

export function handleSummary(data) {
  return summaryFor('sync', data);
}
