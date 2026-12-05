// Sun Tracking panel: per-camera settings, calibration points, framing and
// test moves for fenetre.astro_ptz. Talks to /api/astro_ptz on the admin
// server; superadmin only.
(function () {
    const select = document.getElementById('sunCameraSelect');
    const bodyEl = document.getElementById('sunBody');
    const statusEl = document.getElementById('sunStatus');
    const saveBtn = document.getElementById('sunSaveBtn');
    const refreshBtn = document.getElementById('sunRefreshBtn');
    if (!select || !bodyEl) {
        return;
    }

    const KINDS = ['sunrise', 'sunset', 'moonrise'];
    let overview = null;
    let current = null; // camera name
    let draft = null; // unsaved settings for the current camera
    let dirty = false;

    function esc(value) {
        const div = document.createElement('div');
        div.textContent = value == null ? '' : String(value);
        return div.innerHTML;
    }

    function say(message, type = 'info') {
        const box = document.getElementById('statusMessage');
        if (box) {
            box.textContent = message;
            box.className = type;
        }
    }

    function fmtTime(iso) {
        if (!iso) return '—';
        const date = new Date(iso);
        return date.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
    }

    function fmtDeg(value) {
        return value == null || Number.isNaN(Number(value)) ? '—' : `${Math.round(Number(value))}°`;
    }

    function bearing(lat1, lon1, lat2, lon2) {
        const rad = Math.PI / 180;
        const phi1 = lat1 * rad;
        const phi2 = lat2 * rad;
        const dLon = (lon2 - lon1) * rad;
        const x = Math.sin(dLon) * Math.cos(phi2);
        const y = Math.cos(phi1) * Math.sin(phi2) - Math.sin(phi1) * Math.cos(phi2) * Math.cos(dLon);
        return ((Math.atan2(x, y) / rad) + 360) % 360;
    }

    async function api(path, options = {}) {
        const response = await fetch(path, {
            headers: { 'Content-Type': 'application/json' },
            ...options,
        });
        const data = await response.json().catch(() => ({}));
        if (!response.ok) {
            throw new Error(data.error || `HTTP ${response.status}`);
        }
        return data;
    }

    function freshDraft(settings) {
        const s = structuredClone(settings || {});
        s.enabled = Boolean(s.enabled);
        s.moonrise = s.moonrise !== false;
        s.move_interval_s = s.move_interval_s || 300;
        s.manual_hold_s = s.manual_hold_s ?? 1800;
        s.framing = s.framing || {};
        s.calibration = s.calibration || {};
        s.calibration.points = s.calibration.points || [];
        return s;
    }

    function setDirty(value) {
        dirty = value;
        saveBtn.disabled = !value;
    }

    async function load(keepSelection = true) {
        try {
            overview = await api('/api/astro_ptz');
        } catch (error) {
            bodyEl.textContent = `Couldn't load sun tracking: ${error.message}`;
            return;
        }
        const names = Object.keys(overview.cameras || {});
        if (!names.length) {
            bodyEl.textContent = 'No PTZ cameras with an ONVIF address are configured.';
            select.innerHTML = '';
            return;
        }
        const previous = keepSelection && current && names.includes(current) ? current : null;
        select.innerHTML = names.map(name => {
            const on = overview.cameras[name].settings && overview.cameras[name].settings.enabled;
            return `<option value="${esc(name)}">${esc(name)}${on ? ' (on)' : ''}</option>`;
        }).join('');
        current = previous || names[0];
        select.value = current;
        if (!dirty || !previous) {
            draft = freshDraft(overview.cameras[current].settings);
            setDirty(false);
        }
        render();
    }

    function statusText(info) {
        const status = info.status || {};
        if (!draft.enabled) return 'Off';
        if (status.state) {
            return status.error && status.state !== 'tracking' ? `${status.state}: ${status.error}` : status.state;
        }
        return 'Starts within a minute of saving';
    }

    function render() {
        const info = overview.cameras[current];
        statusEl.textContent = statusText(info);
        if (info.error) {
            bodyEl.innerHTML = `<p class="sun-error">${esc(info.error)}</p>`;
            return;
        }
        const today = info.today || {};
        const moon = (info.moonrises || [])[0];
        const target = info.target;
        const fit = info.fit;
        const points = draft.calibration.points;

        const moonLine = moon
            ? `Moonrise ${fmtTime(moon.moonrise)} at ${fmtDeg(moon.azimuth)}${moon.illumination_pct != null ? `, ${moon.illumination_pct}% lit` : ''} — ${moon.included ? 'will hold' : esc(moon.reason || 'skipped')}`
            : 'No moonrise in the next two days';

        const landmarks = (overview.landmarks || []).filter(item => item.name !== current);
        bodyEl.innerHTML = `
            <div class="sun-today">
                <div><strong>Sunrise</strong> ${fmtTime(today.sunrise)} at ${fmtDeg(today.sunrise_azimuth)} <small>(hold ${fmtTime(today.morning_blue_begin)}–${fmtTime(today.morning_golden_end)})</small></div>
                <div><strong>Sunset</strong> ${fmtTime(today.sunset)} at ${fmtDeg(today.sunset_azimuth)} <small>(hold ${fmtTime(today.evening_golden_begin)}–${fmtTime(today.evening_blue_end)})</small></div>
                <div><strong>Moon</strong> ${moonLine}</div>
                <div><strong>Now</strong> ${target
                    ? `aim ${fmtDeg(target.azimuth)}${target.clamped ? ` (sun at ${fmtDeg(target.sun_azimuth)}, held at your limit)` : ''} — pan ${target.pan.toFixed(3)}, tilt ${target.tilt.toFixed(2)}, zoom ${target.zoom.toFixed(2)}`
                    : esc(info.target_error || '—')}</div>
            </div>

            <div class="sun-row">
                <label><input type="checkbox" data-field="enabled" ${draft.enabled ? 'checked' : ''}> Track the sun on this camera</label>
                <label><input type="checkbox" data-field="moonrise" ${draft.moonrise ? 'checked' : ''}> Hold on moonrise</label>
            </div>
            <div class="sun-grid">
                <label>Move every (minutes) <input type="number" min="1" max="60" step="1" data-field="move_interval_min" value="${Math.round(draft.move_interval_s / 60)}"></label>
                <label>Wait after manual control (minutes) <input type="number" min="0" max="1440" step="1" data-field="manual_hold_min" value="${Math.round(draft.manual_hold_s / 60)}"></label>
                <label>Only aim between bearing <input type="number" min="0" max="359" step="1" data-field="azimuth_min" value="${draft.azimuth_min ?? ''}" placeholder="any"></label>
                <label>and bearing <input type="number" min="0" max="359" step="1" data-field="azimuth_max" value="${draft.azimuth_max ?? ''}" placeholder="any"></label>
            </div>
            <p class="field-help">Bearing limits are optional: clockwise from the first to the second (e.g. 200 to 330 for a west-facing view). When the sun is outside them the camera waits at the nearer limit.</p>

            <h3>Framing</h3>
            <p class="field-help">Tilt and zoom for each target. Aim the camera at a nice sunset framing with the normal PTZ controls, then use "Use camera now". Moonrise uses the sunrise framing if left empty.</p>
            <div class="sun-table-wrap"><table class="sun-table">
                <thead><tr><th></th><th>Tilt (-1..1)</th><th>Zoom (0..1)</th><th></th></tr></thead>
                <tbody>
                    ${KINDS.map(kind => {
                        const frame = draft.framing[kind] || {};
                        return `<tr>
                            <td>${kind}</td>
                            <td><input type="number" step="0.01" min="-1" max="1" data-frame="${kind}" data-axis="tilt" value="${frame.tilt ?? ''}"></td>
                            <td><input type="number" step="0.01" min="0" max="1" data-frame="${kind}" data-axis="zoom" value="${frame.zoom ?? ''}"></td>
                            <td><button type="button" data-use-current="${kind}">Use camera now</button></td>
                        </tr>`;
                    }).join('')}
                </tbody>
            </table></div>

            <h3>Calibration</h3>
            <p class="field-help">Teaches the camera which way is which. Aim it at things whose direction you know (another camera site, a peak, the launch pad), at least two, ideally 90° or more apart, and add each one here. Bearings are degrees clockwise from true north.</p>
            <div class="sun-table-wrap"><table class="sun-table">
                <thead><tr><th>Point</th><th>Bearing</th><th>Pan</th><th>Error</th><th></th></tr></thead>
                <tbody>
                    ${points.length ? points.map((point, index) => {
                        const diag = fit && fit.points ? fit.points.find(item => Math.abs(item.azimuth - point.azimuth) < 1e-6 && Math.abs(item.pan - point.pan) < 1e-9) : null;
                        return `<tr>
                            <td>${esc(point.label || `Point ${index + 1}`)}</td>
                            <td>${Number(point.azimuth).toFixed(1)}°</td>
                            <td>${Number(point.pan).toFixed(3)}</td>
                            <td class="${diag && diag.warning ? 'sun-warn' : ''}">${diag ? `${diag.residual_degrees.toFixed(1)}°` : ''}</td>
                            <td><button type="button" data-remove-point="${index}">Remove</button></td>
                        </tr>`;
                    }).join('') : '<tr><td colspan="5">No points yet.</td></tr>'}
                </tbody>
            </table></div>
            <div class="sun-fit">${fit
                ? `Saved calibration: off by ${fit.rms_degrees.toFixed(1)}° on average across ${fit.point_count} points${fit.valid ? '' : ' — too far off, check the points'}.`
                : esc(info.fit_error || '')}</div>
            <div class="sun-grid sun-add">
                <label>Name <input type="text" id="sunPointLabel" placeholder="e.g. Vandenberg SLC-4E"></label>
                <label>Toward
                    <select id="sunLandmark">
                        <option value="">Type a bearing →</option>
                        ${landmarks.map(item => `<option value="${item.lat},${item.lon}">${esc(item.name)}</option>`).join('')}
                        <option value="custom">Latitude, longitude →</option>
                    </select>
                </label>
                <label>Bearing ° or lat, lon <input type="text" id="sunPointBearing" placeholder="e.g. 287.5 or 34.632, -120.611"></label>
                <button type="button" id="sunAddPoint">Read camera pan and add</button>
            </div>

            <h3>Test</h3>
            <div class="sun-grid">
                <label>Aim at bearing ° <input type="number" id="sunTestBearing" min="0" max="359" step="1" value="${target ? Math.round(target.azimuth) : ''}"></label>
                <label>with framing <select id="sunTestKind">${KINDS.map(kind => `<option>${kind}</option>`).join('')}</select></label>
                <button type="button" id="sunAim">Aim camera</button>
            </div>
            <p class="field-help">Uses the points and framing shown above, saved or not. Sun tracking then waits the "manual control" time before moving the camera again.</p>
            <div id="sunTestResult" class="sun-fit"></div>
        `;
        wire();
    }

    function readDraftFromForm() {
        bodyEl.querySelectorAll('[data-field]').forEach(input => {
            const field = input.dataset.field;
            if (input.type === 'checkbox') {
                draft[field] = input.checked;
            } else if (field === 'move_interval_min') {
                draft.move_interval_s = Math.max(1, Number(input.value) || 5) * 60;
            } else if (field === 'manual_hold_min') {
                draft.manual_hold_s = Math.max(0, Number(input.value) || 0) * 60;
            } else if (field === 'azimuth_min' || field === 'azimuth_max') {
                draft[field] = input.value === '' ? null : Number(input.value);
            }
        });
        bodyEl.querySelectorAll('[data-frame]').forEach(input => {
            const kind = input.dataset.frame;
            draft.framing[kind] = draft.framing[kind] || {};
            draft.framing[kind][input.dataset.axis] = input.value === '' ? null : Number(input.value);
        });
    }

    function wire() {
        bodyEl.querySelectorAll('input, select').forEach(input => {
            if (input.id && input.id.startsWith('sun')) return;
            input.addEventListener('change', () => {
                readDraftFromForm();
                setDirty(true);
            });
        });
        bodyEl.querySelectorAll('[data-remove-point]').forEach(button => {
            button.addEventListener('click', () => {
                readDraftFromForm();
                draft.calibration.points.splice(Number(button.dataset.removePoint), 1);
                setDirty(true);
                render();
            });
        });
        bodyEl.querySelectorAll('[data-use-current]').forEach(button => {
            button.addEventListener('click', async () => {
                button.disabled = true;
                try {
                    const position = await api(`/api/astro_ptz/${encodeURIComponent(current)}/position`);
                    readDraftFromForm();
                    draft.framing[button.dataset.useCurrent] = {
                        tilt: Number(position.tilt.toFixed(3)),
                        zoom: Number((position.zoom ?? 0).toFixed(3)),
                    };
                    setDirty(true);
                    render();
                } catch (error) {
                    say(`Couldn't read the camera position: ${error.message}`, 'error');
                    button.disabled = false;
                }
            });
        });
        const landmark = document.getElementById('sunLandmark');
        const bearingInput = document.getElementById('sunPointBearing');
        const labelInput = document.getElementById('sunPointLabel');
        landmark.addEventListener('change', () => {
            const info = overview.cameras[current];
            if (landmark.value && landmark.value !== 'custom') {
                const [lat, lon] = landmark.value.split(',').map(Number);
                bearingInput.value = bearing(info.lat, info.lon, lat, lon).toFixed(1);
                if (!labelInput.value) {
                    labelInput.value = landmark.options[landmark.selectedIndex].text;
                }
            } else {
                bearingInput.value = '';
            }
        });
        document.getElementById('sunAddPoint').addEventListener('click', async event => {
            const info = overview.cameras[current];
            const raw = bearingInput.value.trim();
            let azimuth;
            const parts = raw.split(',').map(part => Number(part.trim()));
            if (parts.length === 2 && parts.every(Number.isFinite)) {
                azimuth = bearing(info.lat, info.lon, parts[0], parts[1]);
            } else {
                azimuth = Number(raw);
            }
            if (!raw || !Number.isFinite(azimuth)) {
                say('Enter a bearing in degrees, or a latitude, longitude.', 'error');
                return;
            }
            event.target.disabled = true;
            try {
                const position = await api(`/api/astro_ptz/${encodeURIComponent(current)}/position`);
                readDraftFromForm();
                draft.calibration.points.push({
                    label: labelInput.value.trim(),
                    azimuth: ((azimuth % 360) + 360) % 360,
                    pan: position.pan,
                });
                setDirty(true);
                say(`Added a point at ${azimuth.toFixed(1)}° (pan ${position.pan.toFixed(3)}). Save to keep it.`, 'success');
                render();
            } catch (error) {
                say(`Couldn't read the camera position: ${error.message}`, 'error');
                event.target.disabled = false;
            }
        });
        document.getElementById('sunAim').addEventListener('click', async event => {
            readDraftFromForm();
            const kind = document.getElementById('sunTestKind').value;
            const saved = draft.framing[kind] || (kind === 'moonrise' ? draft.framing.sunrise : null) || {};
            const frame = saved.tilt != null && saved.zoom != null ? saved : { tilt: null, zoom: null };
            const result = document.getElementById('sunTestResult');
            event.target.disabled = true;
            result.textContent = 'Moving...';
            try {
                const moved = await api(`/api/astro_ptz/${encodeURIComponent(current)}/aim`, {
                    method: 'POST',
                    body: JSON.stringify({
                        azimuth: Number(document.getElementById('sunTestBearing').value),
                        tilt: frame.tilt,
                        zoom: frame.zoom,
                        settings: draft,
                    }),
                });
                result.textContent = `Sent the camera to ${fmtDeg(moved.azimuth)} (pan ${moved.pan.toFixed(3)})${frame.tilt == null ? `, keeping its current tilt and zoom (no ${kind} framing yet)` : ''}. Check the live view.`;
            } catch (error) {
                result.textContent = `Couldn't aim: ${error.message}`;
            } finally {
                event.target.disabled = false;
            }
        });
    }

    select.addEventListener('change', () => {
        if (dirty && !window.confirm('Discard unsaved sun tracking changes?')) {
            select.value = current;
            return;
        }
        current = select.value;
        draft = freshDraft(overview.cameras[current].settings);
        setDirty(false);
        render();
    });

    saveBtn.addEventListener('click', async () => {
        readDraftFromForm();
        saveBtn.disabled = true;
        try {
            await api(`/api/astro_ptz/${encodeURIComponent(current)}`, {
                method: 'PUT',
                body: JSON.stringify(draft),
            });
            say(`Sun tracking saved for ${current}.`, 'success');
            setDirty(false);
            await load(true);
        } catch (error) {
            say(`Couldn't save sun tracking: ${error.message}`, 'error');
            saveBtn.disabled = false;
        }
    });

    refreshBtn.addEventListener('click', () => load(true));
    load(false);
    setInterval(() => {
        if (!dirty && document.visibilityState === 'visible') {
            load(true);
        }
    }, 60000);
})();
