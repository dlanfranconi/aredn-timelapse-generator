// Which launch plans use each camera, for the overview table in the admin.
// Kept out of app.js so it can be tested under node.

// Same rule as _bool_config(plan.get("enabled"), True) in launch_workflow.py.
function launchPlanEnabled(plan) {
    const value = plan.enabled;
    if (value === undefined || value === null || value === '') {
        return true;
    }
    if (typeof value === 'boolean' || typeof value === 'number') {
        return Boolean(value);
    }
    return ['1', 'true', 'yes', 'on'].includes(String(value).trim().toLowerCase());
}

const isObject = value => Boolean(value) && typeof value === 'object' && !Array.isArray(value);

// Saved plan cameras the server would use: like _plan_actions in launch_workflow.py,
// skip names missing from config.cameras and entries that are not mappings.
function savedPlanCameras(plan, configuredCameras) {
    const cameras = isObject(plan) && isObject(plan.cameras) ? plan.cameras : {};
    return Object.keys(cameras).filter(name => configuredCameras.includes(name) && isObject(cameras[name]));
}

// openPlanId's cameras come from the ticked boxes, since they may be unsaved.
function launchCameraPlanUse(plans, openPlanId, openPlanCameras, configuredCameras) {
    const planIds = Object.keys(plans);
    if (openPlanId && !planIds.includes(openPlanId)) {
        planIds.push(openPlanId);
    }
    const byCamera = {};
    planIds.forEach(planId => {
        const cameras = planId === openPlanId
            ? openPlanCameras
            : savedPlanCameras(plans[planId], configuredCameras);
        cameras.forEach(camera => {
            (byCamera[camera] = byCamera[camera] || []).push(planId);
        });
    });
    // The open plan is saved with enabled: true, whatever it held before.
    const enabled = planId => planId === openPlanId || launchPlanEnabled(isObject(plans[planId]) ? plans[planId] : {});
    return {
        planIds,
        disabledPlanIds: planIds.filter(planId => !enabled(planId)),
        rows: Object.keys(byCamera).sort().map(camera => ({
            camera,
            plans: byCamera[camera],
            doubled: byCamera[camera].filter(enabled).length > 1,
        })),
    };
}

if (typeof module === 'object') {
    module.exports = { launchCameraPlanUse };
}
