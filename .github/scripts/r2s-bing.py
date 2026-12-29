#!/usr/bin/env python3
"""Build and verify the same firmware defaults in a new build and an existing R2S image."""
import hashlib, json, os, re, shutil, stat, struct, subprocess as sp, sys, tempfile
from pathlib import Path as P

CONFIG = 'etc/config/argon'
RPC = 'usr/libexec/rpcd/luci.argon_wallpaper'
LAN = 'etc/uci-defaults/99-r2s-lan'
CORE = 'etc/openclash/core/clash_meta'
OC_SHA = '9cb3180fe12147a5d70b46c40686f692cc8e9a4d88848c8da2dcbaf5908a7eb8'
STOCK = {CONFIG: 'f6be7f9185364dd8a7646c4c2e43a1ce3b44ce6664828c08df723f222137f233',
         RPC: '263e53dec20ce823993194ba28c5b774dfca793c964c211c231200a653b88426'}
LAN_TEXT = """#!/bin/sh
uci -q delete network.lan.ipaddr
uci add_list network.lan.ipaddr='192.168.6.1/24'
uci commit network
uci set luci.main.mediaurlbase='/luci-static/argon'
uci commit luci
exit 0
"""
def sha(data):
    return hashlib.sha256(data).hexdigest()

def check(ok, msg):
    if not ok:
        raise RuntimeError(msg)

def once(s, old, new):
    check(s.count(old) == 1, 'Unexpected template at ' + old[:50])
    return s.replace(old, new)

def argon(source):
    for key, expected in STOCK.items():
        check(sha(source[key]) == expected, 'Wrong Argon source revision: ' + key)
    conf = once(source[CONFIG].decode(), "option online_wallpaper 'none'", "option online_wallpaper 'bing'")
    s = source[RPC].decode()
    start = s.index('\tbing)\n')
    end = s.index('\tghser)', start)
    # Only cache image paths from Bing. Argon falls back to bg1.webp on failure.
    s = s[:start] + r"""	bing)
		wget -T3 -qO- 'https://www.bing.com/HPImageArchive.aspx?format=js&idx=0&n=8&mkt=zh-CN' |
			jsonfilter -qe '@.images[*].url' |
			awk '/^\/th[?]id=OHR[.]/ && !/[[:space:]<>"]/ {print "https://www.bing.com" $0}'
		;;
""" + s[end:]
    picker = r"""pick_url() {
	if [ "$WEB_PIC_SRC" != bing ]; then cat; return; fi
	local seed
	seed="$(hexdump -n 2 -e '1/2 "%u"' /dev/urandom 2>/dev/null)"
	awk -v seed="${seed:-0}" 'NF {urls[++n]=$0} END {if(n) print urls[1 + (seed % n)]}'
}

"""
    s = once(s, 'try_update() {', picker + 'try_update() {')
    s = once(s, 'json_add_string "url" "$(cat "$CACHE")"', 'json_add_string "url" "$(pick_url < "$CACHE")"')
    s = once(s, 'json_add_string "url" "$(try_update)"', 'json_add_string "url" "$(try_update | pick_url)"')
    sp.run(['sh','-n'],input=s.encode(),check=True)
    return {CONFIG:conf.encode(), RPC:s.encode(), LAN:LAN_TEXT.encode()}

def run(*a, **kw):
    return sp.run(a,check=True,**kw)

def fetch(url, path, expected):
    run('curl','--retry','4','--max-time','90','-fsSL',url,'-o',path)
    check(sha(P(path).read_bytes()) == expected, 'Unexpected upstream digest: ' + str(path))

def check_core(path):
    check(sha(path.read_bytes()) == OC_SHA, 'Incorrect OpenClash core')
    version = sp.check_output(['qemu-aarch64',path,'-v'],timeout=40,text=True,stderr=sp.STDOUT)
    print(version.strip(), flush=True)
    check('alpha-gbc76c13' in version and 'arm64' in version.lower(), 'Unexpected version')
    return version.splitlines()[0]

def prepare():
    root = P('openwrt')
    theme = root/'feeds/luci/themes/luci-theme-argon/root'
    data = argon({k:(theme/k).read_bytes() for k in STOCK})
    overlay = root/'files'
    for k,v in data.items():
        path = overlay/k
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(v)
        path.chmod(0o644 if k==CONFIG else 0o755)
    src = P(os.environ['RUNNER_TEMP'])/'clash-linux-arm64.tar.gz'
    fetch('https://raw.githubusercontent.com/vernesong/OpenClash/10649bf295013b4d219276962ebb8a900678de6d/master/meta/clash-linux-arm64.tar.gz',src,
          'aae510c46001b8784b1480be94c3c740db9b387e5419604abaafa4189cd99c6d')
    core = overlay/CORE
    core.parent.mkdir(parents=True,exist_ok=True)
    core.write_bytes(sp.check_output(['tar','-xOzf',src]))
    core.chmod(0o755)
    check_core(core)
    print('Argon Bing, LAN /24, ARM64 OpenClash overlay ready',flush=True)

