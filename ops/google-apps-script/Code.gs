/**
 * Scholara operations scheduler for Google Apps Script.
 *
 * What this is. Render's Free plan sleeps a web service after inactivity, so a job schedule that
 * lives inside the web process may not run for hours. This script is the external clock: a
 * time-driven trigger wakes the Scholara backend, asks it to run the maintenance jobs that are due,
 * records the outcome, and alerts the owner when something is wrong. It is genuine operational work
 * (source-link checks, admissions-source monitoring, index consistency, job-queue health), not an
 * artificial heartbeat.
 *
 * What this is NOT. It cannot, and does not claim to, keep a Supabase Free project from ever pausing.
 * If Supabase pauses the project, this script detects the failure and emails the owner - it does not
 * try to bypass the pause or create a replacement database. See docs/ops/SUPABASE_PAUSE_RECOVERY.md.
 *
 * Security. Requests are signed with HMAC-SHA256 over "{timestamp}.{requestId}.{body}". The shared
 * secret lives ONLY in Script Properties (never in this file, never in the repo). The backend holds
 * the same secret in its environment. The secret is never logged.
 *
 * Setup, triggers and failure recovery: see README.md in this folder.
 */

// --------------------------------------------------------------------------- configuration
var TASKS_PER_RUN = [
  'check_source_links',
  'monitor_admissions_sources',
  'reindex_knowledge',
  'process_pending_deletions',
  'campaign_metrics'
];
var WEEKLY_TASKS = TASKS_PER_RUN.concat(['data_quality_digest']);

// Cold starts on Render Free can take 30-60s; give the wake-up generous but bounded room.
var WAKE_TIMEOUT_MS = 60000;
var RUN_TIMEOUT_MS = 120000;
var MAX_WAKE_ATTEMPTS = 3;
var OWNER_EMAIL_KEY = 'OWNER_EMAIL';
var SECRET_KEY = 'SCHOLARA_AUTOMATION_SECRET';
var BASE_URL_KEY = 'SCHOLARA_BASE_URL';
var LAST_ALERT_KEY = 'SCHOLARA_LAST_ALERT';

// --------------------------------------------------------------------------- entry points
/**
 * Installable trigger target: two operational runs per day (~12h apart).
 * Configure with installTriggers() once, by the owner.
 */
function scheduledRun() {
  var lock = LockService.getScriptLock();
  // Never let two executions overlap: a slow backend plus a fast trigger is how duplicate work
  // starts. If the lock is held, skip this pass and let the next one do the work.
  if (!lock.tryLock(5000)) {
    return { status: 'SKIPPED', reason: 'previous run still holding the lock' };
  }
  try {
    return runOnce(TASKS_PER_RUN, 'scheduled');
  } finally {
    lock.releaseLock();
  }
}

/** Weekly comprehensive report (Sunday). Same path, one extra job, emailed summary. */
function weeklyReport() {
  var lock = LockService.getScriptLock();
  if (!lock.tryLock(5000)) {
    return { status: 'SKIPPED', reason: 'previous run still holding the lock' };
  }
  try {
    var result = runOnce(WEEKLY_TASKS, 'weekly');
    notifyOwner_('Scholara weekly operations report', summarize_(result));
    return result;
  } finally {
    lock.releaseLock();
  }
}

/** Manual test entry point: run it from the editor and check the execution log. */
function manualTest() {
  var result = runOnce(TASKS_PER_RUN, 'manual');
  Logger.log(JSON.stringify(result, null, 2));
  return result;
}

// --------------------------------------------------------------------------- core flow
function runOnce(taskList, mode) {
  var cfg = readConfig_();
  var wake = wakeBackend_(cfg.baseUrl);

  if (!wake.ok) {
    // Distinguish "app asleep and came back" from "app unreachable" from "database unavailable".
    handleFailure_(cfg, wake.category, wake.detail, mode);
    return { status: 'FAILED', mode: mode, category: wake.category, detail: wake.detail };
  }

  var requestId = makeRequestId_(mode);
  var body = JSON.stringify({ tasks: taskList, mode: mode, client: 'google-apps-script' });
  var signed = sign_(cfg.secret, requestId, body);

  var resp;
  try {
    resp = UrlFetchApp.fetch(cfg.baseUrl + '/internal/automation/google-run', {
      method: 'post',
      contentType: 'application/json',
      headers: {
        'X-Scholara-Timestamp': signed.timestamp,
        'X-Scholara-Request-Id': requestId,
        'X-Scholara-Signature': signed.signature
      },
      payload: body,
      muteHttpExceptions: true,
      followRedirects: false,
      timeoutSeconds: Math.floor(RUN_TIMEOUT_MS / 1000)
    });
  } catch (e) {
    handleFailure_(cfg, 'FETCH_FAILED', String(e), mode);
    return { status: 'FAILED', mode: mode, category: 'FETCH_FAILED' };
  }

  var code = resp.getResponseCode();
  var text = resp.getContentText();

  if (code === 200) {
    var parsed = safeJson_(text);
    // A 200 with status FAILED still means the backend ran and reported a job failure; separate it
    // from a transport failure so the alert text is honest.
    if (parsed && parsed.status === 'FAILED') {
      handleFailure_(cfg, 'JOB_FAILED', text, mode);
      return { status: 'FAILED', mode: mode, category: 'JOB_FAILED', response: parsed };
    }
    clearAlertMarker_();
    return { status: 'OK', mode: mode, response: parsed };
  }

  var category = categorizeHttp_(code, text);
  handleFailure_(cfg, category, 'HTTP ' + code + ': ' + truncate_(text, 300), mode);
  return { status: 'FAILED', mode: mode, category: category, httpCode: code };
}

