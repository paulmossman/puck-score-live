const socket = io();
let youtubeChannels = [];
let latestState = {};
let previewHls = null;
let previewHlsRetryTimer = null;
const previewHlsRetryMs = 3000;
let relayMetricSamples = [];
// The main FFmpeg's CPU % per second of video (from the CPU metrics, every 10 s),
// and the server's thresholds for colouring it.
let cpuCostSamples = [];
let cpuCostThresholds = { marginal: 220, bad: 250 };
const cpuCostColors = { good: '#2e7d32', marginal: '#d9a400', bad: '#c62828' };
let relayHealthSamples = [];
// Where the chart last drew the stream health row, in the canvas's CSS pixels.
let healthRowArea = null;
const healthLabels = {
    good: 'Good',
    ok: 'OK',
    bad: 'Bad',
    noData: 'Health data unavailable'
};
const youtubeCreatePendingKey = 'youtube-create-pending';
const relayMetricsPollIntervalMs = 5000;
const metricsTicksPerYouTubeStatusPoll = 6;
const relayMetricsWindowStorageKey = 'relay-metrics-window-minutes';
const previewModeStorageKey = 'preview-mode';
const previewHostStorageKey = 'webrtc-preview-host';
const toggleBufferMs = Number(document.body.dataset.toggleBufferMs);
let relayMetricsWindowMinutes = 15;

function webrtcPreviewUrl() {
    const selectedHost = document.getElementById('preview-host-select').value;
    const previewHost = selectedHost === 'page' ? window.location.hostname : selectedHost;
    const query = new URLSearchParams({
        controls: 'yes',
        muted: 'yes',
        autoplay: 'yes',
        playsinline: 'yes'
    });
    return `${window.location.protocol}//${previewHost}:8889/internal/puck-score-livestream/preview/?${query.toString()}`;
}

function hlsPreviewUrl() {
    return `${window.location.protocol}//${window.location.hostname}:8888/internal/puck-score-livestream/preview_hls/index.m3u8`;
}

function previewMode() {
    const selected = document.querySelector('input[name="preview-mode"]:checked');
    return selected ? selected.value : 'webrtc';
}

function teardownHlsPreview() {
    const previewVideo = document.getElementById('preview-video');
    window.clearTimeout(previewHlsRetryTimer);
    previewHlsRetryTimer = null;
    if (previewHls) {
        previewHls.destroy();
        previewHls = null;
    }
    previewVideo.pause();
    previewVideo.removeAttribute('src');
    previewVideo.load();
}

function initializeHlsPreview() {
    const previewVideo = document.getElementById('preview-video');
    const sourceUrl = hlsPreviewUrl();

    teardownHlsPreview();

    if (window.Hls && window.Hls.isSupported()) {
        const hls = new window.Hls();
        previewHls = hls;
        // The HLS stream goes away for a few seconds whenever the encoder
        // restarts (a new resolution or bitrate, or the phone reconnecting),
        // and hls.js gives up on a fatal error. Start again until it's back.
        hls.on(window.Hls.Events.ERROR, (event, data) => {
            if (!data.fatal || previewHls !== hls || previewHlsRetryTimer) {
                return;
            }
            previewHlsRetryTimer = window.setTimeout(() => {
                previewHlsRetryTimer = null;
                if (previewHls === hls && previewMode() === 'hls') {
                    initializeHlsPreview();
                }
            }, previewHlsRetryMs);
        });
        hls.loadSource(sourceUrl);
        hls.attachMedia(previewVideo);
        return;
    }

    previewVideo.src = sourceUrl;
}

function applyPreviewSource() {
    const previewFrame = document.getElementById('preview-frame');
    const previewVideo = document.getElementById('preview-video');
    const mode = previewMode();

    if (mode === 'hls') {
        previewFrame.src = 'about:blank';
        previewFrame.classList.add('is-hidden');
        previewVideo.classList.remove('is-hidden');
        initializeHlsPreview();
    } else {
        teardownHlsPreview();
        previewVideo.classList.add('is-hidden');
        previewFrame.classList.remove('is-hidden');
        previewFrame.src = webrtcPreviewUrl();
    }
}

function setPreviewVisibility(showVideo) {
    const mode = previewMode();
    document.getElementById('preview-host-group').classList.toggle('is-hidden', mode !== 'webrtc');
    document.getElementById('preview-frame').classList.toggle('is-hidden', !showVideo || mode !== 'webrtc');
    document.getElementById('preview-video').classList.toggle('is-hidden', !showVideo || mode !== 'hls');
    document.getElementById('overlay-mock').classList.toggle('is-hidden', showVideo);
    if (!showVideo) {
        refreshOverlayPreview();
    }
}

function updatePreviewAudioWarning(state) {
    const warning = document.getElementById('preview-audio-warning');
    if (!warning) {
        return;
    }

    const shouldWarn = Boolean(state.incoming_stream_ready) && !Boolean(state.incoming_audio_active);
    warning.classList.toggle('is-hidden', !shouldWarn);
}

function initializePreviewPlayer() {
    const previewFrame = document.getElementById('preview-frame');
    if (!previewFrame) {
        return;
    }

    initializePreviewHostOptions();

    const savedMode = window.localStorage.getItem(previewModeStorageKey);
    const selectedMode = savedMode === 'hls' ? 'hls' : 'webrtc';
    const selectedRadio = document.querySelector(`input[name="preview-mode"][value="${selectedMode}"]`);
    if (selectedRadio) {
        selectedRadio.checked = true;
    }

    applyPreviewSource();
    setPreviewVisibility(document.getElementById('show-video').checked);
}

function initializePreviewHostOptions() {
    const previewFrame = document.getElementById('preview-frame');
    const hostSelect = document.getElementById('preview-host-select');
    const pageHostOption = document.createElement('option');
    pageHostOption.value = 'page';
    pageHostOption.textContent = `${window.location.hostname} (can fail under VPN)`;
    hostSelect.append(pageHostOption);

    const additionalHosts = previewFrame.dataset.webrtcAdditionalHosts
        .split(',')
        .map((host) => host.trim())
        .filter((host, index, hosts) => host && hosts.indexOf(host) === index);
    additionalHosts.forEach((host) => {
        const option = document.createElement('option');
        option.value = host;
        option.textContent = host;
        hostSelect.append(option);
    });

    const savedHost = window.localStorage.getItem(previewHostStorageKey);
    hostSelect.value = [...hostSelect.options].some((option) => option.value === savedHost)
        ? savedHost
        : 'page';
    hostSelect.addEventListener('change', handlePreviewHostChange);
}

function handlePreviewHostChange(event) {
    window.localStorage.setItem(previewHostStorageKey, event.target.value);
    if (previewMode() === 'webrtc') {
        document.getElementById('preview-frame').src = webrtcPreviewUrl();
    }
}

function handlePreviewModeChange(event) {
    window.localStorage.setItem(previewModeStorageKey, event.target.value);
    applyPreviewSource();
    setPreviewVisibility(document.getElementById('show-video').checked);
}

function setYoutubeStatus(title, detail) {
    document.getElementById('youtube-status').textContent = title;
    const detailElement = document.getElementById('youtube-detail');
    detailElement.dataset.statusText = detail;
    delete detailElement.dataset.broadcastUrl;
    delete detailElement.dataset.broadcastText;
    renderYouTubeDetail();
}

function setYouTubeLiveMeta(text = '') {
    document.getElementById('youtube-detail').dataset.liveMeta = text;
    renderYouTubeDetail();
}

function renderYouTubeDetail() {
    const detail = document.getElementById('youtube-detail');
    const primaryText = detail.dataset.broadcastText || detail.dataset.statusText || '';
    const liveMeta = detail.dataset.liveMeta || '';
    detail.textContent = [primaryText, liveMeta].filter(Boolean).join(' · ');

    if (detail.dataset.broadcastUrl) {
        detail.href = detail.dataset.broadcastUrl;
        detail.classList.add('youtube-link');
    } else {
        detail.removeAttribute('href');
        detail.classList.remove('youtube-link');
    }
}

function setYouTubeStreamHealth(text = '') {
    const health = document.getElementById('youtube-stream-health');
    const hasText = Boolean(text);
    health.textContent = text;
    health.classList.toggle('is-hidden', !hasText);
}

function formatViewerCount(viewers) {
    if (typeof viewers !== 'number' || Number.isNaN(viewers)) {
        return '';
    }
    return `${new Intl.NumberFormat().format(viewers)} live viewer${viewers === 1 ? '' : 's'}`;
}

function youtubeLiveMetaText(activeDestination) {
    if (!activeDestination) {
        return '';
    }

    const liveStatus = activeDestination.life_cycle_status || activeDestination.broadcast_status || '';
    const viewerCountText = formatViewerCount(activeDestination.concurrent_viewers);
    if (liveStatus === 'live') {
        return viewerCountText ? `Live now · ${viewerCountText}` : 'Live now';
    }
    if (liveStatus === 'testing' || liveStatus === 'testStarting') {
        return 'YouTube preview/test mode';
    }
    if (liveStatus === 'liveStarting') {
        return 'Starting on YouTube';
    }
    if (liveStatus === 'ready' || liveStatus === 'created') {
        return 'Created on YouTube, waiting to go live';
    }
    if (liveStatus === 'complete') {
        return 'YouTube stream ended';
    }
    return liveStatus ? `YouTube status: ${liveStatus}` : '';
}

function youtubeStreamHealthText(activeDestination) {
    const streamStatus = activeDestination && activeDestination.stream_status;
    if (!streamStatus) {
        return '';
    }

    const inputStatusLabels = {
        active: 'Receiving data',
        created: 'Created',
        error: 'Error',
        inactive: 'Not receiving data',
        ready: 'Ready'
    };
    const healthStatus = streamStatus.healthStatus || {};
    const details = [];
    if (streamStatus.streamStatus) {
        details.push(`Input: ${inputStatusLabels[streamStatus.streamStatus] || streamStatus.streamStatus}`);
    }
    if (healthStatus.status) {
        details.push(`Overall stream health: ${healthLabels[healthStatus.status] || healthStatus.status}`);
    }
    const updatedAtSeconds = Number(healthStatus.lastUpdateTimeSeconds);
    const youtubeUpdatedAt = Number.isFinite(updatedAtSeconds) && updatedAtSeconds > 0
        ? new Date(updatedAtSeconds * 1000)
        : null;
    // Only YouTube's own time for its health data; the time it was fetched says nothing.
    if (youtubeUpdatedAt && !Number.isNaN(youtubeUpdatedAt.getTime())) {
        const formattedUpdatedAt = new Intl.DateTimeFormat(undefined, {
            timeStyle: 'medium'
        }).format(youtubeUpdatedAt);
        details.push(`Health updated: ${formattedUpdatedAt}`);
    }

    details.push(...healthIssueTexts(healthStatus.configurationIssues));

    return details.join('\n');
}

function healthIssueTexts(issues) {
    // YouTube's messages, such as "warning: ...". It can list the same one
    // more than once, so each is only shown once.
    const texts = (Array.isArray(issues) ? issues : [])
        .filter((issue) => issue.description || issue.reason)
        .map((issue) => `${issue.severity ? `${issue.severity}: ` : ''}${issue.description || issue.reason}`);
    return [...new Set(texts)];
}

function healthSampleAt(x) {
    // The health sample to describe at x. Where samples are so close that they
    // can't be pointed at separately, one that isn't good comes first.
    const { left, width, start, seconds } = healthRowArea;
    const near = relayHealthSamples
        .filter((sample) => sample.timestamp >= start && sample.timestamp <= start + seconds)
        .map((sample) => ({
            sample,
            distance: Math.abs(left + ((sample.timestamp - start) / seconds * width) - x)
        }))
        .filter(({ distance }) => distance <= 10)
        .sort((a, b) => a.distance - b.distance);
    const problem = near.find(({ sample, distance }) => distance <= 3 && sample.status !== 'good');
    const match = problem || near[0];
    return match ? match.sample : null;
}

