// Single-camera view (list.html?camera=NAME). Kept out of list.js so it can be
// tested under node: list.js touches the DOM as soon as it loads.
function selectCamerasForPage(cameras, search) {
    const onlyCamera = new URLSearchParams(search).get('camera') || null;
    if (!onlyCamera) {
        return { cameras, onlyCamera };
    }
    // Same id rule as cameraId() in list.js.
    return { cameras: cameras.filter(camera => (camera.id || camera.title) === onlyCamera), onlyCamera };
}

if (typeof module === 'object') {
    module.exports = { selectCamerasForPage };
}
