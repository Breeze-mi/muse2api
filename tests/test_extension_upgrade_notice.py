from pathlib import Path
import json
root=Path(__file__).resolve().parents[1]
v=json.loads((root/'version.json').read_text())
m=json.loads((root/'extension/manifest.json').read_text())
assert m['version']=='1.0.3'
assert m['version'] in '\n'.join(v['highlights']) and m['version'] in '\n'.join(v['highlights_en'])
zh, en = '\n'.join(v['highlights']), '\n'.join(v['highlights_en'])
assert '手动' in zh or '无需升级' in zh
assert 'every browser profile' in en or 'unchanged' in en
html=(root/'admin.html').read_text()
assert 'id="extensionUpgradeNotice"' in html and '"extension-upgrade-notice":' in html
assert 'href="/admin/extension"' in html
assert "releases/download/" not in html.split('id="extensionUpgradeNotice"', 1)[1].split('</div>', 1)[0]
assert 'id="extensionVersion"' in (root/'extension/popup.html').read_text()
assert '@version      1.1.2' in (root/'tools/muse2api_cookie_importer.user.js').read_text()
print('PASS: bilingual upgrade notice, version badge, release instructions and download link')
