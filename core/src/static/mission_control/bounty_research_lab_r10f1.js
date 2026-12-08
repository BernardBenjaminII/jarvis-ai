/* JARVIS R10F1 — read-only WordPress research lab snapshot.
 * This view cannot start containers, execute experiments, or elevate privileges.
 * It intentionally does not store or request bounty credentials.
 */
(() => {
  'use strict';

  const API = '/api/bounty-agent/research-lab/status';
  const CAPTURE = '/mnt/jarvis_runtime/venvs/kali/bin/python -m core.bounty_catalog.research_lab_status_r10f1 capture';
  const LABELS = {
    zephyrus_host: 'Correct Zephyrus host',
    wordpress_running: 'WordPress container running',
    database_healthy: 'Database healthy',
    network_internal: 'Docker network internal',
    network_bridge: 'Dedicated bridge network',
    no_published_ports: 'No published container ports',
    no_automatic_restart: 'Automatic restart disabled',
    firewall_drop_rule: 'Bridge-specific firewall drop rule',
    wordpress_rest_http_200: 'WordPress REST API responded 200',
    jarvis_health_http_200: 'JARVIS health responded 200'
  };

  const css = `
    .jba-r10f1 { margin: 14px 0; padding: 14px; border: 1px solid rgba(127,140,150,.4); border-radius: 10px; }
    .jba-r10f1-head { display:flex; flex-wrap:wrap; gap:10px; align-items:center; justify-content:space-between; }
    .jba-r10f1 h2 { margin:0; font-size:1.04rem; }
    .jba-r10f1 button { padding:5px 12px; cursor:pointer; }
    .jba-r10f1-state { margin:10px 0 4px; font-weight:600; }
    .jba-r10f1-meta { font-size:.86rem; opacity:.83; margin:4px 0; }
    .jba-r10f1 pre { white-space:pre-wrap; overflow-wrap:anywhere; padding:7px; background:rgba(127,140,150,.1); border-radius:6px; }
    .jba-r10f1-list { display:grid; grid-template-columns:repeat(auto-fit,minmax(210px,1fr)); gap:5px; list-style:none; padding:0; margin:8px 0; font-size:.86rem; }
    .jba-r10f1-good { color:#229978; }
    .jba-r10f1-bad { color:#be573d; }
  `;

  function text(parent, tag, className, value) {
    const el = document.createElement(tag);
    if (className) el.className = className;
    el.textContent = value;
    parent.appendChild(el);
    return el;
  }

  function render(panel, data) {
    const output = panel.querySelector('.jba-r10f1-output');
    output.replaceChildren();
    const state = data.state || 'unknown';
    const good = data.ready_for_local_research === true;
    const display = {
      ready_snapshot: 'All structural checks passed at last capture (historical snapshot)',
      not_ready_snapshot: 'At least one check failed at last capture',
      stale: 'Snapshot expired — recapture from Zephyrus',
      invalid_snapshot: 'Invalid status snapshot — recapture from Zephyrus',
      not_captured: 'No laboratory snapshot captured yet'
    };
    const heading = text(output, 'p', 'jba-r10f1-state ' + (good ? 'jba-r10f1-good' : 'jba-r10f1-bad'), display[state] || state);
    heading.setAttribute('role','status');
    if (data.captured_at) {
      const age = Number.isFinite(data.age_seconds) ? `${data.age_seconds}s old` : 'age unknown';
      text(output, 'p', 'jba-r10f1-meta', `Last captured: ${data.captured_at} (${age})`);
    }
    if (data.lab_url_at_capture) {
      text(output, 'p', 'jba-r10f1-meta', `WordPress URL at capture: ${data.lab_url_at_capture}`);
    }
    const checks = data.checks || {};
    const keys = Object.keys(LABELS).filter(k => Object.prototype.hasOwnProperty.call(checks, k));
    if (keys.length) {
      const details = document.createElement('details');
      text(details, 'summary', '', `Structural checks (${keys.filter(k => checks[k] === true).length}/${keys.length})`);
      const list = document.createElement('ul');
      list.className = 'jba-r10f1-list';
      for (const key of keys) {
        text(list, 'li', checks[key] === true ? 'jba-r10f1-good' : 'jba-r10f1-bad', `${checks[key] === true ? 'PASS' : 'FAIL'}: ${LABELS[key]}`);
      }
      details.appendChild(list);
      output.appendChild(details);
    }
    text(output, 'p', 'jba-r10f1-meta', 'Local owned lab only. No external-target testing permission. Status is a manual snapshot, not continuous monitoring.');
    text(output, 'p', 'jba-r10f1-meta', 'Update in a Zephyrus terminal with:');
    text(output, 'pre', '', CAPTURE);
  }

  async function refresh(panel) {
    const button = panel.querySelector('button');
    const output = panel.querySelector('.jba-r10f1-output');
    button.disabled = true;
    try {
      const response = await fetch(API, { credentials: 'same-origin', cache: 'no-store', headers: { Accept: 'application/json' } });
      if (!response.ok) {
        throw new Error(response.status === 503
          ? 'Bounty API authentication is not configured (503).'
          : response.status === 401
            ? 'Bounty authentication required (401).'
            : `Lab status request failed (HTTP ${response.status}).`);
      }
      const data = await response.json();
      render(panel, data);
    } catch (error) {
      output.replaceChildren();
      text(output, 'p', 'jba-r10f1-bad', error instanceof Error ? error.message : 'Failed to load status');
      text(output, 'p', 'jba-r10f1-meta', 'No commands were executed. Existing lab state was not changed.');
    } finally {
      button.disabled = false;
    }
  }

  function mount() {
    const host = document.querySelector('.jarvis-bounty-agent');
    if (!host || host.querySelector('#jba-r10f1-lab')) return;
    if (!document.getElementById('jba-r10f1-style')) {
      const style = document.createElement('style');
      style.id = 'jba-r10f1-style';
      style.textContent = css;
      document.head.appendChild(style);
    }
    const panel = document.createElement('section');
    panel.id = 'jba-r10f1-lab';
    panel.className = 'jba-r10f1';
    const heading = document.createElement('div');
    heading.className = 'jba-r10f1-head';
    text(heading, 'h2', '', 'WordPress Research Lab — Read-only Status');
    const button = text(heading, 'button', '', 'Refresh snapshot');
    button.type = 'button';
    panel.appendChild(heading);
    const output = document.createElement('div');
    output.className = 'jba-r10f1-output';
    output.setAttribute('aria-live', 'polite');
    panel.appendChild(output);
    const after = host.querySelector('.jba-header');
    if (after) after.insertAdjacentElement('afterend', panel);
    else host.prepend(panel);
    button.addEventListener('click', () => refresh(panel));
    refresh(panel);
  }

  function start() {
    mount();
    const observer = new MutationObserver(mount);
    observer.observe(document.body, { childList: true, subtree: true });
  }
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', start, { once: true });
  } else {
    start();
  }
})();