function showHealthTooltip(event) {
    const tooltip = document.getElementById('health-tooltip');
    if (!tooltip) {
        return;
    }
    const canvas = document.getElementById('relay-metrics-chart');
    // The pointer's position is scaled by the body's CSS zoom; the chart's isn't.
    const bounds = canvas.getBoundingClientRect();
    const scale = canvas.clientWidth / bounds.width;
    const x = (event.clientX - bounds.left) * scale;
    const y = (event.clientY - bounds.top) * scale;
    const sample = healthRowArea && Math.abs(y - healthRowArea.y) <= 12 ? healthSampleAt(x) : null;
    tooltip.hidden = !sample;
    if (!sample) {
        return;
    }
    const time = new Intl.DateTimeFormat(undefined, { timeStyle: 'medium' }).format(new Date(sample.timestamp * 1000));
    tooltip.textContent = [
        `${time} \u2013 ${healthLabels[sample.status] || sample.status}`,
        ...healthIssueTexts(sample.issues)
    ].join('\n');
    // At the left first, so its width isn't squeezed by the edge when measured.
    tooltip.style.left = '0px';
    tooltip.style.left = `${Math.max(0, Math.min(canvas.clientWidth - tooltip.offsetWidth, x - (tooltip.offsetWidth / 2)))}px`;
    tooltip.style.top = `${healthRowArea.y + 14}px`;
}

function hideHealthTooltip() {
    const tooltip = document.getElementById('health-tooltip');
    if (tooltip) {
        tooltip.hidden = true;
    }
}

function drawRelayMetricsChart(samples) {
    const canvas = document.getElementById('relay-metrics-chart');
    // Draw in the canvas's CSS size. getBoundingClientRect() is reduced by the
    // body's CSS zoom, so it is only used to keep the backing store sharp.
    const width = canvas.clientWidth;
    const height = canvas.clientHeight;
    // Drawn whenever the app runs: the relay's samples are only there while
    // streaming to YouTube, the CPU samples always.
    const latestTimestamp = Math.max(
        samples.length ? samples[samples.length - 1].timestamp : 0,
        cpuCostSamples.length ? cpuCostSamples[cpuCostSamples.length - 1].timestamp : 0
    );
    if (!width || !latestTimestamp) {
        return;
    }
    // The latest output figure only while the relay is sending now, not one
    // left from before a restart.
    const relayIsCurrent = (sample) => Date.now() / 1000 - sample.timestamp < relayCurrentSeconds;
    const latestRelaySample = samples.length && relayIsCurrent(samples[samples.length - 1])
        ? samples[samples.length - 1] : {};

    const sampleTimeText = new Intl.DateTimeFormat(undefined, {
        timeStyle: 'medium'
    }).format(new Date(latestTimestamp * 1000));
    document.getElementById('relay-metrics-sample-time').textContent = sampleTimeText;

    const pixelRatio = (window.devicePixelRatio || 1) * (canvas.getBoundingClientRect().width / width);
    canvas.width = Math.round(width * pixelRatio);
    canvas.height = Math.round(height * pixelRatio);
    const context = canvas.getContext('2d');
    context.setTransform(pixelRatio, 0, 0, pixelRatio, 0, 0);
    context.clearRect(0, 0, width, height);

    const left = 8;
    const windowEnd = Date.now() / 1000;
    const windowSeconds = relayMetricsWindowMinutes * 60;
    const windowStart = windowEnd - windowSeconds;
    const healthSymbols = { good: '✅', ok: '⚠️', bad: '🔻', noData: '❓' };
    const lanes = [
        {
            key: 'send_mbps',
            title: 'Output:',
            latestValue: typeof latestRelaySample.send_mbps === 'number'
                ? `${latestRelaySample.send_mbps.toFixed(2)} Mbps`
                : 'n/a',
            color: '#c45132',
            top: 12,
            height: 56,
            maximum: Math.max(1, Math.ceil(Math.max(0, ...samples.map((sample) => sample.send_mbps || 0)) * 2) / 2)
        },
        relayRateLane(samples, 122),
        cpuCostLane(194)
    ];
    const healthRowTop = 84;
    const thermalRowTop = 266;

    // The axis numbers go just right of the plot, in a margin as wide as the widest.
    const axisLabelGap = 4;
    const axisLabel = (lane, value) => value.toFixed(lane.maximum < 2 ? 1 : 0);
    const axisValuesFor = (lane) => {
        const minimum = lane.minimum || 0;
        return [minimum, (minimum + lane.maximum) / 2, lane.maximum];
    };
    context.font = '700 11px "Avenir Next", "Helvetica Neue", sans-serif';
    const axisLabelWidth = Math.max(...lanes.flatMap((lane) => (
        axisValuesFor(lane).map((value) => context.measureText(axisLabel(lane, value)).width)
    )));
    const right = width - Math.ceil(axisLabelWidth) - axisLabelGap - 1;
    const chartWidth = Math.max(1, right - left);
    document.getElementById('relay-metrics-sample-time').style.right = `${width - right}px`;

    context.font = '700 11px "Avenir Next", "Helvetica Neue", sans-serif';
    context.lineWidth = 1;
    // A row of icons, one per sample, under a title: for values with only a few states.
    const drawIconRow = (title, top, rowSamples, symbolFor) => {
        context.font = '700 11px "Avenir Next", "Helvetica Neue", sans-serif';
        context.textAlign = 'start';
        context.fillStyle = '#000';
        context.fillText(title, 0, top + 8);
        const lineY = top + 24;
        context.strokeStyle = 'rgba(31, 26, 23, 0.14)';
        context.beginPath();
        context.moveTo(left, lineY);
        context.lineTo(right, lineY);
        context.stroke();
        const visible = rowSamples.filter((sample) => (
            sample.timestamp >= windowStart && sample.timestamp <= windowEnd && symbolFor(sample)
        ));
        const markerFontSize = Math.min(14, Math.max(10, chartWidth / Math.max(1, visible.length) * 0.9));
        context.font = `${markerFontSize}px "Apple Color Emoji", "Segoe UI Emoji", sans-serif`;
        context.textAlign = 'center';
        context.textBaseline = 'middle';
        // Where icons would overlap, skip one unless it shows a change.
        let lastX = -Infinity;
        let lastSymbol = null;
        visible.forEach((sample) => {
            const x = left + (Math.max(0, Math.min(1, (sample.timestamp - windowStart) / windowSeconds)) * chartWidth);
            const symbol = symbolFor(sample);
            if (symbol === lastSymbol && x - lastX < markerFontSize * 1.2) {
                return;
            }
            context.fillText(symbol, x, lineY);
            lastX = x;
            lastSymbol = symbol;
        });
        context.textBaseline = 'alphabetic';
        context.textAlign = 'start';
    };
    healthRowArea = { left, width: chartWidth, y: healthRowTop + 24, start: windowStart, seconds: windowSeconds };
    drawIconRow('Overall stream health', healthRowTop, relayHealthSamples,
        (sample) => healthSymbols[sample.status] || 'ℹ️');
    const thermal = latestThermalPressure();
    drawIconRow(`Thermal pressure: ${thermal === null ? 'n/a' : (thermalPressureNames[thermal] || String(thermal))}`,
        thermalRowTop, cpuCostSamples, (sample) => thermalSymbol(sample.thermal_pressure));
    context.textAlign = 'start';
    context.font = '700 11px "Avenir Next", "Helvetica Neue", sans-serif';
    lanes.forEach((lane) => {
        const plotTop = lane.top + 20;
        const plotBottom = lane.top + lane.height;
        const plotHeight = plotBottom - plotTop;
        context.fillStyle = '#000';
        context.fillText(lane.title, 0, lane.top + 8);
        context.fillText(lane.latestValue, context.measureText(lane.title).width + 6, lane.top + 8);
        context.strokeStyle = 'rgba(31, 26, 23, 0.14)';
        context.fillStyle = '#000';
        context.font = '700 11px "Avenir Next", "Helvetica Neue", sans-serif';
        const minimum = lane.minimum || 0;
        const span = lane.maximum - minimum;
        axisValuesFor(lane).forEach((value) => {
            const fraction = (value - minimum) / span;
            const y = plotBottom - (fraction * plotHeight);
            context.beginPath();
            context.moveTo(left, y);
            context.lineTo(right, y);
            context.stroke();
            context.fillText(axisLabel(lane, value), right + axisLabelGap, y);
        });

        const laneSamples = lane.samples || samples;
        const pointFor = (sample) => {
            const value = sample[lane.key];
            if (typeof value !== 'number' || !Number.isFinite(value)) {
                return null;
            }
            return {
                value,
                x: left + (Math.max(0, Math.min(1, (sample.timestamp - windowStart) / windowSeconds)) * chartWidth),
                y: plotBottom - ((Math.max(minimum, Math.min(lane.maximum, value)) - minimum) / span * plotHeight)
            };
        };

        if (lane.thresholds) {
            // Faint lines where the colour changes.
            context.setLineDash([3, 3]);
            [['marginal', lane.thresholds.marginal], ['bad', lane.thresholds.bad]].forEach(([level, value]) => {
                if (value > lane.maximum || value < minimum) {
                    return;
                }
                const y = plotBottom - ((value - minimum) / span * plotHeight);
                context.strokeStyle = cpuCostColors[level];
                context.globalAlpha = 0.45;
                context.beginPath();
                context.moveTo(left, y);
                context.lineTo(right, y);
                context.stroke();
            });
            context.globalAlpha = 1;
            context.setLineDash([]);
        }

        context.lineWidth = 2;
        context.lineJoin = 'round';
        // Relay samples from different sessions (e.g. before and after an app
        // restart) aren't joined.
        let previousSession = null;
        const newSession = (sample) => {
            const changed = sample.session_id !== undefined && previousSession !== null
                && sample.session_id !== previousSession;
            previousSession = sample.session_id === undefined ? null : sample.session_id;
            return changed;
        };
        if (lane.colorFor) {
            // Each segment in the colour of the later of its two points.
            let previous = null;
            laneSamples.forEach((sample) => {
                const point = pointFor(sample);
                if (newSession(sample)) {
                    previous = null;
                }
                if (point && previous) {
                    context.strokeStyle = lane.colorFor(point.value);
                    context.beginPath();
                    context.moveTo(previous.x, previous.y);
                    context.lineTo(point.x, point.y);
                    context.stroke();
                } else if (point && !previous) {
                    context.fillStyle = lane.colorFor(point.value);
                    context.fillRect(point.x - 1, point.y - 1, 2, 2);
                }
                previous = point;
            });
            context.fillStyle = '#000';
            return;
        }
        context.strokeStyle = lane.color;
        context.beginPath();
        let started = false;
        laneSamples.forEach((sample) => {
            const point = pointFor(sample);
            if (newSession(sample)) {
                started = false;
            }
            if (!point) {
                started = false;
                return;
            }
            if (started) {
                context.lineTo(point.x, point.y);
            } else {
                context.moveTo(point.x, point.y);
                started = true;
            }
        });
        context.stroke();
    });

}

function cpuCostLevel(value) {
    if (value >= cpuCostThresholds.bad) {
        return 'bad';
    }
    return value >= cpuCostThresholds.marginal ? 'marginal' : 'good';
}