def extract_image(fw, image, meta, work):
    disk = work/'disk'
    with disk.open('wb') as out:
        with sp.Popen([fw,'-T','-i',meta,image],stdout=sp.PIPE) as p:
            run('gzip','-dc',stdin=p.stdout,stdout=out)
            check(p.wait()==0,'fwtool failed')
    d = json.loads(meta.read_text())
    check('friendlyarm,nanopi-r2s' in d['supported_devices'] and d['version']['target']=='rockchip/armv8'
          and d['version']['version'].startswith('25.12'), 'Unexpected device')
    with disk.open('rb') as f:
        mbr = f.read(512)
    check(mbr[510:512]==b'\x55\xaa' and mbr[466]==0x83 and struct.unpack_from('<II',mbr,470)==(131072,2097152),
          'Unexpected root partition')
    # Squashfs partitions may be sparsely padded at the end.
    part = work/'part'
    run('dd','if='+str(disk),'of='+str(part),'bs=1M','skip=64','count=1024','status=none')
    return part

def readfile(part, kind, key):
    if kind=='ext4':
        dest = part.parent/'readback'
        dest.unlink(missing_ok=True)
        run('debugfs','-R','dump /'+key+' '+str(dest),part,stderr=sp.DEVNULL)
        check(dest.is_file(), 'Missing ext4 file: '+key)
        return dest.read_bytes()
    return sp.check_output(['unsquashfs','-cat',part,key])

def verify_root(part, kind, data):
    if kind=='ext4':
        run('e2fsck','-fn',part)
        mode = sp.check_output(['debugfs','-R','stat /'+CORE,part],text=True,stderr=sp.DEVNULL)
        check(re.search(r'Mode:\s+0?755',mode), 'Not executable')
    for path,value in data.items():
        check(readfile(part,kind,path)==value,kind+' unexpected file: '+path)
    reboot = readfile(part,kind,'etc/config/autoreboot')
    check(b"option enabled '0'" in reboot,'Unexpected schedule')
    for k in ['www/luci-static/resources/view/autoreboot.js','www/luci-static/resources/view/argon-config.js',
              'www/luci-static/argon/img/bg1.webp','etc/init.d/autoreboot','usr/lib/lua/luci/i18n/autoreboot.zh-cn.lmo',
              'usr/bin/vlmcsd','usr/bin/uugamebooster','usr/bin/xray','usr/bin/sing-box']:
        blob = readfile(part,kind,k)
        check(len(blob)>0,k)
        if k.startswith('usr/bin/'):
            check(blob[:4]==b'\x7fELF' and blob[18:20]==b'\xb7\0','Not ARM64 '+k)
    core = part.parent/'clash_meta'
    core.write_bytes(readfile(part,kind,CORE))
    core.chmod(0o755)
    version = check_core(core)
    print('Verified',kind,version,'192.168.6.1/24, Bing, scheduled reboot off, KMS, UU, Xray, Sing-box')

def verify():
    out = P(os.environ['OUT'])
    overlay = P('openwrt/files')
    data = {p:(overlay/p).read_bytes() for p in (CONFIG,RPC,LAN)}
    [manifest] = out.glob('*-friendlyarm_nanopi-r2s.manifest')
    report = P('report')
    shutil.copy(manifest,report)
    installed = {l.split()[0] for l in manifest.read_text().splitlines() if l.strip()}
    (report/'installed.txt').write_text(''.join(k+'\n' for k in sorted(installed)))
    missing = set((report/'required.txt').read_text().split())-installed
    check(not missing, 'Missing: '+str(sorted(missing)))
    run('bash','-c','! grep -Ef report/forbidden.txt report/installed.txt')
    fw = P('openwrt/staging_dir/host/bin/fwtool')
    hashes = {n.lstrip('*/.'):sh for sh,n in (l.split() for l in (out/'sha256sums').read_text().splitlines() if l.strip())}
    for kind in ('ext4','squashfs'):
        image = out/(manifest.stem+'-'+kind+'-sysupgrade.img.gz')
        check(sha(image.read_bytes())==hashes[image.name],'Image checksum mismatch')
        with tempfile.TemporaryDirectory() as work:
            part = extract_image(fw,image,report/(kind+'.json'),P(work))
            verify_root(part,kind,data)
        with (report/'SHA256SUMS').open('a') as f:
            print(hashes[image.name],image.name,sep='  ',file=f)
    print('Ext4 and squashfs verified')

