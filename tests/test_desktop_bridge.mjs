import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

const bridgeSource = readFileSync(new URL('../ogygia/desktop_bridge.js', import.meta.url), 'utf8');

function fixture() {
    const calls = [];
    const context = vm.createContext({calls}, {codeGeneration: {strings: false, wasm: false}});
    vm.runInContext(`
        window = {pywebview: {
            api: {}, _returnValuesCallbacks: {},
            _checkValue: function (name, resolve, reject, id) {
                this._returnValuesCallbacks[name][id] = function (response) {
                    delete window.pywebview._returnValuesCallbacks[name][id];
                    const result = JSON.parse(response.value);
                    if (response.isError) {
                        const error = new Error(result.message);
                        error.name = result.name;
                        reject(error);
                    } else resolve(result);
                };
            },
            _jsApiCallback: function (name, parameters, id) {
                calls.push({name, parameters, id});
            }
        }};
    `, context);
    vm.runInContext(bridgeSource, context);
    return {context, calls};
}

test('desktop API closures resolve nested/vararg calls with dynamic compilation disabled', async () => {
    const {context, calls} = fixture();
    assert.throws(() => vm.runInContext('new Function("return 1")', context), /Code generation from strings disallowed/);
    vm.runInContext(`window.pywebview._createApi([
        {func: 'load_remote_profile', params: []},
        {func: 'nested.save', params: ['values', 'default']}
    ])`, context);
    const argumentsList = [{text: 'árvíz\n"quote"'}, null, [1, true]];
    const result = vm.runInContext(`window.pywebview.api.nested.save(...${JSON.stringify(argumentsList)})`, context);
    assert.equal(calls[0].name, 'nested.save');
    assert.deepEqual(JSON.parse(JSON.stringify(calls[0].parameters)), [{text: 'árvíz\n"quote"'}, null, [1, true]]);
    const callback = `window.pywebview._returnValuesCallbacks["nested.save"][${JSON.stringify(calls[0].id)}]`;
    vm.runInContext(`${callback}({value: '{"trusted":true,"nested":[1,null]}'})`, context);
    assert.deepEqual(JSON.parse(JSON.stringify(await result)), {trusted: true, nested: [1, null]});
    assert.equal(vm.runInContext('Object.keys(window.pywebview._returnValuesCallbacks["nested.save"]).length', context), 0);
    assert.equal(typeof vm.runInContext('window.pywebview.api.load_remote_profile()', context).then, 'function');
    assert.equal(calls[1].name, 'load_remote_profile');
    assert.equal(calls[1].parameters.length, 0);
});

test('desktop API promise rejects Python errors without eval', async () => {
    const {context, calls} = fixture();
    vm.runInContext(`window.pywebview._createApi([{func:'forget_remote_profile', params:[]}])`, context);
    const promise = vm.runInContext('window.pywebview.api.forget_remote_profile()', context);
    const rejection = assert.rejects(promise, {name: 'ClientSettingsError', message: 'Keyring is locked'});
    vm.runInContext(`window.pywebview._returnValuesCallbacks["forget_remote_profile"][${JSON.stringify(calls[0].id)}]({
        isError: true, value: '{"name":"ClientSettingsError","message":"Keyring is locked"}'
    })`, context);
    await rejection;
});