// Below 1.00 the stream is falling behind; above, it's catching up. Kept up,
// the 30 s rate stays within 0.01 of 1.00. On Dec 5 YouTube reported "not
// receiving enough video" from about 0.94, and the game fell to 0.70-0.89.
const relayRateThresholds = { marginal: 0.98, bad: 0.93 };

function relayRateLevel(value) {
    if (value < relayRateThresholds.bad) {
        return 'bad';
    }
    return value < relayRateThresholds.marginal ? 'marginal' : 'good';
}

// A relay sample older than this is from a relay that has stopped.
const relayCurrentSeconds = 15;

function relayRateLane(samples, top) {
    const values = samples
        .map((sample) => sample.relay_rate)
        .filter((value) => typeof value === 'number' && Number.isFinite(value));
    const last = samples.length ? samples[samples.length - 1] : null;
    const latest = last && typeof last.relay_rate === 'number'
        && Date.now() / 1000 - last.timestamp < relayCurrentSeconds ? last.relay_rate : null;
    return {
        key: 'relay_rate',
        title: 'Relay rate:',
        latestValue: latest === null ? 'n/a' : `${latest.toFixed(2)}x`,
        colorFor: (value) => cpuCostColors[relayRateLevel(value)],
        thresholds: relayRateThresholds,
        top,
        height: 56,
        // 0.5 to 1.5, with 1.00 in the middle, unless the values go further.
        minimum: Math.min(0.5, Math.floor(Math.min(0.5, ...values) * 2) / 2),
        maximum: Math.max(1.5, Math.ceil(Math.max(0, ...values) * 2) / 2)
    };
}

// macOS's thermal pressure levels (cpu_metrics.THERMAL_PRESSURE_LEVELS).
const thermalPressureNames = ['Nominal', 'Moderate', 'Heavy', 'Trapping', 'Sleeping'];

const thermalPressureSymbols = ['🟢', '🟡', '🔴'];

function thermalSymbol(level) {
    if (typeof level !== 'number' || !Number.isFinite(level)) {
        return null;
    }
    return thermalPressureSymbols[Math.min(level, thermalPressureSymbols.length - 1)];
}

function latestThermalPressure() {
    const values = cpuCostSamples
        .map((sample) => sample.thermal_pressure)
        .filter((value) => typeof value === 'number' && Number.isFinite(value));
    return values.length ? values[values.length - 1] : null;
}

function cpuCostLane(top) {
    const values = cpuCostSamples
        .map((sample) => sample.cpu_per_video_second)
        .filter((value) => typeof value === 'number' && Number.isFinite(value));
    const latest = values.length ? values[values.length - 1] : null;
    // From the relay while live on YouTube, otherwise the encoder's own progress.
    const measured = cpuCostSamples.filter((sample) => typeof sample.cpu_per_video_second === 'number');
    const fromEncoder = measured.length && measured[measured.length - 1].cpu_per_video_second_source === 'encoder';
    return {
        key: 'cpu_per_video_second',
        title: 'Encode CPU per video second:',
        latestValue: latest === null ? 'n/a' : `${Math.round(latest)}%${fromEncoder ? ' (encoder, not live)' : ''}`,
        samples: cpuCostSamples,
        colorFor: (value) => cpuCostColors[cpuCostLevel(value)],
        thresholds: cpuCostThresholds,
        top,
        height: 56,
        // It rarely goes below 150 (about 115 with auto-zoom off), so start
        // there unless a lower value is shown.
        minimum: Math.min(150, Math.floor(Math.min(150, ...values) / 50) * 50),
        maximum: Math.max(300, Math.ceil(Math.max(0, ...values) / 50) * 50)
    };
}

async function loadRelayMetrics() {
    try {
        const query = new URLSearchParams({ minutes: String(relayMetricsWindowMinutes) });
        const response = await fetch(`/api/stream/metrics?${query.toString()}`, { cache: 'no-store' });
        const errorLine = document.getElementById('relay-metrics-error');
        errorLine.classList.toggle('is-hidden', response.ok);
        if (!response.ok) {
            // Say so, rather than leaving the chart out as if there were no data.
            const { error } = await response.json().catch(() => ({}));
            errorLine.textContent = `Metrics chart unavailable: ${error || `HTTP ${response.status}`}`;
            return;
        }
        const data = await response.json();
        relayMetricSamples = Array.isArray(data.samples) ? data.samples : [];
        cpuCostSamples = Array.isArray(data.cpu_samples) ? data.cpu_samples : [];
        relayHealthSamples = Array.isArray(data.health_samples) ? data.health_samples : [];
        renderIncomingBitrate(data.incoming_bitrate_kbps);
        if (data.cpu_per_video_second_thresholds) {
            cpuCostThresholds = data.cpu_per_video_second_thresholds;
        }
        const panel = document.getElementById('relay-metrics');
        const empty = !relayMetricSamples.length && !cpuCostSamples.length;
        panel.classList.toggle('is-hidden', empty);
        if (!empty) {
            drawRelayMetricsChart(relayMetricSamples);
        }
    } catch (error) {
        console.warn('Could not load relay metrics', error);
    }
}

function updateRelayMetricsWindowLabels() {
    const minutes = relayMetricsWindowMinutes;
    document.querySelector('#relay-metrics-window').value = String(minutes);
    document.querySelector('#relay-metrics-window').setAttribute('aria-valuetext', `${minutes} minutes`);
    document.querySelector('#relay-metrics-chart').setAttribute(
        'aria-label',
        `Relay output, overall stream health, relay rate, encode CPU per video second, and thermal pressure over the last ${minutes} minutes`
    );
}

function initializeRelayMetricsWindow() {
    const input = document.getElementById('relay-metrics-window');
    const savedValue = Number(window.localStorage.getItem(relayMetricsWindowStorageKey));
    if (Number.isInteger(savedValue) && savedValue >= 1 && savedValue <= 1440) {
        relayMetricsWindowMinutes = savedValue;
    }
    updateRelayMetricsWindowLabels();

    input.addEventListener('input', () => {
        const integerText = input.value.replace(/\D/g, '');
        if (input.value !== integerText) {
            input.value = integerText;
        }
        const minutes = Number(integerText);
        if (!Number.isInteger(minutes) || minutes < 1 || minutes > 1440) {
            return;
        }
        relayMetricsWindowMinutes = minutes;
        window.localStorage.setItem(relayMetricsWindowStorageKey, String(minutes));
        updateRelayMetricsWindowLabels();
        loadRelayMetrics();
    });

    input.addEventListener('blur', updateRelayMetricsWindowLabels);
    input.addEventListener('keydown', (event) => {
        if (event.key === 'Enter') {
            event.preventDefault();
            event.stopPropagation();
            input.blur();
        }
    });
}

function setCreateStreamAvailability(enabled, label) {
    const button = document.getElementById('create-stream-button');
    button.disabled = !enabled;
    button.textContent = label;
    button.classList.toggle('is-disabled', !enabled);
}

function renderYouTubeChannels(channels) {
    const container = document.getElementById('youtube-channel-list');
    container.innerHTML = '';

    if (channels.length <= 1) {
        return;
    }

    channels.forEach((channel) => {
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'channel-button';
        button.textContent = `Use ${channel.title}`;
        button.addEventListener('click', () => createYouTubeStream(channel.id));
        container.appendChild(button);
    });
}

async function maybeAutoCreateYouTubeStream() {
    if (youtubeChannels.length !== 1) {
        return false;
    }

    if (window.sessionStorage.getItem(youtubeCreatePendingKey) !== '1') {
        return false;
    }

    await createYouTubeStream(youtubeChannels[0].id);
    return true;
}

function renderYouTubeBroadcastLink(data) {
    const link = document.getElementById('youtube-detail');
    if (data && data.broadcast_url) {
        link.dataset.broadcastUrl = data.broadcast_url;
        link.dataset.broadcastText = `Open "${data.broadcast_title || data.title || 'YouTube broadcast'}"`;
    } else {
        delete link.dataset.broadcastUrl;
        delete link.dataset.broadcastText;
    }
    renderYouTubeDetail();
}

function renderYouTubeActions(data, canStop = false) {
    renderYouTubeBroadcastLink(data);
}

async function loadYouTubeStatus(recordHealthSample = false) {
    // The regular poll asks the app to record the stream's health in its
    // metrics database, so the chart keeps it across restarts.
    const response = await fetch(recordHealthSample ? '/api/youtube/status?record_health=1' : '/api/youtube/status');
    if (!response.ok) {
        setYoutubeStatus('YouTube unavailable', 'Could not load YouTube connection status.');
        return;
    }

    const data = await response.json();
    youtubeChannels = Array.isArray(data.channel_choices) ? data.channel_choices : [];
    const oauthConfigured = Boolean(data.oauth_configured);

    if (!oauthConfigured) {
        setCreateStreamAvailability(false, 'Create New Stream Unavailable');
        setYoutubeStatus('YouTube not set up', 'Create New Stream needs Google OAuth configured. See the README.');
        setYouTubeLiveMeta('');
        setYouTubeStreamHealth('');
        renderYouTubeChannels([]);
        renderYouTubeActions(null, false);
        return;
    }

    setCreateStreamAvailability(true, 'Create New Stream');

    if (!data.authorized) {
        setYoutubeStatus('Not connected', data.authorization_error || 'Sign in to YouTube before creating a stream.');
        setYouTubeLiveMeta('');
        setYouTubeStreamHealth('');
        renderYouTubeChannels([]);
        renderYouTubeActions(null, false);
        return;
    }

    if (data.active_destination && data.active_destination.broadcast_url) {
        // A broadcast is already running (just created, or reconnected after
        // a restart), so drop any create still pending from a sign-in.
        window.sessionStorage.removeItem(youtubeCreatePendingKey);
        youtubeChannels = [];
        setYoutubeStatus(
            data.active_destination.channel_title || 'Connected',
            data.active_destination.broadcast_title || 'Current YouTube broadcast is ready.'
        );
        setYouTubeLiveMeta(youtubeLiveMetaText(data.active_destination));
        setYouTubeStreamHealth(youtubeStreamHealthText(data.active_destination));
        renderYouTubeActions(data.active_destination, Boolean(data.can_stop));
    } else if (youtubeChannels.length > 0) {
        if (await maybeAutoCreateYouTubeStream()) {
            renderYouTubeChannels([]);
            return;
        }

        if (youtubeChannels.length === 1) {
            setYoutubeStatus('YouTube ready', 'Create a new stream when you are ready to go live.');
        } else {
            setYoutubeStatus('Choose a channel', 'Select which YouTube channel should receive the new stream.');
        }
        setYouTubeLiveMeta('');
        setYouTubeStreamHealth('');
        renderYouTubeActions(null, false);
    } else {
        setYoutubeStatus('Connected', 'No YouTube channels were returned for this login.');
        setYouTubeLiveMeta('');
        setYouTubeStreamHealth('');
        renderYouTubeActions(null, false);
    }

    renderYouTubeChannels(youtubeChannels);
}

function openYouTubeOAuthPopup() {
    const width = 640;
    const height = 720;
    const left = Math.max(0, Math.round((window.screen.width - width) / 2));
    const top = Math.max(0, Math.round((window.screen.height - height) / 2));
    window.open(
        '/api/youtube/oauth/start',
        'youtube-oauth',
        `width=${width},height=${height},left=${left},top=${top},resizable=yes,scrollbars=yes`
    );
}

async function handleCreateStreamClick() {
    const button = document.getElementById('create-stream-button');
    if (button.disabled) {
        return;
    }

    if (youtubeChannels.length === 1) {
        await createYouTubeStream(youtubeChannels[0].id);
        return;
    }

    if (youtubeChannels.length > 0) {
        setYoutubeStatus('Choose a channel', 'Select which YouTube channel should receive the new stream.');
        return;
    }

    setYoutubeStatus('Connecting to YouTube', 'Complete the Google sign-in flow, then pick a channel here.');
    window.sessionStorage.setItem(youtubeCreatePendingKey, '1');
    openYouTubeOAuthPopup();
}

