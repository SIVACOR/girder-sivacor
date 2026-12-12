import '../stylesheets/jobDetails.styl';

const { wrap } = girder.utilities.PluginUtils;
const { formatDate, DATE_SECOND } = girder.misc;
const { _ } = girder;
// Loaded before this bundle: Girder hands plugin scripts over in dependency
// order, and this plugin loads `jobs` itself.
const JobDetailsWidget = girder.plugins.jobs.views.JobDetailsWidget;

function field(label, value) {
    return `
        <div class="g-field-container">
            <div class="g-job-info-key inline">${_.escape(label)}:</div>
            <div class="g-job-info-value inline">${value}</div>
        </div>`;
}

function code(value) {
    return `<code>${_.escape(value)}</code>`;
}

/**
 * `meta.sivacorFailure`, laid out as the traceback it was taken from.
 *
 * The jobs plugin does print `meta`, but as one JSON dump in which every frame
 * is a single escaped string -- readable by nobody. See girder-sivacor#143.
 */
function failureHtml(failure) {
    const rows = [];
    if (failure.type) {
        rows.push(field('Exception', code(failure.type)));
    }
    if (failure.code) {
        rows.push(field('Failure code',
            code(failure.code) + (failure.detail ? ` ${code(failure.detail)}` : '')));
    }
    if (failure.step) {
        rows.push(field('Step', code(failure.step)));
    }
    // Only platform exceptions keep theirs (telemetry.sanitize_failure); for
    // anything else the absence is deliberate and should read that way.
    rows.push(field('Message', failure.message
        ? _.escape(failure.message)
        : '<em class="g-sivacor-muted">not kept for this exception type</em>'));

    let frames = '';
    if (failure.frames && failure.frames.length) {
        const last = failure.type
            ? failure.type + (failure.message ? `: ${failure.message}` : '')
            : '';
        frames = `
            <div class="g-job-info-key">Traceback:</div>
            <pre class="g-monospace-viewer">${_.escape(
        'Traceback (most recent call last):\n' + failure.frames.join('') + last
    )}</pre>`;
    }
    return `
        <div class="g-sivacor-job-panel g-sivacor-job-failure">
            <h4>Failure</h4>
            ${rows.join('')}
            ${frames}
        </div>`;
}

/**
 * `meta.sivacorRedacted`: on a chain job whose submission has been deleted,
 * this block is what remains of the document.
 */
function redactedHtml(redacted) {
    const rows = [
        field('Redacted', _.escape(formatDate(redacted.at, DATE_SECOND))),
        field('Chain', code(redacted.chain)),
        field('User pseudonym', code(redacted.user))
    ];
    if (redacted.stage) {
        const stage = redacted.stage;
        rows.push(field('Stage image',
            code(`${stage.image_name}:${stage.image_tag}`) +
            (stage.network_isolation ? ' (network isolated)' : '')));
    }
    let narration = '';
    if (redacted.narration) {
        // A non-zero count is expected on a failed step -- the headline's
        // exception is dropped on purpose and kept above instead -- so this is
        // stated, not alarmed. See girder-sivacor's CLAUDE.md on narration.
        const dropped = redacted.narration_dropped
            ? ` <span class="g-sivacor-muted">(${_.escape(redacted.narration_dropped)} ` +
              'line(s) without a template were dropped)</span>'
            : '';
        narration = `
            <div class="g-job-info-key">Platform narration:${dropped}</div>
            <pre class="g-monospace-viewer">${_.escape(redacted.narration.join('\n'))}</pre>`;
    }
    return `
        <div class="g-sivacor-job-panel g-sivacor-job-redacted">
            <h4>Redacted chain step</h4>
            <p class="g-sivacor-muted">
                The submission this step belonged to was deleted. Its log,
                arguments and owner were removed; this is what was kept.
            </p>
            ${rows.join('')}
            ${narration}
        </div>`;
}

wrap(JobDetailsWidget, 'render', function (render) {
    render.call(this);

    const meta = this.job.get('meta') || {};
    const html = (meta.sivacorFailure ? failureHtml(meta.sivacorFailure) : '') +
        (meta.sivacorRedacted ? redactedHtml(meta.sivacorRedacted) : '');
    if (html) {
        // Below the job's own fields and above the log, which is where an
        // operator reads down to looking for why it failed.
        this.$('.g-field-container').last().after(html);
    }
    return this;
});
