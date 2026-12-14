// Run with: node --test tests/js/*.test.js
const test = require('node:test');
const assert = require('node:assert/strict');
const { selectCamerasForPage } = require('../../src/fenetre/static/public/camera_filter.js');

const cameras = [
    { id: 'Tep-PTZ', title: 'Tep PTZ' },
    { title: 'Ridge' },
    { id: 'AK6DM-Home' },
];

test('no camera parameter shows every camera', () => {
    assert.deepEqual(selectCamerasForPage(cameras, ''), { cameras, onlyCamera: null });
    assert.deepEqual(selectCamerasForPage(cameras, '?other=1'), { cameras, onlyCamera: null });
    assert.deepEqual(selectCamerasForPage(cameras, '?camera='), { cameras, onlyCamera: null });
});

test('camera parameter keeps only the matching camera by id', () => {
    assert.deepEqual(selectCamerasForPage(cameras, '?camera=Tep-PTZ'), {
        cameras: [cameras[0]],
        onlyCamera: 'Tep-PTZ',
    });
});

test('cameras without an id match by title, URL-decoded', () => {
    assert.deepEqual(selectCamerasForPage(cameras, '?camera=Ridge').cameras, [cameras[1]]);
    assert.deepEqual(
        selectCamerasForPage([{ title: 'Big Sur' }], '?camera=Big%20Sur').cameras,
        [{ title: 'Big Sur' }],
    );
});

test('unknown or hidden camera gives an empty list, not every camera', () => {
    assert.deepEqual(selectCamerasForPage(cameras, '?camera=Nope'), {
        cameras: [],
        onlyCamera: 'Nope',
    });
});

test('match is exact, not a prefix or case-insensitive', () => {
    assert.deepEqual(selectCamerasForPage(cameras, '?camera=tep-ptz').cameras, []);
    assert.deepEqual(selectCamerasForPage(cameras, '?camera=Tep').cameras, []);
});