async function createYouTubeStream(channelId) {
    setYoutubeStatus('Creating stream', 'Asking YouTube to create a brand-new immediate live broadcast.');
    const formData = currentFormData();
    await postState(formData);
    const response = await fetch('/api/youtube/create-stream', {
        method: 'POST',
        headers: {
            'Content-Type': 'application/json'
        },
        body: JSON.stringify({
            channel_id: channelId,
            left_team: formData.left_team,
            right_team: formData.right_team
        })
    });

    const data = await response.json();
    if (!response.ok) {
        setYoutubeStatus('Create failed', data.error || 'YouTube did not accept the request.');
        return;
    }

    window.sessionStorage.removeItem(youtubeCreatePendingKey);
    youtubeChannels = [];
    renderYouTubeChannels([]);
    setYoutubeStatus(data.channel_title || 'YouTube ready', data.title || 'Broadcast created.');
    renderYouTubeActions(data, true);
    await loadYouTubeStatus();
}
const speedTestPollIntervalMs = 1000;
const speedTestSearchDelayMs = 400;
let speedTestPolling = false;
let speedTestSearchTimer = null;
let speedTestServerRequest = 0;
const speedTestAutoServer = { id: '', label: 'Automatic: lowest ping of the nearest 5' };
let speedTestSelectedServer = speedTestAutoServer;
let speedTestServerOptions = [];
let speedTestActiveIndex = -1;

function speedTestResultText(data) {
    if (data.running) {
        return 'Testing upload speed (about 10 seconds)...';
    }
    if (data.error) {
        return data.error;
    }
    if (typeof data.upload_mbps === 'number') {
        const server = data.server ? ` (${data.server})` : '';
        return `Upload: ${data.upload_mbps} Mbps, ping ${data.ping_ms} ms${server}`;
    }
    return '';
}

function renderUploadSpeedTest(data) {
    const text = speedTestResultText(data);
    const when = !data.running && data.finished_at ? `Tested at ${new Date(data.finished_at).toLocaleTimeString()}` : '';
    ['speedtest-result', 'speedtest-dialog-result'].forEach((id) => {
        const result = document.getElementById(id);
        result.textContent = text;
        result.title = when;
    });
    document.getElementById('speedtest-run').disabled = Boolean(data.running);
    document.getElementById('speedtest-live-warning').hidden = !data.relay_running;
}

async function pollUploadSpeedTest() {
    if (speedTestPolling) {
        return;
    }
    speedTestPolling = true;
    try {
        while (true) {
            const data = await (await fetch('/api/speedtest')).json();
            renderUploadSpeedTest(data);
            if (!data.running) {
                break;
            }
            await new Promise((resolve) => window.setTimeout(resolve, speedTestPollIntervalMs));
        }
    } catch (error) {
        renderUploadSpeedTest({ error: 'Could not get the speed test result.' });
    } finally {
        speedTestPolling = false;
    }
}

function speedTestServerOptionText(server) {
    return typeof server.distance_km === 'number' ? `${server.label} (${server.distance_km} km)` : server.label;
}

function renderSpeedTestServerList(note) {
    const list = document.getElementById('speedtest-server-list');
    list.innerHTML = '';
    speedTestServerOptions.forEach((server, index) => {
        const item = document.createElement('li');
        item.id = `speedtest-server-option-${index}`;
        item.setAttribute('role', 'option');
        item.textContent = speedTestServerOptionText(server);
        item.setAttribute('aria-selected', String(server.id === speedTestSelectedServer.id));
        item.classList.toggle('is-active', index === speedTestActiveIndex);
        // mousedown, not click: picks before the input's blur closes the list.
        item.addEventListener('mousedown', (event) => {
            event.preventDefault();
            chooseSpeedTestServer(server);
        });
        list.appendChild(item);
    });
    if (note) {
        const item = document.createElement('li');
        item.className = 'is-note';
        item.textContent = note;
        list.appendChild(item);
    }
    const input = document.getElementById('speedtest-server-input');
    if (speedTestActiveIndex >= 0) {
        input.setAttribute('aria-activedescendant', `speedtest-server-option-${speedTestActiveIndex}`);
        document.getElementById(`speedtest-server-option-${speedTestActiveIndex}`).scrollIntoView({ block: 'nearest' });
    } else {
        input.removeAttribute('aria-activedescendant');
    }
}

function setSpeedTestServerListOpen(open) {
    document.getElementById('speedtest-server-list').hidden = !open;
    document.getElementById('speedtest-server-input').setAttribute('aria-expanded', String(open));
}

function chooseSpeedTestServer(server) {
    speedTestSelectedServer = server;
    window.clearTimeout(speedTestSearchTimer);
    document.getElementById('speedtest-server-input').value = server.label;
    setSpeedTestServerListOpen(false);
}

async function loadSpeedTestServers(search) {
    const requestNumber = ++speedTestServerRequest;
    const query = search ? `?search=${encodeURIComponent(search)}` : '';
    let servers = [];
    let note = '';
    try {
        const response = await fetch(`/api/speedtest/servers${query}`);
        const data = await response.json();
        servers = data.servers || [];
        note = response.ok ? '' : (data.error || 'Could not get the server list.');
    } catch (requestError) {
        note = 'Could not get the server list.';
    }
    if (requestNumber !== speedTestServerRequest) {
        return; // A newer search has started.
    }
    if (!note && search && servers.length === 0) {
        note = 'No servers match the search';
    }
    // Automatic is always offered first; while searching, the best match
    // is highlighted so Enter picks it.
    speedTestServerOptions = [speedTestAutoServer, ...servers];
    speedTestActiveIndex = search && servers.length > 0 ? 1 : -1;
    renderSpeedTestServerList(note);
}

function handleSpeedTestServerKeydown(event) {
    const list = document.getElementById('speedtest-server-list');
    if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
        event.preventDefault();
        if (list.hidden) {
            setSpeedTestServerListOpen(true);
        }
        const count = speedTestServerOptions.length;
        if (count > 0) {
            const step = event.key === 'ArrowDown' ? 1 : -1;
            speedTestActiveIndex = speedTestActiveIndex < 0
                ? (step > 0 ? 0 : count - 1)
                : (speedTestActiveIndex + step + count) % count;
            renderSpeedTestServerList();
        }
    } else if (event.key === 'Enter') {
        // Enter picks from the list rather than submitting the form and
        // starting a test.
        event.preventDefault();
        if (!list.hidden && speedTestActiveIndex >= 0) {
            chooseSpeedTestServer(speedTestServerOptions[speedTestActiveIndex]);
        }
    } else if (event.key === 'Escape' && !list.hidden) {
        // Close the list, not the dialog.
        event.preventDefault();
        event.stopPropagation();
        chooseSpeedTestServer(speedTestSelectedServer);
    }
}

function openUploadSpeedTestDialog() {
    speedTestServerOptions = [speedTestAutoServer];
    speedTestActiveIndex = -1;
    chooseSpeedTestServer(speedTestAutoServer);
    document.getElementById('speedtest-dialog').showModal();
    pollUploadSpeedTest();
    loadSpeedTestServers('');
}

async function startUploadSpeedTest(event) {
    event.preventDefault();
    const serverId = speedTestSelectedServer.id;
    const response = await fetch('/api/speedtest', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(serverId ? { server_id: serverId } : {}),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok && response.status !== 409) {
        renderUploadSpeedTest({ error: data.error || 'Could not start the speed test.' });
        return;
    }
    await pollUploadSpeedTest();
}

function meterWidthFromDb(audioDb) {
    if (typeof audioDb !== 'number' || Number.isNaN(audioDb)) {
        return 0;
    }

    const clamped = Math.max(-80, Math.min(-10, audioDb));
    return ((clamped + 80) / 70) * 100;
}

function teamHeadingDisplay(teamName, fallbackName) {
    const safeTeamName = String(teamName || '').trim() || fallbackName;
    return `${safeTeamName}:`;
}

// The "Show video" off preview is a frame rendered by FFmpeg with the live
// overlay filters. Keep at most one request in flight; if state changes while
// one is loading, fetch again once it finishes.
let overlayPreviewLoading = false;
let overlayPreviewStale = false;

function refreshOverlayPreview() {
    if (document.getElementById('show-video').checked) {
        return;
    }
    if (overlayPreviewLoading) {
        overlayPreviewStale = true;
        return;
    }
    overlayPreviewLoading = true;
    overlayPreviewStale = false;
    const image = new Image();
    image.onload = image.onerror = () => {
        if (image.naturalWidth > 0) {
            document.getElementById('overlay-mock').src = image.src;
        }
        overlayPreviewLoading = false;
        if (overlayPreviewStale) {
            refreshOverlayPreview();
        }
    };
    image.src = `/api/overlay-preview.jpg?t=${Date.now()}`;
}

function currentFormData() {
    const selectedClockMode = document.querySelector('input[name="clock-mode"]:checked');
    return {
        left_team: document.getElementById('left-team').value,
        left_score: document.getElementById('left-score').value,
        left_en: document.getElementById('left-en').checked,
        right_team: document.getElementById('right-team').value,
        right_score: document.getElementById('right-score').value,
        right_en: document.getElementById('right-en').checked,
        clock_mode: selectedClockMode ? selectedClockMode.value : 'stop_time',
        phase: document.getElementById('phase').value,
        time: normalizeClockValue(document.getElementById('time').value),
        mute_on_stop: document.getElementById('mute-on-stop').checked,
        message_text: document.getElementById('message-text').value,
        message_show: document.getElementById('message-show').checked,
        message_bold: document.getElementById('message-bold').checked,
        message_centered: document.getElementById('message-centered').checked,
        message_background: document.getElementById('message-background').checked
    };
}

function normalizeClockValue(value) {
    const text = String(value || '').trim();
    if (!text) {
        return '';
    }

    const [minutesText, secondsText = '00'] = text.includes(':') ? text.split(':', 2) : [text, '00'];
    const minutes = Number.parseInt(minutesText || '0', 10);
    const seconds = Number.parseInt(secondsText || '0', 10);
    if (
        Number.isNaN(minutes) ||
        Number.isNaN(seconds) ||
        minutes < 0 ||
        seconds < 0 ||
        seconds > 59
    ) {
        return text;
    }

    return `${minutes}:${String(seconds).padStart(2, '0')}`;
}

function normalizeClockInput() {
    const timeField = document.getElementById('time');
    timeField.value = normalizeClockValue(timeField.value);
}

function syncInputValue(id, value) {
    const element = document.getElementById(id);
    if (document.activeElement === element) {
        return;
    }

    element.value = value;
}

