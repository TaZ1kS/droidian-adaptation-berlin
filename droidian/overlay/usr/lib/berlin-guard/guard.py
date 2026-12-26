#!/usr/bin/python3 -B
import os,sys,hashlib,fcntl,struct,stat,runpy,re
from pathlib import Path
def require(ok):
    if not ok: raise RuntimeError("EFS protection verification failed")
wifi='/usr/lib/berlin/wifi.py'
def sources():
    for path,h in [(wifi,'3bee3eab6af16cbd414b615bb81cb98d3ff1fad7178b1122175eac9b984b7805'),
                   ('/usr/lib/berlin/android-helpers.sh','9983fa44869ae13d4da8e272b5445d0ad432cd92a8aaec677600e5b74574bbb0')]:
        require(hashlib.sha256(Path(path).read_bytes()).hexdigest()==h)
    config=Path('/var/lib/lxc/android/config').read_text()
    boot=Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    require(bool(re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}',boot)))
    line='lxc.mount.entry = /dev/ashmem dev/ashmem'+boot+' none bind,create=file 0 0'
    require(config.splitlines().count(line)==1)
    config=config.replace(line,'lxc.mount.entry = /dev/ashmem dev/ashmem<BOOT_ID> none bind,create=file 0 0')
    require(hashlib.sha256(config.encode()).hexdigest()=='29ab7a1da77900977fcc011e5a577725ffc1caca815001d9320473516883e0e5')
_LUN_BASELINE={}
def verify(w):
    w['counters']()
    require(int(Path('/sys/class/block/sdf14/stat').read_text().split()[4])==0)
    cur={n:int(Path('/sys/block/sd'+n+'/stat').read_text().split()[4]) for n in 'abcf'}
    if not _LUN_BASELINE:
        _LUN_BASELINE.update(cur)
    else:
        for n in 'abcf':
            require(cur[n]==_LUN_BASELINE[n])
    for name in ['sdd','sde2']+[x[0] for x in w['EFS']]:
        require(Path('/sys/class/block',name,'ro').read_text().strip()=='1')
def protect(w):
    w['counters']()
    for name in ['sdd','sde2']+[x[0] for x in w['EFS']]:
        base=Path('/sys/class/block',name)
        num=w['devnum'](base/'dev')
        require(os.major(num)==8)
        node=Path('/dev')/('.berlin-guard-'+name)
        os.mknod(node,stat.S_IFBLK|0o600,num)
        try:
            fd=os.open(node,os.O_RDONLY|os.O_NOFOLLOW)
            try:
                require(os.fstat(fd).st_rdev==num)
                fcntl.ioctl(fd,0x125d,struct.pack('i',1))
            finally:os.close(fd)
        finally:node.unlink()
    verify(w)
def loop_nodes(w,ready):
    loops=w['expected_loops']()
    require(set(loops)=={8,9,10,11})
    for i,num in loops.items():
        require(num==os.makedev(7,i*8))
        node=Path('/dev')/f'loop{i}'
        if ready or os.path.lexists(node):
            info=node.lstat()
            require(stat.S_ISBLK(info.st_mode) and info.st_rdev==num)
        if not ready:
            base=Path('/sys/block')/f'loop{i}'
            require((base/'size').read_text().strip()=='0')
            require(not (base/'loop/backing_file').exists())
    return loops
def attach(w,root):
    verify(w)
    loops=w['expected_loops']()
    w['verify_ram'](loops)
    block=root/'dev/block'
    links=block/'bootdevice/by-name'
    links.mkdir(parents=True,exist_ok=True)
    extra={'sdd14':('fsg_b',),'sde12':('modemst1_b',),'sde13':('modemst2_b',),'sde14':('fsc_b',)}
    for name,_,_,_,idx,aliases in w['EFS']:
        w['device'](block/name,stat.S_IFBLK,loops[idx])
        for alias in tuple(aliases)+extra.get(name,()):
            dest=links/alias
            if not os.path.lexists(dest):dest.symlink_to('../../'+name)
            require(dest.is_symlink() and os.readlink(dest)=='../../'+name)
    verify(w)
    return loops
def main(action):
    os.umask(0o077)
    sources()
    w=runpy.run_path(wifi)
    if action=='prepare':
        loop_nodes(w,False)
        protect(w)
        w['prepare_ram'](Path('/run/berlin-protect'))
    verify(w)
    w['verify_ram'](loop_nodes(w,True))
    if action=='wifi':
        w['main'].__globals__['prepare_ram']=lambda root:attach(w,root)
        w['main']()
    else:require(action in ('prepare','check'))
if __name__=='__main__':main(sys.argv[1])