/** Wake a sleeping Render instance before the signed call, so the call itself is not the cold start. */
function wakeBackend_(baseUrl) {
  var last = '';
  for (var attempt = 0; attempt < MAX_WAKE_ATTEMPTS; attempt++) {
    try {
      var resp = UrlFetchApp.fetch(baseUrl + '/api/health/ready', {
        method: 'get', muteHttpExceptions: true, followRedirects: false,
        timeoutSeconds: Math.floor(WAKE_TIMEOUT_MS / 1000)
      });
      var code = resp.getResponseCode();
      var text = resp.getContentText();
      if (code === 200) { return { ok: true }; }
      if (code === 503) {
        // The service is up but a dependency is not. The report body names which one.
        var report = safeJson_(text);
        var category = categorize503_(report);
        return { ok: false, category: category, detail: 'readiness 503' };
      }
      last = 'HTTP ' + code;
    } catch (e) {
      last = String(e);
    }
    Utilities.sleep(3000 * (attempt + 1));
  }
  return { ok: false, category: 'BACKEND_UNREACHABLE', detail: last };
}

// --------------------------------------------------------------------------- signing
function sign_(secret, requestId, body) {
  var timestamp = String(Math.floor(new Date().getTime() / 1000));
  var message = timestamp + '.' + requestId + '.' + body;
  var raw = Utilities.computeHmacSha256Signature(message, secret);
  return { timestamp: timestamp, signature: toHex_(raw) };
}

function toHex_(bytes) {
  var out = '';
  for (var i = 0; i < bytes.length; i++) {
    var b = (bytes[i] + 256) % 256;
    out += (b < 16 ? '0' : '') + b.toString(16);
  }
  return out;
}

function makeRequestId_(mode) {
  return mode + '-' + Utilities.getUuid();
}

// --------------------------------------------------------------------------- config & alerts
function readConfig_() {
  var props = PropertiesService.getScriptProperties();
  var baseUrl = (props.getProperty(BASE_URL_KEY) || '').trim().replace(/\/+$/, '');
  var secret = (props.getProperty(SECRET_KEY) || '').trim();
  var owner = (props.getProperty(OWNER_EMAIL_KEY) || '').trim();

  if (!baseUrl || !secret) {
    throw new Error(
      'Missing Script Properties. Set ' + BASE_URL_KEY + ' and ' + SECRET_KEY +
      ' (and ' + OWNER_EMAIL_KEY + '). See ops/google-apps-script/README.md.');
  }
  return { baseUrl: baseUrl, secret: secret, owner: owner };
}

/**
 * Send one alert per distinct failure category per ~6 hours. Repeated identical failures must not
 * turn into a mailbox of duplicates; a *new* category must not be swallowed by the dedupe of an old
 * one.
 */
function handleFailure_(cfg, category, detail, mode) {
  Logger.log('FAILURE [' + category + '] (' + mode + '): ' + truncate_(detail, 500));
  if (!cfg.owner) { return; }
  var key = category + '|' + (new Date().toISOString().slice(0, 10)) + '|' +
            Math.floor(new Date().getHours() / 6);
  var props = PropertiesService.getScriptProperties();
  var last = props.getProperty(LAST_ALERT_KEY) || '';
  if (last === key) { return; }               // already alerted in this window
  props.setProperty(LAST_ALERT_KEY, key);

  var subject = 'Scholara automation alert: ' + category;
  var body = [
    'Timestamp: ' + new Date().toISOString(),
    'Environment: production (scholara-cfch.onrender.com)',
    'Failed component: ' + category,
    'Mode: ' + mode,
    '',
    'Detail:',
    truncate_(detail, 1200),
    '',
    'Recovery:',
    recoveryHint_(category),
    '',
    'Dashboard: open the Scholara admin -> Operations page.',
    'This is an automated message from the Scholara Google Apps Script scheduler.'
  ].join('\n');

  if (MailApp && MailApp.getRemainingDailyQuota() > 1) {
    MailApp.sendEmail(cfg.owner, subject, body);
  }
}