function renderState(state) {
    latestState = state;
    updatePreviewAudioWarning(state);
    syncInputValue('left-team', state.left_team);
    syncInputValue('left-score', state.left_score);
    document.getElementById('left-en').checked = Boolean(state.left_en);
    syncInputValue('right-team', state.right_team);
    syncInputValue('right-score', state.right_score);
    document.getElementById('right-en').checked = Boolean(state.right_en);
    renderPenaltyList('home', state.penalties || []);
    renderPenaltyList('away', state.penalties || []);
    const selectedClockMode = document.querySelector(`input[name="clock-mode"][value="${state.clock_mode || 'stop_time'}"]`);
    if (selectedClockMode) {
        selectedClockMode.checked = true;
    }
    if (document.activeElement !== document.getElementById('phase')) {
        document.getElementById('phase').value = state.phase;
    }
    syncInputValue('time', state.time);
    syncInputValue('message-text', state.message_text);
    document.getElementById('message-show').checked = Boolean(state.message_show);
    document.getElementById('message-bold').checked = Boolean(state.message_bold);
    document.getElementById('message-centered').checked = Boolean(state.message_centered);
    document.getElementById('message-background').checked = Boolean(state.message_background);
    document.getElementById('left-team-heading').textContent = teamHeadingDisplay(
        document.getElementById('left-team').value,
        'Left'
    );
    document.getElementById('right-team-heading').textContent = teamHeadingDisplay(
        document.getElementById('right-team').value,
        'Right'
    );
    refreshOverlayPreview();
    renderStreamQuality(state.stream_quality || {});
    ['left', 'right'].forEach((side) => {
        const celebrate = document.getElementById(`${side}-celebrate`);
        if (celebrate) {
            celebrate.checked = Boolean(state[`${side}_celebrate`]);
        }
    });
    renderScoresheet(state.scoresheet);
    document.getElementById('celebrate-position').value = state.celebrate_position || 'top';
    syncInputValue('celebrate-volume', state.celebrate_volume ?? 100);
    document.querySelectorAll('.goal-auto-show').forEach((autoShow) => {
        autoShow.checked = Boolean(state.goal_auto_show);
    });

    const toggleButton = document.getElementById('start-stop-button');
    const muteOnStop = document.getElementById('mute-on-stop');
    const muteToggleButton = document.getElementById('mute-toggle-button');
    const clockToggleButton = document.getElementById('clock-toggle-button');
    const clockMode = state.clock_mode || 'stop_time';
    const clockRunning = Boolean(state.clock_running);
    const isMuted = Boolean(state.mute);
    const isUntimedPhase = !state.phase_has_duration;

    muteOnStop.checked = Boolean(state.mute_on_stop);
    syncInputValue('mute-on-stop-delay', state.mute_on_stop_delay_sec ?? 0);
    document.querySelector('.mute-delay').classList.toggle('is-hidden', !state.mute_on_stop);
    document.querySelectorAll('.game-time-button').forEach((button) => {
        button.textContent = state.time || '--:--';
    });
    document.getElementById('toggle-actions').classList.toggle('is-muted', isMuted);
    document.querySelectorAll('.muted-button').forEach((button) => {
        button.classList.toggle('is-hidden', !isMuted);
    });
    clockToggleButton.textContent = clockRunning ? 'Stop' : 'Start';
    clockToggleButton.classList.toggle('stopped', !clockRunning);
    clockToggleButton.classList.toggle('is-hidden', clockMode !== 'run_time');

    if (clockMode === 'stop_time' && !isUntimedPhase) {
        toggleButton.classList.remove('is-hidden');
        toggleButton.textContent = clockRunning ? 'Stop' : 'Start';
        toggleButton.classList.toggle('stopped', !clockRunning);
    } else if (isUntimedPhase || state.mute_on_stop) {
        toggleButton.classList.remove('is-hidden');
        toggleButton.textContent = isMuted ? 'Un-mute' : 'Mute';
        toggleButton.classList.toggle('stopped', !isMuted);
    } else {
        toggleButton.classList.remove('is-hidden');
        toggleButton.textContent = clockRunning ? 'Stop' : 'Start';
        toggleButton.classList.toggle('stopped', !clockRunning);
    }

    updatePrimaryActionKeypressIndicator();

    muteToggleButton.textContent = isMuted ? 'Un-mute' : 'Mute';
    muteToggleButton.classList.toggle('is-hidden', Boolean(state.mute_on_stop));
    renderAutoZoom(state);
    renderRecording(state);
}

function formatBytes(bytes) {
    if (bytes == null) {
        return '';
    }
    if (bytes >= 1e9) {
        return `${(bytes / 1e9).toFixed(1)} GB`;
    }
    return `${Math.round(bytes / 1e6)} MB`;
}

function formatDuration(seconds) {
    const total = Math.floor(seconds || 0);
    const hours = Math.floor(total / 3600);
    const minutes = Math.floor((total % 3600) / 60);
    const secs = String(total % 60).padStart(2, '0');
    return hours ? `${hours}:${String(minutes).padStart(2, '0')}:${secs}` : `${minutes}:${secs}`;
}

function renderRecording(state) {
    const recording = state.recording || {};
    const checkbox = document.getElementById('record-incoming');
    const status = document.getElementById('record-status');
    checkbox.checked = Boolean(state.record_incoming);
    // Size and length are as of the last state update.
    const details = recording.file
        ? `${recording.file} (${[formatDuration(recording.seconds), formatBytes(recording.size_bytes)].filter(Boolean).join(', ')})`
        : '';
    let text;
    let warning = false;
    if (recording.recording) {
        text = `Recording ${details}`;
    } else if (state.record_incoming && recording.error) {
        text = `Stopped: ${recording.error}`;
        warning = true;
    } else if (state.record_incoming) {
        text = state.incoming_stream_ready ? 'Starting...' : 'Waiting for the stream';
    } else {
        text = recording.file ? `Off. Last: ${details}` : 'Off';
    }
    status.textContent = text;
    status.title = text;
    status.classList.toggle('is-warning', warning);
}

function renderAutoZoom(state) {
    const autoZoom = state.auto_zoom || {};
    const checkbox = document.getElementById('auto-zoom');
    const status = document.getElementById('auto-zoom-status');
    checkbox.checked = Boolean(state.auto_zoom_active);
    checkbox.disabled = !autoZoom.configured;
    let text = '';
    let warning = false;
    if (!autoZoom.configured) {
        text = 'Not set up: no phase has auto_zoom: true in the config';
    } else if (autoZoom.problem) {
        text = `Unavailable: ${autoZoom.problem}`;
        warning = true;
    } else if (autoZoom.reason) {
        text = `Turned itself off: ${autoZoom.reason}`;
        warning = true;
    } else if (autoZoom.loading) {
        text = 'Loading the model...';
    } else if (!state.auto_zoom_active) {
        text = 'Off';
    } else if (!autoZoom.stream_delay_sec) {
        text = 'Waiting for the stream';
    } else if (!autoZoom.running) {
        text = 'Starting...';
    } else {
        const detection = autoZoom.detect_ms == null ? '' : `, ${autoZoom.detect_ms} ms`;
        text = `${autoZoom.mode || 'On'} (${autoZoom.provider || 'CPU'}${detection})`;
    }
    status.textContent = text;
    status.title = text;
    status.classList.toggle('is-warning', warning);
}

// Matches the overlay caption (goal_text): until the goal settles, more
// assists may be on the way, so they end in "...". A goal whose assists
// weren't all caught is never "unassisted": with none known, it has no
// assist text.
function goalScorerText(goal) {
    const more = (goal.assists_unknown || !goal.settled) && goal.assists.length < 2;
    const assists = more ? [...goal.assists, '...'] : goal.assists;
    if (goal.assists_unknown && !goal.assists.length) {
        return goal.scorer;
    }
    return `${goal.scorer} (${assists.length ? assists.join(', ') : 'unassisted'})`;
}

// Each team panel's Scoring section lists that team's goals, from the
// scoresheet and entered by hand, for sides with Celebrate on.
function renderScoring(scoresheet) {
    ['left', 'right'].forEach((side) => {
        const section = document.getElementById(`${side}-scoring`);
        const list = document.getElementById(`${side}-scoring-list`);
        if (!section || !list || !scoresheet) {
            return;
        }
        section.hidden = !document.getElementById(`${side}-celebrate`)?.checked;
        renderPeriodSummary(section.querySelector('.period-summary'), side, scoresheet);
        const goals = scoresheet.goals.filter((goal) => goal.side === side);
        section.querySelector('.scoring-count').textContent = goals.length ? ` (${goals.length})` : '';
        if (!goals.length) {
            const empty = document.createElement('li');
            empty.className = 'scoring-empty';
            empty.textContent = 'No goals yet';
            list.replaceChildren(empty);
            return;
        }
        list.replaceChildren(...goals.map((goal) => {
            const row = document.createElement('li');
            const showing = goal.id === scoresheet.showing;
            row.className = 'scoring-goal';
            row.classList.toggle('is-pending', !goal.settled);
            row.classList.toggle('is-showing', showing);
            row.classList.toggle('is-manual', Boolean(goal.manual));
            row.title = goal.manual ? 'Entered by hand'
                : !goal.settled ? 'Still being entered on the scoresheet'
                : goal.edited ? 'Corrected by hand' : '';

            const meta = document.createElement('span');
            meta.className = 'scoring-goal-meta';
            meta.textContent = `P${goal.period} ${goal.clock}`;

            const text = document.createElement('span');
            text.className = 'scoring-goal-text';
            text.textContent = [goalScorerText(goal), ...goal.tags].join(' ');

            // Shows this goal's caption, or hides it while it's showing.
            const toggle = document.createElement('button');
            toggle.type = 'button';
            toggle.className = 'advanced-button scoresheet-small-button';
            toggle.textContent = showing ? 'Hide' : 'Show';
            toggle.addEventListener('click', () => postScoresheet(showing
                ? '/api/scoresheet/hide'
                : `/api/scoresheet/goals/${encodeURIComponent(goal.id)}/show`));

            const actions = document.createElement('span');
            actions.className = 'scoring-goal-actions';
            actions.append(toggle);
            // Goals entered by hand can be changed, and scoresheet goals
            // corrected (e.g. assists missing from the scoresheet).
            const edit = document.createElement('button');
            edit.type = 'button';
            edit.className = 'advanced-button scoresheet-small-button';
            edit.textContent = 'Edit';
            edit.addEventListener('click', () => openGoalEntry(side, goal));
            actions.append(edit);

            row.append(meta, text, actions);
            return row;
        }));
    });
}

// Each Scoring section can be collapsed to just its heading. Remembered per
// browser; storage can be unavailable, so it's only a convenience.
const scoringCollapsedKey = (side) => `scoring-collapsed-${side}`;

function setScoringCollapsed(side, collapsed) {
    const section = document.getElementById(`${side}-scoring`);
    if (!section) {
        return;
    }
    section.classList.toggle('is-collapsed', collapsed);
    section.querySelector('.scoring-collapse').setAttribute('aria-expanded', String(!collapsed));
    try {
        window.localStorage.setItem(scoringCollapsedKey(side), collapsed ? '1' : '0');
    } catch (error) {
        // Not remembered.
    }
}

function restoreScoringCollapsed() {
    ['left', 'right'].forEach((side) => {
        let collapsed = false;
        try {
            collapsed = window.localStorage.getItem(scoringCollapsedKey(side)) === '1';
        } catch (error) {
            // Starts expanded.
        }
        setScoringCollapsed(side, collapsed);
    });
}

// Each Scoring section's Summary drop-down: Off, or a period whose scoring
// for this team is shown on the overlay. Only one side's is on at a time.
function renderPeriodSummary(select, side, scoresheet) {
    const options = [['', 'Off'], ...(scoresheet.periods || []).map((period) => [
        String(period.period),
        period.period === scoresheet.current_period ? `${period.name} (now)` : period.name
    ])];
    const signature = JSON.stringify(options);
    if (select.dataset.options !== signature) {
        select.dataset.options = signature;
        select.replaceChildren(...options.map(([value, label]) => {
            const option = document.createElement('option');
            option.value = value;
            option.textContent = label;
            return option;
        }));
    }
    const on = latestState.period_summary_side === side && latestState.period_summary_period;
    select.value = on ? String(latestState.period_summary_period) : '';
}

// The goal-entry dialog, for entering a goal by hand when the scoresheet
// isn't being updated, or changing one entered by hand. Opened from a team's
// Scoring section; `goal` is the goal being edited, or undefined for a new one.
// A scoresheet goal is corrected rather than changed: Revert goes back to
// the scoresheet's version.
let goalEntryTarget = null;

