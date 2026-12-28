from pathlib import Path
import hashlib, json, gzip, shutil, datetime, os, re, sys

# 服务器端部署脚本：在 jycloud 上以 root 运行
# 输入：/tmp/jy-offline-main.js（新 bundle）、/tmp/jy-offline-manifest.json（manifest）
# 行为：把 index.html 中当前引用的 bundle 名替换为新 bundle（原子替换，自动备份，含回滚说明）
root = Path('/var/www/jy-fusion-candidate')
idx = root / 'index.html'
m = json.loads(Path('/tmp/jy-offline-manifest.json').read_text())
b = Path('/tmp/jy-offline-main.js').read_bytes()

assert hashlib.sha256(b).hexdigest() == m['sha256'], 'bundle hash mismatch'
s = idx.read_bytes()
refs = re.findall(rb'main\.[0-9a-f]+[\w.-]*\.js', s)
assert len(refs) == 1, 'index.html bundle ref not unique: %r' % refs
old_name = refs[0]
new_name = m['filename'].encode()
if old_name != new_name:
    old_file = root / 'static/js' / old_name.decode()
    backup = Path('/opt/greenhouse/backups') / ('offline-banner-' + datetime.datetime.now().strftime('%Y%m%d-%H%M%S'))
    backup.mkdir(parents=True, exist_ok=True)
    shutil.copy2(idx, backup / 'index.html')
    if old_file.exists():
        shutil.copy2(old_file, backup / old_name.decode())

    new = root / 'static/js' / m['filename']
    new.write_bytes(b)
    os.chmod(new, 0o644)
    z = Path(str(new) + '.gz')
    z.write_bytes(gzip.compress(b, compresslevel=9, mtime=0))
    os.chmod(z, 0o644)
    os.utime(z, (new.stat().st_atime, new.stat().st_mtime))

    tmp = root / 'index.html.offline.tmp'
    tmp.write_bytes(s.replace(old_name, new_name))
    os.chmod(tmp, 0o644)
    os.replace(tmp, idx)
    print('PASS deployed ' + m['filename'] + ' (was ' + old_name.decode() + ')')
    print('BACKUP ' + str(backup))
    print('ROLLBACK: sudo cp ' + str(backup / 'index.html') + ' ' + str(idx))
else:
    print('SKIP already deployed ' + m['filename'])
