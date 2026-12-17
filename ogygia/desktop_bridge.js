/* pywebview 6.2.1 CSP compatibility: ordinary closures replace new Function.
 * Injected after pywebview's API helpers and before finish.js creates the API.
 * The native transport, callback IDs, promises and JSON protocol stay upstream.
 */
window.pywebview._createApi = function (functions) {
    functions.forEach(function (entry) {
        const fullName = entry.func;
        const hierarchy = fullName.split('.');
        const name = hierarchy.pop();
        const target = hierarchy.reduce(function (object, key) {
            if (!object[key]) object[key] = {};
            return object[key];
        }, window.pywebview.api);
        target[name] = function () {
            const id = (Math.random() + '').substring(2);
            const promise = new Promise(function (resolve, reject) {
                window.pywebview._checkValue(fullName, resolve, reject, id);
            });
            window.pywebview._jsApiCallback(fullName, Array.prototype.slice.call(arguments), id);
            return promise;
        };
        window.pywebview._returnValuesCallbacks[fullName] = {};
    });
};

// This bridge is installed only by the Linux native launcher.
if (typeof window.addEventListener === 'function') {
    window.addEventListener('pywebviewready', function () {
        document.documentElement.style.colorScheme = 'dark';
        const description = document.getElementById('trustRemoteDeviceDescription');
        if (description) description.textContent = 'Save this password or API key in your Linux desktop keyring. Anyone using this unlocked desktop account can use this sign-in.';
    });
}