function openGoalEntry(side, goal) {
    const scoresheet = latestState.scoresheet || {};
    const values = goal ? goal.entry : ((scoresheet.entry_defaults || {})[side] || {});
    const teamName = document.getElementById(`${side}-team`).value.trim() || (side === 'left' ? 'Left' : 'Right');
    const fromScoresheet = Boolean(goal && !goal.manual);
    goalEntryTarget = { side, goalId: goal ? goal.id : null, fromScoresheet };
    document.getElementById('goal-entry-title').textContent = `${teamName} goal`;
    document.getElementById('goal-entry-period').value = values.period || 1;
    document.getElementById('goal-entry-clock').value = values.clock || '';
    document.getElementById('goal-entry-scorer').value = values.scorer || '';
    const assists = values.assists || [];
    document.getElementById('goal-entry-assist-1').value = assists[0] || '';
    document.getElementById('goal-entry-assist-2').value = assists[1] || '';
    // A new goal's assists are unknown until one is entered.
    document.getElementById('goal-entry-assists-unknown').checked = goal ? Boolean(values.assists_unknown) : true;
    document.getElementById('goal-entry-strength').value = values.strength || 'even';
    document.getElementById('goal-entry-empty-net').checked = Boolean(values.empty_net);
    const remove = document.getElementById('goal-entry-delete');
    remove.textContent = fromScoresheet ? 'Revert' : 'Delete';
    remove.title = fromScoresheet ? "Go back to the scoresheet's version of this goal" : '';
    // A scoresheet goal can only be reverted once it's been corrected.
    remove.hidden = !goal || (fromScoresheet && !goal.edited);
    document.getElementById('goal-entry-error').textContent = '';
    // Typing a number offers the matching roster player.
    const roster = (scoresheet.rosters || {})[side] || [];
    document.getElementById('goal-entry-roster').replaceChildren(...roster.map((player) => {
        const option = document.createElement('option');
        option.value = `${player.jersey} ${player.name}`;
        return option;
    }));
    const dialog = document.getElementById('goal-entry-dialog');
    dialog.showModal();
    document.getElementById('goal-entry-scorer').focus();
}

async function sendGoalEntry(method, url, data) {
    const response = await fetch(url, {
        method,
        headers: { 'Content-Type': 'application/json' },
        body: data ? JSON.stringify(data) : undefined
    });
    if (response.ok) {
        document.getElementById('goal-entry-dialog').close();
        return;
    }
    const body = await response.json().catch(() => ({}));
    document.getElementById('goal-entry-error').textContent = body.error || `Not saved (${response.status})`;
}

async function saveGoalEntry(event) {
    event.preventDefault();
    if (!goalEntryTarget) {
        return;
    }
    const data = {
        side: goalEntryTarget.side,
        period: document.getElementById('goal-entry-period').value,
        clock: document.getElementById('goal-entry-clock').value.trim(),
        scorer: document.getElementById('goal-entry-scorer').value.trim(),
        assists: ['goal-entry-assist-1', 'goal-entry-assist-2']
            .map((id) => document.getElementById(id).value.trim())
            .filter(Boolean),
        assists_unknown: document.getElementById('goal-entry-assists-unknown').checked,
        strength: document.getElementById('goal-entry-strength').value,
        empty_net: document.getElementById('goal-entry-empty-net').checked
    };
    if (goalEntryTarget.fromScoresheet) {
        await sendGoalEntry('PUT', `/api/scoresheet/goals/${encodeURIComponent(goalEntryTarget.goalId)}`, data);
    } else if (goalEntryTarget.goalId) {
        await sendGoalEntry('PUT', `/api/scoresheet/manual-goals/${encodeURIComponent(goalEntryTarget.goalId)}`, data);
    } else {
        await sendGoalEntry('POST', '/api/scoresheet/manual-goals', data);
    }
}

async function deleteGoalEntry() {
    if (!goalEntryTarget || !goalEntryTarget.goalId) {
        return;
    }
    const goalId = encodeURIComponent(goalEntryTarget.goalId);
    if (goalEntryTarget.fromScoresheet) {
        if (window.confirm("Undo the changes and go back to the scoresheet's version of this goal?")) {
            await sendGoalEntry('DELETE', `/api/scoresheet/goals/${goalId}`);
        }
        return;
    }
    if (window.confirm('Delete this goal?')) {
        await sendGoalEntry('DELETE', `/api/scoresheet/manual-goals/${goalId}`);
    }
}

// The scoresheet controls are only rendered when scoresheet_url is configured.
function renderScoresheet(scoresheet) {
    renderScoring(scoresheet);
    const status = document.getElementById('scoresheet-status');
    if (!status || !scoresheet) {
        return;
    }
    status.classList.toggle('is-error', Boolean(scoresheet.error));
    if (scoresheet.error) {
        status.textContent = scoresheet.error;
    } else if (scoresheet.checked_at) {
        const checkedAt = new Date(scoresheet.checked_at * 1000).toLocaleTimeString();
        const prefix = scoresheet.not_started ? 'Game not started yet. ' : scoresheet.game_over ? 'Game over. ' : '';
        status.textContent = `${prefix}Checked ${checkedAt}`;
    } else {
        status.textContent = 'Waiting for the scoresheet';
    }
}

async function postScoresheet(url, data) {
    const response = await fetch(url, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(data || {})
    });
    if (!response.ok) {
        console.error('Scoresheet update failed', response.status);
    }
}

// [{resolution, recommended, minimum}] in kbps, from docs/bitrate-table.md
// (see load_bitrate_guide in app.py).
const bitrateGuide = JSON.parse(document.body.dataset.bitrateGuide || '[]');
let outputLimits = null;
let outputLive = false;

function renderStreamQuality(quality) {
    ['incoming', 'outgoing'].forEach((direction) => {
        const values = quality[direction] || {};
        document.getElementById(`${direction}-resolution`).textContent = values.resolution || '-';
        document.getElementById(`${direction}-fps`).textContent = values.fps || '-';
    });
    // Outgoing: what YouTube gets while live, otherwise what it would get if
    // the stream started now.
    const outgoing = quality.outgoing || {};
    const live = Boolean(outgoing.live);
    document.getElementById('outgoing-quality').classList.toggle('is-not-live', !live);
    const stateTag = document.getElementById('outgoing-state');
    stateTag.textContent = live ? 'Live' : 'Not live';
    stateTag.classList.toggle('is-live', live);
    stateTag.title = live
        ? 'Streaming to YouTube: what it is getting'
        : 'Not streaming to YouTube: what it would get if the stream started now';
    if (quality.outgoing) {
        // With no incoming stream it's only the setting: a lower-resolution
        // stream would be sent as it is, so the setting is the most it can be.
        const incomingResolution = (quality.incoming || {}).resolution;
        if (outgoing.resolution && !incomingResolution) {
            document.getElementById('outgoing-resolution').textContent = `Up to ${outgoing.resolution}`;
        }
        document.getElementById('outgoing-bitrate').textContent = outgoing.bitrate_kbps
            ? `Max ${outgoing.bitrate_kbps} kbps` : 'No cap';
    }
    outputLive = live;
    renderOutputLimits(quality.settings);
}

// From the metrics poll, not state updates: it changes all the time.
function renderIncomingBitrate(kbps) {
    document.getElementById('incoming-bitrate').textContent = typeof kbps === 'number' && Number.isFinite(kbps)
        ? `${Math.round(kbps)} kbps` : '-';
}

function outputLimitsKey(limits) {
    return limits ? `${limits.resolution}|${limits.bitrate_kbps || ''}` : '';
}

function renderOutputLimits(limits) {
    // Only the table follows state updates; the dialog's fields
    // are filled when it opens, so an edit in progress isn't overwritten.
    if (limits) {
        outputLimits = limits;
    }
    const dialog = document.getElementById('output-limits-dialog');
    if (dialog.open) {
        updateOutputLimitsForm();
    }
}

function renderOutputLimitsGuide() {
    document.getElementById('output-limits-guide-body').replaceChildren(
        ...bitrateGuide.map(({ resolution, ...guide }) => {
            const row = document.createElement('tr');
            row.dataset.resolution = resolution;
            const label = document.createElement('th');
            label.scope = 'row';
            label.textContent = resolution;
            const minimum = document.createElement('td');
            minimum.textContent = `${guide.minimum} kbps`;
            const recommended = document.createElement('td');
            recommended.textContent = `${guide.recommended} kbps`;
            row.append(label, minimum, recommended);
            return row;
        })
    );
}

function openOutputLimitsDialog() {
    if (outputLimits) {
        document.getElementById('output-max-resolution').value = outputLimits.resolution;
        document.getElementById('output-max-bitrate').value = outputLimits.bitrate_kbps ? String(outputLimits.bitrate_kbps) : '';
    }
    document.getElementById('output-limits-error').textContent = '';
    updateOutputLimitsForm();
    document.getElementById('output-limits-dialog').showModal();
    document.getElementById('output-max-resolution').focus();
}

function readOutputLimitsForm() {
    const bitrateText = document.getElementById('output-max-bitrate').value.trim();
    const bitrate = bitrateText === '' ? null : Number(bitrateText);
    return {
        resolution: document.getElementById('output-max-resolution').value,
        bitrate_kbps: bitrate,
        valid: bitrate === null || (Number.isInteger(bitrate) && bitrate > 0),
    };
}

function updateOutputLimitsForm() {
    const form = readOutputLimitsForm();
    const hint = document.getElementById('output-limits-hint');
    const guide = bitrateGuide.find((row) => row.resolution === form.resolution);
    // The guide table shows the figures; this only warns.
    let warning = false;
    if (!form.valid) {
        hint.textContent = 'Enter the bitrate as a whole number of kbps, or leave it empty for no cap.';
        warning = true;
    } else if (guide && form.bitrate_kbps !== null && form.bitrate_kbps < guide.minimum) {
        hint.textContent = `Below the ${guide.minimum} kbps minimum for ${form.resolution}, the picture will look blocky; try a lower resolution.`;
        warning = true;
    } else {
        hint.textContent = 'Leave the bitrate empty for no cap.';
    }
    hint.classList.toggle('is-warning', warning);
    document.querySelectorAll('#output-limits-guide-body tr').forEach((row) => {
        row.classList.toggle('is-selected', row.dataset.resolution === form.resolution);
    });
    const changed = outputLimits !== null && outputLimitsKey(form) !== outputLimitsKey(outputLimits);
    // Viewers would see the interruption.
    document.getElementById('output-limits-live-warning').hidden = !outputLive;
    // Cancel closes it without a change.
    document.getElementById('output-limits-ok').disabled = !form.valid || !changed;
}

async function applyOutputLimits(event) {
    event.preventDefault();
    const form = readOutputLimitsForm();
    if (!form.valid) {
        return;
    }
    const dialog = document.getElementById('output-limits-dialog');
    if (outputLimits !== null && outputLimitsKey(form) === outputLimitsKey(outputLimits)) {
        dialog.close();
        return;
    }
    const button = document.getElementById('output-limits-ok');
    const error = document.getElementById('output-limits-error');
    button.disabled = true;
    error.textContent = '';
    try {
        const response = await fetch('/api/stream/output-settings', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ resolution: form.resolution, bitrate_kbps: form.bitrate_kbps }),
        });
        const result = await response.json().catch(() => ({}));
        if (!response.ok) {
            error.textContent = result.error || `Not changed (${response.status})`;
            return;
        }
        dialog.close();
        renderStreamQuality(result.stream_quality || {});
    } catch (requestError) {
        error.textContent = `Not changed: ${requestError.message}`;
    } finally {
        updateOutputLimitsForm();
    }
}

