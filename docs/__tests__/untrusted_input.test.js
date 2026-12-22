/**
 * @jest-environment jsdom
 */

/**
 * Diagnostics files are attached to public issues and opened here by someone
 * else, so nothing in them may reach the page as markup.
 */

const fs = require('fs');
const path = require('path');

const PAGE = path.join(__dirname, '..', 'analyzer', 'index.html');
const SOURCE = path.join(__dirname, '..', 'analyzer', 'analyzer.js');
const PAYLOAD = '<img src=x onerror=alert(1)>';

test('markup in a diagnostics file is shown as text', () => {
  const markup = fs
    .readFileSync(PAGE, 'utf8')
    .replace(/<script\b[^>]*src=["']https?:[^"']*["'][^>]*><\/script>/g, '')
    .replace('<script src="analyzer.js"></script>',
      () => `<script>${fs.readFileSync(SOURCE, 'utf8')}</script>`);
  document.open();
  document.write(markup);
  document.close();
  window.Chart = function () { return { destroy() {}, update() {} }; };
  HTMLCanvasElement.prototype.getContext = () => ({});

  window.parseAndLoad(JSON.stringify({
    battery_config: { capacity_kwh: 10 },
    optimization: {
      control_mode: PAYLOAD,
      failure_reason: PAYLOAD,
      battery_state: { mode: PAYLOAD },
      battery_calibration: { [PAYLOAD]: { charge: { samples: 1, last_result: PAYLOAD } } },
      optimizer_run_log: [{ control_mode: PAYLOAD, dp_mode: PAYLOAD }],
      setpoint_log: [{ mode: PAYLOAD, timestamp: PAYLOAD }],
    },
    entities: [{ entity_id: PAYLOAD, state: PAYLOAD, attributes: { [PAYLOAD]: PAYLOAD } }],
  }));

  expect(document.getElementById('parse-error').textContent).toBe('');
  expect(document.querySelector('img')).toBeNull();
  expect(document.getElementById('entities-table').textContent).toContain(PAYLOAD);
});
