// Run with: node --test tests/js/*.test.js
const test = require('node:test');
const assert = require('node:assert/strict');
const { launchCameraPlanUse } = require('../../src/fenetre/static/admin/launch_overview.js');

const configured = ['Cuesta-PTZ', 'Cuesta-South', 'Tep-PTZ', 'X'];

const plans = {
    'vandenberg-spacex': { cameras: { 'Cuesta-PTZ': {}, 'Tep-PTZ': {} } },
    'vandenberg-spacex-sd': { cameras: { 'Cuesta-South': {}, 'Tep-PTZ': {} } },
    'old-plan': { enabled: false, cameras: { 'Cuesta-South': {} } },
};

test('lists each used camera with its plans, sorted by name', () => {
    const use = launchCameraPlanUse(plans, 'vandenberg-spacex', ['Cuesta-PTZ', 'Tep-PTZ'], configured);
    assert.deepEqual(use.planIds, ['vandenberg-spacex', 'vandenberg-spacex-sd', 'old-plan']);
    assert.deepEqual(use.rows.map(row => [row.camera, row.plans]), [
        ['Cuesta-PTZ', ['vandenberg-spacex']],
        ['Cuesta-South', ['vandenberg-spacex-sd', 'old-plan']],
        ['Tep-PTZ', ['vandenberg-spacex', 'vandenberg-spacex-sd']],
    ]);
});

test('a camera in two enabled plans is doubled; a disabled plan does not count', () => {
    const use = launchCameraPlanUse(plans, 'vandenberg-spacex', ['Cuesta-PTZ', 'Tep-PTZ'], configured);
    const doubled = Object.fromEntries(use.rows.map(row => [row.camera, row.doubled]));
    assert.deepEqual(doubled, { 'Cuesta-PTZ': false, 'Cuesta-South': false, 'Tep-PTZ': true });
    assert.deepEqual(use.disabledPlanIds, ['old-plan']);
});

test('the open plan uses the ticked boxes, not the saved config', () => {
    const use = launchCameraPlanUse(plans, 'vandenberg-spacex', ['Cuesta-South'], configured);
    assert.deepEqual(use.rows.map(row => [row.camera, row.plans, row.doubled]), [
        ['Cuesta-South', ['vandenberg-spacex', 'vandenberg-spacex-sd', 'old-plan'], true],
        ['Tep-PTZ', ['vandenberg-spacex-sd'], false],
    ]);
});

test('a new, unsaved open plan gets its own column', () => {
    const use = launchCameraPlanUse({}, 'vandenberg-ula', ['Cuesta-PTZ'], configured);
    assert.deepEqual(use.planIds, ['vandenberg-ula']);
    assert.deepEqual(use.rows, [{ camera: 'Cuesta-PTZ', plans: ['vandenberg-ula'], doubled: false }]);
});

test('enabled written as a false string counts as disabled, like the server', () => {
    const use = launchCameraPlanUse(
        { a: { cameras: { X: {} } }, b: { enabled: 'off', cameras: { X: {} } } },
        'a',
        ['X'],
        configured,
    );
    assert.equal(use.rows[0].doubled, false);
});

test('entries the server ignores are left out, like _plan_actions', () => {
    const use = launchCameraPlanUse(
        {
            a: { cameras: { X: {}, Gone: {}, Bare: null } },
            b: { cameras: { X: true, Gone: {} } },
            c: { cameras: ['X'] },
        },
        'open',
        [],
        ['X', 'Bare'],
    );
    assert.deepEqual(use.rows, [{ camera: 'X', plans: ['a'], doubled: false }]);
});