async function postState(data) {
    const response = await fetch('/api/state', {
        method: 'POST',
        headers: {
            'Content-Type': 'application/json'
        },
        body: JSON.stringify(data)
    });

    if (!response.ok) {
        console.error('State update failed', response.status);
    }
}

async function submitOverlayUpdate(event) {
    if (event) {
        event.preventDefault();
    }
    await postState(currentFormData());
}

async function submitTeamNameUpdate() {
    await postState(currentFormData());
    await loadYouTubeStatus();
}

async function togglePrimaryAction() {
    const clockMode = latestState.clock_mode || 'stop_time';
    const isUntimedPhase = !latestState.phase_has_duration;
    if (clockMode === 'stop_time' && !isUntimedPhase) {
        await postState({
            ...currentFormData(),
            clock_running: !Boolean(latestState.clock_running)
        });
        return;
    }

    if (isUntimedPhase || latestState.mute_on_stop) {
        await postState({
            ...currentFormData(),
            mute: !Boolean(latestState.mute)
        });
        return;
    }

    await toggleClockRunning();
}

async function toggleClockRunning() {
    await postState({
        ...currentFormData(),
        clock_running: !Boolean(latestState.clock_running)
    });
}

async function incrementScore(scoreFieldId) {
    const team = scoreFieldId === 'left-score' ? 'home' : 'away';
    const response = await fetch(`/api/goals/${team}`, { method: 'POST' });
    if (!response.ok) {
        console.error('Goal update failed', response.status);
    }
}

function formatPenaltyTime(seconds) {
    const remaining = Math.ceil(seconds);
    return `${Math.floor(remaining / 60)}:${String(remaining % 60).padStart(2, '0')}`;
}

function penaltiesByExpiration(penalties) {
    const active = penalties
        .filter((penalty) => penalty.status === 'active')
        .map((penalty) => ({ penalty, remaining: Number(penalty.remaining_seconds) }));
    const queued = penalties
        .filter((penalty) => penalty.status === 'queued')
        .sort((left, right) => left.id - right.id);
    const expirationTimes = new Map();
    let elapsed = 0;

    while (active.length > 0 || queued.length > 0) {
        while (queued.length > 0 && active.length < 2) {
            const penalty = queued.shift();
            active.push({ penalty, remaining: Number(penalty.remaining_seconds) });
        }
        if (active.length === 0) {
            break;
        }

        const step = Math.min(...active.map((item) => item.remaining));
        elapsed += step;
        active.forEach((item) => {
            item.remaining -= step;
        });
        active.filter((item) => item.remaining <= 0).forEach((item) => {
            expirationTimes.set(item.penalty.id, elapsed);
        });
        active.splice(0, active.length, ...active.filter((item) => item.remaining > 0));
    }

    return [...penalties].sort((left, right) => {
        const leftTime = expirationTimes.get(left.id) ?? Number.POSITIVE_INFINITY;
        const rightTime = expirationTimes.get(right.id) ?? Number.POSITIVE_INFINITY;
        return leftTime - rightTime || left.id - right.id;
    });
}

function renderPenaltyList(team, penalties) {
    const list = document.getElementById(`${team === 'home' ? 'left' : 'right'}-penalties`);
    const teamPenalties = penaltiesByExpiration(penalties.filter((penalty) => penalty.team === team));
    const activeIds = new Set(teamPenalties.map((penalty) => String(penalty.id)));
    list.querySelectorAll('.penalty-row').forEach((row) => {
        if (!activeIds.has(row.dataset.penaltyId)) {
            row.remove();
        }
    });
    teamPenalties.forEach((penalty) => {
        let row = list.querySelector(`[data-penalty-id="${penalty.id}"]`);
        if (!row) {
            row = document.createElement('div');
            row.className = 'penalty-row';
            row.dataset.penaltyId = String(penalty.id);
            row.innerHTML = '<input class="pp-time-input" type="text" inputmode="numeric"><div class="penalty-kind-controls"><button class="penalty-kind-button" type="button" data-kind="minor" aria-pressed="false">Minor</button><button class="penalty-kind-button" type="button" data-kind="double_minor" aria-pressed="false">Double Minor</button><button class="penalty-kind-button" type="button" data-kind="major" aria-pressed="false">Major</button></div><span class="penalty-status"></span><button class="penalty-remove" type="button" aria-label="Cancel penalty">×</button>';
            const timer = row.querySelector('input');
            timer.setAttribute('aria-label', 'Penalty time remaining');
            timer.addEventListener('keydown', handlePenaltyTimeKeydown);
            timer.addEventListener('blur', commitPenaltyTime);
            row.querySelector('.penalty-remove').addEventListener('click', async () => {
                const response = await fetch(`/api/penalties/${penalty.id}`, { method: 'DELETE' });
                if (!response.ok) {
                    console.error('Penalty cancellation failed', response.status);
                }
            });
            row.querySelectorAll('.penalty-kind-button').forEach((button) => {
                button.addEventListener('click', async () => {
                    const response = await fetch(`/api/penalties/${row.dataset.penaltyId}`, {
                        method: 'PATCH',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ kind: button.dataset.kind })
                    });
                    if (!response.ok) {
                        console.error('Penalty type update failed', response.status);
                    }
                });
            });
            list.append(row);
        }

        const timer = row.querySelector('.pp-time-input');
        timer.dataset.penaltyId = String(penalty.id);
        timer.dataset.previousSeconds = String(penalty.remaining_seconds);
        if (document.activeElement !== timer) {
            timer.value = formatPenaltyTime(penalty.remaining_seconds);
        }
        row.querySelector('.penalty-status').textContent = penalty.status === 'queued' ? 'queued' : '';
        row.querySelectorAll('.penalty-kind-button').forEach((button) => {
            button.setAttribute('aria-pressed', String(penalty.kind === button.dataset.kind));
        });
        list.append(row);
    });
}