function clearAlertMarker_() {
  PropertiesService.getScriptProperties().deleteProperty(LAST_ALERT_KEY);
}

function notifyOwner_(subject, body) {
  var owner = (PropertiesService.getScriptProperties().getProperty(OWNER_EMAIL_KEY) || '').trim();
  if (owner && MailApp && MailApp.getRemainingDailyQuota() > 1) {
    MailApp.sendEmail(owner, subject, body);
  }
}

function recoveryHint_(category) {
  switch (category) {
    case 'SUPABASE_PAUSED':
      return 'The Supabase project appears paused. Open the Supabase dashboard and resume it, ' +
             'then run manualTest(). Do NOT change DATABASE_URL or create a new project.';
    case 'DATABASE_UNAVAILABLE':
      return 'The database did not answer. Check Supabase status and DATABASE_URL, then retry.';
    case 'BACKEND_UNREACHABLE':
      return 'The backend did not come back after several wake attempts. Check the Render ' +
             'dashboard; the service may be suspended or out of hours.';
    case 'JOB_FAILED':
      return 'The backend ran but a maintenance job reported an error. Check the admin ' +
             'Operations page for the failing job and its category.';
    case 'SIGNATURE_MISMATCH':
      return 'The backend refused the request signature. Re-enter SCHOLARA_AUTOMATION_SECRET in ' +
             'Script Properties so it matches the backend, then run manualTest().';
    default:
      return 'Re-run manualTest() from the Apps Script editor and read the execution log.';
  }
}

function categorizeHttp_(code, text) {
  if (code === 403) {
    if (text.indexOf('BAD_SIGNATURE') >= 0) { return 'SIGNATURE_MISMATCH'; }
    if (text.indexOf('STALE_TIMESTAMP') >= 0) { return 'CLOCK_SKEW'; }
    return 'AUTH_REFUSED';
  }
  if (code === 503) { return 'BACKEND_UNAVAILABLE'; }
  if (code === 429) { return 'RATE_LIMITED'; }
  return 'HTTP_' + code;
}

function categorize503_(report) {
  try {
    if (report && report.checks && report.checks.database && !report.checks.database.ok) {
      // "Database unavailable" and "Supabase paused" look alike from outside; the honest label is
      // the one the recovery differs on, so treat a failed database check as a possible pause and
      // say so in the hint.
      return 'SUPABASE_PAUSED';
    }
  } catch (e) { /* fall through */ }
  return 'DATABASE_UNAVAILABLE';
}

// --------------------------------------------------------------------------- triggers
/**
 * Install the time-driven triggers. Run ONCE from the editor after configuring Script Properties.
 * Times are approximate: Apps Script does not guarantee an exact minute, and the script is built to
 * tolerate that (a late run is still a run; the jobs are idempotent).
 */
function installTriggers() {
  var existing = ScriptApp.getProjectTriggers();
  for (var i = 0; i < existing.length; i++) {
    ScriptApp.deleteTrigger(existing[i]);
  }
  // Two runs per day, roughly 12 hours apart.
  ScriptApp.newTrigger('scheduledRun').timeBased().everyHours(12).create();
  // A weekly comprehensive report, Sunday morning.
  ScriptApp.newTrigger('weeklyReport').timeBased()
    .onWeekDay(ScriptApp.WeekDay.SUNDAY).atHour(6).create();
  Logger.log('Installed 2 triggers (12-hourly run + weekly report).');
}

/** Remove every Scholara trigger (use before deleting the project, or to pause operations). */
function removeTriggers() {
  var existing = ScriptApp.getProjectTriggers();
  for (var i = 0; i < existing.length; i++) {
    ScriptApp.deleteTrigger(existing[i]);
  }
  Logger.log('Removed all triggers.');
}

// --------------------------------------------------------------------------- helpers
function safeJson_(text) {
  try { return JSON.parse(text); } catch (e) { return null; }
}

function truncate_(text, n) {
  text = String(text == null ? '' : text);
  return text.length > n ? text.slice(0, n) + '…' : text;
}

function summarize_(result) {
  var lines = ['Weekly Scholara operations report', 'Time: ' + new Date().toISOString()];
  if (!result || result.status === 'FAILED') {
    lines.push('Result: FAILED (' + (result && result.category) + ')');
    return lines.join('\n');
  }
  var tasks = (result.response && result.response.diagnostic) || {};
  lines.push('Result: ' + result.status);
  lines.push('Tasks: ' + Object.keys(tasks).join(', '));
  for (var name in tasks) {
    if (tasks.hasOwnProperty(name)) {
      lines.push('  - ' + name + ': ' + JSON.stringify(tasks[name]));
    }
  }
  var lastSuccess = result.response && result.response.last_success;
  if (lastSuccess) { lines.push('Last successful run: ' + lastSuccess.completed_at); }
  return lines.join('\n');
}
