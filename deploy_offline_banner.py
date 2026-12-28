from pathlib import Path
import hashlib, json, gzip, shutil, datetime, os, sys

# 服务器端部署脚本：在 jycloud 上运行
# 用法：先把 main.0bd4f147.offline-banner.js 与 manifest-offline-banner.json 放到 /tmp/jy-offline-{main.js,manifest.json}
root = Path('/var/www/jy-fusion-candidate')
idx = root / 'index.html'
m = json.loads(Path('/tmp/jy-offline-manifest.json').read_text())
b = Path('/tmp/jy-offline-main.js').read_bytes()

assert hashlib.sha256(b).hexdigest() == m['sha256'], 'bundle hash mismatch'
s = idx.read_bytes()
old = root / 'static/js/main.87344e40.gallery-trends.js'
assert s.count(old.name.encode()) == 1, 'index.html anchor not unique'

backup = Path('/opt/greenhouse/backups') / ('offline-banner-' + datetime.datetime.now().strftime('%Y%m%d-%H%M%S'))
backup.mkdir(parents=True)
shutil.copy2(idx, backup / 'index.html')
shutil.copy2(old, backup / old.name)

new = root / 'static/js' / m['filename']
new.write_bytes(b)
os.chmod(new, 0o644)
z = Path(str(new) + '.gz')
z.write_bytes(gzip.compress(b, compresslevel=9, mtime=0))
os.chmod(z, 0o644)
os.utime(z, (new.stat().st_atime, new.stat().st_mtime))

tmp = root / 'index.html.offline.tmp'
tmp.write_bytes(s.replace(old.name.encode(), new.name.encode()))
os.chmod(tmp, 0o644)
os.replace(tmp, idx)

# 回滚命令（如需）：
#   cp <backup>/index.html /var/www/jy-fusion-candidate/index.html
print('PASS deployed ' + m['filename'])
print('BACKUP ' + str(backup))