async function commitPenaltyTime(event) {
    const input = event.target;
    const normalizedTime = normalizeClockValue(input.value);
    const secondsMatch = /^(\d+):([0-5]\d)$/.exec(normalizedTime);
    if (!secondsMatch) {
        input.value = formatPenaltyTime(Number(input.dataset.previousSeconds || 0));
        return;
    }
    input.value = normalizedTime;
    const response = await fetch(`/api/penalties/${input.dataset.penaltyId}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ remaining_time: normalizedTime })
    });
    if (!response.ok) {
        console.error('Penalty time update failed', response.status);
    }
}

function handlePenaltyTimeKeydown(event) {
    if (event.key === 'Enter') {
        event.preventDefault();
        event.stopPropagation();
        event.target.blur();
    } else if (event.key === 'Escape') {
        event.preventDefault();
        event.stopPropagation();
        event.target.value = formatPenaltyTime(Number(event.target.dataset.previousSeconds || 0));
        event.target.blur();
    }
}

async function addPenalty(team) {
    const response = await fetch('/api/penalties', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ team })
    });
    if (!response.ok) {
        const result = await response.json();
        window.alert(result.error || 'Could not add penalty');
    }
}

async function adjustClockTime(secondsDelta) {
    const timeField = document.getElementById('time');
    const match = /^(\d+):([0-5]\d)$/.exec(normalizeClockValue(timeField.value));
    if (!match) {
        normalizeClockInput();
        await postState({
            ...currentFormData(),
            clock_running: Boolean(latestState.clock_running)
        });
        return;
    }

    const currentSeconds = (Number.parseInt(match[1], 10) * 60) + Number.parseInt(match[2], 10);
    const adjustedSeconds = Math.max(0, currentSeconds + secondsDelta);
    const actualSecondsDelta = adjustedSeconds - currentSeconds;
    const minutes = Math.floor(adjustedSeconds / 60);
    const seconds = adjustedSeconds % 60;
    timeField.value = `${minutes}:${String(seconds).padStart(2, '0')}`;
    await postState({
        ...currentFormData(),
        clock_adjustment_seconds: actualSecondsDelta,
        clock_running: Boolean(latestState.clock_running)
    });
}

async function toggleMute() {
    await postState({
        ...currentFormData(),
        mute: !Boolean(latestState.mute)
    });
}

let lastPrimaryActionKeypressAt = null;

function shouldIgnorePrimaryActionKeypress() {
    const now = Date.now();
    if (lastPrimaryActionKeypressAt !== null && now - lastPrimaryActionKeypressAt < toggleBufferMs) {
        return true;
    }

    lastPrimaryActionKeypressAt = now;
    return false;
}

function canHandleGlobalKeypress(event) {
    if (event.metaKey || event.ctrlKey || event.altKey) {
        return false;
    }

    return canHandlePrimaryAction();
}

function canHandlePrimaryAction() {
    if (document.getElementById('goal-entry-dialog').open) {
        return false;
    }
    // Keys go elsewhere when another window or app has focus, or an iframe
    // does (the WebRTC preview, or the scoresheet): document.hasFocus() is
    // still true for an iframe, but it's then the active element.
    if (!document.hasFocus()) {
        return false;
    }
    const activeTag = document.activeElement ? document.activeElement.tagName : '';
    if (activeTag === 'IFRAME') {
        return false;
    }
    const isEditable = activeTag === 'INPUT' || activeTag === 'TEXTAREA' || activeTag === 'SELECT';
    if (isEditable) {
        return false;
    }

    return !document.getElementById('start-stop-button').classList.contains('is-hidden');
}

function updatePrimaryActionKeypressIndicator(event) {
    const toggleButton = document.getElementById('start-stop-button');
    toggleButton.classList.toggle('keypress-ready', canHandleGlobalKeypress(event || window.event || {}));
}

async function handleGlobalKeypress(event) {
    if (['Shift', 'Meta', 'Tab'].includes(event.key)) {
        return;
    }

    if (['Control', 'Alt'].includes(event.key)) {
        if (!event.repeat && canHandlePrimaryAction()) {
            event.preventDefault();
            if (shouldIgnorePrimaryActionKeypress()) {
                return;
            }
            await togglePrimaryAction();
        }
        return;
    }

    const timeAdjustmentButtonId = {
        '+': 'time-increment',
        '=': 'time-increment',
        '-': 'time-decrement',
        '_': 'time-decrement'
    }[event.key];

    if (timeAdjustmentButtonId && !event.metaKey && !event.ctrlKey && !event.altKey) {
        const activeTag = document.activeElement ? document.activeElement.tagName : '';
        const isEditable = activeTag === 'INPUT' || activeTag === 'TEXTAREA' || activeTag === 'SELECT';
        if (!isEditable) {
            event.preventDefault();
            document.getElementById(timeAdjustmentButtonId).click();
            return;
        }
    }

    if (!canHandleGlobalKeypress(event)) {
        updatePrimaryActionKeypressIndicator(event);
        return;
    }

    event.preventDefault();
    if (shouldIgnorePrimaryActionKeypress()) {
        return;
    }
    await togglePrimaryAction();
}

async function loadInitialState() {
    const response = await fetch('/api/state');
    if (!response.ok) {
        console.error('Failed to load initial state', response.status);
        return;
    }

    renderState(await response.json());
}

function refreshTeamHeadingsFromInputs() {
    document.getElementById('left-team-heading').textContent = teamHeadingDisplay(
        document.getElementById('left-team').value,
        'Left'
    );
    document.getElementById('right-team-heading').textContent = teamHeadingDisplay(
        document.getElementById('right-team').value,
        'Right'
    );
}

async function commitTimeInput(event) {
    normalizeClockInput();
    await submitOverlayUpdate(event);
}

async function handleTimeInputKeydown(event) {
    if (event.key === 'Enter') {
        event.preventDefault();
        event.stopPropagation();
        event.target.blur();
        return;
    }

    if (event.key === 'Escape' || event.key === 'Esc') {
        event.preventDefault();
        event.stopPropagation();
        event.target.value = latestState.time || '';
        event.target.blur();
    }
}

function handleTabFocus(event) {
    if (event.key !== 'Tab') {
        return;
    }

    const target = event.target;
    // In a dialog, Tab moves between its fields as usual.
    if (!target.matches('input[type="checkbox"], input[type="text"], textarea') || target.closest('dialog')) {
        return;
    }

    event.preventDefault();
    target.blur();
}

document.getElementById('overlay-form').addEventListener('submit', submitOverlayUpdate);
document.getElementById('start-stop-button').addEventListener('click', togglePrimaryAction);
document.getElementById('clock-toggle-button').addEventListener('click', toggleClockRunning);
document.getElementById('left-plus').addEventListener('click', () => incrementScore('left-score'));
document.getElementById('right-plus').addEventListener('click', () => incrementScore('right-score'));
document.querySelectorAll('.time-adjust-button').forEach((button) => {
    button.addEventListener('mousedown', (event) => event.preventDefault());
});
document.getElementById('time-decrement').addEventListener('click', () => adjustClockTime(-1));
document.getElementById('time-increment').addEventListener('click', () => adjustClockTime(1));
document.getElementById('left-en').addEventListener('change', submitOverlayUpdate);
document.getElementById('right-en').addEventListener('change', submitOverlayUpdate);
document.querySelectorAll('input[name="clock-mode"]').forEach((radio) => {
    radio.addEventListener('change', submitOverlayUpdate);
    radio.addEventListener('change', () => radio.blur());
});
document.getElementById('left-team').addEventListener('blur', submitTeamNameUpdate);
document.getElementById('right-team').addEventListener('blur', submitTeamNameUpdate);
document.getElementById('left-score').addEventListener('blur', submitOverlayUpdate);
document.getElementById('right-score').addEventListener('blur', submitOverlayUpdate);
document.getElementById('phase').addEventListener('change', submitOverlayUpdate);
document.getElementById('time').addEventListener('blur', commitTimeInput);
document.getElementById('time').addEventListener('keydown', handleTimeInputKeydown);
document.querySelectorAll('select').forEach((select) => {
    select.addEventListener('change', () => select.blur());
});
document.querySelectorAll('input[type="checkbox"]').forEach((checkbox) => {
    checkbox.addEventListener('change', () => checkbox.blur());
});
document.getElementById('left-score').addEventListener('input', refreshTeamHeadingsFromInputs);
document.getElementById('right-score').addEventListener('input', refreshTeamHeadingsFromInputs);
document.getElementById('left-en').addEventListener('change', refreshTeamHeadingsFromInputs);
document.getElementById('right-en').addEventListener('change', refreshTeamHeadingsFromInputs);
document.getElementById('phase').addEventListener('change', refreshTeamHeadingsFromInputs);
document.getElementById('time').addEventListener('input', refreshTeamHeadingsFromInputs);
document.getElementById('mute-on-stop').addEventListener('change', submitOverlayUpdate);
// Not part of currentFormData: a full-form post mustn't turn auto-zoom back on
// after it turned itself off.
document.getElementById('auto-zoom').addEventListener('change', (event) => {
    postState({ auto_zoom_active: event.target.checked });
});
// Also posted on its own, like auto-zoom. Turning it off has to be confirmed,
// like stopping the YouTube stream, so a stray click doesn't stop a recording.
document.getElementById('record-incoming').addEventListener('change', (event) => {
    const checkbox = event.target;
    if (!checkbox.checked) {
        const recording = (latestState && latestState.recording) || {};
        const question = recording.recording
            ? `Stop recording the incoming stream? ${recording.file} will end here, and recording won't start again until you turn it back on.`
            : "Turn off recording? The incoming stream won't be recorded when it starts.";
        if (!window.confirm(question)) {
            checkbox.checked = true;
            return;
        }
    }
    postState({ record_incoming: checkbox.checked });
});
document.getElementById('message-text').addEventListener('blur', submitOverlayUpdate);
['message-show', 'message-bold', 'message-centered', 'message-background'].forEach((id) => {
    document.getElementById(id).addEventListener('change', submitOverlayUpdate);
});
document.getElementById('mute-toggle-button').addEventListener('click', toggleMute);
document.getElementById('create-stream-button').addEventListener('click', handleCreateStreamClick);
document.getElementById('speedtest-button').addEventListener('click', openUploadSpeedTestDialog);
document.getElementById('speedtest-form').addEventListener('submit', startUploadSpeedTest);
document.getElementById('speedtest-close').addEventListener('click', () => {
    document.getElementById('speedtest-dialog').close();
});
const speedTestServerInput = document.getElementById('speedtest-server-input');
speedTestServerInput.addEventListener('focus', () => {
    speedTestServerInput.select();
    setSpeedTestServerListOpen(true);
    renderSpeedTestServerList();
});
speedTestServerInput.addEventListener('blur', () => chooseSpeedTestServer(speedTestSelectedServer));
speedTestServerInput.addEventListener('input', () => {
    setSpeedTestServerListOpen(true);
    window.clearTimeout(speedTestSearchTimer);
    const search = speedTestServerInput.value.trim();
    speedTestSearchTimer = window.setTimeout(() => loadSpeedTestServers(search), speedTestSearchDelayMs);
});
speedTestServerInput.addEventListener('keydown', handleSpeedTestServerKeydown);
// Picks up a test already running (e.g. started from another tab).
pollUploadSpeedTest();
renderOutputLimitsGuide();
document.getElementById('output-limits-edit').addEventListener('click', openOutputLimitsDialog);
document.getElementById('output-limits-form').addEventListener('submit', applyOutputLimits);
document.getElementById('output-limits-cancel').addEventListener('click', () => {
    document.getElementById('output-limits-dialog').close();
});
document.getElementById('output-max-resolution').addEventListener('change', updateOutputLimitsForm);
document.getElementById('output-max-bitrate').addEventListener('input', updateOutputLimitsForm);
document.getElementById('left-team').addEventListener('input', refreshTeamHeadingsFromInputs);
document.getElementById('right-team').addEventListener('input', refreshTeamHeadingsFromInputs);
document.querySelectorAll('.penalty-add').forEach((button) => {
    button.addEventListener('click', () => addPenalty(button.dataset.team));
});
document.getElementById('show-video').addEventListener('change', (event) => setPreviewVisibility(event.target.checked));
document.getElementById('preview-advanced-button').addEventListener('click', () => {
    document.getElementById('preview-settings-dialog').showModal();
});
document.getElementById('preview-dialog-close').addEventListener('click', () => {
    document.getElementById('preview-settings-dialog').close();
});
// One team's period summary at a time: choosing one turns the other off.
document.querySelectorAll('.period-summary').forEach((select) => {
    select.addEventListener('change', (event) => {
        const period = event.target.value;
        postState(period
            ? { period_summary_side: select.dataset.side, period_summary_period: Number(period) }
            : { period_summary_side: null, period_summary_period: null });
    });
});
document.querySelectorAll('.scoring-collapse').forEach((button) => {
    button.addEventListener('click', () => {
        const section = document.getElementById(`${button.dataset.side}-scoring`);
        setScoringCollapsed(button.dataset.side, !section.classList.contains('is-collapsed'));
    });
});
restoreScoringCollapsed();
document.querySelectorAll('.scoring-add').forEach((button) => {
    button.addEventListener('click', () => openGoalEntry(button.dataset.side));
});
document.getElementById('goal-entry-form').addEventListener('submit', saveGoalEntry);
document.getElementById('goal-entry-delete').addEventListener('click', deleteGoalEntry);
// Entering an assist means the assists are known (it can be ticked again).
// Only once the assist is committed (`change` fires when the field loses
// focus with a new value), so a field left blank changes nothing.
['goal-entry-assist-1', 'goal-entry-assist-2'].forEach((id) => {
    document.getElementById(id).addEventListener('change', (event) => {
        if (event.target.value.trim()) {
            document.getElementById('goal-entry-assists-unknown').checked = false;
        }
    });
});
document.getElementById('goal-entry-close').addEventListener('click', () => {
    document.getElementById('goal-entry-dialog').close();
});
// Each team's Scoring section has one; they all set the same setting.
document.querySelectorAll('.goal-auto-show').forEach((autoShow) => {
    autoShow.addEventListener('change', (event) => {
        postState({ goal_auto_show: event.target.checked });
    });
});
['left', 'right'].forEach((side) => {
    document.getElementById(`${side}-celebrate`)?.addEventListener('change', (event) => {
        postState({ [`${side}_celebrate`]: event.target.checked });
    });
});
document.getElementById('celebrate-position').addEventListener('change', (event) => {
    postState({ celebrate_position: event.target.value });
});
document.getElementById('mute-on-stop-delay').addEventListener('change', (event) => {
    const seconds = Number(event.target.value);
    if (event.target.value.trim() === '' || !Number.isFinite(seconds) || seconds < 0) {
        event.target.value = latestState?.mute_on_stop_delay_sec ?? 0;
        return;
    }
    postState({ mute_on_stop_delay_sec: seconds });
});
document.getElementById('celebrate-volume').addEventListener('change', (event) => {
    if (event.target.value.trim() === '') {
        event.target.value = latestState?.celebrate_volume ?? 100;
        return;
    }
    postState({ celebrate_volume: event.target.value });
});
// The Reload button is only rendered for a game with a web page, not a mock.
document.getElementById('scoresheet-reload-button')?.addEventListener('click', (event) => {
    // The button is inside the <summary>, so don't also open/close the panel.
    event.preventDefault();
    const frame = document.getElementById('scoresheet-frame');
    frame.src = frame.src;
});
document.querySelectorAll('input[name="preview-mode"]').forEach((radio) => {
    radio.addEventListener('change', handlePreviewModeChange);
});
document.addEventListener('keydown', handleTabFocus);
document.addEventListener('keydown', handleGlobalKeypress);
document.addEventListener('focusin', updatePrimaryActionKeypressIndicator);
document.addEventListener('focusout', updatePrimaryActionKeypressIndicator);
document.addEventListener('keyup', updatePrimaryActionKeypressIndicator);
// On blur, the iframe may not be the active element until afterwards.
window.addEventListener('blur', () => setTimeout(updatePrimaryActionKeypressIndicator, 0));
window.addEventListener('focus', updatePrimaryActionKeypressIndicator);
updatePrimaryActionKeypressIndicator();
window.addEventListener('message', (event) => {
    if (event.origin !== window.location.origin) {
        return;
    }
    if (event.data && event.data.type === 'youtube-oauth-complete') {
        window.sessionStorage.setItem(youtubeCreatePendingKey, '1');
        loadYouTubeStatus();
    }
});

socket.on('state_updated', renderState);
socket.on('scoresheet_updated', renderScoresheet);

['pointermove', 'pointerdown'].forEach((type) => {
    document.getElementById('relay-metrics-chart').addEventListener(type, showHealthTooltip);
});
document.getElementById('relay-metrics-chart').addEventListener('pointerleave', hideHealthTooltip);
window.addEventListener('resize', () => drawRelayMetricsChart(relayMetricSamples));
initializePreviewPlayer();
initializeRelayMetricsWindow();
loadInitialState();
loadYouTubeStatus(true);
loadRelayMetrics();
let metricsPollCount = 0;
window.setInterval(() => {
    loadRelayMetrics();
    metricsPollCount += 1;
    if (metricsPollCount % metricsTicksPerYouTubeStatusPoll === 0) {
        loadYouTubeStatus(true);
    }
}, relayMetricsPollIntervalMs);
