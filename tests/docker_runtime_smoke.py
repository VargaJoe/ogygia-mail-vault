import json, os, platform, subprocess, sys, time, urllib.request
from pathlib import Path
subprocess.run([sys.executable, 'scripts/check_sqlcipher_runtime.pyc'], check=True)
expected = os.environ['EXPECTED_ARCH']
assert platform.machine().lower() in ({'amd64': {'x86_64', 'amd64'}, 'arm64': {'aarch64', 'arm64'}}[expected]), platform.machine()
assert Path('/app/ogygia/static/index.html').is_file()
subprocess.run([sys.executable, 'scripts/distribution_terms.pyc', '--image'], check=True)
assert not list(Path('/app').rglob('*.cbox')) and not Path('/app/.env').exists(), 'Private data in image'
env = dict(os.environ, OGYGIA_HOST='127.0.0.1', OGYGIA_VAULT_PATH='/data/smoke.cbox', OGYGIA_VAULT_DIR='/data', OGYGIA_NO_BROWSER='1')
server = subprocess.Popen([sys.executable, '-m', 'ogygia.main'], env=env)
try:
    deadline = time.monotonic() + 120
    while True:
        try:
            with urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3) as response:
                assert response.status == 200
            break
        except (OSError, TimeoutError):
            if server.poll() is not None or time.monotonic() >= deadline:
                raise RuntimeError('Server failed to become ready')
            time.sleep(1)
    for url, local in [('/', 'index.html'), ('/static/app.css', 'app.css'), ('/static/brand/ogygia-lockup.svg', 'brand/ogygia-lockup.svg')]:
        with urllib.request.urlopen('http://127.0.0.1:8000' + url, timeout=10) as response:
            actual = response.read()
        assert actual == Path('/app/ogygia/static', local).read_bytes(), 'HTTP asset differs: ' + url
    print(json.dumps({'platform': 'linux/' + expected, 'sqlcipher': 'passed', 'http_health_and_ui': 'passed'}))
finally:
    server.terminate()
    try:
        server.wait(timeout=15)
    except subprocess.TimeoutExpired:
        server.kill()
        server.wait(timeout=5)