def build_fwtool():
    sums = {'fwtool.c':'60da62488110e201e9798b803e659596bd4c8be5e3985f43d30cd62cfa8f77ad',
            'crc32.h':'3b6bf7bfbf2630a99865de82bba980fbe7fe570af145b3f98de3309c27d1e0f2',
            'fwimage.h':'a554fa14e95b9f45c25104d4af4dac7b15cc813e735f0e46405620ac3015a9fa',
            'utils.h':'966073d050dd0ab1fb83ab37e0e802cbc337682df19c0e6adc9a68a2564a0974'}
    for name,digest in sums.items():
        fetch('https://raw.githubusercontent.com/openwrt/fwtool/04cd252e4e9394ffacd51f56f1f124abc534f715/'+name,name,digest)
    run('cc','-O2','fwtool.c','-o','fwtool')
    return P.cwd()/'fwtool'

def smoke_bing(part, rpc):
    # Use the actual router's jsonfilter and BusyBox applets, with offline Bing fixtures.
    root = P.cwd()/'arm'
    for key in ('lib/libc.so','lib/libgcc_s.so.1','lib/libubox.so.20260213',
                'usr/lib/libjson-c.so.5.4.0','usr/bin/jsonfilter','bin/busybox'):
        dest = root/key
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(readfile(part,'ext4',key))
        dest.chmod(0o755)
    (root/'lib/ld-musl-aarch64.so.1').symlink_to('libc.so')
    (root/'usr/lib/libjson-c.so.5').symlink_to('libjson-c.so.5.4.0')
    script = rpc.decode()
    code = script[script.index('fetch_pic_url()'):script.index('try_update()')]
    probe = r"""
set -e
WEB_PIC_SRC=bing
wget() { cat fixture; }
jsonfilter() { qemu-aarch64 -L "$PWD/arm" ./arm/usr/bin/jsonfilter "$@"; }
awk() { qemu-aarch64 -L "$PWD/arm" ./arm/bin/busybox awk "$@"; }
hexdump() { qemu-aarch64 -L "$PWD/arm" ./arm/bin/busybox hexdump "$@"; }
fetch_pic_url > urls
test "$(wc -l < urls)" = 3
for i in 0 1 2; do
  printf "\\$i\\0" > seed
  hexdump() { qemu-aarch64 -L "$PWD/arm" ./arm/bin/busybox hexdump -n 2 -e '1/2 "%u"' seed; }
  got=$(pick_url < urls)
  echo "Bing $i $got"
  test "$got" = "https://www.bing.com/th?id=OHR.Test$i.jpg&pid=hp"
done
"""
    fixture = {'images':[{'url':'/th?id=OHR.Test%d.jpg&pid=hp'%i} for i in range(3)]+[{'url':'//other.invalid'}]}
    P('fixture').write_text(json.dumps(fixture))
    run('bash','-o','pipefail','-c',code+probe,timeout=45)


def quick():
    # Only the independently verified AutoReboot + Meta build is accepted here.
    source = P('src/R2S-25.12-LAN24-Meta-Reboot-ext4.img.gz')
    check(sha(source.read_bytes())=='20ea2f6dd4b22c202d73940b30e102241cae6ab86985698cd0fb5d86a7c312bd','Wrong input')
    fw = build_fwtool()
    work = P.cwd()
    meta = work/'meta.json'
    part = extract_image(fw,source,meta,work)
    data = argon({path:readfile(part,'ext4',path) for path in STOCK})
    edits=[]
    for j,path in enumerate(STOCK):
        name = 'new'+str(j)
        P(name).write_bytes(data[path])
        edits.extend(['rm /'+path,'write '+name+' /'+path,
                      'set_inode_field /'+path+' mode '+('0100755' if path==RPC else '0100644')])
    P('commands').write_text('\n'.join(edits)+'\n')
    run('debugfs','-w','-f','commands',part)
    run('e2fsck','-fn',part)
    run('dd','if='+str(part),'of=disk','bs=1M','seek=64','conv=notrunc','status=none')
    out = P('ready')
    out.mkdir(exist_ok=True)
    image = out/'R2S-25.12-Argon-Bing-Reboot-Meta-ext4.img.gz'
    with image.open('wb') as w:
        run('gzip','-n','-6','-c','disk',stdout=w)
    run(fw,'-I',meta,image)
    part = extract_image(fw,image,P('check.json'),work)
    check(meta.read_bytes()==P('check.json').read_bytes(),'Metadata mismatch')
    verify_root(part,'ext4',data)
    smoke_bing(part,data[RPC])
    (out/'SHA256SUMS').write_text(sha(image.read_bytes())+'  '+image.name+'\n')

if __name__=='__main__':
    {'prepare':prepare, 'verify':verify, 'quick':quick}[sys.argv[1]]()
